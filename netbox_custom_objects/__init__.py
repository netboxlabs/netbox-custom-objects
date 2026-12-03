__author__ = 'NetBox Labs'
__email__ = 'support@netboxlabs.com'
__version__ = '1.0.0'

import contextvars
import logging
import sys
import warnings
from functools import wraps

from django.db import connection, transaction
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.recorder import MigrationRecorder
from django.db.models.signals import post_delete, post_migrate, pre_delete, pre_migrate
from django.db.utils import OperationalError, ProgrammingError

from netbox.plugins import PluginConfig

from .branching import merging_branch_model, remember_sync_class, syncing_active_branch
from .constants import APP_LABEL as APP_LABEL
from .utilities import (
    extract_cot_id_from_model_name,
    install_clear_cache_suppressor,
    install_collector_patch,
    is_branching_enabled,
)

logger = logging.getLogger(__name__)

# Context variable to track if we're currently running migrations
_is_migrating = contextvars.ContextVar('is_migrating', default=False)

# Guards get_models() against re-entrancy (issues #685/#686): generating a COT
# model can trigger Django to rebuild its relation graph, which calls
# apps.get_models() again while we're still mid-generation.
_generating_models = contextvars.ContextVar('generating_models', default=False)

# Cache for migration check to avoid repeated expensive filesystem/database operations
_migrations_checked = None
_checking_migrations = False

# Set to True once ready() has completed and _model_cache is fully populated.
# get_models() checks this flag and skips dynamic model generation until it's True,
# preventing ContentType lookups from firing during other apps' ready() calls (e.g.
# dcim.ready() triggers Device._meta._relation_tree → apps.get_models()).  After
# ready() sets this flag it calls apps.clear_cache(), so the next _relation_tree
# access recomputes with the full set of COT models.
_app_ready = False

# Guards ``super().ready()`` against the duplicate-registration check in
# NetBox's ``register_serializer_resolver`` (triggered by ``serializer_resolver``
# on this PluginConfig).
_super_ready_called = False


def _migration_started(sender, **kwargs):
    """Signal handler for pre_migrate - sets the migration flag."""
    _is_migrating.set(True)


def _migration_finished(sender, **kwargs):
    """Signal handler for post_migrate - clears the migration flag and cache."""
    global _migrations_checked
    _is_migrating.set(False)
    _migrations_checked = None


# Guards the netbox-branching hook setup against duplicate registration if
# ``ready()`` runs more than once (e.g. test isolation paths that reset the
# app registry).  Covers signal connects and the netbox-branching
# ``register_*`` functions, which do not all dedupe internally.
_branching_hooks_registered = False


def _reset_deferred_co_field_data(sender, **kwargs):
    """Module-level receiver so Django's ``Signal.connect`` dedupes it across
    repeat ``ready()`` invocations (a closure would have a fresh id each call).
    """
    from netbox_custom_objects.models import _deferred_co_field_data

    _deferred_co_field_data.set(None)


def _heal_branch_on_migrate(sender, branch, **kwargs):
    """netbox-branching's own ``post_migrate`` receiver.

    Secondary/defense-in-depth path only. The reliable trigger for healing
    *existing* branches is ``heal_all_branches()``, called unconditionally
    from ``_heal_mixin_columns`` below (Django's core ``post_migrate``, fired
    by every ``manage.py migrate`` run) -- a schema change like a new
    multi-column sub-column ships with no actual Django migration file, so
    there's nothing for netbox-branching's ``MigrationExecutor`` to detect as
    "pending" against a branch, and ``Branch.migrate()`` never runs for it.
    This receiver still re-heals the one branch that was just migrated,
    covering a *future* plugin release that does ship a real migration
    alongside a schema change.
    """
    try:
        from netbox_custom_objects.mixin_migration import heal_branch

        heal_branch(branch, verbosity=kwargs.get('verbosity', 1))
    except Exception:
        logging.getLogger(__name__).exception(
            'netbox_custom_objects: unexpected error healing branch %s after migrate',
            getattr(branch, 'pk', branch),
        )


