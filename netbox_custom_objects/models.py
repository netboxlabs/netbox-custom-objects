import contextvars
import copyreg
import decimal
import functools
import logging
import re
import threading
from contextlib import contextmanager, suppress
from datetime import date, datetime

from django.apps import apps
from django.conf import settings

# from django.contrib.contenttypes.management import create_contenttypes
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.contrib.postgres.fields import ArrayField
from django.core.exceptions import FieldDoesNotExist, ObjectDoesNotExist
from django.core.validators import MinValueValidator, RegexValidator, ValidationError
from django.db import DEFAULT_DB_ALIAS, IntegrityError, connection, connections, models, router, transaction
from django.db.models import F, Max, ProtectedError, Q
from django.db.models.base import ModelBase
from django.db.models.fields.related import ForeignKey, ManyToManyField
from django.db.models.fields.related_descriptors import ReverseManyToOneDescriptor
from django.db.models.functions import Lower
from django.db.models.signals import m2m_changed, post_save, pre_delete
from django.db.utils import OperationalError, ProgrammingError
from django.dispatch import receiver
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from jinja2 import TemplateError as _JinjaTemplateError
from jinja2 import Undefined as _JinjaUndefined
from jinja2 import meta as _jinja_meta
from jinja2.sandbox import SandboxedEnvironment as _JinjaSandbox
from packaging.version import InvalidVersion, Version

from core.choices import ObjectChangeActionChoices
from core.models import ObjectChange, ObjectType
from core.models.object_types import ObjectTypeManager
from core.signals import _signals_received
from dcim.fields import MACAddressField
from extras.choices import (
    CustomFieldFilterLogicChoices,
    CustomFieldTypeChoices,
    CustomFieldUIEditableChoices,
    CustomFieldUIVisibleChoices,
)
from extras.data import CHOICE_SETS
from extras.models import ConfigContext, ConfigContextModel, CustomField, CustomFieldChoiceSet
from extras.models.customfields import SEARCH_TYPES
from extras.utils import is_taggable, run_validators
from netbox.config import get_config
from netbox.context import current_request
from netbox.models import BaseModel, ChangeLoggedModel, NetBoxModel
from netbox.models.features import (
    BookmarksMixin,
    ChangeLoggingMixin,
    CloningMixin,
    ContactsMixin,
    CustomLinksMixin,
    CustomValidationMixin,
    EventRulesMixin,
    ExportTemplatesMixin,
    JournalingMixin,
    NotificationsMixin,
    TagsMixin,
    get_model_features,
)
from netbox.models.mixins import OwnerMixin
from netbox.plugins import get_plugin_config
from netbox.registry import registry
from netbox.search import FieldTypes, SearchIndex
from netbox_custom_objects.choices import (
    ArrayElementTypeChoices,
    ConstraintLookupChoices,
    ConstraintTypeChoices,
    CustomObjectFieldTypeChoices,
    ObjectFieldOnDeleteChoices,
)
from netbox_custom_objects.constants import (
    APP_LABEL,
    ARRAY_DECIMAL_PLACES,
    CONFIG_CONTEXT_DIMENSION_FIELDS,
    DISPLAY_EXPRESSION_SEARCH_WEIGHT,
    RESERVED_FIELD_NAMES,
    VALIDATION_BOUND_DECIMAL_PLACES,
    VALIDATION_BOUND_FRACTIONAL_DIGITS,
    VALIDATION_BOUND_MAX_DIGITS,
)
from netbox_custom_objects.field_types import (
    FIELD_TYPE_CLASS,
    PolymorphicMultiObjectReverseDescriptor,
    PolymorphicObjectReverseDescriptor,
    _PolymorphicReverseDescriptor,
    _safe_pg_identifier,
    bind_for_ddl,
    format_array_value,
    safe_table_name,
)
from netbox_custom_objects.jobs import ReindexCustomObjectTypeJob
from netbox_custom_objects.mixin_migration import heal_unmasked_fields
from netbox_custom_objects.utilities import (
    _is_custom_object_model,
    _is_through_model,
    _suppress_clear_cache,
    _through_source,
    deferred_constraints_flushed,
    extract_cot_id_from_model_name,
    flush_deferred_constraints,
    format_bound,
    generate_model,
    is_branching_enabled,
    predicate_field_ref,
)
from utilities.data import deepmerge, get_config_value_ci
from utilities.datetime import datetime_from_timestamp
from utilities.exceptions import AbortRequest
from utilities.object_types import object_type_name
from utilities.querysets import RestrictedQuerySet
from utilities.serialization import deserialize_object as _deserialize_object
from utilities.string import title
from utilities.validators import ColorValidator, validate_regex

logger = logging.getLogger(__name__)


_MISSING = object()


def _can_claim_related_name(target_cls, name, polymorphic):
    """Return True if a custom object field may install its reverse accessor as *target_cls.name*.

    Reverse accessors are installed with a plain setattr() (Django's E302/E303 clash checks
    never run for dynamic models), so anything already on the class would be silently
    replaced process-wide (e.g. related_name="save" clobbering Site.save).  The name is
    claimable only if it is unused or held by an accessor a custom object field installed;
    conflicts between live custom object fields are caught by the related_name uniqueness
    checks.  Polymorphic fields may replace only polymorphic descriptors, because the
    polymorphic wiring paths refuse to replace anything else.
    """
    existing = getattr(target_cls, name, _MISSING)
    if existing is _MISSING:
        return True
    if isinstance(existing, _PolymorphicReverseDescriptor):
        return True
    if polymorphic:
        return False
    return _reverse_accessor_owner(existing) is not None


def _reverse_accessor_owner(descriptor):
    """Return the generated model whose non-polymorphic field installed *descriptor*, or None."""
    # ManyToManyDescriptor subclasses ReverseManyToOneDescriptor; exclude its forward side.
    if not isinstance(descriptor, ReverseManyToOneDescriptor) or not getattr(descriptor, 'reverse', True):
        return None
    # Only generated Table<id>Model relations qualify: static plugin models share APP_LABEL
    # (e.g. CustomObjectTypeField.choice_set -> CustomFieldChoiceSet.choices_for_object_type).
    owner = descriptor.rel.field.model
    return owner if _is_custom_object_model(owner) else None


def _reverse_accessors(model):
    """Return (target model label, accessor name) pairs for *model*'s object fields.

    Labels support unresolved targets and remain stable across model regeneration.
    """
    field_names = {entry['name'] for entry in getattr(model, '_field_objects', {}).values()}
    accessors = set()
    for field in (*model._meta.local_fields, *model._meta.local_many_to_many):
        if field.name not in field_names or field.remote_field is None or field.remote_field.hidden:
            continue
        target = field.remote_field.model
        if isinstance(target, str):
            label = model._meta.label if target == 'self' else target
            if '.' not in label:
                label = f'{model._meta.app_label}.{label}'
        else:
            # Django sets an object field's accessor on the target's concrete model, which isn't
            # the target for a proxy; a multi-object field's goes on the target itself.
            if not field.many_to_many:
                target = target._meta.concrete_model
            label = target._meta.label
        accessors.add((label.lower(), field.remote_field.get_accessor_name()))
    return accessors


def _retract_reverse_accessors(cot_id, accessors, branch_id=None):
    """Remove listed accessors still owned by *cot_id* in the given branch context (main by default).

    In a branch, only accessors on that branch's own custom object classes are considered.
    The caller must hold ``CustomObjectType._global_lock``.
    """
    for label, name in accessors:
        app_label, model_name = label.split('.')
        if branch_id is None:
            target_cls = apps.all_models.get(app_label, {}).get(model_name)
        else:
            target_id = extract_cot_id_from_model_name(model_name) if app_label == APP_LABEL else None
            target_cls = None if target_id is None else CustomObjectType.get_cached_model(int(target_id), branch_id)
        if target_cls is None:
            continue
        owner = _reverse_accessor_owner(target_cls.__dict__.get(name))
        if (
            owner is not None
            and owner.custom_object_type_id == cot_id
            and getattr(owner, '_context_branch_id', None) == branch_id
        ):
            delattr(target_cls, name)


class UniquenessConstraintTestError(Exception):
    """Custom exception used to signal successful uniqueness constraint test."""

    pass


def _own_schemas_sql(conn):
    """SQL condition on ``schemaname`` matching *conn*'s own schemas.

    For a branch's connection, only the branch's schema counts: its search_path
    falls through to main, so ``introspection.table_names()`` would report main's
    tables and an unqualified DROP or DELETE would then change main.  Main's own
    tables are the ones its search path finds; ``current_schema()`` isn't enough
    there, as it names a schema called after the database user if one exists.
    """
    if conn.alias == DEFAULT_DB_ALIAS:
        return 'schemaname = ANY(current_schemas(false))'
    return 'schemaname = current_schema()'


def _table_exists(table_name, conn=None):
    """Return True if *table_name* exists in *conn*'s own schema; see ``_own_schemas_sql()``.

    Defaults to the global ``connection`` (main schema).  When the caller is
    operating inside a branch context, pass the branch's connection so the
    lookup runs against the active branch's PostgreSQL schema.
    """
    if conn is None:
        conn = connection
    with conn.cursor() as cursor:
        cursor.execute(
            f'SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_tables WHERE {_own_schemas_sql(conn)} AND tablename = %s)',
            [table_name],
        )
        return cursor.fetchone()[0]


def _own_table_names(conn):
    """The names of the tables in *conn*'s own schema; see ``_own_schemas_sql()``."""
    with conn.cursor() as cursor:
        cursor.execute(f'SELECT tablename FROM pg_catalog.pg_tables WHERE {_own_schemas_sql(conn)}')
        return {row[0] for row in cursor.fetchall()}


def _qualified_name(conn, cursor, name):
    """*name* qualified with *conn*'s current schema, so a statement can't reach main's schema."""
    cursor.execute('SELECT current_schema()')
    return f'{conn.ops.quote_name(cursor.fetchone()[0])}.{conn.ops.quote_name(name)}'


def _alias_old_through(conn, old_through, new_through):
    """In a branch, alias a renamed through table under its old name.

    Only main's classes are registered in apps.all_models, so the relations Django follows
    from other models (e.g. core's change logging removing a deleted Site from the field)
    still use the old table name.  Without a copy in the branch's schema, the search path
    resolves that name to main's table.  A view under the old name, which PostgreSQL lets
    rows be deleted through, keeps those queries on the branch's own rows.

    PostgreSQL won't change the type of a column a view reads, so a migration that alters
    through table columns must drop these views first in branch schemas.
    """
    if conn.alias == DEFAULT_DB_ALIAS:
        return
    with conn.cursor() as cursor:
        old = _qualified_name(conn, cursor, old_through)
        new = _qualified_name(conn, cursor, new_through)
        cursor.execute(f'CREATE VIEW {old} AS SELECT * FROM {new}')


def _share_main_id_sequence(conn, table_name, dry_run=False):
    """In a branch, number *table_name* from main's id sequence, if main has the table.

    Main's rows reach a branch, and a branch's reach main, with their ids.  A table created by
    a sync (for a type main created after the branch) would otherwise number new rows from 1,
    colliding with the ids main hands out, at the next create in the branch or at merge.
    Provisioning does the same for the tables it copies, which this leaves alone.

    A table a sync created before this was done may hold rows numbered from its own sequence:
    main's sequence first moves past them.  Returns whether the table was (or, with
    *dry_run*, would be) changed.
    """
    if conn.alias == DEFAULT_DB_ALIAS:
        return False
    with connections[DEFAULT_DB_ALIAS].cursor() as cursor:
        cursor.execute("SELECT pg_get_serial_sequence(to_regclass(%s)::text, 'id')", [table_name])
        sequence = cursor.fetchone()[0]
    if not sequence:
        return False
    with conn.cursor() as cursor:
        table = _qualified_name(conn, cursor, table_name)
        cursor.execute("SELECT pg_get_serial_sequence(%s, 'id')", [table])
        own_sequence = cursor.fetchone()[0]
        if not own_sequence or dry_run:
            return bool(own_sequence)
        cursor.execute(
            'SELECT setval(%s, used) FROM ('
            f'SELECT GREATEST(pg_sequence_last_value(%s::regclass), (SELECT max(id) FROM {table})) AS used'
            ') s WHERE used > COALESCE(pg_sequence_last_value(%s::regclass), 0)',
            [sequence, own_sequence, sequence],
        )
        cursor.execute(f'ALTER TABLE {table} ALTER COLUMN id DROP IDENTITY IF EXISTS')
        cursor.execute(f'ALTER TABLE {table} ALTER COLUMN id SET DEFAULT nextval(%s)', [sequence])
    return True


def _advance_main_id_sequence(table_name, object_type_id=None, dry_run=False):
    """In main, move *table_name*'s id sequence past the ids its type has handed out, if it's behind them.

    A merge replays a branch's objects with their ids.  For a type created in the branch, main
    created the table at the merge, and before main continued the branch's sequence (see
    _continue_branch_id_sequence()), its sequence started from 1, so creating objects failed
    until it passed the merged ids.  The ids of objects deleted again, which the change records
    of *object_type_id* still hold, count too, so main doesn't reuse them.  The sequence never
    moves backwards.  Returns whether the sequence was (or, with *dry_run*, would be) moved.
    """
    conn = connections[DEFAULT_DB_ALIAS]
    with conn.cursor() as cursor:
        # Main's own table is the one its search path finds; current_schema() can name another.
        cursor.execute('SELECT to_regclass(%s)::text', [table_name])
        table = cursor.fetchone()[0]
        if not table:
            return False
        cursor.execute("SELECT pg_get_serial_sequence(%s, 'id')", [table])
        sequence = cursor.fetchone()[0]
        if not sequence:
            return False
        cursor.execute(f'SELECT last_value, is_called FROM {sequence}')
        last_value, is_called = cursor.fetchone()
        next_id = last_value + 1 if is_called else last_value
        cursor.execute(f'SELECT max(id) FROM {table}')
        used = [cursor.fetchone()[0]]
        if object_type_id is not None:
            cursor.execute(
                f'SELECT max(changed_object_id) FROM {conn.ops.quote_name(ObjectChange._meta.db_table)} '
                'WHERE changed_object_type_id = %s',
                [object_type_id],
            )
            used.append(cursor.fetchone()[0])
        used = max((i for i in used if i is not None), default=None)
        if used is None or used < next_id:
            return False
        if not dry_run:
            cursor.execute('SELECT setval(%s, %s)', [sequence, used])
        return True


def _continue_branch_id_sequence(conn, table_name):
    """In main, while a branch merges, continue a table just created from the branch table's sequence.

    The branch's sequence is past every id the branch handed out, including those of objects
    it deleted again, which a squash merge doesn't replay.  Main then doesn't reuse them, so
    the branch's change records for those ids don't show up in a new object's history.
    """
    if conn.alias != DEFAULT_DB_ALIAS or not is_branching_enabled():
        return
    from netbox_custom_objects.branching import applying_branch

    branch = applying_branch()
    if branch is None:
        return
    branch_table = f'{conn.ops.quote_name(branch.schema_name)}.{conn.ops.quote_name(table_name)}'
    with conn.cursor() as cursor:
        cursor.execute(
            'SELECT setval(seq, last) FROM ('
            "SELECT pg_get_serial_sequence(%s, 'id')::regclass AS seq, "
            "pg_sequence_last_value(pg_get_serial_sequence(to_regclass(%s)::text, 'id')::regclass) AS last"
            ') s WHERE seq IS NOT NULL AND last IS NOT NULL',
            [table_name, branch_table],
        )


def _shadow_dropped_through(conn, table_names):
    """In a branch, leave an empty view under each of *table_names*, through tables just dropped.

    As in ``_alias_old_through()``, main's classes may still use those names, and without
    them in the branch's schema the search path resolves them to main's tables.  The views
    have no rows, so those queries find nothing to change.
    """
    if conn.alias == DEFAULT_DB_ALIAS:
        return
    with conn.cursor() as cursor:
        for table_name in table_names:
            cursor.execute(
                f'CREATE VIEW {_qualified_name(conn, cursor, table_name)} AS '
                'SELECT NULL::bigint AS id, NULL::bigint AS source_id, NULL::bigint AS target_id WHERE false'
            )


def shadow_main_tables(conn, models_by_table):
    """In a branch, put an empty view under the name of each table that main's class in
    *models_by_table* uses and the branch lacks, with that class's columns.

    As in ``_shadow_dropped_through()``, the relations Django follows for a deletion are main's,
    and without the name in the branch's schema the search path resolves it to main's table.
    An earlier view missing a column main has since added is replaced.  Creating the table, e.g.
    when a sync creates the type in the branch, drops the view first.
    """
    if conn.alias == DEFAULT_DB_ALIAS:
        return
    with conn.cursor() as cursor:
        for table_name, model in models_by_table.items():
            fields = model._meta.local_concrete_fields
            table = _qualified_name(conn, cursor, table_name)
            # Another deletion in the branch may be making the same view: wait for it, then
            # look again, as its view or a table created meanwhile can't be seen before.
            cursor.execute('SELECT pg_advisory_xact_lock(hashtext(%s))', [table])
            cursor.execute(
                """
                SELECT c.relkind, array_agg(a.attname::text)
                FROM pg_catalog.pg_class c
                JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
                WHERE c.relnamespace = current_schema()::regnamespace AND c.relname = %s
                GROUP BY c.relkind
                """,
                [table_name],
            )
            row = cursor.fetchone()
            if row is not None and (row[0] != 'v' or {f.column for f in fields} <= set(row[1])):
                continue
            columns = ', '.join(f'NULL::{f.db_type(conn)} AS {conn.ops.quote_name(f.column)}' for f in fields)
            cursor.execute(f'DROP VIEW IF EXISTS {table}')
            cursor.execute(f'CREATE VIEW {table} AS SELECT {columns} WHERE false')


def _drop_through_view(conn, name):
    """In a branch, drop a view made by ``_alias_old_through()``, ``_shadow_dropped_through()``
    or ``shadow_main_tables()`` under *name*, so a table can be created or renamed to that name.
    """
    if conn.alias == DEFAULT_DB_ALIAS:
        return
    with conn.cursor() as cursor:
        cursor.execute(
            'SELECT 1 FROM pg_catalog.pg_views WHERE schemaname = current_schema() AND viewname = %s', [name]
        )
        if cursor.fetchone():
            cursor.execute(f'DROP VIEW {_qualified_name(conn, cursor, name)}')


def _drop_through_aliases(conn, table_name):
    """In a branch, drop the views ``_alias_old_through()`` made over *table_name*, so it can be
    dropped.  Returns their names.
    """
    if conn.alias == DEFAULT_DB_ALIAS:
        return []
    with conn.cursor() as cursor:
        cursor.execute(
            """
            SELECT DISTINCT v.relname FROM pg_catalog.pg_depend d
            JOIN pg_catalog.pg_rewrite r ON r.oid = d.objid
            JOIN pg_catalog.pg_class v ON v.oid = r.ev_class AND v.relkind = 'v'
            JOIN pg_catalog.pg_class t ON t.oid = d.refobjid AND t.relnamespace = v.relnamespace
            WHERE t.relname = %s AND v.relnamespace = to_regnamespace(current_schema())
            """,
            [table_name],
        )
        names = [row[0] for row in cursor.fetchall()]
        for name in names:
            cursor.execute(f'DROP VIEW {_qualified_name(conn, cursor, name)}')
    return names


def delete_branch_through_rows(objects, conn):
    """Delete the through rows of the custom objects in *objects* from *conn*'s own tables.

    *objects* maps each custom object model to the ids of its objects being deleted.  In a
    branch, the deletion collector skips through models (see ``utilities._related_objects()``):
    Django finds them from apps.all_models, which holds main's throughs, so it would miss the
    tables of fields added in the branch and, through the search path, reach main's tables
    where the branch has no copy.  The rows are deleted by id instead; see
    ``utilities._BranchThroughRows`` for when.
    """
    own_tables = _own_table_names(conn)
    with conn.cursor() as cursor:
        for model, pks in objects.items():
            cot_id = model.custom_object_type_id
            fields = (
                CustomObjectTypeField.objects.using(conn.alias)
                .filter(type=CustomFieldTypeChoices.TYPE_MULTIOBJECT)
                .filter(
                    Q(custom_object_type_id=cot_id)
                    | Q(
                        is_polymorphic=False,
                        related_object_type__app_label=APP_LABEL,
                        related_object_type__model=model._meta.model_name,
                    )
                )
            )
            for field in fields.select_related('related_object_type'):
                if field.through_table_name not in own_tables:
                    continue
                columns = []
                if field.custom_object_type_id == cot_id:
                    columns.append('source_id')
                if not field.is_polymorphic and field.related_object_type.model == model._meta.model_name:
                    columns.append('target_id')
                for column in columns:
                    cursor.execute(
                        f'DELETE FROM {conn.ops.quote_name(field.through_table_name)} WHERE {column} = ANY(%s)',
                        [list(pks)],
                    )


USER_TABLE_DATABASE_NAME_PREFIX = 'custom_objects_'


def through_table_name_for(cot_id, field_name):
    """Physical table name of the M2M through table for field *field_name* on COT *cot_id*.

    Single source of truth for the formula behind
    ``CustomObjectTypeField.through_table_name``; anything that needs the name
    without a field instance (e.g. branch-merge replay) must call this rather
    than rebuilding the raw string, which is hashed when it exceeds 63 chars.
    """
    return safe_table_name(f'{USER_TABLE_DATABASE_NAME_PREFIX}{cot_id}_{field_name}')


# Per-context storage for CO field values deferred during squash merge.
# Using ContextVar instead of a class-level dict so that concurrent merges
# (different threads or coroutines) each get an isolated copy.
# Shape: {db_table: {co_pk: {'data': {field_name: value}}}}
_deferred_co_field_data: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    '_deferred_co_field_data', default=None
)

# The classes get_model() is building in this context, by (cot_id, branch_id), until each is
# cached.  A relation to one of them resolves to it (see resolve_context_target()), and its type
# isn't built again meanwhile, e.g. for two types that relate to each other.
_models_in_generation: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    '_models_in_generation', default=None
)


def model_in_generation(cot_id, branch_id):
    """The class get_model() is building for (cot_id, branch_id) in this context, or None."""
    return (_models_in_generation.get() or {}).get((cot_id, branch_id))


# Sidecar key listing polymorphic-M2M fields in a serialized CO dict, as
# ``[{'name': ..., 'pk': ...}, ...]``.  ``pk`` lets the squash dependency
# resolver in ``branching.py`` produce a CO → field CREATE edge without
# looking the field up in main (it isn't there yet during a branch-only
# merge).  ``name`` lets ``deserialize_object`` map rows to through tables.
POLY_M2M_SIDECAR_KEY = '__nco_poly_m2m_fields__'

# Serializes the save/restore of TM.post_through_setup in get_model().  The
# patch needs to be in place during type() class creation, so the lock has to
# span the whole generate_model() — that serialises unrelated COT generations.
# Acceptable for now: the bottleneck is bounded to startup and squash merges.
_taggable_manager_patch_lock = threading.Lock()


def _apply_poly_m2m_rows(schema_conn, through_table, co_pk, rows):
    """Insert polymorphic M2M *rows* into *through_table* on *schema_conn*,
    set-style (clear existing for *co_pk* first).  ContentType resolved by
    natural key, also via *schema_conn*.

    *through_table* originates from ``CustomObjectTypeField.through_table_name``,
    which is derived from validated identifiers (the COT id and a field name
    matching ``^[a-z0-9]+(_[a-z0-9]+)*$``) — safe to interpolate directly
    into SQL.
    """
    content_types = ContentType.objects.db_manager(schema_conn.alias)
    values = []
    dropped = 0
    for row in rows:
        ct_label = row.get('content_type')
        obj_id = row.get('object_id')
        if not ct_label or obj_id is None:
            dropped += 1
            continue
        try:
            # Cached per alias.
            ct = content_types.get_by_natural_key(*ct_label.split('.', 1))
        except (TypeError, ContentType.DoesNotExist) as exc:
            logger.warning(
                'poly M2M replay: ct %r unresolved (%s) for %s pk=%s',
                ct_label,
                exc,
                through_table,
                co_pk,
            )
            dropped += 1
            continue
        values.append([co_pk, ct.pk, obj_id])
    inserted = len(values)
    with schema_conn.cursor() as cursor:
        cursor.execute(
            f'DELETE FROM "{through_table}" WHERE source_id = %s',
            [co_pk],
        )
        if values:
            cursor.execute(
                f'INSERT INTO "{through_table}" (source_id, content_type_id, object_id) VALUES '
                + ', '.join(['(%s, %s, %s)'] * len(values)),
                [value for row in values for value in row],
            )
    # All rows dropped — flag it.  A CO with poly-M2M data should land with at
    # least one row; zero inserts means the replay silently lost data.
    if rows and inserted == 0 and dropped > 0:
        logger.warning(
            'poly M2M replay: all %d row(s) dropped for %s pk=%s — CO will land with empty %s',
            dropped,
            through_table,
            co_pk,
            through_table,
        )


def _get_schema_connection():
    """Active branch's connection if any, else the default — so DDL targets the right schema."""
    if is_branching_enabled():
        from netbox_branching.contextvars import active_branch

        branch = active_branch.get()
        if branch is not None:
            return connections[branch.connection_name]
    return connection


class SchemaChangeRefused(AbortRequest):
    """A type, field or constraint change refused in a branch, as its model is exempt from branching."""


class BranchSchemaDiffers(AbortRequest):
    """A deletion in a branch refused, as a branch table lacks columns main's definition of its type uses."""

    def __init__(self, conflicts, syncing=False):
        """*conflicts* maps table names to ``(model, missing columns)``."""
        details = '; '.join(
            f'{_describe_branch_table(model)} ({", ".join(columns)})' for model, columns in conflicts.values()
        )
        if syncing:
            message = _(
                "A deletion from main can't be applied in this branch: objects in the branch refer to "
                "what it deletes, and it follows main's current definition of their custom object types, "
                "whose tables in the branch don't have these columns: {details}. This happens when main "
                'changed those types after the deletion. The branch can be merged without syncing, or '
                "main's changes to those types undone."
            )
        else:
            message = _(
                "This can't be deleted in this branch: deleting it follows main's definition of "
                "custom object types whose tables in the branch don't have these columns: {details}. "
                "Sync the branch, or delete it once the branch's changes to those types are merged."
            )
        super().__init__(message.format(details=details))
        # AbortRequest keeps only .message; str() and logs read args.
        self.args = (self.message,)


def _describe_branch_table(model):
    """The custom object type, and for a through table its field, that *model*'s table belongs to."""
    if _is_through_model(model):
        source = _through_source(model)
        field_name = model._meta.db_table.removeprefix(f'{source._meta.db_table}_')
        return f'{source._meta.verbose_name}, field {field_name}'
    return str(model._meta.verbose_name)


class TypeReferencedInBranches(AbortRequest):
    """A type's deletion in main refused, as open branches have changes that refer to it."""


def exempt_schema_models():
    """Labels of the type, field and constraint models that netbox-branching exempts, e.g. by ``exempt_models``."""
    if not is_branching_enabled():
        return []
    from netbox_branching.utilities import supports_branching

    return [
        model._meta.label_lower
        for model in (CustomObjectType, CustomObjectTypeField, CustomObjectTypeConstraint)
        if not supports_branching(model)
    ]


def _check_schema_change_allowed(model):
    """
    Reject schema changes to exempt models while a branch is active.

    Their rows would be saved to main, but their DDL would run in the branch.
    """
    if _get_schema_connection() is connection:
        return
    exempt = exempt_schema_models()
    if model._meta.label_lower in exempt:
        raise SchemaChangeRefused(
            _(
                "Custom Object Types, fields and constraints can't be changed in a branch while "
                "netbox-branching's exempt_models includes {models}. Make the change with no branch "
                'active, or remove the models from exempt_models.'
            ).format(models=', '.join(exempt))
        )


def _mark_registered_in_transaction(model):
    """Note that *model* was cached or registered while a transaction was open.

    A field change regenerates the class inside its transaction (a rename
    needs it for healing).  If that transaction then rolls back, the table
    reverts but the class does not, and Django offers no rollback hook; so
    the class is marked here and the mark is cleared on commit.  A lookup
    that finds the mark still set after the transaction has ended knows the
    class is stale and rebuilds it (issue #767).
    """
    # Resolve the thread-local proxy so the mark holds the builder's own connection.
    conn = connections[_get_schema_connection().alias]
    if not conn.in_atomic_block:
        return

    def committed():
        # Only this mark's own hook may clear it; a class is marked once, by
        # the thread that built it, but keep the clear scoped regardless.
        if getattr(model, '_registered_in', None) is mark:
            model._registered_in = None

    mark = (conn, committed)
    model._registered_in = mark
    conn.on_commit(committed)


def _registration_rolled_back(model):
    """True if *model* was built inside a transaction that ended without committing."""
    mark = getattr(model, '_registered_in', None)
    if mark is None:
        return False
    conn, committed = mark
    # Django drops a pending on_commit hook when its transaction (or the
    # savepoint it was registered under) rolls back, and the hook clears the
    # mark on commit.  Checking the hook rather than conn.in_atomic_block tells
    # the marking transaction from a later one on the same connection, e.g.
    # the thread's next request.
    return not any(hook is committed for _sids, hook, *_rest in conn.run_on_commit)


def _historical_names_for_field(field_pk):
    """All names this field has ever held, from its ObjectChange UPDATE history.

    Used so a deferred CO entry recorded under the field's old name still
    matches when the field is created in the target schema under its new name.
    """
    names = set()
    rows = ObjectChange.objects.filter(
        changed_object_type__app_label='netbox_custom_objects',
        changed_object_type__model='customobjecttypefield',
        changed_object_id=field_pk,
        action=ObjectChangeActionChoices.ACTION_UPDATE,
    ).values_list('prechange_data', 'postchange_data')
    for pre, post in rows:
        for blob in (pre, post):
            if not blob:
                continue
            n = blob.get('name')
            if n:
                names.add(n)
    return names


def _apply_deferred_co_field(field_instance):
    """Apply deferred CO field values via raw UPDATE after the column is added.

    Squash merge fix: when a CO CREATE replays before its field's CREATE, the
    field values stash in ``_deferred_co_field_data`` (shape:
    ``{db_table: {co_pk: {'data': {field_name: value}}}}``); when the field
    finally lands we UPDATE those rows.  TYPE_OBJECT data key is ``{name}``
    but the column is ``{name}_id``; TYPE_MULTIOBJECT has no parent-table
    column so it's skipped.  Historical names (rename history) are accepted
    as matches so a renamed field still picks up its pre-rename data.

    Every backing column is replayed (see ``_occupied_columns``): url's
    ``<name>_title`` and coordinates' ``<name>_latitude``/``<name>_longitude``
    can each be set independently, so each is matched and applied on its own.
    """
    # No deferred data at all — fast path.
    deferred = _deferred_co_field_data.get()
    if not deferred:
        return

    cot = field_instance.custom_object_type
    table_name = cot.get_database_table_name()
    per_table = deferred.get(table_name)
    if not per_table:
        return

    # M2M has no column on the main table — nothing to UPDATE.
    if field_instance.type == CustomFieldTypeChoices.TYPE_MULTIOBJECT:
        return

    # Candidate field names: current name + all historical names.  pk may be
    # None when called before the field row is persisted; in that case we skip
    # the history lookup and only match by current name.
    names = {field_instance.name}
    if field_instance.pk is not None:
        names.update(_historical_names_for_field(field_instance.pk))

    # {db column: candidate data keys}, one entry per backing column.  A data key
    # is the column name under any of the field's names; the column suffix ("",
    # "_title", "_latitude", ...) is the same under every name.
    columns = {}
    for column in _occupied_columns(field_instance.name, field_instance.type):
        suffix = column[len(field_instance.name) :]
        # For TYPE_OBJECT the data key is the field name but the DB column ends with _id.
        if field_instance.type == CustomFieldTypeChoices.TYPE_OBJECT:
            column = f'{column}_id'
        columns[column] = {f'{name}{suffix}' for name in names}
    all_candidate_keys = set().union(*columns.values())

    schema_conn = _get_schema_connection()

    # An array arrives serialized (a JSON string), which isn't a Postgres array literal.
    array_field = None
    if field_instance.type == CustomObjectFieldTypeChoices.TYPE_ARRAY:
        array_field = FIELD_TYPE_CLASS[field_instance.type]().get_model_field(field_instance)

    with schema_conn.cursor() as cursor:
        for co_pk, entry in per_table.items():
            data = entry['data']
            for col_name, candidate_keys in columns.items():
                # Distinguish "key absent" from "key present with NULL" — explicit
                # None is a legitimate write and must reach the column.
                matched = next((k for k in candidate_keys if k in data), None)
                if matched is None:
                    continue
                value = data[matched]
                if array_field is not None:
                    value = array_field.get_db_prep_value(array_field.to_python(value), schema_conn)
                # table_name / col_name come from validated identifiers
                # (^[a-z0-9_]+$ on field.name) — safe to interpolate.
                cursor.execute(
                    f'UPDATE "{table_name}" SET "{col_name}" = %s WHERE id = %s',
                    [value, co_pk],
                )
            # Pop consumed keys immediately so a mid-loop failure leaves
            # un-applied rows intact for retry but doesn't re-apply
            # rows that already succeeded.
            for k in all_candidate_keys:
                data.pop(k, None)

    exhausted = [pk for pk, entry in per_table.items() if not entry['data']]
    for pk in exhausted:
        del per_table[pk]
    if not per_table:
        del deferred[table_name]
    if not deferred:
        _deferred_co_field_data.set(None)


