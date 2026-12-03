"""netbox-branching integration hooks.

Registered from ``__init__.ready()`` only when netbox-branching is installed.
"""

import inspect
import logging
import weakref
from contextvars import ContextVar
from functools import partial

from django.apps import apps
from django.db import DEFAULT_DB_ALIAS, connection, connections, transaction
from django.db.models.signals import pre_delete
from django.db.utils import OperationalError, ProgrammingError

logger = logging.getLogger(__name__)

# The branch whose merge or revert this process is running, if any; see applying_branch().
_applying_branch = ContextVar('netbox_custom_objects_applying_branch', default=None)


def mark_applying_branch(sender, branch, **kwargs):
    """netbox-branching's ``pre_merge`` and ``pre_revert`` receiver; see applying_branch()."""
    _applying_branch.set(branch)


def unmark_applying_branch(sender, **kwargs):
    """Clear the branch context after a merge or revert."""
    _applying_branch.set(None)


# The branch this process is syncing, if any; see syncing_active_branch().
_syncing_branch = ContextVar('netbox_custom_objects_syncing_branch', default=None)


# Each type's first class for the branch being synced, by type id; see forward_sync_cascade().
_sync_classes = ContextVar('netbox_custom_objects_sync_classes', default=None)


# The branch's SYNCING status, once read, while the transaction that read it lasts; see
# syncing_active_branch().
_sync_confirmed = ContextVar('netbox_custom_objects_sync_confirmed', default=None)


def mark_syncing_branch(sender, branch, **kwargs):
    """netbox-branching's ``pre_sync`` receiver; see syncing_active_branch()."""
    _syncing_branch.set(branch.pk)
    _sync_classes.set({})
    _sync_confirmed.set(None)


def unmark_syncing_branch(sender, **kwargs):
    """Clear the branch context after a sync."""
    _syncing_branch.set(None)
    _sync_classes.set(None)
    _sync_confirmed.set(None)


def remember_sync_class(model):
    """Note *model*, a type's class for the branch being synced, if it's the type's first."""
    classes = _sync_classes.get()
    if classes is not None:
        classes.setdefault(model.custom_object_type_id, model)


def _cascade_capture_receivers():
    """netbox-branching's receivers that log the branch's own objects a replayed deletion
    cascades to; connected only while a sync applies a deletion."""
    receivers = []
    for entry in pre_delete.receivers:
        uid, receiver = entry[0][0], entry[1]
        if isinstance(uid, str) and uid.startswith('_capture_cascade_'):
            if isinstance(receiver, weakref.ReferenceType):
                receiver = receiver()
            if receiver is not None:
                receivers.append(receiver)
    return receivers


def forward_sync_cascade(sender, instance, using, **kwargs):
    """
    ``pre_delete`` receiver: pass a deletion through a type's rebuilt class during a sync on to
    netbox-branching's cascade logging, as a deletion through the type's first class.

    During a sync, a type resolves to its class for the branch, which is rebuilt when the sync
    replays a change to the type's fields.  netbox-branching logs the branch's own objects a
    replayed deletion cascades to only if their class is one it looked up when the sync
    started, so it would miss those deleted through the rebuilt class.
    """
    classes = _sync_classes.get()
    if not classes:
        return
    first = classes.get(getattr(sender, 'custom_object_type_id', None))
    if first is None or first is sender:
        return
    for receiver in _cascade_capture_receivers():
        try:
            params = inspect.signature(receiver).parameters
            primary_model = params['_primary_model'].default
            primary_pk = params['_primary_pk'].default
        except (KeyError, TypeError, ValueError):
            continue
        # The object the replayed change deletes isn't a cascade.
        if (
            isinstance(primary_model, type)
            and primary_model._meta.label == sender._meta.label
            and instance.pk == primary_pk
        ):
            continue
        receiver(sender=first, instance=instance, using=using, **kwargs)


