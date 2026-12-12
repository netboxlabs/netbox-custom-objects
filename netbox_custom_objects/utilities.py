import decimal
import re
import threading
import warnings
from contextlib import contextmanager

from django.apps import apps
from django.core.exceptions import FieldDoesNotExist
from django.db import DEFAULT_DB_ALIAS, connections
from django.db.models import Q, QuerySet, deletion
from django.db.models.deletion import Collector

from netbox_custom_objects.constants import APP_LABEL

__all__ = (
    'build_map_url',
    'deferred_constraints_flushed',
    'extract_cot_id_from_model_name',
    'flush_deferred_constraints',
    'generate_model',
    'get_viewname',
    'install_clear_cache_suppressor',
    'install_collector_patch',
    'is_branching_enabled',
    'predicate_field_ref',
    'restrict_to_viewable',
)


def is_branching_enabled():
    """
    True if netbox-branching is enabled (listed in PLUGINS), not merely installed.

    Check this before importing anything from netbox_branching: importing the package
    registers its request processor, which then runs on every request and job and fails
    when the plugin isn't enabled.
    """
    return apps.is_installed('netbox_branching')


_DEFER_CONSTRAINTS_SQL = 'SET CONSTRAINTS ALL DEFERRED'

# Deferrable constraints with pending checks that DDL on the given tables would trip
# over: those on the tables themselves, outgoing or incoming, and those on any table
# referenced by a FK constraint the DDL drops.  quote_ident() keeps to_regclass() from
# folding case, and from failing on a name that needs quoting.
_PENDING_CONSTRAINTS_SQL = """
    WITH rels AS (
        SELECT to_regclass(quote_ident(t)) AS oid FROM unnest(%s::text[]) AS t
        UNION
        SELECT c.confrelid
        FROM unnest(%s::text[], %s::text[]) AS d(t, col)
        JOIN pg_constraint c ON c.contype = 'f' AND c.conrelid = to_regclass(quote_ident(d.t))
        JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY(c.conkey) AND a.attname = d.col
    )
    SELECT quote_ident(n.nspname) || '.' || quote_ident(c.conname)
    FROM pg_constraint c
    JOIN pg_namespace n ON n.oid = c.connamespace
    WHERE c.condeferrable
      AND (c.conrelid IN (SELECT oid FROM rels) OR c.confrelid IN (SELECT oid FROM rels))
    ORDER BY 1
"""


def _pending_constraints_sql(connection, tables, dropped_fk_columns):
    """
    ``SET CONSTRAINTS ... IMMEDIATE`` for the constraints whose pending checks would
    block DDL on *tables*, or ``None`` if there are none.  See
    ``flush_deferred_constraints()``.
    """
    tables = list(dict.fromkeys(tables))
    dropped_fk_columns = list(dropped_fk_columns)
    with connection.cursor() as cursor:
        cursor.execute(
            _PENDING_CONSTRAINTS_SQL,
            [tables, [t for t, _ in dropped_fk_columns], [c for _, c in dropped_fk_columns]],
        )
        names = [row[0] for row in cursor.fetchall()]
    if not names:
        return None
    return f'SET CONSTRAINTS {", ".join(names)} IMMEDIATE'