def _share_relation_tree(branch_model, main_model):
    """Give *branch_model*, a type's class for a branch, the relations to *main_model*.

    Only main's classes are registered, and Django finds the relations to a class from the
    registered classes, so the branch's class has none: deleting its objects would leave the
    objects pointing at them alone.
    """
    tree = main_model._meta._relation_tree
    if branch_model._meta.__dict__.get('_relation_tree') is not tree:
        branch_model._meta._expire_cache(forward=False)
        branch_model._meta.__dict__['_relation_tree'] = tree


def _register_branching_hooks_once():
    """Register netbox-branching integration hooks at most once per process.

    Wraps the branching-resolver, objectchange-field-migrator, deferred-data
    reset receivers, and squash-dependency-graph receiver.  Connect both pre-
    and post- merge/sync/revert so the deferred-data reset runs even when the
    operation raises (post-signals only fire on success).  ``weak=False`` keeps
    the receivers alive past the end of ``ready()``.
    """
    global _branching_hooks_registered
    if _branching_hooks_registered:
        return

    if not is_branching_enabled():
        return

    # Unguarded: netbox-branching >= 1.0.4 is required (checks.E002), and an
    # older release should fail loudly rather than silently skip every hook.
    from netbox_branching.models import Branch
    from netbox_branching.signals import (
        post_merge,
        post_revert,
        post_sync,
        pre_merge,
        pre_revert,
        pre_sync,
        squash_dependency_graph_built,
    )
    from netbox_branching.signals import (
        post_migrate as branching_post_migrate,
    )
    from netbox_branching.utilities import (
        register_branching_resolver,
        register_objectchange_field_migrator,
    )

    from .branching import (
        add_custom_object_dependencies,
        forward_sync_cascade,
        mark_applying_branch,
        mark_syncing_branch,
        objectchange_field_migrator,
        remove_unmerged_object_types,
        supports_branching_resolver,
        unmark_applying_branch,
        unmark_syncing_branch,
    )

    for sig in (pre_merge, post_merge, pre_sync, post_sync, pre_revert, post_revert):
        sig.connect(_reset_deferred_co_field_data, weak=False)
    for sig in (pre_merge, pre_revert):
        sig.connect(mark_applying_branch, weak=False)
    for sig in (post_merge, post_revert):
        sig.connect(unmark_applying_branch, weak=False)
    pre_sync.connect(mark_syncing_branch, weak=False)
    post_sync.connect(unmark_syncing_branch, weak=False)
    pre_delete.connect(forward_sync_cascade, weak=False)
    branching_post_migrate.connect(_heal_branch_on_migrate, weak=False)
    post_delete.connect(remove_unmerged_object_types, sender=Branch, weak=False)

    register_branching_resolver(supports_branching_resolver)
    register_objectchange_field_migrator(objectchange_field_migrator)
    # Subscribe to the squash dependency-graph signal so CO-specific edges
    # (M2M targets, polymorphic-M2M sidecar) get added before topological ordering.
    squash_dependency_graph_built.connect(add_custom_object_dependencies, weak=False)

    _branching_hooks_registered = True


# Module-level flag so the heal runs at most once per process invocation even
# though post_migrate fires once per installed app.
_heal_ran = False


def _heal_mixin_columns(sender, **kwargs):
    """
    post_migrate signal handler: detect and apply mixin column drift.

    Fires after every 'manage.py migrate' run (once per installed app).  The
    module-level _heal_ran flag ensures the actual work happens only once per
    process so the cost is negligible on normal server starts where no
    migrations run.

    Also heals every live Branch's own schema (heal_all_branches()), not just
    the default connection's.  This can't be delegated to Branch.migrate()'s
    own post_migrate signal (see heal_branch()'s docstring in
    mixin_migration.py for why) -- the main upgrade path is the only reliable
    trigger, so it runs unconditionally here alongside the main-schema heal.

    Skipped during makemigrations and collectstatic (DB may be unavailable or
    in an inconsistent state for our purposes).
    """
    global _heal_ran
    if _heal_ran:
        return

    if any(cmd in sys.argv for cmd in ('makemigrations', 'collectstatic')):
        return

    try:
        from netbox_custom_objects.mixin_migration import heal_all_branches, heal_all_cots

        heal_all_cots(verbosity=kwargs.get('verbosity', 1))
        # No-ops (zero-result) when netbox-branching isn't installed -- see
        # heal_all_branches()'s own apps.is_installed() check.
        heal_all_branches(verbosity=kwargs.get('verbosity', 1))
    except Exception:
        import logging

        logging.getLogger(__name__).exception('upgrade_custom_objects: unexpected error during mixin drift check')
        # Leave _heal_ran False so a subsequent post_migrate firing (or a
        # manual 'manage.py upgrade_custom_objects') gets another attempt.
        return

    # Only mark complete on success so a transient failure can be retried by
    # the next post_migrate firing in this process.
    _heal_ran = True