def syncing_active_branch():
    """Whether the active branch is being synced, i.e. main's changes are being replayed in it.

    A sync replays main's changes in the branch through each type's class for the branch,
    whose table lacks the columns of fields main added after the change.  netbox-branching
    skips ``post_sync`` when there's nothing to sync, on a dry run and when the sync fails, so
    the branch's status, which it restores then, says whether the mark still holds.
    """
    branch_id = _syncing_branch.get()
    if branch_id is None:
        return False

    from netbox_branching.choices import BranchStatusChoices
    from netbox_branching.models import Branch

    from .models import CustomObjectType

    if branch_id != CustomObjectType._active_branch_id():
        return False
    if _sync_still_confirmed(branch_id):
        return True
    if not Branch.objects.filter(pk=branch_id, status=BranchStatusChoices.SYNCING).exists():
        return False
    _confirm_sync(branch_id)
    return True


def _confirm_sync(branch_id):
    """Remember that *branch_id* is syncing, for as long as the transaction that read it lasts.

    netbox-branching replays a sync's changes in a transaction on main's database, and restores
    the branch's status when the sync ends without committing.  Django drops an ``on_commit``
    hook when its transaction rolls back, so a hook still pending means the sync is still on.
    """
    conn = connections[DEFAULT_DB_ALIAS]
    if not conn.in_atomic_block:
        return

    def committed():
        pass

    transaction.on_commit(committed, using=DEFAULT_DB_ALIAS)
    _sync_confirmed.set((branch_id, conn, committed))


def _sync_still_confirmed(branch_id):
    """Whether _confirm_sync() noted *branch_id* in a transaction that hasn't ended."""
    confirmed = _sync_confirmed.get()
    if confirmed is None or confirmed[0] != branch_id:
        return False
    _branch_id, conn, committed = confirmed
    return conn.in_atomic_block and any(hook is committed for _sids, hook, *_rest in conn.run_on_commit)


def applying_branch():
    """The branch whose merge or revert this process is running, or None."""
    branch = _applying_branch.get()
    if branch is None:
        return None

    from netbox_branching.choices import BranchStatusChoices
    from netbox_branching.models import Branch

    # Failed operations skip the post signals, so ignore stale branch contexts.
    if not Branch.objects.filter(
        pk=branch.pk, status__in=(BranchStatusChoices.MERGING, BranchStatusChoices.REVERTING)
    ).exists():
        return None
    return branch


def supports_branching_resolver(model):
    """Mark CustomObject M2M through models as branchable.

    Through models are plain ``models.Model`` subclasses (no ChangeLoggingMixin),
    so the default heuristic would route their queries to main even inside a
    branch — and the FK to the parent CO would resolve against main's rows.
    Returning ``True`` pulls them into the branch connection routing.
    """
    meta = getattr(model, '_meta', None)
    if meta is None or meta.app_label != 'netbox_custom_objects':
        return None
    name = meta.model_name or ''
    if name.startswith('through_custom_objects_'):
        return True
    return None


def objectchange_field_migrator(model, data):
    """Rewrite stale field-name keys in *data* for CustomObject models.

    Delegates to ``CustomObject.resolve_field_aliases`` (shared with
    ``deserialize_object``).  Returns ``None`` for non-CO models so other
    plugins' migrators can run.
    """
    meta = getattr(model, '_meta', None)
    if meta is None or meta.app_label != 'netbox_custom_objects':
        return None
    resolve = getattr(model, 'resolve_field_aliases', None)
    if resolve is None:
        return None
    return resolve(data)