def flush_deferred_constraints(schema_editor, tables, dropped_fk_columns=(), before_first_statement=False):
    """
    Run pending deferred constraint checks that would block DDL on *tables*, and defer
    them again afterwards.

    PostgreSQL rejects ALTER TABLE and DROP TABLE on a table with pending deferred
    trigger events, so DDL needs the constraints behind them set to IMMEDIATE first.
    That covers the deferrable constraints on *tables* in either direction: a row
    inserted into a table queues a check on its outgoing FKs, and a row deleted from it
    queues one on the FKs that reference it.  Dropping a FK constraint also alters the
    table it references, so *dropped_fk_columns* lists the ``(table, column)`` pairs
    whose FK constraints the DDL may drop; Django drops them whenever it alters a FK
    field, renames included.

    Checks on other tables stay deferred, so a branch merge can still insert rows ahead
    of the objects they reference while it changes an unrelated type.  Constraints go
    back to deferred once *schema_editor* has run its deferred SQL, as Django's own
    ``check_constraints()`` does.

    ``SET CONSTRAINTS ALL DEFERRED`` restores the default only because every deferrable
    constraint in NetBox and this plugin (Django's FKs, the through tables' target FKs)
    is ``INITIALLY DEFERRED``.  One declared ``DEFERRABLE INITIALLY IMMEDIATE`` would
    stay deferred for the rest of the transaction.  It doesn't name the constraints
    because the DDL may drop some of them.

    With *before_first_statement*, the checks wait until *schema_editor* executes its
    first statement, so a change that turns out to need no DDL doesn't run them.
    """
    if before_first_statement:
        execute = schema_editor.execute

        def flush_then_execute(*args, **kwargs):
            del schema_editor.execute
            flush_deferred_constraints(schema_editor, tables, dropped_fk_columns)
            return execute(*args, **kwargs)

        schema_editor.execute = flush_then_execute
        return
    sql = _pending_constraints_sql(schema_editor.connection, tables, dropped_fk_columns)
    if sql is None:
        return
    # No params, so a % in a constraint name isn't taken for a placeholder.
    schema_editor.execute(sql, params=None)
    if _DEFER_CONSTRAINTS_SQL not in schema_editor.deferred_sql:
        schema_editor.deferred_sql.append(_DEFER_CONSTRAINTS_SQL)


@contextmanager
def deferred_constraints_flushed(connection, tables, dropped_fk_columns=()):
    """
    Like ``flush_deferred_constraints()``, for DDL that runs in a savepoint and is
    rolled back, such as a probe.  Enter it outside the code that interprets the
    probe's IntegrityError, so a pending violation raises as itself rather than as
    the probe's failure.  Does nothing outside a transaction, where no checks can be
    pending and PostgreSQL ignores SET CONSTRAINTS with a warning.
    """
    sql = None
    if connection.in_atomic_block:
        sql = _pending_constraints_sql(connection, tables, dropped_fk_columns)
    if sql is None:
        yield
        return
    with connection.cursor() as cursor:
        cursor.execute(sql)
    try:
        yield
    finally:
        # A probe signals success by raising; the outer transaction is still usable
        # unless the error escaped the probe's savepoint.
        if not connection.needs_rollback:
            with connection.cursor() as cursor:
                cursor.execute(_DEFER_CONSTRAINTS_SQL)


def build_map_url(latitude, longitude):
    """
    Build a map URL for a latitude/longitude pair, mirroring NetBox core's handling.

    Uses NetBox's ``MAPS_URL`` configuration parameter (default Google Maps). If that
    value contains ``{lat}``/``{lon}`` placeholders they are substituted; otherwise the
    coordinates are appended as a comma-separated pair. Returns ``None`` when either
    coordinate is unset or no maps URL is configured.

    NetBox's own ``build_coords_url`` helper is used when available.
    COMPAT(netbox<4.6.2): replicate its (simple) behaviour locally.
    """
    if latitude is None or longitude is None:
        return None

    try:
        from netbox.config import get_config

        maps_url = get_config().MAPS_URL
    except (ImportError, AttributeError):
        maps_url = 'https://maps.google.com/?q='

    if not maps_url:
        return None

    try:
        from netbox.ui.utils import build_coords_url

        return build_coords_url(maps_url, latitude, longitude)
    except ImportError:
        if '{lat}' in maps_url or '{lon}' in maps_url:
            return maps_url.replace('{lat}', str(latitude)).replace('{lon}', str(longitude))
        return f'{maps_url}{latitude},{longitude}'