def _patch_object_selector_view():
    """
    Patch ObjectSelectorView to support dynamically-generated custom object models.

    Core NetBox's ObjectSelectorView._get_form_class() and _get_filterset_class()
    use import_string() to find classes by convention (e.g.
    ``netbox_custom_objects.forms.Table1ModelFilterForm``).  Dynamically generated
    custom object models have no such importable classes, so the import raises an
    ImportError and the HTMX request returns a 500 error.

    This patch intercepts the lookup for models whose app_label is APP_LABEL and
    builds the form/filterset dynamically using the same logic as
    CustomObjectListView.
    """
    from netbox.views.htmx import ObjectSelectorView

    _original_get_form_class = ObjectSelectorView._get_form_class
    _original_get_filterset_class = ObjectSelectorView._get_filterset_class

    def _patched_get_form_class(self, model):
        if model._meta.app_label == APP_LABEL:
            from netbox_custom_objects.dynamic_forms import build_filterset_form_class

            return build_filterset_form_class(model)
        return _original_get_form_class(self, model)

    def _patched_get_filterset_class(self, model):
        if model._meta.app_label == APP_LABEL:
            from netbox_custom_objects.filtersets import get_filterset_class

            return get_filterset_class(model)
        return _original_get_filterset_class(self, model)

    ObjectSelectorView._get_form_class = _patched_get_form_class
    ObjectSelectorView._get_filterset_class = _patched_get_filterset_class


_choice_set_clean_patched = False


def _patch_choice_set_clean():
    """
    Extend CustomFieldChoiceSet.clean() to refuse removing a choice a custom object still uses.

    Core's clean() makes this check only for core custom fields (its ``choices_for``
    relation), so custom object fields need their own check.
    """
    global _choice_set_clean_patched
    if _choice_set_clean_patched:
        return

    from extras.models import CustomFieldChoiceSet
    from netbox_custom_objects import models

    _original_clean = CustomFieldChoiceSet.clean

    def _patched_clean(self):
        _original_clean(self)
        models.check_removed_choices(self)

    CustomFieldChoiceSet.clean = _patched_clean
    _choice_set_clean_patched = True


_graphql_view_patched = False


def _patch_graphql_view():
    """
    Provide a live GraphQL schema while preserving NetBox's view attributes.

    NetBox binds its schema at startup, so dynamically defined custom
    object types require a per-request schema. Preserve authentication
    and CSRF markers when wrapping dispatch().
    """
    global _graphql_view_patched
    if _graphql_view_patched:
        return

    from netbox.graphql.views import NetBoxGraphQLView

    _original_dispatch = NetBoxGraphQLView.dispatch

    @wraps(_original_dispatch)
    def _patched_dispatch(self, request, *args, **kwargs):
        from netbox_custom_objects.graphql.live import get_live_schema

        # netbox-branching has already activated the request's branch (from the
        # X-NetBox-Branch header, ?_branch=, or the active_branch cookie) — the plugin
        # imposes no GraphQL-specific branch policy.  get_live_schema builds the
        # schema for whichever branch is active, so the schema and the data the query
        # returns agree, and core models resolve exactly as they do without the plugin.
        # Core authenticates API tokens inside dispatch(), but the schema depends on the
        # user, so do it first, as core does; core then sees an authenticated request.
        if not request.user.is_authenticated:
            from rest_framework.exceptions import AuthenticationFailed

            from netbox.api.authentication import TokenAuthentication

            try:
                auth_info = TokenAuthentication().authenticate(request)
            except AuthenticationFailed:
                auth_info = None  # core's dispatch repeats the check and returns 403
            if auth_info is not None:
                request.user = auth_info[0]

        try:
            live_schema = get_live_schema(request.user)
            if live_schema is not None:
                self.schema = live_schema
        except Exception:  # fall back to the static schema
            logger.warning('Failed to load live GraphQL schema; using static schema', exc_info=True)
        return _original_dispatch(self, request, *args, **kwargs)

    NetBoxGraphQLView.dispatch = _patched_dispatch
    _graphql_view_patched = True