def _collect_co_refs(model_class, data, model_label=None, skip_keys=()):
    """Return ``(app.model, pk)`` refs from CO-specific shapes in *data*.

    Covers:
      * Local M2M target lists (squash's default ``_get_fk_references`` only
        walks FK / GFK fields, so M2M targets — including self-referential
        ones — are invisible to it).
      * Every ``CustomObjectTypeField`` on the CO's model.  A CO INSERT needs
        the field's column (scalar) or through table (M2M) to exist first;
        without these edges squash may apply the CO CREATE before the field
        CREATEs.  Pulled from the model class's ``_field_objects`` plus the
        polymorphic ``POLY_M2M_SIDECAR_KEY`` (which carries field PKs in the
        ObjectChange payload even when ``_field_objects`` isn't available).

    ``model_label`` — the ``"{app_label}.{model_name}"`` key from
    ``CollapsedChange.key``.  Provided when ``model_class`` is ``None``
    (dynamic CO models that aren't yet registered in ``apps.all_models``
    during the squash dep-graph phase).  Used as the ref label for the
    self-referential M2M fallback (see below).

    ``skip_keys`` — keys of *data* the fallback leaves alone: those of fields
    created in the same squash, whose targets ``_created_field_refs`` resolves.
    """
    from .constants import APP_LABEL
    from .models import POLY_M2M_SIDECAR_KEY

    refs = set()
    if not data:
        return refs

    # Primary pass: walk M2M fields declared on the model class.
    m2m_field_names = set()
    meta = getattr(model_class, '_meta', None)
    for field in getattr(meta, 'local_many_to_many', ()):
        m2m_field_names.add(field.name)
        values = data.get(field.name)
        if not values:
            continue
        rel_meta = field.related_model._meta
        label = f'{rel_meta.app_label}.{rel_meta.model_name}'
        for pk in values:
            if isinstance(pk, int):
                refs.add((label, pk))

    # Fallback for dynamically-generated CO models whose class isn't yet
    # registered in apps.all_models at dep-graph time (model_class is None).
    # The only CO field type that stores a plain list of integers in
    # postchange_data is a direct (non-polymorphic) M2M.  When such a field
    # is self-referential the refs point to the same model label, so we can
    # add the dep edge without knowing the concrete model class.
    # Cross-COT M2M would produce a wrong label, but those refs won't appear
    # in creates_map for the source model and are silently ignored.
    if model_label and model_label.startswith(f'{APP_LABEL}.'):
        for key, value in data.items():
            if key in (POLY_M2M_SIDECAR_KEY, 'tags') or key in m2m_field_names or key in skip_keys:
                continue
            if isinstance(value, list) and value and all(isinstance(v, int) for v in value):
                for pk in value:
                    refs.add((model_label, pk))

    field_label = f'{APP_LABEL}.customobjecttypefield'
    for fo in (getattr(model_class, '_field_objects', None) or {}).values():
        cotf = fo.get('field') if isinstance(fo, dict) else None
        if cotf is not None and getattr(cotf, 'pk', None) is not None:
            refs.add((field_label, cotf.pk))

    entries = data.get(POLY_M2M_SIDECAR_KEY) or ()
    for entry in entries:
        if isinstance(entry, dict) and entry.get('pk') is not None:
            refs.add((field_label, entry['pk']))

    return refs


def _constraint_field_refs(data, fields_by_schema_id):
    """Return the field refs a constraint's *data* covers or tests, for fields changed in the same squash.

    Constraints reference fields by ``schema_id`` (an integer list that the generic
    walker would misread as self-references), so map them to field keys explicitly.
    """
    if not data:
        return set()
    cot_id = data.get('custom_object_type')
    schema_ids = list(data.get('field_schema_ids') or ())
    for predicate in [*(data.get('condition') or ()), *(data.get('rule') or ())]:
        if isinstance(predicate, dict):
            schema_ids.append(predicate.get('field'))
            value = predicate.get('value')
            if isinstance(value, dict):
                schema_ids.append(value.get('field'))
    return {fields_by_schema_id[(cot_id, sid)] for sid in schema_ids if (cot_id, sid) in fields_by_schema_id}


