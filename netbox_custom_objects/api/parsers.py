import copy
import math
import re

import yaml
from rest_framework.exceptions import ParseError
from rest_framework.parsers import BaseParser

_BOOL_TAG = 'tag:yaml.org,2002:bool'


class _StrictBoolLoader(yaml.SafeLoader):
    """
    SafeLoader variant that only resolves the literal tokens ``true``/``false``
    (any case) as booleans, instead of PyYAML's default YAML 1.1 behaviour of
    also treating ``yes``/``no``/``on``/``off`` as booleans (the "Norway
    problem"). Without this, an unquoted schema value like ``no`` would be
    silently coerced to ``False`` rather than kept as the string "no".

    Also rejects .inf and .nan, which JSON can't express either.

    And rejects anchors/aliases outright: schema documents have no legitimate
    use for them, and without this an anchor/alias bomb could expand in memory
    at parse time, before _validate_schema_doc() ever sees the result.
    """

    def compose_node(self, parent, index):
        if self.check_event(yaml.events.AliasEvent):
            event = self.peek_event()
            raise yaml.composer.ComposerError(
                None, None, 'YAML anchors/aliases are not permitted in schema documents', event.start_mark
            )
        return super().compose_node(parent, index)

    def construct_yaml_float(self, node):
        # .inf and .nan have no JSON equivalent, and no use as a schema value.
        value = super().construct_yaml_float(node)
        if not math.isfinite(value):
            raise yaml.constructor.ConstructorError(
                None, None, 'Infinite and NaN numbers are not permitted in schema documents', node.start_mark
            )
        return value


_StrictBoolLoader.yaml_implicit_resolvers = {
    key: [item for item in resolvers if item[0] != _BOOL_TAG]
    for key, resolvers in copy.deepcopy(yaml.SafeLoader.yaml_implicit_resolvers).items()
}
_StrictBoolLoader.add_constructor('tag:yaml.org,2002:float', _StrictBoolLoader.construct_yaml_float)
_StrictBoolLoader.add_implicit_resolver(
    _BOOL_TAG,
    re.compile(r'^(?:true|True|TRUE|false|False|FALSE)$'),
    list('tTfF'),
)


class YAMLParser(BaseParser):
    """Parses YAML request bodies for the schema preview/apply endpoints (#665)."""

    media_type = 'application/yaml'

    def parse(self, stream, media_type=None, parser_context=None):
        try:
            data = yaml.load(stream, Loader=_StrictBoolLoader)
        except yaml.YAMLError as exc:
            raise ParseError(f'YAML parse error: {exc}')
        if data is None:
            # Covers both an empty body and an explicit YAML `null` document --
            # yaml.load() can't tell them apart, and neither is ever a valid
            # schema/apply body (both endpoints require a mapping). Matches
            # JSONParser, which also raises ParseError (400) for an empty body.
            raise ParseError('YAML parse error: request body must be a mapping (object), not null or empty.')
        return data
