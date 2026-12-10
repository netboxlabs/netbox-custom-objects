import re

# Matches the generated model name produced by CustomObjectType.get_table_model_name().
# Capturing group 1 is the numeric COT id.
TABLE_MODEL_RE = re.compile(r'^table(\d+)model$', re.IGNORECASE)

# Models which do not support change logging, but whose database tables
# must be replicated for each branch to ensure proper functionality
INCLUDE_MODELS = (
    'dcim.cablepath',
    'extras.cachedvalue',
)

APP_LABEL = 'netbox_custom_objects'

# Column sizes shared by the model, serializer and form layers, so every layer
# accepts exactly the values the database can store. Decimal precision matches
# NetBox's custom fields (issue #769).
DECIMAL_MAX_DIGITS = 16
DECIMAL_PLACES = 4
# Array elements of type decimal are stored with less precision than decimal fields.
ARRAY_DECIMAL_MAX_DIGITS = 8
ARRAY_DECIMAL_PLACES = 2
# A field's minimum and maximum values: 4 decimal places, as in core, and wide enough
# for any whole-number limit an integer field's bigint column can hold.
VALIDATION_BOUND_MAX_DIGITS = 23
VALIDATION_BOUND_DECIMAL_PLACES = 4
# Digits a fractional limit may have, so a document number (a float) holds it exactly.
VALIDATION_BOUND_FRACTIONAL_DIGITS = 15
CHOICE_VALUE_MAX_LENGTH = 100
URL_MAX_LENGTH = 200
URL_TITLE_MAX_LENGTH = 200

# Convention for config-context aggregation (issue #98): a single, non-polymorphic
# OBJECT field named as the key and pointing at the given (app_label, model) feeds the
# matching ConfigContext assignment dimension read by
# ConfigContextQuerySet.get_for_object(). Region / site-group / tenant-group /
# cluster-type / cluster-group are derived from site/tenant/cluster and need no field.
CONFIG_CONTEXT_DIMENSION_FIELDS = {
    'site': ('dcim', 'site'),
    'tenant': ('tenancy', 'tenant'),
    'role': ('dcim', 'devicerole'),
    'platform': ('dcim', 'platform'),
    'location': ('dcim', 'location'),
    'device_type': ('dcim', 'devicetype'),
    'cluster': ('virtualization', 'cluster'),
}

# Field names that are reserved and cannot be used for custom object fields: attributes
# every custom object has, names its REST API serializer and GraphQL type use (such as
# url, display and changelog_message), and the query parameters, filters and filterset
# methods of a type's list views and REST API, which a filter for the field would replace.
# Keep in alphabetical order for ease of reading error message.
RESERVED_FIELD_NAMES = [
    '_meta',
    '_state',
    'DoesNotExist',
    'MultipleObjectsReturned',
    'add_tags',
    'bookmarks',
    'brief',
    'changelog',
    'changelog_message',
    'class_type',
    'clean',
    'clone',
    'contacts',
    'created',
    'created_by_request',
    'custom_field_data',
    'custom_object_type',
    'custom_object_type_id',
    'delete',
    'display',
    'embedded',
    'empty_values',
    'export',
    'fields',
    'filter',
    'filter_id',
    'filter_owner_group_id',
    'format',
    'full_clean',
    'get_absolute_url',
    'get_config_context',
    'get_filters',
    'get_queryset',
    'get_url',
    'id',
    'images',
    'is_type_of',
    'jobs',
    'journal_entries',
    'last_updated',
    'limit',
    'local_context_data',
    'model',
    'modified_by_request',
    'objects',
    'offset',
    'omit',
    'ordering',
    'owner',
    'owner_group',
    'owner_group_id',
    'owner_id',
    'page',
    'per_page',
    'pk',
    'q',
    'refresh_from_db',
    'remove_tags',
    'save',
    'search',
    'serialize_object',
    'snapshot',
    'sort',
    'start',
    'subscriptions',
    'tag',
    'tag_id',
    'tags',
    'to_objectchange',
    'updated_by_request',
    'url',
]

# Search weight for a custom object's rendered display_expression (see CustomObject._display).
# Matches the weight NetBox gives primary names, e.g. Site.name.
DISPLAY_EXPRESSION_SEARCH_WEIGHT = 100