def _co_type_id(model_label):
    """The Custom Object Type id of the model *model_label* names, or None."""
    from .utilities import extract_cot_id_from_model_name

    if not model_label:
        return None
    cot_id = extract_cot_id_from_model_name(model_label.split('.', 1)[-1])
    return None if cot_id is None else int(cot_id)


def _object_type_label(object_type_id, labels_in_squash):
    """The ``app.model`` label of ObjectType *object_type_id*, or None if it can't be found.

    The ObjectType of a type created in the same squash exists only in the branch,
    so *labels_in_squash* maps those first.
    """
    if object_type_id in labels_in_squash:
        return labels_in_squash[object_type_id]
    from core.models import ObjectType

    try:
        object_type = ObjectType.objects.get_for_id(object_type_id)
    except ObjectType.DoesNotExist:
        return None
    return f'{object_type.app_label}.{object_type.model}'


def _created_field_keys(data, model_label, created_fields_by_column):
    """The keys of an object's *data* that belong to fields created in the same squash."""
    cot_id = _co_type_id(model_label)
    if not data or cot_id is None:
        return set()
    return {key for key in data if (cot_id, key) in created_fields_by_column}


def _created_field_refs(data, model_label, created_fields_by_column, created_field_targets):
    """Return the refs of fields created in the same squash that an object's *data* writes.

    The object's model class predates those fields, so a walk over its fields can't find them.
    The targets a Multi-object field among them lists are included, under the field's
    related type, as ``_collect_co_refs`` can't tell what they are.
    """
    cot_id = _co_type_id(model_label)
    refs = set()
    for key in _created_field_keys(data, model_label, created_fields_by_column):
        field_key = created_fields_by_column[(cot_id, key)]
        refs.add(field_key)
        target_label = created_field_targets.get(field_key)
        value = data[key]
        if target_label and isinstance(value, list):
            refs.update((target_label, pk) for pk in value if isinstance(pk, int))
    return refs