def polymorphic_m2m_field_names(model):
    """
    Names of *model*'s polymorphic multi-object fields.

    A custom manager backs these, not a registered Django relation, so they aren't in
    ``_meta`` and NetBox's automatic prefetching (by tables and serializers) misses them.
    ``prefetch_related()`` handles them, so callers add them themselves.
    """
    from extras.choices import CustomFieldTypeChoices

    return [
        info['name']
        for info in getattr(model, '_field_objects', {}).values()
        if info['field'].type == CustomFieldTypeChoices.TYPE_MULTIOBJECT and info['field'].is_polymorphic
    ]


# ---------------------------------------------------------------------------
# Thread-safe apps.clear_cache suppression
# ---------------------------------------------------------------------------
# Django's apps.register_model() calls apps.clear_cache(), which triggers our
# get_models() override → get_model() for every known COT → potential infinite
# recursion and spurious cache invalidations during dynamic model registration.
#
# Rather than monkey-patching the module-level apps.clear_cache attribute on
# every call (which is not thread-safe), we install *one* wrapper at startup
# and use a thread-local depth counter to suppress clear_cache per-thread.
# This means concurrent requests on other threads always see real cache
# invalidation behaviour — only the thread doing model registration is
# suppressed, and only for the duration of the critical window.
# ---------------------------------------------------------------------------


_suppress_tl = threading.local()  # thread-local suppression depth counter
_real_clear_cache = None  # set by install_clear_cache_suppressor()


def _wrapped_clear_cache():
    """apps.clear_cache replacement — skips if this thread is suppressing."""
    if getattr(_suppress_tl, 'depth', 0) > 0:
        return
    _real_clear_cache()


def install_clear_cache_suppressor():
    """Install the thread-aware wrapper on apps.clear_cache (idempotent).

    Must be called once from AppConfig.ready() before any dynamic model is
    registered.  Safe to call multiple times — subsequent calls are no-ops.

    Note: the idempotency check (``apps.clear_cache is _wrapped_clear_cache``)
    and the two-step assignment that follows are not atomic, so a concurrent
    second caller could store ``_wrapped_clear_cache`` itself in
    ``_real_clear_cache``, silently breaking suppression.  This is not a
    real-world risk because ``AppConfig.ready()`` is called by Django during
    single-threaded startup before any request threads are spawned.  If this
    function is ever moved out of ``ready()`` a proper lock will be needed.
    """
    global _real_clear_cache
    if apps.clear_cache is _wrapped_clear_cache:
        return  # already installed
    _real_clear_cache = apps.clear_cache
    apps.clear_cache = _wrapped_clear_cache


_real_related_objects = None


def _related_objects(self, related_model, related_fields, objs):
    """
    ``Collector.related_objects``, but matching custom objects by key rather than instance.

    With netbox-branching, main and each branch generate their own class for a custom
    object type, and Django keys relations by model label, so a relation's target class
    may belong to another context than the objects being deleted.  Filtering by instance
    then raises "Cannot query 'X': Must be 'TableNModel' instance."; filtering by the
    target field's values runs the same query without that class check.
    """
    if _type_absent_from_context(related_model):
        return related_model._base_manager.using(self.using).none()
    in_branch = self.using != DEFAULT_DB_ALIAS and _is_through_model(related_model)
    if self.using != DEFAULT_DB_ALIAS and _branch_lacks_table(self, related_model, related_fields, objs):
        return related_model._base_manager.using(self.using).none()
    model = objs.model if isinstance(objs, QuerySet) else type(objs[0]) if objs else None
    if model is None or not _is_custom_object_model(model):
        if in_branch and related_model._meta.db_table not in _own_tables(self):
            # The branch has no copy of the table: through the search path, its rows are main's.
            return related_model._base_manager.using(self.using).none()
        return _real_related_objects(self, related_model, related_fields, objs)
    if in_branch:
        # A branch's through rows of custom objects are deleted by _BranchThroughRows.
        return related_model._base_manager.using(self.using).none()
    return _related_by_key(self, related_model, related_fields, objs)


