"""
Row ids of a type whose table a merge or sync creates.

A merge or sync replays creates with their ids, which doesn't advance the table's sequence.
Main and its branches also have to hand out ids from one sequence, or their rows collide at
merge.
"""

import unittest
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.db import connections

from netbox_custom_objects.models import CustomObjectType, CustomObjectTypeField

from .base import HAS_BRANCHING, BranchingTestBase, _make_request, _provision_branch, _TestBase

if HAS_BRANCHING:
    from netbox_branching.utilities import activate_branch

    from netbox.context_managers import event_tracking


def _create_type(name):
    cot = CustomObjectType.objects.create(name=name, slug=name)
    CustomObjectTypeField.objects.create(custom_object_type=cot, name='name', type='text', primary=True)
    return cot


def _model(cot):
    return CustomObjectType.objects.get(pk=cot.pk).get_model()


@unittest.skipUnless(HAS_BRANCHING, 'netbox-branching is not installed')
class ReplayedTableIdSequenceTestCase(BranchingTestBase, _TestBase):
    def setUp(self):
        super().setUp()
        self.addCleanup(CustomObjectType.clear_model_cache)

    def _merge_type_created_in_branch(self, merge_strategy):
        branch = _provision_branch(f'Branch {merge_strategy}', merge_strategy, self.user)
        with activate_branch(branch), event_tracking(_make_request(self.user)):
            cot = _create_type('widget')
            model = cot.get_model()
            ids = [model.objects.create(name=f'widget-{i}').pk for i in range(3)]
        branch.merge(user=self.user, commit=True)

        model = _model(cot)
        self.assertEqual(sorted(model.objects.values_list('pk', flat=True)), sorted(ids))
        with event_tracking(self.request):
            new = model.objects.create(name='widget-main')
        self.assertGreater(new.pk, max(ids))

    def test_type_created_in_branch_iterative_merge(self):
        self._merge_type_created_in_branch('iterative')

    def test_type_created_in_branch_squash_merge(self):
        self._merge_type_created_in_branch('squash')

    def test_squash_merge_skips_ids_of_objects_deleted_in_branch(self):
        branch = _provision_branch('Branch squash deletes', 'squash', self.user)
        with activate_branch(branch), event_tracking(_make_request(self.user)):
            cot = _create_type('widget')
            model = cot.get_model()
            objects = [model.objects.create(name=f'widget-{i}') for i in range(5)]
            ids = [obj.pk for obj in objects]
            for obj in objects[3:]:
                obj.delete()
        branch.merge(user=self.user, commit=True)

        # Squash doesn't replay the deleted objects, but main doesn't reuse their ids.
        with event_tracking(self.request):
            new = _model(cot).objects.create(name='widget-main')
        self.assertGreater(new.pk, max(ids))

    def test_type_created_in_main_synced_into_branch(self):
        branch = _provision_branch('Branch', 'iterative', self.user)
        with event_tracking(self.request):
            cot = _create_type('gadget')
            first = _model(cot).objects.create(name='gadget-1')
        branch.sync(user=self.user, commit=True)

        with activate_branch(branch), event_tracking(_make_request(self.user)):
            in_branch = _model(cot).objects.create(name='gadget-branch')
        self.assertGreater(in_branch.pk, first.pk)
        # Main's next id isn't one the branch has used.
        with event_tracking(self.request):
            in_main = _model(cot).objects.create(name='gadget-main')
        self.assertNotEqual(in_main.pk, in_branch.pk)

        branch.merge(user=self.user, commit=True)
        self.assertEqual(
            sorted(_model(cot).objects.values_list('name', flat=True)),
            ['gadget-1', 'gadget-branch', 'gadget-main'],
        )

    def _merge_type_before_upgrade(self, name):
        """
        Merge a type created in a branch, as before main continued the branch's sequence: main's
        sequence for the table never used.  Returns the type, its sequence and the greatest id
        the branch handed out, including that of an object it deleted again.
        """
        branch = _provision_branch(f'Branch {name}', 'iterative', self.user)
        with activate_branch(branch), event_tracking(_make_request(self.user)):
            cot = _create_type(name)
            model = cot.get_model()
            objects = [model.objects.create(name=f'{name}-{i}') for i in range(4)]
            handed_out = objects[-1].pk
            objects[-1].delete()
        branch.merge(user=self.user, commit=True)
        branch.delete()

        with connections['default'].cursor() as cursor:
            cursor.execute("SELECT pg_get_serial_sequence(%s, 'id')", [cot.get_database_table_name()])
            sequence = cursor.fetchone()[0]
            cursor.execute(f'ALTER SEQUENCE {sequence} RESTART')
        return cot, sequence, handed_out

    def _create_in_main(self, cot):
        with event_tracking(self.request):
            return _model(cot).objects.create(name='created-in-main')

    def test_upgrade_moves_main_id_sequence_past_type_merged_before(self):
        cot, sequence, handed_out = self._merge_type_before_upgrade('gizmo')

        out = StringIO()
        call_command('upgrade_custom_objects', '--dry-run', verbosity=1, stdout=out)
        self.assertIn('Would move the id sequence of 1 table(s) past their ids.', out.getvalue())
        with connections['default'].cursor() as cursor:
            cursor.execute('SELECT pg_sequence_last_value(%s::regclass)', [sequence])
            self.assertIsNone(cursor.fetchone()[0])

        call_command('upgrade_custom_objects', verbosity=0, stdout=StringIO())

        # Past the deleted object's id too, so its change records don't show up in a new object's history.
        self.assertEqual(self._create_in_main(cot).pk, handed_out + 1)

        out = StringIO()
        call_command('upgrade_custom_objects', verbosity=1, stdout=out)
        self.assertNotIn('id sequence', out.getvalue())

    def test_upgrade_of_one_type_moves_its_main_id_sequence(self):
        cot, _sequence, handed_out = self._merge_type_before_upgrade('gizmo')

        out = StringIO()
        call_command('upgrade_custom_objects', '--cot', cot.name, verbosity=1, stdout=out)

        self.assertIn('Moved the id sequence of 1 table(s) past their ids.', out.getvalue())
        self.assertEqual(self._create_in_main(cot).pk, handed_out + 1)

    def test_migrate_moves_main_id_sequence(self):
        import netbox_custom_objects

        cot, _sequence, handed_out = self._merge_type_before_upgrade('gizmo')

        with mock.patch.object(netbox_custom_objects, '_heal_ran', False):
            netbox_custom_objects._heal_mixin_columns(sender=None, verbosity=0)

        self.assertEqual(self._create_in_main(cot).pk, handed_out + 1)

    def test_upgrade_moves_main_id_sequence_when_current_schema_isnt_main(self):
        cot, _sequence, handed_out = self._merge_type_before_upgrade('gizmo')
        # As when a schema is named after the database user: current_schema() names it, while
        # main's tables are found further down the search path.
        with connections['default'].cursor() as cursor:
            cursor.execute('SHOW search_path')
            search_path = cursor.fetchone()[0]
            cursor.execute('CREATE SCHEMA co_test_user_schema')
            cursor.execute(f'SET search_path TO co_test_user_schema, {search_path}')
        self.addCleanup(self._drop_schema, 'co_test_user_schema', search_path)

        call_command('upgrade_custom_objects', verbosity=0, stdout=StringIO())

        self.assertEqual(self._create_in_main(cot).pk, handed_out + 1)

    def _drop_schema(self, schema, search_path):
        with connections['default'].cursor() as cursor:
            cursor.execute(f'SET search_path TO {search_path}')
            cursor.execute(f'DROP SCHEMA {schema}')

    def test_upgrade_leaves_main_id_sequence_ahead_of_ids(self):
        cot, sequence, _handed_out = self._merge_type_before_upgrade('gizmo')
        with connections['default'].cursor() as cursor:
            cursor.execute('SELECT setval(%s, 1000, false)', [sequence])

        out = StringIO()
        call_command('upgrade_custom_objects', verbosity=1, stdout=out)

        self.assertNotIn('id sequence', out.getvalue())
        self.assertEqual(self._create_in_main(cot).pk, 1000)

    def test_upgrade_shares_main_id_sequence_with_table_synced_before(self):
        branch = _provision_branch('Branch synced before', 'iterative', self.user)
        with event_tracking(self.request):
            cot = _create_type('gadget')
            first = _model(cot).objects.create(name='gadget-1')
        branch.sync(user=self.user, commit=True)

        # As a sync made the table before the upgrade: numbered from its own sequence, which
        # has handed out an id main hasn't.
        table = cot.get_database_table_name()
        with connections[branch.connection_name].cursor() as cursor:
            cursor.execute(f'ALTER TABLE {table} ALTER COLUMN id DROP DEFAULT')
            cursor.execute(
                f'ALTER TABLE {table} ALTER COLUMN id ADD GENERATED BY DEFAULT AS IDENTITY (START WITH {first.pk + 1})'
            )
        with activate_branch(branch), event_tracking(_make_request(self.user)):
            before = _model(cot).objects.create(name='gadget-before')
        self.assertEqual(before.pk, first.pk + 1)

        call_command('upgrade_custom_objects', verbosity=0, stdout=StringIO())

        with activate_branch(branch), event_tracking(_make_request(self.user)):
            after = _model(cot).objects.create(name='gadget-after')
        with event_tracking(self.request):
            in_main = _model(cot).objects.create(name='gadget-main')
        self.assertGreater(after.pk, before.pk)
        self.assertGreater(in_main.pk, after.pk)

        branch.merge(user=self.user, commit=True)
        self.assertEqual(
            sorted(_model(cot).objects.values_list('name', flat=True)),
            ['gadget-1', 'gadget-after', 'gadget-before', 'gadget-main'],
        )