# Plugin Configuration
class CustomObjectsPluginConfig(PluginConfig):
    name = 'netbox_custom_objects'
    label = 'netbox_custom_objects'
    verbose_name = 'Custom Objects'
    description = 'A plugin to manage custom objects in NetBox'
    version = __version__
    author = __author__
    author_email = __email__
    base_url = 'custom-objects'
    # Remember to update COMPATIBILITY.md when modifying the minimum/maximum supported NetBox versions.
    min_version = '4.5.2'
    max_version = '4.7.99'
    default_settings = {
        # The maximum number of Custom Object Types that may be created
        'max_custom_object_types': 50,
        # Max related objects shown per row in the combined tab's Value column
        # for a multi-object field before the rest are truncated to an ellipsis.
        'max_multiobject_display': 3,
    }
    required_settings = []

    # Set by ready() to a short "ExcType: message" string if registering the
    # combined "Custom Objects" related tab fails; None means no failure.
    # Surfaced as a system check warning (checks.check_related_tabs_registration)
    # so the swallowed exception isn't invisible outside the logs.
    _register_tabs_error = None
    # Registers the custom_objects Jinja filter (jinja_env.filters).
    # COMPAT(netbox<4.7): older NetBox never reads this attribute (see ready()).
    jinja_filters = 'jinja_env.filters'
    # Resolves dynamic CO models (table{n}model) to on-the-fly serializers —
    # they have no importable path at the conventional location.
    serializer_resolver = 'api.serializers.serializer_resolver'
    # Registers the plugin's GraphQL schema contribution with NetBox.  The export
    # is intentionally an empty list: custom object types are created/deleted at
    # runtime, so a query class built once at startup would be immediately stale.
    # The live, per-request schema is served instead by the GraphQL view patch in
    # ``_patch_graphql_view`` (see the graphql/schema.py and graphql/live.py module
    # docstrings).  The path resolves as module ``graphql.schema`` + attribute
    # ``schema`` (NetBox loads resources via ``import_string``, which treats the
    # final component as an attribute).
    graphql_schema = 'graphql.schema.schema'

    @staticmethod
    def _dynamic_model_creation_unsafe():
        """
        True if the DB can't safely be queried to generate a dynamic COT model:
        mid-migration, running makemigrations/migrate/collectstatic, or this
        app's own migrations aren't fully applied. Unlike
        should_skip_dynamic_model_creation() below, deliberately excludes "test" --
        this is the narrower check CustomObjectType.get_model() itself uses (#637).
        """
        global _migrations_checked, _checking_migrations

        # Skip if currently running migrations
        if _is_migrating.get():
            return True

        skip_commands = (
            # Running migrations should skip.
            'makemigrations',
            'migrate',
            # The database isn't accessible during collect static so should skip.
            'collectstatic',
        )

        if any(cmd in sys.argv for cmd in skip_commands):
            return True

        # Below code is to check if the last migration is applied using the migration graph
        # However, migrations can can call into get_models() which can call into this function again
        # so we have checks to prevent recursion
        if _checking_migrations:
            return True

        # Return cached result if available
        if _migrations_checked is not None:
            return _migrations_checked

        _checking_migrations = True

        try:
            loader = MigrationLoader(connection)

            # Get all migrations for our app from the migration graph
            app_migrations = [key[1] for key in loader.graph.nodes if key[0] == APP_LABEL]

            if not app_migrations:
                result = True
            else:
                # Get and check if the last migration is applied
                last_migration = sorted(app_migrations)[-1]
                recorder = MigrationRecorder(connection)
                applied_migrations = recorder.applied_migrations()

                result = (APP_LABEL, last_migration) not in applied_migrations

            # Cache the result
            _migrations_checked = result
            return result

        except (ProgrammingError, OperationalError):
            # The migration infrastructure itself is unavailable (e.g. the
            # django_migrations table doesn't exist on a brand-new install).
            # Treat this as "not ready" — don't cache so the next call retries.
            return True

        finally:
            # Always clear the recursion flag
            _checking_migrations = False

    @staticmethod
    def should_skip_dynamic_model_creation():
        """
        Determine if dynamic model creation should be skipped.

        Returns True if dynamic models should not be created/loaded due to:
        - Currently running migrations
        - Running tests
        - All migrations not yet applied
        - Running collectstatic

        Returns False if it's safe to proceed with dynamic model creation.
        """
        if 'test' in sys.argv:
            return True
        return CustomObjectsPluginConfig._dynamic_model_creation_unsafe()

    def _call_super_ready_once(self):
        """Call ``super().ready()`` synchronously, exactly once.

        The first invocation always delegates to ``super().ready()`` inline
        (never deferred, scheduled, or skipped); only repeat invocations are
        no-ops, because ``register_serializer_resolver`` rejects duplicates.

        This synchronous-on-first-call contract is load-bearing: ``ready()``
        must run ``super().ready()`` — which populates ``registry['views']`` —
        before ``register_tabs()``, since ``urls.py`` snapshots that registry
        when the combined tab is registered. If this wrapper ever deferred the
        super call, tabs would register against an empty view registry and
        ``reverse()`` for CustomObject feature URLs would fail.
        """
        global _super_ready_called
        if _super_ready_called:
            return
        super().ready()
        _super_ready_called = True

        # COMPAT(netbox<4.7): the jinja_filters resource and get_jinja_context() hook
        # don't exist, so super().ready() never calls _load_resource('jinja_filters')
        # and get_jinja_context() is never invoked by RenderTemplateMixin.get_context().
        # Logged at DEBUG rather than INFO: it's an explanation to reach for when
        # troubleshooting why 'custom_objects' isn't resolving, not a startup notice
        # every install should see by default.
        from netbox.registry import registry

        if 'custom_objects' not in registry.get('plugins', {}).get('jinja_filters', {}):
            logger.debug(
                'NetBox Jinja config template hooks (jinja_filters / get_jinja_context) '
                "are not available in this version of NetBox. The 'custom_objects' filter "
                'and context variable will not be active in config templates. Upgrade to '
                'NetBox 4.7+ to enable this feature.'
            )

    def get_jinja_context(self):
        from netbox_custom_objects.jinja_env import CustomObjectsNamespace

        return {'custom_objects': CustomObjectsNamespace()}

    def ready(self):
        # Install the thread-safe apps.clear_cache wrapper before any dynamic
        # model is registered (must happen exactly once, before get_model() runs).
        install_clear_cache_suppressor()

        # Let deletes match custom objects across branch contexts' model classes.
        install_collector_patch()

        # Register Django system checks (import triggers @register).  These
        # enforce the conditional NetBox/netbox-branching version floors that
        # PluginConfig's static min_version/max_version can't express.
        # Run core's pre_delete handler after apply_polymorphic_on_delete(), so what a
        # polymorphic field's on-delete behaviour deletes or clears is logged before the
        # deletion that caused it.  Django logs a real foreign key's dependents first too, and
        # a branch revert relies on it: it restores the referenced object before the
        # custom objects pointing at it.
        from core.signals import handle_deleted_object
        from netbox_custom_objects.api.serializers import get_serializer_class

        from . import checks  # noqa: F401
        from .models import CustomObjectType

        pre_delete.disconnect(handle_deleted_object)
        pre_delete.connect(handle_deleted_object)

        # Connect migration signals to track migration state
        pre_migrate.connect(_migration_started)
        post_migrate.connect(_migration_finished)

        # Heal mixin column drift after every migrate run (issue #391 Phase 2)
        post_migrate.connect(_heal_mixin_columns)

        # Patch ObjectSelectorView to support dynamically-generated custom object models
        _patch_object_selector_view()

        # Validate choice set edits against custom objects, as core does for custom fields
        _patch_choice_set_clean()

        # Patch the GraphQL view so custom object types added/removed at runtime
        # are reflected in the schema without a NetBox restart.
        _patch_graphql_view()

        # Keep the live GraphQL schema's signature cache fresh across workers
        # event-driven, so the per-request hot path reads the cache instead of
        # polling the database.
        from .graphql.live import connect_signature_invalidation

        connect_signature_invalidation()

        # Evict models of Custom Object Types deleted in another worker process.
        from .stale_models import connect_stale_model_eviction

        connect_stale_model_eviction()

        # Register netbox-branching integration hooks (deferred-data reset
        # receivers, branchable resolver, ObjectChange field-name migrator,
        # squash dependency-graph receiver).  Guarded so the plugin still
        # works without netbox-branching, and so repeat ready() invocations
        # don't accumulate duplicate handlers.
        _register_branching_hooks_once()

        # Suppress warnings about database calls during app initialization.
        # Filter by source module rather than message content — message-pattern
        # matching proved unreliable on Python 3.13 (the filter silently failed
        # to suppress the warning in some environments).  Module-based filtering
        # is stable across Python versions: the branching warning always comes
        # from netbox_branching.database and Django's own warning from
        # django.db.backends.utils.
        with warnings.catch_warnings():
            warnings.filterwarnings(
                'ignore',
                category=RuntimeWarning,
                module=r'django\.db\.backends\..*',
            )
            warnings.filterwarnings(
                'ignore',
                category=UserWarning,
                module=r'netbox_branching\..*',
            )

            # Skip database calls if dynamic models can't be created yet
            if self.should_skip_dynamic_model_creation():
                self._call_super_ready_once()
                return

            try:
                with transaction.atomic():
                    qs = list(CustomObjectType.objects.all())

                    # Pass 1: generate all COT models.  Cross-COT LazyForeignKey
                    # fields that point to a not-yet-generated COT are left with an
                    # unresolved string reference (LookupError is caught in
                    # ObjectFieldType.after_model_generation).
                    for obj in qs:
                        obj.get_model()

                    # Pass 2: now that every COT is in the app registry, re-resolve
                    # any LazyForeignKey fields that were deferred in Pass 1 due to
                    # startup ordering (issue #408).
                    from netbox_custom_objects.field_types import LazyForeignKey

                    for obj in qs:
                        model = CustomObjectType.get_cached_model(obj.id)
                        if model is None:
                            continue
                        for field in model._meta.local_fields:
                            if isinstance(field, LazyForeignKey) and isinstance(field.remote_field.model, str):
                                resolve_method = getattr(model, f'_resolve_{field.name}_model', None)
                                if resolve_method:
                                    resolve_method(model)

                    # Register serializers after all FK references are fully resolved.
                    for obj in qs:
                        model = CustomObjectType.get_cached_model(obj.id)
                        if model:
                            get_serializer_class(model)

            except (ProgrammingError, OperationalError):
                # DB schema is incomplete (unapplied migrations). Skip dynamic
                # model registration — it will happen after migrations finish.
                self._call_super_ready_once()
                return

        # Signal that ready() has fully completed.  get_models() checks this flag
        # before attempting dynamic model generation so that early calls triggered
        # by other apps' ready() (e.g. dcim.ready() → Device._meta._relation_tree
        # → apps.get_models()) return only static models rather than crashing on
        # ContentType lookups.  We call apps.clear_cache() so the next
        # _relation_tree access recomputes with the full COT model set.
        global _app_ready
        _app_ready = True
        from django.apps import apps as django_apps

        django_apps.clear_cache()

        # Must precede register_tabs(): super().ready() populates registry['views'],
        # which urls.py snapshots when register_tabs() loads it — registering tabs
        # first would break reverse() for CustomObject feature URLs.
        self._call_super_ready_once()

        # Register the combined "Custom Objects" tab (see related_tabs/__init__.py),
        # once at startup before Django freezes the root URLconf.
        self._register_tabs()

    def _register_tabs(self):
        try:
            from netbox_custom_objects.related_tabs.registry import register_tabs

            # register_tabs() queries ObjectType while apps aren't ready yet; suppress
            # Django's warning about it (and netbox-branching's, when it's loaded after
            # this plugin), as for the model registration above.
            with warnings.catch_warnings():
                warnings.filterwarnings(
                    'ignore',
                    category=RuntimeWarning,
                    module=r'django\.db\.backends\..*',
                )
                warnings.filterwarnings(
                    'ignore',
                    category=UserWarning,
                    module=r'netbox_branching\..*',
                )
                register_tabs()
            self._register_tabs_error = None
        except Exception as exc:
            # Surface the failure both in the logs and via a system check
            # (checks.check_related_tabs_registration) so a missing tab is
            # diagnosable in `manage.py check`, not silently swallowed.
            logger.exception('related_tabs.register_tabs() failed; continuing without tabs')
            self._register_tabs_error = f'{type(exc).__name__}: {exc}'

    def _lacks_current_fields(self, model, cot_id):
        """True if the registered class *model* misses a field that its type now has.

        A field change evicts the type's cached model but leaves the registered class in place, so only an
        evicted model is checked, and only in its own context.
        """
        from .models import CustomObjectType, CustomObjectTypeField

        context_branch_id = getattr(model, '_context_branch_id', None)
        if (
            CustomObjectType.is_model_cached(cot_id, context_branch_id)
            or context_branch_id != CustomObjectType._active_branch_id()
        ):
            return False
        key = (cot_id, context_branch_id)
        # Read before the query, so a cache clear that runs during it makes this answer unusable.
        generation = CustomObjectType._cache_generation
        if (
            CustomObjectType._complete_evicted_models.get(key) == (model, generation)
            or self._dynamic_model_creation_unsafe()
        ):
            return False
        known_field_ids = set(getattr(model, '_field_objects', None) or {})
        try:
            stale = (
                CustomObjectTypeField.objects.filter(custom_object_type_id=cot_id)
                .exclude(pk__in=known_field_ids)
                .exists()
            )
        except (ProgrammingError, OperationalError):
            return False
        if not stale:
            CustomObjectType._complete_evicted_models[key] = (model, generation)
        return stale

    def get_model(self, model_name, require_ready=True):
        self.apps.check_apps_ready()
        try:
            # if the model is already loaded, return it
            model = super().get_model(model_name, require_ready)
        except LookupError:
            pass
        else:
            # The registry is process-wide, so a type's model built for one branch also
            # answers lookups in main and in other branches.  A through model has no type
            # id of its own.
            context_branch_id = getattr(model, '_context_branch_id', None)
            if context_branch_id is not None and isinstance(getattr(model, 'custom_object_type_id', None), int):
                from .models import CustomObjectType

                if context_branch_id != CustomObjectType._active_branch_id():
                    return self._get_context_model(model, model_name)
            elif context_branch_id is None and self._syncing_in_active_branch(model):
                # Main's class can have columns of fields main added after the change the sync
                # replays, which the branch's table doesn't have yet.  A type the branch
                # doesn't have, e.g. one it deleted, keeps main's class.
                try:
                    context_model = self._get_context_model(model, model_name)
                except LookupError:
                    pass
                else:
                    _share_relation_tree(context_model, model)
                    remember_sync_class(context_model)
                    return context_model
            # A dynamic model built inside a transaction that then rolled back no
            # longer matches its table; rebuild it (issue #767).  See
            # CustomObjectType.get_model() and _mark_registered_in_transaction.
            # Guard with _dynamic_model_creation_unsafe() rather than
            # should_skip_dynamic_model_creation(): the latter also skips under the
            # test runner, but this class already exists, so tests must rebuild it
            # too (the same guard CustomObjectType.get_model() uses).
            cot_id = getattr(model, 'custom_object_type_id', None)
            # On a static model with a foreign key to the type, this name holds the key's descriptor, not an id.
            if not isinstance(cot_id, int):
                return model
            from .models import CustomObjectType, _registration_rolled_back

            stale = self._lacks_current_fields(model, cot_id)
            if not stale and (getattr(model, '_registered_in', None) is None or not _registration_rolled_back(model)):
                return model
            if self._dynamic_model_creation_unsafe():
                return model
            try:
                return CustomObjectType.objects.get(pk=cot_id).get_model()
            except (CustomObjectType.DoesNotExist, ProgrammingError, OperationalError):
                return model

        model_name = model_name.lower()

        cot_id_str = extract_cot_id_from_model_name(model_name)
        if cot_id_str is None:
            raise LookupError(f"App '{self.label}' doesn't have a '{model_name}' model.")

        # Guard against querying the DB when migrations haven't run yet
        if self.should_skip_dynamic_model_creation():
            raise LookupError(f"App '{self.label}' doesn't have a '{model_name}' model.")

        from .models import CustomObjectType

        custom_object_type_id = int(cot_id_str)

        try:
            obj = CustomObjectType.objects.get(pk=custom_object_type_id)
            return obj.get_model()
        except CustomObjectType.DoesNotExist:
            if model := merging_branch_model(custom_object_type_id):
                return model
            raise LookupError(f"App '{self.label}' doesn't have a '{model_name}' model.") from None
        except (ProgrammingError, OperationalError):
            # ProgrammingError/OperationalError covers an incomplete DB schema
            # (e.g. unapplied migrations). Treat all three as "model not found"
            # so callers get a predictable LookupError rather than a raw DB
            # error that would abort manage.py migrate.  obj.get_model() is
            # inside the block because it also queries CustomObjectTypeField,
            # which could be missing or have an absent column.
            raise LookupError(f"App '{self.label}' doesn't have a '{model_name}' model.")

    @staticmethod
    def _syncing_in_active_branch(model):
        """Whether *model* is a type's class, and the active branch is being synced."""
        return isinstance(getattr(model, 'custom_object_type_id', None), int) and syncing_active_branch()

    def _get_context_model(self, model, model_name):
        """The active context's class for *model*, which was built for another branch.

        Raises ``LookupError`` if the type isn't in the active context, e.g. one created
        in a branch that hasn't been merged, as a process that never built it would.
        Otherwise netbox-branching would replicate the type's table, which main doesn't
        have, into new branches.  The exception is a type of the branch this process is
        merging; see merging_branch_model().
        """
        from .models import CustomObjectType

        cot_id = model.custom_object_type_id
        context_model = CustomObjectType.get_cached_model(cot_id, CustomObjectType._active_branch_id())
        if context_model is not None:
            return context_model
        if self._dynamic_model_creation_unsafe():
            return model
        try:
            return CustomObjectType.objects.get(pk=cot_id).get_model()
        except CustomObjectType.DoesNotExist:
            pass
        except (ProgrammingError, OperationalError):
            return model
        if merging_model := merging_branch_model(cot_id):
            return merging_model
        raise LookupError(f"App '{self.label}' doesn't have a '{model_name}' model.")

    def get_models(self, include_auto_created=False, include_swapped=False):
        """Return all models for this plugin, including custom object type models."""
        # Get the regular Django models first. Generated models are registered with the
        # app too, so remember them and don't yield them twice below.
        seen = set()
        for model in super().get_models(include_auto_created, include_swapped):
            seen.add(model)
            yield model

        # Re-entrant call (issues #685/#686): generate_model() registers a COT's
        # model synchronously, before get_model() can trigger this recursion, so
        # super().get_models() above already covers everything safely visible
        # here -- fall back to that instead of regenerating.
        if _generating_models.get():
            return

        token = _generating_models.set(True)
        try:
            # Suppress warnings about database calls during model loading.
            # See the corresponding block in ready() for the rationale for using
            # module-based filtering instead of message-content matching.
            with warnings.catch_warnings():
                warnings.filterwarnings(
                    'ignore',
                    category=RuntimeWarning,
                    module=r'django\.db\.backends\..*',
                )
                warnings.filterwarnings(
                    'ignore',
                    category=UserWarning,
                    module=r'netbox_branching\..*',
                )

                # Skip dynamic model generation until ready() has completed.
                # Other apps' ready() calls (e.g. dcim) trigger _relation_tree →
                # apps.get_models() before our ready() runs.  At that point _model_cache
                # is empty, so get_model() would regenerate every COT from scratch —
                # including ContentType DB lookups that may fail.  After our ready()
                # finishes, _app_ready is True and get_model() returns cached models
                # without any ContentType lookups.
                if not _app_ready:
                    return

                # Skip custom object type model loading if dynamic models can't be created yet
                if self.should_skip_dynamic_model_creation():
                    return

                # Add custom object type models
                from .models import CustomObjectType

                try:
                    with transaction.atomic():
                        custom_object_types = CustomObjectType.objects.all()
                        for custom_type in custom_object_types:
                            model = custom_type.get_model()
                            if model:
                                if model not in seen:
                                    yield model

                                # If include_auto_created is True, also yield through models
                                if include_auto_created and hasattr(model, '_through_models'):
                                    for through_model in model._through_models:
                                        if through_model not in seen:
                                            yield through_model
                except (ProgrammingError, OperationalError):
                    # DB schema is incomplete (unapplied migrations). Yield nothing —
                    # dynamic models will be available once migrations have run.
                    return
        finally:
            _generating_models.reset(token)


config = CustomObjectsPluginConfig
