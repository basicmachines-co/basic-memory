"""Note YAML is a tree: aliases and merge keys are unsupported (#1892)."""

from pathlib import Path

import frontmatter
import pytest
import yaml

from basic_memory.file_utils import ParseError, dump_frontmatter, parse_frontmatter
from basic_memory.markdown.entity_parser import EntityParser
from basic_memory.mcp.note_reads import parse_opening_frontmatter
from basic_memory.okf.validation import parse_document


GRAPH_YAML = [
    "tags: &shared [one, two]\nother: *shared\n",
    "tags: &cycle [*cycle]\n",
    "metadata:\n  <<: {status: private}\n",
    "metadata: {<<: [{status: one}, {status: two}]}\n",
]


@pytest.mark.parametrize("metadata", GRAPH_YAML, ids=["alias", "cycle", "merge", "merge-list"])
def test_core_frontmatter_refuses_yaml_graph_syntax(metadata: str):
    content = f"---\n{metadata}---\nBody\n"
    with pytest.raises(ParseError, match="aliases|merge"):
        parse_frontmatter(content)


@pytest.mark.parametrize("metadata", GRAPH_YAML, ids=["alias", "cycle", "merge", "merge-list"])
def test_okf_frontmatter_refuses_yaml_graph_syntax(metadata: str):
    with pytest.raises(ValueError, match="aliases|merge"):
        parse_document(f"---\n{metadata}---\nBody\n")


@pytest.mark.parametrize("metadata", GRAPH_YAML, ids=["alias", "cycle", "merge", "merge-list"])
def test_read_frontmatter_preserves_unsupported_yaml_as_body(metadata: str):
    content = f"---\n{metadata}---\nBody\n"
    body, parsed = parse_opening_frontmatter(content)
    assert body == content
    assert parsed is None


@pytest.mark.asyncio
async def test_entity_parser_marks_cyclic_frontmatter_malformed(tmp_path: Path):
    content = "---\ntags: &cycle [*cycle]\n---\nBody\n"
    parsed = await EntityParser(base_path=tmp_path).parse_markdown_content(
        tmp_path / "note.md", content
    )
    assert parsed.frontmatter_state == "malformed"
    assert parsed.content is not None
    assert "tags: &cycle [*cycle]" in parsed.content


def test_literal_yaml_markers_remain_plain_data():
    metadata = parse_frontmatter('---\n"<<": literal\ntext: "*not-an-alias &not-an-anchor"\n---\n')
    assert metadata == {"<<": "literal", "text": "*not-an-alias &not-an-anchor"}


def test_frontmatter_writer_does_not_emit_aliases_for_shared_values():
    shared = ["one", "two"]
    post = frontmatter.Post("Body")
    post.metadata.update({"tags": shared, "other": shared})
    rendered = dump_frontmatter(post)
    assert not any(
        isinstance(token, yaml.AliasToken) for token in yaml.scan(rendered.split("---")[1])
    )
    assert parse_frontmatter(rendered) == {"tags": shared, "other": shared}


# A JSON-style escape for an emoji: two \u escapes, one for each half of a surrogate pair.
ROCKET_ESCAPE = "\\ud83d\\ude80"


def test_core_frontmatter_reads_a_surrogate_pair_escape_as_its_character():
    content = f'---\ntitle: "Launch {ROCKET_ESCAPE}"\n---\nBody\n'

    assert parse_frontmatter(content) == {"title": "Launch \U0001f680"}


def test_core_frontmatter_refuses_half_a_surrogate_pair():
    content = '---\ntitle: "Launch \\ud83d"\n---\nBody\n'

    with pytest.raises(ParseError, match="surrogate"):
        parse_frontmatter(content)


@pytest.mark.asyncio
async def test_entity_parser_indexes_a_note_with_a_surrogate_pair_escape(tmp_path: Path):
    # The classifier accepted this block while libyaml, the library default,
    # refused it, so the parse raised instead of indexing the note.
    content = f'---\ntitle: "Launch {ROCKET_ESCAPE}"\ntype: note\n---\n\n# Body\n'

    entity = await EntityParser(tmp_path).parse_markdown_content(tmp_path / "launch.md", content)

    assert entity.frontmatter.title == "Launch \U0001f680"
    assert entity.frontmatter_state == "present"
    assert entity.content is not None
    assert entity.content.strip() == "# Body"
    # The title must be storable: lone surrogates cannot be encoded.
    entity.frontmatter.title.encode("utf-8")


@pytest.mark.asyncio
async def test_entity_parser_treats_half_a_surrogate_pair_as_malformed(tmp_path: Path):
    content = '---\ntitle: "Launch \\ud83d"\n---\n\n# Body\n'

    entity = await EntityParser(tmp_path).parse_markdown_content(tmp_path / "launch.md", content)

    assert entity.frontmatter_state == "malformed"
    assert entity.frontmatter.title == "launch"
