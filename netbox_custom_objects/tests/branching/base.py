"""
Shared helpers for the branching integration tests.

Requires netbox-branching to be installed alongside this plugin.  All tests
are skipped when netbox-branching is absent so the suite remains clean in
environments that don't use branching.

These tests use TransactionTestCase (not TestCase) because branch schemas live
in separate PostgreSQL schemas backed by distinct database connections that
cannot be rolled back inside a single SAVEPOINT-based transaction.
"""

import logging
import os
import time
from unittest import skipUnless

from django.contrib.auth import get_user_model
from django.db import connection, connections
from django.test import TransactionTestCase, tag

from netbox_custom_objects.tests.base import (
    TransactionCleanupMixin,
    _make_request,
    _recreate_contenttypes,
)
from netbox_custom_objects.utilities import is_branching_enabled

# Installed but not in PLUGINS, importing netbox_branching.models raises RuntimeError
# rather than ImportError, so check that it's enabled instead.
HAS_BRANCHING = is_branching_enabled()
if HAS_BRANCHING:
    from netbox_branching.choices import BranchStatusChoices
    from netbox_branching.models import Branch, ChangeDiff


logger = logging.getLogger(__name__)
User = get_user_model()


# When netbox-branching is not installed, use ``object`` as the base so that
# none of the classes below are discovered by Django's test runner as test
# cases.  This avoids any interaction between the (skipped) TransactionTestCase
# machinery and the regular TestCase tests in the plugin's other test modules.
_TestBase = TransactionTestCase if HAS_BRANCHING else object

# Provisioning timeout for branch tests. Override via the
# ``NETBOX_CO_BRANCH_PROVISION_TIMEOUT`` env var (seconds) when CI flakes.
BRANCH_PROVISION_TIMEOUT = float(os.environ.get('NETBOX_CO_BRANCH_PROVISION_TIMEOUT', '30'))


def _provision_branch(name, merge_strategy=None, user=None, timeout=None):
    """Create and wait for a branch to reach READY status.

    ``merge_strategy`` is optional (the Branch field is nullable) — only tests that
    actually merge or revert need it; read-only tests (e.g. GraphQL, which can never
    write, merge, or sync) leave it ``None``.
    """
    if timeout is None:
        timeout = BRANCH_PROVISION_TIMEOUT
    branch = Branch(name=name, merge_strategy=merge_strategy)
    branch.save(provision=False)
    branch.provision(user=user)
    deadline = time.time() + timeout
    while time.time() < deadline:
        branch.refresh_from_db()
        if branch.status == BranchStatusChoices.READY:
            return branch
        time.sleep(0.1)
    raise TimeoutError(f'Branch {name!r} did not reach READY within {timeout:.0f} s (status={branch.status!r})')


def own_schema(branch=None):
    """The connection reaching *branch*'s own tables, or main's without a branch, and the
    quoted name of the schema they are in there."""
    conn = connection if branch is None else connections[branch.connection_name]
    with conn.cursor() as cursor:
        cursor.execute('SELECT quote_ident(current_schema())')
        return conn, cursor.fetchone()[0]


def own_table(branch, table):
    """The connection reaching *branch*'s own tables, or main's without a branch, and *table*
    qualified so that it can't resolve to another schema's table."""
    conn, schema = own_schema(branch)
    return conn, f'{schema}.{conn.ops.quote_name(table)}'


def drop_own_table(branch, table, missing_ok=False):
    """Drop *branch*'s own copy of *table*."""
    conn, name = own_table(branch, table)
    with conn.cursor() as cursor:
        cursor.execute(f'DROP TABLE {"IF EXISTS " if missing_ok else ""}{name}')


def _close_branch_connections():
    """Close any open branch database connections.

    Best-effort cleanup between tests.  A ``DatabaseError`` here typically
    just means the connection was already closed by a previous teardown
    pass; we log at DEBUG so a genuine bug isn't silently hidden but normal
    multi-pass teardown stays quiet.
    """
    from django.db.utils import ConnectionDoesNotExist, DatabaseError

    for branch in Branch.objects.all():
        try:
            connections[branch.connection_name].close()
        except ConnectionDoesNotExist:
            # Deprovisioned, on a backend whose branches are databases of their own.
            continue
        except DatabaseError:
            logger.debug(
                'failed to close branch connection %r',
                branch.connection_name,
                exc_info=True,
            )


@tag('branching')
class BranchingTestBase(TransactionCleanupMixin):
    """
    Common per-test lifecycle for branching-aware test classes.

    Centralises the ``_recreate_contenttypes`` / ``_make_request`` /
    ``_close_branch_connections`` boilerplate that was repeated across every
    branch test class so a new test class doesn't accidentally skip a step.

    Subclasses still need to inherit from ``TransactionTestCase`` (directly,
    not via this mixin) because branch schemas live in separate PostgreSQL
    schemas backed by distinct DB connections that can't be rolled back
    inside a single SAVEPOINT-based transaction.

    Tagged ``branching`` (subclasses inherit the tag), so CI can run these slow
    tests as a job of their own with ``--tag branching``.
    """

    def setUp(self):
        # → TransactionCleanupMixin.setUp() → _purge_stale_generated_models()
        super().setUp()
        _recreate_contenttypes()
        self.user = User.objects.create_user(username='testuser')
        self.request = _make_request(self.user)

    def tearDown(self):
        _close_branch_connections()
        # The test's branches' changes would make deleting their types in main refuse.
        if HAS_BRANCHING:
            ChangeDiff.objects.all().delete()
        # → TransactionCleanupMixin.tearDown() → TransactionTestCase
        super().tearDown()


def branches_fall_through_to_main():
    """Whether a branch reads main's table when it has none of its own, as a schema does."""
    from netbox_branching.backends import SchemaBranchingBackend, get_branching_backend

    return isinstance(get_branching_backend(), SchemaBranchingBackend)


requires_fall_through = skipUnless(
    is_branching_enabled() and branches_fall_through_to_main(),
    "the branching backend's branches don't fall through to main's tables",
)