_real_candidate_relations = None


def _candidate_relations_to_delete(opts):
    """
    ``deletion.get_candidate_relations_to_delete()``, but in a branch being synced, the relations
    as the branch's classes for custom object types define them.

    A sync replays main's deletions in the branch through each type's class for the branch (see
    ``CustomObjectsPluginConfig.get_model()``).  Only main's classes are registered, and Django
    finds the relations to a class from the registered classes, so the relations to a branch's
    class are main's class's, and the relations from a type are its main class's fields.  Those
    can have columns or names the branch's table doesn't have yet, e.g. a field main added after
    the deletion, or one the branch renamed.  Each is swapped for the branch's own field, matched
    by id; a field the branch lacks can't point at anything in the branch.
    """
    relations = _real_candidate_relations(opts)
    if not is_branching_enabled():
        return relations
    from netbox_custom_objects.branching import syncing_active_branch

    if not syncing_active_branch():
        return relations
    model = opts.model
    if _is_custom_object_model(model) and getattr(model, '_context_branch_id', None) is not None:
        main_model = apps.all_models.get(APP_LABEL, {}).get(opts.model_name)
        if main_model is not None and main_model is not model:
            relations = _real_candidate_relations(main_model._meta)
    branch_relations = []
    for relation in relations:
        related_model = relation.related_model
        if not _is_custom_object_model(related_model) or getattr(related_model, '_context_branch_id', None) is not None:
            branch_relations.append(relation)
            continue
        field = _branch_field(related_model, relation.field)
        if field is not None:
            branch_relations.append(field.remote_field)
    return branch_relations


def _branch_field(main_model, field):
    """The field of the branch's class for *main_model*'s type that *field*, a relation of main's
    class, is, or None if the branch's class doesn't have it; see
    ``_candidate_relations_to_delete()``."""
    try:
        model = apps.get_model(main_model._meta.app_label, main_model._meta.model_name)
    except LookupError:
        return field
    if model is main_model:
        return field
    field_ids = [
        field_id
        for field_id, entry in (getattr(main_model, '_field_objects', None) or {}).items()
        if entry['name'] == field.name
    ]
    if field_ids:
        entry = (getattr(model, '_field_objects', None) or {}).get(field_ids[0])
        if entry is None:
            return None
        name = entry['name']
    else:
        name = field.name
    try:
        own_field = model._meta.get_field(name)
    except FieldDoesNotExist:
        return None
    if (
        own_field.is_relation
        and own_field.related_model is not None
        and own_field.related_model._meta.label == field.related_model._meta.label
    ):
        return own_field
    return None


def _through_source(model):
    """The custom object type class *model*, a through model, belongs to, or None."""
    try:
        source = model._meta.get_field('source').related_model
    except FieldDoesNotExist:
        return None
    return source if isinstance(source, type) else None


def _type_absent_from_context(related_model):
    """Whether *related_model*, a custom object or through model, is of a type built for another
    branch that the active context doesn't have; see ``models.type_absent_from_context()``."""
    from netbox_custom_objects.models import type_absent_from_context

    if _is_through_model(related_model):
        related_model = _through_source(related_model)
        if related_model is None:
            return False
    return _is_custom_object_model(related_model) and type_absent_from_context(related_model)


def _related_by_key(collector, related_model, related_fields, objs):
    """The rows of *related_model* whose *related_fields* point at *objs*, custom objects,
    matched by key; see ``_related_objects()``."""

    def keys(field):
        attname = field.target_field.attname
        if isinstance(objs, QuerySet):
            return objs.values_list(attname, flat=True)
        return [getattr(obj, attname) for obj in objs]

    predicate = Q.create(
        [(f'{field.name}__in', keys(field)) for field in related_fields],
        connector=Q.OR,
    )
    return related_model._base_manager.using(collector.using).filter(predicate)


