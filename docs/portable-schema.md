# Portable Schema

The portable schema feature allows Custom Object Type (COT) definitions to be exported as
structured YAML documents, versioned in source control, and applied to other NetBox instances.
This makes COT schemas shareable, auditable, and deployable across environments in a consistent
and repeatable way. YAML is the recommended format; JSON is also accepted (see
[Schema Document Format](#schema-document-format)).

## Concepts

### Schema Documents

A schema document is a mapping that fully describes one or more Custom Object Types — their
names, metadata, and all field definitions. The document is self-contained: a reader does not
need access to the originating NetBox instance to understand or validate it.

```yaml
schema_version: "1"
types:
  - name: circuit
    slug: circuit
    verbose_name: Circuit
    verbose_name_plural: Circuits
    description: WAN circuit inventory
    fields:
      - { id: 1, name: carrier, type: text, required: true }
      - { id: 2, name: bandwidth_mbps, type: integer, validation_minimum: 0 }
    removed_fields: []
```

### Schema IDs

Every `CustomObjectTypeField` carries a `schema_id` — a stable, monotonically increasing integer
scoped to its parent COT. Schema IDs are the primary key used by the comparator and executor to
match fields across export and apply cycles:

- Assigned automatically on first save if not set explicitly.
- Scoped per COT — field 3 in COT "circuit" is unrelated to field 3 in COT "device-profile".
- **Never reused.** When a field is deleted its `schema_id` is retired. The parent COT's
  `next_schema_id` counter only ever advances, even if fields are removed.
- Stable across renames — a field retains its `schema_id` when its `name` attribute changes,
  so the comparator correctly identifies a rename rather than a deletion plus addition.
- Assigned atomically using `SELECT ... FOR UPDATE` on the parent COT row to prevent
  race conditions under concurrent field creation.

!!! note "Bulk operations"
    `bulk_create()` bypasses the model `save()` method and will
    not auto-assign `schema_id`. Callers that use `bulk_create()` must set `schema_id`
    explicitly on each field instance.

### Tombstones

When a field is removed from a COT, the comparator needs to distinguish "this field was
intentionally deleted" from "this field is not in the schema yet." Tombstone entries in
`removed_fields` provide that signal:

```yaml
removed_fields:
  - { id: 4, name: legacy_carrier_code, type: text, removed_in: "2.0.0" }
```

A tombstone records the field's last-known `id`, `name`, `type`, and the version string when
it was removed. The executor uses tombstones to drop the corresponding DB column; without a
tombstone the comparator treats the absent field as ambiguous and emits a warning rather than
a `REMOVE`.

Tombstones are only recorded by applying a document: deleting a field in the UI or the REST
API doesn't add one. When a document is applied, its `removed_fields` are stored in the
type's `schema_document` (replacing any stored earlier), and every later export includes
them. To keep the full removal history, carry each tombstone forward into every later
document, as an exported document does.

### Schema Document Storage

`CustomObjectType.schema_document` stores the most recently applied schema document as a
JSON blob. It is written by the executor after a successful apply (exporting doesn't change
it), and read by the exporter when building tombstone lists. It also holds a snapshot of the
type's base database columns, taken when the type is created, which
`manage.py upgrade_custom_objects` uses to detect columns that changed in an upgrade.

---

## Design Decisions

### Integer `schema_id` Instead of UUID

Several alternatives were considered for the stable field identity value:

| Approach | Pros | Cons |
|----------|------|------|
| **Monotonic integer** (chosen) | Human-readable diffs; encodes creation order; no collision risk in single-source model | False-matches if two instances independently assign the same ID to different fields |
| UUID | Globally unique; safe for peer-merge scenarios | Opaque in JSON diffs; no ordering information |

Integers were chosen because the intended workflow is **single-source-of-truth**: one canonical
environment exports schemas, and downstream instances receive and apply them. In this hub-and-spoke
model there is no opportunity for two instances to independently create fields and generate
conflicting IDs, so UUID collision avoidance is unnecessary.

This follows the same convention as Protocol Buffers, which also uses integer field IDs and
places the responsibility for incrementing them on the schema author.

!!! warning
    If the product ever requires bidirectional sync or multi-master
    schema evolution — where two environments independently evolve the same COT and their schemas
    need to be reconciled — integer IDs would need to be replaced with UUIDs. The current design
    does not support that workflow.

### Single-Source-of-Truth Distribution Model

The feature is designed around a hub-and-spoke topology:

1. A **canonical environment** (e.g., a development instance or a dedicated schema registry)
   defines and maintains COT schemas.
2. Schema documents are exported and committed to version control.
3. **Downstream instances** (staging, production) receive schema documents and apply them via
   the API.

The comparator and executor handle the downstream side: they diff an incoming schema against
the live DB state and apply the delta atomically. There is no merge logic for reconciling
independent changes from multiple peers.

### Identifier Pattern Alignment

COT names (`CustomObjectType.name`) and field names (`CustomObjectTypeField.name`) must satisfy
the pattern `^[a-z0-9]+(_[a-z0-9]+)*$`. This is the same pattern used by the JSON Schema
`identifier` definition, ensuring that any name accepted by the database will also pass schema
validation and round-trip cleanly through export and apply cycles.

The pattern permits:

- `circuit`, `bandwidth_mbps`, `carrier_code_v2`

The pattern rejects:

- `_private` (leading underscore)
- `foo_` (trailing underscore)
- `test__field` (double underscore)
- `my-field` (hyphen)

COT slugs follow the schema's `slug` pattern, `^[a-z0-9_-]+$`. It accepts every lowercase slug
the `CustomObjectType.slug` field accepts, so `circuit`, `device-profile` and `country_products`
are all valid. Uppercase slugs, which the model field also allows, don't pass schema validation.

---

## Schema Document Format

Schema documents may be written in YAML (recommended) or JSON — both parse to the same
structure described below, and the [preview](#previewing-a-schema-api) and
[apply](#applying-a-schema-api) endpoints accept either. The validator for this structure lives
at `netbox_custom_objects/schema/cot_schema_v1.json`, a [JSON Schema](https://json-schema.org/)
definition — it validates the parsed document itself, independent of whether it arrived as
YAML or JSON, and is used by the API endpoints before any DB access.

### Top-Level Structure

| Key | Type | Description |
|-----|------|-------------|
| `schema_version` | `"1"` | Format version. Currently only `"1"` is supported. |
| `types` | array of COT definitions | One entry per Custom Object Type. |

### COT Definition

| Key | Required | Description |
|-----|----------|-------------|
| `name` | yes | Internal name, must match identifier pattern. |
| `slug` | yes | URL-safe slug. Used as the stable lookup key when applying. |
| `verbose_name` | no | Singular display name. |
| `verbose_name_plural` | no | Plural display name. |
| `version` | no | [PEP 440](https://peps.python.org/pep-0440/) version string for the schema (e.g. `"2.1.0"`). |
| `description` | no | Short description (max 200 characters). |
| `group_name` | no | Navigation menu grouping. |
| `fields` | no | Array of active field definitions. Omitted when the type has no fields. |
| `removed_fields` | no | Array of tombstone records for previously removed fields. |
| `constraints` | no | Array of [constraint definitions](#constraint-definition). |
| `removed_constraints` | no | Names of constraints to remove. |

!!! note
    The `comments` attribute on Custom Object Types and Custom Object Type Fields is intentionally **excluded** from the schema document format. It is editorial annotation rather than structural schema, and including it would create noise in diffs and across-installation sharing.

    Tags, a type's `display_expression` and `config_context_enabled`, and a field's `context` flag aren't part of the format either, so applying a document doesn't set them.

### Field Definition

All fields share these base attributes:

| Key | Required | Description |
|-----|----------|-------------|
| `id` | yes | Stable integer schema ID (>= 1). |
| `name` | yes | Internal field name, must match identifier pattern. Reserved names are rejected, as in the UI (see [Field Attributes](field-attributes.md)). |
| `type` | yes | Field type (see below). |
| `label` | no | Display label. Defaults to `name` with underscores replaced by spaces. |
| `description` | no | Help text shown in the UI. |
| `group_name` | no | UI grouping. |
| `primary` | no | Whether this is the primary display field. Setting this to `true` clears the primary setting on the type's other fields. |
| `required` | no | Whether the field is required. Default: `false`. |
| `unique` | no | Whether values must be unique. Default: `false`. |
| `default` | no | JSON default value. |
| `weight` | no | Display order weight. Default: `100`. |
| `search_weight` | no | Search relevance weight. Default: `500`. Always `0` for a `coordinates` field, which can't be searched. |
| `filter_logic` | no | `"loose"`, `"exact"`, or `"disabled"`. Default: `"loose"`. |
| `ui_visible` | no | `"always"`, `"if-set"`, or `"hidden"`. Default: `"always"`. |
| `ui_editable` | no | `"yes"`, `"no"`, or `"hidden"`. Default: `"yes"`. |
| `is_cloneable` | no | Whether the field is copied when cloning objects. Default: `false`. |
| `deprecated` | no | Marks the field as deprecated (informational only; see [Field Deprecation Lifecycle](#field-deprecation-lifecycle)). Default: `false`. |
| `deprecated_since` | no | [PEP 440](https://peps.python.org/pep-0440/) version string when the field was deprecated (e.g. `"2.0.0"`). |
| `scheduled_removal` | no | [PEP 440](https://peps.python.org/pep-0440/) version string when the field is planned for removal (e.g. `"3.0.0"`). |

Attributes that match their defaults are omitted from exported documents to keep output minimal.

### Field Types and Type-Specific Attributes

| Type | Additional attributes |
|------|-----------------------|
| `text`, `longtext` | `validation_regex` |
| `integer`, `decimal` | `validation_minimum`, `validation_maximum` |
| `select`, `multiselect` | `choice_set` (required — **name** of a `CustomFieldChoiceSet`) |
| `object` | `related_object_type` (required when `is_polymorphic` is `false`), `related_object_types` (required when `is_polymorphic` is `true`), `is_polymorphic`, `related_object_filter`, `related_name`, `on_delete_behavior` |
| `multiobject` | `related_object_type` (required when `is_polymorphic` is `false`), `related_object_types` (required when `is_polymorphic` is `true`), `is_polymorphic`, `related_object_filter`, `related_name` |
| `array` | `array_element_type` (required — `text`, `integer`, `decimal`, `boolean`, `date` or `datetime`), `array_tuple_size`, `array_min_length`, `array_max_length`, `validation_regex` (text elements), `validation_minimum` and `validation_maximum` (integer and decimal elements) |
| `boolean`, `date`, `datetime`, `url`, `json`, `color`, `mac_address`, `coordinates` | (none) |

An `array` field's `array_element_type` and `array_tuple_size`, and a field's type changing to or from `array`, can't be changed by applying a document; doing so raises `UnsupportedFieldChangeError`. For example, `{id: 3, name: points, type: array, array_element_type: integer, array_tuple_size: 3, array_min_length: 2}` stores a list of at least two (x, y, z) integer points.

`on_delete_behavior` is one of `"set_null"` (default), `"cascade"`, or `"protect"`. It applies only to single `object` fields.

`related_name` names the reverse relation on the related object type, e.g. `related_name: widgets` lets a `device` object field be followed back as `device.widgets`. It's optional: with the default `""`, a non-polymorphic object field gets a generated name, and multi-object and polymorphic fields get no reverse relation. When a document omits it, an existing field keeps its name (documents exported before `related_name` was added don't include it); `""` clears it. It uses lowercase letters, digits and single underscores (max 100 characters), and must be unique among the fields pointing at each object type. Changing it renames the reverse relation.

`is_polymorphic` defaults to `false`. When `true`, the field uses a generic foreign key and accepts references to any of the types listed in `related_object_types`. The `is_polymorphic` flag can't be changed after the field is created. Applying a document can change the set of allowed types, which the UI and REST API don't allow.

### Related Object Type Encoding

`related_object_type` (and each entry in `related_object_types`) is encoded as a `/`-separated string:

- **Built-in NetBox model:** `"dcim/device"`, `"ipam/prefix"`
- **Custom Object Type:** `"custom-objects/<cot-slug>"`, e.g. `"custom-objects/circuit"`

### Constraint Definition

```yaml
constraints:
  - name: vendor_serial
    fields: [1, 2]
  - name: serial_ci
    fields: [2]
    case_insensitive: true
  - name: name_unique_top_level
    fields: [3]
    condition:
      - {field: 4, lookup: isnull, value: true}
  - name: end_after_start
    type: check
    rule:
      - {field: 6, lookup: gt, value: {field: 5}}
    error_message: The end date must be after the start date.
```

| Key | Required | Description |
|-----|----------|-------------|
| `name` | yes | Constraint name, must match identifier pattern. Used as the lookup key when applying. |
| `type` | no | `"unique"` or `"check"`. Default: `"unique"`. |
| `fields` | for `unique` | The `id`s of the fields whose combined values must be unique. Omitted for `check`. |
| `case_insensitive` | no | For `unique`: compare text and URL fields without regard to case. Default: `false`. |
| `nulls_distinct` | no | For `unique`: objects that leave a constrained field empty never conflict. Default: `true`. |
| `condition` | no | Apply the constraint only to objects matching all of these predicates. Each is `{field, lookup, value}`: `field` is a field `id`; `lookup` is `exact`, `n` (does not equal, or is empty), `in` (`value` is a list), `isnull` (`value` is `true` or `false`), or `gt`, `gte`, `lt` or `lte` (integer, decimal, date and datetime fields). A `value` of `{field: <id>}` compares with another field of the same kind. Object fields can only be tested with `isnull`. Default: `[]`. |
| `rule` | for `check` | Predicates, in the same form as `condition`, that every object (matching the condition, if any) must satisfy. A comparison passes when a value it compares is empty. |
| `error_message` | no | For `check`: the error shown when an object breaks the rule (max 200 characters). Default: `""`, which describes the rule. |
| `description` | no | Short description (max 200 characters). |

Constraints are matched by name. As with fields, a constraint in the DB but absent from
`constraints` is left in place (with a warning) unless its name is listed in
`removed_constraints`. Removing a constraint doesn't delete data, so it doesn't need
`allow_destructive`.

### Tombstone Record

```yaml
id: 4
name: legacy_carrier_code
type: text
removed_in: "2.0.0"
```

`removed_in` is optional but recommended. The `id` value must match the original field's
`schema_id` and must not appear in the active `fields` list.

---

## Usage

### Exporting a Schema

Use the Python API from `netbox_custom_objects.schema.exporter`. Before running either
option, switch to your NetBox installation root and activate its virtualenv:

```bash
# Replace /opt/netbox with your NetBox installation root.
export NETBOX_ROOT=/opt/netbox
cd "$NETBOX_ROOT"
source "$NETBOX_ROOT/venv/bin/activate"
```

#### Option 1 — NetBox shell (recommended)

Run `manage.py nbshell` from the NetBox installation root. Django is fully initialised for
you, and all models are importable immediately:

```bash
python3 netbox/manage.py nbshell
```

Then inside the shell, export specific COTs by slug:

```python
from netbox_custom_objects.schema.exporter import export_cots
from netbox_custom_objects.models import CustomObjectType
import yaml

cots = CustomObjectType.objects.filter(slug__in=["circuit", "device-profile"])
document = export_cots(cots)
print(yaml.safe_dump(document, sort_keys=False))
```

Or export **all** COTs at once:

```python
from netbox_custom_objects.schema.exporter import export_cots
from netbox_custom_objects.models import CustomObjectType
import yaml

cots = CustomObjectType.objects.all()
document = export_cots(cots)
print(yaml.safe_dump(document, sort_keys=False))
```

To run a script file non-interactively, pipe it in:

```bash
python3 netbox/manage.py nbshell < /path/to/export_cot.py
```

#### Option 2 — Standalone script

If you need to run a `.py` file directly (e.g. from a cron job or CI pipeline), you must
bootstrap Django yourself **before** importing any NetBox or plugin code:

```bash
PYTHONPATH="$NETBOX_ROOT/netbox" python3 /path/to/export_cot.py
```

Where `/path/to/export_cot.py` is your script, containing:

```python
import os
import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "netbox.settings")
django.setup()  # must be called before any model or app imports

from netbox_custom_objects.schema.exporter import export_cots
from netbox_custom_objects.models import CustomObjectType
import yaml

cots = CustomObjectType.objects.filter(slug__in=["circuit", "device-profile"])
document = export_cots(cots)
print(yaml.safe_dump(document, sort_keys=False))
```

!!! warning "Missing `django.setup()` causes `AppRegistryNotReady`"
    Setting `DJANGO_SETTINGS_MODULE` alone is not sufficient — Django also needs
    `django.setup()` to populate its app registry. Without it you will see:
    `AppRegistryNotReady: Apps aren't loaded yet.`

---

`export_cots` returns a dict with `schema_version` and `types`. For a single COT without the
document wrapper, use `export_cot(cot)`.

!!! note
    **Fields without a `schema_id`** (created before the portable schema feature was introduced)
    are skipped with a `WARNING` log entry. See [Backfilling Pre-Existing Fields](#backfilling-pre-existing-fields).

### Previewing a Schema (API)

`POST /api/plugins/custom-objects/schema/preview/`

Submit a schema document and receive a structured diff showing what would change, **without
modifying the database**. The request body and response may be YAML or JSON — YAML is
recommended and is what's shown here; send `Content-Type: application/json` (and, if you want
a JSON response, `Accept: application/json`) to use JSON instead. A request with no `Accept`
header gets a JSON response.

```http
POST /api/plugins/custom-objects/schema/preview/
Content-Type: application/yaml
Accept: application/yaml
Authorization: Bearer nbt_<key>.<token>

schema_version: "1"
types:
  - name: circuit
    slug: circuit
    verbose_name_plural: Circuits
    fields:
      - { id: 1, name: carrier, type: text, required: true }
      - { id: 3, name: contract_ref, type: text }
    removed_fields:
      - { id: 2, name: bandwidth_mbps, type: integer, removed_in: "2.0.0" }
```

Response `200`:

```yaml
diffs:
  - slug: circuit
    name: circuit
    is_new: false
    has_changes: true
    has_destructive_changes: true
    cot_changes: {}
    field_changes:
      - op: add
        schema_id: 3
        db_name: null
        schema_def: { id: 3, name: contract_ref, type: text }
      - op: remove
        schema_id: 2
        db_name: bandwidth_mbps
        schema_def: { id: 2, name: bandwidth_mbps, type: integer, removed_in: "2.0.0" }
    warnings: []
```

`has_destructive_changes: true` indicates that applying this schema would drop at least one
column. The preview endpoint never returns `409` — it is safe to call at any time. A field added
under a reserved name, or renamed to one, returns `400 Bad Request` with `error: invalid_field`,
as the apply would.

### Applying a Schema (API)

`POST /api/plugins/custom-objects/schema/apply/`

```http
POST /api/plugins/custom-objects/schema/apply/
Content-Type: application/yaml
Accept: application/yaml
Authorization: Bearer nbt_<key>.<token>

allow_destructive: false
schema: { ... }
```

- **`allow_destructive`** (default `false`): must be `true` for the apply to proceed when the
  diff contains `REMOVE` operations. If `false` and removals are present, the endpoint returns
  `409 Conflict`.
- The apply is **fully atomic** — a failure at any point rolls back all changes including newly
  created COT tables (PostgreSQL supports transactional DDL).
- **Permissions:** every apply requires both add and change permission on Custom Object Types,
  even when the document only updates existing types. Beyond that, permissions are checked as the
  UI and REST views check them, object-level constraints included: change permission on every
  existing Custom Object Type in the document (it rewrites their `schema_document`), add
  permission for new types, and add, change or delete permission on the fields and constraints
  being added, changed or removed. Missing permissions return `403 Forbidden`
  before anything is changed; a result that falls outside a constraint returns `403` and is
  rolled back.
- **Validation:** each Custom Object Type and field the apply creates or changes is validated as
  the UI and REST API validate it, e.g. reserved field names, invalid default values and the
  [`max_custom_object_types`](configuration.md#max_custom_object_types) limit.
- On success, `schema_document` is persisted on each affected COT so tombstones are available
  for future export/diff cycles.
- Schema apply **works inside a [NetBox Branching](branching.md) branch**: with a branch
  active, the Custom Object Type and field changes are made in the branch and the DDL runs
  against the branch's schema, so main is unchanged until the branch is merged. A failed or
  rejected apply is rolled back in the branch too.

Response `200`:

```yaml
applied: true
diffs: [ ... ]
```

Response `409 Conflict`:

```yaml
error: destructive_changes
detail: "Schema contains destructive field removals for COT(s): circuit. Pass allow_destructive=True to apply them."
destructive_slugs: [circuit]
```

Response `400 Bad Request`, for a document that doesn't match the schema format (at most ten
errors are listed):

```yaml
schema_errors:
  - path: [types, 0, fields, 1, type]
    message: "..."
```

Other `400 Bad Request` responses give an `error` code and a `detail` message:

| `error` | Cause |
|---------|-------|
| `unresolvable_reference` | A choice set, object type or field type in the document doesn't exist. |
| `circular_dependency` | New Custom Object Types reference each other in a cycle. |
| `invalid_type` | A Custom Object Type is invalid, e.g. creating it would exceed `max_custom_object_types`. |
| `invalid_field` | A field is invalid, e.g. its name is reserved or its default value isn't valid for its type. |
| `invalid_constraint` | A constraint is invalid, e.g. existing objects already violate it. |
| `unsupported_field_change` | The document changes an `array` field's element type or tuple size, or a field's type to or from `array`. |
| `unsupported_type_change` | The document changes a field's type to or from `coordinates` or `url`. |
| `invalid_related_name` | A field's `related_name` is already used for its object type, or clashes with an attribute of a polymorphic field's target model. |
| `exempt_from_branching` | A branch is active, and netbox-branching's `exempt_models` includes the models of the types, fields or constraints the document changes (see [Branching](branching.md)). |

```yaml
error: unresolvable_reference
detail: "..."
```

### Typical End-to-End Workflow

1. **Define and iterate** on COT schemas in a development environment using the NetBox UI or
   API.
2. **Export** the schemas to a YAML file and commit to version control.
3. **Review** the diff in the PR — because IDs are stable integers and defaults are elided,
   the diff is human-readable.
4. **Preview** the schema on a staging instance using the preview endpoint to confirm the diff
   matches expectations.
5. **Apply** the schema on staging (and then production), using `allow_destructive: true` only
   when column drops have been explicitly reviewed.

---

## Field Deprecation Lifecycle

Fields can be marked deprecated without being removed, allowing a grace period before deletion:

```yaml
id: 5
name: old_carrier_name
type: text
deprecated: true
deprecated_since: "2.1.0"
scheduled_removal: "3.0.0"
```

- `deprecated: true` marks the field as deprecated. It's informational only: the field keeps
  working, and values can still be entered and changed. NetBox doesn't act on it.
- `deprecated_since` records the version in which the field was deprecated.
- `scheduled_removal` signals to consumers when the field will be tombstoned.

These attributes can be set by applying a document or through the REST API, but not in the
web UI.

Deprecation is non-destructive. The field remains in `fields` (not `removed_fields`) until it
is actually deleted, at which point a tombstone entry should be added.

---

## Comparator (Developer Reference)

`netbox_custom_objects/schema/comparator.py` — pure-read, no DB writes.

```python
from netbox_custom_objects.schema.comparator import diff_document, diff_cot

diffs = diff_document(schema_doc)   # list[COTDiff]
diff  = diff_cot(type_def)          # COTDiff
```

### `COTDiff`

| Attribute | Type | Description |
|-----------|------|-------------|
| `name` | `str` | COT name from the schema document |
| `slug` | `str` | Lookup key (COT is matched by slug) |
| `is_new` | `bool` | `True` if no COT with this slug exists in the DB |
| `cot_changes` | `dict[str, tuple]` | `{attr: (db_value, schema_value)}` for changed top-level attributes |
| `field_changes` | `list[FieldChange]` | Per-field operations |
| `constraint_changes` | `list[ConstraintChange]` | Per-constraint operations (`op`, `name`, `schema_def`, `changed_attrs`), matched by name |
| `warnings` | `list[str]` | Non-fatal issues (untracked fields, ambiguous absences) |

Convenience properties: `has_changes`, `has_destructive_changes`, `adds`, `removes`, `alters`.

### `FieldChange`

| Attribute | Type | Description |
|-----------|------|-------------|
| `op` | `FieldOp` | `ADD`, `REMOVE`, or `ALTER` |
| `schema_id` | `int` | Stable field identifier |
| `db_name` | `str \| None` | Current DB field name (`None` for `ADD`) |
| `schema_def` | `dict` | Raw field dict from the schema document |
| `changed_attrs` | `dict[str, tuple]` | `{attr: (db_value, schema_value)}` for `ALTER` operations |

Properties: `is_rename`, `is_type_change`.

### Matching Rules

- Fields are matched exclusively by `schema_id`. DB fields with no `schema_id` generate a
  **warning**, not a `REMOVE`.
- `REMOVE` is emitted only when a `schema_id` appears in the document's `removed_fields`.
  A field absent from both `fields` and `removed_fields` generates a **warning**.

---

## Executor (Developer Reference)

`netbox_custom_objects/schema/executor.py` — writes to the DB.

```python
from netbox_custom_objects.schema.executor import apply_document, apply_diffs

diffs = apply_document(schema_doc, allow_destructive=False)  # list[COTDiff]
apply_diffs(diffs, type_defs_by_slug, allow_destructive=False)  # lower-level
```

`apply_document` is the primary entry point. `apply_diffs` is available when diffs have been
pre-computed by the comparator (e.g. for preview-then-apply flows).

All DB writes are wrapped in a single `transaction.atomic()` block. Any exception causes a
full rollback.

### Exceptions

| Exception | Raised when |
|-----------|-------------|
| `DestructiveChangesError` | `REMOVE` operations are present and `allow_destructive=False` |
| `CircularDependencyError` | Cross-COT `related_object_type` references form a cycle among new COTs |
| `UnknownChoiceSetError` | A `choice_set` name cannot be resolved |
| `UnknownObjectTypeError` | A `related_object_type` string cannot be resolved |
| `UnknownFieldTypeError` | A `type` value is not one of the supported field type strings |
| `UnsupportedFieldChangeError` | A document changes an `array` field's element type or tuple size, or a field's type to or from `array` |
| `UnsupportedTypeChangeError` | A document changes a field's type to or from `coordinates` or `url` |
| `InvalidTypeError` | A Custom Object Type fails validation, e.g. creating it would exceed `max_custom_object_types` |
| `InvalidFieldError` | A field fails validation, e.g. its name is reserved or its default value is invalid |
| `InvalidConstraintError` | A constraint fails validation, e.g. existing objects already violate it |
| `InvalidRelatedNameError` | A field's `related_name` is already used for its object type, or clashes with an attribute of a polymorphic field's target model |

`DestructiveChangesError` is raised **before** the transaction opens, so the DB is never
touched. The other exceptions may be raised mid-transaction, triggering a full rollback.

### Constraint Ordering

Removed and changed constraints are deleted before any field operations, and added and
changed constraints are created after them, so a constraint can cover a field added in the
same document and never blocks a field change that the document also makes.

### Dependency Ordering

When a schema document contains multiple new COTs that reference each other via
`related_object_type: "custom-objects/<slug>"`, the executor performs a topological sort to
ensure referenced COT tables exist before any referencing field is added. Cycles among new
COTs raise `CircularDependencyError`.

---

## Backfilling Pre-Existing Fields

Fields created before the portable schema feature was introduced have `schema_id = null`.
Migration `0008_backfill_schema_ids` assigns IDs to all such fields in PK order and updates
each COT's `next_schema_id` counter accordingly. This migration runs automatically with
`manage.py migrate`.

After the backfill, all existing fields participate in export and diff cycles normally.
