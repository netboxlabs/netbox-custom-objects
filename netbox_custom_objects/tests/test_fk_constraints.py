from unittest import mock

from django.db import IntegrityError, OperationalError, connection, transaction
from django.test import TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext

from core.models import ObjectType
from dcim.models import Site
from netbox_custom_objects.choices import ObjectFieldOnDeleteChoices
from netbox_custom_objects.models import CustomObjectType, CustomObjectTypeConstraint, CustomObjectTypeField
from netbox_custom_objects.tests.base import CustomObjectsTestCase, TransactionCleanupMixin, _fk_constraints
from netbox_custom_objects.utilities import deferred_constraints_flushed
from tenancy.models import Tenant
from users.models import Owner


class ObjectFieldFKConstraintTestCase(CustomObjectsTestCase, TestCase):
    """The DB-level FK for a non-polymorphic Object field, created after the field commits."""

    def setUp(self):
        super().setUp()
        self.cot = self.create_simple_custom_object_type(name='fkc', slug='fkcs')
        self.table = self.cot.get_database_table_name()

    def _constraints(self, column='site_id'):
        return _fk_constraints(self.table, column)

    def _create_field(self, on_delete=ObjectFieldOnDeleteChoices.SET_NULL):
        with self.captureOnCommitCallbacks(execute=True):
            return self.create_custom_object_type_field(
                self.cot,
                name='site',
                type='object',
                related_object_type=self.get_site_object_type(),
                on_delete_behavior=on_delete,
            )

    def _set_on_delete(self, field, on_delete):
        field = CustomObjectTypeField.objects.get(pk=field.pk)
        field.on_delete_behavior = on_delete
        with self.captureOnCommitCallbacks(execute=True):
            field.save()
        return field

    def test_constraint_created_on_commit(self):
        with self.captureOnCommitCallbacks() as callbacks:
            self.create_custom_object_type_field(
                self.cot,
                name='site',
                type='object',
                related_object_type=self.get_site_object_type(),
            )
        self.assertNotIn(('dcim_site', 'n'), self._constraints())
        for callback in callbacks:
            callback()
        self.assertEqual(self._constraints(), [('dcim_site', 'n')])

    def test_on_delete_change_replaces_constraint(self):
        field = self._create_field()
        self._set_on_delete(field, ObjectFieldOnDeleteChoices.PROTECT)
        self.assertEqual(self._constraints(), [('dcim_site', 'r')])

        site = Site.objects.create(name='Kept', slug='kept')
        self.cot.get_model().objects.create(name='o', site=site)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Site.objects.filter(pk=site.pk).delete()

    def test_retarget_replaces_constraint(self):
        field = self._create_field(ObjectFieldOnDeleteChoices.CASCADE)
        field = CustomObjectTypeField.objects.get(pk=field.pk)
        field.related_object_type = ObjectType.objects.get_for_model(Tenant)
        with self.captureOnCommitCallbacks(execute=True):
            field.save()
        self.assertEqual(self._constraints(), [('tenancy_tenant', 'c')])

    def test_column_alteration_keeps_on_delete_action(self):
        """Changes which make Django recreate the column's FK keep the field's ON DELETE action."""
        site = Site.objects.create(name='Default', slug='default')
        for attr, value in (('name', 'location'), ('unique', True), ('default', site.pk)):
            with self.subTest(attr=attr):
                field = self._create_field(ObjectFieldOnDeleteChoices.CASCADE)
                field = CustomObjectTypeField.objects.get(pk=field.pk)
                setattr(field, attr, value)
                with self.captureOnCommitCallbacks(execute=True):
                    field.save()
                column = f'{field.name}_id'
                constraints = self._constraints(column)
                with connection.cursor() as cursor:
                    cursor.execute(
                        """
                        SELECT c.condeferrable
                        FROM pg_constraint c
                        JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY(c.conkey)
                        WHERE c.contype = 'f' AND c.conrelid = %s::regclass AND a.attname = %s
                        """,
                        [self.table, column],
                    )
                    deferrable = cursor.fetchall()
                # Delete before asserting, so a failure doesn't leave the field to clash with the next case
                field.delete()
                self.assertEqual(constraints, [('dcim_site', 'c')])
                self.assertEqual(deferrable, [(False,)])

    def test_unaltered_column_keeps_constraint(self):
        """A change which leaves the column alone doesn't replace its FK."""
        field = self._create_field(ObjectFieldOnDeleteChoices.CASCADE)
        field = CustomObjectTypeField.objects.get(pk=field.pk)
        field.label = 'Other'
        with (
            mock.patch.object(CustomObjectType, '_ensure_field_fk_constraint') as ensure,
            self.captureOnCommitCallbacks(execute=True),
        ):
            field.save()
        ensure.assert_not_called()
        self.assertEqual(self._constraints(), [('dcim_site', 'c')])

    def test_orphaned_values_dont_block_constraint(self):
        field = self._create_field()
        site = Site.objects.create(name='Gone', slug='gone')
        self.cot.get_model().objects.create(name='o', site=site)
        with connection.cursor() as cursor:
            cursor.execute('SET CONSTRAINTS ALL IMMEDIATE')
            cursor.execute(f'ALTER TABLE "{self.table}" DROP CONSTRAINT "{self.table}_site_id_fk"')
            cursor.execute('DELETE FROM dcim_site WHERE id = %s', [site.pk])

        self._set_on_delete(field, ObjectFieldOnDeleteChoices.CASCADE)
        self.assertEqual(self._constraints(), [('dcim_site', 'c')])

    def test_failure_is_logged_and_old_constraint_kept(self):
        field = self._create_field()
        bad_sql = {**CustomObjectType._ON_DELETE_SQL, ObjectFieldOnDeleteChoices.CASCADE: 'NONSENSE'}
        with (
            mock.patch.object(CustomObjectType, '_ON_DELETE_SQL', bad_sql),
            self.assertLogs('netbox_custom_objects.models', level='ERROR') as logs,
        ):
            self._set_on_delete(field, ObjectFieldOnDeleteChoices.CASCADE)
        self.assertIn('Failed to create the FK constraint', logs.output[0])
        self.assertEqual(CustomObjectTypeField.objects.get(pk=field.pk).on_delete_behavior, 'cascade')
        # The DROP rolled back with the failed ADD.
        self.assertEqual(self._constraints(), [('dcim_site', 'n')])

    def test_hook_db_error_is_logged_not_raised(self):
        field = self._create_field()
        with (
            mock.patch.object(CustomObjectType, '_lock_database_table', side_effect=OperationalError('timeout')),
            self.assertLogs('netbox_custom_objects.models', level='ERROR') as logs,
        ):
            self._set_on_delete(field, ObjectFieldOnDeleteChoices.CASCADE)
        self.assertIn('Failed to create the FK constraint', logs.output[0])
        self.assertEqual(self._constraints(), [('dcim_site', 'n')])

    def test_ensure_all_fk_constraints_restores_missing_constraint(self):
        self._create_field(ObjectFieldOnDeleteChoices.CASCADE)
        with connection.cursor() as cursor:
            cursor.execute('SET CONSTRAINTS ALL IMMEDIATE')
            cursor.execute(f'ALTER TABLE "{self.table}" DROP CONSTRAINT "{self.table}_site_id_fk"')
        self.cot._ensure_all_fk_constraints()
        self.assertEqual(self._constraints(), [('dcim_site', 'c')])

    def test_constraint_rejects_object_field_without_related_type(self):
        """A field record that bypassed clean() gets a clear error, not an AttributeError."""
        orphan = CustomObjectTypeField(custom_object_type=self.cot, name='orphan', type='object')
        with self.assertRaisesRegex(ValueError, 'related_object_type is not set'):
            self.cot._ensure_field_fk_constraint(orphan)

    def test_ensure_all_fk_constraints_skips_orphans_and_avoids_per_field_type_queries(self):
        site_ot = self.get_site_object_type()
        with self.captureOnCommitCallbacks(execute=True):
            self.create_custom_object_type_field(self.cot, name='site_a', type='object', related_object_type=site_ot)
            self.create_custom_object_type_field(
                self.cot,
                name='site_b',
                type='object',
                related_object_type=site_ot,
                on_delete_behavior='cascade',
            )
            orphan = self.create_custom_object_type_field(
                self.cot,
                name='orphan',
                type='object',
                related_object_type=site_ot,
            )
        # Strip the related type behind the ORM's back, as a direct DB edit would.
        CustomObjectTypeField.objects.filter(pk=orphan.pk).update(related_object_type=None)
        with connection.cursor() as cursor:
            cursor.execute(f'ALTER TABLE "{self.table}" DROP CONSTRAINT "{self.table}_site_a_id_fk"')
            cursor.execute(f'ALTER TABLE "{self.table}" DROP CONSTRAINT "{self.table}_site_b_id_fk"')

        with CaptureQueriesContext(connection) as ctx:
            CustomObjectType.objects.get(pk=self.cot.pk)._ensure_all_fk_constraints()

        self.assertEqual(self._constraints('site_a_id'), [('dcim_site', 'n')])
        self.assertEqual(self._constraints('site_b_id'), [('dcim_site', 'c')])
        # The field query joins the content type; nothing should fetch it again per field.
        self.assertFalse([q['sql'] for q in ctx.captured_queries if 'FROM "django_content_type"' in q['sql']])

    def test_long_field_names_get_distinct_constraints(self):
        prefix = 'x' * 45
        with self.captureOnCommitCallbacks(execute=True):
            for suffix in ('a', 'b'):
                self.create_custom_object_type_field(
                    self.cot,
                    name=f'{prefix}_{suffix}',
                    type='object',
                    related_object_type=self.get_site_object_type(),
                    on_delete_behavior='cascade',
                )
        self.assertEqual(self._constraints(f'{prefix}_a_id'), [('dcim_site', 'c')])
        self.assertEqual(self._constraints(f'{prefix}_b_id'), [('dcim_site', 'c')])

    def test_ensure_all_fk_constraints_continues_past_a_failing_field(self):
        site_ot = self.get_site_object_type()
        with self.captureOnCommitCallbacks(execute=True):
            self.create_custom_object_type_field(self.cot, name='site_a', type='object', related_object_type=site_ot)
            self.create_custom_object_type_field(self.cot, name='site_b', type='object', related_object_type=site_ot)
        with connection.cursor() as cursor:
            cursor.execute(f'ALTER TABLE "{self.table}" DROP CONSTRAINT "{self.table}_site_b_id_fk"')

        original = CustomObjectType._ensure_field_fk_constraint

        def fail_site_a(cot, field, using=None):
            if field.name == 'site_a':
                raise RuntimeError('boom')
            return original(cot, field, using=using)

        with (
            mock.patch.object(CustomObjectType, '_ensure_field_fk_constraint', fail_site_a),
            self.assertLogs('netbox_custom_objects.models', level='ERROR'),
        ):
            self.cot._ensure_all_fk_constraints()
        self.assertEqual(self._constraints('site_b_id'), [('dcim_site', 'n')])


