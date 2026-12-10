"""
Constants and helpers for the COT portable schema format.

The schema format is a YAML (or JSON) document describing one or more Custom
Object Type definitions in a portable, versionable way.  A multi-type export
always uses a top-level ``types:`` list; the importer also accepts a bare
single-type document for convenience.

Format version history
----------------------
"1"  Initial version (introduced alongside schema_id / deprecated field support).
"""

from decimal import Decimal

from django.core.exceptions import ValidationError

from dcim.fields import MACAddressField
from extras.choices import CustomFieldTypeChoices
from netbox_custom_objects.choices import CustomObjectFieldTypeChoices

# ── Format version ──────────────────────────────────────────────────────────
# Bump this only when the format itself changes in a breaking way.
SCHEMA_FORMAT_VERSION = '1'

# ── Field type names (value → schema string) ────────────────────────────────
# These are the canonical type names used in schema documents.
# They happen to match CustomFieldTypeChoices values, but are redefined here
# explicitly so the schema format is not silently broken by upstream changes.
FIELD_TYPE_TEXT = 'text'
FIELD_TYPE_LONGTEXT = 'longtext'
FIELD_TYPE_INTEGER = 'integer'
FIELD_TYPE_DECIMAL = 'decimal'
FIELD_TYPE_BOOLEAN = 'boolean'
FIELD_TYPE_DATE = 'date'
FIELD_TYPE_DATETIME = 'datetime'
FIELD_TYPE_URL = 'url'
FIELD_TYPE_JSON = 'json'
FIELD_TYPE_SELECT = 'select'
FIELD_TYPE_MULTISELECT = 'multiselect'
FIELD_TYPE_OBJECT = 'object'
FIELD_TYPE_MULTIOBJECT = 'multiobject'
FIELD_TYPE_ARRAY = 'array'
FIELD_TYPE_COLOR = 'color'
FIELD_TYPE_MAC_ADDRESS = 'mac_address'
FIELD_TYPE_COORDINATES = 'coordinates'

# Mapping from CustomFieldTypeChoices values to schema type names.
# Used by the exporter; the importer uses the inverse.
CHOICES_TO_SCHEMA_TYPE = {
    CustomFieldTypeChoices.TYPE_TEXT: FIELD_TYPE_TEXT,
    CustomFieldTypeChoices.TYPE_LONGTEXT: FIELD_TYPE_LONGTEXT,
    CustomFieldTypeChoices.TYPE_INTEGER: FIELD_TYPE_INTEGER,
    CustomFieldTypeChoices.TYPE_DECIMAL: FIELD_TYPE_DECIMAL,
    CustomFieldTypeChoices.TYPE_BOOLEAN: FIELD_TYPE_BOOLEAN,
    CustomFieldTypeChoices.TYPE_DATE: FIELD_TYPE_DATE,
    CustomFieldTypeChoices.TYPE_DATETIME: FIELD_TYPE_DATETIME,
    CustomFieldTypeChoices.TYPE_URL: FIELD_TYPE_URL,
    CustomFieldTypeChoices.TYPE_JSON: FIELD_TYPE_JSON,
    CustomFieldTypeChoices.TYPE_SELECT: FIELD_TYPE_SELECT,
    CustomFieldTypeChoices.TYPE_MULTISELECT: FIELD_TYPE_MULTISELECT,
    CustomFieldTypeChoices.TYPE_OBJECT: FIELD_TYPE_OBJECT,
    CustomFieldTypeChoices.TYPE_MULTIOBJECT: FIELD_TYPE_MULTIOBJECT,
    CustomObjectFieldTypeChoices.TYPE_ARRAY: FIELD_TYPE_ARRAY,
    CustomObjectFieldTypeChoices.TYPE_COLOR: FIELD_TYPE_COLOR,
    CustomObjectFieldTypeChoices.TYPE_MAC_ADDRESS: FIELD_TYPE_MAC_ADDRESS,
    CustomObjectFieldTypeChoices.TYPE_COORDINATES: FIELD_TYPE_COORDINATES,
}

SCHEMA_TYPE_TO_CHOICES = {v: k for k, v in CHOICES_TO_SCHEMA_TYPE.items()}

# ── related_object_type encoding ─────────────────────────────────────────────
# Built-in NetBox objects:  "dcim/device"  (app_label/model)
# Custom Object Types:      "custom-objects/circuit"  (using the COT slug)
CUSTOM_OBJECTS_APP_LABEL_SLUG = 'custom-objects'

# ── Field attribute defaults ─────────────────────────────────────────────────
# Attributes that match these defaults MAY be omitted from the schema document.
# The importer applies them when a key is absent.
FIELD_DEFAULTS = {
    # label resolves to name.replace("_", " ").capitalize() at runtime. Importer must implement this same logic.
    # An empty or absent label means "derive from name".
    'label': '',
    'description': '',
    'group_name': '',
    'primary': False,
    'required': False,
    'unique': False,
    'default': None,
    'weight': 100,
    'search_weight': 500,
    'filter_logic': 'loose',
    'ui_visible': 'always',
    'ui_editable': 'yes',
    'is_cloneable': False,
    'deprecated': False,
    'deprecated_since': '',
    'scheduled_removal': '',
    # type-specific defaults
    'validation_regex': '',
    'validation_minimum': None,
    'validation_maximum': None,
    'related_object_filter': None,
    'related_name': '',
    'on_delete_behavior': 'set_null',
    'is_polymorphic': False,
    'array_element_type': '',
    'array_tuple_size': None,
    'array_min_length': None,
    'array_max_length': None,
    # related_object_types has no scalar default (M2M list); absence means []
}