def _own_tables(collector):
    """The tables in the schema of *collector*'s connection, looked up once per collector."""
    tables = collector.__dict__.get('_own_tables')
    if tables is None:
        from netbox_custom_objects.models import _own_table_names

        tables = collector._own_tables = _own_table_names(connections[collector.using])
    return tables


def _branch_relations(collector):
    """``{name: (relkind, columns)}`` of the custom object tables and views in the schema of
    *collector*'s branch connection, looked up once per collector."""
    relations = collector.__dict__.get('_branch_relations')
    if relations is None:
        relations = {}
        with connections[collector.using].cursor() as cursor:
            cursor.execute(
                """
                SELECT c.relname, c.relkind, a.attname
                FROM pg_catalog.pg_class c
                JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
                WHERE n.nspname = current_schema() AND c.relkind IN ('r', 'v')
                  AND starts_with(c.relname, 'custom_objects_')
                """
            )
            for name, relkind, column in cursor.fetchall():
                relations.setdefault(name, (relkind, set()))[1].add(column)
        collector._branch_relations = relations
    return relations


def _branch_lacks_table(collector, related_model, related_fields, objs):
    """
    In a branch, whether the deletion must skip *related_model*'s table because the branch's
    schema doesn't match it.

    Only main's custom object classes are registered, so the relations a deletion follows can
    be main's, for a type or field the branch doesn't have, or has changed.  Through the search
    path, a table the branch lacks is main's: the deletion, and core's change logging, which
    follows the same relations, would change main's rows.  For such a table, ``delete()`` puts
    an empty view under its name in the branch's schema (see ``models.shadow_main_tables()``),
    and the deletion skips it: nothing in it is the branch's.  If the branch has the table but
    not every column main's class reads, ``delete()`` refuses the deletion, which would otherwise
    fail on the missing column.

    For a through model, its source type's table is checked too: core's change logging reads
    it through main's class to remove the deleted object from the field.  Where the deletion
    isn't logged, e.g. in a sync, only the rows pointing at *objs* are read, so only those
    count.
    """
    models = []
    if _is_through_model(related_model):
        source = _through_source(related_model)
        models = [related_model]
        if source is not None and _is_custom_object_model(source):
            models.append(source)
    elif _is_custom_object_model(related_model):
        models = [related_model]

    skip = False
    conflicts = {}
    for model in models:
        table = model._meta.db_table
        columns = {field.column for field in model._meta.local_concrete_fields}
        relkind, own_columns = _branch_relations(collector).get(table, (None, set()))
        missing = columns - own_columns
        if relkind == 'r':
            if missing:
                conflicts[table] = (model, sorted(missing))
            continue
        if relkind is None and _definition_exempt(model):
            # The branch has every type and field main has, and those main created after the
            # branch have no table here: their rows are main's, in the branch as elsewhere.
            continue
        # No table, or a view made earlier: an empty one, or one under a renamed through table's
        # old name, whose rows the custom objects' own deletion handles.  An empty one missing a
        # column main has added since is replaced.
        if relkind is None or missing:
            collector.__dict__.setdefault('_branch_shadows', {})[table] = model
        skip = skip or model is related_model
    if skip:
        return True
    if conflicts and not _change_logging_active():
        # Core's change logging reads every table above through main's class.  Without it, e.g.
        # in a sync, the deletion reads only *related_model*'s rows that point at *objs*, and
        # the query for them only the columns that point.
        conflicts = {table: conflict for table, conflict in conflicts.items() if conflict[0] is related_model}
        if conflicts and not _branch_rows_point_at(collector, related_model, related_fields, objs):
            return True
    if not conflicts:
        return False
    collector.__dict__.setdefault('_branch_schema_conflicts', {}).update(conflicts)
    return True


def _change_logging_active():
    """Whether core's change logging records the deletion, which follows its relations."""
    from netbox.context import current_request

    return current_request.get() is not None