class ObjectFieldFKConstraintCommitTestCase(TransactionCleanupMixin, CustomObjectsTestCase, TransactionTestCase):
    """Field changes made in a transaction that already has pending deferred
    trigger events.  These need real commits: the hook must run after the
    events are resolved, as it does in production."""

    def _make_source_and_target_types(self, slug):
        """A source type with a multi-object field ``links`` to a target type and an
        Object field ``site``; returns (source, target, site field)."""
        tgt = self.create_custom_object_type(name=f'{slug}tgt', slug=f'{slug}-tgt')
        self.create_custom_object_type_field(tgt, name='name', type='text', primary=True)
        src = self.create_custom_object_type(name=f'{slug}src', slug=f'{slug}-src')
        self.create_custom_object_type_field(src, name='name', type='text', primary=True)
        self.create_custom_object_type_field(src, name='links', type='multiobject', related_object_type=tgt.object_type)
        site_field = self.create_custom_object_type_field(
            src,
            name='site',
            type='object',
            related_object_type=self.get_site_object_type(),
            on_delete_behavior='set_null',
        )
        return src, tgt, site_field

    def test_on_delete_change_keeps_through_table_target_fk_deferred(self):
        """A through table's target FK is DEFERRABLE INITIALLY DEFERRED so a branch
        merge can insert through rows before their target custom object exists.
        Changing an Object field's on_delete_behavior mid-transaction must not
        switch that constraint to IMMEDIATE for the rest of the transaction."""
        src, tgt, site_field = self._make_source_and_target_types('fkdefer')
        src_model = src.get_model()
        tgt.refresh_from_db()
        tgt_model = tgt.get_model()
        through_table = src.fields.get(name='links').through_table_name
        source = src_model.objects.create(name='s')

        with transaction.atomic():
            self._set(site_field, on_delete_behavior='cascade')
            with connection.cursor() as cursor:
                cursor.execute(
                    f'INSERT INTO "{through_table}" (source_id, target_id) VALUES (%s, %s)',
                    [source.pk, 1000],
                )
            tgt_model.objects.create(id=1000, name='t')

        self.assertEqual(_fk_constraints(src.get_database_table_name(), 'site_id'), [('dcim_site', 'c')])
        self.assertEqual(list(src_model.objects.get(pk=source.pk).links.values_list('pk', flat=True)), [1000])

    def test_on_delete_change_after_pending_events_on_its_own_table(self):
        """Deferred events queued against the source table itself (an owner_id
        insert, and a delete seen by a through table's deferrable source FK)."""
        src, _tgt, site_field = self._make_source_and_target_types('fkown')
        src_model = src.get_model()
        owner = Owner.objects.create(name='fkown owner')
        doomed = src_model.objects.create(name='doomed')

        with transaction.atomic():
            src_model.objects.create(name='owned', owner=owner)
            doomed.delete()
            self._set(site_field, on_delete_behavior='cascade')

        self.assertEqual(_fk_constraints(src.get_database_table_name(), 'site_id'), [('dcim_site', 'c')])

    def test_on_delete_change_after_pending_events_on_target_table(self):
        """Deleting a Site queues deferred events on dcim_site through core's
        deferrable NO ACTION FKs, as a merge replaying that delete would."""
        src, _tgt, site_field = self._make_source_and_target_types('fktgt')
        site = Site.objects.create(name='fktgt site', slug='fktgt-site')

        with transaction.atomic():
            site.delete()
            self._set(site_field, on_delete_behavior='cascade')

        self.assertEqual(_fk_constraints(src.get_database_table_name(), 'site_id'), [('dcim_site', 'c')])

    def test_on_delete_change_after_pending_events_on_custom_object_target_table(self):
        """The target is a custom object type with its own multi-object field:
        deleting one of its rows queues a deferred event via the through
        table's deferrable NO ACTION source FK."""
        src, tgt, _site_field = self._make_source_and_target_types('fkcot')
        self.create_custom_object_type_field(tgt, name='peers', type='multiobject', related_object_type=tgt.object_type)
        tgt_field = self.create_custom_object_type_field(
            src,
            name='tgt',
            type='object',
            related_object_type=tgt.object_type,
            on_delete_behavior='set_null',
        )
        tgt.refresh_from_db()
        doomed = tgt.get_model().objects.create(name='doomed')

        with transaction.atomic():
            doomed.delete()
            self._set(tgt_field, on_delete_behavior='cascade')

        self.assertEqual(
            _fk_constraints(src.get_database_table_name(), 'tgt_id'),
            [(tgt.get_database_table_name(), 'c')],
        )