# ── Field groups by type ─────────────────────────────────────────────────────
# Which type-specific attributes are valid for each field type.
# Used by the exporter to omit irrelevant keys and by the JSON Schema.
# Note: The exporter should use FIELD_TYPE_ATTRS to drop irrelevant keys inherited from field_base.
FIELD_TYPE_ATTRS = {
    FIELD_TYPE_TEXT: {'validation_regex'},
    FIELD_TYPE_LONGTEXT: {'validation_regex'},
    FIELD_TYPE_INTEGER: {'validation_minimum', 'validation_maximum'},
    FIELD_TYPE_DECIMAL: {'validation_minimum', 'validation_maximum'},
    FIELD_TYPE_BOOLEAN: set(),
    FIELD_TYPE_DATE: set(),
    FIELD_TYPE_DATETIME: set(),
    FIELD_TYPE_URL: set(),
    FIELD_TYPE_JSON: set(),
    FIELD_TYPE_COLOR: set(),
    FIELD_TYPE_MAC_ADDRESS: set(),
    FIELD_TYPE_COORDINATES: set(),
    FIELD_TYPE_SELECT: {'choice_set'},
    FIELD_TYPE_MULTISELECT: {'choice_set'},
    FIELD_TYPE_OBJECT: {
        'is_polymorphic',
        'related_object_type',
        'related_object_types',
        'related_object_filter',
        'related_name',
        'on_delete_behavior',
    },
    FIELD_TYPE_MULTIOBJECT: {
        'is_polymorphic',
        'related_object_type',
        'related_object_types',
        'related_object_filter',
        'related_name',
    },
    FIELD_TYPE_ARRAY: {
        'array_element_type',
        'array_tuple_size',
        'array_min_length',
        'array_max_length',
        'validation_regex',
        'validation_minimum',
        'validation_maximum',
    },
}

# ── Field base attributes ─────────────────────────────────────────────────────
# Scalar attributes shared by all field types; compared by the comparator and
# applied by the executor.  Does NOT include 'name' or 'type' — those are
# handled separately by both modules.
FIELD_BASE_ATTRS = (
    'label',
    'description',
    'group_name',
    'primary',
    'required',
    'unique',
    'default',
    'weight',
    'search_weight',
    'filter_logic',
    'ui_visible',
    'ui_editable',
    'is_cloneable',
    'deprecated',
    'deprecated_since',
    'scheduled_removal',
)


def field_attr_default(attr, schema_type):
    """The value a field of *schema_type* has for *attr* when the document leaves it out."""
    # Validation sets a coordinates field's search weight to 0: it has no single column to index.
    if attr == 'search_weight' and schema_type == FIELD_TYPE_COORDINATES:
        return 0
    return FIELD_DEFAULTS.get(attr)


def normalize_field_attr(attr, schema_type, value):
    """*value* for a field of *schema_type*'s *attr*, as validating the field stores it."""
    if attr == 'search_weight' and schema_type == FIELD_TYPE_COORDINATES:
        return 0
    if attr == 'default' and schema_type == FIELD_TYPE_MAC_ADDRESS and value is not None:
        try:
            return str(MACAddressField().to_python(value))
        except ValidationError:
            return value  # rejected when the field is validated
    return value


def bound_from_document(value):
    """A validation bound from a document (a JSON or YAML number) as the field stores it, a Decimal."""
    if isinstance(value, bool):
        return value  # rejected when the document is validated
    if isinstance(value, float):
        # str() gives the shortest repr, so 0.1 stays 0.1 rather than its binary expansion.
        return Decimal(str(value))
    if isinstance(value, int):
        return Decimal(value)
    return value


def bound_to_document(value):
    """A stored validation bound as a document number: 400 rather than 400.0000, and 0.5 rather than "0.5000"."""
    if not isinstance(value, Decimal):
        return value  # None, or a value not yet saved and read back
    if value == value.to_integral_value():
        return int(value)
    return float(value)


# ── Constraint attributes ─────────────────────────────────────────────────────
# Constraints are matched by name. Attributes equal to these defaults MAY be
# omitted from the schema document; a unique constraint requires 'fields' (a list
# of field ids), and a check constraint requires 'rule'.
CONSTRAINT_DEFAULTS = {
    'type': 'unique',
    'case_insensitive': False,
    'nulls_distinct': True,
    'condition': [],
    'rule': [],
    'error_message': '',
    'description': '',
}

# Attributes compared by the comparator and applied by the executor, besides 'name'.
CONSTRAINT_ATTRS = (
    'type',
    'fields',
    'case_insensitive',
    'nulls_distinct',
    'condition',
    'rule',
    'error_message',
    'description',
)
