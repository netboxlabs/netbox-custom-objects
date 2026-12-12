"""
Re-apply each Object field's ON DELETE action to its FK constraint.

Renaming an Object field used to replace its column's FK constraint with Django's
default, which is DEFERRABLE and ON DELETE NO ACTION, while the field kept its
on_delete_behavior setting. Renames now re-apply the setting, but a column renamed
before the upgrade still has the wrong constraint. This recreates every Object field
constraint that doesn't match its field: wrong target, wrong ON DELETE action,
deferrable, duplicated or missing.

Like the constraints the plugin creates, the new constraint is NOT VALID, so
existing rows aren't checked and the ALTER doesn't scan the table.

The reverse is a no-op: the old constraints were wrong.
"""

import hashlib
import re

from django.apps import apps as global_apps
from django.db import migrations, transaction

_APP_LABEL = 'netbox_custom_objects'
_PG_MAX_IDENTIFIER_LEN = 63
_COT_MODEL_NAME = re.compile(r'^table(\d+)model$')

# on_delete_behavior → (ON DELETE clause, pg_constraint.confdeltype)
_ON_DELETE = {
    'cascade': ('CASCADE', 'c'),
    'set_null': ('SET NULL', 'n'),
    'protect': ('RESTRICT', 'r'),
}


def _safe_identifier(full_name):
    """
    Fit *full_name* within PostgreSQL's identifier limit.

    Duplicates field_types._safe_pg_identifier so the migration stays correct if
    that helper changes; the result must match the name the plugin gives the constraint.
    """
    if len(full_name) <= _PG_MAX_IDENTIFIER_LEN:
        return full_name
    digest = hashlib.md5(full_name.encode()).hexdigest()[:8]
    prefix = full_name[: _PG_MAX_IDENTIFIER_LEN - 9].rstrip('_')
    return f'{prefix}_{digest}'


def _target_table(object_type):
    """The table an Object field's FK references, or None if it can't be resolved."""
    if object_type.app_label == _APP_LABEL:
        match = _COT_MODEL_NAME.match(object_type.model)
        return f'custom_objects_{match.group(1)}' if match else None
    try:
        return global_apps.get_model(object_type.app_label, object_type.model)._meta.db_table
    except LookupError:
        return None


def reapply_object_field_on_delete(apps, schema_editor):
    CustomObjectTypeField = apps.get_model(_APP_LABEL, 'CustomObjectTypeField')
    connection = schema_editor.connection
    quote = schema_editor.quote_name

    fields = (
        CustomObjectTypeField.objects.filter(
            type='object',
            is_polymorphic=False,
            related_object_type__isnull=False,
        )
        .using(connection.alias)
        .select_related('related_object_type')
    )

    for field in fields:
        table = f'custom_objects_{field.custom_object_type_id}'
        column = f'{field.name}_id'
        target = _target_table(field.related_object_type)
        on_delete_sql, on_delete_code = _ON_DELETE.get(field.on_delete_behavior, _ON_DELETE['set_null'])

        try:
            # A savepoint per field, so one failure doesn't abort the migration.
            with transaction.atomic(using=connection.alias), connection.cursor() as cursor:
                # Leftover field records whose table or column is gone have no constraint to fix.
                cursor.execute(
                    """
                    SELECT EXISTS (
                        SELECT 1 FROM pg_attribute
                        WHERE attrelid = to_regclass(%s) AND attname = %s AND NOT attisdropped
                    )
                    """,
                    [table, column],
                )
                if not cursor.fetchone()[0]:
                    continue
                cursor.execute('SELECT to_regclass(%s) IS NOT NULL', [target])
                if not cursor.fetchone()[0]:
                    print(f'Warning: skipping the FK constraint on {table}.{column}: its target table does not exist.')
                    continue

                cursor.execute(
                    """
                    SELECT c.conname,
                           c.confrelid = to_regclass(%s) AND c.confdeltype = %s AND NOT c.condeferrable
                    FROM pg_constraint c
                    JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY(c.conkey)
                    WHERE c.contype = 'f' AND c.conrelid = to_regclass(%s) AND a.attname = %s
                    """,
                    [target, on_delete_code, table, column],
                )
                constraints = cursor.fetchall()
                if len(constraints) == 1 and constraints[0][1]:
                    continue

                for name, _matches in constraints:
                    cursor.execute(f'ALTER TABLE {quote(table)} DROP CONSTRAINT IF EXISTS {quote(name)}')
                constraint_name = _safe_identifier(f'{table}_{column}_fk')
                cursor.execute(
                    f'ALTER TABLE {quote(table)} ADD CONSTRAINT {quote(constraint_name)} '
                    f'FOREIGN KEY ({quote(column)}) REFERENCES {quote(target)} ("id") '
                    f'ON DELETE {on_delete_sql} NOT VALID'
                )
        except Exception as e:
            print(f'Warning: could not re-apply the FK constraint on {table}.{column}: {e}')


class Migration(migrations.Migration):
    dependencies = [
        ('netbox_custom_objects', '0024_customobjecttypefield_decimal_validation_bounds'),
    ]

    operations = [
        migrations.RunPython(reapply_object_field_on_delete, migrations.RunPython.noop),
    ]