def _definition_exempt(model):
    """Whether netbox-branching exempts the definition of *model*'s type or field, so the branch
    reads it from main."""
    from netbox_custom_objects.models import exempt_schema_models

    exempt = exempt_schema_models()
    if 'netbox_custom_objects.customobjecttype' in exempt:
        return True
    return _is_through_model(model) and 'netbox_custom_objects.customobjecttypefield' in exempt


def _branch_rows_point_at(collector, related_model, related_fields, objs):
    """Whether rows in the branch's table of *related_model* point at *objs* through
    *related_fields*, any of whose columns the table may lack."""
    _relkind, own_columns = _branch_relations(collector).get(related_model._meta.db_table, (None, set()))
    related_fields = [field for field in related_fields if field.column in own_columns]
    if not related_fields:
        return False
    model = objs.model if isinstance(objs, QuerySet) else type(objs[0]) if objs else None
    if model is None:
        return False
    if _is_custom_object_model(model):
        rows = _related_by_key(collector, related_model, related_fields, objs)
    else:
        rows = _real_related_objects(collector, related_model, related_fields, objs)
    return rows.exists()


def _branch_is_syncing():
    """True if the active branch is being synced, i.e. main's changes are being replayed in it."""
    from netbox_branching.choices import BranchStatusChoices
    from netbox_branching.contextvars import active_branch
    from netbox_branching.models import Branch

    branch = active_branch.get()
    return branch is not None and Branch.objects.filter(pk=branch.pk, status=BranchStatusChoices.SYNCING).exists()


def _prepare_branch_deletion(collector):
    """Refuse or prepare a branch's deletion, as ``_branch_lacks_table()`` found."""
    conflicts = collector.__dict__.get('_branch_schema_conflicts')
    if conflicts:
        from netbox_custom_objects.models import BranchSchemaDiffers

        raise BranchSchemaDiffers(conflicts, syncing=_branch_is_syncing())
    shadows = collector.__dict__.get('_branch_shadows')
    if shadows:
        from netbox_custom_objects.models import shadow_main_tables

        shadow_main_tables(connections[collector.using], shadows)


class _BranchThroughRows:
    """
    A ``Collector.fast_deletes`` entry that deletes the through rows of the custom objects
    being deleted in a branch (see ``models.delete_branch_through_rows()``).

    The collector runs fast deletes after the ``pre_delete`` signals, so their handlers still
    see the rows, and before deleting the objects, so the rows are gone before the FK
    constraints are checked, even if a schema change earlier in the transaction made them
    immediate.  Returns 0, so the rows aren't counted in the collector's result.
    """

    def __init__(self, objects):
        self.objects = objects

    def _raw_delete(self, using):
        from netbox_custom_objects.models import delete_branch_through_rows

        delete_branch_through_rows(self.objects, connections[using])
        return 0


def _check_protection_first(real_delete):
    """
    Wrap a collector's ``delete()`` in ``polymorphic_on_delete()``.  That refuses the deletion if
    a polymorphic Object field protects one of the objects, at the same point Django refuses a
    deletion that a real foreign key protects: before any signal is sent or the deletion's
    transaction starts.  It also looks up, once, the polymorphic fields the deletion's
    ``pre_delete`` handler needs, and in a branch adds the custom objects' through rows to the
    deletion (see ``_BranchThroughRows``).
    """

    def delete(self):
        if getattr(self, '_polymorphic_on_delete_prepared', False):
            return real_delete(self)
        from netbox_custom_objects.models import polymorphic_on_delete

        self._polymorphic_on_delete_prepared = True
        if self.using != DEFAULT_DB_ALIAS:
            _prepare_branch_deletion(self)
            objects = {
                model: {obj.pk for obj in objs} for model, objs in self.data.items() if _is_custom_object_model(model)
            }
            if objects:
                self.fast_deletes.append(_BranchThroughRows(objects))
        with polymorphic_on_delete(self.data):
            return real_delete(self)

    delete.checks_polymorphic_protection = True
    return delete


