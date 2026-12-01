"""
Tests for the plugin's system checks (``netbox_custom_objects.checks``).

Most checks are pure logic, so their tests mock the inputs and use ``SimpleTestCase``.
The reserved field name check reads the database and uses ``TestCase``.
"""

import unittest
from importlib.metadata import PackageNotFoundError
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch

from django.conf import settings
from django.core.management import call_command
from django.db import DEFAULT_DB_ALIAS, connections
from django.test import SimpleTestCase, TestCase, override_settings

from netbox_custom_objects import checks
from netbox_custom_objects.utilities import is_branching_enabled

from .base import CustomObjectsTestCase


def _run(*, branching_installed=True, netbox_version='4.6.2', branching_version='1.0.4'):
    """Invoke the check with each input mocked.

    ``netbox_version`` / ``branching_version`` may be a version string, or an
    Exception instance/class to simulate the failure paths (a missing
    ``settings.RELEASE``, an unparsable version, or ``PackageNotFoundError``).
    """
    # With no RELEASE attribute, accessing settings.RELEASE raises AttributeError.
    release = SimpleNamespace(version=netbox_version) if isinstance(netbox_version, str) else None

    def fake_pkg_version(_name):
        if isinstance(branching_version, str):
            return branching_version
        raise branching_version  # Exception instance or class

    settings_stub = SimpleNamespace()
    if release is not None:
        settings_stub.RELEASE = release

    with (
        patch.object(checks.apps, 'is_installed', return_value=branching_installed),
        patch.object(checks, 'settings', settings_stub),
        patch.object(checks, '_pkg_version', fake_pkg_version),
    ):
        return checks.check_branching_compatibility(app_configs=None)


def _ids(errors):
    return {e.id for e in errors}


class CheckBranchingCompatibilityTestCase(SimpleTestCase):
    def test_no_branching_is_noop(self):
        """Without netbox-branching installed, the check returns no messages."""
        self.assertEqual(_run(branching_installed=False), [])

    def test_both_versions_satisfied(self):
        """Versions at the floor produce no errors."""
        self.assertEqual(_run(netbox_version='4.6.2', branching_version='1.0.4'), [])

    def test_newer_versions_satisfied(self):
        self.assertEqual(_run(netbox_version='4.7.0', branching_version='1.1.0'), [])

    def test_netbox_too_old(self):
        errors = _run(netbox_version='4.6.1', branching_version='1.0.4')
        self.assertEqual(_ids(errors), {'netbox_custom_objects.E001'})

    def test_branching_too_old(self):
        errors = _run(netbox_version='4.6.2', branching_version='1.0.3')
        self.assertEqual(_ids(errors), {'netbox_custom_objects.E002'})

    def test_both_too_old(self):
        errors = _run(netbox_version='4.5.0', branching_version='0.9.0')
        self.assertEqual(_ids(errors), {'netbox_custom_objects.E001', 'netbox_custom_objects.E002'})

    def test_missing_release_skips_netbox_check(self):
        """A missing settings.RELEASE skips E001 but still evaluates branching."""
        errors = _run(netbox_version=AttributeError, branching_version='1.0.3')
        self.assertEqual(_ids(errors), {'netbox_custom_objects.E002'})

    def test_unparsable_netbox_version_skips_netbox_check(self):
        errors = _run(netbox_version='not-a-version', branching_version='1.0.4')
        self.assertEqual(errors, [])

    def test_unresolvable_branching_version_warns(self):
        """An installed-but-unmeasurable branching dist warns rather than passing silently."""
        errors = _run(netbox_version='4.6.2', branching_version=PackageNotFoundError())
        self.assertEqual(_ids(errors), {'netbox_custom_objects.W001'})


class CheckRelatedTabsRegistrationTestCase(SimpleTestCase):
    """The check reads ``_register_tabs_error`` off the plugin's app config."""

    def _run(self, error):
        app_config = SimpleNamespace(_register_tabs_error=error)
        with patch.object(checks.apps, 'get_app_config', return_value=app_config):
            return checks.check_related_tabs_registration(app_configs=None)

    def test_no_error_is_noop(self):
        """Successful (or skipped) registration records no error -> no warning."""
        self.assertEqual(self._run(None), [])

    def test_error_warns(self):
        """A recorded failure produces W002 with the cause in the message."""
        errors = self._run('ImportError: boom')
        self.assertEqual(_ids(errors), {'netbox_custom_objects.W002'})
        self.assertIn('boom', errors[0].msg)

    def test_missing_app_config_is_noop(self):
        """A LookupError from get_app_config is tolerated, not raised."""
        with patch.object(checks.apps, 'get_app_config', side_effect=LookupError):
            self.assertEqual(checks.check_related_tabs_registration(app_configs=None), [])


@unittest.skipUnless(is_branching_enabled(), 'netbox-branching is not installed')
class CheckExemptSchemaModelsTestCase(SimpleTestCase):
    def test_no_exempt_models_is_noop(self):
        self.assertEqual(checks.check_exempt_schema_models(app_configs=None), [])

    def test_exempt_models_warn(self):
        models = ['netbox_custom_objects.customobjecttype', 'netbox_custom_objects.customobjecttypefield']
        plugins_config = {**settings.PLUGINS_CONFIG}
        plugins_config['netbox_branching'] = {**plugins_config.get('netbox_branching', {}), 'exempt_models': models}
        with override_settings(PLUGINS_CONFIG=plugins_config):
            errors = checks.check_exempt_schema_models(app_configs=None)
        self.assertEqual(_ids(errors), {'netbox_custom_objects.W004'})
        self.assertIn(', '.join(models), errors[0].msg)


class CheckReservedFieldNamesTestCase(CustomObjectsTestCase, TestCase):
    @classmethod
    def setUpTestData(cls):
        cot = cls.create_custom_object_type(name='legacy', slug='legacy')
        # Simulate a field created before the name was reserved
        cls.create_custom_object_type_field(cot, name='url', type='url')
        cls.create_custom_object_type_field(cot, name='website', type='url')

    def test_reserved_name_warns(self):
        warnings = checks.check_reserved_field_names(app_configs=None, databases=[DEFAULT_DB_ALIAS])
        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0].id, 'netbox_custom_objects.W005')
        self.assertIn('"legacy"', warnings[0].msg)
        self.assertIn('"url"', warnings[0].msg)

    def test_runs_only_with_a_database(self):
        """Only commands that select a database report reserved field names."""
        with_database, without_database = StringIO(), StringIO()
        call_command('check', databases=[DEFAULT_DB_ALIAS], stdout=StringIO(), stderr=with_database)
        call_command('check', stdout=StringIO(), stderr=without_database)
        self.assertIn('netbox_custom_objects.W005', with_database.getvalue())
        self.assertNotIn('netbox_custom_objects.W005', without_database.getvalue())

    def test_missing_table_is_noop(self):
        """A fresh install's migrate runs the checks before it creates the tables."""
        with patch.object(connections[DEFAULT_DB_ALIAS].introspection, 'table_names', return_value=[]):
            self.assertEqual(checks.check_reserved_field_names(app_configs=None, databases=[DEFAULT_DB_ALIAS]), [])
