"""
Deleting an object in a branch when the branch's custom object schema differs from main's.

Only main's custom object classes are registered, so a deletion follows their relations.  A
table the branch doesn't have resolves to main's through the search path, so the deletion must
not reach it; a table missing columns main's class reads can't be followed, so the deletion is
refused.  A sync replaying main's deletion follows the branch's classes instead.
"""

import unittest

from django.db import connections
from django.db.models.deletion import Collector

from core.models import ObjectChange, ObjectType
from dcim.models import Site
from netbox_custom_objects.models import (
    BranchSchemaDiffers,
    CustomObjectType,
    CustomObjectTypeField,
    _describe_branch_table,
    shadow_main_tables,
)

from .base import (
    HAS_BRANCHING,
    BranchingTestBase,
    _make_request,
    _provision_branch,
    _TestBase,
    requires_fall_through,
)
from .test_exempt_models import OLD_DOCS_MODELS, _exempt

if HAS_BRANCHING:
    from netbox_branching.utilities import activate_branch

    from netbox.context_managers import event_tracking


@unittest.skipUnless(HAS_BRANCHING, 'netbox-branching is not installed')
class BranchDeleteWithMainSchemaTestCase(BranchingTestBase, _TestBase):
    def setUp(self):
        super().setUp()
        self.site_ot = ObjectType.objects.get_for_model(Site)
        with event_tracking(self.request):
            self.site = Site.objects.create(name='Site A', slug='site-a')
            self.other_site = Site.objects.create(name='Site B', slug='site-b')
        self.addCleanup(CustomObjectType.clear_model_cache)

    def _create_type(self, name='holder'):
        cot = CustomObjectType.objects.create(name=name, slug=name)
        CustomObjectTypeField.objects.create(custom_object_type=cot, name='name', type='text', primary=True)
        return cot

    def _add_site_field(self, cot, on_delete='cascade'):
        return CustomObjectTypeField.objects.create(
            custom_object_type=cot,
            name='site',
            type='object',
            related_object_type=self.site_ot,
            on_delete_behavior=on_delete,
        )

    def _model(self, cot):
        return CustomObjectType.objects.get(pk=cot.pk).get_model()

    def _delete_site_in(self, branch, site=None):
        with activate_branch(branch), event_tracking(_make_request(self.user)):
            Site.objects.get(pk=(site or self.site).pk).delete()
            self.assertFalse(Site.objects.filter(pk=(site or self.site).pk).exists())

    def _assert_main_unchanged(self, cot, field_name='site'):
        holder = self._model(cot).objects.get(name='holder-1')
        self.assertEqual(getattr(holder, f'{field_name}_id'), self.site.pk)
        self.assertTrue(Site.objects.filter(pk=self.site.pk).exists())

    def test_type_created_in_main_after_branch(self):
        branch = _provision_branch('Branch', 'iterative', self.user)
        cots = []
        with event_tracking(self.request):
            for on_delete in ('cascade', 'set_null', 'protect'):
                cot = self._create_type(f'holder-{on_delete.replace("_", "-")}')
                self._add_site_field(cot, on_delete)
                self._model(cot).objects.create(name='holder-1', site=self.site)
                cots.append(cot)

        # The branch has none of these types, so nothing of its own points at Site A.
        self._delete_site_in(branch)
        for cot in cots:
            self._assert_main_unchanged(cot)

    def test_type_deleted_in_branch(self):
        with event_tracking(self.request):
            cot = self._create_type()
            self._add_site_field(cot, 'cascade')
            self._model(cot).objects.create(name='holder-1', site=self.site)
        branch = _provision_branch('Branch', 'iterative', self.user)
        with activate_branch(branch), event_tracking(_make_request(self.user)):
            CustomObjectType.objects.get(pk=cot.pk).delete()

        self._delete_site_in(branch)
        self._assert_main_unchanged(cot)

    def test_multiobject_field_added_in_main_after_branch(self):
        with event_tracking(self.request):
            cot = self._create_type()
            self._model(cot).objects.create(name='holder-1')
        branch = _provision_branch('Branch', 'iterative', self.user)
        with event_tracking(self.request):
            CustomObjectTypeField.objects.create(
                custom_object_type=cot, name='sites', type='multiobject', related_object_type=self.site_ot
            )
            self._model(cot).objects.get(name='holder-1').sites.set([self.site])

        self._delete_site_in(branch)
        self.assertEqual(list(self._model(cot).objects.get(name='holder-1').sites.all()), [self.site])

    def test_sync_after_delete_creates_the_type(self):
        branch = _provision_branch('Branch', 'iterative', self.user)
        with event_tracking(self.request):
            cot = self._create_type()
            self._add_site_field(cot, 'set_null')
            self._model(cot).objects.create(name='holder-1', site=self.other_site)
        self._delete_site_in(branch)
        # A field main adds later is in the view the next deletion makes.
        with event_tracking(self.request):
            CustomObjectTypeField.objects.create(custom_object_type=cot, name='notes', type='text')
        with activate_branch(branch), event_tracking(_make_request(self.user)):
            Site.objects.create(name='Site C', slug='site-c').delete()

        branch.sync(user=self.user, commit=True)
        with activate_branch(branch):
            holder = self._model(cot).objects.get(name='holder-1')
            self.assertEqual(holder.site_id, self.other_site.pk)
        with connections[branch.connection_name].cursor() as cursor:
            cursor.execute(
                'SELECT table_type FROM information_schema.tables '
                'WHERE table_schema = current_schema() AND table_name = %s',
                [cot.get_database_table_name()],
            )
            self.assertEqual(cursor.fetchone()[0], 'BASE TABLE')

    def test_column_missing_from_branch_refuses_delete(self):
        with event_tracking(self.request):
            cot = self._create_type()
            self._add_site_field(cot, 'cascade')
            self._model(cot).objects.create(name='holder-1', site=self.site)
        branch = _provision_branch('Branch', 'iterative', self.user)
        # Main adds a field the branch doesn't have yet.
        with event_tracking(self.request):
            CustomObjectTypeField.objects.create(custom_object_type=cot, name='notes', type='text')
        self._model(cot)

        with activate_branch(branch), event_tracking(_make_request(self.user)):
            # Only deleting refuses: collecting, as the delete confirmation page does, doesn't.
            Collector(using=branch.connection_name).collect([Site.objects.get(pk=self.site.pk)])
            with self.assertRaisesMessage(BranchSchemaDiffers, 'notes'):
                Site.objects.get(pk=self.site.pk).delete()
            self.assertTrue(Site.objects.filter(pk=self.site.pk).exists())
        self._assert_main_unchanged(cot)

        # Once synced, the branch's table matches.
        branch.sync(user=self.user, commit=True)
        self._delete_site_in(branch)
        with activate_branch(branch):
            self.assertFalse(self._model(cot).objects.exists())
        self._assert_main_unchanged(cot)

    def test_column_missing_from_branch_refuses_delete_through_multiobject_field(self):
        with event_tracking(self.request):
            cot = self._create_type()
            field = CustomObjectTypeField.objects.create(
                custom_object_type=cot, name='sites', type='multiobject', related_object_type=self.site_ot
            )
            self._model(cot).objects.create(name='holder-1').sites.set([self.site])
        branch = _provision_branch('Branch', 'iterative', self.user)
        with event_tracking(self.request):
            CustomObjectTypeField.objects.create(custom_object_type=cot, name='notes', type='text')
        model = self._model(cot)

        with (
            activate_branch(branch),
            event_tracking(_make_request(self.user)),
            self.assertRaisesMessage(BranchSchemaDiffers, f'{model._meta.verbose_name} (notes)'),
        ):
            Site.objects.get(pk=self.site.pk).delete()
        self.assertEqual(list(self._model(cot).objects.get(name='holder-1').sites.all()), [self.site])

        through = CustomObjectType.get_cached_through_model(cot.pk, field.through_model_name)
        self.assertEqual(_describe_branch_table(through), f'{model._meta.verbose_name}, field sites')

    def _sync_deletion_main_followed_by_field_change(self, on_delete):
        with event_tracking(self.request):
            cot = self._create_type()
            self._add_site_field(cot, on_delete)
            self._model(cot).objects.create(name='holder-1', site=self.site)
        branch = _provision_branch('Branch', 'iterative', self.user)
        with event_tracking(self.request):
            Site.objects.get(pk=self.site.pk).delete()
            CustomObjectTypeField.objects.create(custom_object_type=cot, name='notes', type='text')
        self._model(cot)

        # The sync follows the branch's definition of the type, which gets the field afterward.
        branch.sync(user=self.user, commit=True)
        with activate_branch(branch):
            self.assertFalse(Site.objects.filter(pk=self.site.pk).exists())
            model = self._model(cot)
            self.assertIn('notes', {field.name for field in model._meta.fields})
            return model.objects.filter(name='holder-1').first()

    def test_sync_replaying_deletion_main_followed_by_field_change(self):
        holder = self._sync_deletion_main_followed_by_field_change('set_null')
        self.assertIsNone(holder.site_id)

    def test_sync_replaying_cascading_deletion_main_followed_by_field_change(self):
        self.assertIsNone(self._sync_deletion_main_followed_by_field_change('cascade'))

    def test_sync_replaying_deletion_nothing_in_branch_refers_to(self):
        with event_tracking(self.request):
            cot = self._create_type()
            self._add_site_field(cot, 'set_null')
            self._model(cot).objects.create(name='holder-1', site=self.other_site)
        branch = _provision_branch('Branch', 'iterative', self.user)
        with event_tracking(self.request):
            Site.objects.get(pk=self.site.pk).delete()
            CustomObjectTypeField.objects.create(custom_object_type=cot, name='notes', type='text')
        self._model(cot)

        branch.sync(user=self.user, commit=True)
        with activate_branch(branch):
            self.assertFalse(Site.objects.filter(pk=self.site.pk).exists())
            self.assertEqual(self._model(cot).objects.get(name='holder-1').site_id, self.other_site.pk)

    def test_sync_replaying_deletion_through_multiobject_field_main_followed_by_field_change(self):
        with event_tracking(self.request):
            cot = self._create_type()
            CustomObjectTypeField.objects.create(
                custom_object_type=cot, name='sites', type='multiobject', related_object_type=self.site_ot
            )
            self._model(cot).objects.create(name='holder-1').sites.set([self.site, self.other_site])
        branch = _provision_branch('Branch', 'iterative', self.user)
        with event_tracking(self.request):
            Site.objects.get(pk=self.site.pk).delete()
            CustomObjectTypeField.objects.create(custom_object_type=cot, name='notes', type='text')
        self._model(cot)

        # The sync isn't logged, so it reads only the through rows, which match main's.
        branch.sync(user=self.user, commit=True)
        with activate_branch(branch):
            self.assertEqual(list(self._model(cot).objects.get(name='holder-1').sites.all()), [self.other_site])

    @requires_fall_through
    def test_type_created_in_main_after_branch_with_exempt_definitions(self):
        self.enterContext(_exempt(OLD_DOCS_MODELS))
        # netbox-branching sets the object types' features from exempt_models at startup, and
        # provisioning copies only the tables of those with the branching feature.
        for label in OLD_DOCS_MODELS:
            app_label, model = label.split('.')
            object_type = ObjectType.objects.get(app_label=app_label, model=model)
            ObjectType.objects.filter(pk=object_type.pk).update(
                features=[feature for feature in object_type.features if feature != 'branching']
            )
        branch = _provision_branch('Exempt Branch', 'iterative', self.user)
        with event_tracking(self.request):
            cot = self._create_type()
            self._add_site_field(cot, 'set_null')
            self._model(cot).objects.create(name='holder-1', site=self.other_site)

        # With the type's definition exempt, the branch reads and writes main's table for it.
        self._delete_site_in(branch)
        with activate_branch(branch), event_tracking(_make_request(self.user)):
            model = self._model(cot)
            self.assertEqual(list(model.objects.values_list('name', flat=True)), ['holder-1'])
            model.objects.create(name='holder-2')
        self.assertEqual(sorted(self._model(cot).objects.values_list('name', flat=True)), ['holder-1', 'holder-2'])

    def test_shadow_view_made_once(self):
        with event_tracking(self.request):
            cot = self._create_type()
            self._add_site_field(cot)
        model = self._model(cot)
        branch = _provision_branch('Branch', 'iterative', self.user)
        conn = connections[branch.connection_name]
        table = 'custom_objects_shadow_check'

        def relation():
            with conn.cursor() as cursor:
                cursor.execute(
                    'SELECT oid, relkind FROM pg_class '
                    'WHERE relnamespace = current_schema()::regnamespace AND relname = %s',
                    [table],
                )
                return cursor.fetchone()

        with activate_branch(branch):
            shadow_main_tables(conn, {table: model})
            view = relation()
            self.assertEqual(view[1], 'v')
            # Another deletion that needs the same view keeps the one it finds.
            shadow_main_tables(conn, {table: model})
            self.assertEqual(relation(), view)
            # A table created meanwhile, e.g. by a sync, is left alone.
            shadow_main_tables(conn, {model._meta.db_table: model})
            with conn.cursor() as cursor:
                cursor.execute(
                    'SELECT relkind FROM pg_class WHERE relnamespace = current_schema()::regnamespace AND relname = %s',
                    [model._meta.db_table],
                )
                self.assertEqual(cursor.fetchone()[0], 'r')

    def _branch_deletions_logged(self, branch, cot, pk):
        return (
            ObjectChange.objects.using(branch.connection_name)
            .filter(
                changed_object_type=ObjectType.objects.get_for_model(self._model(cot)),
                changed_object_id=pk,
                action='delete',
            )
            .count()
        )

    def test_sync_logs_cascade_of_branch_object_after_field_added(self):
        with event_tracking(self.request):
            cot = self._create_type()
            self._add_site_field(cot, 'cascade')
        branch = _provision_branch('Branch', 'iterative', self.user)
        with activate_branch(branch), event_tracking(_make_request(self.user)):
            holder = self._model(cot).objects.create(name='holder-branch', site=Site.objects.get(pk=self.site.pk))
        with event_tracking(self.request):
            CustomObjectTypeField.objects.create(custom_object_type=cot, name='notes', type='text')
            Site.objects.get(pk=self.site.pk).delete()
        self._model(cot)

        branch.sync(user=self.user, commit=True)
        with activate_branch(branch):
            self.assertFalse(self._model(cot).objects.filter(pk=holder.pk).exists())
        # The sync replays the field's creation first, which rebuilds the type's class.
        self.assertEqual(self._branch_deletions_logged(branch, cot, holder.pk), 1)

    def test_sync_logs_no_cascade_for_replayed_deletion_after_field_added(self):
        with event_tracking(self.request):
            cot = self._create_type()
            holder = self._model(cot).objects.create(name='holder-1')
        branch = _provision_branch('Branch', 'iterative', self.user)
        with event_tracking(self.request):
            CustomObjectTypeField.objects.create(custom_object_type=cot, name='notes', type='text')
            self._model(cot).objects.get(pk=holder.pk).delete()
        self._model(cot)

        branch.sync(user=self.user, commit=True)
        with activate_branch(branch):
            self.assertFalse(self._model(cot).objects.filter(pk=holder.pk).exists())
        # Main's own deletion isn't a cascade of the branch's.
        self.assertEqual(self._branch_deletions_logged(branch, cot, holder.pk), 0)

    def test_sync_cascade_clears_references_of_other_types(self):
        with event_tracking(self.request):
            cot = self._create_type()
            self._add_site_field(cot, 'cascade')
            referrer = self._create_type('referrer')
            CustomObjectTypeField.objects.create(
                custom_object_type=referrer,
                name='holder',
                type='object',
                related_object_type=ObjectType.objects.get_for_model(self._model(cot)),
                on_delete_behavior='set_null',
            )
            holder = self._model(cot).objects.create(name='holder-1', site=self.site)
        branch = _provision_branch('Branch', 'iterative', self.user)
        # Only the branch has the reference, so no change from main clears it.
        with activate_branch(branch), event_tracking(_make_request(self.user)):
            self._model(referrer).objects.create(name='referrer-1', holder=self._model(cot).objects.get(pk=holder.pk))
        with event_tracking(self.request):
            CustomObjectTypeField.objects.create(custom_object_type=cot, name='notes', type='text')
            Site.objects.get(pk=self.site.pk).delete()
        self._model(cot)

        branch.sync(user=self.user, commit=True)
        with activate_branch(branch):
            self.assertFalse(self._model(cot).objects.filter(pk=holder.pk).exists())
            self.assertIsNone(self._model(referrer).objects.get(name='referrer-1').holder_id)

    def test_sync_replaying_deletion_a_branch_only_type_cascades_from(self):
        branch = _provision_branch('Branch', 'iterative', self.user)
        with activate_branch(branch), event_tracking(_make_request(self.user)):
            cot = self._create_type()
            self._add_site_field(cot, 'cascade')
            holder = self._model(cot).objects.create(name='holder-1', site=Site.objects.get(pk=self.site.pk))
        with event_tracking(self.request):
            Site.objects.get(pk=self.site.pk).delete()

        branch.sync(user=self.user, commit=True)
        with activate_branch(branch):
            self.assertFalse(Site.objects.filter(pk=self.site.pk).exists())
            self.assertFalse(self._model(cot).objects.filter(pk=holder.pk).exists())

    def test_sync_replaying_deletion_through_field_branch_renamed(self):
        with event_tracking(self.request):
            cot = self._create_type()
            field = self._add_site_field(cot, 'set_null')
            holder = self._model(cot).objects.create(name='holder-1', site=self.site)
        branch = _provision_branch('Branch', 'iterative', self.user)
        with activate_branch(branch), event_tracking(_make_request(self.user)):
            field = CustomObjectTypeField.objects.get(pk=field.pk)
            field.snapshot()
            field.name = 'location'
            field.save()
        with event_tracking(self.request):
            Site.objects.get(pk=self.site.pk).delete()
        self._model(cot)

        branch.sync(user=self.user, commit=True)
        with activate_branch(branch):
            self.assertIsNone(self._model(cot).objects.get(pk=holder.pk).location_id)