def install_collector_patch():
    """Install the custom-object-aware ``Collector.related_objects``, and the polymorphic
    protection check in ``Collector.delete()`` (idempotent).

    NetBox's own collector opens its transaction in its ``delete()`` before calling Django's, so
    the check wraps that one too where it exists.

    Like ``install_clear_cache_suppressor()``, called once from AppConfig.ready().
    """
    global _real_candidate_relations, _real_related_objects
    if Collector.related_objects is not _related_objects:
        _real_related_objects = Collector.related_objects
        Collector.related_objects = _related_objects
    if deletion.get_candidate_relations_to_delete is not _candidate_relations_to_delete:
        _real_candidate_relations = deletion.get_candidate_relations_to_delete
        deletion.get_candidate_relations_to_delete = _candidate_relations_to_delete

    collectors = [Collector]
    try:
        from netbox.models.deletion import CustomCollector

        collectors.append(CustomCollector)
    except ImportError:
        pass
    for collector in collectors:
        real_delete = collector.__dict__.get('delete')
        if real_delete is not None and not getattr(real_delete, 'checks_polymorphic_protection', False):
            collector.delete = _check_protection_first(real_delete)


def _is_through_model(model):
    """True if *model* is a custom object type's through model."""
    return model._meta.app_label == APP_LABEL and model._meta.model_name.startswith('through_')


def _is_custom_object_model(model):
    """True if *model* is a generated custom object model (``Table<id>Model``)."""
    return model._meta.app_label == APP_LABEL and extract_cot_id_from_model_name(model._meta.model_name) is not None


@contextmanager
def _suppress_clear_cache():
    """Context manager: suppress apps.clear_cache() in the current thread.

    Reentrant — uses a depth counter so nested calls don't prematurely
    re-enable the real clear_cache before the outermost block exits.

    Private: callers outside this module should use generate_model() or
    install_clear_cache_suppressor() rather than reaching for this directly.
    """
    _suppress_tl.depth = getattr(_suppress_tl, 'depth', 0) + 1
    try:
        yield
    finally:
        _suppress_tl.depth -= 1


# Internal model names for custom object types follow the pattern "table<id>model"
# (e.g. "table3model" for CustomObjectType with pk=3).
_COT_MODEL_RE = re.compile(r'^table(\d+)model$')


def predicate_field_ref(value):
    """
    Return the field a constraint predicate's value refers to (``{"field": <field>}``),
    or None for a literal value.
    """
    if isinstance(value, dict) and value.keys() == {'field'}:
        return value['field']
    return None


def normalize_bound(value):
    """A stored validation bound without trailing zeros: 0.5 rather than 0.5000, and 5 rather than 5.0000."""
    if not isinstance(value, decimal.Decimal) or not value.is_finite():
        return value
    if value == value.to_integral_value():
        return value.quantize(decimal.Decimal(1))
    return value.normalize()


def format_bound(value):
    """A validation bound as people write it, for messages and tables."""
    return '' if value is None else str(normalize_bound(value))


def extract_cot_id_from_model_name(model_name: str) -> str | None:
    """
    Extract the CustomObjectType primary key from an internal model name.

    Internal model names follow the pattern ``table<id>model`` (e.g. ``table3model``
    for CustomObjectType pk=3).  Returns the id as a string, or ``None`` if the name
    does not match the pattern.

    Use this instead of chained ``.replace("table", "").replace("model", "")`` calls,
    which corrupt model names that contain "table" or "model" as substrings.
    """
    m = _COT_MODEL_RE.match(model_name)
    return m.group(1) if m else None