def _fill_multiobject_default(field_instance, schema_conn):
    """Give every existing object of a new multi-object field the field's default.

    A new scalar field's column is filled with its default by ADD COLUMN, as core
    NetBox fills a new custom field's default into existing objects; this does the
    same for a multi-object field's through table.  Objects that already have values
    (e.g. replayed by a branch merge) are left alone, as are default IDs whose objects
    don't exist.  Like ADD COLUMN, it records no changes.
    """
    default = field_instance.default
    if not isinstance(default, list):
        return
    target_ids = [pk for pk in default if isinstance(pk, int) and not isinstance(pk, bool)]
    if not target_ids:
        return

    cot = field_instance.custom_object_type
    q = schema_conn.ops.quote_name
    through = q(field_instance.through_table_name)
    source = q(cot.get_database_table_name())
    target = q(cot._fk_target_table(field_instance.related_object_type))
    # A custom object table's key is always id; another target model's may not be.
    target_model = field_instance.related_object_type.model_class()
    target_pk = q(target_model._meta.pk.column if target_model is not None else 'id')
    with schema_conn.cursor() as cursor:
        cursor.execute(
            f"""
            INSERT INTO {through} (source_id, target_id)
            SELECT s.id, t.{target_pk}
            FROM {source} s CROSS JOIN {target} t
            WHERE t.{target_pk} = ANY(%s)
              AND NOT EXISTS (SELECT 1 FROM {through} x WHERE x.source_id = s.id)
            ORDER BY s.id, t.{target_pk}
            """,
            [target_ids],
        )


# Field types whose FieldType.get_model_field() returns a dict of multiple backing
# columns rather than a single Field (coordinates: latitude/longitude; url: the URL
# itself plus an optional title). Used to reject type conversion to/from these types
# (see CustomObjectTypeField.clean()) and to widen the backing-column-collision scan.
MULTI_COLUMN_TYPES = {
    CustomObjectFieldTypeChoices.TYPE_COORDINATES,
    CustomObjectFieldTypeChoices.TYPE_URL,
}


def is_multi_column_type_change(old_type, new_type):
    """True if changing a field from *old_type* to *new_type* adds or removes backing columns."""
    return old_type != new_type and (old_type in MULTI_COLUMN_TYPES or new_type in MULTI_COLUMN_TYPES)


def _occupied_columns(name, field_type):
    """Real DB column name(s) that a field named *name* of *field_type* occupies.

    Single-column types occupy just {name}; multi-column types (coordinates,
    url) occupy more than one -- see MULTI_COLUMN_TYPES. Shared by
    CustomObjectTypeField.clean()'s collision guard (new/renamed fields going
    forward), detect_backing_column_collisions() (pre-existing fields at
    heal time), _apply_deferred_co_field() (squash replay) and
    _backing_column_renames() (audit-key rewrite on rename).
    """
    if field_type == CustomObjectFieldTypeChoices.TYPE_COORDINATES:
        return {f'{name}_latitude', f'{name}_longitude'}
    if field_type == CustomObjectFieldTypeChoices.TYPE_URL:
        return {name, f'{name}_title'}
    return {name}


def _backing_column_renames(field_type, old_name, new_name):
    """``[(old_column, new_column), ...]`` for renaming a field of *field_type*
    from *old_name* to *new_name*: one pair per backing column, since a
    multi-column type (coordinates, url) has no column named ``old_name``
    itself to rewrite."""
    return sorted(
        (old_column, f'{new_name}{old_column[len(old_name) :]}')
        for old_column in _occupied_columns(old_name, field_type)
    )


def detect_backing_column_collisions(cot):
    """
    Detect pairs of fields on *cot* whose backing columns collide.

    ``CustomObjectTypeField.clean()`` rejects this combination for any *new*
    or *renamed* field going forward (see its collision guard), but a plain
    field literally named e.g. ``"<url_field>_title"`` could already exist
    from before that validation shipped -- ``URLFieldType.get_model_field()``
    didn't expand into a second backing column until #496, so nothing stopped
    a sibling field from claiming that name first. After upgrading, both
    fields would silently share one Django model attribute in
    ``CustomObjectType._fetch_and_generate_field_attrs()`` (whichever is
    processed last wins, discarding the other) with no error raised. Called
    from ``mixin_migration.heal_cot()`` so this is surfaced as an actionable
    warning instead of proceeding silently.

    Returns a list of ``{"field", "other", "column", "safe_to_rename", "message"}``
    dicts, one per colliding pair (each unordered pair reported once).
    ``safe_to_rename`` names whichever of ``field``/``other`` has that column
    as its own primary name -- the only one of the two safe to rename, since
    renaming the *other* field would carry this shared column along with it
    (see the comment at the collision-detection site below).
    """
    fields = list(cot.fields.all())
    collisions = []
    seen_pairs = set()
    for field in fields:
        if field.type not in MULTI_COLUMN_TYPES:
            continue
        own_columns = _occupied_columns(field.name, field.type)
        for sibling in fields:
            if sibling.pk == field.pk:
                continue
            pair_key = frozenset((field.pk, sibling.pk))
            if pair_key in seen_pairs:
                continue
            clash = own_columns & _occupied_columns(sibling.name, sibling.type)
            if clash:
                seen_pairs.add(pair_key)
                column = sorted(clash)[0]
                # Renaming the *other* field would carry this column along via its
                # own multi-column rename instead of leaving it in place -- only
                # whichever field's own name equals it is safe to rename.
                safe_to_rename = field.name if field.name == column else sibling.name
                collisions.append(
                    {
                        'field': field.name,
                        'other': sibling.name,
                        'column': column,
                        'safe_to_rename': safe_to_rename,
                        'message': (
                            f'Custom Object Type {cot.name!r}: field {field.name!r} '
                            f'({field.type}) and field {sibling.name!r} ({sibling.type}) '
                            f'both map to backing column {column!r}. This predates '
                            f'validation that now blocks creating this combination. Rename '
                            f'{safe_to_rename!r} (the field whose own name matches the '
                            f'colliding column) to resolve this -- renaming the other field '
                            f"instead would move {safe_to_rename!r}'s data into that field's "
                            f"sub-column -- then re-run 'manage.py upgrade_custom_objects'."
                        ),
                    }
                )
    return collisions


def _primary_model_field(fi):
    """fi's own <name>-column Field, unwrapping FieldType.get_model_field()'s dict
    return for a multi-column type (coordinates, url) so single-column DDL/validation
    code can keep treating every field type uniformly."""
    mf = FIELD_TYPE_CLASS[fi.type]().get_model_field(fi)
    return mf[fi.name] if isinstance(mf, dict) else mf


def _schema_add_field(fi, model, schema_editor, schema_conn):
    """``add_field`` against *schema_conn*; idempotent (skips if column exists).
    Returns the field as ``bind_for_ddl()`` bound it.

    Creates the through table for MULTIOBJECT.  Deferred CO field data is NOT
    applied here — call ``_apply_deferred_co_field`` separately after.
    """
    ft = FIELD_TYPE_CLASS[fi.type]()
    mf = bind_for_ddl(_primary_model_field(fi), model, fi.name)

    with schema_conn.cursor() as cursor:
        existing_cols = {
            col.name for col in schema_conn.introspection.get_table_description(cursor, model._meta.db_table)
        }
    if mf.column in existing_cols:
        logger.debug('_schema_add_field: %r already exists on %s, skipping', mf.column, model._meta.db_table)
        return mf

    # Pending deferred FK checks (e.g. owner_id from OwnerMixin) would block ADD COLUMN.
    flush_deferred_constraints(schema_editor, [model._meta.db_table])
    schema_editor.add_field(model, mf)
    if fi.type == CustomFieldTypeChoices.TYPE_MULTIOBJECT:
        ft.create_m2m_table(fi, model, fi.name, schema_conn=schema_conn, field=mf)
    return mf


def _schema_remove_field(fi, model, schema_editor, schema_conn=None, existing_tables=None):
    """``remove_field`` against *schema_conn*; idempotent.

    For MULTIOBJECT, drops the through table (skipped if already gone).
    For scalar fields, flushes DEFERRABLE FK triggers before ALTER TABLE so
    PostgreSQL doesn't reject the call with "pending trigger events".
    *existing_tables* optionally short-circuits the per-call introspection.
    """
    if fi.type == CustomFieldTypeChoices.TYPE_MULTIOBJECT:
        through_table = fi.through_table_name
        conn = schema_conn if schema_conn is not None else connection
        if existing_tables is None:
            existing_tables = _own_table_names(conn)
        if through_table in existing_tables:
            aliases = _drop_through_aliases(conn, through_table)
            through_meta = type(
                'Meta',
                (),
                {'db_table': through_table, 'app_label': APP_LABEL, 'managed': True},
            )
            temp_name = f'_TempThrough_{through_table}'
            through_model = type(
                temp_name,
                (models.Model,),
                {'Meta': through_meta, '__module__': 'netbox_custom_objects.models'},
            )
            try:
                schema_editor.delete_model(through_model)
            finally:
                # ModelBase.__new__ registered the temp class in apps.all_models;
                # drop it so repeated remove/re-add cycles don't leak entries.
                apps.all_models.get(APP_LABEL, {}).pop(temp_name.lower(), None)
            _shadow_dropped_through(conn, [through_table, *aliases])
        # M2M has no column on the parent table — nothing further to remove.
        return

    # Pending deferred FK checks would block ALTER TABLE ... DROP COLUMN.
    flush_deferred_constraints(
        schema_editor,
        [model._meta.db_table],
        _object_fk_columns(model, fi.name, fi.type, fi.is_polymorphic),
    )
    if _object_field_target_missing(fi):
        # E.g. a branch syncing the target type's deletion from main: the field's model field
        # can't be built, so drop its column by name.  Its FK constraint and index go with it.
        quote = schema_editor.quote_name
        schema_editor.execute(
            f'ALTER TABLE {quote(model._meta.db_table)} DROP COLUMN IF EXISTS {quote(f"{fi.name}_id")}'
        )
        return
    mf = bind_for_ddl(_primary_model_field(fi), model, fi.name)
    schema_editor.remove_field(model, mf)


def _object_fk_columns(model, name, field_type, is_polymorphic):
    """
    ``(table, column)`` of the FK constraint behind an Object field, for
    ``flush_deferred_constraints()``: altering or removing the field drops that
    constraint, which alters the table it references too.  Empty for other fields.
    """
    if field_type != CustomFieldTypeChoices.TYPE_OBJECT or is_polymorphic:
        return []
    return [(model._meta.db_table, f'{name}_id')]


def _object_field_target_missing(fi):
    """Whether *fi* is a non-polymorphic object field whose target object type is gone."""
    if fi.type != CustomFieldTypeChoices.TYPE_OBJECT or fi.is_polymorphic:
        return False
    return not (fi.related_object_type_id and ObjectType.objects.filter(pk=fi.related_object_type_id).exists())


def _alter_column_with_rename_conflict_resolution(
    old_mf,
    new_mf,
    model,
    schema_editor,
    schema_conn,
    resolve_live_column,
    log_label,
):
    """``alter_field`` from *old_mf* to *new_mf*, resolving a rename conflict
    (neither the old nor the new column exists — independent renames on
    branch A→X vs. main A→Y that must converge) by asking
    *resolve_live_column* for the field's actual current column.

    *resolve_live_column* takes no arguments and returns the live ``Field``
    (already ``contribute_to_class``-ed onto *model*), or ``None`` if it
    can't be resolved — in which case the rename is skipped for this replay.
    Idempotent: a no-op if *new_mf*'s column already exists.
    """
    with schema_conn.cursor() as cursor:
        existing_cols = {
            col.name for col in schema_conn.introspection.get_table_description(cursor, model._meta.db_table)
        }
    if old_mf.column not in existing_cols:
        if new_mf.column in existing_cols:
            logger.debug(
                '%s: %r already renamed to %r on %s, skipping',
                log_label,
                old_mf.column,
                new_mf.column,
                model._meta.db_table,
            )
            return
        # Both source and target columns absent → independent rename in this
        # schema; look up the live column and converge on the merge target.
        logger.warning(
            '%s: rename conflict on %s — neither %r nor %r exists; resolving via live field',
            log_label,
            model._meta.db_table,
            old_mf.column,
            new_mf.column,
        )
        live_mf = resolve_live_column()
        if live_mf is None:
            return
        if live_mf.column not in existing_cols:
            logger.debug(
                '%s: live column %r also absent on %s; skipping',
                log_label,
                live_mf.column,
                model._meta.db_table,
            )
            return
        schema_editor.alter_field(model, live_mf, new_mf)
        return

    schema_editor.alter_field(model, old_mf, new_mf)


def _schema_alter_field(old_fi, new_fi, model, schema_editor, schema_conn, existing_tables=None):
    """``alter_field`` from *old_fi* to *new_fi*; idempotent across replays.
    Returns *new_fi*'s field as ``bind_for_ddl()`` bound it.

    M2M renames go through ``_rename_or_create_m2m_through`` first.  When
    neither old nor new column exists (rename conflict — branch A→X vs main
    A→Y), looks up the live field record to find the actual current column.
    MULTIOBJECT↔scalar type changes are unsupported and rejected in
    ``CustomObjectTypeField.clean()``; raise here if one slipped through rather
    than letting the caller persist a type the schema doesn't match.
    """
    old_is_m2m = old_fi.type == CustomFieldTypeChoices.TYPE_MULTIOBJECT
    new_is_m2m = new_fi.type == CustomFieldTypeChoices.TYPE_MULTIOBJECT

    if old_is_m2m != new_is_m2m:
        raise ValidationError({'type': _("Cannot change a field's type to or from multi-object after creation.")})

    old_mf = bind_for_ddl(_primary_model_field(old_fi), model, old_fi.name)
    new_mf = bind_for_ddl(_primary_model_field(new_fi), model, new_fi.name)

    # M2M has no parent-table column — schema work happens on the through table.
    if new_is_m2m:
        if old_fi.name != new_fi.name:
            _rename_or_create_m2m_through(
                old_fi,
                new_fi,
                new_mf,
                model,
                schema_editor,
                schema_conn,
                existing_tables,
            )
        return new_mf

    def _resolve_live_primary_column():
        try:
            live_fi = CustomObjectTypeField.objects.using(schema_conn.alias).get(pk=new_fi.pk)
        except CustomObjectTypeField.DoesNotExist:
            logger.debug(
                '_schema_alter_field: field pk=%d not found in %s; skipping',
                new_fi.pk,
                schema_conn.alias,
            )
            return None
        return bind_for_ddl(_primary_model_field(live_fi), model, live_fi.name)

    # A Python-level on_delete is a non-DB attr, so an on_delete-only change emits no FK DDL here.
    _alter_column_with_rename_conflict_resolution(
        old_mf,
        new_mf,
        model,
        schema_editor,
        schema_conn,
        resolve_live_column=_resolve_live_primary_column,
        log_label='_schema_alter_field',
    )
    return new_mf


def _rename_or_create_m2m_through(old_fi, new_fi, new_mf, model, schema_editor, schema_conn, existing_tables):
    """Rename the through-table for a renamed M2M field, or create the new one
    if the old table is absent (sync/merge against a schema that never had it).
    *new_mf* is *new_fi*'s M2M field as ``bind_for_ddl()`` returned it.
    """
    old_through = old_fi.through_table_name
    new_through = new_fi.through_table_name

    tables = existing_tables
    if tables is None:
        tables = _own_table_names(schema_conn)

    # E.g. renaming a field back: a view may hold the new name.
    _drop_through_view(schema_conn, new_through)
    if old_through in tables:
        old_through_meta = type(
            'Meta',
            (),
            {'db_table': old_through, 'app_label': APP_LABEL, 'managed': True},
        )
        temp_name = f'_TempOldThrough_{old_through}'
        old_through_model = generate_model(
            temp_name,
            (models.Model,),
            {
                '__module__': 'netbox_custom_objects.models',
                'Meta': old_through_meta,
                'id': models.AutoField(primary_key=True),
                'source': models.ForeignKey(
                    model,
                    on_delete=models.CASCADE,
                    db_column='source_id',
                    related_name='+',
                ),
                'target': models.ForeignKey(
                    model,
                    on_delete=models.CASCADE,
                    db_column='target_id',
                    related_name='+',
                ),
            },
        )
        try:
            schema_editor.alter_db_table(old_through_model, old_through, new_through)
        finally:
            # generate_model() registered the temp class in apps.all_models;
            # drop it so repeated renames don't leak entries.
            apps.all_models.get(APP_LABEL, {}).pop(temp_name.lower(), None)
        _alias_old_through(schema_conn, old_through, new_through)
    else:
        # Old through table absent — create the new one from scratch
        ft = FIELD_TYPE_CLASS[new_fi.type]()
        ft.create_m2m_table(new_fi, model, new_fi.name, schema_conn=schema_conn, field=new_mf)


def _translate_renamed_field_name(cot, attr, rename_map=None):
    """Resolve *attr* to the current name of one of *cot*'s fields via its
    ObjectChange rename history.  Returns ``None`` on ambiguity (caller falls
    back to raw key) so we never silently overwrite the wrong column.  Pass
    *rename_map* (built once via ``_build_rename_map``) to skip the DB query.
    """
    if rename_map is not None:
        return rename_map.get(attr)
    candidate_pks = set(
        ObjectChange.objects.filter(
            changed_object_type__app_label='netbox_custom_objects',
            changed_object_type__model='customobjecttypefield',
            action=ObjectChangeActionChoices.ACTION_UPDATE,
        )
        .filter(Q(postchange_data__name=attr) | Q(prechange_data__name=attr))
        .values_list('changed_object_id', flat=True)
    )
    if not candidate_pks:
        return None
    fields = list(cot.fields.filter(pk__in=candidate_pks).values_list('name', flat=True))
    if len(fields) == 1:
        return fields[0]
    return None


def _build_rename_map(cot, attrs):
    """
    Return ``{old_name: current_name}`` for those entries in *attrs* that
    resolve to exactly one of *cot*'s fields via rename history.

    One ObjectChange query covers all candidates.  Ambiguous mappings (same
    historical name appearing in multiple fields' history) are omitted so the
    caller falls back to preserving the raw key — matching the
    abstain-on-ambiguity behaviour of ``_translate_renamed_field_name``.
    """
    attrs = [a for a in attrs if a]
    if not attrs:
        return {}
    rows = (
        ObjectChange.objects.filter(
            changed_object_type__app_label='netbox_custom_objects',
            changed_object_type__model='customobjecttypefield',
            action=ObjectChangeActionChoices.ACTION_UPDATE,
        )
        .filter(Q(postchange_data__name__in=attrs) | Q(prechange_data__name__in=attrs))
        .values_list('changed_object_id', 'prechange_data', 'postchange_data')
    )

    # attr → {field_pks that have this name anywhere in their history}
    attr_to_field_pks: dict[str, set[int]] = {}
    for field_pk, pre, post in rows:
        for blob in (pre, post):
            if not blob:
                continue
            name = blob.get('name')
            if name in attrs:
                attr_to_field_pks.setdefault(name, set()).add(field_pk)

    if not attr_to_field_pks:
        return {}

    # Resolve the field pks we collected to their current names in one query.
    pk_to_name = dict(
        cot.fields.filter(pk__in={pk for pks in attr_to_field_pks.values() for pk in pks}).values_list('pk', 'name')
    )
    result = {}
    for attr, field_pks in attr_to_field_pks.items():
        matched = [pk_to_name[pk] for pk in field_pks if pk in pk_to_name]
        if len(matched) == 1:
            result[attr] = matched[0]
    return result


_display_expression_env = _JinjaSandbox(undefined=_JinjaUndefined)

# What rendering a display expression may raise for bad data or a bad expression, and fall
# back from. A database error isn't among them: it can abort the transaction, so it propagates.
_DISPLAY_VALUE_ERRORS = (ObjectDoesNotExist, AttributeError, LookupError, TypeError, ValueError)
# What compiling an invalid expression raises. Jinja's parser recurses, so deep nesting overflows the stack.
_DISPLAY_COMPILE_ERRORS = (_JinjaTemplateError, RecursionError)
_DISPLAY_RENDER_ERRORS = (*_DISPLAY_COMPILE_ERRORS, ArithmeticError, *_DISPLAY_VALUE_ERRORS)


@functools.lru_cache(maxsize=256)
def _compile_display_expression(expression):
    """Return a display expression's template and the top-level names it references."""
    template = _display_expression_env.from_string(expression)
    names = frozenset(_jinja_meta.find_undeclared_variables(_display_expression_env.parse(expression)))
    return template, names


def _search_attr_type(instance, field_name):
    """``SearchIndex.get_attr_type()``, without rendering ``_display`` just to learn its type."""
    if field_name == '_display':
        return FieldTypes.STRING
    return SearchIndex.get_attr_type(instance, field_name)


def _set_with_collision_preference(result, key, value):
    """Set ``result[key] = value``; on collision prefer the non-None side.

    Squash-merge can map both the old and new name of a renamed field to the
    same canonical key, with the new-side often carrying a sentinel ``None``
    from ``deep_compare_dict``.  Preferring non-None keeps the real write.
    """
    if key in result and value is None and result[key] is not None:
        return
    result[key] = value


class _NullableUniqueCharsCompatMixin(models.Model):
    """COMPAT(netbox<4.5.10): ``BaseModel`` only defines ``_coerce_nullable_unique_chars()`` from 4.5.10 on.

    ``_BaseModelCleanMixin.clean()`` calls it on every version; this supplies the
    method and the ``save()`` hook that 4.5.10+ ``BaseModel`` has built in.
    """

    class Meta:
        abstract = True

    def _coerce_nullable_unique_chars(self):
        # Mirrors BaseModel's 4.5.10+ coercion of blank unique nullable CharFields to NULL.
        for field in self._meta.concrete_fields:
            if (
                isinstance(field, models.CharField)
                and field.null
                and field.unique
                and getattr(self, field.attname, None) == ''
            ):
                setattr(self, field.attname, None)

    def save(self, *args, **kwargs):
        self._coerce_nullable_unique_chars()
        super().save(*args, **kwargs)


_custom_object_compat_bases = (
    () if hasattr(BaseModel, '_coerce_nullable_unique_chars') else (_NullableUniqueCharsCompatMixin,)
)


class _BaseModelCleanMixin(models.Model):
    """Stand-in for ``BaseModel.clean()``; must sit directly before ``BaseModel`` in the bases.

    ``BaseModel.clean()`` validates every GenericForeignKey, but it can't honour
    ``full_clean(exclude=...)`` and it raises AttributeError when the stored content
    type has no installed model (an uninstalled plugin). Polymorphic Object fields
    are GFKs, and the UI forms always exclude their backing columns (the pickers are
    separate ``<name>__ct`` / ``<name>__obj`` form fields; hidden fields have none),
    so a stale reference would key a ValidationError to a column the form doesn't
    have and 500 the edit page.

    ``clean()`` therefore skips ``BaseModel.clean()`` and repeats what it does --
    nullable-unique coercion and GFK validation -- with the exclude list captured
    by ``full_clean()``. Keep this in step with ``BaseModel.clean()`` upstream.

    Deleting a referenced object leaves the GFK columns pointing at it (there is no
    DB-level FK), so a saved row can hold a stale reference through no fault of the
    caller. Only a reference that differs from the saved row is validated; bulk
    edit, scripts and API PATCH of unrelated fields therefore leave an existing
    stale reference as it is instead of failing on a column they never touched.
    """

    class Meta:
        abstract = True

    def full_clean(self, exclude=None, **kwargs):
        self._clean_exclude = set(exclude or ())
        try:
            super().full_clean(exclude=exclude, **kwargs)
        finally:
            self.__dict__.pop('_clean_exclude', None)

    def clean(self):
        # Skip BaseModel.clean() (see class docstring); the rest of the MRO still runs.
        super(BaseModel, self).clean()
        self._coerce_nullable_unique_chars()
        self._clean_generic_foreign_keys(getattr(self, '_clean_exclude', ()))

    def _clean_generic_foreign_keys(self, exclude):
        gfk_fields = [
            field
            for field in self._meta.private_fields
            if isinstance(field, GenericForeignKey) and field.ct_field not in exclude and field.fk_field not in exclude
        ]
        if not gfk_fields:
            return
        stored = self._stored_gfk_values(gfk_fields)
        errors = {}
        for field in gfk_fields:
            ct_id = getattr(self, self._meta.get_field(field.ct_field).attname, None)
            fk_value = getattr(self, field.fk_field, None)
            if stored is not None and stored[field.name] == (ct_id, fk_value):
                continue  # Unchanged since the row was saved; see class docstring.
            if ct_id is None and fk_value is not None:
                errors[field.ct_field] = _('This field cannot be null.')
                continue
            if fk_value is None and ct_id is not None:
                errors[field.fk_field] = _('This field cannot be null.')
                continue
            if ct_id is None:
                continue
            try:
                model = field.get_content_type(id=ct_id, using=self._state.db).model_class()
            except ContentType.DoesNotExist:
                model = None
            if model is None:
                errors[field.ct_field] = _('The referenced object type is not installed.')
                continue
            # Existence by PK only: for a custom object target, model_class() is main's class, whose
            # column set may not match the active branch's schema, so selecting its columns can fail.
            if not model._default_manager.filter(pk=fk_value).exists():
                errors[field.fk_field] = _('Related object not found using the provided value: {value}.').format(
                    value=fk_value
                )
        if errors:
            raise ValidationError(errors)

    def _stored_gfk_values(self, gfk_fields):
        """Return ``{gfk name: (content type ID, object ID)}`` as saved, or ``None`` for an unsaved instance."""
        if self._state.adding or self.pk is None:
            return None
        columns = []
        for field in gfk_fields:
            columns += [self._meta.get_field(field.ct_field).attname, field.fk_field]
        row = type(self)._base_manager.db_manager(self._state.db).filter(pk=self.pk).values_list(*columns).first()
        if row is None:
            return None
        return {field.name: (row[i], row[i + 1]) for i, field in zip(range(0, len(row), 2), gfk_fields)}


class _GeneratedModelBase(ModelBase):
    """
    Enable pickling of generated model classes by custom object type ID.

    Rebuilding a type replaces its model class, so older references cannot be
    pickled by module and name.
    """


def _reduce_generated_model(cls):
    """
    Pickle generated classes by type ID and CustomObject by name.

    Unpickling resolves the current class for the active branch.
    """
    cot_id = cls.__dict__.get('custom_object_type_id')
    if cot_id is None:
        return cls.__qualname__
    return _load_generated_model, (cot_id,)


def _load_generated_model(cot_id):
    # Pickles reference this function by module and name, e.g. in queued jobs: renaming or
    # moving it breaks data already pickled.
    return __getattr__(CustomObjectType.get_table_model_name(cot_id))


copyreg.pickle(_GeneratedModelBase, _reduce_generated_model)


def type_absent_from_context(model, using=None):
    """
    Whether *model*, a class built for a branch, is of a type the active context doesn't have,
    or with *using* set to main's database, a type main doesn't have.

    A type created in a branch that hasn't been merged has no table in main or other branches,
    but its class stays registered, as the app registry is process-wide.  So relations to it
    are followed outside its branch too: by Django's deletion collector, and core's change
    logging, when an object it points to is deleted.  Neither must read its table there.
    netbox-branching also reads main through the branch's class, e.g. in a sync.
    """
    branch_id = getattr(model, '_context_branch_id', None)
    if branch_id is None:
        return False
    context_branch_id = None if using == DEFAULT_DB_ALIAS else CustomObjectType._active_branch_id()
    if context_branch_id == branch_id:
        return False
    cot_id = model.custom_object_type_id
    if CustomObjectType.get_cached_model(cot_id, context_branch_id) is not None:
        return False
    from .branching import applying_branch

    applying = applying_branch()
    if applying is not None and applying.pk == branch_id and context_branch_id is None:
        # Merging or reverting the branch creates or deletes its types in main, which has the
        # type while it has the table.
        return not _table_exists(model._meta.db_table)
    object_types = CustomObjectType.objects
    if context_branch_id is None:
        object_types = object_types.using(DEFAULT_DB_ALIAS)
    return not object_types.filter(pk=cot_id).exists()


class CustomObjectQuerySet(RestrictedQuerySet):
    """Custom objects' queryset: empty for a type the database it reads doesn't have."""

    def using(self, alias):
        queryset = super().using(alias)
        if alias == DEFAULT_DB_ALIAS and type_absent_from_context(self.model, using=alias):
            return queryset.none()
        return queryset


class CustomObjectManager(models.Manager.from_queryset(CustomObjectQuerySet)):
    """Custom objects' manager: empty for a type the active context doesn't have."""

    def get_queryset(self):
        queryset = super().get_queryset()
        if type_absent_from_context(self.model):
            return queryset.none()
        return queryset