def add_custom_object_dependencies(sender, collapsed_changes, **kwargs):
    """Extend squash's dependency graph with CO-specific edges.

    Walks every collapsed change for a CO model and mirrors squash's four
    edge-direction rules (UPDATE→DELETE, UPDATE→CREATE, CREATE→CREATE,
    DELETE→DELETE) using ``_collect_co_refs`` instead of the FK/GFK walker.
    An object's CREATE or UPDATE also follows the CREATE of each field added in
    the same squash that its data sets (``_created_field_refs``).  A field renamed
    later in the branch matches too, as the rename rewrites the branch's change
    records to the new name.

    The signal's ``operation`` kwarg ('merge' or 'revert') is intentionally
    ignored: these edges express physical "must exist before" relationships,
    and revert reverses the topological order so the same edges produce the
    correct undo sequence.
    """
    from .constants import APP_LABEL

    field_label = f'{APP_LABEL}.customobjecttypefield'
    constraint_label = f'{APP_LABEL}.customobjecttypeconstraint'
    type_label = f'{APP_LABEL}.customobjecttype'

    deletes_map = {}
    updates_map = {}
    creates_map = {}
    fields_by_schema_id = {}
    for key, cc in collapsed_changes.items():
        if isinstance(key, tuple) and key[0] == field_label:
            data = cc.postchange_data or cc.prechange_data or {}
            if data.get('schema_id') is not None:
                fields_by_schema_id[(data.get('custom_object_type'), data['schema_id'])] = key
        action = cc.final_action.value if cc.final_action else None
        if action == 'create':
            creates_map[key] = cc
        elif action == 'update':
            updates_map[key] = cc
        elif action == 'delete':
            deletes_map[key] = cc

    from extras.choices import CustomFieldTypeChoices

    from .models import CustomObjectType, _occupied_columns

    # The models of types created in the squash, by the ObjectType each was given in the branch.
    labels_in_squash = {}
    for key, cc in creates_map.items():
        if isinstance(key, tuple) and key[0] == type_label:
            object_type_id = (cc.postchange_data or {}).get('object_type')
            if object_type_id is not None:
                model_name = CustomObjectType.get_table_model_name(key[1]).lower()
                labels_in_squash[object_type_id] = f'{APP_LABEL}.{model_name}'

    created_fields_by_column = {}
    created_field_targets = {}
    for key, cc in creates_map.items():
        if not (isinstance(key, tuple) and key[0] == field_label):
            continue
        data = cc.postchange_data or {}
        if data.get('custom_object_type') is None or not data.get('name'):
            continue
        for column in _occupied_columns(data['name'], data.get('type')):
            created_fields_by_column[(data['custom_object_type'], column)] = key
        if (
            data.get('type') == CustomFieldTypeChoices.TYPE_MULTIOBJECT
            and not data.get('is_polymorphic')
            and data.get('related_object_type') is not None
        ):
            created_field_targets[key] = _object_type_label(data['related_object_type'], labels_in_squash)

    for cc in collapsed_changes.values():
        meta = getattr(cc.model_class, '_meta', None)
        # Detect CO models even when model_class is None (dynamically-generated
        # CO models aren't registered in apps.all_models until their COT CREATE
        # is applied, so ContentType.model_class() returns None during the
        # squash dep-graph phase — the meta is None guard would silently skip
        # them).  Fall back to inspecting cc.key[0] which is always set.
        model_label = cc.key[0] if isinstance(cc.key, tuple) else None
        is_co_model = (meta is not None and meta.app_label == APP_LABEL) or (
            meta is None and model_label is not None and model_label.startswith(f'{APP_LABEL}.')
        )
        if not is_co_model:
            continue
        action = cc.final_action.value if cc.final_action else None

        if model_label == constraint_label:

            def collect_refs(data):
                return _constraint_field_refs(data, fields_by_schema_id)
        else:

            def collect_refs(data, model_class=cc.model_class, model_label=model_label):
                skip_keys = _created_field_keys(data, model_label, created_fields_by_column)
                return _collect_co_refs(model_class, data, model_label=model_label, skip_keys=skip_keys)

        if action == 'update':
            for ref in collect_refs(cc.prechange_data):
                if ref in deletes_map:
                    deletes_map[ref].depends_on.add(cc.key)
                    cc.depended_by.add(ref)
            post_refs = collect_refs(cc.postchange_data) | _created_field_refs(
                cc.postchange_data, model_label, created_fields_by_column, created_field_targets
            )
            for ref in post_refs:
                if ref in creates_map:
                    cc.depends_on.add(ref)
                    creates_map[ref].depended_by.add(cc.key)
        elif action == 'create':
            post_refs = collect_refs(cc.postchange_data) | _created_field_refs(
                cc.postchange_data, model_label, created_fields_by_column, created_field_targets
            )
            for ref in post_refs:
                if ref != cc.key and ref in creates_map:
                    cc.depends_on.add(ref)
                    creates_map[ref].depended_by.add(cc.key)
        elif action == 'delete':
            for ref in collect_refs(cc.prechange_data):
                if ref != cc.key and ref in deletes_map:
                    deletes_map[ref].depends_on.add(cc.key)
                    cc.depended_by.add(ref)


def merging_branch_model(cot_id):
    """The model of Custom Object Type *cot_id* in the branch this process is merging, or None.

    netbox-branching's squash merge looks up the model of every changed object before it
    applies any change, so before the branch's new types exist in main.
    """
    # Not applying_branch(): the branch must be merging, not reverting.
    branch = _applying_branch.get()
    if branch is None:
        return None

    from netbox_branching.choices import BranchStatusChoices
    from netbox_branching.models import Branch
    from netbox_branching.utilities import activate_branch

    from netbox_custom_objects.models import CustomObjectType

    try:
        if not Branch.objects.filter(pk=branch.pk, status=BranchStatusChoices.MERGING).exists():
            return None
        with activate_branch(branch):
            cot = CustomObjectType.objects.filter(pk=cot_id).first()
            return cot.get_model() if cot is not None else None
    except (ProgrammingError, OperationalError):
        return None