class DeferredConstraintsAfterSchemaChangeTestCase(TransactionCleanupMixin, CustomObjectsTestCase, TransactionTestCase):
    """A schema change checks pending deferred constraints before its DDL, then defers
    them again, so a branch merge can keep inserting rows ahead of their targets."""

    def setUp(self):
        super().setUp()
        self.tgt = self.create_custom_object_type(name='dctgt', slug='dc-tgt')
        self.create_custom_object_type_field(self.tgt, name='name', type='text', primary=True)
        self.src = self.create_custom_object_type(name='dcsrc', slug='dc-src')
        self.create_custom_object_type_field(self.src, name='name', type='text', primary=True)
        self.links = self.create_custom_object_type_field(
            self.src, name='links', type='multiobject', related_object_type=self.tgt.object_type
        )
        self.source = self.src.get_model().objects.create(name='s')

    def _link_to_missing_target(self, field, target_id=1000):
        """Insert a through row pointing at a target that doesn't exist yet."""
        with connection.cursor() as cursor:
            cursor.execute(
                f'INSERT INTO "{field.through_table_name}" (source_id, target_id) VALUES (%s, %s)',
                [self.source.pk, target_id],
            )

    def _create_target(self, target_id=1000):
        self.tgt.refresh_from_db()
        self.tgt.get_model().objects.create(id=target_id, name='t')

    def _linked_ids(self, field_name):
        self.src.refresh_from_db()
        source = self.src.get_model().objects.get(pk=self.source.pk)
        return list(getattr(source, field_name).values_list('pk', flat=True))

    def test_field_add_leaves_constraints_deferred(self):
        with transaction.atomic():
            self.create_custom_object_type_field(self.src, name='note', type='text')
            self._link_to_missing_target(self.links)
            self._create_target()
        self.assertEqual(self._linked_ids('links'), [1000])

    def test_field_delete_leaves_constraints_deferred(self):
        note = self.create_custom_object_type_field(self.src, name='note', type='text')
        with transaction.atomic():
            CustomObjectTypeField.objects.get(pk=note.pk).delete()
            self._link_to_missing_target(self.links)
            self._create_target()
        self.assertEqual(self._linked_ids('links'), [1000])

    def test_new_through_table_target_fk_is_deferred(self):
        with transaction.atomic():
            more = self.create_custom_object_type_field(
                self.src, name='more', type='multiobject', related_object_type=self.tgt.object_type
            )
            self._link_to_missing_target(more)
            self._create_target()
        self.assertEqual(self._linked_ids('more'), [1000])

    def test_missing_target_still_fails_at_commit(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.create_custom_object_type_field(self.src, name='note', type='text')
            self._link_to_missing_target(self.links)

    def test_constraint_add_after_pending_events(self):
        """Rows inserted after a field add queue deferred checks on the table that the
        constraint's ALTER TABLE then touches."""
        owner = Owner.objects.create(name='dc owner')
        with transaction.atomic():
            note = self.create_custom_object_type_field(self.src, name='note', type='text')
            self.src.refresh_from_db()
            self.src.get_model().objects.create(name='owned', owner=owner)
            constraint = CustomObjectTypeConstraint(
                custom_object_type=self.src,
                name='name_note',
                field_schema_ids=[self.src.fields.get(name='name').schema_id, note.schema_id],
            )
            constraint.full_clean()
            constraint.save()
            self._link_to_missing_target(self.links)
            self._create_target()
        self.assertEqual(self._linked_ids('links'), [1000])

    def test_label_edit_leaves_pending_checks_alone(self):
        """An edit that needs no DDL doesn't run the pending checks early."""
        note = self.create_custom_object_type_field(self.src, name='note', type='text')
        with transaction.atomic():
            self._link_to_missing_target(self.links)
            self._set(note, label='Remark')
            self._create_target()
        self.assertEqual(self._linked_ids('links'), [1000])

    def test_rename_after_pending_events(self):
        """A rename still runs the pending checks before its ALTER TABLE."""
        note = self.create_custom_object_type_field(self.src, name='note', type='text')
        owner = Owner.objects.create(name='dc owner')
        with transaction.atomic():
            self.src.get_model().objects.create(name='owned', owner=owner)
            self._set(note, name='remark')
        self.assertIn('remark', [f.name for f in self.src.fields.all()])

    def test_probe_reports_pending_violation_as_itself(self):
        """A pending FK violation isn't mistaken for existing objects breaking the constraint."""
        note = self.create_custom_object_type_field(self.src, name='note', type='text')
        constraint = CustomObjectTypeConstraint(
            custom_object_type=self.src,
            name='name_note',
            field_schema_ids=[self.src.fields.get(name='name').schema_id, note.schema_id],
        )
        with self.assertRaises(IntegrityError), transaction.atomic():
            # The probe alters this type's table, so a pending check on it runs first.
            with connection.cursor() as cursor:
                cursor.execute(
                    f'INSERT INTO "{self.src.get_database_table_name()}" (name, owner_id) VALUES (%s, %s)',
                    ['orphan', 999999],
                )
            constraint.full_clean()

    def test_probe_flush_skipped_outside_transaction(self):
        table = self.src.get_database_table_name()
        with CaptureQueriesContext(connection) as queries, deferred_constraints_flushed(connection, [table]):
            pass
        self.assertEqual(len(queries), 0)

    def _other_type(self):
        other = self.create_custom_object_type(name='dcother', slug='dc-other')
        self.create_custom_object_type_field(other, name='name', type='text', primary=True)
        return other

    def test_unrelated_field_rename_leaves_pending_checks_alone(self):
        """A rename on another type doesn't run checks pending on this one."""
        other = self._other_type()
        note = self.create_custom_object_type_field(other, name='note', type='text')
        with transaction.atomic():
            self._link_to_missing_target(self.links)
            self._set(note, name='remark')
            self._create_target()
        self.assertEqual(self._linked_ids('links'), [1000])

    def test_unrelated_field_add_and_delete_leave_pending_checks_alone(self):
        other = self._other_type()
        with transaction.atomic():
            self._link_to_missing_target(self.links)
            note = self.create_custom_object_type_field(other, name='note', type='text')
            CustomObjectTypeField.objects.get(pk=note.pk).delete()
            self._create_target()
        self.assertEqual(self._linked_ids('links'), [1000])

    def test_object_field_rename_runs_checks_on_its_target(self):
        """Renaming an Object field drops its FK constraint, which alters the target's
        table, so checks pending on the target run first."""
        other = self._other_type()
        ref = self.create_custom_object_type_field(
            other, name='ref', type='object', related_object_type=self.src.object_type
        )
        owner = Owner.objects.create(name='dc owner')
        with transaction.atomic():
            self.src.get_model().objects.create(name='owned', owner=owner)
            self._set(ref, name='reference')
        self.assertIn('reference', [f.name for f in other.fields.all()])