class CustomObject(
    OwnerMixin,
    BookmarksMixin,
    ChangeLoggingMixin,
    CloningMixin,
    ContactsMixin,
    CustomLinksMixin,
    CustomValidationMixin,
    ExportTemplatesMixin,
    JournalingMixin,
    NotificationsMixin,
    EventRulesMixin,
    TagsMixin,
    *_custom_object_compat_bases,
    _BaseModelCleanMixin,
    BaseModel,
    metaclass=_GeneratedModelBase,
):
    """
    Base class for dynamically generated custom object models.

    This abstract model serves as the foundation for all custom object types created
    through the CustomObjectType system. When a CustomObjectType is created, a concrete
    model class is dynamically generated that inherits from this base class and includes
    the specific fields defined in the CustomObjectType's schema.

    This class should not be used directly - instead, use CustomObjectType.get_model()
    to create concrete model classes for specific custom object types.

    Custom validation
    -----------------
    NetBox's CUSTOM_VALIDATORS setting is supported. Use the COT slug as the key:

        CUSTOM_VALIDATORS = {
            "netbox_custom_objects.<cot-slug>": [
                {"<field_name>": {"min_length": 5}},
            ],
        }

    Attributes:
        _generated_table_model (property): Indicates this is a generated table model
    """

    objects = CustomObjectManager()

    class Meta:
        abstract = True

    def _coerce_nullable_unique_chars(self):
        """Store blank unique text values as NULL so two blank objects don't collide.

        ``BaseModel`` only coerces CharFields; longtext fields are TextFields, so
        extend the check to those too.
        """
        super()._coerce_nullable_unique_chars()
        for field in self._meta.concrete_fields:
            if (
                isinstance(field, models.TextField)
                and field.null
                and field.unique
                and getattr(self, field.attname, None) == ''
            ):
                setattr(self, field.attname, None)

    @classmethod
    def resolve_field_aliases(cls, data):
        """Rewrite *data* keys to this model's current field names.

        Called by netbox-branching's ``update_object()`` and
        ``ChangeDiff._update_conflicts()`` when a CustomObjectTypeField has
        been renamed between an ObjectChange recording and its replay.  Walks
        each field's rename history via ObjectChange records.  Unknown keys
        are preserved as-is; on collision the non-None value wins (see
        ``_set_with_collision_preference``).

        Only top-level keys are rewritten.  All current field-name carriers
        (scalar columns, FK ``_id`` keys, M2M target lists, polymorphic
        ``{content_type, object_id}`` payloads) appear at the top level, so
        this is sufficient today.  A future field type that stores user-field
        names as nested-dict keys would need a recursive walk.
        """
        if not data:
            return data

        cot_id_str = extract_cot_id_from_model_name(cls.__name__.lower())
        if cot_id_str is None:
            return data

        field_names = {f.name for f in cls._meta.get_fields()}

        # Collect the keys that don't match a current field name so we can do
        # one batched ObjectChange query instead of one per unknown key.  The
        # polymorphic M2M sidecar is never a field name.
        unknown_keys = []
        for raw_key in data:
            key = 'custom_field_data' if raw_key == 'custom_fields' else raw_key
            if key not in field_names and key != POLY_M2M_SIDECAR_KEY:
                unknown_keys.append(key)
        cot = None
        rename_map = {}
        if unknown_keys:
            # Fetched in the active context: the class may have been built in another one.
            cot = CustomObjectType.objects.filter(pk=int(cot_id_str)).first()
            if cot is None:
                return data
            rename_map = _build_rename_map(cot, unknown_keys)

        result = {}
        for raw_key, value in data.items():
            # Honour custom_fields → custom_field_data the same way update_object
            # used to, so this hook is a true superset of the previous behaviour.
            key = 'custom_field_data' if raw_key == 'custom_fields' else raw_key
            if key in field_names:
                _set_with_collision_preference(result, key, value)
                continue
            translated = _translate_renamed_field_name(cot, key, rename_map=rename_map)
            if translated and translated in field_names:
                _set_with_collision_preference(result, translated, value)
            else:
                # Unknown key (e.g. removed field) — preserve raw key so callers
                # that inspect the dict for non-field metadata can still see it.
                _set_with_collision_preference(result, raw_key, value)
        return result

    @classmethod
    def deserialize_object(cls, data, pk=None):
        """ObjectChange.apply() hook for CREATE actions.

        Builds against the context-aware ``fresh_model`` (not Django's default
        ``apps.get_model`` lookup, which would return main's class with the
        wrong column set inside a branch).  Stashes ``data`` in
        ``_deferred_co_field_data`` so squash-ordering — a CO CREATE replayed
        before its field's CREATE — can apply the values via raw UPDATE once
        each column is added.
        """
        cot_id_str = extract_cot_id_from_model_name(cls.__name__.lower())
        if cot_id_str is None:
            return _deserialize_object(cls, data, pk=pk)
        cot_id = int(cot_id_str)

        # get_model() regenerates if a field has changed since the model was cached,
        # e.g. one created earlier in the same merge.
        try:
            cot = CustomObjectType.objects.get(pk=cot_id)
            fresh_model = cot.get_model()
        except CustomObjectType.DoesNotExist:
            fresh_model = cls

        resolved = fresh_model.resolve_field_aliases(data)

        obj = fresh_model()
        if pk is not None:
            obj.pk = pk
        m2m_data = {}
        # Polymorphic M2M data: keys named by serialize_object's sidecar
        # (POLY_M2M_SIDECAR_KEY) — explicit so we don't rely on _field_objects
        # (empty when squash replays the CO CREATE before its field CREATE)
        # or value-shape guessing.
        poly_m2m_field_names = {
            entry['name']
            for entry in (resolved.get(POLY_M2M_SIDECAR_KEY) or ())
            if isinstance(entry, dict) and entry.get('name')
        }
        poly_m2m_data = {}
        field_names = {f.name for f in fresh_model._meta.get_fields()}

        for attr, value in resolved.items():
            if attr == POLY_M2M_SIDECAR_KEY:
                continue
            # Tags via the standard NetBox path (Tag rows are looked up by name).
            if attr == 'tags' and is_taggable(fresh_model):
                tag_model = apps.get_model('extras', 'Tag')
                m2m_data['tags'] = list(tag_model.objects.filter(name__in=value or []))
                continue
            if attr in poly_m2m_field_names:
                poly_m2m_data[attr] = value or []
                continue
            if attr not in field_names:
                # Unknown attribute (likely a removed field) — preserve it as a
                # Python attribute so downstream code (e.g. _deferred_co_field_data)
                # can still see it.
                setattr(obj, attr, value)
                continue
            try:
                f = fresh_model._meta.get_field(attr)
            except FieldDoesNotExist:
                setattr(obj, attr, value)
                continue
            if isinstance(f, ManyToManyField):
                m2m_data[attr] = value
            elif isinstance(f, ForeignKey):
                # FK values arrive as the related PK; assign via the _id column.
                setattr(obj, f.attname, value)
            else:
                # Coerce via to_python() for datetimes etc; fall back to raw on parse failure.
                try:
                    setattr(obj, attr, f.to_python(value))
                except (ValidationError, ValueError, TypeError):
                    setattr(obj, attr, value)

        table_name = fresh_model._meta.db_table
        full_data = dict(data)

        class _Deserialized:
            object = obj

            def save(self, using=None, **_kwargs):
                _using = using or DEFAULT_DB_ALIAS
                # Polymorphic M2M rows are written with the object (CustomObject._save_table()),
                # directly into the through table on _using.  That bypasses manager.add() →
                # m2m_changed → handle_changed_object, which can route across DB aliases.
                if poly_m2m_data:
                    obj.__dict__.setdefault('_pending_polymorphic_m2m_rows', {}).update(poly_m2m_data)
                models.Model.save_base(obj, using=_using, raw=True)
                obj_pk = obj.pk  # captures auto-assigned PK
                # Re-apply M2M relations.  A field's through table can be missing from
                # this schema (squash ordering — the field's own CREATE replays later);
                # check first, as in a branch a query for it would fall through to
                # main's table.  Its values are then not applied.
                for accessor, related_pks in m2m_data.items():
                    if not hasattr(obj, accessor):
                        logger.debug(
                            'deserialize_object: skipped M2M %r on %s pk=%s (descriptor unbound)',
                            accessor,
                            table_name,
                            obj_pk,
                        )
                        continue
                    manager = getattr(obj, accessor)
                    through = manager.through
                    # Only this plugin's through tables can be missing.  Check the connection
                    # the manager writes through, which the router picks.
                    through_conn = connections[router.db_for_write(through, instance=obj)]
                    if through._meta.app_label == APP_LABEL and not _table_exists(
                        through._meta.db_table, conn=through_conn
                    ):
                        logger.debug(
                            'deserialize_object: skipped M2M %r on %s pk=%s (through table absent)',
                            accessor,
                            table_name,
                            obj_pk,
                        )
                        continue
                    manager.set(related_pks)
                # Stash full data for deferred column updates (squash ordering fix).
                deferred = _deferred_co_field_data.get()
                if deferred is None:
                    deferred = {}
                    _deferred_co_field_data.set(deferred)
                if table_name not in deferred:
                    deferred[table_name] = {}
                deferred[table_name][obj_pk] = {'data': full_data}

        return _Deserialized()

    def _render_display_expression(self):
        """Render the COT display_expression; return stripped result or None."""
        # All access inside the try so a bad expression or value (including RelatedObjectDoesNotExist
        # from custom_object_type access) falls through to the primary-field fallback.
        try:
            expression = getattr(self.custom_object_type, 'display_expression', '')
            if not expression:
                return None
            template, names = _compile_display_expression(expression)
            # Except the PK, only the fields the expression names, since a related field's value costs queries.
            pk = '' if self.pk is None else self.pk
            ctx = {'id': pk, 'pk': pk}
            for field_info in self._field_objects.values():
                field_name = field_info['name']
                if field_name not in names:
                    continue
                field_type = FIELD_TYPE_CLASS[field_info['field'].type]()
                try:
                    value = field_type.get_display_value(self, field_name)
                    ctx[field_name] = '' if value is None else value
                except _DISPLAY_VALUE_ERRORS:
                    ctx[field_name] = ''
            rendered = template.render(**ctx).strip()
            return rendered or None
        except _DISPLAY_RENDER_ERRORS:
            return None

    @property
    def _display(self):
        """
        The rendered display_expression, or None without one.

        Indexed for search (see register_custom_object_search_index()), so global and quick
        search match the name users see. Field names can't start with an underscore, so this
        can't clash with a field.
        """
        return self._render_display_expression()

    def __str__(self):
        # If the COT defines a Jinja2 display expression, try that first.
        rendered = self._render_display_expression()
        if rendered:
            return rendered

        # Fall back to single-primary-field display name.
        primary_field = self._field_objects.get(self._primary_field_id, None)
        primary_field_value = None
        if primary_field:
            field_type = FIELD_TYPE_CLASS[primary_field['field'].type]()
            try:
                primary_field_value = field_type.get_display_value(self, primary_field['name'])
            except AttributeError:
                primary_field_value = None
        if not primary_field_value:
            if self.pk is None:  # post-delete: pk is cleared by Django's Model.delete()
                return str(self.custom_object_type.display_name)
            return f'{self.custom_object_type.display_name} {self.id}'
        return str(primary_field_value) or str(self.id)

    def clean(self):
        super().clean()
        # CustomValidationMixin.clean() (called above) fires the post_clean signal whose
        # receiver looks up validators under 'netbox_custom_objects.table{id}model' — an
        # internal name users cannot discover.  Also run validators under the slug key so
        # users can write: CUSTOM_VALIDATORS = {"netbox_custom_objects.my-slug": [...]}
        slug_key = f'{APP_LABEL}.{self.custom_object_type.slug}'
        validators = get_config_value_ci(get_config().CUSTOM_VALIDATORS, slug_key, default=[])
        if validators:
            run_validators(self, validators)

    def serialize_object(self, exclude=None):
        """Standard serialization plus polymorphic-field metadata.

        For polymorphic MULTIOBJECT fields, also appends
        ``[{content_type, object_id}, ...]`` per field (Django's serializer
        skips them — the descriptor isn't on ``_meta``).  For both polymorphic
        OBJECT and MULTIOBJECT, emits a sidecar of ``[{name, pk}, ...]`` so
        the squash dependency resolver in ``branching.py`` can order the
        field's CREATE before the CO's CREATE — without it, squash would
        apply the CO before the columns/through exist.
        """
        data = super().serialize_object(exclude=exclude)
        field_objects = getattr(type(self), '_field_objects', None) or {}
        poly_entries = []
        for fo in field_objects.values():
            field = fo['field']
            if not field.is_polymorphic:
                continue
            if field.type not in (
                CustomFieldTypeChoices.TYPE_OBJECT,
                CustomFieldTypeChoices.TYPE_MULTIOBJECT,
            ):
                continue
            if exclude and field.name in exclude:
                continue
            poly_entries.append({'name': field.name, 'pk': field.pk})
            if field.type != CustomFieldTypeChoices.TYPE_MULTIOBJECT:
                continue
            # MULTIOBJECT-only: append the through-table rows.
            try:
                manager = getattr(self, field.name)
                through = manager._get_through_model()
            except (AttributeError, LookupError):
                continue
            rows = list(through.objects.filter(source_id=self.pk).values('content_type_id', 'object_id'))
            if not rows:
                data[field.name] = []
                continue
            ct_ids = {r['content_type_id'] for r in rows}
            ct_map = {ct.id: f'{ct.app_label}.{ct.model}' for ct in ContentType.objects.filter(id__in=ct_ids)}
            data[field.name] = [
                {'content_type': ct_map.get(r['content_type_id']), 'object_id': r['object_id']}
                for r in rows
                if r['content_type_id'] in ct_map
            ]
        if poly_entries:
            data[POLY_M2M_SIDECAR_KEY] = poly_entries
        return data

    @property
    def _generated_table_model(self):
        # An indication that the model is a generated table model.
        return True

    def _save_table(self, raw=False, cls=None, force_insert=False, force_update=False, using=None, update_fields=None):
        """Also write polymorphic multi-object rows assigned to this object (see
        PolymorphicM2MDescriptor.__set__()).

        Both save() and save_base() (used by deserialize_object()) come through here.  The
        rows are written once the object's row is, before post_save, so its change record
        has them, and in the same transaction.
        """
        pending = self.__dict__.get('_pending_polymorphic_m2m_rows')
        if not pending:
            return super()._save_table(raw, cls, force_insert, force_update, using, update_fields)
        with transaction.atomic(using=using, savepoint=False):
            updated = super()._save_table(raw, cls, force_insert, force_update, using, update_fields)
            self._apply_polymorphic_m2m_rows(pending, using)
        del self.__dict__['_pending_polymorphic_m2m_rows']
        return updated

    def _apply_polymorphic_m2m_rows(self, rows_by_field, using):
        """Replace the rows of polymorphic multi-object fields with *rows_by_field*, as
        ``{field_name: [{'content_type': 'app_label.model', 'object_id': id}, ...]}``, on
        connection *using*."""
        schema_conn = connections[using]
        for field_name, rows in rows_by_field.items():
            through_table = through_table_name_for(self.custom_object_type_id, field_name)
            # Only this schema's own table: in a branch, an unqualified query for a table it
            # lacks falls through to main's.
            if not _table_exists(through_table, conn=schema_conn):
                # A new object's can be missing in a squash merge, until the field's own
                # create is replayed.
                logger.log(
                    logging.DEBUG if self._state.adding else logging.WARNING,
                    'Not setting %r on %s pk=%s: its table %s is missing from this schema',
                    field_name,
                    self._meta.db_table,
                    self.pk,
                    through_table,
                )
                continue
            _apply_poly_m2m_rows(schema_conn, through_table, self.pk, rows)
            getattr(self, '_prefetched_objects_cache', {}).pop(field_name, None)

    def refresh_from_db(self, *args, **kwargs):
        # Discard rows assigned but not yet saved, like the object's other unsaved values.
        self.__dict__.pop('_pending_polymorphic_m2m_rows', None)
        super().refresh_from_db(*args, **kwargs)

    def delete(self, *args, **kwargs):
        # In a branch, the collector deletes the through rows with ``delete_branch_through_rows()``.
        if _get_schema_connection() is not connection:
            return super().delete(*args, **kwargs)
        # Two prep steps before super() so the deletion collector doesn't
        # raise traversing reverse FKs from through models:
        #   1. Realign each through's ``source`` FK to ``type(self)`` —
        #      isinstance(instance, fk.related_model) otherwise sees two
        #      Table*Model classes and fails.
        #   2. Temporarily unregister throughs whose physical table is gone
        #      (squash revert drops field-CREATEs before CO-CREATEs, so the
        #      CO's collector hits ``relation does not exist`` otherwise).
        cls = type(self)
        # The trailing underscore keeps type 21 from matching type 212's throughs.
        prefix = f'through_{cls._meta.db_table}_'
        registry = apps.all_models.get(APP_LABEL, {})
        existing_tables = connection.introspection.table_names()
        hidden = {}
        for name, through in list(registry.items()):
            if not name.startswith(prefix):
                continue
            if through._meta.db_table not in existing_tables:
                hidden[name] = registry.pop(name)
                continue
            for fk_name in ('source', 'target'):
                try:
                    field = through._meta.get_field(fk_name)
                except FieldDoesNotExist:
                    continue
                remote_meta = getattr(field.remote_field.model, '_meta', None)
                if remote_meta is None or remote_meta.label != cls._meta.label:
                    continue
                field.remote_field.model = cls
                field.__dict__.pop('related_model', None)
        try:
            return super().delete(*args, **kwargs)
        finally:
            registry.update(hidden)

    @property
    def clone_fields(self):
        """
        Return a tuple of field names that should be cloned when this object is cloned.
        This property dynamically determines which fields to clone based on the
        is_cloneable flag on the associated CustomObjectTypeField instances.
        """
        if not hasattr(self, 'custom_object_type_id'):
            return ()

        # Get all fields where is_cloneable=True for this custom object type
        cloneable_fields = self.custom_object_type.fields.filter(is_cloneable=True).values_list('name', 'type')

        names = []
        for name, field_type in cloneable_fields:
            # Coordinates fields have no single column; clone the two backing columns.
            if field_type == CustomObjectFieldTypeChoices.TYPE_COORDINATES:
                names += [f'{name}_latitude', f'{name}_longitude']
            elif field_type == CustomObjectFieldTypeChoices.TYPE_URL:
                names += [name, f'{name}_title']
            else:
                names.append(name)

        return tuple(names)

    def get_absolute_url(self):
        return reverse(
            'plugins:netbox_custom_objects:customobject',
            kwargs={
                'pk': self.pk,
                'custom_object_type': self.custom_object_type.slug,
            },
        )

    def get_list_url(self):
        return reverse(
            'plugins:netbox_custom_objects:customobject_list',
            kwargs={'custom_object_type': self.custom_object_type.slug},
        )

    @classmethod
    def _get_viewname(cls, action=None, rest_api=False):
        if rest_api:
            return f'plugins-api:netbox_custom_objects-api:customobject-{action}'
        return f'plugins:netbox_custom_objects:customobject_{action}'

    @classmethod
    def _get_action_url(cls, action=None, rest_api=False, kwargs=None):
        if kwargs is None:
            kwargs = {}
        kwargs['custom_object_type'] = cls.custom_object_type.slug
        return reverse(cls._get_viewname(action, rest_api), kwargs=kwargs)


class CustomObjectConfigContextMixin(ConfigContextModel):
    """ConfigContextModel variant for dynamically generated custom object models.

    Inherits ``local_context_data`` (a JSONField) and its ``clean()`` validator
    from NetBox's ``ConfigContextModel``.  Custom objects have none of the fixed
    site/tenant/role attributes that ``ConfigContext.get_for_object()`` reads, so
    we can't hand a custom object to it directly.  Instead, by convention (issue
    #98), a single non-polymorphic OBJECT field named ``site`` / ``tenant`` /
    ``role`` / ``platform`` / ``location`` / ``device_type`` / ``cluster`` and
    pointing at the matching NetBox model feeds that assignment dimension.  We
    build a proxy from those fields and reuse ``get_for_object`` so all of
    NetBox's matching, hierarchy walking, and weight ordering apply.  When no
    such field exists we fall back to local-data-only.
    """

    class Meta:
        abstract = True

    def _config_context_dimension_fields(self):
        """Return this type's convention fields that feed a config context dimension."""
        return config_context_dimension_fields(
            self.custom_object_type.fields.filter(
                type=CustomFieldTypeChoices.TYPE_OBJECT,
                is_polymorphic=False,
                name__in=CONFIG_CONTEXT_DIMENSION_FIELDS.keys(),
            ).select_related('related_object_type')
        )

    def _config_context_source(self, dimension_fields=None):
        """Proxy populated from convention-named OBJECT fields, or None if none match.

        Only honours a field whose *name* and *target model* both match the
        convention, so a mistyped/mispointed field is silently ignored rather
        than feeding the wrong dimension.  *dimension_fields* lets a caller that
        renders many objects of one type look the fields up once.
        """
        from types import SimpleNamespace

        if dimension_fields is None:
            dimension_fields = self._config_context_dimension_fields()
        if not dimension_fields:
            return None
        dims = dict.fromkeys(CONFIG_CONTEXT_DIMENSION_FIELDS)
        for name in dimension_fields:
            dims[name] = getattr(self, name, None)
        proxy = SimpleNamespace(**dims)
        # get_for_object() only calls tags.slugs(); read them via all() so prefetched
        # tags don't cost a query.
        tag_slugs = sorted(tag.slug for tag in self.tags.all())
        proxy.tags = SimpleNamespace(slugs=lambda: tag_slugs)
        return proxy

    def get_config_context(self):
        """Merge ConfigContexts applicable to referenced dimension objects, then
        overlay ``local_context_data`` (which takes precedence)."""
        return self._render_config_context(self._config_context_source())

    def _render_config_context(self, source, source_data=None):
        """Merge the ConfigContexts for *source* (a proxy from
        ``_config_context_source()``, or ``None``), then overlay
        ``local_context_data``.  Takes a pre-built *source* so a caller that also
        needs the source-context list (the detail tab) can build the proxy once
        instead of paying for the ``cot.fields`` lookup twice.  *source_data*, if
        given, is the already-merged source context data to use instead.
        """
        if source_data is None:
            source_data = _merged_source_context_data(source)
        # Copy: source_data may be shared with other objects (see ConfigContextRenderer).
        data = dict(source_data)
        if self.local_context_data:
            data = deepmerge(data, self.local_context_data)
        return data


def config_context_dimension_fields(fields):
    """
    Return ``{name: field}`` for the fields among *fields* that feed a config
    context dimension: a non-polymorphic OBJECT field whose name and target model
    both match ``CONFIG_CONTEXT_DIMENSION_FIELDS``.
    """
    dimension_fields = {}
    for field in fields:
        target = CONFIG_CONTEXT_DIMENSION_FIELDS.get(field.name)
        if target is None or field.type != CustomFieldTypeChoices.TYPE_OBJECT or field.is_polymorphic:
            continue
        ct = field.related_object_type
        if ct is not None and (ct.app_label, ct.model) == target:
            dimension_fields[field.name] = field
    return dimension_fields


def _merged_source_context_data(source):
    """Merge the data of every ConfigContext that applies to *source* (or ``{}``)."""
    data = {}
    if source is not None:
        contexts = ConfigContext.objects.get_for_object(source, aggregate_data=True) or []
        for context in contexts:
            data = deepmerge(data, context)
    return data


class ConfigContextRenderer:
    """
    Render config context for many custom objects, sharing work between them.

    Finding the source contexts for an object takes several queries.  Objects with
    the same dimension objects and tags get the same source contexts, so their
    merged data is computed once per distinct combination, and each type's
    dimension fields are looked up once.  Use one renderer per request: it
    remembers source data for its lifetime.
    """

    def __init__(self):
        self._dimension_fields = {}
        self._source_data = {}

    def render(self, obj):
        cot_id = obj.custom_object_type.pk
        if cot_id not in self._dimension_fields:
            self._dimension_fields[cot_id] = obj._config_context_dimension_fields()
        source = obj._config_context_source(self._dimension_fields[cot_id])
        if source is None:
            return obj._render_config_context(None, source_data={})
        key = (
            tuple(getattr(getattr(source, name), 'pk', None) for name in CONFIG_CONTEXT_DIMENSION_FIELDS),
            tuple(source.tags.slugs()),
        )
        if key not in self._source_data:
            self._source_data[key] = _merged_source_context_data(source)
        return obj._render_config_context(source, source_data=self._source_data[key])


def validate_pep440(value):
    """Validate that *value* is a valid PEP 440 version string."""
    if not value:
        return
    try:
        Version(value)
    except InvalidVersion:
        raise ValidationError(
            _("'%(value)s' is not a valid version string (expected e.g. '1.0.0')."),
            params={'value': value},
        )