def get_viewname(model, action=None, rest_api=False):
    """
    Return the view name for the given model and action, if valid.

    :param model: The model or instance to which the view applies
    :param action: A string indicating the desired action (if any); e.g. "add" or "list"
    :param rest_api: A boolean indicating whether this is a REST API view
    """
    is_plugin = True
    app_label = APP_LABEL
    model_name = 'customobject'

    if rest_api:
        viewname = f'{app_label}-api:{model_name}'
        if is_plugin:
            viewname = f'plugins-api:{viewname}'
        if action:
            viewname = f'{viewname}-{action}'

    else:
        viewname = f'{app_label}:{model_name}'
        if is_plugin:
            viewname = f'plugins:{viewname}'
        if action:
            viewname = f'{viewname}_{action}'

    return viewname


def generate_model(*args, **kwargs):
    """
    Create a model.
    """
    # Suppress RuntimeWarning about model already being registered
    # TODO: Remove this once we have a better way to handle model registration
    with warnings.catch_warnings():
        warnings.filterwarnings('ignore', category=RuntimeWarning, message='.*was already registered.*')

        # Suppress apps.clear_cache during model type() creation to avoid
        # invalidating the app registry cache on every dynamic model build.
        with _suppress_clear_cache():
            model = type(*args, **kwargs)

    return model


def visible_custom_object_type_ids(user):
    """
    Return the ids of the Custom Object Types whose definitions ``user`` may see.

    A type is visible to a user who may view the type itself (the
    ``CustomObjectType`` record, constraints included) or the objects of that type:
    anyone who can read the objects needs the type's structure to query them.
    Superuser, ``EXEMPT_VIEW_PERMISSIONS`` and anonymous handling are left to
    ``restrict()`` and ``has_perm()``, as in core.
    """
    from django.contrib.auth.models import AnonymousUser

    from netbox_custom_objects.models import CustomObjectType

    user = user or AnonymousUser()
    all_ids = set(CustomObjectType.objects.values_list('pk', flat=True))
    if getattr(user, 'is_superuser', False):
        return frozenset(all_ids)
    visible = set(CustomObjectType.objects.restrict(user, 'view').values_list('pk', flat=True))
    for pk in all_ids - visible:
        model_name = CustomObjectType.get_table_model_name(pk).lower()
        if user.has_perm(f'{APP_LABEL}.view_{model_name}'):
            visible.add(pk)
    return frozenset(visible)


def restrict_to_viewable(user, objects):
    """
    Return the subset of ``objects`` the user may view, preserving order.

    The top-level query restricts the custom objects themselves, but the objects
    reached through their relationship fields are *not* covered by that check, so
    each one must be gated here or the field would leak objects the user cannot
    see.  Used for both single- and multi-object fields so the permission rule
    lives in one place; batches the check to one query per distinct model rather
    than one ``.exists()`` per object (an N+1 explosion on multi-object fields):
    the related objects are grouped by model and each model's permission-restricted
    queryset is evaluated once with ``pk__in``.

    The user (anonymous or ``None`` included) is passed straight to the model
    manager's ``restrict(user, "view")``, mirroring NetBox's
    ``BaseObjectType.get_queryset`` — superuser bypass, ``EXEMPT_VIEW_PERMISSIONS``
    and anonymous handling are all left to ``restrict``.  Models whose manager has
    no ``restrict`` (not permission-aware) are treated as all-viewable.
    """
    objects = [obj for obj in objects if obj is not None]
    if not objects:
        return []
    if getattr(user, 'is_superuser', False):
        return objects

    # sentinel meaning "model isn't permission-aware → all allowed".
    allowed_by_model = {}
    by_model = {}
    for obj in objects:
        by_model.setdefault(type(obj), []).append(obj)
    for model, model_objs in by_model.items():
        manager = getattr(model, '_default_manager', None)
        if manager is None or not hasattr(manager, 'restrict'):
            allowed_by_model[model] = None
            continue
        pks = [obj.pk for obj in model_objs]
        allowed_by_model[model] = set(manager.restrict(user, 'view').filter(pk__in=pks).values_list('pk', flat=True))

    return [obj for obj in objects if (allowed_by_model[type(obj)] is None or obj.pk in allowed_by_model[type(obj)])]
