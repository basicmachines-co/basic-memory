"""One tree-only YAML policy for note metadata and schema frontmatter."""

import re
from typing import Any, override

import yaml
from frontmatter.default_handlers import YAMLHandler
from yaml.events import AliasEvent
from yaml.nodes import Node

_SURROGATE = re.compile("[\ud800-\udfff]")


class SimpleSafeLoader(yaml.SafeLoader):
    """Reject aliases and merge keys before construction can expand a graph."""

    @override
    def compose_node(self, parent: Node | None, index: object) -> Node:
        if self.check_event(AliasEvent):
            raise yaml.YAMLError("YAML aliases are not supported in note frontmatter")
        node = super().compose_node(parent, index)
        if node.tag == "tag:yaml.org,2002:merge":
            raise yaml.YAMLError("YAML merge keys are not supported in note frontmatter")
        return node

    @override
    def construct_scalar(self, node: Node) -> Any:
        value = super().construct_scalar(node)
        if not isinstance(value, str) or not _SURROGATE.search(value):
            return value
        # Trigger: a JSON-style escape such as "\ud83d\ude80" for an emoji.
        # Why: PyYAML's Python scanner keeps the two halves as separate code points,
        #      which cannot be encoded as UTF-8 and fail later at the database.
        # Outcome: join each pair into the character it names; a half with no
        #          partner names no character, so the block is not valid frontmatter.
        try:
            return value.encode("utf-16", "surrogatepass").decode("utf-16")
        except UnicodeDecodeError as error:
            raise yaml.YAMLError("Frontmatter contains half of a surrogate pair escape") from error


class SimpleSafeDumper(yaml.SafeDumper):
    """Write repeated values independently, without introducing YAML aliases."""

    @override
    def ignore_aliases(self, data: object) -> bool:
        return True


class SimpleYamlHandler(YAMLHandler):
    """Apply the same mandatory loader policy through python-frontmatter."""

    @override
    def load(self, fm: str, **kwargs: object) -> Any:
        return yaml.load(fm, Loader=SimpleSafeLoader)