def _unmerged_type_ids(cot_ids):
    """Those of *cot_ids* that are neither in main nor in any branch."""
    from netbox_branching.models import Branch

    from netbox.plugins import get_plugin_config
    from netbox_custom_objects.models import CustomObjectType

    remaining = set(cot_ids)
    quote = connection.ops.quote_name
    schemas = [get_plugin_config('netbox_branching', 'main_schema')]
    schemas += [branch.schema_name for branch in Branch.objects.all()]
    with connection.cursor() as cursor:
        for schema in schemas:
            if not remaining:
                break
            table = f'{quote(schema)}.{quote(CustomObjectType._meta.db_table)}'
            cursor.execute('SELECT to_regclass(%s)', [table])
            if cursor.fetchone()[0] is None:
                continue
            cursor.execute(f'SELECT id FROM {table} WHERE id = ANY(%s)', [list(remaining)])
            remaining -= {row[0] for row in cursor.fetchall()}
    return remaining


def remove_unmerged_object_types(sender, instance, **kwargs):
    """``post_delete`` receiver for netbox-branching's ``Branch``: remove the object types
    of Custom Object Types that exist neither in main nor in any remaining branch.

    A type's object type is created in main even when the type is created in a branch, and
    is left behind when the branch is deleted without being merged.  The deleted branch's
    ChangeDiffs, which protect it, are gone by now.  This is clean-up, so a failure is
    logged rather than failing the branch's deletion.
    """
    from django.contrib.contenttypes.models import ContentType
    from django.db import transaction
    from django.db.models import ProtectedError
    from netbox_branching.utilities import deactivate_branch

    from core.models import ObjectType
    from netbox.context import current_request
    from netbox_custom_objects.constants import APP_LABEL
    from netbox_custom_objects.models import CustomObjectType
    from netbox_custom_objects.stale_models import signal_custom_object_type_deleted
    from netbox_custom_objects.utilities import extract_cot_id_from_model_name

    # Another branch may be active, e.g. when this one is deleted from a request made in it.
    with deactivate_branch():
        try:
            with transaction.atomic():
                candidates = {}
                for object_type in ObjectType.objects.filter(app_label=APP_LABEL):
                    cot_id = extract_cot_id_from_model_name(object_type.model)
                    if cot_id is not None:
                        candidates[int(cot_id)] = object_type
                orphan_ids = _unmerged_type_ids(candidates)
        except Exception:
            logger.exception('Could not look for object types left behind by deleting branch %s', instance)
            return

        for cot_id in sorted(orphan_ids):
            object_type = candidates[cot_id]
            # Before the delete: a registered model's content type foreign keys (a polymorphic
            # field's, which are SET_NULL) would have the cascade update its table, which main
            # doesn't have.
            model = apps.all_models.get(APP_LABEL, {}).get(object_type.model)
            if model is not None:
                CustomObjectType.unregister_model(model)
            CustomObjectType.clear_model_cache(cot_id, all_branches=True)
            # As in CustomObjectType.delete(): keep core's pre_delete handler out of it.
            request_token = current_request.set(None)
            try:
                with transaction.atomic():
                    object_type.delete()
            except ProtectedError:
                logger.warning(
                    'Not removing object type %s of a Custom Object Type that no longer exists: still referenced',
                    object_type,
                )
                continue
            except Exception:
                logger.exception(
                    'Could not remove object type %s of a Custom Object Type that no longer exists', object_type
                )
                continue
            finally:
                current_request.reset(request_token)
            # Other worker processes may have this model registered too.
            transaction.on_commit(partial(signal_custom_object_type_deleted, cot_id))
    ContentType.objects.clear_cache()
