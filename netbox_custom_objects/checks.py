"""Django system checks.

Enforces conditional version floors that PluginConfig's static
``min_version``/``max_version`` can't express: when netbox-branching is
installed, it must be netbox-branching 2.0 or later, which itself needs
NetBox 4.8.

Users who never install netbox-branching keep the broader compatibility
window declared by PluginConfig.
"""

from importlib.util import find_spec

from django.apps import apps
from django.conf import settings
from django.core.checks import Error, Tags, Warning, register
from django.db import DEFAULT_DB_ALIAS, connections
from packaging.version import InvalidVersion, Version

from netbox.plugins import get_plugin_config
from netbox_custom_objects.constants import RESERVED_FIELD_NAMES
from netbox_custom_objects.utilities import is_branching_enabled

# Version floors enforced only when netbox-branching is installed.
# COMPAT(netbox<4.8.0): once min_version reaches this floor, remove this constant and
# the NetBox version check (E001) in check_branching_compatibility().
REQUIRED_NETBOX_VERSION_FOR_BRANCHING = '4.8.0'
REQUIRED_BRANCHING_VERSION = '2.0.0'


def _branching_has_backends():
    """Whether the installed netbox-branching is 2.0 or later.

    Told by its pluggable backends, which 2.0 introduced, rather than by its version: a
    checkout of its development branch still reports the last 1.x version.
    """
    try:
        return find_spec('netbox_branching.backends') is not None
    except ModuleNotFoundError:
        return False


@register()
def check_branching_compatibility(app_configs, **kwargs):
    """Enforce branching-only version floors; no-op without netbox-branching."""
    if not is_branching_enabled():
        return []

    errors = []

    try:
        netbox_version = Version(settings.RELEASE.version)
        if netbox_version < Version(REQUIRED_NETBOX_VERSION_FOR_BRANCHING):
            errors.append(
                Error(
                    f'netbox-custom-objects requires NetBox >= {REQUIRED_NETBOX_VERSION_FOR_BRANCHING} '
                    f'when netbox-branching is installed (detected {netbox_version}).',
                    hint='Upgrade NetBox, or remove netbox-branching from PLUGINS '
                    'if you do not need branching support for custom objects.',
                    id='netbox_custom_objects.E001',
                )
            )
    except (AttributeError, InvalidVersion):
        pass  # settings.RELEASE missing/unparsable — other checks surface it

    if not _branching_has_backends():
        errors.append(
            Error(
                f'netbox-custom-objects requires netbox-branching >= {REQUIRED_BRANCHING_VERSION}.',
                hint=f'Upgrade with: pip install "netboxlabs-netbox-branching>={REQUIRED_BRANCHING_VERSION}"',
                id='netbox_custom_objects.E002',
            )
        )

    return errors


@register()
def check_related_tabs_registration(app_configs, **kwargs):
    """Re-surface a swallowed register_tabs() failure as a startup warning.

    ``CustomObjectsPluginConfig.ready`` logs and swallows any exception from
    registering the combined "Custom Objects" related tab so it can't break
    NetBox startup.  This check turns that otherwise-invisible failure into a
    warning in ``manage.py check``.
    """
    try:
        app_config = apps.get_app_config('netbox_custom_objects')
    except LookupError:
        return []

    error = getattr(app_config, '_register_tabs_error', None)
    if not error:
        return []

    return [
        Warning(
            f'The combined "Custom Objects" related tab failed to register at startup '
            f'and will not appear on object detail pages ({error}).',
            hint='Resolve the underlying error (full traceback is in the NetBox log) and restart NetBox.',
            id='netbox_custom_objects.W002',
        )
    ]


@register()
def check_multiobject_display_setting(app_configs, **kwargs):
    """Warn if max_multiobject_display isn't a positive int (the accessor falls back to 3)."""
    value = get_plugin_config('netbox_custom_objects', 'max_multiobject_display')
    if isinstance(value, int) and value >= 1:
        return []
    return [
        Warning(
            f'PLUGINS_CONFIG max_multiobject_display must be a positive integer (got {value!r}); using the default 3.',
            hint="Set 'max_multiobject_display' to a positive integer under PLUGINS_CONFIG['netbox_custom_objects'].",
            id='netbox_custom_objects.W003',
        )
    ]


@register()
def check_exempt_schema_models(app_configs, **kwargs):
    """Warn if netbox-branching exempts the type, field or constraint model, which earlier docs recommended."""
    from netbox_custom_objects.models import exempt_schema_models

    exempt = exempt_schema_models()
    if not exempt:
        return []
    return [
        Warning(
            f"netbox-branching's exempt_models includes {', '.join(exempt)}, so schema changes to these "
            'models are refused while a branch is active.',
            hint="Remove the Custom Objects models from PLUGINS_CONFIG['netbox_branching']['exempt_models'].",
            id='netbox_custom_objects.W004',
        )
    ]


@register(Tags.database)
def check_reserved_field_names(app_configs, databases=None, **kwargs):
    """Warn about existing fields that use reserved names."""
    if DEFAULT_DB_ALIAS not in (databases or ()):
        return []
    from netbox_custom_objects.models import CustomObjectTypeField

    # Checks run before migrations: skip a fresh install, and select only columns the initial migration created
    if CustomObjectTypeField._meta.db_table not in connections[DEFAULT_DB_ALIAS].introspection.table_names():
        return []
    fields = (
        CustomObjectTypeField.objects.using(DEFAULT_DB_ALIAS)
        .filter(name__in=RESERVED_FIELD_NAMES)
        .order_by('custom_object_type__name', 'name')
        .values_list('custom_object_type__name', 'name')
    )
    return [
        Warning(
            f'Custom Object Type "{type_name}" has a field named "{field_name}", which is reserved.',
            hint='See "Reserved Field Names" in the Custom Objects upgrade documentation.',
            id='netbox_custom_objects.W005',
        )
        for type_name, field_name in fields
    ]
