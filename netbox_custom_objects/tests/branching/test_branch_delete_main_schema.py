"""
Deleting an object in a branch when the branch's custom object schema differs from main's.

Only main's custom object classes are registered, so a deletion follows their relations.  A
table the branch doesn't have resolves to main's through the search path, so the deletion must
not reach it; a table missing columns main's class reads can't be followed, so the deletion is
refused.
"""

import unittest

from django.db import connections
from django.db.models.deletion import Collector

from core.models import ObjectType
from dcim.models import Site
from netbox_custom_objects.models import (
    BranchSchemaDiffers,
    CustomObjectType,
    CustomObjectTypeField,
    _describe_branch_table,
    shadow_main_tables,
)

from .base import HAS_BRANCHING, BranchingTestBase, _make_request, _provision_branch, _TestBase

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
                'SELECT table_type FROM information_schema.tables WHERE table_schema = %s AND table_name = %s',
                [branch.schema_name, cot.get_database_table_name()],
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

    def test_sync_replaying_deletion_main_followed_by_field_change(self):
        with event_tracking(self.request):
            cot = self._create_type()
            self._add_site_field(cot, 'set_null')
            self._model(cot).objects.create(name='holder-1', site=self.site)
        branch = _provision_branch('Branch', 'iterative', self.user)
        with event_tracking(self.request):
            Site.objects.get(pk=self.site.pk).delete()
            CustomObjectTypeField.objects.create(custom_object_type=cot, name='notes', type='text')
        self._model(cot)

        with self.assertRaisesMessage(BranchSchemaDiffers, "can't be applied in this branch yet"):
            branch.sync(user=self.user, commit=True)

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
                    'SELECT oid, relkind FROM pg_class WHERE relnamespace = %s::regnamespace AND relname = %s',
                    [branch.schema_name, table],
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
                    'SELECT relkind FROM pg_class WHERE relnamespace = %s::regnamespace AND relname = %s',
                    [branch.schema_name, model._meta.db_table],
                )
                self.assertEqual(cursor.fetchone()[0], 'r')