class CustomObjectType(NetBoxModel):
    # Class-level cache for generated models
    # Branch-aware model cache keyed by (cot_id, branch_id_or_None).  Only main's
    # class (branch_id=None) is registered in apps.all_models so that
    # content_type.model_class() resolves to a class with main's column set —
    # branches may have renamed columns that don't exist in main.
    _model_cache = {}
    # Registered classes found to have every field after their cache entry was evicted, with the cache generation
    # of that check: {(cot_id, branch_id): (model, generation)}.
    _complete_evicted_models = {}
    # Bumped by every cache clear, so a completeness answer given before a clear is never reused.
    _cache_generation = 0
    # Per-(cot, branch) through-model registry: {(cot_id, branch_id): {name: through}}.
    # Each context owns its through class so the source FK is set once at
    # generation time and never mutated to follow another context's CO class.
    _through_model_cache = {}
    # Reverse accessors main's classes have installed, per type: {cot_id: {(target label, name)}}.
    _reverse_accessor_cache = {}
    # Reverse accessors a branch's classes have installed on that branch's custom object
    # classes: {(cot_id, branch_id): {(target label, name)}}.
    _branch_reverse_accessor_cache = {}
    _global_lock = threading.RLock()
    _ON_DELETE_SQL = {
        ObjectFieldOnDeleteChoices.CASCADE: 'CASCADE',
        ObjectFieldOnDeleteChoices.SET_NULL: 'SET NULL',
        ObjectFieldOnDeleteChoices.PROTECT: 'RESTRICT',
    }
    # pg_constraint.confdeltype of each ON DELETE action above
    _ON_DELETE_CONFDELTYPE = {
        'CASCADE': 'c',
        'SET NULL': 'n',
        'RESTRICT': 'r',
    }
    name = models.CharField(
        max_length=100,
        unique=True,
        validators=(
            RegexValidator(
                regex=r'^[a-z0-9]+(_[a-z0-9]+)*$',
                message=_(
                    'Only lowercase alphanumeric characters and underscores are allowed. '
                    'Names may not start or end with an underscore, and double underscores are not permitted.'
                ),
            ),
        ),
    )
    description = models.CharField(verbose_name=_('description'), max_length=200, blank=True)
    comments = models.TextField(verbose_name=_('comments'), blank=True)
    version = models.CharField(max_length=50, blank=True, validators=[validate_pep440])
    verbose_name = models.CharField(max_length=100, blank=True)
    verbose_name_plural = models.CharField(max_length=100, blank=True)
    slug = models.SlugField(max_length=100, unique=True, db_index=True, blank=False)
    group_name = models.CharField(
        max_length=100,
        db_index=True,
        blank=True,
        help_text=_('Used to group similar custom object types in the navigation menu'),
    )
    display_expression = models.CharField(
        max_length=500,
        blank=True,
        verbose_name=_('display expression'),
        help_text=_(
            'Optional Jinja2 template for the object display name. '
            'Reference field values by name, e.g. <code>{{ name }} - {{ manufacturer }}</code>. '
            'Undefined fields resolve to an empty string — use '
            '<code>{% if field %}{{ field }}{% endif %}</code> to suppress trailing separators. '
            'Leave blank to use the field marked as primary name field, if any.'
        ),
    )
    schema_document = models.JSONField(
        blank=True,
        null=True,
        help_text=_(
            'The last schema document applied to this Custom Object Type. '
            'Serves as the source of truth for schema history, including tombstoned fields.'
        ),
    )
    next_schema_id = models.PositiveIntegerField(
        default=0,
        editable=False,
        help_text=_(
            'Monotonically increasing counter tracking the highest schema_id ever assigned '
            'to a field on this Custom Object Type. Never decreases, even after field deletion.'
        ),
    )
    cache_timestamp = models.DateTimeField(auto_now=True, help_text=_('Timestamp used for cache invalidation'))
    object_type = models.OneToOneField(
        ObjectType, on_delete=models.CASCADE, related_name='custom_object_types', null=True, blank=True, editable=False
    )
    config_context_enabled = models.BooleanField(
        default=False,
        verbose_name=_('config context support'),
        help_text=_(
            'Enable local config context data on objects of this type. Can only be set when the type is created.'
        ),
    )

    class Meta:
        verbose_name = 'Custom Object Type'
        ordering = ('name',)
        constraints = [
            models.UniqueConstraint(
                Lower('name'),
                name='%(app_label)s_%(class)s_name',
                violation_error_message=_('A Custom Object Type with this name already exists.'),
            ),
        ]

    def __str__(self):
        return self.display_name

    def clean(self):
        # Guard against None (can arrive via update_object during branch revert)
        if self.custom_field_data is None:
            self.custom_field_data = {}
        super().clean()

        if not self.slug:
            raise ValidationError({'slug': _('Slug field cannot be empty.')})

        if self.display_expression:
            try:
                _compile_display_expression(self.display_expression)
            except _DISPLAY_COMPILE_ERRORS as e:
                raise ValidationError(
                    {
                        'display_expression': ValidationError(
                            _('Invalid Jinja2 syntax: %(error)s'),
                            params={'error': str(e)},
                            code='invalid',
                        ),
                    }
                ) from e

        # config_context_enabled is immutable after creation: the local_context_data
        # column is created once when the type's table is built (managed=False, no
        # migration), so flipping the flag would desync the generated model from the
        # physical schema (False→True makes every query raise "column does not exist").
        # Enforce on validated paths (forms, full_clean()); raw QuerySet.update()/save()
        # bypass clean() as with any Django model. (original is None only if the row was
        # deleted concurrently — nothing to compare against, so skip.)
        if self.pk:
            original = (
                CustomObjectType.objects.filter(pk=self.pk).values_list('config_context_enabled', flat=True).first()
            )
            if original is not None and self.config_context_enabled != original:
                raise ValidationError(
                    {'config_context_enabled': _('Config context support cannot be changed after creation.')}
                )

        # Enforce max number of COTs that may be created (max_custom_object_types)
        if not self.pk:
            max_cots = get_plugin_config('netbox_custom_objects', 'max_custom_object_types')
            if max_cots and CustomObjectType.objects.count() >= max_cots:
                raise ValidationError(
                    _(
                        'Maximum number of Custom Object Types ({max_cots}) '
                        'exceeded; adjust max_custom_object_types to raise this limit'
                    ).format(max_cots=max_cots)
                )

    @staticmethod
    def _active_branch_id():
        """Active Branch id, or None for main — second component of the cache key."""
        if not is_branching_enabled():
            return None
        from netbox_branching.contextvars import active_branch

        branch = active_branch.get()
        return branch.id if branch is not None else None

    @classmethod
    def clear_model_cache(cls, custom_object_type_id=None, *, all_branches=False):
        """Clear the cached generated model.

        Defaults to clearing only the current branch context's entry so the
        other context's class (which is registered in ``apps.all_models``)
        stays valid.  ``all_branches=True`` wipes every (cot, branch) entry,
        appropriate for COT deletion or full re-init.  ``custom_object_type_id=None``
        clears everything.
        """
        with cls._global_lock:
            cls._cache_generation += 1
            cls._complete_evicted_models.clear()
            if custom_object_type_id is not None:
                if all_branches:
                    for key in list(cls._model_cache):
                        if key[0] == custom_object_type_id:
                            cls._model_cache.pop(key, None)
                    for key in list(cls._through_model_cache):
                        if key[0] == custom_object_type_id:
                            cls._through_model_cache.pop(key, None)
                else:
                    branch_id = cls._active_branch_id()
                    cls._model_cache.pop((custom_object_type_id, branch_id), None)
                    cls._through_model_cache.pop((custom_object_type_id, branch_id), None)
            else:
                cls._model_cache.clear()
                cls._through_model_cache.clear()

        # Clear Django apps registry cache to ensure newly created models are recognized
        apps.get_models.cache_clear()

    @classmethod
    def _restore_main_through_registration(cls, cot_id, through_model_name):
        """Restore main's through to ``apps.all_models`` after a branch
        generation overwrote it (Django's metaclass auto-registers under the
        same name).  Keeps ``apps.get_model`` lookups returning main's class.
        """
        main_throughs = cls._through_model_cache.get((cot_id, None))
        if not main_throughs:
            return
        main_through = main_throughs.get(through_model_name)
        if main_through is None:
            return
        apps.all_models[APP_LABEL][through_model_name.lower()] = main_through

    @classmethod
    def get_cached_model(cls, custom_object_type_id, branch_id=None):
        """Cached model for (cot, branch), or None."""
        cache_entry = cls._model_cache.get((custom_object_type_id, branch_id))
        return cache_entry[0] if cache_entry else None

    @classmethod
    def get_cached_timestamp(cls, custom_object_type_id, branch_id=None):
        """Cached timestamp for (cot, branch), or None."""
        cache_entry = cls._model_cache.get((custom_object_type_id, branch_id))
        return cache_entry[1] if cache_entry else None

    @classmethod
    def get_current_cached_model(cls, custom_object_type_id, branch_id, current_timestamp):
        """
        Return the cached model if its timestamp is current and its registration
        has not been rolled back, otherwise return None.

        The caller must hold `_global_lock`.
        """
        cached, cached_timestamp = cls._model_cache.get((custom_object_type_id, branch_id), (None, None))
        if (
            cached is not None
            and cached_timestamp
            and cached_timestamp == current_timestamp
            and not _registration_rolled_back(cached)
        ):
            return cached
        return None

    def _should_install_inbound_accessor(self, inbound_field, owner_model, branch_id):
        """Return whether a current source model should provide an inbound reverse accessor.

        *inbound_field* is annotated with its type's ``owner_cache_timestamp``.  The caller
        must hold ``_global_lock``.
        """
        # Self-referential accessors are installed during model generation.
        if inbound_field.custom_object_type_id == self.id:
            return False
        current = self.get_current_cached_model(
            inbound_field.custom_object_type_id, branch_id, inbound_field.owner_cache_timestamp
        )
        return current is not None and current is owner_model

    @classmethod
    def _evict_models_cached_since(cls, cached_before):
        """
        Evict the models cached since *cached_before*, a copy of `_model_cache`.

        Their registered classes are no longer reused either.  The caller must hold
        `_global_lock`.
        """
        for key, entry in list(cls._model_cache.items()):
            if cached_before.get(key) is not entry:
                del cls._model_cache[key]
                cls._through_model_cache.pop(key, None)
                entry[0]._built_cache_timestamp = None
        apps.get_models.cache_clear()

    @classmethod
    def is_model_cached(cls, custom_object_type_id, branch_id=None):
        """True if a model is cached for (cot, branch)."""
        return (custom_object_type_id, branch_id) in cls._model_cache

    @classmethod
    def get_cached_through_model(cls, custom_object_type_id, through_model_name, branch_id=None):
        """Get a cached through model for a (cot, branch) context, or None."""
        return cls._through_model_cache.get((custom_object_type_id, branch_id), {}).get(through_model_name)

    @classmethod
    def get_cached_through_models(cls, custom_object_type_id, branch_id=None):
        """Get all cached through models for a (cot, branch) context."""
        return cls._through_model_cache.get((custom_object_type_id, branch_id), {})

    def serialize_object(self, exclude=None):
        # cache_timestamp is an internal cache-invalidation field; exclude it
        # from ObjectChange records so it doesn't appear as a tracked change.
        extra = ['cache_timestamp']
        combined = list(exclude or []) + extra
        return super().serialize_object(exclude=combined)

    def get_absolute_url(self):
        return reverse('plugins:netbox_custom_objects:customobjecttype', args=[self.pk])

    def get_list_url(self):
        return reverse(
            'plugins:netbox_custom_objects:customobject_list',
            kwargs={'custom_object_type': self.slug},
        )

    @classmethod
    def get_table_model_name(cls, table_id):
        return f'Table{table_id}Model'

    def _fetch_and_generate_field_attrs(
        self,
        fields,
        skip_object_fields=False,
        skip_cot_object_fields=False,
    ):
        field_attrs = {
            '_primary_field_id': -1,
            '_context_field_ids': [],
            # An object containing the table fields, field types and the chosen
            # names with the table field id as key.
            '_field_objects': {},
            '_trashed_field_objects': {},
            '_skipped_fields': set(),  # Track fields skipped due to recursion
        }
        fields_query = self.fields(manager='objects').all()

        # Create a combined list of fields that must be added and belong to the this
        # table.
        fields = list(fields) + list(fields_query)

        for field in fields:
            if field.type in [CustomFieldTypeChoices.TYPE_OBJECT, CustomFieldTypeChoices.TYPE_MULTIOBJECT]:
                if skip_object_fields:
                    continue
                # Only a COT target produces a LazyForeignKey that needs ready()'s
                # second pass; core-model targets and polymorphic GFKs resolve on
                # their own, so they stay even in the unsafe window (#637).
                if skip_cot_object_fields and field.targets_custom_object_type:
                    continue

            field_type = FIELD_TYPE_CLASS[field.type]()
            field_name = field.name

            try:
                model_field = field_type.get_model_field(field)
            except NotImplementedError:
                if field.related_object_type_id is None:
                    logger.debug(
                        'Skipping field %r (pk=%s) on COT %r: '
                        'related_object_type_id is NULL — field has no related type set.',
                        field.name,
                        field.pk,
                        self.slug,
                    )
                else:
                    logger.warning(
                        'Skipping field %r (pk=%s) on COT %r: related_object_type_id=%s '
                        'references a ContentType that no longer exists.',
                        field.name,
                        field.pk,
                        self.slug,
                        field.related_object_type_id,
                    )
                continue

            if isinstance(model_field, dict):
                # Polymorphic Object field: dict of {attr_name: field_or_descriptor}
                field_attrs.update(model_field)
            else:
                field_attrs[field.name] = model_field

            # Add to field objects only if the field was successfully generated
            field_attrs['_field_objects'][field.id] = {
                'field': field,
                'type': field_type,
                'name': field_name,
                'custom_object_type_id': self.id,
            }
            # TODO: Add "primary" support
            if field.primary:
                field_attrs['_primary_field_id'] = field.id
            if field.context:
                field_attrs['_context_field_ids'].append(field.id)

        return field_attrs

    def _after_model_generation(self, attrs, model):
        all_field_objects = {}
        all_field_objects.update(attrs['_field_objects'])
        all_field_objects.update(attrs['_trashed_field_objects'])

        # Get the set of fields that were skipped due to recursion
        skipped_fields = attrs.get('_skipped_fields', set())

        # Build a lookup from field name → Django field object using plain lists that
        # don't trigger _relation_tree.  _meta.get_field() for a name that isn't in
        # _forward_fields_map (e.g. tombstoned fields in _trashed_field_objects) falls
        # through to fields_map → _relation_tree → apps.get_models() → our get_models()
        # override → get_model() for every COT → infinite recursion.
        present_fields = {f.name: f for f in list(model._meta.local_fields) + list(model._meta.local_many_to_many)}

        # Per-(cot, branch) through models — fresh per context so their source FK
        # is set once at generation time and never mutated to follow another
        # context's CO class.  Main's throughs stay canonical in apps.all_models;
        # branch's throughs are kept private (we restore main's registration
        # after Django's metaclass auto-registers ours).
        branch_id = self._active_branch_id()
        through_models = []

        for field_object in all_field_objects.values():
            field_name = field_object['name']
            field_instance = field_object['field']

            # Skip fields that were skipped due to recursion
            if field_name in skipped_fields:
                continue

            if field_instance.is_polymorphic:
                if field_instance.type == CustomFieldTypeChoices.TYPE_OBJECT:
                    # Polymorphic GFK: no through model.
                    pass
                elif field_instance.type == CustomFieldTypeChoices.TYPE_MULTIOBJECT:
                    through_model = self._get_or_build_polymorphic_through(field_instance, model, branch_id)
                    self._register_context_through(branch_id, through_model)
                    if through_model and through_model not in through_models:
                        through_models.append(through_model)
                _wire_polymorphic_reverse_descriptors(field_instance)
                continue

            # Non-polymorphic: use safe present_fields lookup (avoids _relation_tree recursion).
            # Tombstoned fields (in _trashed_field_objects) won't be in present_fields.
            field = present_fields.get(field_name)
            if field is None:
                continue

            field_object['type'].after_model_generation(field_object['field'], model, field_name)

            # Collect through models from M2M fields — already fresh per CO from
            # MultiObjectFieldType.get_model_field → get_through_model.
            if hasattr(field, 'remote_field') and hasattr(field.remote_field, 'through'):
                through_model = field.remote_field.through
                if (
                    through_model
                    and through_model not in through_models
                    and hasattr(through_model._meta, 'app_label')
                    and through_model._meta.app_label == APP_LABEL
                ):
                    through_models.append(through_model)
                    self._register_context_through(branch_id, through_model)

        # Store through models on the model for yielding in get_models()
        model._through_models = through_models

        # Wire any inbound polymorphic reverse descriptors from other CO fields that
        # point at this model.  Handles the startup ordering problem: if the source COT
        # was generated before this target COT, _wire_polymorphic_reverse_descriptors()
        # called during the source's generation would have found model_class() == None
        # for this target and skipped it.  Now that the model class exists, re-wire.
        # get_for_model() only if the type has no object type yet: in a branch syncing the
        # type's deletion from main, it would create one in main again.
        own_ot_id = self.object_type_id or ObjectType.objects.get_for_model(model).pk
        for inbound_field in CustomObjectTypeField.objects.filter(
            is_polymorphic=True,
            related_object_types=own_ot_id,
        ).exclude(related_name=''):
            _wire_polymorphic_reverse_descriptors(inbound_field)

    def _get_or_build_polymorphic_through(self, field_instance, model, branch_id):
        """Return this context's through for a polymorphic MultiObject field,
        with its ``source`` FK pointing at *model*.

        Main reuses the apps-registered through so it doesn't diverge from
        apps.all_models (collector class-identity mismatch).  A branch always
        builds its own: the registered one is main's, and repointing its source
        FK would rewire main's class (#765).  For the same reason main never
        adopts a through that a branch built.
        """
        through_model = None
        if branch_id is None:
            try:
                through_model = model._meta.apps.get_model(APP_LABEL, field_instance.through_model_name)
            except LookupError:
                pass
            else:
                if self._is_branch_through(self.pk, through_model) or not self._is_polymorphic_through(
                    through_model, field_instance
                ):
                    through_model = None

        if through_model is None:
            field_type_obj = FIELD_TYPE_CLASS[CustomFieldTypeChoices.TYPE_MULTIOBJECT]()
            # Building it registers it, replacing any class of the same name.
            through_model = field_type_obj.get_polymorphic_through_model(
                field_instance, f'{APP_LABEL}.{model.__name__}'
            )

        # Point the source FK at this generation's class.  get_model() may run
        # several times (e.g. cache invalidation after a field save); a stale
        # source FK makes Django's Collector raise "Cannot query 'X': Must be
        # 'TableYModel' instance." during cascade delete.
        source_field = through_model._meta.get_field('source')
        source_field.remote_field.model = model
        source_field.related_model = model
        # Clear @cached_property so deletion collector rebuilds path from updated model.
        source_field.__dict__.pop('path_infos', None)
        source_field.__dict__.pop('reverse_path_infos', None)
        return through_model

    @classmethod
    def _is_branch_through(cls, cot_id, through_model):
        """True if *through_model* is cached for one of *cot_id*'s branch contexts.

        Reads ``_through_model_cache`` unlocked, so the caller must hold ``_global_lock``.
        """
        return any(
            bucket.get(through_model.__name__) is through_model
            for (bucket_cot_id, branch_id), bucket in cls._through_model_cache.items()
            if branch_id is not None and bucket_cot_id == cot_id
        )

    @staticmethod
    def _is_polymorphic_through(through_model, field_instance):
        """
        Return whether the through model matches the expected polymorphic structure.

        A field deleted and added again under its name, as polymorphic, has a through model of
        the same name, and a worker that missed the delete can still have the old one registered.
        """
        return through_model._meta.db_table == field_instance.through_table_name and {
            field.name for field in through_model._meta.concrete_fields
        } == {'id', 'source', 'content_type_id', 'object_id'}

    def _register_context_through(self, branch_id, through_model):
        """Cache *through_model* under (self.pk, branch_id) and, for branch
        contexts, restore main's canonical registration in apps.all_models
        (Django's metaclass auto-registered this branch-side through with the
        same name, overwriting main's entry)."""
        key = (self.pk, branch_id)
        bucket = type(self)._through_model_cache.setdefault(key, {})
        bucket[through_model.__name__] = through_model
        through_model._context_branch_id = branch_id
        if branch_id is not None:
            self._restore_main_through_registration(self.pk, through_model.__name__)

    @staticmethod
    def _collect_base_columns(model, user_field_names):
        """
        Return a list of dicts describing the concrete DB columns contributed by the
        CustomObject base class (mixins), excluding any user-defined field names.

        Each dict has keys:
          "name"        – DB column name (f.column, e.g. "site_id" for a FK field)
          "field_class" – Django field class name (e.g. "AutoField", "DateTimeField")
          "null"        – whether the column is nullable (bool)

        Using f.column (not f.name) so that the snapshot key matches the actual DB
        column name returned by DB introspection.  For non-FK fields f.name == f.column;
        for FK fields they differ (e.g. f.name='site', f.column='site_id').

        This snapshot is stored in schema_document["base_columns"] so that the
        post_migrate auto-heal handler (issue #391, Phase 2) can detect drift when
        NetBox upgrades add new columns to the mixin hierarchy.
        """
        return sorted(
            [
                {
                    'name': f.column,
                    'field_class': f.__class__.__name__,
                    'null': f.null,
                }
                for f in model._meta.concrete_fields
                if f.name not in user_field_names
            ],
            key=lambda e: e['name'],
        )

    def _store_base_column_snapshot(self, model):
        """
        Snapshot the current base columns into schema_document["base_columns"].

        Called immediately after the DB table is created by create_model() so that
        the snapshot reflects exactly what columns are present at birth.  Only the
        "base_columns" key is written; any existing keys in schema_document
        (e.g. "fields" written by the schema exporter) are preserved.
        """
        user_field_names = set(self.fields.values_list('name', flat=True))
        base_columns = self._collect_base_columns(model, user_field_names)
        doc = self.schema_document or {}
        doc['base_columns'] = base_columns
        CustomObjectType.objects.filter(pk=self.pk).update(schema_document=doc)
        self.schema_document = doc

    def get_collision_safe_order_id_idx_name(self):
        return f'tbl_order_id_{self.id}_idx'

    def get_database_table_name(self):
        return f'{USER_TABLE_DATABASE_NAME_PREFIX}{self.id}'

    @property
    def title_case_name(self):
        return title(self.verbose_name or self.name)

    @property
    def title_case_name_plural(self):
        return title(self.verbose_name or self.name) + 's'

    def get_verbose_name(self):
        return self.verbose_name or self.title_case_name

    def get_verbose_name_plural(self):
        return self.verbose_name_plural or self.title_case_name_plural

    @property
    def display_name(self):
        return self.get_verbose_name()

    @staticmethod
    def get_content_type_label(custom_object_type_id):
        custom_object_type = CustomObjectType.objects.get(pk=custom_object_type_id)
        return f'Custom Objects > {custom_object_type.display_name}'

    def get_display_expression_fields(self):
        """Return the fields the display_expression references."""
        if not self.display_expression:
            return []
        try:
            _, names = _compile_display_expression(self.display_expression)
        except _DISPLAY_COMPILE_ERRORS:  # an invalid expression renders nothing
            return []
        return [field for field in self.fields.all() if field.name in names]

    def register_custom_object_search_index(self, model):
        """
        Register *model*'s SearchIndex, building it on first use and keeping it on the model.

        Called on every get_model() cache hit, so it runs no query: the index comes from the
        fields the model was generated with, and is rebuilt only when the display expression
        has been set or cleared since.
        """
        has_display = bool(self.display_expression)
        search_index = model.__dict__.get('_search_index')
        if search_index is None or search_index.has_display != has_display:
            search_index = self._build_search_index(model, has_display)
            model._search_index = search_index
        label = f'{APP_LABEL}.{self.get_table_model_name(self.id).lower()}'
        registry['search'][label] = search_index

    def _build_search_index(self, model, has_display):
        # Use local_fields / local_many_to_many directly — calling _meta.get_field()
        # triggers Django's lazy _relation_tree which re-enters get_models() and
        # recurses through get_model() for every COT.
        present = {f.name for f in model._meta.local_fields} | {f.name for f in model._meta.local_many_to_many}
        fields = []
        display_attrs = []
        array_fields = set()
        for field_info in model._field_objects.values():
            field = field_info['field']
            if field.name not in present:
                continue
            if field.search_weight > 0:
                fields.append((field.name, field.search_weight))
                if field.type == CustomObjectFieldTypeChoices.TYPE_ARRAY:
                    array_fields.add(field.name)
            # Context fields surface as supplementary "attributes" on global search
            # results (issue #655), via the same generic CachedValue.display_attrs
            # mechanism every other NetBox model's SearchIndex uses. That mechanism
            # renders a field with plain getattr() (falling back to
            # get_<field>_display() for Django choices=), so it has no way to render
            # a MultiObject field's RelatedManager as anything meaningful -- exclude
            # those. Polymorphic and coordinates fields need no such exclusion: they
            # have no real backing column under the field's own name, so `present`
            # already filters them out above.
            if field.context and field.type != CustomFieldTypeChoices.TYPE_MULTIOBJECT:
                display_attrs.append(field.name)

        if has_display:
            fields.append(('_display', DISPLAY_EXPRESSION_SEARCH_WEIGHT))

        def get_field_value(instance, field_name):
            # Arrays as they're displayed ("2026-01-01, 2026-07-01"), not as a Python list's repr.
            if field_name in array_fields:
                return format_array_value(getattr(instance, field_name)) or None
            return SearchIndex.get_field_value(instance, field_name)

        attrs = {
            'model': model,
            'fields': tuple(fields),
            'display_attrs': tuple(display_attrs),
            'get_field_value': staticmethod(get_field_value),
            'get_attr_type': staticmethod(_search_attr_type),
            'has_display': has_display,
        }
        return type(
            f'{self.name}SearchIndex',
            (SearchIndex,),
            attrs,
        )

    def get_model(
        self,
        skip_object_fields=False,
        no_cache=False,
    ):
        """
        Generates a temporary Django model based on available fields that belong to
        this table. Returns cached model if available, otherwise generates and caches it.

        :param skip_object_fields: Don't add object or multiobject fields to the model
        :type skip_object_fields: bool
        :param no_cache: Force regeneration of the model, bypassing cache
        :type no_cache: bool
        :return: The generated model.
        :rtype: Model
        """
        branch_id = self._active_branch_id()
        # Other types whose reverse accessors this model needs once it's built.
        outdated_sources = set()
        # Other types whose cached models are repointed to this model.
        repointed_sources = set()

        # Lock guards the cache check, not the miss → re-cache window.  Two
        # threads can regenerate the same (cot_id, branch_id) in parallel;
        # both produce equivalent classes, so the duplication is wasteful but
        # not incorrect.  Worth it to avoid serialising all generation.
        outdated_entry = False
        with self._global_lock:
            if self.is_model_cached(self.id, branch_id) and not no_cache:
                model = self.get_current_cached_model(self.id, branch_id, self.cache_timestamp)
                if model is not None:
                    # registry["search"] is global, not per-branch — re-bind so
                    # post_save's search-cache handler sees this context's fields.
                    self.register_custom_object_search_index(model)
                    return model
                model = self.get_cached_model(self.id, branch_id)
                cached_timestamp = self.get_cached_timestamp(self.id, branch_id)
                outdated_entry = bool(cached_timestamp) and not _registration_rolled_back(model)

        # Either the cached model or this instance is out of date.  If it's this instance,
        # e.g. one loaded before another instance changed a field, use the type as it is
        # now: the model is built from the instance's own name, slug and display
        # expression, and rebuilding from this one would also evict a current model.
        # (Comparing timestamps by order would trust clocks that differ between hosts.)
        if outdated_entry:
            current = CustomObjectType.objects.filter(pk=self.pk).first()
            if current is not None and current.cache_timestamp != self.cache_timestamp:
                return current.get_model(skip_object_fields=skip_object_fields)

        with self._global_lock:
            if self.is_model_cached(self.id, branch_id) and not no_cache:
                # Only clear the current (cot_id, branch_id) entry.  Lazy
                # invalidation: each branch context detects its own stale
                # timestamp on next access — main's COT save propagates the
                # bumped cache_timestamp to branches via change-capture, so
                # they'll re-evaluate against their own row independently.
                self.clear_model_cache(self.id)

        # Avoid a dangling cross-COT FK reference when get_model() runs outside
        # ready()'s two-pass resolution, e.g. a plugin importing it at migrate
        # time (#637). Only COT-targeting Object/Multi-object fields can dangle
        # like this (core-model targets and polymorphic GFKs resolve on their
        # own), so this narrower flag is kept separate from the caller's own
        # skip_object_fields. Never cached (see below), so a later call
        # regenerates in full.
        skip_cot_object_fields = apps.get_app_config(APP_LABEL)._dynamic_model_creation_unsafe()

        # Generate the model outside the lock to avoid holding it during expensive operations
        model_name = self.get_table_model_name(self.pk)

        # TODO: Add other fields with "index" specified
        indexes = []

        meta = type(
            'Meta',
            (),
            {
                'apps': apps,
                'managed': False,
                'db_table': self.get_database_table_name(),
                'app_label': APP_LABEL,
                'ordering': ['id'],
                'indexes': indexes,
                'verbose_name': self.get_verbose_name(),
                'verbose_name_plural': self.get_verbose_name_plural(),
            },
        )

        attrs = {
            'Meta': meta,
            # Without a docstring Django generates one listing every field name, and core's
            # object types API shows it to any user as the model's description.
            '__doc__': 'An object of a Custom Object Type.',
            # Pickled by type id (see _reduce_generated_model); __getattr__ resolves it by name.
            '__module__': __name__,
            'custom_object_type': self,
            'custom_object_type_id': self.id,
            # Branch context this class was built for (None for main); lets a
            # branch-side delete tell its own registrations from main's.
            '_context_branch_id': branch_id,
            # The type's cache_timestamp this class was built from, to tell whether the
            # class registered for the type is current.  Set once the class is cached, so
            # the class of a failed or partial build is never reused.
            '_built_cache_timestamp': None,
        }

        # Pass the generating models set to field generation
        fields = []
        field_attrs = self._fetch_and_generate_field_attrs(
            fields,
            skip_object_fields=skip_object_fields,
            skip_cot_object_fields=skip_cot_object_fields,
        )

        attrs.update(**field_attrs)

        # Declare the type's constraints so full_clean() reports violations as validation
        # errors. Skipped while this app's migrations may be unapplied (the table may not
        # exist yet); the database enforces them regardless.
        if not skip_cot_object_fields:
            fields_by_schema_id = {
                entry['field'].schema_id: entry['field'] for entry in field_attrs['_field_objects'].values()
            }
            meta.constraints = [
                c
                for c in (
                    constraint.to_model_constraint(fields_by_schema_id, self.get_verbose_name())
                    for constraint in self.constraints.all()
                )
                if c is not None
            ]

        # Track which fields were skipped due to recursion for after_model_generation
        if '_skipped_fields' not in attrs:
            attrs['_skipped_fields'] = set()

        # Create the model class with a workaround for TaggableManager conflicts
        # Wrap the existing post_through_setup method to handle ValueError exceptions
        from taggit.managers import TaggableManager as TM

        # TM.post_through_setup is class-level state; serialize concurrent
        # generations so save/restore can't interleave across threads.
        with _taggable_manager_patch_lock:
            original_post_through_setup = TM.post_through_setup

            def wrapped_post_through_setup(manager, _resolved_model):
                # contribute_to_class() sets manager.model to the actual class
                # under construction *before* scheduling this call via
                # lazy_related_operation(); _resolved_model instead comes from
                # re-resolving the model by name through the app registry at
                # call time. If a prior generation for the same COT is still
                # registered under this model name when this fires, that
                # lookup resolves immediately against the stale class instead
                # of the one actually being built, so the new 'tags' field
                # never gets its own tagged_items GenericRelation -- silently
                # breaking tag cascade-delete (issue #629). manager.model is
                # never subject to that staleness, so use it instead.
                try:
                    return original_post_through_setup(manager, manager.model)
                except ValueError:
                    pass

            TM.post_through_setup = wrapped_post_through_setup

            # Optionally mix in config context support (local_context_data) when
            # the type opts in.  The mixin contributes a concrete column, so the
            # flag is only honoured at creation time (the table is built once via
            # schema_editor.create_model() and is otherwise managed=False).
            bases = (CustomObject, models.Model)
            if self.config_context_enabled:
                bases = (CustomObject, CustomObjectConfigContextMixin, models.Model)

            try:
                model = generate_model(
                    str(model_name),
                    bases,
                    attrs,
                )
            finally:
                TM.post_through_setup = original_post_through_setup

        # Until it's cached, relations to this type in this context resolve to this class.
        token = None
        if not (skip_object_fields or skip_cot_object_fields):
            token = _models_in_generation.set({**(_models_in_generation.get() or {}), (self.id, branch_id): model})
        try:
            # Suppress clear_cache() through the _model_cache write so a re-entrant
            # get_model() inside register_model → clear_cache → get_models() can hit
            # the cache instead of recursing into another generation.
            with _suppress_clear_cache():
                # Main's class is the canonical registration in apps.all_models;
                # branch's class is cached only.  Without this, content_type.model_class()
                # would return a class with the wrong column set across contexts.
                model_key = model_name.lower()
                if branch_id is None:
                    if model_key in apps.all_models[APP_LABEL]:
                        del apps.all_models[APP_LABEL][model_key]
                    apps.register_model(APP_LABEL, model)
                else:
                    main_class = self.get_cached_model(self.id, branch_id=None)
                    if main_class is not None:
                        apps.all_models[APP_LABEL][model_key] = main_class
                    # Else: branch class stays registered until main is generated —
                    # self-healing on the next main-context get_model() call.

                # _after_model_generation registers through models in
                # _through_model_cache and mutates apps.all_models; hold the lock so
                # concurrent get_model() calls for the same (cot_id, branch_id) can't
                # interleave their through-model registrations.
                with self._global_lock:
                    # Remove stale accessors first so polymorphic fields can reuse their names.
                    partial = skip_object_fields or skip_cot_object_fields
                    if branch_id is None:
                        self._update_reverse_accessors(model, partial=partial)
                    else:
                        self._update_branch_reverse_accessors(model, branch_id, partial=partial)

                    self._after_model_generation(attrs, model)

                    # _after_model_generation() can trigger a re-entrant get_model() for this
                    # same (cot_id, branch_id) -- e.g. a polymorphic field's
                    # related_object_types.all() rebuilding the relation tree and re-entering
                    # get_models() before the reentrancy guard is set -- which re-registers a
                    # different class under this key. Re-assert this call's own class so
                    # apps.all_models matches _model_cache and the return value below.
                    if branch_id is None and apps.all_models[APP_LABEL].get(model_key) is not model:
                        if model_key in apps.all_models[APP_LABEL]:
                            del apps.all_models[APP_LABEL][model_key]
                        apps.register_model(APP_LABEL, model)

                    # When this COT's model is regenerated (cache miss), non-polymorphic through
                    # models owned by OTHER COTs that point to this COT as their M2M target keep
                    # their target FK stale (pointing at the old model class).  Django's deletion
                    # collector finds those through FKs in the new model's related_objects and
                    # raises ValueError: "Cannot query X: Must be OldModel instance."
                    # Fix: walk all inbound non-polymorphic multiobject fields and patch the
                    # through model's target FK to the freshly generated model class.
                    # (Same pattern as the existing fix for polymorphic source FKs above at
                    # _after_model_generation lines 526-531.)
                    for inbound_field in (
                        CustomObjectTypeField.objects.filter(
                            related_object_type_id=self.object_type_id,
                            type=CustomFieldTypeChoices.TYPE_MULTIOBJECT,
                            is_polymorphic=False,
                        )
                        .annotate(owner_cache_timestamp=F('custom_object_type__cache_timestamp'))
                        .iterator()
                    ):
                        owner_model = CustomObjectType.get_cached_model(inbound_field.custom_object_type_id, branch_id)
                        install_accessor = self._should_install_inbound_accessor(inbound_field, owner_model, branch_id)
                        # Only a Multi-object field with a related_name has a reverse accessor.  A type
                        # being built resolves its relation to this class and installs the accessor.
                        if (
                            not install_accessor
                            and inbound_field.custom_object_type_id != self.id
                            and inbound_field.related_name
                            and model_in_generation(inbound_field.custom_object_type_id, branch_id) is None
                        ):
                            outdated_sources.add(inbound_field.custom_object_type_id)
                        # Patch only this branch context's classes; apps.all_models holds main's.
                        through_model = CustomObjectType.get_cached_through_model(
                            inbound_field.custom_object_type_id, inbound_field.through_model_name, branch_id
                        )
                        if through_model is None and owner_model is not None:
                            # A registered class reused for this context (see resolve_context_target())
                            # has its through model on its field, but not in the through cache.
                            owner_m2m_field = next(
                                (f for f in owner_model._meta.local_many_to_many if f.name == inbound_field.name),
                                None,
                            )
                            if owner_m2m_field is not None:
                                through_model = owner_m2m_field.remote_field.through
                        if through_model is None:
                            continue
                        try:
                            target_field = through_model._meta.get_field('target')
                        except FieldDoesNotExist:
                            continue
                        target_field.remote_field.model = model
                        target_field.related_model = model
                        # path_infos is a @cached_property on ForeignKey (see Django's
                        # related.py). Clear it so the path is rebuilt using the updated
                        # remote_field.model; stale cached path_infos would make Django's
                        # deletion collector compare obj against the old model class and
                        # raise ValueError: "Cannot query X: Must be OldModel instance."
                        target_field.__dict__.pop('path_infos', None)
                        target_field.__dict__.pop('reverse_path_infos', None)

                        # The owning COT's cached model holds the M2M field itself, which must
                        # agree with the through model's target; otherwise Django can't build the
                        # join and filtering on the field fails.
                        if owner_model is None:
                            continue
                        m2m_field = next(
                            (f for f in owner_model._meta.local_many_to_many if f.name == inbound_field.name),
                            None,
                        )
                        if m2m_field is None:
                            continue
                        if inbound_field.custom_object_type_id != self.id:
                            repointed_sources.add(inbound_field.custom_object_type_id)
                        m2m_field.remote_field.model = model
                        m2m_field.related_model = model
                        m2m_field.__dict__.pop('path_infos', None)
                        m2m_field.__dict__.pop('reverse_path_infos', None)
                        # The reverse accessor goes with it, onto the new class.
                        if install_accessor:
                            m2m_field.contribute_to_related_class(model, m2m_field.remote_field)

                    # Same staleness problem exists for direct FK fields (TYPE_OBJECT):
                    # when this COT is regenerated, any cached model for another COT that
                    # holds a LazyForeignKey pointing here still references the old class.
                    # Walk inbound non-polymorphic object fields and patch them too.
                    for inbound_fk_field in (
                        CustomObjectTypeField.objects.filter(
                            related_object_type_id=self.object_type_id,
                            type=CustomFieldTypeChoices.TYPE_OBJECT,
                            is_polymorphic=False,
                        )
                        .annotate(owner_cache_timestamp=F('custom_object_type__cache_timestamp'))
                        .iterator()
                    ):
                        owner_model = CustomObjectType.get_cached_model(
                            inbound_fk_field.custom_object_type_id, branch_id
                        )
                        install_accessor = self._should_install_inbound_accessor(
                            inbound_fk_field, owner_model, branch_id
                        )
                        if (
                            not install_accessor
                            and inbound_fk_field.custom_object_type_id != self.id
                            and model_in_generation(inbound_fk_field.custom_object_type_id, branch_id) is None
                        ):
                            outdated_sources.add(inbound_fk_field.custom_object_type_id)
                        if owner_model is None:
                            continue
                        # Use local_fields list — avoids _relation_tree → get_models() recursion.
                        fk_field = next(
                            (f for f in owner_model._meta.local_fields if f.name == inbound_fk_field.name),
                            None,
                        )
                        if fk_field is None:
                            continue
                        if inbound_fk_field.custom_object_type_id != self.id:
                            repointed_sources.add(inbound_fk_field.custom_object_type_id)
                        fk_field.remote_field.model = model
                        fk_field.related_model = model
                        fk_field.to = model
                        fk_field.__dict__.pop('path_infos', None)
                        fk_field.__dict__.pop('reverse_path_infos', None)
                        # The reverse accessor goes with it, onto the new class.
                        if install_accessor:
                            fk_field.contribute_to_related_class(model, fk_field.remote_field)

                    # Regenerate missing or outdated source models to install their
                    # reverse accessors on this model.  Done before it's cached, so no other
                    # thread gets it without them, and it stays uncached if one fails.
                    if outdated_sources and not (skip_object_fields or skip_cot_object_fields):
                        cached_before = dict(self._model_cache)
                        try:
                            for source in CustomObjectType.objects.filter(pk__in=outdated_sources):
                                source.get_model()
                        except BaseException:
                            # Sources built before the failure, and cached ones repointed above,
                            # relate to this incomplete class.
                            for source_id in repointed_sources:
                                cached_before.pop((source_id, branch_id), None)
                            self._evict_models_cached_since(cached_before)
                            raise

                    # Only cache fully-generated models.  Models generated with
                    # skip_object_fields=True or skip_cot_object_fields=True omit FK
                    # fields to other COTs; caching them would permanently hide those
                    # fields if a dependent COT triggers generation before this one in
                    # the startup loop (issue #408), or after a migrate-time call (#637).
                    if not (skip_object_fields or skip_cot_object_fields):
                        self._model_cache[(self.id, branch_id)] = (model, self.cache_timestamp)
                        model._built_cache_timestamp = self.cache_timestamp
                    _mark_registered_in_transaction(model)
        finally:
            if token is not None:
                _models_in_generation.reset(token)

        apps.clear_cache()
        ContentType.objects.clear_cache()

        # Register the global SearchIndex for this model
        self.register_custom_object_search_index(model)

        return model

    def _update_reverse_accessors(self, model, partial):
        """Update this type's reverse accessors after model regeneration in main.

        Preserve existing accessors if object fields were skipped.
        The caller must hold ``_global_lock``.
        """
        previous = self._reverse_accessor_cache.get(self.id, set())
        current = _reverse_accessors(model)
        if partial:
            self._reverse_accessor_cache[self.id] = previous | current
            return
        _retract_reverse_accessors(self.id, previous - current)
        self._reverse_accessor_cache[self.id] = current

    def _update_branch_reverse_accessors(self, model, branch_id, partial):
        """Update the reverse accessors this type's class installed in a branch context.

        A branch's object fields install their accessors on the branch's own class for the
        target type (see ``LazyForeignKey``), so an accessor of a field deleted or renamed in
        the branch is removed from that class.  The caller must hold ``_global_lock``.
        """
        key = (self.id, branch_id)
        previous = self._branch_reverse_accessor_cache.get(key, set())
        current = _reverse_accessors(model)
        if partial:
            self._branch_reverse_accessor_cache[key] = previous | current
            return
        _retract_reverse_accessors(self.id, previous - current, branch_id=branch_id)
        self._branch_reverse_accessor_cache[key] = current

    def get_model_with_serializer(self):
        from netbox_custom_objects.api.serializers import get_serializer_class

        model = self.get_model()
        get_serializer_class(model)
        return model

    @staticmethod
    def _fk_target_table(object_type):
        """DB table of *object_type*'s model, without generating a custom object model."""
        if object_type.app_label == APP_LABEL:
            cot_id = extract_cot_id_from_model_name(object_type.model)
            if cot_id is not None:
                return f'{USER_TABLE_DATABASE_NAME_PREFIX}{int(cot_id)}'
        model = object_type.model_class()
        if model is None:
            raise ValueError(f'No model for object type {object_type.app_label}.{object_type.model}')
        return model._meta.db_table

    def _lock_database_table(self, schema_conn):
        """Take ACCESS EXCLUSIVE on this type's table so concurrent FK hooks for it serialise."""
        with schema_conn.cursor() as cursor:
            cursor.execute(
                f'LOCK TABLE {schema_conn.ops.quote_name(self.get_database_table_name())} IN ACCESS EXCLUSIVE MODE'
            )

    def _field_fk_constraint_current(self, field, using=None):
        """Return whether *field*'s column has the FK constraint ``_ensure_field_fk_constraint()`` creates.

        Altering the column (e.g. renaming it, or changing its uniqueness or default) makes
        Django replace the constraint with its own, which is deferrable and has no ON DELETE
        action. A field which can't have a constraint counts as current.
        """
        if field.related_object_type_id is None:
            return True
        try:
            related_table = self._fk_target_table(field.related_object_type)
        except ValueError:
            return True
        on_delete_sql = self._ON_DELETE_SQL.get(
            field.on_delete_behavior or ObjectFieldOnDeleteChoices.SET_NULL,
            'SET NULL',
        )
        schema_conn = connections[using] if using else _get_schema_connection()
        with schema_conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT c.confrelid = to_regclass(quote_ident(%s)), c.confdeltype, c.condeferrable
                FROM pg_constraint c
                JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY(c.conkey)
                WHERE c.contype = 'f' AND c.conrelid = to_regclass(quote_ident(%s)) AND a.attname = %s
                """,
                [related_table, self.get_database_table_name(), f'{field.name}_id'],
            )
            constraints = cursor.fetchall()
        return constraints == [(True, self._ON_DELETE_CONFDELTYPE[on_delete_sql], False)]

    def _ensure_field_fk_constraint(self, field, using=None):
        """Create (or replace) the DB-level FK constraint for *field*, a
        non-polymorphic OBJECT field of this type.

        Required because dynamic models are ``managed=False``, so Django won't
        emit the FK on its own.  Works from the field record alone (the column
        is always ``<name>_id``), so it can't act on a stale model class.  The
        constraint is added ``NOT VALID``: it applies to every later write and
        delete, but rows written before it existed aren't checked, so orphaned
        values can't block it.
        """
        if field.related_object_type_id is None:
            raise ValueError(
                f'Cannot create FK constraint for Object field {field.name!r} (pk={field.pk}) '
                f'on {self.slug!r}: related_object_type is not set.'
            )

        table_name = self.get_database_table_name()
        column_name = f'{field.name}_id'
        related_table = self._fk_target_table(field.related_object_type)
        on_delete_sql = self._ON_DELETE_SQL.get(
            field.on_delete_behavior or ObjectFieldOnDeleteChoices.SET_NULL,
            'SET NULL',
        )

        schema_conn = connections[using] if using else _get_schema_connection()
        q = schema_conn.ops.quote_name
        # Pending deferred FK checks would block the ALTER TABLE.  In production this
        # runs after commit with none pending, but it can also run mid-transaction.
        with (
            deferred_constraints_flushed(schema_conn, [table_name], [(table_name, column_name)]),
            transaction.atomic(using=schema_conn.alias),
            schema_conn.cursor() as cursor,
        ):
            # Lock before reading the constraints so concurrent hooks for this table serialise.
            self._lock_database_table(schema_conn)
            # Match by column, not constraint name: RENAME COLUMN keeps the old name.
            cursor.execute(
                """
                SELECT c.conname
                FROM pg_constraint c
                JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY(c.conkey)
                WHERE c.contype = 'f' AND c.conrelid = %s::regclass AND a.attname = %s
                """,
                [table_name, column_name],
            )
            for (constraint_name,) in cursor.fetchall():
                cursor.execute(f'ALTER TABLE {q(table_name)} DROP CONSTRAINT IF EXISTS {q(constraint_name)}')

            # PROTECT → RESTRICT; SET NULL needs a nullable column (always true
            # for Object fields).  NOT DEFERRABLE — deferred constraints queue
            # trigger events that block subsequent ALTER TABLE calls.
            constraint_name = safe_table_name(f'{table_name}_{column_name}_fk')
            cursor.execute(f"""
                ALTER TABLE {q(table_name)}
                ADD CONSTRAINT {q(constraint_name)}
                FOREIGN KEY ({q(column_name)})
                REFERENCES {q(related_table)} ("id")
                ON DELETE {on_delete_sql}
                NOT VALID
            """)

    def _ensure_all_fk_constraints(self):
        """Ensure the DB-level FK constraint for every non-polymorphic OBJECT field of this type."""
        object_fields = self.fields.filter(
            type=CustomFieldTypeChoices.TYPE_OBJECT,
            is_polymorphic=False,
        ).select_related('related_object_type')
        for field in object_fields:
            if field.related_object_type_id is None:
                # get_model() skips these too; one bad record shouldn't block the rest.
                logger.warning(
                    'Skipping FK constraint for field %r (pk=%s) on COT %r: related_object_type is not set.',
                    field.name,
                    field.pk,
                    self.slug,
                )
                continue
            try:
                self._ensure_field_fk_constraint(field)
            except Exception:
                logger.exception(
                    'Failed to create the FK constraint for Object field %r (pk=%s) on COT %r',
                    field.name,
                    field.pk,
                    self.slug,
                )

    def create_model(self):
        from netbox_custom_objects.api.serializers import get_serializer_class

        # Get the model and ensure it's registered
        model = self.get_model()

        # Ensure the ContentType exists and is immediately available
        features = get_model_features(model)
        self.object_type.features = features
        self.object_type.public = True
        self.object_type.save()

        with _get_schema_connection().schema_editor() as schema_editor:
            _drop_through_view(schema_editor.connection, model._meta.db_table)
            schema_editor.create_model(model)
            _share_main_id_sequence(schema_editor.connection, model._meta.db_table)
            _continue_branch_id_sequence(schema_editor.connection, model._meta.db_table)

        self._store_base_column_snapshot(model)

        get_serializer_class(model)

    @classmethod
    def deserialize_object(cls, data, pk=None):
        """Branching merge/revert hook — replays through the real ``save()``.

        The default ``DeserializedObject.save()`` does ``save_base(raw=True)``,
        which skips signals and our ``save()`` override, so the dynamic table
        never gets created in the destination schema.  This wrapper runs the
        full lifecycle.  ``object_type`` is nulled only when the FK doesn't
        resolve (mirrors ``clean_fields``) so normal merges don't churn the
        ContentType/ObjectType pair.
        """
        inner = _deserialize_object(cls, data, pk=pk)

        class _SchemaAwareDeserialized:
            def __init__(self, deserialized):
                self._inner = deserialized
                self.object = deserialized.object

            def save(self, using=None, **kwargs):
                # Snapshot before modifying so that diff()['pre'] records the
                # current state rather than showing all fields as None on revert.
                self.object.snapshot()
                # Only null the ObjectType FK when it doesn't resolve in the
                # destination schema; custom_object_type_post_save_handler will
                # then rebuild the link via get_or_create after INSERT.
                if (
                    self.object.object_type_id is not None
                    and not ObjectType.objects.filter(pk=self.object.object_type_id).exists()
                ):
                    self.object.object_type = None
                    self.object.object_type_id = None
                self.object.save()
                # Re-apply any M2M data (tags, etc.) that was stripped during deserialization.
                if self._inner.m2m_data:
                    for accessor_name, object_list in self._inner.m2m_data.items():
                        getattr(self.object, accessor_name).set(object_list)
                    self._inner.m2m_data = None

        return _SchemaAwareDeserialized(inner)

    def clean_fields(self, exclude=None):
        """Tolerate a stale ``object_type`` FK on revert (DELETE-undo path).

        ``delete()`` destroys the core_objecttype row to satisfy ChangeDiff's
        PROTECT FK; revert then re-inserts the COT, but full_clean would fail
        validating the dangling FK.  We null it here so validation passes;
        ``custom_object_type_post_save_handler`` rebuilds the ContentType/
        ObjectType pair via get_or_create on the resulting INSERT.  The new
        pk is intentional — the old one's audit refs were already invalidated.
        """
        if self.object_type_id is not None and not ObjectType.objects.filter(pk=self.object_type_id).exists():
            self.object_type = None
            self.object_type_id = None
        super().clean_fields(exclude=exclude)

    def save(self, *args, **kwargs):
        needs_db_create = self._state.adding
        # Only creating a type changes the schema (its table); see delete() too.
        if needs_db_create:
            _check_schema_change_allowed(CustomObjectType)

        # The rendered display_expression is in the search cache; a changed expression needs a reindex.
        update_fields = kwargs.get('update_fields')
        needs_reindex = (
            not needs_db_create
            and (update_fields is None or 'display_expression' in update_fields)
            and CustomObjectType.objects.filter(pk=self.pk).exclude(display_expression=self.display_expression).exists()
        )

        super().save(*args, **kwargs)

        if needs_db_create:
            self.create_model()
        else:
            # Clear the model cache when the CustomObjectType is modified
            self.clear_model_cache(self.id)
            if needs_reindex:
                _cot_id = self.pk
                transaction.on_commit(lambda: ReindexCustomObjectTypeJob.enqueue(cot_id=_cot_id))

    def delete(self, *args, **kwargs):
        # One transaction, so a failure part-way through (e.g. a protection rule on the object
        # type's cascade) rolls back the whole delete, also for callers that aren't atomic.
        with transaction.atomic(using=_get_schema_connection().alias):
            self._delete_type(*args, **kwargs)

    @staticmethod
    def _pending_branch_diffs():
        """Return diffs from branches that still need their changes."""
        from netbox_branching.choices import BranchStatusChoices
        from netbox_branching.models import ChangeDiff

        from netbox_custom_objects.branching import applying_branch

        diffs = ChangeDiff.objects.exclude(
            branch__status__in=(BranchStatusChoices.MERGED, BranchStatusChoices.ARCHIVED)
        )
        if (branch := applying_branch()) is not None:
            diffs = diffs.exclude(branch=branch)
        return diffs

    def _refuse_delete_with_branch_changes(self, object_type_id):
        """Prevent deletion while active branches contain changes referencing this type."""
        diffs = self._pending_branch_diffs()
        branches = set(diffs.filter(object_type_id=object_type_id).values_list('branch__name', flat=True).distinct())

        def points_at_type(data):
            data = data or {}
            return data.get('related_object_type') == object_type_id or object_type_id in (
                data.get('related_object_types') or ()
            )

        field_diffs = diffs.filter(object_type=ObjectType.objects.get_for_model(CustomObjectTypeField)).filter(
            Q(modified__related_object_type=object_type_id)
            | Q(modified__related_object_types__contains=[object_type_id])
        )
        # A field that already pointed at the type is deleted in main with it, and a branch's
        # change to it syncs as with any other deleted object.
        branches |= {
            name
            for name, original in field_diffs.values_list('branch__name', 'original')
            if not points_at_type(original)
        }
        if branches:
            raise TypeReferencedInBranches(
                _(
                    "Custom Object Type {type} can't be deleted while these branches have changes that refer "
                    'to it: {branches}. Merge or delete those branches first.'
                ).format(type=self, branches=', '.join(sorted(branches)))
            )

    def _delete_type(self, *args, **kwargs):
        _check_schema_change_allowed(CustomObjectType)
        # The cascade deletes the type's fields and constraints without calling their delete(),
        # so check their models here. An exempt model's rows are in main, so the cascade would
        # delete them there.
        if self.fields.exists():
            _check_schema_change_allowed(CustomObjectTypeField)
        if self.constraints.exists():
            _check_schema_change_allowed(CustomObjectTypeConstraint)
        # super().delete() resets self.id to None; keep it for the cleanup afterwards.
        cot_id = self.id
        schema_conn = _get_schema_connection()
        in_branch = schema_conn is not connection

        # By the object type's id: a branch syncing the type's deletion from main no longer has
        # the object type itself.
        object_type_id = self.object_type_id
        if not in_branch:
            if object_type_id is None:
                object_type_id = ObjectType.objects.get_or_create(
                    app_label=APP_LABEL, model=self.get_table_model_name(cot_id).lower()
                )[0].pk
            if is_branching_enabled():
                self._refuse_delete_with_branch_changes(object_type_id)

        # Deleted in main, the COT is gone everywhere, so every context's cached
        # class is stale.  Deleted in a branch, main and other branches still
        # have it, so only this branch's entry goes.
        self.clear_model_cache(cot_id, all_branches=not in_branch)

        # Regenerate against the current context so the model used for the
        # DDL drop below reflects this branch's column set, not whatever
        # stale class an earlier context cached.
        model = self.get_model()

        # Delete all CustomObjectTypeFields that reference this CustomObjectType (non-polymorphic)
        for field in CustomObjectTypeField.objects.filter(related_object_type_id=object_type_id):
            field.delete()

        # Handle polymorphic fields that include this CustomObjectType among their allowed types
        for field in CustomObjectTypeField.objects.filter(is_polymorphic=True, related_object_types=object_type_id):
            field.related_object_types.remove(object_type_id)
            if not field.related_object_types.exists():
                field.delete()

        # Cascading field deletion skips field.delete(), so remove these accessors here.
        # Unwiring only affects main; branch deletions take effect when merged.
        for field in CustomObjectTypeField.objects.filter(custom_object_type_id=cot_id, is_polymorphic=True):
            _unwire_polymorphic_reverse_descriptors(field)

        # ObjectChange and ObjectType records live in the main schema. Only clean
        # them up when operating outside a branch; inside a branch they belong to
        # main and must not be touched until the deletion is merged.
        if not in_branch:
            object_type = ObjectType.objects.get(pk=object_type_id)
            ObjectChange.objects.filter(changed_object_type=object_type).delete()

            # Delete any NetBox CustomField records (extras) with related_object_type pointing
            # to this COT's ObjectType. CustomField.related_object_type uses on_delete=PROTECT,
            # so these must be removed before object_type.delete() is called below.
            CustomField.objects.filter(related_object_type=object_type).delete()

        super().delete(*args, **kwargs)

        if not in_branch:
            # ChangeDiff has a PROTECT FK to ContentType/ObjectType — delete those
            # records first so object_type.delete() is not blocked.
            # Preserve active branches' diffs so their PROTECT references block deletion.
            if is_branching_enabled():
                from netbox_branching.models import ChangeDiff

                ChangeDiff.objects.filter(object_type=object_type).exclude(
                    pk__in=self._pending_branch_diffs().values('pk')
                ).delete()
            # Keep core's pre_delete handler from logging the ObjectType deletion and its cascade:
            # has_feature() takes an ObjectType instance to mean the model it describes, so the
            # handler would queue a delete event for the ObjectType itself, which has no
            # serializer.  The handler returns early without a current request; clearing it for
            # this context only leaves other threads logging.
            request_token = current_request.set(None)
            try:
                object_type.delete()
            finally:
                current_request.reset(request_token)

        with schema_conn.schema_editor() as schema_editor:
            # Pending deferred FK checks would block the DROP TABLEs below.
            flush_deferred_constraints(
                schema_editor,
                [
                    model._meta.db_table,
                    *(through._meta.db_table for through in getattr(model, '_through_models', [])),
                    *(field.remote_field.through._meta.db_table for field in model._meta.local_many_to_many),
                ],
            )
            # Drop through tables before the main table (FKs).  Existence checks
            # use schema_conn so they target the active branch's schema.
            for through_model in getattr(model, '_through_models', []):
                if _table_exists(through_model._meta.db_table, conn=schema_conn):
                    schema_editor.delete_model(through_model)
            # Django's schema_editor.delete_model(parent) auto-recurses into
            # M2M fields' through models when their _meta.auto_created is
            # truthy — which we set deliberately in
            # MultiObjectFieldType.after_model_generation so Django's JSON
            # serializer includes M2M values.  That recursion would attempt a
            # DROP TABLE for through tables whose actual DB tables are absent
            # (e.g. when this delete runs on a COT whose branch-side through
            # was already dropped by a revert).  Clear auto_created on those
            # missing-table throughs for the duration of delete_model(parent)
            # and restore it after.
            cleared = []
            for field in model._meta.local_many_to_many:
                through = field.remote_field.through
                if through._meta.auto_created and not _table_exists(
                    through._meta.db_table,
                    conn=schema_conn,
                ):
                    cleared.append((through, through._meta.auto_created))
                    through._meta.auto_created = False
            try:
                schema_editor.delete_model(model)
            finally:
                for through, original in cleared:
                    through._meta.auto_created = original

        # Unregister dropped models so cascade deletion doesn't query missing tables.
        # In a branch, preserve main's classes but drop any built for this branch,
        # including one a cascaded field delete above regenerated.
        self.unregister_model(model, branch_id=self._active_branch_id() if in_branch else None)

        # Clear the model and through models cached by get_model() above.
        self.clear_model_cache(cot_id, all_branches=not in_branch)

        if not in_branch:
            # Other worker processes still have this model registered; tell them to
            # evict it once the delete is committed (see stale_models).
            from netbox_custom_objects.stale_models import signal_custom_object_type_deleted

            transaction.on_commit(lambda: signal_custom_object_type_deleted(cot_id))

    @classmethod
    def unregister_model(cls, model, branch_id=None):
        """
        Remove a generated model and its through models from the app registry.

        Otherwise the model stays in other models' ``_meta.related_objects``, so a
        cascade delete (or core's ``handle_deleted_object``) queries its dropped
        table.  ``_global_lock`` guards against a concurrent ``get_model()``
        re-registering it mid-cleanup.

        With ``branch_id``, only entries built for that branch context are removed,
        whichever generation they are, so main's classes stay registered.  The reverse
        accessors the model's object fields installed in that context are removed too,
        once the transaction commits.
        """
        names = [m.__name__ for m in (model, *getattr(model, '_through_models', []))]
        with cls._global_lock:
            cls._unregister_model_names(names, branch_id=branch_id)
            cot_id = model.custom_object_type_id
            if branch_id is None:
                accessors = cls._reverse_accessor_cache.pop(cot_id, set()) | _reverse_accessors(model)
                _retract_reverse_accessors(cot_id, accessors)
                return
        accessors = _reverse_accessors(model)

        def retract():
            with cls._global_lock:
                cached = cls._branch_reverse_accessor_cache.pop((cot_id, branch_id), set())
                _retract_reverse_accessors(cot_id, cached | accessors, branch_id=branch_id)

        # Once the delete commits: a rollback keeps the type, and the target types' branch
        # classes, which stay cached, keep its accessors.
        transaction.on_commit(retract, using=_get_schema_connection().alias)

    @classmethod
    def _unregister_model_names(cls, names, branch_id=None, main_only=False):
        """
        Remove the classes registered under *names*; see ``unregister_model``.
        With ``main_only``, only classes built for main are removed.
        """
        with cls._global_lock:
            registry = apps.all_models.get(APP_LABEL, {})
            for name in names:
                name = name.lower()
                registered = registry.get(name)
                if registered is None:
                    continue
                context_branch_id = getattr(registered, '_context_branch_id', None)
                if main_only and context_branch_id is not None:
                    continue
                if branch_id is None or context_branch_id == branch_id:
                    del registry[name]

        apps.clear_cache()


@receiver(post_save, sender=CustomObjectType)
def custom_object_type_post_save_handler(sender, instance, created, **kwargs):
    if created:
        # If creating a new object, get or create the ObjectType
        content_type_name = instance.get_table_model_name(instance.id).lower()
        ct, created = ObjectType.objects.get_or_create(app_label=APP_LABEL, model=content_type_name)
        # Snapshot for the second save below (the object_type assignment).
        # Without this, its ObjectChange would mark every field as changed.
        instance.snapshot()
        instance.object_type = ct
        instance.save()


def _rename_objectchange_field_key(fi, old_name, new_name):
    """Rewrite *old_name* → *new_name* JSON keys in ObjectChange (and
    ChangeDiff when netbox-branching is enabled) for this field's COT.

    Runs inside ``CustomObjectTypeField.save()``'s atomic so it rolls back
    cleanly.  JSON column names are literals and field names are validated
    against ``^[a-z0-9_]+$`` — safe to interpolate.
    """
    cot = fi.custom_object_type
    model = cot.get_model()
    ct = ContentType.objects.get_for_model(model)
    # core.ObjectChange is branched by netbox-branching (migrations are allowed
    # on the branch schema, and read routing sends ObjectChange queries to the
    # active branch — see netbox_branching.database.BranchAwareRouter).  Using
    # _get_schema_connection() therefore updates the branch's copy of
    # core_objectchange, keeping branch-context history consistent with the
    # rename.  Main's copy is updated when the rename is later merged and this
    # function runs again in main context.
    conn = _get_schema_connection()

    oc_sql = (
        'UPDATE core_objectchange '
        'SET {col} = ({col} - %s) || jsonb_build_object(%s, {col}->%s) '
        'WHERE changed_object_type_id = %s AND {col} ? %s'
    )
    # Savepoint contains the failure cleanly, then we re-raise so the outer
    # field save aborts — silently logging would leave audit data inconsistent.
    try:
        with transaction.atomic(using=conn.alias), conn.cursor() as cursor:
            for json_col in ('prechange_data', 'postchange_data'):
                cursor.execute(
                    oc_sql.format(col=json_col),
                    [old_name, new_name, old_name, ct.id, old_name],
                )
    except ProgrammingError:
        logger.exception(
            '_rename_objectchange_field_key: ObjectChange schema mismatch rewriting %r -> %r; aborting rename',
            old_name,
            new_name,
        )
        raise

    logger.debug('_rename_objectchange_field_key: %r -> %r for %s', old_name, new_name, ct)

    if not is_branching_enabled():
        return

    cd_sql = (
        'UPDATE netbox_branching_changediff '
        'SET {col} = ({col} - %s) || jsonb_build_object(%s, {col}->%s) '
        'WHERE object_type_id = %s AND {col} IS NOT NULL AND {col} ? %s'
    )
    # Unlike core.ObjectChange, ChangeDiff has no per-branch schema copy, so every
    # other access to it (including netbox-branching's own record_change_diff
    # receiver) uses DEFAULT_DB_ALIAS. Writing it via the branch connection here
    # instead introduced a second connection into sync()'s open transaction,
    # causing a same-process cross-connection deadlock (issue #653).
    try:
        with transaction.atomic(using=DEFAULT_DB_ALIAS), connections[DEFAULT_DB_ALIAS].cursor() as cursor:
            for json_col in ('original', 'modified', 'current'):
                cursor.execute(
                    cd_sql.format(col=json_col),
                    [old_name, new_name, old_name, ct.id, old_name],
                )
    except ProgrammingError:
        logger.exception(
            '_rename_objectchange_field_key: ChangeDiff schema mismatch rewriting %r -> %r; aborting rename',
            old_name,
            new_name,
        )
        raise


def is_reserved_field_name(name, original_name=None):
    """
    True if a field can't be given *name*: a new field (no *original_name*), or one renamed from
    *original_name*. A field whose name became reserved in an upgrade can keep it.
    """
    return name in RESERVED_FIELD_NAMES and name != original_name


def reserved_field_name_message(name):
    """The error for a field named *name*, which is in RESERVED_FIELD_NAMES."""
    return _('Field name "{name}" is reserved and cannot be used. Reserved names are: {reserved_names}').format(
        name=name, reserved_names=', '.join(RESERVED_FIELD_NAMES)
    )


class CustomObjectTypeField(CloningMixin, ExportTemplatesMixin, ChangeLoggedModel):
    custom_object_type = models.ForeignKey(CustomObjectType, on_delete=models.CASCADE, related_name='fields')
    type = models.CharField(
        verbose_name=_('type'),
        max_length=50,
        choices=CustomObjectFieldTypeChoices,
        default=CustomFieldTypeChoices.TYPE_TEXT,
        help_text=_('The type of data this custom object field holds'),
    )
    primary = models.BooleanField(
        verbose_name=_('primary name field'),
        default=False,
        help_text=_("Indicates that this field's value will be used as the object's displayed name"),
    )
    context = models.BooleanField(
        verbose_name=_('context field'),
        default=False,
        help_text=_(
            "Indicates that this field's value will be shown as context when this object is referenced by other objects"
        ),
    )
    related_object_type = models.ForeignKey(
        to='core.ObjectType',
        on_delete=models.PROTECT,
        blank=True,
        null=True,
        help_text=_('The type of NetBox object this field maps to (for non-polymorphic object fields)'),
    )
    is_polymorphic = models.BooleanField(
        default=False,
        verbose_name=_('polymorphic'),
        help_text=_(
            'When enabled, this field uses a generic foreign key and may reference objects of multiple types. '
            "Set the allowed types in 'Related object types'."
        ),
    )
    related_object_types = models.ManyToManyField(
        to='core.ObjectType',
        blank=True,
        related_name='polymorphic_custom_object_type_fields',
        verbose_name=_('related object types'),
        help_text=_("The types of objects this polymorphic field may reference (used when 'Polymorphic' is enabled)."),
    )
    name = models.CharField(
        verbose_name=_('name'),
        max_length=50,
        help_text=_('Internal field name, e.g. "vendor_label"'),
        validators=(
            RegexValidator(
                regex=r'^[a-z0-9]+(_[a-z0-9]+)*$',
                message=_(
                    'Only lowercase alphanumeric characters and underscores are allowed. '
                    'Names may not start or end with an underscore, and double underscores are not permitted.'
                ),
            ),
        ),
    )
    label = models.CharField(
        verbose_name=_('label'),
        max_length=50,
        blank=True,
        help_text=_("Name of the field as displayed to users (if not provided, the field's name will be used)"),
    )
    group_name = models.CharField(
        verbose_name=_('group name'),
        max_length=50,
        blank=True,
        help_text=_('Custom object fields within the same group will be displayed together'),
    )
    description = models.CharField(verbose_name=_('description'), max_length=200, blank=True)
    required = models.BooleanField(
        verbose_name=_('required'),
        default=False,
        help_text=_('This field is required when creating new objects or editing an existing object.'),
    )
    unique = models.BooleanField(
        verbose_name=_('must be unique'),
        default=False,
        help_text=_('The value of this field must be unique for the assigned object'),
    )
    search_weight = models.PositiveSmallIntegerField(
        verbose_name=_('search weight'),
        default=500,
        help_text=_(
            'Weighting for search. Lower values are considered more important. Fields with a search weight of 0 '
            'will be ignored.'
        ),
    )
    filter_logic = models.CharField(
        verbose_name=_('filter logic'),
        max_length=50,
        choices=CustomFieldFilterLogicChoices,
        default=CustomFieldFilterLogicChoices.FILTER_LOOSE,
        help_text=_('Loose matches any instance of a given string; exact matches the entire field.'),
    )
    default = models.JSONField(
        verbose_name=_('default'),
        blank=True,
        null=True,
        help_text=_(
            'Default value for the field (must be a JSON value). Encapsulate strings with double quotes (e.g. "Foo").'
        ),
    )
    related_object_filter = models.JSONField(
        blank=True,
        null=True,
        help_text=_(
            'Filter the object selection choices using a query_params dict (must be a JSON value).'
            'Encapsulate strings with double quotes (e.g. "Foo").'
        ),
    )
    related_name = models.CharField(
        verbose_name=_('reverse relation name'),
        max_length=100,
        blank=True,
        validators=(
            RegexValidator(
                regex=r'^[a-z0-9_]+$',
                message=_('Only lowercase alphanumeric characters and underscores are allowed.'),
            ),
            RegexValidator(
                regex=r'__',
                message=_('Double underscores are not permitted in the reverse relation name.'),
                flags=re.IGNORECASE,
                inverse_match=True,
            ),
        ),
        help_text=_(
            'Name for the reverse relation accessor on the related object (for Object and MultiObject fields only). '
            'For example, setting this to "ssl_profiles" on a Certificate\u2192SLB field allows '
            '<code>slb.ssl_profiles.all()</code> in export templates. '
            'If left blank, a unique auto-generated name is used for Object fields and reverse access is '
            'disabled for MultiObject fields.'
        ),
    )
    on_delete_behavior = models.CharField(
        verbose_name=_('on delete behavior'),
        max_length=20,
        choices=ObjectFieldOnDeleteChoices,
        default=ObjectFieldOnDeleteChoices.SET_NULL,
        blank=True,
        help_text=_(
            'What happens to this Custom Object when the referenced object is deleted '
            '(applies to Object-type fields only). '
            'Set null: clear the field and keep this object. '
            'Cascade: delete this object too. '
            'Protect: prevent deletion of the referenced object.'
        ),
    )
    weight = models.PositiveSmallIntegerField(
        default=100,
        verbose_name=_('display weight'),
        help_text=_('Fields with higher weights appear lower in a form.'),
    )
    validation_minimum = models.DecimalField(
        max_digits=VALIDATION_BOUND_MAX_DIGITS,
        decimal_places=VALIDATION_BOUND_DECIMAL_PLACES,
        blank=True,
        null=True,
        verbose_name=_('minimum value'),
        help_text=_('Minimum allowed value (for numeric fields)'),
    )
    validation_maximum = models.DecimalField(
        max_digits=VALIDATION_BOUND_MAX_DIGITS,
        decimal_places=VALIDATION_BOUND_DECIMAL_PLACES,
        blank=True,
        null=True,
        verbose_name=_('maximum value'),
        help_text=_('Maximum allowed value (for numeric fields)'),
    )
    validation_regex = models.CharField(
        blank=True,
        validators=[validate_regex],
        max_length=500,
        verbose_name=_('validation regex'),
        help_text=_(
            'Regular expression to enforce on text field values. Use ^ and $ to force matching of entire string. For '
            'example, <code>^[A-Z]{3}$</code> will limit values to exactly three uppercase letters.'
        ),
    )
    array_element_type = models.CharField(
        max_length=50,
        choices=ArrayElementTypeChoices,
        blank=True,
        verbose_name=_('element type'),
        help_text=_('The type of each value'),
    )
    array_tuple_size = models.PositiveSmallIntegerField(
        blank=True,
        null=True,
        validators=[MinValueValidator(2)],
        verbose_name=_('tuple size'),
        help_text=_(
            'Store a list of tuples of this many values, e.g. 3 for (x, y, z) points; leave blank for a list of '
            'single values'
        ),
    )
    array_min_length = models.PositiveIntegerField(
        blank=True,
        null=True,
        validators=[MinValueValidator(1)],
        verbose_name=_('minimum length'),
        help_text=_('Minimum number of items'),
    )
    array_max_length = models.PositiveIntegerField(
        blank=True,
        null=True,
        validators=[MinValueValidator(1)],
        verbose_name=_('maximum length'),
        help_text=_('Maximum number of items'),
    )
    choice_set = models.ForeignKey(
        to='extras.CustomFieldChoiceSet',
        on_delete=models.PROTECT,
        related_name='choices_for_object_type',
        verbose_name=_('choice set'),
        blank=True,
        null=True,
    )
    ui_visible = models.CharField(
        max_length=50,
        choices=CustomFieldUIVisibleChoices,
        default=CustomFieldUIVisibleChoices.ALWAYS,
        verbose_name=_('UI visible'),
        help_text=_('Specifies whether the custom field is displayed in the UI'),
    )
    ui_editable = models.CharField(
        max_length=50,
        choices=CustomFieldUIEditableChoices,
        default=CustomFieldUIEditableChoices.YES,
        verbose_name=_('UI editable'),
        help_text=_('Specifies whether the custom field value can be edited in the UI'),
    )
    is_cloneable = models.BooleanField(
        default=False,
        verbose_name=_('is cloneable'),
        help_text=_('Replicate this value when cloning objects'),
    )
    comments = models.TextField(verbose_name=_('comments'), blank=True)
    schema_id = models.PositiveIntegerField(
        blank=True,
        null=True,
        editable=False,
        verbose_name=_('schema ID'),
        help_text=_(
            'Stable numeric identifier for this field used during schema diffing. '
            'Auto-assigned on creation; never changes and never reused within this Custom Object Type.'
        ),
    )
    deprecated = models.BooleanField(
        default=False,
        verbose_name=_('deprecated'),
        help_text=_(
            'Mark this field as deprecated. Informational only: a deprecated field keeps working, '
            'but should not be relied on for new data.'
        ),
    )
    deprecated_since = models.CharField(
        max_length=50,
        blank=True,
        verbose_name=_('deprecated since'),
        help_text=_("Schema version in which this field was marked deprecated (e.g. '2.0.0')."),
        validators=[validate_pep440],
    )
    scheduled_removal = models.CharField(
        max_length=50,
        blank=True,
        verbose_name=_('scheduled removal'),
        help_text=_("Schema version in which this field is planned to be removed (e.g. '3.0.0')."),
        validators=[validate_pep440],
    )

    clone_fields = ('custom_object_type',)

    # For non-object fields, other field attribs (such as choices, length, required) should be added here as a
    # superset, or stored in a JSON field
    # options = models.JSONField(blank=True, default=dict)

    # content_type = models.ForeignKey(ContentType, null=True, blank=True, on_delete=models.CASCADE)
    # many = models.BooleanField(default=False)

    class Meta:
        ordering = ['group_name', 'weight', 'name']
        verbose_name = _('custom object type field')
        verbose_name_plural = _('custom object type fields')
        constraints = (
            models.UniqueConstraint(
                fields=('name', 'custom_object_type'),
                name='%(app_label)s_%(class)s_unique_name',
            ),
            models.UniqueConstraint(
                fields=('related_object_type', 'related_name'),
                condition=Q(related_name__gt=''),
                name='%(app_label)s_%(class)s_unique_related_name',
            ),
            models.UniqueConstraint(
                fields=('schema_id', 'custom_object_type'),
                name='%(app_label)s_%(class)s_unique_schema_id',
                condition=models.Q(schema_id__isnull=False),
            ),
        )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Two distinct "original" mechanisms exist on this model:
        #   * ``_original_name`` / ``_original_type`` / ``_original_*`` (here) are
        #     scalar snapshots set on every instance (including freshly constructed
        #     ones) for cheap before/after comparisons in save().
        #   * ``_original`` (set in ``from_db``) is a full instance clone from the
        #     DB row, used when more than a single attribute is needed; only
        #     DB-loaded objects have it — see ``original`` property.
        self._name = self.__dict__.get('name')
        self._original_name = self.name
        self._original_type = self.type
        self._original_related_object_type_id = self.related_object_type_id
        self._original_is_polymorphic = self.is_polymorphic
        self._original_on_delete_behavior = self.on_delete_behavior
        self._original_array_element_type = self.array_element_type
        self._original_array_tuple_size = self.array_tuple_size
        self._original_search_weight = self.search_weight
        self._original_primary = self.primary

    def __str__(self):
        return self.label or self.name.replace('_', ' ').capitalize()

    @property
    def model_class(self):
        if self.is_polymorphic:
            raise ValueError('Polymorphic fields reference multiple model classes; use related_object_types instead.')
        return apps.get_model(self.related_object_type.app_label, self.related_object_type.model)

    @property
    def is_single_value(self):
        return not self.many

    @property
    def constraints(self):
        """The constraints on this field's custom object type that include this field or test it."""
        if self.schema_id is None:
            return CustomObjectTypeConstraint.objects.none()
        return CustomObjectTypeConstraint.objects.filter(
            Q(field_schema_ids__contains=[self.schema_id])
            | Q(condition__contains=[{'field': self.schema_id}])
            | Q(condition__contains=[{'value': {'field': self.schema_id}}])
            | Q(rule__contains=[{'field': self.schema_id}])
            | Q(rule__contains=[{'value': {'field': self.schema_id}}]),
            custom_object_type_id=self.custom_object_type_id,
        )

    @property
    def many(self):
        return self.type in ['multiobject']

    def get_child_relations(self, instance):
        return instance.get_field_value(self)

    def get_absolute_url(self):
        return reverse(
            'plugins:netbox_custom_objects:customobjecttype',
            args=[self.custom_object_type.pk],
        )

    @property
    def docs_url(self):
        return f'{settings.STATIC_URL}docs/models/{APP_LABEL}/customobjecttypefield/'

    @property
    def search_type(self):
        return SEARCH_TYPES.get(self.type)

    @property
    def choices(self):
        if self.choice_set:
            return self.choice_set.choices
        return []

    def get_choice_label(self, value):
        if not hasattr(self, '_choice_map'):
            self._choice_map = dict(self.choices)
        return self._choice_map.get(value, value)

    def get_choice_color(self, value):
        if self.choice_set:
            # COMPAT(netbox<4.6.0): CustomFieldChoiceSet has no get_choice_color().
            getter = getattr(self.choice_set, 'get_choice_color', None)
            return getter(value) if getter else None
        return None

    @property
    def targets_custom_object_type(self):
        """
        True when this field points at another COT's dynamic model, i.e. its FK is a
        LazyForeignKey that only resolves once the target is in the app registry.
        Polymorphic fields use a GFK and need no resolution, so they are excluded.
        """
        if self.is_polymorphic or not self.related_object_type_id:
            return False
        try:
            object_type = ContentType.objects.get_for_id(self.related_object_type_id)
        except ContentType.DoesNotExist:
            return False
        return object_type.app_label == APP_LABEL and extract_cot_id_from_model_name(object_type.model) is not None

    @property
    def related_object_type_label(self):
        if self.is_polymorphic:
            labels = []
            for ot in self.related_object_types.all():
                if ot.app_label == APP_LABEL:
                    cot_id = extract_cot_id_from_model_name(ot.model)
                    if cot_id is not None:
                        try:
                            labels.append(CustomObjectType.get_content_type_label(cot_id))
                            continue
                        except CustomObjectType.DoesNotExist:
                            pass
                labels.append(object_type_name(ot, include_app=True))
            return ', '.join(labels) if labels else '—'
        if not self.related_object_type:
            return '—'
        if self.related_object_type.app_label == APP_LABEL:
            custom_object_type_id = extract_cot_id_from_model_name(self.related_object_type.model)
            return CustomObjectType.get_content_type_label(custom_object_type_id)
        return object_type_name(self.related_object_type, include_app=True)

    def _clean_array_attributes(self):
        """The array_* attributes are required (element type) or allowed only on array fields."""
        array_attrs = ('array_element_type', 'array_tuple_size', 'array_min_length', 'array_max_length')
        if self.type != CustomObjectFieldTypeChoices.TYPE_ARRAY:
            for attr in array_attrs:
                if getattr(self, attr) not in (None, ''):
                    raise ValidationError({attr: _('This may be set only for array fields.')})
            return
        if not self.array_element_type:
            raise ValidationError({'array_element_type': _('Array fields must specify an element type.')})
        if (
            self.array_min_length is not None
            and self.array_max_length is not None
            and self.array_min_length > self.array_max_length
        ):
            raise ValidationError({'array_max_length': _("The maximum length can't be less than the minimum length.")})

    def clean_related_name(self, object_types=None):
        """
        Reject a related_name another field already uses for the same object type, or
        that would replace an existing attribute of a polymorphic field's target model.
        *object_types* are a polymorphic field's targets, when they aren't saved yet. clean()
        passes ``_pending_related_object_types``, which a caller sets to them before full_clean().
        """
        # related_name collision detection for polymorphic fields (M2M related_object_types).
        # Without object_types, only saved instances have targets to collide on.
        if object_types is None and self.pk:
            object_types = self.related_object_types.all()
        if self.related_name and self.is_polymorphic and object_types:
            for ot in object_types:
                conflict = (
                    CustomObjectTypeField.objects.filter(
                        is_polymorphic=True,
                        related_name=self.related_name,
                        related_object_types=ot,
                    )
                    .exclude(pk=self.pk)
                    .first()
                )
                if conflict:
                    raise ValidationError(
                        {
                            'related_name': _(
                                'Reverse relation name "{name}" is already used by field '
                                '"{field}" on "{object_type}" for object type "{ot}".'
                            ).format(
                                name=self.related_name,
                                field=conflict.name,
                                object_type=conflict.custom_object_type,
                                ot=ot,
                            )
                        }
                    )

                # Cross-check: non-polymorphic field claiming the same related_name on this target
                conflict_np = (
                    CustomObjectTypeField.objects.filter(
                        is_polymorphic=False,
                        related_name=self.related_name,
                        related_object_type=ot,
                    )
                    .exclude(pk=self.pk)
                    .first()
                )
                if conflict_np:
                    raise ValidationError(
                        {
                            'related_name': _(
                                'Reverse relation name "{name}" is already used by field '
                                '"{field}" on "{object_type}" for object type "{ot}".'
                            ).format(
                                name=self.related_name,
                                field=conflict_np.name,
                                object_type=conflict_np.custom_object_type,
                                ot=ot,
                            )
                        }
                    )

                # Guard against clobbering an existing attribute on the target model class.
                target_cls = ot.model_class()
                if target_cls is not None and not _can_claim_related_name(
                    target_cls, self.related_name, polymorphic=True
                ):
                    raise ValidationError(
                        {
                            'related_name': _(
                                'Reverse relation name "{name}" conflicts with an existing '
                                'attribute on model "{model}". Choose a different name.'
                            ).format(name=self.related_name, model=target_cls.__name__)
                        }
                    )

        # related_name must be unique per related_object_type (when set)
        if self.related_name and self.related_object_type_id:
            conflict = (
                CustomObjectTypeField.objects.filter(
                    related_object_type_id=self.related_object_type_id,
                    related_name=self.related_name,
                )
                .exclude(pk=self.pk)
                .first()
            )
            if conflict:
                raise ValidationError(
                    {
                        'related_name': _(
                            'Reverse relation name "{name}" is already used by field "{field}" on "{object_type}".'
                        ).format(
                            name=self.related_name,
                            field=conflict.name,
                            object_type=conflict.custom_object_type,
                        )
                    }
                )

            # Cross-check: polymorphic field claiming the same related_name on this target
            conflict_poly = (
                CustomObjectTypeField.objects.filter(
                    is_polymorphic=True,
                    related_name=self.related_name,
                    related_object_types=self.related_object_type,
                )
                .exclude(pk=self.pk)
                .first()
            )
            if conflict_poly:
                raise ValidationError(
                    {
                        'related_name': _(
                            'Reverse relation name "{name}" is already used by field "{field}" on "{object_type}".'
                        ).format(
                            name=self.related_name,
                            field=conflict_poly.name,
                            object_type=conflict_poly.custom_object_type,
                        )
                    }
                )

            # A field to its own type can't take its own name: its reverse accessor would
            # replace its forward one on the same class.
            if self.related_name == self.name and self.related_object_type_id == self.custom_object_type.object_type_id:
                raise ValidationError(
                    {
                        'related_name': _(
                            'Reverse relation name "{name}" is the name of this field. Choose a different name.'
                        ).format(name=self.related_name)
                    }
                )

            # Guard against clobbering an existing attribute on the target model class.
            target_cls = self.related_object_type.model_class()
            if target_cls is not None and not _can_claim_related_name(target_cls, self.related_name, polymorphic=False):
                raise ValidationError(
                    {
                        'related_name': _(
                            'Reverse relation name "{name}" conflicts with an existing '
                            'attribute on model "{model}". Choose a different name.'
                        ).format(name=self.related_name, model=target_cls.__name__)
                    }
                )

    def clean(self):
        super().clean()

        # A YAML document can give .inf or .nan as a limit; nothing can be compared with those.
        for attr in ('validation_minimum', 'validation_maximum'):
            bound = getattr(self, attr)
            if isinstance(bound, (float, decimal.Decimal)) and not decimal.Decimal(bound).is_finite():
                raise ValidationError({attr: _('Must be a finite number.')})

        # A field cannot serve as both the primary display name and a context field
        if self.primary and self.context:
            raise ValidationError(_('A field cannot be both the primary display field and a context field.'))

        # Check the field name isn't reserved (only a new or changed name; see is_reserved_field_name())
        if is_reserved_field_name(self.name, None if self._state.adding else self._original_name):
            raise ValidationError({'name': reserved_field_name_message(self.name)})

        # Nor one a reverse accessor on this type uses, which would replace the field on the class
        object_type_id = self.custom_object_type.object_type_id if self.custom_object_type_id else None
        if object_type_id and (self._state.adding or self.name != self._original_name):
            accessor_field = (
                CustomObjectTypeField.objects.filter(
                    Q(related_object_type_id=object_type_id)
                    | Q(is_polymorphic=True, related_object_types=object_type_id),
                    related_name=self.name,
                )
                .exclude(pk=self.pk)
                .first()
            )
            if accessor_field:
                raise ValidationError(
                    {
                        'name': _(
                            'Field name "{name}" is the reverse relation name of field "{field}" on "{object_type}".'
                        ).format(
                            name=self.name,
                            field=accessor_field.name,
                            object_type=accessor_field.custom_object_type,
                        )
                    }
                )

        # Validate the field's default value (if any)
        if self.default is not None:
            try:
                if self.type in (
                    CustomFieldTypeChoices.TYPE_TEXT,
                    CustomFieldTypeChoices.TYPE_LONGTEXT,
                ):
                    default_value = str(self.default)
                else:
                    default_value = self.default
                self.validate(default_value)
            except ValidationError as err:
                raise ValidationError(
                    {
                        'default': _('Invalid default value "{value}": {error}').format(
                            value=self.default, error=err.message
                        )
                    }
                )
            if self.type == CustomObjectFieldTypeChoices.TYPE_MAC_ADDRESS:
                self.default = str(MACAddressField().to_python(self.default))

        is_array = self.type == CustomObjectFieldTypeChoices.TYPE_ARRAY

        # Minimum/maximum values can be set only for numeric fields (or arrays of numbers)
        if self.type not in (
            CustomFieldTypeChoices.TYPE_INTEGER,
            CustomFieldTypeChoices.TYPE_DECIMAL,
        ) and not (
            is_array and self.array_element_type in (ArrayElementTypeChoices.INTEGER, ArrayElementTypeChoices.DECIMAL)
        ):
            if self.validation_minimum:
                raise ValidationError({'validation_minimum': _('A minimum value may be set only for numeric fields')})
            if self.validation_maximum:
                raise ValidationError({'validation_maximum': _('A maximum value may be set only for numeric fields')})

        # Limits must fit the values they bound: whole numbers for integers, and no more decimal
        # places than a decimal array's elements have.
        if self.type == CustomFieldTypeChoices.TYPE_INTEGER or (
            is_array and self.array_element_type == ArrayElementTypeChoices.INTEGER
        ):
            places, places_message = 0, _('Must be a whole number for integer values.')
        elif is_array and self.array_element_type == ArrayElementTypeChoices.DECIMAL:
            places = ARRAY_DECIMAL_PLACES
            places_message = _('Must have no more than {places} decimal places for decimal array elements.').format(
                places=ARRAY_DECIMAL_PLACES
            )
        else:
            places = None
        for attr in ('validation_minimum', 'validation_maximum'):
            bound = getattr(self, attr)
            if bound is None or isinstance(bound, bool):
                continue
            try:
                bound = decimal.Decimal(str(bound))
                too_precise = places is not None and bound != round(bound, places)
                # The schema format writes a fractional limit as a float, which holds only so many digits.
                too_long = (
                    bound != bound.to_integral_value()
                    and len(bound.normalize().as_tuple().digits) > VALIDATION_BOUND_FRACTIONAL_DIGITS
                )
            except (decimal.InvalidOperation, ValueError):
                continue  # not a number the field can store; its own validation reports it
            if too_precise:
                raise ValidationError({attr: places_message})
            if too_long:
                raise ValidationError(
                    {
                        attr: _('A limit with decimal places can have no more than {digits} digits in total.').format(
                            digits=VALIDATION_BOUND_FRACTIONAL_DIGITS
                        )
                    }
                )

        # Regex validation can be set only for text fields
        regex_types = (
            CustomFieldTypeChoices.TYPE_TEXT,
            CustomFieldTypeChoices.TYPE_LONGTEXT,
            CustomFieldTypeChoices.TYPE_URL,
        )
        if (
            self.validation_regex
            and self.type not in regex_types
            and not (is_array and self.array_element_type == ArrayElementTypeChoices.TEXT)
        ):
            raise ValidationError(
                {'validation_regex': _('Regular expression validation is supported only for text and URL fields')}
            )

        self._clean_array_attributes()

        # Uniqueness can not be enforced for boolean or multiobject fields
        if self.unique and self.type in [CustomFieldTypeChoices.TYPE_BOOLEAN, CustomFieldTypeChoices.TYPE_MULTIOBJECT]:
            raise ValidationError({'unique': _('Uniqueness cannot be enforced for boolean or multiobject fields')})

        # Coordinates fields expand into two columns and have no single value, so a
        # number of single-value options do not apply.
        if self.type == CustomObjectFieldTypeChoices.TYPE_COORDINATES:
            if self.unique:
                raise ValidationError({'unique': _('Uniqueness cannot be enforced for coordinates fields')})
            if self.default is not None:
                raise ValidationError({'default': _('A default value cannot be set for coordinates fields')})
            # A coordinates field has no single column matching its name, so it can
            # never be added to the search index. Force the weight to 0 rather than
            # silently honouring a non-zero value that has no effect.
            self.search_weight = 0

        # related_name can only be set for object-type fields
        if self.related_name and self.type not in (
            CustomFieldTypeChoices.TYPE_OBJECT,
            CustomFieldTypeChoices.TYPE_MULTIOBJECT,
        ):
            raise ValidationError(
                {'related_name': _('A reverse relation name can only be set for Object and MultiObject fields.')}
            )

        self.clean_related_name(getattr(self, '_pending_related_object_types', None))

        # Check if uniqueness constraint can be applied when changing from non-unique to unique.
        # _original is set by from_db only; deserialized objects (branch merge/revert)
        # never load from DB and won't have it — guard before touching self.original.
        if (
            self.pk
            and self.unique
            and not self._state.adding
            and hasattr(self, '_original')
            and not self.original.unique
        ):
            model = self.custom_object_type.get_model()
            model_field = bind_for_ddl(_primary_model_field(self), model, self.name)
            old_field = bind_for_ddl(_primary_model_field(self.original), model, self._original_name)

            # Route the probe through the branch's connection so the ALTER
            # TABLE runs in the active schema.  Using the default connection
            # here would either probe main's table from a branch context or
            # fail outright if the table only exists in the branch schema.
            probe_conn = _get_schema_connection()
            with deferred_constraints_flushed(
                probe_conn,
                [model._meta.db_table],
                _object_fk_columns(model, self._original_name, self.original.type, self.original.is_polymorphic),
            ):
                try:
                    with transaction.atomic(using=probe_conn.alias), probe_conn.schema_editor() as test_schema_editor:
                        test_schema_editor.alter_field(model, old_field, model_field)
                        # If we get here, the constraint was applied successfully
                        # Now raise a custom exception to rollback the test transaction
                        raise UniquenessConstraintTestError()
                except UniquenessConstraintTestError:
                    # The constraint can be applied, validation passes
                    pass
                except IntegrityError:
                    # The constraint cannot be applied due to existing non-unique values
                    raise ValidationError(
                        {
                            'unique': _(
                                "Custom objects with non-unique values already exist so this action isn't permitted"
                            )
                        }
                    )

        # Toggling a field from optional to required can strand existing rows that
        # left it blank: blank=False is checked by full_clean() against every field
        # on the object, so even an edit that never touches this field would then
        # fail. Mirrors the uniqueness pre-flight check above, minus the DDL probe -
        # required is enforced at the application layer only (blank/serializer
        # required=True), never as a DB-level NOT NULL, so there is no schema change
        # to test-drive here, just existing data to check.
        if (
            self.pk
            and self.required
            and not self._state.adding
            and hasattr(self, '_original')
            and not self.original.required
        ):
            model = self.custom_object_type.get_model()
            model_field = FIELD_TYPE_CLASS[self.type]().get_model_field(self)
            columns = model_field if isinstance(model_field, dict) else {self.name: model_field}
            # Only columns actually made non-blank by this field's required flag
            # (e.g. a url field's title column always stays blank=True). Plain
            # object/multiobject fields follow required and so ARE checkable
            # here. A *polymorphic* relationship field's "column" may not be a
            # real, directly queryable Django Field at all, though: a
            # polymorphic multiobject's is a PolymorphicM2MDescriptor (no
            # .blank attribute), and a polymorphic object field's dict includes
            # a GenericForeignKey entry alongside its two real backing columns
            # - a real Field with .blank=False by default, but not itself a
            # queryable column (values_list() can't resolve it). Treat anything
            # without a usable .blank, and GFKs specifically, as always
            # blank=True, i.e. not checkable here.
            required_columns = {
                name: f
                for name, f in columns.items()
                if not isinstance(f, GenericForeignKey) and not getattr(f, 'blank', True)
            }
            if required_columns:
                # The columns still have their old names if the field is being renamed too.
                old_columns = {
                    new: old for old, new in _backing_column_renames(self.type, self._original_name, self.name)
                }
                existing = model.objects.values_list(*(old_columns.get(name, name) for name in required_columns))
                for row in existing.iterator():
                    if any(value in f.empty_values for value, f in zip(row, required_columns.values())):
                        raise ValidationError(
                            {
                                'required': _(
                                    'Custom objects with a blank value for this field '
                                    "already exist, so this action isn't permitted"
                                )
                            }
                        )

        # Choice set must be set on selection fields, and *only* on selection fields
        if self.type in (
            CustomFieldTypeChoices.TYPE_SELECT,
            CustomFieldTypeChoices.TYPE_MULTISELECT,
        ):
            if not self.choice_set:
                raise ValidationError({'choice_set': _('Selection fields must specify a set of choices.')})
        elif self.choice_set:
            raise ValidationError({'choice_set': _('Choices may be set only on selection fields.')})

        # Object fields must define an object_type; other fields must not
        if self.type in (
            CustomFieldTypeChoices.TYPE_OBJECT,
            CustomFieldTypeChoices.TYPE_MULTIOBJECT,
        ):
            if self.is_polymorphic:
                # For polymorphic fields, related_object_type must be null
                if self.related_object_type:
                    raise ValidationError(
                        {
                            'related_object_type': _(
                                'Polymorphic object fields must not define a single object type; '
                                "use 'Related object types' instead."
                            )
                        }
                    )
                # related_object_types validation happens in forms (M2M set after save)
            else:
                if not self.related_object_type:
                    raise ValidationError({'related_object_type': _('Object fields must define an object type.')})
        elif self.related_object_type:
            raise ValidationError(
                {'type': _('{type} fields may not define an object type.').format(type=self.get_type_display())}
            )
        elif self.is_polymorphic:
            raise ValidationError({'is_polymorphic': _('Only Object and Multi-Object fields may be polymorphic.')})

        # Related object filter can be set only for object-type fields, and must contain a dictionary mapping (if set)
        if self.related_object_filter is not None:
            if self.type not in (
                CustomFieldTypeChoices.TYPE_OBJECT,
                CustomFieldTypeChoices.TYPE_MULTIOBJECT,
            ):
                raise ValidationError(
                    {'related_object_filter': _('A related object filter can be defined only for object fields.')}
                )
            if type(self.related_object_filter) is not dict:
                raise ValidationError(
                    {'related_object_filter': _('Filter must be defined as a dictionary mapping attributes to values.')}
                )
            # Each value must be a scalar or a list of scalars (rendered as query parameters)
            for attr, value in self.related_object_filter.items():
                values = value if isinstance(value, (list, tuple)) else [value]
                if any(isinstance(v, (dict, list, tuple)) for v in values):
                    raise ValidationError(
                        {
                            'related_object_filter': _(
                                "Invalid value for filter attribute '{attr}': values must be a scalar or a list of "
                                'scalars.'
                            ).format(attr=attr)
                        }
                    )

        # Prevent flipping is_polymorphic on an existing field.  The DB schema
        # (concrete GFK columns or through table) was created for the original value;
        # changing it would leave the schema in an inconsistent state.
        if self.pk and bool(self.is_polymorphic) != bool(self._original_is_polymorphic):
            raise ValidationError({'is_polymorphic': _('Cannot change the polymorphic flag after field creation.')})

        # Prevent renaming a polymorphic field.
        #
        # For a polymorphic GFK field the concrete DB columns are named
        # "{name}_content_type" and "{name}_object_id"; for a polymorphic
        # MultiObject field the through table is named
        # "custom_objects_{cot_id}_{name}".  The save() path currently has no
        # logic to rename these artefacts (it falls through to `pass`), so
        # allowing a rename would silently leave the DB schema out of sync with
        # the field name stored in the row — causing query failures at runtime.
        #
        # Until explicit rename logic is implemented (renaming the GFK columns
        # and/or the through table analogously to the non-polymorphic rename path
        # at save() line ~1749), we reject renames outright.
        if self.pk and (self.is_polymorphic or self._original_is_polymorphic) and self.name != self._original_name:
            raise ValidationError({'name': _('Cannot rename a polymorphic field after creation.')})

        # Prevent converting an existing field to or from a multi-column type
        # (coordinates, url).
        #
        # A multi-column field occupies more than one concrete column ("{name}_latitude"/
        # "{name}_longitude" for coordinates, "{name}"/"{name}_title" for url) while every
        # other field type (and, prior to this conversion, the field itself) occupies a
        # single column. The save() path has no logic to migrate between those shapes, so
        # allowing the conversion would either leave columns orphaned or attempt to alter a
        # column that doesn't exist, raising an uncaught database error. Reject it here,
        # mirroring the polymorphic-flag guard above.
        if self.pk and not self._state.adding and is_multi_column_type_change(self._original_type, self.type):
            raise ValidationError(
                {
                    'type': _(
                        "Cannot change a field's type to or from a multi-column type (coordinates, URL) after creation."
                    )
                }
            )

        # An array column can't be converted to or from another type's column, and its
        # element type and tuple size are part of the column's type.
        if self.pk and not self._state.adding:
            if self.type != self._original_type and CustomObjectFieldTypeChoices.TYPE_ARRAY in (
                self.type,
                self._original_type,
            ):
                raise ValidationError({'type': _("Cannot change a field's type to or from array after creation.")})
            if self.type == CustomObjectFieldTypeChoices.TYPE_ARRAY:
                if self.array_element_type != self._original_array_element_type:
                    raise ValidationError(
                        {'array_element_type': _("Cannot change an array's element type after creation.")}
                    )
                if self.array_tuple_size != self._original_array_tuple_size:
                    raise ValidationError(
                        {'array_tuple_size': _("Cannot change an array's tuple size after creation.")}
                    )

        # A constraint covers this field's column(s) as they are now; changing the type
        # or polymorphic flag would change them under it.
        if (
            self.pk
            and not self._state.adding
            and (self.type != self._original_type or self.is_polymorphic != self._original_is_polymorphic)
        ):
            constraint_names = list(self.constraints.values_list('name', flat=True))
            if constraint_names:
                raise ValidationError(
                    {
                        'type': _(
                            'This field is part of constraint(s) {names}; remove it from them before changing its type.'
                        ).format(names=', '.join(constraint_names))
                    }
                )

        # Prevent converting an existing field to or from multi-object.
        #
        # A multi-object field has no column on the parent table; its data lives in a
        # separate through table. The save() path has no logic to migrate between a
        # column and a through table, so the conversion would persist the new type with
        # no matching schema and break every later query against the type.
        if (
            self.pk
            and not self._state.adding
            and self.type != self._original_type
            and CustomFieldTypeChoices.TYPE_MULTIOBJECT in (self.type, self._original_type)
        ):
            raise ValidationError({'type': _("Cannot change a field's type to or from multi-object after creation.")})

        # Guard against backing-column name collisions.
        #
        # A multi-column field expands into more than one real column (see above). If a
        # sibling field already occupies one of those column names (or vice versa: a plain
        # field named e.g. "<coord>_latitude" or "<url>_title"), the schema editor would
        # issue a duplicate-column ALTER and PostgreSQL would raise a ProgrammingError
        # instead of a clean validation error. Detect the overlap here.
        if self.custom_object_type_id:
            own_columns = _occupied_columns(self.name, self.type)
            # A clash can only involve a multi-column field's expanded columns. If this
            # field isn't multi-column, only sibling multi-column fields can collide with
            # it — so skip the full sibling scan and query just those (usually zero) to
            # avoid an extra queryset on every field's save.
            if self.type in MULTI_COLUMN_TYPES:
                siblings = self.custom_object_type.fields.all()
            else:
                siblings = self.custom_object_type.fields.filter(type__in=MULTI_COLUMN_TYPES)
            if self.pk:
                siblings = siblings.exclude(pk=self.pk)
            for sibling in siblings:
                clash = own_columns & _occupied_columns(sibling.name, sibling.type)
                if clash:
                    raise ValidationError(
                        {
                            'name': _(
                                "Field name conflicts with column '{column}' already used by field "
                                "'{other}' on this custom object type."
                            ).format(column=sorted(clash)[0], other=sibling.name)
                        }
                    )

        # on_delete_behavior is only meaningful for Object-type fields.  A non-polymorphic
        # field's database FK enforces it; apply_polymorphic_on_delete() does for a
        # polymorphic one.
        if self.type != CustomFieldTypeChoices.TYPE_OBJECT:
            self.on_delete_behavior = ObjectFieldOnDeleteChoices.SET_NULL

        # Check for recursion in object and multiobject fields (non-polymorphic only).
        # Polymorphic fields' allowed types are a M2M set after save(), so their recursion
        # check runs in the check_polymorphic_recursion m2m_changed signal handler instead.
        if (
            not self.is_polymorphic
            and self.type
            in (
                CustomFieldTypeChoices.TYPE_OBJECT,
                CustomFieldTypeChoices.TYPE_MULTIOBJECT,
            )
            and self.related_object_type_id
            and self.related_object_type.app_label == APP_LABEL
        ):
            self._check_recursion()

    def _check_recursion(self):
        """
        Check for circular references in object and multiobject fields.
        Raises ValidationError if recursion is detected.
        """
        # Check if this field points to the same custom object type (self-referential)
        if self.related_object_type_id == self.custom_object_type.object_type_id:
            return  # Self-referential fields are allowed

        # Get the related custom object type directly from the object_type relationship
        try:
            related_custom_object_type = CustomObjectType.objects.get(object_type=self.related_object_type)
        except CustomObjectType.DoesNotExist:
            return  # Not a custom object type, no recursion possible

        # Check for circular references by traversing the dependency chain
        visited = {self.custom_object_type.id}
        if self._has_circular_reference(related_custom_object_type, visited):
            raise ValidationError(
                {
                    'related_object_type': _(
                        'Circular reference detected. This field would create a circular dependency '
                        'between custom object types.'
                    )
                }
            )

    def _has_circular_reference(self, custom_object_type, visited):
        """
        Recursively check if there's a circular reference by following the dependency chain.

        Args:
            custom_object_type: The CustomObjectType object to check
            visited: Set of custom object type IDs already visited in this traversal

        Returns:
            bool: True if a circular reference is detected, False otherwise
        """
        # If we've already visited this node, it's a genuine cycle only when the
        # node is the origin COT (the one that owns the field being validated).
        # Re-encountering a non-origin node that was already explored in a
        # different branch of the DFS is NOT a cycle — returning True there
        # would cause a false positive when an intermediate COT has a
        # self-referencing field (e.g. a multiobject pointing back to itself).
        if custom_object_type.id in visited:
            return custom_object_type.id == self.custom_object_type.id

        # Add this type to visited set
        visited.add(custom_object_type.id)

        # Track ContentTypes already enqueued for recursion to avoid redundant work.
        related_objects_checked = set()

        # Non-polymorphic object/multiobject fields: target stored on related_object_type FK.
        for field in custom_object_type.fields.filter(
            type__in=[
                CustomFieldTypeChoices.TYPE_OBJECT,
                CustomFieldTypeChoices.TYPE_MULTIOBJECT,
            ],
            is_polymorphic=False,
            related_object_type__isnull=False,
            related_object_type__app_label=APP_LABEL,
        ):
            if field.related_object_type in related_objects_checked:
                continue
            related_objects_checked.add(field.related_object_type)
            try:
                next_custom_object_type = CustomObjectType.objects.get(object_type=field.related_object_type)
            except CustomObjectType.DoesNotExist:
                continue
            if self._has_circular_reference(next_custom_object_type, visited):
                return True

        # Polymorphic object/multiobject fields: targets stored on related_object_types M2M.
        for poly_field in custom_object_type.fields.filter(
            type__in=[
                CustomFieldTypeChoices.TYPE_OBJECT,
                CustomFieldTypeChoices.TYPE_MULTIOBJECT,
            ],
            is_polymorphic=True,
        ):
            for ot in poly_field.related_object_types.filter(app_label=APP_LABEL):
                if ot in related_objects_checked:
                    continue
                related_objects_checked.add(ot)
                try:
                    next_custom_object_type = CustomObjectType.objects.get(object_type=ot)
                except CustomObjectType.DoesNotExist:
                    continue
                if self._has_circular_reference(next_custom_object_type, visited):
                    return True

        return False

    def serialize(self, value):
        """
        Prepare a value for storage as JSON data.
        """
        if value is None:
            return value
        if self.type == CustomFieldTypeChoices.TYPE_DATE and type(value) is date:
            return value.isoformat()
        if self.type == CustomFieldTypeChoices.TYPE_DATETIME and type(value) is datetime:
            return value.isoformat()
        if self.type == CustomFieldTypeChoices.TYPE_OBJECT:
            if self.is_polymorphic and value is not None:
                ct = ContentType.objects.get_for_model(value)
                return {'content_type_id': ct.pk, 'object_id': value.pk}
            return value.pk
        if self.type == CustomFieldTypeChoices.TYPE_MULTIOBJECT:
            if self.is_polymorphic:
                result = []
                for obj in value:
                    ct = ContentType.objects.get_for_model(obj)
                    result.append({'content_type_id': ct.pk, 'object_id': obj.pk})
                return result or None
            return [obj.pk for obj in value] or None
        return value

    def deserialize(self, value):
        """
        Convert JSON data to a Python object suitable for the field type.
        """
        if value is None:
            return value
        if self.type == CustomFieldTypeChoices.TYPE_DATE:
            try:
                return date.fromisoformat(value)
            except ValueError:
                return value
        if self.type == CustomFieldTypeChoices.TYPE_DATETIME:
            try:
                return datetime.fromisoformat(value)
            except ValueError:
                return value
        if self.type == CustomFieldTypeChoices.TYPE_OBJECT:
            if self.is_polymorphic and isinstance(value, dict):
                try:
                    ct = ContentType.objects.get(pk=value['content_type_id'])
                    model = ct.model_class()
                    return model.objects.filter(pk=value['object_id']).first() if model else None
                except (ContentType.DoesNotExist, KeyError):
                    return None
            if not self.related_object_type:
                return None
            model = self.related_object_type.model_class()
            return model.objects.filter(pk=value).first()
        if self.type == CustomFieldTypeChoices.TYPE_MULTIOBJECT:
            if self.is_polymorphic and isinstance(value, list):
                results = []
                for item in value:
                    if isinstance(item, dict):
                        try:
                            ct = ContentType.objects.get(pk=item['content_type_id'])
                            model = ct.model_class()
                            if model:
                                obj = model.objects.filter(pk=item['object_id']).first()
                                if obj:
                                    results.append(obj)
                        except (ContentType.DoesNotExist, KeyError):
                            pass
                return results
            if not self.related_object_type:
                return []
            model = self.related_object_type.model_class()
            return model.objects.filter(pk__in=value)
        return value

    def validate(self, value):
        """
        Validate a value according to the field's type validation rules.
        """
        if value not in [None, ''] and self.type == CustomObjectFieldTypeChoices.TYPE_ARRAY:
            try:
                FIELD_TYPE_CLASS[self.type]().get_model_field(self).clean(value, None)
            except ValidationError as exc:
                raise ValidationError(' '.join(exc.messages))
            return

        if value not in [None, '']:
            # Validate text and URL fields
            if self.type in (
                CustomFieldTypeChoices.TYPE_TEXT,
                CustomFieldTypeChoices.TYPE_LONGTEXT,
                CustomFieldTypeChoices.TYPE_URL,
            ):
                if type(value) is not str:
                    raise ValidationError(_('Value must be a string.'))
                # re.search, not re.match: RegexValidator on the model and form fields
                # searches, so a default must be accepted under the same rule as object values.
                if self.validation_regex and not re.search(self.validation_regex, value):
                    raise ValidationError(_("Value must match regex '{regex}'").format(regex=self.validation_regex))

            # Validate color
            elif self.type == CustomObjectFieldTypeChoices.TYPE_COLOR:
                if not isinstance(value, str):
                    raise ValidationError(_('Value must be a string.'))
                ColorValidator(value)

            # Validate MAC address
            elif self.type == CustomObjectFieldTypeChoices.TYPE_MAC_ADDRESS:
                if not isinstance(value, str):
                    raise ValidationError(_('Value must be a string.'))
                MACAddressField().to_python(value)

            # Validate integer
            elif self.type == CustomFieldTypeChoices.TYPE_INTEGER:
                if type(value) is not int:
                    raise ValidationError(_('Value must be an integer.'))
                if self.validation_minimum is not None and value < self.validation_minimum:
                    raise ValidationError(
                        _('Value must be at least {minimum}').format(minimum=format_bound(self.validation_minimum))
                    )
                if self.validation_maximum is not None and value > self.validation_maximum:
                    raise ValidationError(
                        _('Value must not exceed {maximum}').format(maximum=format_bound(self.validation_maximum))
                    )

            # Validate decimal
            elif self.type == CustomFieldTypeChoices.TYPE_DECIMAL:
                try:
                    decimal.Decimal(value)
                except decimal.InvalidOperation:
                    raise ValidationError(_('Value must be a decimal.'))
                if self.validation_minimum is not None and value < self.validation_minimum:
                    raise ValidationError(
                        _('Value must be at least {minimum}').format(minimum=format_bound(self.validation_minimum))
                    )
                if self.validation_maximum is not None and value > self.validation_maximum:
                    raise ValidationError(
                        _('Value must not exceed {maximum}').format(maximum=format_bound(self.validation_maximum))
                    )

            # Validate boolean
            elif self.type == CustomFieldTypeChoices.TYPE_BOOLEAN and value not in [
                True,
                False,
                1,
                0,
            ]:
                raise ValidationError(_('Value must be true or false.'))

            # Validate date
            elif self.type == CustomFieldTypeChoices.TYPE_DATE:
                if type(value) is not date:
                    try:
                        date.fromisoformat(value)
                    except ValueError:
                        raise ValidationError(_('Date values must be in ISO 8601 format (YYYY-MM-DD).'))

            # Validate date & time
            elif self.type == CustomFieldTypeChoices.TYPE_DATETIME:
                if type(value) is not datetime:
                    try:
                        datetime_from_timestamp(value)
                    except ValueError:
                        raise ValidationError(
                            _('Date and time values must be in ISO 8601 format (YYYY-MM-DD HH:MM:SS).')
                        )

            # Validate selected choice
            elif self.type == CustomFieldTypeChoices.TYPE_SELECT:
                if value not in self.choice_set.values:
                    raise ValidationError(
                        _('Invalid choice ({value}) for choice set {choiceset}.').format(
                            value=value, choiceset=self.choice_set
                        )
                    )

            # Validate all selected choices
            elif self.type == CustomFieldTypeChoices.TYPE_MULTISELECT:
                if not set(value).issubset(self.choice_set.values):
                    raise ValidationError(
                        _('Invalid choice(s) ({value}) for choice set {choiceset}.').format(
                            value=value, choiceset=self.choice_set
                        )
                    )

            # Validate selected object
            elif self.type == CustomFieldTypeChoices.TYPE_OBJECT:
                if self.is_polymorphic:
                    # Polymorphic value is {"content_type_id": int, "object_id": int}
                    if (
                        not isinstance(value, dict)
                        or not isinstance(value.get('content_type_id'), int)
                        or not isinstance(value.get('object_id'), int)
                    ):
                        raise ValidationError(
                            _(
                                'Polymorphic object value must be a dict with integer '
                                'content_type_id and object_id keys, not {type}.'
                            ).format(type=type(value).__name__)
                        )
                elif type(value) is not int:
                    raise ValidationError(_('Value must be an object ID, not {type}').format(type=type(value).__name__))

            # Validate selected objects
            elif self.type == CustomFieldTypeChoices.TYPE_MULTIOBJECT:
                if type(value) is not list:
                    raise ValidationError(
                        _('Value must be a list of object IDs, not {type}').format(type=type(value).__name__)
                    )
                for id in value:
                    if self.is_polymorphic:
                        # Each polymorphic entry is {"content_type_id": int, "object_id": int}
                        if (
                            not isinstance(id, dict)
                            or not isinstance(id.get('content_type_id'), int)
                            or not isinstance(id.get('object_id'), int)
                        ):
                            raise ValidationError(
                                _(
                                    'Each polymorphic multiobject value must be a dict with '
                                    'integer content_type_id and object_id keys.'
                                )
                            )
                    elif type(id) is not int:
                        raise ValidationError(_('Found invalid object ID: {id}').format(id=id))

        elif self.required:
            raise ValidationError(_('Required field cannot be empty.'))

    @classmethod
    def from_db(cls, db, field_names, values, **kwargs):
        # **kwargs forwards Django 6.1+'s keyword-only fetch_mode to super()
        # while staying compatible with older Django, which accepts no extra kwargs here.
        instance = super().from_db(db, field_names, values, **kwargs)

        # save original values, when model is loaded from database,
        # in a separate attribute on the model
        instance._loaded_values = dict(zip(field_names, values))
        instance._original = cls(**instance._loaded_values)
        return instance

    @property
    def original(self):
        return self._original

    @property
    def through_table_name(self):
        # STABILITY CONTRACT — do not change this formula without a data migration.
        #
        # The table name is computed from (custom_object_type_id, name) and is
        # never stored in the database.  It is used as the physical PostgreSQL
        # table name for polymorphic M2M through tables and as part of the
        # in-memory Django model name returned by through_model_name.
        #
        # Consequences of changing the formula:
        #   • Existing through tables in live databases would be orphaned (the
        #     new name would not match any table on disk).
        #   • Any serialised reference to the through model (e.g. in cached app
        #     state or migration history) would become unresolvable.
        #
        # If the formula must change, write a data migration that renames every
        # affected table with ALTER TABLE … RENAME TO before deploying the new
        # code, and update through_model_name to match.  The formula itself
        # lives in through_table_name_for(), shared with branch-merge replay.
        return through_table_name_for(self.custom_object_type_id, self.name)

    @property
    def through_model_name(self):
        # Derived directly from through_table_name; see its stability contract above.
        # The "Through_" prefix ensures the in-memory model name is unique within
        # the app registry and does not collide with user-visible model names.
        return f'Through_{self.through_table_name}'

    @classmethod
    def deserialize_object(cls, data, pk=None):
        """Branching merge/revert hook — replays through the real ``save()``.

        Same shape as ``CustomObjectType.deserialize_object``: the default
        ``DeserializedObject.save(raw=True)`` skips our ``save()``, so the
        column never gets added.  This wrapper runs the full lifecycle.
        """
        inner = _deserialize_object(cls, data, pk=pk)

        class _SchemaAwareDeserialized:
            def __init__(self, deserialized):
                self._inner = deserialized
                self.object = deserialized.object

            def save(self, using=None, **kwargs):
                self.object.save()
                if self._inner.m2m_data:
                    for accessor_name, object_list in self._inner.m2m_data.items():
                        getattr(self.object, accessor_name).set(object_list)
                    self._inner.m2m_data = None

        return _SchemaAwareDeserialized(inner)

    def save(self, *args, **kwargs):
        _check_schema_change_allowed(CustomObjectTypeField)
        is_new = self._state.adding

        schema_conn = _get_schema_connection()

        # Auto-assign schema_id from the parent's monotonic counter.  IDs are
        # never reused, even after a field is deleted; the
        # UniqueConstraint(schema_id, custom_object_type) is the race safety net.
        # bulk_create() bypasses save() — callers must set schema_id explicitly.
        if self._state.adding and self.schema_id is None:
            # Atomic and queryset pinned to schema_conn — the branching router
            # routes CustomObjectType writes to the branch connection.
            with transaction.atomic(using=schema_conn.alias):
                cot = (
                    CustomObjectType.objects.using(schema_conn.alias)
                    .select_for_update()
                    .get(pk=self.custom_object_type_id)
                )
                # Branch merges can leave the counter behind existing field IDs
                # because QuerySet.update() does not create change log entries.
                highest_in_use = (
                    CustomObjectTypeField.objects.using(schema_conn.alias)
                    .filter(custom_object_type_id=self.custom_object_type_id)
                    .aggregate(Max('schema_id'))['schema_id__max']
                    or 0
                )
                new_schema_id = max(cot.next_schema_id, highest_in_use) + 1
                # update() avoids post_save → clear_model_cache; the cache must
                # remain valid until this field's own get_model() below.
                CustomObjectType.objects.using(schema_conn.alias).filter(pk=self.custom_object_type_id).update(
                    next_schema_id=new_schema_id
                )
                self.schema_id = new_schema_id

        field_type = FIELD_TYPE_CLASS[self.type]()
        model = self.custom_object_type.get_model()

        # Schema mutation + audit-key rewrite + cache bump + parent save() share
        # one atomic so a failure between DDL and row save can't leave audit
        # data rewritten but the field record un-persisted (or vice versa).
        with transaction.atomic(using=schema_conn.alias):
            with schema_conn.schema_editor() as schema_editor:
                # Pending deferred FK checks would block the ALTER TABLE below.  An
                # edit that changes nothing in the database (e.g. a label) skips them.
                flush_deferred_constraints(
                    schema_editor,
                    [model._meta.db_table],
                    ()
                    if self._state.adding
                    else _object_fk_columns(
                        model, self._original_name, self._original_type, self._original_is_polymorphic
                    ),
                    before_first_statement=not self._state.adding,
                )
                if self._state.adding:
                    if self.type == CustomObjectFieldTypeChoices.TYPE_COORDINATES:
                        # Coordinates expand into two concrete columns (latitude/longitude).
                        for column_name, model_field in field_type.get_model_field(self).items():
                            bind_for_ddl(model_field, model, column_name)
                            schema_editor.add_field(model, model_field)
                        _apply_deferred_co_field(self)
                    elif self.is_polymorphic:
                        if self.type == CustomFieldTypeChoices.TYPE_OBJECT:
                            field_type.add_polymorphic_object_columns(self, model, schema_editor)
                        elif self.type == CustomFieldTypeChoices.TYPE_MULTIOBJECT:
                            field_type.create_polymorphic_m2m_table(self, model, schema_editor)
                    else:
                        _schema_add_field(self, model, schema_editor, schema_conn)
                        if self.type == CustomObjectFieldTypeChoices.TYPE_URL:
                            # Add the title column before _apply_deferred_co_field()
                            # runs below -- it replays both <name> and <name>_title
                            # from buffered squash-merge data, and an UPDATE against
                            # a column that doesn't exist yet would fail.
                            title_name = field_type.title_field_name(self)
                            title_field = field_type.get_model_field(self)[title_name]
                            bind_for_ddl(title_field, model, title_name)
                            with schema_conn.cursor() as cursor:
                                existing_cols = {
                                    col.name
                                    for col in schema_conn.introspection.get_table_description(
                                        cursor, model._meta.db_table
                                    )
                                }
                            if title_field.column in existing_cols:
                                logger.debug(
                                    '_schema_add_field: %r already exists on %s, skipping',
                                    title_field.column,
                                    model._meta.db_table,
                                )
                            else:
                                schema_editor.add_field(model, title_field)
                        _apply_deferred_co_field(self)
                        if self.type == CustomFieldTypeChoices.TYPE_MULTIOBJECT:
                            _fill_multiobject_default(self, schema_conn)
                else:
                    if self.type == CustomObjectFieldTypeChoices.TYPE_COORDINATES:
                        # Only a rename touches the schema; other attribute changes
                        # (label, description, …) are persisted by super().save() below.
                        if self.name != self._original_name:
                            new_fields = list(field_type.get_model_field(self).items())
                            old_fields = list(field_type.get_model_field(self.original).items())
                            for (old_col, old_field), (new_col, new_field) in zip(old_fields, new_fields):
                                bind_for_ddl(old_field, model, old_col)
                                bind_for_ddl(new_field, model, new_col)
                                schema_editor.alter_field(model, old_field, new_field)
                    # Polymorphic renames/type changes are rejected in clean();
                    # raise here if one slipped through to avoid silent column drift.
                    elif self.is_polymorphic or self._original_is_polymorphic:
                        if self.name != self._original_name:
                            raise ValidationError({'name': _('Cannot rename a polymorphic field after creation.')})
                    else:
                        _schema_alter_field(self.original, self, model, schema_editor, schema_conn)
                        if self.type == CustomObjectFieldTypeChoices.TYPE_URL and self.name != self._original_name:
                            # Only a rename touches the title column; other attribute
                            # changes are persisted by super().save() below.
                            old_title = field_type.title_field_name(self.original)
                            new_title = field_type.title_field_name(self)
                            old_title_field = field_type.get_model_field(self.original)[old_title]
                            new_title_field = field_type.get_model_field(self)[new_title]
                            bind_for_ddl(old_title_field, model, old_title)
                            bind_for_ddl(new_title_field, model, new_title)

                            def _resolve_live_title_column():
                                try:
                                    live_fi = CustomObjectTypeField.objects.using(schema_conn.alias).get(pk=self.pk)
                                except CustomObjectTypeField.DoesNotExist:
                                    return None
                                live_title_name = field_type.title_field_name(live_fi)
                                live_title_field = field_type.get_model_field(live_fi)[live_title_name]
                                return bind_for_ddl(live_title_field, model, live_title_name)

                            _alter_column_with_rename_conflict_resolution(
                                old_title_field,
                                new_title_field,
                                model,
                                schema_editor,
                                schema_conn,
                                resolve_live_column=_resolve_live_title_column,
                                log_label='CustomObjectTypeField.save (title column)',
                            )

            # Rewrite historical audit-data keys so any future replay can
            # resolve old or new name to the current field name.
            if not self._state.adding and not self.is_polymorphic and self._original_name != self.name:
                for old_column, new_column in _backing_column_renames(self.type, self._original_name, self.name):
                    _rename_objectchange_field_key(self, old_column, new_column)

            # FK-constraint decision inside the atomic so a rollback discards it too.
            should_ensure_fk = False
            if self.type == CustomFieldTypeChoices.TYPE_OBJECT and not self.is_polymorphic:
                if self._state.adding:
                    should_ensure_fk = True
                else:
                    type_changed_to_object = (
                        self._original_type != CustomFieldTypeChoices.TYPE_OBJECT
                        and self.type == CustomFieldTypeChoices.TYPE_OBJECT
                    )
                    related_object_changed = (
                        self._original_type == CustomFieldTypeChoices.TYPE_OBJECT
                        and self.related_object_type_id != self._original_related_object_type_id
                    )
                    on_delete_changed = (
                        self._original_type == CustomFieldTypeChoices.TYPE_OBJECT
                        and self.on_delete_behavior != self._original_on_delete_behavior
                    )
                    should_ensure_fk = type_changed_to_object or related_object_changed or on_delete_changed
                    if not should_ensure_fk and self._original_type == CustomFieldTypeChoices.TYPE_OBJECT:
                        # Any change which altered the column above (e.g. its name, uniqueness or
                        # default) may have replaced the FK with Django's (deferrable, NO ACTION).
                        should_ensure_fk = not self.custom_object_type._field_fk_constraint_current(
                            self, using=schema_conn.alias
                        )

            self.custom_object_type.clear_model_cache(self.custom_object_type.id)

            # Bump cache_timestamp to invalidate other workers.  snapshot() first
            # so change logging records a correct pre-state.
            self.custom_object_type.snapshot()
            self.custom_object_type.save(update_fields=['cache_timestamp'])

            # Only making a field primary demotes the others. A field already primary when
            # loaded, and demoted since (e.g. earlier in the same bulk update), stays demoted.
            update_fields = kwargs.get('update_fields')
            if (
                self.primary
                and self._original_primary
                and not self._state.adding
                and not CustomObjectTypeField.objects.using(schema_conn.alias).filter(pk=self.pk, primary=True).exists()
            ):
                self.primary = False

            super().save(*args, **kwargs)

            # Save this field first so nested model builds see its changes.
            # The type's row lock serializes promotions.
            # Save each demotion so change logging and branch merges include it.
            if self.primary and (update_fields is None or 'primary' in update_fields):
                other_primaries = (
                    CustomObjectTypeField.objects.using(schema_conn.alias)
                    .filter(custom_object_type_id=self.custom_object_type_id, primary=True)
                    .exclude(pk=self.pk)
                )
                for field in other_primaries:
                    # Reuse the type instance to keep the caller's cache timestamp current.
                    field.custom_object_type = self.custom_object_type
                    field.snapshot()
                    field.primary = False
                    field.save()

            # On rename, regenerate now: healing needs the class with the new field
            # set, and runs in this same transaction so a reader can never observe
            # the rename committed without the unmasked base field's column.  (If
            # the transaction rolls back after this, the class is rebuilt on the
            # next lookup; see _mark_registered_in_transaction.)  Non-rename
            # changes lean on cache_timestamp for lazy invalidation; we skip the
            # apps.clear_cache() cascade so signal-driven cache evictions (e.g.
            # clear_cache_on_field_save for OBJECT fields) survive.
            renamed = not self._state.adding and not self.is_polymorphic and self._original_name != self.name
            if renamed:
                updated_model = self.custom_object_type.get_model(no_cache=True)
                heal_unmasked_fields(self.custom_object_type, updated_model, schema_conn)
                # The through table was renamed, so the through model registered under
                # the old name is stale, here and in other workers (see stale_models).
                # A branch's rename leaves main's table alone.
                if self.type == CustomFieldTypeChoices.TYPE_MULTIOBJECT and schema_conn is connection:
                    from netbox_custom_objects.stale_models import signal_through_model_removed

                    _old_through_model_name = (
                        f'Through_{through_table_name_for(self.custom_object_type_id, self._original_name)}'
                    )
                    CustomObjectType._unregister_model_names([_old_through_model_name], main_only=True)
                    _signal_args = (self.custom_object_type_id, _old_through_model_name)
                    transaction.on_commit(lambda: signal_through_model_removed(*_signal_args))

        # FK constraint runs after commit: inside the transaction it would hit
        # "pending trigger events" and fight a branch merge's row ordering.
        # Registered on the schema connection so it fires when that commits.
        if should_ensure_fk:
            _alias = schema_conn.alias
            _field_pk = self.pk
            _field_name = self.name
            _cot = self.custom_object_type

            def ensure_constraint():
                try:
                    with transaction.atomic(using=_alias):
                        # Read the field after the lock, so a delayed hook can't apply an outdated setting.
                        _cot._lock_database_table(connections[_alias])
                        try:
                            field = (
                                CustomObjectTypeField.objects.using(_alias)
                                .select_related(
                                    'custom_object_type',
                                    'related_object_type',
                                )
                                .get(pk=_field_pk)
                            )
                        except CustomObjectTypeField.DoesNotExist:
                            return
                        field.custom_object_type._ensure_field_fk_constraint(field, using=_alias)
                except Exception:
                    logger.exception(
                        'Failed to create the FK constraint for Object field %r on custom object type %r',
                        _field_name,
                        _cot.pk,
                    )

            transaction.on_commit(ensure_constraint, using=_alias)

        # Clean up stale descriptor when related_name is renamed on an existing polymorphic field
        if not is_new and self.is_polymorphic and hasattr(self, '_original'):
            old_name = self.original.related_name
            if old_name and old_name != self.related_name:
                _unwire_polymorphic_reverse_descriptors(self, related_name=old_name)

        # Reindex all objects of this type if search indexing was affected.
        # Compare against the __init__ snapshot: ``_original`` is only set by
        # from_db(), so an instance created in-process and saved again has none.
        needs_reindex = self.search_weight > 0 if is_new else self.search_weight != self._original_search_weight
        if needs_reindex:
            _cot_id = self.custom_object_type_id
            transaction.on_commit(lambda: ReindexCustomObjectTypeJob.enqueue(cot_id=_cot_id))
        # Refresh the snapshots so a later save of this instance compares against this one.
        self._original_search_weight = self.search_weight
        self._original_primary = self.primary

    def delete(self, *args, **kwargs):
        _check_schema_change_allowed(CustomObjectTypeField)
        # Dropping the column would drop the database constraint anyway; delete the
        # constraint records first so they are change-logged and leave the model.
        for constraint in self.constraints:
            constraint.delete()

        field_type = FIELD_TYPE_CLASS[self.type]()
        model = self.custom_object_type.get_model()
        schema_conn = _get_schema_connection()
        _dropped_through_model = None

        # Remove reverse descriptors before the M2M rows disappear via super().delete().
        if self.is_polymorphic:
            _unwire_polymorphic_reverse_descriptors(self)

        with schema_conn.schema_editor() as schema_editor:
            # Pending deferred FK checks (e.g. from a row deletion on the branching
            # revert path) would block any ALTER TABLE or DROP TABLE below.
            flush_deferred_constraints(
                schema_editor,
                [
                    model._meta.db_table,
                    *([self.through_table_name] if self.type == CustomFieldTypeChoices.TYPE_MULTIOBJECT else []),
                ],
                _object_fk_columns(model, self.name, self.type, self.is_polymorphic),
            )
            if self.type == CustomObjectFieldTypeChoices.TYPE_COORDINATES:
                # Drop both backing columns (latitude/longitude).
                for column_name, model_field in field_type.get_model_field(self).items():
                    bind_for_ddl(model_field, model, column_name)
                    schema_editor.remove_field(model, model_field)
            elif self.is_polymorphic:
                if self.type == CustomFieldTypeChoices.TYPE_OBJECT:
                    field_type.remove_polymorphic_object_columns(self, model, schema_editor)
                elif self.type == CustomFieldTypeChoices.TYPE_MULTIOBJECT:
                    with suppress(LookupError):
                        _dropped_through_model = model._meta.apps.get_model(APP_LABEL, self.through_model_name)
                    field_type.drop_polymorphic_m2m_table(self, model, schema_editor)
            else:
                # _schema_remove_field drops the through table (for MULTIOBJECT) but
                # leaves the real through model in apps.all_models; capture it so the
                # deregistration below removes it (issue #535).
                if self.type == CustomFieldTypeChoices.TYPE_MULTIOBJECT:
                    with suppress(LookupError):
                        _dropped_through_model = model._meta.apps.get_model(APP_LABEL, self.through_model_name)
                _schema_remove_field(self, model, schema_editor, schema_conn=schema_conn)
                if self.type == CustomObjectFieldTypeChoices.TYPE_URL:
                    # Drop the title column alongside the primary URL column.
                    title_name = field_type.title_field_name(self)
                    title_field = field_type.get_model_field(self)[title_name]
                    bind_for_ddl(title_field, model, title_name)
                    schema_editor.remove_field(model, title_field)

        # Deregister the dropped through model (both polymorphic and plain MULTIOBJECT)
        # so the cascade-delete collector no longer queries the now-missing table.
        if _dropped_through_model is not None:
            if schema_conn is connection:
                CustomObjectType._unregister_model_names([_dropped_through_model.__name__])
            else:
                # In a branch the captured through is normally main's, whose table
                # is untouched, so it stays; the removal above built a fresh through
                # that Django auto-registered over it, so put main's back.  Only a
                # through built for this branch goes.
                through_name = _dropped_through_model.__name__.lower()
                branch_id = CustomObjectType._active_branch_id()
                with CustomObjectType._global_lock:
                    registry = apps.all_models[APP_LABEL]
                    if getattr(_dropped_through_model, '_context_branch_id', None) == branch_id:
                        registry.pop(through_name, None)
                    else:
                        registry[through_name] = _dropped_through_model
                apps.clear_cache()

        # Other workers may still have the through model registered, whether or not
        # this one had; they evict it once the delete is committed (see stale_models).
        if self.type == CustomFieldTypeChoices.TYPE_MULTIOBJECT and schema_conn is connection:
            from netbox_custom_objects.stale_models import signal_through_model_removed

            _signal_args = (self.custom_object_type_id, self.through_model_name)
            transaction.on_commit(lambda: signal_through_model_removed(*_signal_args))

        # Clear the model cache for this CustomObjectType when a field is deleted
        self.custom_object_type.clear_model_cache(self.custom_object_type.id)

        # snapshot() first so change logging records a correct pre-state.
        self.custom_object_type.snapshot()
        self.custom_object_type.save(update_fields=['cache_timestamp'])

        super().delete(*args, **kwargs)

        # Regenerate so the apps registry no longer holds a class with the
        # removed column — squash revert may SELECT via the model class between
        # field-undo and CO-undo, and a stale class would emit ProgrammingError.
        updated_model = self.custom_object_type.get_model()

        heal_unmasked_fields(self.custom_object_type, updated_model, schema_conn)

        if self.search_weight > 0:
            _cot_id = self.custom_object_type_id
            transaction.on_commit(lambda: ReindexCustomObjectTypeJob.enqueue(cot_id=_cot_id))


# Field types a constraint may include. Multi-object and multi-select values aren't
# columns on the type's table, and JSON or coordinates values have no useful equality.
CONSTRAINT_FIELD_TYPES = {
    CustomFieldTypeChoices.TYPE_TEXT,
    CustomFieldTypeChoices.TYPE_LONGTEXT,
    CustomFieldTypeChoices.TYPE_INTEGER,
    CustomFieldTypeChoices.TYPE_DECIMAL,
    CustomFieldTypeChoices.TYPE_BOOLEAN,
    CustomFieldTypeChoices.TYPE_DATE,
    CustomFieldTypeChoices.TYPE_DATETIME,
    CustomFieldTypeChoices.TYPE_URL,
    CustomFieldTypeChoices.TYPE_SELECT,
    CustomFieldTypeChoices.TYPE_OBJECT,
    CustomObjectFieldTypeChoices.TYPE_COLOR,
    CustomObjectFieldTypeChoices.TYPE_MAC_ADDRESS,
}

# Field types compared case-insensitively when a constraint is case-insensitive.
CASE_INSENSITIVE_FIELD_TYPES = {
    CustomFieldTypeChoices.TYPE_TEXT,
    CustomFieldTypeChoices.TYPE_LONGTEXT,
    CustomFieldTypeChoices.TYPE_URL,
}


def _constraint_columns(field):
    """Return the model field names a constraint on *field* covers."""
    if field.is_polymorphic:
        return [f'{field.name}_content_type', f'{field.name}_object_id']
    return [field.name]


# Field types that store a blank value as either NULL or '', depending on how it was saved.
_BLANK_STRING_FIELD_TYPES = {
    CustomFieldTypeChoices.TYPE_TEXT,
    CustomFieldTypeChoices.TYPE_LONGTEXT,
    CustomFieldTypeChoices.TYPE_URL,
    CustomFieldTypeChoices.TYPE_SELECT,
    CustomObjectFieldTypeChoices.TYPE_COLOR,
}


# Field types the greater/less-than lookups can compare.
_ORDERED_FIELD_TYPES = {
    CustomFieldTypeChoices.TYPE_INTEGER,
    CustomFieldTypeChoices.TYPE_DECIMAL,
    CustomFieldTypeChoices.TYPE_DATE,
    CustomFieldTypeChoices.TYPE_DATETIME,
}

# A predicate can compare two fields only if their values are of the same kind.
_FIELD_VALUE_KINDS = {
    CustomFieldTypeChoices.TYPE_TEXT: 'text',
    CustomFieldTypeChoices.TYPE_LONGTEXT: 'text',
    CustomFieldTypeChoices.TYPE_URL: 'text',
    CustomFieldTypeChoices.TYPE_SELECT: 'text',
    CustomFieldTypeChoices.TYPE_INTEGER: 'number',
    CustomFieldTypeChoices.TYPE_DECIMAL: 'number',
    CustomFieldTypeChoices.TYPE_DATE: 'date',
    CustomFieldTypeChoices.TYPE_DATETIME: 'datetime',
    CustomFieldTypeChoices.TYPE_BOOLEAN: 'boolean',
    CustomObjectFieldTypeChoices.TYPE_COLOR: 'color',
    CustomObjectFieldTypeChoices.TYPE_MAC_ADDRESS: 'mac_address',
}

_COMPARISON_LOOKUPS = {
    ConstraintLookupChoices.GT,
    ConstraintLookupChoices.GTE,
    ConstraintLookupChoices.LT,
    ConstraintLookupChoices.LTE,
}


def normalize_predicate_value(field, lookup, value):
    """
    Return a constraint predicate's literal value with MAC addresses written the way
    the field shows them; raises ValidationError for an invalid address.
    """
    if field.type != CustomObjectFieldTypeChoices.TYPE_MAC_ADDRESS:
        return value
    if lookup == ConstraintLookupChoices.IN:
        return [str(MACAddressField().to_python(v)) for v in value]
    return str(MACAddressField().to_python(value))


def _condition_column(field):
    """Return the model field name a constraint condition on *field* tests."""
    if field.is_polymorphic:
        return f'{field.name}_object_id'
    return field.name


def _empty_q(field):
    """Match objects that leave *field* empty."""
    column = _condition_column(field)
    q = Q(**{f'{column}__isnull': True})
    if field.type in _BLANK_STRING_FIELD_TYPES:
        q |= Q(**{column: ''})
    return q


def _predicate_q(predicate, fields_by_schema_id, empty_passes=False):
    """
    Build the Q for one predicate; raises KeyError if a field is missing.

    The Q is never NULL: a comparison with an empty value is false, or true if
    *empty_passes* (as in a check constraint's rule). "Does not equal" always
    matches empty values.
    """
    field = fields_by_schema_id[predicate['field']]
    column = _condition_column(field)
    lookup, value = predicate['lookup'], predicate.get('value')
    if lookup == ConstraintLookupChoices.ISNULL:
        return _empty_q(field) if value else ~_empty_q(field)
    operands = [field]
    other_sid = predicate_field_ref(value)
    if other_sid is not None:
        other = fields_by_schema_id[other_sid]
        operands.append(other)
        value = F(_condition_column(other))
    set_q = Q()
    empty = Q()
    for operand in operands:
        set_q &= ~_empty_q(operand)
        empty |= _empty_q(operand)
    if lookup == ConstraintLookupChoices.NOT_EQUAL:
        return (~Q(**{column: value}) & set_q) | empty
    q = Q(**{f'{column}__{lookup}': value}) & set_q
    return q | empty if empty_passes else q


def _drop_db_constraint(schema_editor, model, name):
    """Drop the constraint or unique index *name* from *model*'s table, if present."""
    conn = schema_editor.connection
    with conn.cursor() as cursor:
        existing = conn.introspection.get_constraints(cursor, model._meta.db_table)
    if name not in existing:
        return
    if existing[name]['index']:
        # Expression constraints are created as unique indexes.
        schema_editor.execute(schema_editor._delete_index_sql(model, name))
    else:
        template = schema_editor.sql_delete_check if existing[name]['check'] else schema_editor.sql_delete_unique
        schema_editor.execute(schema_editor._delete_constraint_sql(template, model, name))


class CustomObjectTypeConstraint(ChangeLoggedModel):
    """
    A constraint across one or more fields of a Custom Object Type, enforced by the database.
    """

    custom_object_type = models.ForeignKey(CustomObjectType, on_delete=models.CASCADE, related_name='constraints')
    name = models.CharField(
        verbose_name=_('name'),
        max_length=50,
        help_text=_('Internal constraint name, e.g. "unique_serial_per_vendor"'),
        validators=(
            RegexValidator(
                regex=r'^[a-z0-9]+(_[a-z0-9]+)*$',
                message=_(
                    'Only lowercase alphanumeric characters and underscores are allowed. '
                    'Names may not start or end with an underscore, and double underscores are not permitted.'
                ),
            ),
        ),
    )
    type = models.CharField(
        verbose_name=_('type'),
        max_length=50,
        choices=ConstraintTypeChoices,
        default=ConstraintTypeChoices.UNIQUE,
    )
    # Fields are referenced by schema_id, which survives renames and is available
    # before save() (unlike an M2M), where the database constraint is created.
    field_schema_ids = ArrayField(
        base_field=models.PositiveIntegerField(),
        verbose_name=_('fields'),
        blank=True,
        default=list,
        help_text=_('Schema IDs of the fields a unique constraint covers, in order'),
    )
    case_insensitive = models.BooleanField(
        verbose_name=_('case-insensitive'),
        default=False,
        help_text=_('Compare text and URL fields without regard to case'),
    )
    nulls_distinct = models.BooleanField(
        verbose_name=_('empty values are distinct'),
        default=True,
        help_text=_(
            'Objects that leave any of these fields empty never conflict. Disable to treat empty values as equal.'
        ),
    )
    # A list of {"field": <schema_id>, "lookup": <ConstraintLookupChoices>, "value": ...}
    # predicates; when set, the constraint applies only to objects matching all of them.
    condition = models.JSONField(
        verbose_name=_('condition'),
        blank=True,
        default=list,
        help_text=_('Apply the constraint only to objects that match all of these conditions'),
    )
    # Predicates in the same form as the condition, which every object (matching the
    # condition, if any) must satisfy. Not named "check", which would hide Model.check().
    rule = models.JSONField(
        verbose_name=_('rule'),
        blank=True,
        default=list,
        help_text=_('For a check constraint: what every object must satisfy'),
    )
    error_message = models.CharField(
        verbose_name=_('error message'),
        max_length=200,
        blank=True,
        help_text=_('For a check constraint: the error shown when an object breaks the rule'),
    )
    description = models.CharField(verbose_name=_('description'), max_length=200, blank=True)

    class Meta:
        ordering = ['custom_object_type', 'name']
        verbose_name = _('custom object type constraint')
        verbose_name_plural = _('custom object type constraints')
        constraints = (
            models.UniqueConstraint(
                fields=('custom_object_type', 'name'),
                name='%(app_label)s_%(class)s_unique_name',
            ),
        )

    def __str__(self):
        return self.name

    def get_absolute_url(self):
        return reverse(
            'plugins:netbox_custom_objects:customobjecttype_constraints',
            args=[self.custom_object_type_id],
        )

    @property
    def docs_url(self):
        return f'{settings.STATIC_URL}docs/models/{APP_LABEL}/customobjecttypeconstraint/'

    @staticmethod
    def get_db_name(cot_id, name, constraint_type=ConstraintTypeChoices.UNIQUE):
        suffix = 'check' if constraint_type == ConstraintTypeChoices.CHECK else 'uniq'
        return _safe_pg_identifier(f'custom_objects_{cot_id}_{name}_{suffix}')

    @property
    def db_name(self):
        return self.get_db_name(self.custom_object_type_id, self.name, self.type)

    def get_fields(self):
        """Return the constrained fields in order, omitting any that no longer exist."""
        if not self.custom_object_type_id or not self.field_schema_ids:
            return []
        # Filtered in Python so a prefetch of custom_object_type__fields serves lists.
        by_schema_id = {f.schema_id: f for f in self.custom_object_type.fields.all()}
        return [by_schema_id[sid] for sid in self.field_schema_ids if sid in by_schema_id]

    def _fields_by_schema_id(self):
        """All of the type's fields, which a constraint can cover or test, keyed by schema ID."""
        return {f.schema_id: f for f in self.custom_object_type.fields.all()}

    def get_condition_display(self):
        """Describe the condition in words, e.g. "Parent is empty and Status does not equal retired (or is empty)"."""
        return self._predicates_display(self.condition)

    def get_rule_display(self):
        """Describe the rule in words, e.g. "End date is greater than Start date"."""
        return self._predicates_display(self.rule)

    def _predicates_display(self, predicates):
        if not predicates:
            return ''
        by_schema_id = self._fields_by_schema_id()
        parts = []
        for predicate in predicates:
            field = by_schema_id.get(predicate.get('field'))
            lookup, value = predicate.get('lookup'), predicate.get('value')
            name = str(field) if field else '?'
            other_sid = predicate_field_ref(value)
            if other_sid is not None:
                value = by_schema_id.get(other_sid, '?')
            if lookup == ConstraintLookupChoices.ISNULL:
                text = _('is empty') if value else _('is not empty')
            elif lookup == ConstraintLookupChoices.IN:
                text = _('is one of {values}').format(values=', '.join(map(str, value or ())))
            elif lookup == ConstraintLookupChoices.NOT_EQUAL:
                text = _('does not equal {value} (or is empty)').format(value=value)
            else:
                text = f'{str(dict(ConstraintLookupChoices).get(lookup, lookup)).lower()} {value}'
            parts.append(f'{name} {text}')
        return str(_(' and ')).join(parts)

    def _condition_q(self, fields_by_schema_id):
        """Build the Q for the condition; raises KeyError if a field is missing."""
        q = Q()
        for predicate in self.condition:
            q &= _predicate_q(predicate, fields_by_schema_id)
        return q

    def _rule_q(self, fields_by_schema_id):
        """Build the Q for the rule, in which empty values pass; raises KeyError if a field is missing."""
        q = Q()
        for predicate in self.rule:
            q &= _predicate_q(predicate, fields_by_schema_id, empty_passes=True)
        return q

    def to_model_constraint(self, fields_by_schema_id, verbose_name=None):
        """
        Build the Django constraint for the generated model, or None if a field is missing.
        """
        try:
            members = [fields_by_schema_id[sid] for sid in self.field_schema_ids]
            condition = self._condition_q(fields_by_schema_id) if self.condition else None
            rule = self._rule_q(fields_by_schema_id) if self.type == ConstraintTypeChoices.CHECK else None
        except KeyError:
            return None
        if rule is not None:
            return models.CheckConstraint(
                # A rule that applies only under a condition: "if condition then rule".
                condition=rule if condition is None else ~condition | rule,
                name=self.db_name,
                violation_error_message=self.error_message or self.get_default_error_message(),
            )
        kwargs = {
            'name': self.db_name,
            'nulls_distinct': None if self.nulls_distinct else False,
        }
        if condition is not None:
            kwargs['condition'] = condition
        if not self.case_insensitive:
            return models.UniqueConstraint(fields=[col for f in members for col in _constraint_columns(f)], **kwargs)
        expressions = [
            Lower(F(col)) if f.type in CASE_INSENSITIVE_FIELD_TYPES else F(col)
            for f in members
            for col in _constraint_columns(f)
        ]
        # Django only names the fields in its message for field-based constraints.
        message = _('{model} with this {fields} already exists.').format(
            model=verbose_name or self.custom_object_type.get_verbose_name(),
            fields=_(' and ').join(str(f) for f in members),
        )
        return models.UniqueConstraint(*expressions, violation_error_message=message, **kwargs)

    def get_default_error_message(self):
        """The error for an object that breaks a check constraint's rule, without a custom message."""
        if self.condition:
            return _('When {condition}, this object must satisfy: {rule}.').format(
                condition=self.get_condition_display(), rule=self.get_rule_display()
            )
        return _('This object must satisfy: {rule}.').format(rule=self.get_rule_display())

    def clean(self):
        super().clean()
        if not self.custom_object_type_id:
            return
        if self.type == ConstraintTypeChoices.CHECK:
            self._clean_check()
        else:
            self._clean_unique()

        # Normalized first, so a sibling's predicates compare equal however they were written.
        self.condition = self._clean_predicates('condition', self.condition)
        self.rule = self._clean_predicates('rule', self.rule)
        siblings = CustomObjectTypeConstraint.objects.filter(custom_object_type_id=self.custom_object_type_id).exclude(
            pk=self.pk
        )
        for sibling in siblings:
            if (
                sibling.type == self.type
                and set(sibling.field_schema_ids) == set(self.field_schema_ids)
                and sibling.case_insensitive == self.case_insensitive
                and sibling.nulls_distinct == self.nulls_distinct
                and sibling.condition == self.condition
                and sibling.rule == self.rule
            ):
                if self.type == ConstraintTypeChoices.CHECK:
                    raise ValidationError({'rule': _('Constraint {name} already has this rule.').format(name=sibling)})
                raise ValidationError(
                    {'field_schema_ids': _('Constraint {name} already covers these fields.').format(name=sibling)}
                )

        if self.type == ConstraintTypeChoices.CHECK and not self.rule:
            raise ValidationError({'rule': _('A check constraint needs a rule.')})
        self._check_existing_objects()

    def _clean_unique(self):
        if not self.field_schema_ids:
            raise ValidationError({'field_schema_ids': _('A unique constraint needs at least one field.')})
        if self.rule:
            raise ValidationError({'rule': _('Only check constraints have a rule.')})
        if self.error_message:
            raise ValidationError({'error_message': _('Only check constraints have a custom error message.')})
        if len(set(self.field_schema_ids)) != len(self.field_schema_ids):
            raise ValidationError({'field_schema_ids': _('A field can be listed only once.')})
        members = self.get_fields()
        if len(members) != len(self.field_schema_ids):
            raise ValidationError({'field_schema_ids': _('Every field must belong to this custom object type.')})
        for field in members:
            if field.type not in CONSTRAINT_FIELD_TYPES:
                raise ValidationError(
                    {
                        'field_schema_ids': _("{field} is a {type} field, which a constraint can't include.").format(
                            field=field, type=field.get_type_display()
                        )
                    }
                )
        if len(members) < 2 and not self.case_insensitive and not self.condition:
            raise ValidationError(
                {
                    'field_schema_ids': _(
                        'A constraint needs at least two fields, a condition, or case-insensitive matching; '
                        'use the field\'s own "must be unique" setting for one field.'
                    )
                }
            )
        if self.case_insensitive and not any(f.type in CASE_INSENSITIVE_FIELD_TYPES for f in members):
            raise ValidationError(
                {'case_insensitive': _('Case-insensitive constraints need at least one text or URL field.')}
            )
        # Without database support (PostgreSQL < 15), Django silently skips the constraint.
        if not self.nulls_distinct and not _get_schema_connection().features.supports_nulls_distinct_unique_constraints:
            raise ValidationError(
                {'nulls_distinct': _('Treating empty values as equal requires PostgreSQL 15 or later.')}
            )

    def _clean_check(self):
        # The rule names the fields it tests.
        if self.field_schema_ids:
            raise ValidationError(
                {'field_schema_ids': _("A check constraint's rule names its fields; don't list any here.")}
            )
        if self.case_insensitive:
            raise ValidationError({'case_insensitive': _('Only unique constraints can be case-insensitive.')})
        if not self.nulls_distinct:
            raise ValidationError({'nulls_distinct': _('Only unique constraints compare empty values.')})

    def _clean_predicates(self, attr, predicates):
        """Validate a condition or rule's structure, fields, lookups and values; return it normalized."""
        if predicates in (None, ''):
            return []
        if not isinstance(predicates, list):
            raise ValidationError({attr: _('Expected a list of predicates.')})
        if not predicates:
            return predicates
        by_schema_id = self._fields_by_schema_id()
        model = self.custom_object_type.get_model()

        def error(message, **kwargs):
            return ValidationError({attr: message.format(**kwargs) if kwargs else message})

        def testable_field(schema_id):
            # A bool is an int, and would match the field with schema ID 1 (or 0).
            if not isinstance(schema_id, int) or isinstance(schema_id, bool):
                raise error(_('A field must be given by its ID.'))
            field = by_schema_id.get(schema_id)
            if field is None:
                raise error(_('Every field must belong to this custom object type.'))
            if field.type not in CONSTRAINT_FIELD_TYPES:
                raise error(
                    _("{field} is a {type} field, which can't be tested."), field=field, type=field.get_type_display()
                )
            return field

        for predicate in predicates:
            if (
                not isinstance(predicate, dict)
                or not {'field', 'lookup'} <= predicate.keys()
                or (predicate.keys() - {'field', 'lookup', 'value'})
            ):
                raise error(_('Each predicate needs a field and a lookup, and may have only a value besides.'))
            field = testable_field(predicate['field'])
            lookup, value = predicate['lookup'], predicate.get('value')
            if lookup not in ConstraintLookupChoices.values():
                raise error(_('Unknown lookup {lookup!r}.'), lookup=lookup)
            if lookup == ConstraintLookupChoices.ISNULL:
                if not isinstance(value, bool):
                    raise error(_('An "is empty" test needs true or false.'))
                continue
            # Object IDs differ between installations, so only emptiness is portable.
            if field.type == CustomFieldTypeChoices.TYPE_OBJECT:
                raise error(_("{field} can only be tested for whether it's empty."), field=field)
            if lookup in _COMPARISON_LOOKUPS and field.type not in _ORDERED_FIELD_TYPES:
                raise error(
                    _("{field} is a {type} field, which can't be compared as greater or less."),
                    field=field,
                    type=field.get_type_display(),
                )
            other_sid = predicate_field_ref(value)
            if other_sid is not None:
                if lookup == ConstraintLookupChoices.IN:
                    raise error(_('{field}: "is one of" needs a list of values, not a field.'), field=field)
                other = testable_field(other_sid)
                if other == field or _FIELD_VALUE_KINDS.get(other.type) != _FIELD_VALUE_KINDS.get(field.type):
                    raise error(_("{field} can't be compared with {other}."), field=field, other=other)
                continue
            if lookup == ConstraintLookupChoices.IN:
                if not isinstance(value, list) or not value:
                    raise error(_('An "is one of" test needs a list of values.'))
                values = value
            else:
                values = [value]
            for v in values:
                self._clean_predicate_value(attr, model, field, v)
            predicate['value'] = normalize_predicate_value(field, lookup, value)
        return predicates

    @staticmethod
    def _clean_predicate_value(attr, model, field, value):
        if value is None or value == '' or isinstance(value, (dict, list)):
            raise ValidationError(
                {
                    attr: _("{field}: compare to a single value or another field, or test whether it's empty.").format(
                        field=field
                    )
                }
            )
        try:
            model._meta.get_field(field.name).to_python(value)
            if field.type == CustomObjectFieldTypeChoices.TYPE_COLOR:
                ColorValidator(value)
        except ValidationError as exc:
            raise ValidationError({attr: _('{field}: {error}').format(field=field, error=' '.join(exc.messages))})
        if (
            field.type == CustomFieldTypeChoices.TYPE_SELECT
            and field.choice_set
            and (value not in field.choice_set.values)
        ):
            raise ValidationError(
                {attr: _("{field}: {value!r} isn't one of its choices.").format(field=field, value=value)}
            )

    def _check_existing_objects(self):
        """Raise ValidationError if existing objects already violate this constraint."""
        if self.pk and not self._definition_changed():
            return
        model = self.custom_object_type.get_model()
        constraint = self.to_model_constraint(self._fields_by_schema_id())
        if constraint is None:
            # A field was deleted after the fields were validated.
            raise ValidationError(_('A field this constraint uses no longer exists.'))
        # Route through the branch's connection so the probe runs in the active schema.
        probe_conn = _get_schema_connection()
        with deferred_constraints_flushed(probe_conn, [model._meta.db_table]):
            try:
                with transaction.atomic(using=probe_conn.alias), probe_conn.schema_editor() as schema_editor:
                    _drop_db_constraint(schema_editor, model, constraint.name)
                    schema_editor.add_constraint(model, constraint)
                    raise UniquenessConstraintTestError()
            except UniquenessConstraintTestError:
                pass
            except IntegrityError:
                if self.type == ConstraintTypeChoices.CHECK:
                    message = _('Existing {model} objects already break this rule.')
                else:
                    message = _('Existing {model} objects already have duplicate values for these fields.')
                raise ValidationError(message.format(model=self.custom_object_type.get_verbose_name()))

    def _definition_changed(self):
        # Compared against the stored row rather than a from_db() snapshot so that
        # branch merges and reverts (which deserialize without from_db) are covered.
        stored = (
            CustomObjectTypeConstraint.objects.filter(pk=self.pk)
            .values('name', 'type', 'field_schema_ids', 'case_insensitive', 'nulls_distinct', 'condition', 'rule')
            .first()
        )
        return stored != {
            'name': self.name,
            'type': self.type,
            'field_schema_ids': self.field_schema_ids,
            'case_insensitive': self.case_insensitive,
            'nulls_distinct': self.nulls_distinct,
            'condition': self.condition,
            'rule': self.rule,
        }

    @classmethod
    def deserialize_object(cls, data, pk=None):
        """Branching merge/revert hook; replays through the real ``save()`` so the DDL runs."""
        inner = _deserialize_object(cls, data, pk=pk)

        class _SchemaAwareDeserialized:
            def __init__(self, deserialized):
                self.object = deserialized.object

            def save(self, using=None, **kwargs):
                self.object.save()

        return _SchemaAwareDeserialized(inner)

    def save(self, *args, **kwargs):
        _check_schema_change_allowed(CustomObjectTypeConstraint)
        schema_conn = _get_schema_connection()
        previous = None
        if not self._state.adding:
            previous = (
                CustomObjectTypeConstraint.objects.using(schema_conn.alias)
                .filter(pk=self.pk)
                .values_list('name', 'type')
                .first()
            )

        model = self.custom_object_type.get_model()
        constraint = self.to_model_constraint(self._fields_by_schema_id())

        with transaction.atomic(using=schema_conn.alias):
            with schema_conn.schema_editor() as schema_editor:
                flush_deferred_constraints(schema_editor, [model._meta.db_table])
                if previous and previous != (self.name, self.type):
                    _drop_db_constraint(schema_editor, model, self.get_db_name(self.custom_object_type_id, *previous))
                # Drop and re-create, so a replayed save (branch merge) is idempotent.
                _drop_db_constraint(schema_editor, model, self.db_name)
                if constraint is not None:
                    schema_editor.add_constraint(model, constraint)

            self.custom_object_type.clear_model_cache(self.custom_object_type_id)
            # snapshot() first so change logging records a correct pre-state.
            self.custom_object_type.snapshot()
            self.custom_object_type.save(update_fields=['cache_timestamp'])
            super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        _check_schema_change_allowed(CustomObjectTypeConstraint)
        schema_conn = _get_schema_connection()
        model = self.custom_object_type.get_model()
        with transaction.atomic(using=schema_conn.alias):
            with schema_conn.schema_editor() as schema_editor:
                flush_deferred_constraints(schema_editor, [model._meta.db_table])
                _drop_db_constraint(schema_editor, model, self.db_name)
            self.custom_object_type.clear_model_cache(self.custom_object_type_id)
            self.custom_object_type.snapshot()
            self.custom_object_type.save(update_fields=['cache_timestamp'])
            return super().delete(*args, **kwargs)


class CustomObjectObjectTypeManager(ObjectTypeManager):
    def public(self):
        """
        Return ObjectTypes for public models plus all custom object models (excluding through tables).

        NetBox marks models as public via the ObjectType.public boolean field (set when the
        ObjectType row is created from model_is_public()).  Dynamic custom object models are
        included unconditionally by app_label so they appear in object-type pickers even before
        their ObjectType rows have been lazily created.
        """
        return (
            self.get_queryset()
            .filter(Q(public=True) | Q(app_label=APP_LABEL))
            .exclude(app_label=APP_LABEL, model__startswith='through')
        )


class CustomObjectObjectType(ObjectType):
    """
    Wrap Django's native ContentType model to use our custom manager.
    """

    objects = CustomObjectObjectTypeManager()

    class Meta:
        proxy = True


# ---------------------------------------------------------------------------
# Helpers for wiring/unwiring polymorphic reverse descriptors on target models
# ---------------------------------------------------------------------------


def _make_reverse_descriptor(field_instance):
    """Return the appropriate reverse descriptor for *field_instance*, or None."""
    kwargs = {
        'cot_pk': field_instance.custom_object_type_id,
        'field_pk': field_instance.pk,
        'related_name': field_instance.related_name,
    }
    if field_instance.type == CustomFieldTypeChoices.TYPE_OBJECT:
        return PolymorphicObjectReverseDescriptor(field_name=field_instance.name, **kwargs)
    if field_instance.type == CustomFieldTypeChoices.TYPE_MULTIOBJECT:
        return PolymorphicMultiObjectReverseDescriptor(through_model_name=field_instance.through_model_name, **kwargs)
    return None


def _wire_polymorphic_reverse_descriptors(field_instance, object_types=None):
    """Attach reverse descriptors on target model classes for a polymorphic field.

    For each content type in *object_types* (default: ``field_instance.related_object_types``),
    inject a descriptor on the target model class so that ``target_instance.<related_name>``
    returns the CO instances that point at it.  Called from
    ``CustomObjectType._after_model_generation`` for every polymorphic field that
    has a non-empty ``related_name``, and when types are added to a live field.

    A descriptor another field placed is replaced only if that field no longer
    exposes it, which this process may not have been told.  Which descriptor is on
    the class matters little: each looks up the name's current owner when used (see
    ``_PolymorphicReverseDescriptor``).

    Target classes are shared by every branch, so only main wires them; a branch's
    field changes reach them when the branch merges (#766).
    """
    if CustomObjectType._active_branch_id() is not None:
        return
    if not field_instance.related_name:
        return
    descriptor = _make_reverse_descriptor(field_instance)
    if descriptor is None:
        return
    related_name = field_instance.related_name
    ots = object_types if object_types is not None else field_instance.related_object_types.all()
    for ot in ots:
        target_cls = ot.model_class()
        if target_cls is None:
            continue
        existing = getattr(target_cls, related_name, None)
        if existing is not None:
            if not isinstance(existing, _PolymorphicReverseDescriptor):
                logger.warning(
                    'Skipping reverse descriptor "%s" on %s: a non-CO attribute already exists '
                    'with that name. Change the related_name to avoid this conflict.',
                    related_name,
                    target_cls.__name__,
                )
                continue
            # Query outside the lock, which every get_model() waits on.
            if existing.field_pk != field_instance.pk and existing.is_live(target_cls):
                logger.warning(
                    'Skipping reverse descriptor "%s" on %s: already owned by a different CO '
                    'field. Change the related_name to avoid this conflict.',
                    related_name,
                    target_cls.__name__,
                )
                continue
        # Target classes are shared by every thread; replace only what was checked.
        with CustomObjectType._global_lock:
            if getattr(target_cls, related_name, None) is existing:
                setattr(target_cls, related_name, descriptor)


def _unwire_polymorphic_reverse_descriptors(field_instance, object_types=None, related_name=None):
    """Remove reverse descriptors that were injected by ``_wire_polymorphic_reverse_descriptors``.

    *object_types* is an optional iterable of ObjectType instances to unwire from; when
    omitted all of ``field_instance.related_object_types`` are used.  *related_name*
    overrides the attribute name to remove, allowing callers to clean up a stale name
    (e.g. after a rename).  Called from ``CustomObjectTypeField.delete()`` (before the
    M2M rows are removed), from the ``m2m_changed`` signal handler when types are removed
    from a live field, and from ``save()`` when ``related_name`` is renamed.

    The descriptors are removed once the change commits, so a rollback keeps them.
    Until then they look up the name's owner themselves, so within the transaction
    they already behave as removed.  Only the descriptors on the classes now are
    removed: one placed again later in the transaction (the type added back, the name
    renamed back, or another field taking it over) stays.

    Main-only, like wiring: main still has the field until a branch's change merges.
    """
    if CustomObjectType._active_branch_id() is not None:
        return
    name = related_name if related_name is not None else field_instance.related_name
    if not name:
        return
    ots = object_types if object_types is not None else field_instance.related_object_types.all()
    placed = []
    for ot in ots:
        target_cls = ot.model_class()
        if target_cls is None:
            continue
        attr = target_cls.__dict__.get(name)
        if isinstance(attr, _PolymorphicReverseDescriptor) and attr.field_pk == field_instance.pk:
            placed.append((target_cls, attr))

    def remove():
        with CustomObjectType._global_lock:
            for target_cls, attr in placed:
                if target_cls.__dict__.get(name) is attr:
                    delattr(target_cls, name)

    if placed:
        transaction.on_commit(remove)


# Signal handlers to clear model cache when definitions change


@receiver(post_save, sender=CustomObjectType)
def clear_cache_on_custom_object_type_save(sender, instance, **kwargs):
    """
    Clear the model cache when a CustomObjectType is saved.
    """
    CustomObjectType.clear_model_cache(instance.id)


@receiver(m2m_changed, sender=CustomObjectTypeField.related_object_types.through)
def check_polymorphic_recursion(sender, instance, action, pk_set, **kwargs):
    """
    Prevent circular references in polymorphic field allowed-type lists.

    clean() cannot check this because related_object_types is a M2M that is set
    after the instance is saved.  m2m_changed fires on pre_add, which lets us abort
    the operation before any rows are written.
    """
    if action != 'pre_add' or not pk_set:
        return

    own_object_type_id = instance.custom_object_type.object_type_id

    for ot_pk in pk_set:
        if ot_pk == own_object_type_id:
            # Self-reference is permitted (same pattern as non-polymorphic check).
            continue
        try:
            related_cot = CustomObjectType.objects.get(object_type_id=ot_pk)
        except CustomObjectType.DoesNotExist:
            continue  # Native NetBox type — no COT dependency chain to traverse.
        visited = {instance.custom_object_type_id}
        if instance._has_circular_reference(related_cot, visited):
            raise ValidationError(
                _(
                    'Circular reference detected: one of the selected object types would '
                    'create a circular dependency between custom object types.'
                )
            )


@receiver(m2m_changed, sender=CustomObjectTypeField.related_object_types.through)
def clear_cache_on_related_object_types_change(sender, instance, action, reverse, pk_set, **kwargs):
    """Clear the cached model when a polymorphic field's allowed types change.

    The model is built from them, and they're set after the field is saved, so the
    cache_timestamp bump in save() can come before a model is cached with the old set.
    Other workers see the bump once the change commits.
    """
    if action not in ('post_add', 'post_remove', 'post_clear'):
        return
    if not reverse:
        CustomObjectType.clear_model_cache(instance.custom_object_type_id)
    elif pk_set:
        for cot_id in set(
            CustomObjectTypeField.objects.filter(pk__in=pk_set).values_list('custom_object_type_id', flat=True)
        ):
            CustomObjectType.clear_model_cache(cot_id)


@receiver(m2m_changed, sender=CustomObjectTypeField.related_object_types.through)
def sync_polymorphic_reverse_descriptors(sender, instance, action, pk_set, **kwargs):
    """Wire or unwire reverse descriptors when a polymorphic field's allowed types change.

    Complements _wire_polymorphic_reverse_descriptors() in _after_model_generation: that
    path handles initial wiring at model-generation time; this handler keeps descriptors
    current when types are added or removed from a live field without a full regeneration.
    """
    if not instance.is_polymorphic or not instance.related_name:
        return

    if action == 'post_add' and pk_set:
        _wire_polymorphic_reverse_descriptors(instance, object_types=ObjectType.objects.filter(pk__in=pk_set))

    elif action == 'pre_remove' and pk_set:
        _unwire_polymorphic_reverse_descriptors(instance, object_types=ObjectType.objects.filter(pk__in=pk_set))

    elif action == 'pre_clear':
        # pk_set is None for pre_clear; query current set before it disappears.
        _unwire_polymorphic_reverse_descriptors(instance)


@receiver(post_save, sender=CustomObjectTypeField)
def clear_cache_on_field_save(sender, instance, **kwargs):
    """
    Clear the model cache when a CustomObjectTypeField is saved.
    This ensures the parent CustomObjectType's model is regenerated.
    """
    if instance.custom_object_type_id:
        CustomObjectType.clear_model_cache(instance.custom_object_type_id)
    # Clear caches for non-polymorphic fields pointing to this custom object type
    for pointing_field in CustomObjectTypeField.objects.filter(
        related_object_type=instance.custom_object_type.object_type
    ):
        CustomObjectType.clear_model_cache(pointing_field.custom_object_type_id)
    # Clear caches for polymorphic fields that include this custom object type
    for pointing_field in CustomObjectTypeField.objects.filter(
        is_polymorphic=True,
        related_object_types=instance.custom_object_type.object_type,
    ):
        CustomObjectType.clear_model_cache(pointing_field.custom_object_type_id)

    # When a TYPE_OBJECT field is saved, the FK's on_delete behavior is contributed as
    # a reverse relation to the related model's _meta.related_objects. If the related
    # model is a custom object type, bump its cache_timestamp so that all workers
    # regenerate its model and pick up the correct on_delete behavior. Without this,
    # a worker with a stale cached related model will still see the old on_delete value
    # and may bypass a PROTECT or RESTRICT constraint via Django's pre-delete SET NULL.
    if instance.type == CustomFieldTypeChoices.TYPE_OBJECT and instance.related_object_type_id:
        try:
            related_cot = CustomObjectType.objects.get(object_type_id=instance.related_object_type_id)
            CustomObjectType.clear_model_cache(related_cot.id)
            related_cot.snapshot()
            related_cot.save(update_fields=['cache_timestamp'])
        except CustomObjectType.DoesNotExist:
            pass


@receiver(pre_delete, sender=CustomObjectTypeField)
def clear_cache_on_field_delete(sender, instance, **kwargs):
    """
    Clear the model cache when a CustomObjectTypeField is deleted.
    This is in addition to the manual clear in the delete() method.
    """
    if instance.custom_object_type_id:
        CustomObjectType.clear_model_cache(instance.custom_object_type_id)


def _skips_polymorphic_on_delete(model):
    """True for models whose deletion never involves a polymorphic field's on_delete_behavior."""
    import netbox_custom_objects

    return (
        model._meta.auto_created
        # NetBox marks its internal models (e.g. CablePath) _netbox_private; core's change
        # logging skips them too.  They're never a polymorphic field's target.
        or getattr(model, '_netbox_private', False)
        or netbox_custom_objects._is_migrating.get()
    )


def _polymorphic_object_fields(object_type_ids):
    """
    The polymorphic Object fields that may point at objects of each type in *object_type_ids*,
    as {object type ID: [field, ...]}, in one query.  Every requested type has an entry.
    """
    fields = {object_type_id: [] for object_type_id in object_type_ids}
    links = CustomObjectTypeField.related_object_types.through.objects.filter(
        objecttype_id__in=fields,
        customobjecttypefield__type=CustomFieldTypeChoices.TYPE_OBJECT,
        customobjecttypefield__is_polymorphic=True,
    ).select_related('customobjecttypefield__custom_object_type')
    for link in links:
        fields[link.objecttype_id].append(link.customobjecttypefield)
    return fields


def _polymorphic_referrers(field, object_type, pks):
    """The custom objects whose polymorphic *field* points at an object of *object_type* in *pks*."""
    return field.custom_object_type.get_model().objects.filter(
        **{
            f'{field.name}_content_type': object_type.pk,
            f'{field.name}_object_id__in': pks,
        }
    )


# The polymorphic Object fields that may point at each type being deleted by the deletion in
# progress, from polymorphic_on_delete(), so apply_polymorphic_on_delete() needn't query per object.
_polymorphic_fields_by_type = contextvars.ContextVar('polymorphic_fields_by_type', default=None)


@contextmanager
def polymorphic_on_delete(data):
    """
    Prepare a deletion for its polymorphic Object fields' on_delete_behavior.  *data* maps each
    model to the objects being deleted, as Collector.data does.

    Looks up, in one query, the polymorphic fields that may point at any of the types being
    deleted.  Then raises ProtectedError if one whose behaviour is protect points at an object
    being deleted; custom objects that are themselves being deleted don't count.  Otherwise
    makes the fields available to apply_polymorphic_on_delete() for the rest of the deletion.

    The deletion collector enters this before it sends any signal or starts its transaction,
    which is where Django refuses a deletion that a real foreign key protects.
    """
    object_types = {
        model: ContentType.objects.get_for_model(model)
        for model, objects in data.items()
        if objects and not _skips_polymorphic_on_delete(model)
    }
    fields_by_type = _polymorphic_object_fields({object_type.pk for object_type in object_types.values()})

    protected = {}
    protected_models = set()
    deleting = None
    for model, object_type in object_types.items():
        for field in fields_by_type[object_type.pk]:
            if field.on_delete_behavior != ObjectFieldOnDeleteChoices.PROTECT:
                continue
            referrers = list(_polymorphic_referrers(field, object_type, [obj.pk for obj in data[model]]))
            if not referrers:
                continue
            if deleting is None:
                deleting = {(type(obj)._meta.label_lower, obj.pk) for objs in data.values() for obj in objs}
            referrers = [obj for obj in referrers if (type(obj)._meta.label_lower, obj.pk) not in deleting]
            if referrers:
                protected.setdefault(field, []).extend(referrers)
                protected_models.add(model.__name__)
    if protected:
        raise ProtectedError(
            _(
                "Cannot delete some instances of model '{model}' because they are referenced "
                'through protected fields: {fields}.'
            ).format(
                model=', '.join(sorted(protected_models)),
                fields=', '.join(
                    f"'{field.custom_object_type.get_verbose_name()}.{field.name}'" for field in protected
                ),
            ),
            {obj for objects in protected.values() for obj in objects},
        )

    token = _polymorphic_fields_by_type.set(fields_by_type)
    try:
        yield
    finally:
        _polymorphic_fields_by_type.reset(token)


# Objects whose deletion apply_polymorphic_on_delete() is already handling further up the
# stack, as (content type, pk).  A cascade that leads back to one of them leaves it alone.
_polymorphic_deletions = contextvars.ContextVar('polymorphic_deletions', default=frozenset())


@receiver(pre_delete)
def apply_polymorphic_on_delete(sender, instance, **kwargs):
    """
    Apply the cascade and set null on_delete_behavior of the polymorphic Object fields that point
    at the object being deleted.  A generic foreign key has no database FK, so this does in Python
    what the database does for a non-polymorphic Object field: delete the referencing custom
    objects, or clear their reference.  Protect is checked earlier, by polymorphic_on_delete().
    """
    if instance.pk is None or _skips_polymorphic_on_delete(sender):
        return
    object_type = ContentType.objects.get_for_model(sender)
    fields_by_type = _polymorphic_fields_by_type.get()
    if fields_by_type is None or object_type.pk not in fields_by_type:
        # Not deleted through a collector that polymorphic_on_delete() prepared.
        fields_by_type = _polymorphic_object_fields([object_type.pk])
    fields = [
        field
        for field in fields_by_type[object_type.pk]
        if field.on_delete_behavior != ObjectFieldOnDeleteChoices.PROTECT
    ]
    if not fields:
        return

    in_progress = _polymorphic_deletions.get() | {(object_type, instance.pk)}
    # Objects whose pre_delete has already run in this request: core's handler records them.
    # Clearing their reference now would log an update after their deletion.
    deleted = getattr(_signals_received, 'pre_delete', set())
    token = _polymorphic_deletions.set(in_progress)
    try:
        for field in fields:
            model_type = ContentType.objects.get_for_model(field.custom_object_type.get_model())
            for obj in _polymorphic_referrers(field, object_type, [instance.pk]):
                if (model_type, obj.pk) in in_progress or (model_type, obj.pk) in deleted:
                    continue
                if field.on_delete_behavior == ObjectFieldOnDeleteChoices.CASCADE:
                    obj.delete()
                else:
                    # As core does for a nullable foreign key: snapshot, clear and save,
                    # so the change is logged.
                    obj.snapshot()
                    setattr(obj, field.name, None)
                    obj.save()
    finally:
        _polymorphic_deletions.reset(token)


def check_removed_choices(choice_set):
    """
    Reject removal of choices that are still used by custom objects.
    """
    original = {value for value, _label in choice_set._original_extra_choices or ()}
    current = {value for value, _label in choice_set.extra_choices or ()}
    if choice_set.base_choices:
        current.update(value for value, _label in CHOICE_SETS.get(choice_set.base_choices))
    if choice_set.pk is None or not (removed := original - current):
        return

    fields = CustomObjectTypeField.objects.filter(choice_set=choice_set).select_related('custom_object_type')
    for field in fields:
        model = field.custom_object_type.get_model()
        for choice in sorted(removed):
            if field.type == CustomFieldTypeChoices.TYPE_MULTISELECT:
                lookup = {f'{field.name}__contains': [choice]}
            else:
                lookup = {field.name: choice}
            if model.objects.filter(**lookup).exists():
                raise ValidationError(
                    _('Cannot remove choice {choice} as there are {model} objects which reference it.').format(
                        choice=choice, model=field.custom_object_type.get_verbose_name()
                    )
                )


@receiver(post_save, sender=CustomFieldChoiceSet)
def clear_cache_on_choice_set_save(sender, instance, **kwargs):
    """
    Select/multiselect fields bake their choice set's values into the generated
    model field's `choices=` at model-generation time, so editing a choice set
    must invalidate every COT model that references it. Bump cache_timestamp
    (not just clear_model_cache) so every worker regenerates on its next
    get_model() call, not just this process.
    """
    cot_ids = (
        CustomObjectTypeField.objects.filter(choice_set=instance)
        .values_list('custom_object_type_id', flat=True)
        .distinct()
    )
    for cot in CustomObjectType.objects.filter(id__in=cot_ids):
        # Choice sets aren't branched, so the edit reaches the models of every context, not just the active one.
        CustomObjectType.clear_model_cache(cot.id, all_branches=True)
        cot.snapshot()
        cot.save(update_fields=['cache_timestamp'])
    if CustomObjectType._active_branch_id() is not None:
        # The save above bumps the branch's copies only, and the branch can't see a type main gained after it was
        # created; main's workers need the bump too, without a change record.
        main_cot_ids = (
            CustomObjectTypeField.objects.using(DEFAULT_DB_ALIAS)
            .filter(choice_set_id=instance.pk)
            .values('custom_object_type_id')
        )
        CustomObjectType.objects.using(DEFAULT_DB_ALIAS).filter(id__in=main_cot_ids).update(
            cache_timestamp=timezone.now()
        )


def __getattr__(name):
    """
    Resolve generated model names to the current class for the active branch.

    This also supports jobs pickled by name before the type ID reducer was added.
    """
    cot_id = extract_cot_id_from_model_name(name.lower())
    if cot_id is not None and name == CustomObjectType.get_table_model_name(cot_id):
        try:
            return CustomObjectType.objects.get(pk=int(cot_id)).get_model()
        except CustomObjectType.DoesNotExist:
            pass
        except (ProgrammingError, OperationalError):
            # Unapplied migrations, or a real database failure: keep the traceback.
            logger.warning('Could not resolve %s.%s', __name__, name, exc_info=True)
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')
