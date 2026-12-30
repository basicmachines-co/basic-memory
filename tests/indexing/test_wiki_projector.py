"""Deterministic Wiki Projector contract and byte-output tests."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path, PurePosixPath
import re

import frontmatter
from markdown_it import MarkdownIt

import pytest

from basic_memory.indexing.wiki_projector import (
    USER_DOCUMENT_REASON,
    WikiChangeOperation,
    WikiProjectionConflict,
    WikiProjectionDelete,
    WikiProjectionReason,
    WikiProjectionRequest,
    WikiProjectionPlan,
    WikiProjectionResult,
    WikiProjectionSnapshot,
    WikiProjectionState,
    WIKI_PROJECTOR_VERSION,
    WikiReservedDocument,
    WikiScopeCollision,
    WikiSkippedSource,
    WikiSourceChange,
    WikiSourceNote,
    WIKI_LOG_ENTRY_LIMIT,
    affected_wiki_scopes,
    is_projector_document,
    plan_wiki_folder_creation,
    plan_wiki_projection,
    repeats_log_entry,
    wiki_source_path_problem,
)
from basic_memory.markdown.entity_parser import EntityParser
from basic_memory.markdown.utils import schema_to_markdown
from basic_memory.schemas.base import Entity as EntitySchema
from basic_memory.yaml_policy import SimpleYamlHandler

ACCEPTED_AT = datetime(2026, 8, 29, 18, 30, tzinfo=timezone.utc)


def _request(
    *,
    position: int = 3,
    reason: WikiProjectionReason = WikiProjectionReason.accepted_note,
    scopes: tuple[str, ...] = ("guides",),
) -> WikiProjectionRequest:
    return WikiProjectionRequest(
        project_id="project-88",
        through_partition_position=position,
        projector_version=WIKI_PROJECTOR_VERSION,
        reason=reason,
        requested_scopes=scopes,
    )


def _snapshot(
    *,
    output_watermark: int = 2,
    materialized: bool = True,
    reserved_documents: tuple[WikiReservedDocument, ...] = (),
) -> WikiProjectionSnapshot:
    return WikiProjectionSnapshot(
        project_id="project-88",
        project_name="Project 88",
        source_partition_position=3,
        current_output_watermark=output_watermark,
        source_accepted_at=ACCEPTED_AT,
        notes=(
            WikiSourceNote(
                path="overview.md",
                permalink="overview",
                title="Overview",
                note_type="Note",
                checksum="overview-checksum",
            ),
            WikiSourceNote(
                path="guides/setup.md",
                permalink="guides/setup",
                title="Setup",
                note_type="Guide",
                checksum="setup-checksum",
            ),
            WikiSourceNote(
                path="guides/deep/details.md",
                permalink="guides/deep/details",
                title="Details",
                note_type="Guide",
                checksum="details-checksum",
            ),
        ),
        changes=(
            WikiSourceChange(
                partition_position=3,
                operation=WikiChangeOperation.updated,
                path="guides/setup.md",
                permalink="guides/setup",
                title="Setup",
                accepted_at=ACCEPTED_AT,
                materialized=materialized,
                source="web",
            ),
        ),
        reserved_documents=reserved_documents,
    )


def _reserved(path: str, content: bytes, *, owned: bool = True) -> WikiReservedDocument:
    return WikiReservedDocument(
        path=path,
        checksum=sha256(content).hexdigest(),
        content=content,
        projector_owned=owned,
    )


def _assert_scope_collision_skipped(plan: WikiProjectionPlan, spellings: tuple[str, ...]) -> None:
    """A portable-path collision is reported on the result and never projected."""
    assert plan.result.scope_collisions == (WikiScopeCollision(scopes=spellings),)
    assert plan.result.warnings == (WikiScopeCollision(scopes=spellings).message,)
    assert plan.result.state is WikiProjectionState.current
    assert plan.result.output_watermark == plan.request.through_partition_position
    written = {write.path: write.content.decode() for write in plan.writes}
    assert "index.md" in written
    for spelling in spellings:
        assert not any(path.startswith(f"{spelling}/") for path in written)
        assert not any(f"[[{spelling}/index|" in content for content in written.values())


def test_affected_scopes_include_root_and_move_ancestors() -> None:
    assert affected_wiki_scopes("guides/old/setup.md", "reference/new/setup.md") == (
        "",
        "guides",
        "guides/old",
        "reference",
        "reference/new",
    )


def test_affected_scopes_ignore_missing_paths() -> None:
    assert affected_wiki_scopes(None) == ("",)


def test_projection_request_rejects_invalid_contract_fields() -> None:
    request = _request()

    with pytest.raises(ValueError, match="requires a project_id"):
        replace(request, project_id=" ")
    with pytest.raises(ValueError, match="cannot be negative"):
        replace(request, through_partition_position=-1)
    with pytest.raises(ValueError, match="requires projector_version wiki/1.0.0"):
        replace(request, projector_version=" ")
    with pytest.raises(ValueError, match="requires projector_version wiki/1.0.0"):
        replace(request, projector_version="wiki/2.0.0")


def test_projection_request_normalizes_and_deduplicates_scopes() -> None:
    request = _request(scopes=("guides\\deep", "guides/deep", ""))

    assert request.requested_scopes == ("", "guides/deep")


@pytest.mark.parametrize(
    "scope",
    (
        "bad|scope",
        "bad::scope",
        "bad\nscope",
        "bad\x00scope",
        "bad\x01scope",
        "bad\x7fscope",
        "bad:scope",
        "CON",
        "guides/trailing.",
        " guides",
        "guides ",
    ),
)
def test_projection_request_rejects_nonportable_scopes(scope: str) -> None:
    with pytest.raises(ValueError, match="Wiki (path|scope)"):
        _request(scopes=(scope,))


def test_source_note_rejects_missing_metadata() -> None:
    note = WikiSourceNote(
        path="note.md",
        permalink="note",
        title="Note",
        note_type="Note",
        checksum="checksum",
    )

    with pytest.raises(ValueError, match="requires a title"):
        replace(note, title=" ")
    with pytest.raises(ValueError, match="requires a note_type"):
        replace(note, note_type=" ")
    with pytest.raises(ValueError, match="requires a checksum"):
        replace(note, checksum=" ")
    with pytest.raises(ValueError, match="requires a canonical permalink"):
        replace(note, permalink=" ")
    with pytest.raises(ValueError, match="unsafe canonical permalink"):
        replace(note, permalink="bad|target")


@pytest.mark.parametrize(
    "path",
    (
        "bad?/note.md",
        "bad\x01/note.md",
        "bad\x7f/note.md",
        "NUL/note.md",
        "trailing./note.md",
        " note.md",
        "note.md ",
    ),
)
def test_source_note_rejects_nonportable_path_components(path: str) -> None:
    with pytest.raises(ValueError, match="Wiki (path|note path|scope)"):
        WikiSourceNote(
            path=path,
            permalink="note",
            title="Note",
            note_type="Note",
            checksum="checksum",
        )


@pytest.mark.parametrize("path", ("index.md/note.md", "guides/LOG.md/note.md"))
def test_source_note_rejects_reserved_wiki_directory_components(path: str) -> None:
    with pytest.raises(ValueError, match="reserved Wiki directory name"):
        WikiSourceNote(
            path=path,
            permalink="note",
            title="Note",
            note_type="Note",
            checksum="checksum",
        )


@pytest.mark.parametrize("scope", ("index.md", "guides/LOG.md"))
def test_request_rejects_reserved_wiki_directory_scopes(scope: str) -> None:
    with pytest.raises(ValueError, match="reserved Wiki directory name"):
        _request(scopes=(scope,))


def test_source_change_rejects_invalid_contract_fields() -> None:
    change = WikiSourceChange(
        partition_position=1,
        operation=WikiChangeOperation.updated,
        path="note.md",
        permalink="note",
        title="Note",
        accepted_at=ACCEPTED_AT,
        materialized=True,
        source="web",
    )

    with pytest.raises(ValueError, match="position must be positive"):
        replace(change, partition_position=0)
    with pytest.raises(ValueError, match="requires a title"):
        replace(change, title=" ")
    with pytest.raises(ValueError, match="requires a canonical permalink"):
        replace(change, permalink=" ")
    with pytest.raises(ValueError, match="unsafe canonical permalink"):
        replace(change, permalink="bad|target")
    with pytest.raises(ValueError, match="timezone-aware"):
        replace(change, accepted_at=ACCEPTED_AT.replace(tzinfo=None))
    with pytest.raises(ValueError, match="requires a source"):
        replace(change, source=" ")


def test_source_change_normalizes_previous_path() -> None:
    change = WikiSourceChange(
        partition_position=1,
        operation=WikiChangeOperation.moved,
        path="new/note.md",
        permalink="new/note",
        previous_path="old\\note.md",
        title="Note",
        accepted_at=ACCEPTED_AT,
        materialized=True,
        source="web",
    )

    assert change.previous_path == "old/note.md"


def test_reserved_document_requires_a_reserved_path_and_checksum() -> None:
    with pytest.raises(ValueError, match="non-reserved path"):
        _reserved("note.md", b"content")
    with pytest.raises(ValueError, match="requires a checksum"):
        WikiReservedDocument(
            path="index.md",
            checksum=" ",
            content=b"content",
            projector_owned=True,
        )


def test_snapshot_rejects_invalid_contract_fields() -> None:
    snapshot = _snapshot()

    with pytest.raises(ValueError, match="requires a project_id"):
        replace(snapshot, project_id=" ")
    with pytest.raises(ValueError, match="requires a project_name"):
        replace(snapshot, project_name=" ")
    with pytest.raises(ValueError, match="source position cannot be negative"):
        replace(snapshot, source_partition_position=-1)
    with pytest.raises(ValueError, match="cannot be negative"):
        replace(snapshot, current_output_watermark=-1)
    with pytest.raises(ValueError, match="timezone-aware"):
        replace(snapshot, source_accepted_at=ACCEPTED_AT.replace(tzinfo=None))


def test_snapshot_rejects_duplicate_note_paths_and_change_positions() -> None:
    snapshot = _snapshot()

    with pytest.raises(ValueError, match="duplicate source note paths"):
        replace(snapshot, notes=(snapshot.notes[0], snapshot.notes[0]))
    with pytest.raises(ValueError, match="unique partition positions"):
        replace(snapshot, changes=(snapshot.changes[0], snapshot.changes[0]))


def test_snapshot_rejects_case_folded_duplicate_reserved_paths() -> None:
    lower = _reserved("guides/index.md", b"lower")
    upper = _reserved("guides/Index.md", b"upper")

    with pytest.raises(ValueError, match="duplicate reserved document paths"):
        replace(_snapshot(), reserved_documents=(lower, upper))


@pytest.mark.parametrize(
    ("first_scope", "second_scope"),
    (("Foo", "foo"), ("caf\u00e9", "cafe\u0301")),
)
def test_projection_skips_nonportable_duplicate_scopes(
    first_scope: str,
    second_scope: str,
) -> None:
    snapshot = replace(
        _snapshot(),
        notes=(
            WikiSourceNote(
                path=f"{first_scope}/one.md",
                permalink=f"{first_scope}/one",
                title="One",
                note_type="Note",
                checksum="one-checksum",
            ),
            WikiSourceNote(
                path=f"{second_scope}/two.md",
                permalink=f"{second_scope}/two",
                title="Two",
                note_type="Note",
                checksum="two-checksum",
            ),
        ),
    )

    plan = plan_wiki_projection(
        _request(reason=WikiProjectionReason.manual_rebuild, scopes=()),
        snapshot,
    )

    _assert_scope_collision_skipped(plan, tuple(sorted((first_scope, second_scope))))


def test_snapshot_rejects_unicode_normalized_duplicate_reserved_paths() -> None:
    composed = _reserved("caf\u00e9/index.md", b"composed")
    decomposed = _reserved("cafe\u0301/index.md", b"decomposed")

    with pytest.raises(ValueError, match="duplicate reserved document paths"):
        replace(_snapshot(), reserved_documents=(composed, decomposed))


def test_projection_rejects_scope_that_collides_with_source_note_path() -> None:
    with pytest.raises(ValueError, match="collides with an existing source note path"):
        plan_wiki_projection(_request(scopes=("overview.md",)), _snapshot())


def test_projection_result_reports_updating_when_output_lags_source() -> None:
    result = WikiProjectionResult(
        source_watermark=3,
        output_watermark=2,
        created=0,
        updated=0,
        unchanged=0,
        conflicts=(),
        warnings=(),
        pending_materialization=(),
    )

    assert result.state == WikiProjectionState.updating


def test_projection_rejects_mismatched_project_and_stale_request() -> None:
    with pytest.raises(ValueError, match="project_id differ"):
        plan_wiki_projection(_request(), replace(_snapshot(), project_id="other"))
    with pytest.raises(ValueError, match="older than"):
        plan_wiki_projection(_request(position=2), _snapshot(output_watermark=3))


def test_projection_renders_root_and_affected_directory_indexes_and_logs() -> None:
    plan = plan_wiki_projection(_request(), _snapshot())

    assert [write.path for write in plan.writes] == [
        "guides/index.md",
        "guides/log.md",
        "index.md",
        "log.md",
    ]
    rendered = {write.path: write.content.decode() for write in plan.writes}
    assert "[[guides/deep/index|Deep]]" in rendered["guides/index.md"]
    assert "[[guides/setup|Setup]]" in rendered["guides/index.md"]
    assert "[[guides/index|Guides]]" in rendered["index.md"]
    assert "[[overview|Overview]]" in rendered["index.md"]
    assert "Updated [[guides/setup|Setup]]" in rendered["guides/log.md"]
    assert "bm_parse_semantics" not in rendered["index.md"]
    assert "bm_parse_semantics" not in rendered["guides/index.md"]
    assert "bm_parse_semantics: false" in rendered["log.md"]
    assert "bm_parse_semantics: false" in rendered["guides/log.md"]
    assert 'permalink: "index"' in rendered["index.md"]
    assert 'permalink: "guides/log"' in rendered["guides/log.md"]
    assert plan.result.source_watermark == 3
    assert plan.result.output_watermark == 3
    assert plan.result.created == 4
    assert plan.result.state == WikiProjectionState.current


@pytest.mark.asyncio
async def test_projected_index_links_become_relations_and_logs_stay_graph_silent(
    tmp_path: Path,
) -> None:
    plan = plan_wiki_projection(_request(), _snapshot())
    rendered = {write.path: write.content.decode() for write in plan.writes}
    parser = EntityParser(tmp_path)

    guides_index = await parser.parse_markdown_content(
        tmp_path / "guides" / "index.md", rendered["guides/index.md"]
    )
    guides_log = await parser.parse_markdown_content(
        tmp_path / "guides" / "log.md", rendered["guides/log.md"]
    )

    # Targets keep the wikilink alias; the link resolver strips it at resolution time.
    assert {relation.target for relation in guides_index.relations} == {
        "guides/deep/index|Deep",
        "guides/setup|Setup",
    }
    assert guides_log.relations == []


def test_requested_empty_folder_links_parent_indexes() -> None:
    snapshot = WikiProjectionSnapshot(
        project_id="project-88",
        project_name="Project 88",
        source_partition_position=0,
        current_output_watermark=0,
        source_accepted_at=ACCEPTED_AT,
        notes=(),
        changes=(),
    )

    plan = plan_wiki_folder_creation(
        _request(
            position=0,
            reason=WikiProjectionReason.folder_created,
            scopes=("guides/setup",),
        ),
        snapshot,
    )

    rendered = {write.path: write.content.decode() for write in plan.writes}
    assert "[[guides/index|Guides]]" in rendered["index.md"]
    assert "[[guides/setup/index|Setup]]" in rendered["guides/index.md"]
    assert "No concepts have been projected" in rendered["guides/setup/index.md"]


def test_queued_folder_creation_cannot_resurrect_a_missing_scope() -> None:
    snapshot = WikiProjectionSnapshot(
        project_id="project-88",
        project_name="Project 88",
        source_partition_position=0,
        current_output_watermark=0,
        source_accepted_at=ACCEPTED_AT,
        notes=(),
        changes=(),
    )

    plan = plan_wiki_projection(
        _request(
            position=0,
            reason=WikiProjectionReason.folder_created,
            scopes=("guides/setup",),
        ),
        snapshot,
    )

    assert {write.path for write in plan.writes} == {"index.md", "log.md"}
    assert all(not write.path.startswith("guides/") for write in plan.writes)


def test_incremental_projection_preserves_existing_empty_folder_links() -> None:
    empty_snapshot = WikiProjectionSnapshot(
        project_id="project-88",
        project_name="Project 88",
        source_partition_position=0,
        current_output_watermark=0,
        source_accepted_at=ACCEPTED_AT,
        notes=(),
        changes=(),
    )
    initial = plan_wiki_folder_creation(
        _request(
            position=0,
            reason=WikiProjectionReason.folder_created,
            scopes=("guides/setup",),
        ),
        empty_snapshot,
    )
    overview = WikiSourceNote(
        path="overview.md",
        permalink="overview",
        title="Overview",
        note_type="Note",
        checksum="overview-checksum",
    )
    overview_change = WikiSourceChange(
        partition_position=1,
        operation=WikiChangeOperation.created,
        path=overview.path,
        permalink=overview.permalink,
        title=overview.title,
        accepted_at=ACCEPTED_AT,
        materialized=True,
        source="web",
    )
    incremental_snapshot = replace(
        empty_snapshot,
        source_partition_position=1,
        notes=(overview,),
        changes=(overview_change,),
        reserved_documents=tuple(_reserved(write.path, write.content) for write in initial.writes),
    )

    incremental = plan_wiki_projection(
        _request(position=1, scopes=()),
        incremental_snapshot,
    )

    rendered = {write.path: write.content.decode() for write in incremental.writes}
    assert "[[guides/index|Guides]]" in rendered["index.md"]


def test_incremental_projection_skips_case_folded_existing_empty_scope() -> None:
    note = WikiSourceNote(
        path="foo/note.md",
        permalink="foo/note",
        title="Note",
        note_type="Note",
        checksum="note-checksum",
    )
    change = WikiSourceChange(
        partition_position=1,
        operation=WikiChangeOperation.created,
        path=note.path,
        permalink=note.permalink,
        title=note.title,
        accepted_at=ACCEPTED_AT,
        materialized=True,
        source="web",
    )
    snapshot = WikiProjectionSnapshot(
        project_id="project-88",
        project_name="Project 88",
        source_partition_position=1,
        current_output_watermark=0,
        source_accepted_at=ACCEPTED_AT,
        notes=(note,),
        changes=(change,),
        reserved_documents=(_reserved("Foo/index.md", b"# Foo\n"),),
    )

    plan = plan_wiki_projection(_request(position=1, scopes=()), snapshot)

    _assert_scope_collision_skipped(plan, ("Foo", "foo"))


def test_incremental_projection_skips_existing_scope_colliding_with_unchanged_notes() -> None:
    historical_note = WikiSourceNote(
        path="foo/historical.md",
        permalink="foo/historical",
        title="Historical",
        note_type="Note",
        checksum="historical-checksum",
    )
    changed_note = WikiSourceNote(
        path="other/changed.md",
        permalink="other/changed",
        title="Changed",
        note_type="Note",
        checksum="changed-checksum",
    )
    change = WikiSourceChange(
        partition_position=1,
        operation=WikiChangeOperation.updated,
        path=changed_note.path,
        permalink=changed_note.permalink,
        title=changed_note.title,
        accepted_at=ACCEPTED_AT,
        materialized=True,
        source="web",
    )
    snapshot = WikiProjectionSnapshot(
        project_id="project-88",
        project_name="Project 88",
        source_partition_position=1,
        current_output_watermark=0,
        source_accepted_at=ACCEPTED_AT,
        notes=(historical_note, changed_note),
        changes=(change,),
        reserved_documents=(_reserved("Foo/index.md", b"# Foo\n"),),
    )

    plan = plan_wiki_projection(_request(position=1, scopes=()), snapshot)

    _assert_scope_collision_skipped(plan, ("Foo", "foo"))


def test_incremental_projection_rejects_existing_scope_at_source_note_path() -> None:
    note = WikiSourceNote(
        path="foo.md",
        permalink="foo",
        title="Foo",
        note_type="Note",
        checksum="foo-checksum",
    )
    change = WikiSourceChange(
        partition_position=1,
        operation=WikiChangeOperation.created,
        path=note.path,
        permalink=note.permalink,
        title=note.title,
        accepted_at=ACCEPTED_AT,
        materialized=True,
        source="web",
    )
    snapshot = WikiProjectionSnapshot(
        project_id="project-88",
        project_name="Project 88",
        source_partition_position=1,
        current_output_watermark=0,
        source_accepted_at=ACCEPTED_AT,
        notes=(note,),
        changes=(change,),
        reserved_documents=(_reserved("foo.md/index.md", b"# Foo folder\n"),),
    )

    with pytest.raises(ValueError, match="scope collides with an existing source note path"):
        plan_wiki_projection(_request(position=1, scopes=()), snapshot)


def test_incremental_projection_skips_retained_scope_ancestor_collisions() -> None:
    historical_note = WikiSourceNote(
        path="foo/historical.md",
        permalink="foo/historical",
        title="Historical",
        note_type="Note",
        checksum="historical-checksum",
    )
    changed_note = WikiSourceNote(
        path="other/changed.md",
        permalink="other/changed",
        title="Changed",
        note_type="Note",
        checksum="changed-checksum",
    )
    change = WikiSourceChange(
        partition_position=1,
        operation=WikiChangeOperation.updated,
        path=changed_note.path,
        permalink=changed_note.permalink,
        title=changed_note.title,
        accepted_at=ACCEPTED_AT,
        materialized=True,
        source="web",
    )
    snapshot = WikiProjectionSnapshot(
        project_id="project-88",
        project_name="Project 88",
        source_partition_position=1,
        current_output_watermark=0,
        source_accepted_at=ACCEPTED_AT,
        notes=(historical_note, changed_note),
        changes=(change,),
        reserved_documents=(_reserved("Foo/deep/index.md", b"# Deep\n"),),
    )

    plan = plan_wiki_projection(_request(position=1, scopes=()), snapshot)

    _assert_scope_collision_skipped(plan, ("Foo", "foo"))


def test_incremental_projection_materializes_missing_retained_scope_ancestors() -> None:
    note = WikiSourceNote(
        path="other/changed.md",
        permalink="other/changed",
        title="Changed",
        note_type="Note",
        checksum="changed-checksum",
    )
    change = WikiSourceChange(
        partition_position=1,
        operation=WikiChangeOperation.updated,
        path=note.path,
        permalink=note.permalink,
        title=note.title,
        accepted_at=ACCEPTED_AT,
        materialized=True,
        source="web",
    )
    snapshot = WikiProjectionSnapshot(
        project_id="project-88",
        project_name="Project 88",
        source_partition_position=1,
        current_output_watermark=0,
        source_accepted_at=ACCEPTED_AT,
        notes=(note,),
        changes=(change,),
        reserved_documents=(_reserved("foo/deep/index.md", b"# Deep\n"),),
    )

    plan = plan_wiki_projection(_request(position=1, scopes=()), snapshot)

    rendered = {write.path: write.content.decode() for write in plan.writes}
    assert "foo/index.md" in rendered
    assert "[[foo/index|Foo]]" in rendered["index.md"]


def test_projection_bytes_match_the_shared_contract_fixture() -> None:
    fixture_path = (
        Path(__file__).parents[1] / "fixtures" / "wiki_projector" / "basic_projection.json"
    )
    fixture = json.loads(fixture_path.read_text())

    plan = plan_wiki_projection(_request(), _snapshot())

    assert fixture["contract_version"] == plan.request.projector_version
    assert fixture["project_id"] == plan.request.project_id
    assert fixture["through_partition_position"] == plan.request.through_partition_position
    assert fixture["expected_sha256"] == {write.path: write.checksum for write in plan.writes}


def test_projection_is_a_byte_identical_noop_at_the_same_watermark() -> None:
    first = plan_wiki_projection(_request(), _snapshot())
    existing = tuple(_reserved(write.path, write.content) for write in first.writes)

    replay = plan_wiki_projection(
        _request(),
        _snapshot(output_watermark=3, reserved_documents=existing),
    )

    assert replay.writes == ()
    assert replay.unchanged_paths == tuple(write.path for write in first.writes)
    assert replay.result.unchanged == 4
    assert replay.result.state == WikiProjectionState.current


def _saved_as_accepted_note(path: str, content: bytes, *, stamp: tuple[str, str]) -> bytes:
    """Return a rendered page as an accepted note write stores it.

    Hosted projects save each page through the accepted note write path, which
    re-serializes the frontmatter: keys are reordered and values re-quoted.
    `stamp` is the older (generated.at, source_watermark) the page was saved with.
    """
    rendered = content.decode("utf-8")
    metadata, _ = frontmatter.parse(rendered, handler=SimpleYamlHandler())
    older_at, older_watermark = stamp
    rendered = re.sub(r'(?m)^  at: ".*"$', f'  at: "{older_at}"', rendered)
    rendered = re.sub(
        r'(?m)^  source_watermark: ".*"$', f'  source_watermark: "{older_watermark}"', rendered
    )
    page = PurePosixPath(path)
    schema = EntitySchema(
        title=str(metadata["title"]),
        directory="" if page.parent == PurePosixPath(".") else page.parent.as_posix(),
        note_type=str(metadata["type"]),
        content=rendered,
        content_type="text/markdown",
    )
    # The write path copies the page's own `type` onto the schema after validation
    # (`_apply_schema_frontmatter_overrides`), so its casing survives the save.
    schema.note_type = str(metadata["type"])
    return schema_to_markdown(schema, permalink=str(metadata["permalink"])).encode("utf-8")


def test_projection_is_a_noop_against_pages_saved_as_accepted_notes() -> None:
    first = plan_wiki_projection(_request(), _snapshot())
    saved = tuple(
        _reserved(
            write.path,
            _saved_as_accepted_note(write.path, write.content, stamp=("2026-08-28T09:00:00Z", "1")),
        )
        for write in first.writes
    )
    # The saved bytes really differ from the rendered bytes; otherwise this test
    # would only repeat the byte-identical replay above.
    assert all(
        document.content != write.content
        for document, write in zip(saved, first.writes, strict=True)
    )

    replay = plan_wiki_projection(
        _request(),
        _snapshot(output_watermark=3, reserved_documents=saved),
    )

    assert replay.writes == ()
    assert replay.unchanged_paths == tuple(write.path for write in first.writes)
    assert replay.result.unchanged == 4


def test_a_saved_page_whose_listing_changed_is_rewritten() -> None:
    first = plan_wiki_projection(_request(), _snapshot())
    saved = tuple(
        _reserved(
            write.path,
            _saved_as_accepted_note(
                write.path,
                write.content.replace(b"[[guides/setup|Setup]]", b"[[guides/setup|Old Setup]]"),
                stamp=("2026-08-28T09:00:00Z", "1"),
            ),
        )
        for write in first.writes
    )

    replay = plan_wiki_projection(
        _request(),
        _snapshot(output_watermark=3, reserved_documents=saved),
    )

    rewritten = {write.path for write in replay.writes}
    assert rewritten
    assert all(
        b"[[guides/setup|Old Setup]]"
        in next(document.content for document in saved if document.path == path)
        for path in rewritten
    )


def test_full_rebuild_records_unchanged_and_updated_reserved_documents() -> None:
    request = _request(reason=WikiProjectionReason.manual_rebuild, scopes=())
    first = plan_wiki_projection(request, _snapshot())
    first_by_path = {write.path: write for write in first.writes}
    unchanged = first_by_path["index.md"]
    stale = _reserved("log.md", b"stale\n")
    snapshot = _snapshot(
        reserved_documents=(
            _reserved(unchanged.path, unchanged.content),
            stale,
        )
    )

    replay = plan_wiki_projection(request, snapshot)

    assert replay.unchanged_paths == ("index.md",)
    assert replay.result.unchanged == 1
    assert replay.result.updated == 1
    updated_log = next(write for write in replay.writes if write.path == "log.md")
    assert updated_log.expected_checksum == stale.checksum


def test_pending_materialization_defers_all_bytes_without_advancing_output() -> None:
    plan = plan_wiki_projection(_request(), _snapshot(materialized=False))

    assert plan.writes == ()
    assert plan.result.output_watermark == 2
    assert plan.result.pending_materialization == (3,)
    assert plan.result.state == WikiProjectionState.partial


UPDATE = WikiSourceChange(
    partition_position=3,
    operation=WikiChangeOperation.updated,
    path="guides/setup.md",
    permalink="guides/setup",
    title="Setup",
    accepted_at=ACCEPTED_AT,
    materialized=True,
    source="mcp",
)


@pytest.mark.parametrize(
    ("age", "waits"), [(timedelta(minutes=59), True), (timedelta(hours=2), False)]
)
def test_a_file_that_is_never_written_does_not_hold_the_wiki_back(
    age: timedelta, waits: bool
) -> None:
    # One save whose file write never finished kept a project's Wiki from ever updating,
    # and each later save started another run that only waited for it.
    unwritten = replace(
        UPDATE,
        partition_position=2,
        materialized=False,
        accepted_at=ACCEPTED_AT - age,
        title="Unwritten",
    )
    snapshot = _snapshot(output_watermark=1)
    snapshot = replace(snapshot, changes=(unwritten, *snapshot.changes))

    plan = plan_wiki_projection(_request(), snapshot)

    if waits:
        assert plan.result.pending_materialization == (2,)
        assert plan.writes == ()
        return
    assert plan.result.state is WikiProjectionState.current
    assert plan.result.output_watermark == 3
    assert plan.result.warnings == (
        "Wiki left out the updated entry for guides/setup.md: its file has not been written",
    )
    log = next(write.content for write in plan.writes if write.path == "guides/log.md")
    assert b"Unwritten" not in log


@pytest.mark.parametrize(
    ("later", "repeats"),
    [
        (UPDATE, True),
        (replace(UPDATE, title="Renamed"), False),
        (replace(UPDATE, path="guides/moved.md"), False),
        (replace(UPDATE, operation=WikiChangeOperation.deleted), False),
        (replace(UPDATE, accepted_at=ACCEPTED_AT + timedelta(days=1)), False),
        (replace(UPDATE, materialized=False), False),
    ],
)
def test_a_repeated_entry_needs_the_same_note_state_and_day(
    later: WikiSourceChange, repeats: bool
) -> None:
    assert repeats_log_entry(later, UPDATE) is repeats
    assert not repeats_log_entry(later, None)
    assert not repeats_log_entry(later, replace(UPDATE, operation=WikiChangeOperation.created))


def test_a_repeated_entry_changes_no_page() -> None:
    # A host settles a run of repeats without loading the project, so planning the same
    # change must write nothing.
    snapshot = replace(_snapshot(output_watermark=0), changes=(UPDATE,))
    first = plan_wiki_projection(_request(), snapshot)
    repeat = replace(UPDATE, partition_position=4, accepted_at=ACCEPTED_AT + timedelta(minutes=5))

    replay = plan_wiki_projection(
        _request(position=4),
        replace(
            snapshot,
            source_partition_position=4,
            current_output_watermark=3,
            changes=(UPDATE, repeat),
            reserved_documents=tuple(
                _reserved(write.path, write.content) for write in first.writes
            ),
        ),
    )

    assert repeats_log_entry(repeat, UPDATE)
    assert first.writes != ()
    assert replay.writes == ()


def test_a_users_own_index_is_left_alone_and_every_other_page_projects() -> None:
    claimed = _reserved("guides/index.md", b"# User index\n", owned=False)
    baseline = plan_wiki_projection(_request(), _snapshot())

    plan = plan_wiki_projection(
        _request(),
        _snapshot(reserved_documents=(claimed,)),
    )

    # Only the page the person's note occupies is left out; one such note used to
    # refuse the whole plan, which left the project with no Wiki at all.
    written = {write.path for write in plan.writes}
    assert "guides/index.md" not in written
    assert written == {write.path for write in baseline.writes} - {"guides/index.md"}
    assert plan.result.user_documents == (
        WikiProjectionConflict(path="guides/index.md", reason=USER_DOCUMENT_REASON),
    )
    assert plan.result.warnings == (f"Wiki skipped guides/index.md: {USER_DOCUMENT_REASON}",)
    assert plan.result.conflicts == ()
    assert plan.result.output_watermark == 3
    assert plan.result.state == WikiProjectionState.current
    # The parent index does not link to a generated page that was not written.
    root_index = next(write for write in plan.writes if write.path == "index.md")
    assert b"guides/index" not in root_index.content


def test_a_users_own_index_is_not_also_an_identity_collision() -> None:
    claimed = _reserved("guides/index.md", b"# User index\n", owned=False)
    # A runtime that journals every accepted save records the person's note too, and
    # its permalink is the identity a generated guides/index.md would take.
    saved = WikiSourceChange(
        partition_position=2,
        operation=WikiChangeOperation.created,
        path="guides/index.md",
        permalink="guides/index",
        title="User index",
        accepted_at=ACCEPTED_AT,
        materialized=True,
        source="mcp",
    )
    snapshot = _snapshot(reserved_documents=(claimed,))

    plan = plan_wiki_projection(
        _request(),
        replace(snapshot, changes=(saved, *snapshot.changes)),
    )

    assert plan.result.identity_collisions == ()
    assert [document.path for document in plan.result.user_documents] == ["guides/index.md"]
    assert plan.result.state == WikiProjectionState.current
    assert plan.writes


def test_a_users_own_index_matches_case_insensitively() -> None:
    claimed = _reserved("guides/Index.md", b"# User index\n", owned=False)

    plan = plan_wiki_projection(
        _request(),
        _snapshot(reserved_documents=(claimed,)),
    )

    assert "guides/index.md" not in {write.path for write in plan.writes}
    assert [document.path for document in plan.result.user_documents] == ["guides/index.md"]
    assert plan.result.state == WikiProjectionState.current


def test_a_users_own_log_keeps_the_folders_index() -> None:
    claimed = _reserved("guides/log.md", b"# My log\n", owned=False)

    plan = plan_wiki_projection(
        _request(),
        _snapshot(reserved_documents=(claimed,)),
    )

    written = {write.path for write in plan.writes}
    assert "guides/log.md" not in written
    assert "guides/index.md" in written
    assert [document.path for document in plan.result.user_documents] == ["guides/log.md"]


@pytest.mark.parametrize(
    ("path", "content", "owned"),
    [
        ("guides/index.md", None, True),
        # Non-canonical casing is never rewritten, whatever the stamp says.
        ("guides/Index.md", None, False),
        ("guides/notes.md", None, False),
        ("guides/index.md", b"# My own index\n", False),
        ("guides/index.md", b"---\ngenerated:\n  by: Someone Else\n---\n# Index\n", False),
        ("guides/index.md", b"---\n: [unclosed\n---\n", False),
        ("guides/index.md", b"\xff\xfe", False),
    ],
)
def test_a_page_is_the_projectors_by_its_stamp(
    path: str, content: bytes | None, owned: bool
) -> None:
    generated = next(
        write.content
        for write in plan_wiki_projection(_request(), _snapshot()).writes
        if write.path == "guides/index.md"
    )

    assert is_projector_document(path, generated if content is None else content) is owned


def test_projector_only_advance_preserves_complete_projection_bytes() -> None:
    initial_snapshot = _snapshot()
    initial = plan_wiki_projection(
        _request(reason=WikiProjectionReason.manual_rebuild, scopes=()),
        initial_snapshot,
    )
    projector_change = WikiSourceChange(
        partition_position=4,
        operation=WikiChangeOperation.updated,
        path="index.md",
        permalink="index",
        title="Project 88",
        accepted_at=datetime(2026, 8, 29, 18, 31, tzinfo=timezone.utc),
        materialized=True,
        source="wiki_projector",
    )
    snapshot = replace(
        initial_snapshot,
        source_partition_position=4,
        current_output_watermark=3,
        source_accepted_at=projector_change.accepted_at,
        changes=(*initial_snapshot.changes, projector_change),
        reserved_documents=tuple(_reserved(write.path, write.content) for write in initial.writes),
    )

    plan = plan_wiki_projection(_request(position=4, scopes=()), snapshot)

    assert plan.writes == ()
    assert plan.unchanged_paths == tuple(write.path for write in initial.writes)
    assert plan.result.output_watermark == 4
    assert plan.result.state == WikiProjectionState.current


def test_projector_only_advance_repairs_missing_projection_document() -> None:
    initial_snapshot = _snapshot()
    initial = plan_wiki_projection(
        _request(reason=WikiProjectionReason.manual_rebuild, scopes=()),
        initial_snapshot,
    )
    projector_change = WikiSourceChange(
        partition_position=4,
        operation=WikiChangeOperation.updated,
        path="index.md",
        permalink="index",
        title="Project 88",
        accepted_at=ACCEPTED_AT,
        materialized=True,
        source="wiki_projector",
    )
    snapshot = replace(
        initial_snapshot,
        source_partition_position=4,
        current_output_watermark=3,
        changes=(*initial_snapshot.changes, projector_change),
        reserved_documents=tuple(
            _reserved(write.path, write.content)
            for write in initial.writes
            if write.path != "guides/deep/log.md"
        ),
    )

    plan = plan_wiki_projection(_request(position=4, scopes=()), snapshot)

    assert tuple(write.path for write in plan.writes) == ("guides/deep/log.md",)
    assert "Updated [[index|Project 88]]" not in plan.writes[0].content.decode()


def test_storage_change_to_a_source_note_projects_without_deferral() -> None:
    """Storage rows are written settled, so a run whose only new row is one still projects."""
    snapshot = _snapshot()
    storage_change = replace(snapshot.changes[0], source="storage")

    plan = plan_wiki_projection(_request(), replace(snapshot, changes=(storage_change,)))

    assert plan.result.pending_materialization == ()
    assert plan.result.output_watermark == 3
    guides_log = next(write for write in plan.writes if write.path == "guides/log.md")
    assert "Updated [[guides/setup|Setup]]" in guides_log.content.decode()


def test_storage_rows_for_locally_written_projection_documents_are_not_source_changes() -> None:
    """A local rebuild writes index.md and log.md, and indexing journals them as storage rows.

    Those rows are the projector's own output coming back. Counted as source changes,
    they would claim the generated documents' identities and change the next plan.
    """
    rebuild = _request(reason=WikiProjectionReason.manual_rebuild, scopes=())
    initial_snapshot = _snapshot()
    initial = plan_wiki_projection(rebuild, initial_snapshot)
    written_back = tuple(
        WikiSourceChange(
            partition_position=4 + offset,
            operation=WikiChangeOperation.created,
            path=write.path,
            permalink=write.path.removesuffix(".md"),
            title="Written Back",
            accepted_at=ACCEPTED_AT,
            materialized=True,
            source="storage",
        )
        for offset, write in enumerate(initial.writes)
    )
    head = 3 + len(written_back)
    snapshot = replace(
        initial_snapshot,
        source_partition_position=head,
        changes=(*initial_snapshot.changes, *written_back),
        reserved_documents=tuple(_reserved(write.path, write.content) for write in initial.writes),
    )

    plan = plan_wiki_projection(replace(rebuild, through_partition_position=head), snapshot)

    assert plan.result.identity_collisions == ()
    assert plan.result.conflicts == ()
    # A rebuild at the new watermark would change only projection metadata, so it
    # writes nothing: had a log listed a generated document, that log would differ.
    assert plan.writes == ()
    assert plan.unchanged_paths == tuple(write.path for write in initial.writes)
    assert plan.result.output_watermark == head


def test_requested_scopes_cannot_omit_a_changed_note_scope() -> None:
    changed_note = WikiSourceNote(
        path="secret/note.md",
        permalink="secret/note",
        title="Secret note",
        note_type="Note",
        checksum="secret-checksum",
    )
    changed = WikiSourceChange(
        partition_position=3,
        operation=WikiChangeOperation.updated,
        path=changed_note.path,
        permalink=changed_note.permalink,
        title=changed_note.title,
        accepted_at=ACCEPTED_AT,
        materialized=True,
        source="web",
    )
    snapshot = replace(
        _snapshot(),
        notes=(*_snapshot().notes, changed_note),
        changes=(changed,),
    )

    plan = plan_wiki_projection(_request(scopes=("guides",)), snapshot)

    assert {write.path for write in plan.writes} >= {
        "secret/index.md",
        "secret/log.md",
    }
    assert plan.result.output_watermark == 3


def test_stale_accepted_change_does_not_recreate_deleted_folder() -> None:
    deleted_change = WikiSourceChange(
        partition_position=1,
        operation=WikiChangeOperation.created,
        path="deleted/note.md",
        permalink="deleted/note",
        title="Deleted note",
        accepted_at=ACCEPTED_AT,
        materialized=True,
        source="web",
    )
    snapshot = WikiProjectionSnapshot(
        project_id="project-88",
        project_name="Project 88",
        source_partition_position=1,
        current_output_watermark=0,
        source_accepted_at=ACCEPTED_AT,
        notes=(),
        changes=(deleted_change,),
    )

    incremental = plan_wiki_projection(
        _request(position=1, scopes=("deleted",)),
        snapshot,
    )
    rebuilt = plan_wiki_projection(
        _request(
            position=1,
            reason=WikiProjectionReason.manual_rebuild,
            scopes=(),
        ),
        snapshot,
    )

    assert {write.path for write in incremental.writes} == {"index.md", "log.md"}
    assert {write.path for write in rebuilt.writes} == {"index.md", "log.md"}
    assert "Deleted note" in next(
        write.content.decode() for write in rebuilt.writes if write.path == "log.md"
    )


def test_full_rebuild_covers_every_note_directory() -> None:
    request = _request(
        reason=WikiProjectionReason.import_rebuild,
        scopes=(),
    )

    plan = plan_wiki_projection(request, _snapshot())

    assert {write.path for write in plan.writes} == {
        "index.md",
        "log.md",
        "guides/index.md",
        "guides/log.md",
        "guides/deep/index.md",
        "guides/deep/log.md",
    }


def test_full_rebuild_covers_orphaned_reserved_document_scopes() -> None:
    request = _request(
        reason=WikiProjectionReason.manual_rebuild,
        scopes=(),
    )
    orphaned_index = _reserved("orphaned/index.md", b"# Stale index\n")
    orphaned_log = _reserved("orphaned/log.md", b"# Stale log\n")
    snapshot = WikiProjectionSnapshot(
        project_id="project-88",
        project_name="Project 88",
        source_partition_position=3,
        current_output_watermark=2,
        source_accepted_at=ACCEPTED_AT,
        notes=(),
        changes=(
            WikiSourceChange(
                partition_position=3,
                operation=WikiChangeOperation.deleted,
                path="orphaned/last-note.md",
                permalink="orphaned/last-note",
                title="Last note",
                accepted_at=ACCEPTED_AT,
                materialized=True,
                source="web",
            ),
        ),
        reserved_documents=(orphaned_index, orphaned_log),
    )

    plan = plan_wiki_projection(request, snapshot)

    assert {write.path for write in plan.writes} == {
        "index.md",
        "log.md",
        "orphaned/index.md",
        "orphaned/log.md",
    }
    rendered = {write.path: write.content.decode() for write in plan.writes}
    assert "No concepts have been projected" in rendered["orphaned/index.md"]
    assert "Deleted `orphaned/last-note.md`" in rendered["orphaned/log.md"]


def test_projection_rejects_a_snapshot_ahead_of_the_requested_watermark() -> None:
    snapshot = WikiProjectionSnapshot(
        project_id="project-88",
        project_name="Project 88",
        source_partition_position=2,
        current_output_watermark=0,
        source_accepted_at=ACCEPTED_AT,
        notes=(),
        changes=(
            WikiSourceChange(
                partition_position=1,
                operation=WikiChangeOperation.deleted,
                path="included/note.md",
                permalink="included/note",
                title="Included",
                accepted_at=ACCEPTED_AT,
                materialized=True,
                source="web",
            ),
            WikiSourceChange(
                partition_position=2,
                operation=WikiChangeOperation.deleted,
                path="future/note.md",
                permalink="future/note",
                title="Future",
                accepted_at=ACCEPTED_AT,
                materialized=True,
                source="web",
            ),
        ),
    )

    with pytest.raises(ValueError, match="exact as-of source snapshot"):
        plan_wiki_projection(
            _request(
                position=1,
                reason=WikiProjectionReason.manual_rebuild,
                scopes=(),
            ),
            snapshot,
        )


def test_moved_change_requires_previous_path() -> None:
    with pytest.raises(ValueError, match="requires previous_path"):
        plan_wiki_projection(
            _request(),
            WikiProjectionSnapshot(
                project_id="project-88",
                project_name="Project 88",
                source_partition_position=3,
                current_output_watermark=2,
                source_accepted_at=ACCEPTED_AT,
                notes=(),
                changes=(
                    WikiSourceChange(
                        partition_position=3,
                        operation=WikiChangeOperation.moved,
                        path="guides/new.md",
                        permalink="guides/new",
                        title="Moved",
                        accepted_at=ACCEPTED_AT,
                        materialized=True,
                        source="web",
                    ),
                ),
            ),
        )


def test_created_and_moved_changes_render_in_the_log() -> None:
    snapshot = WikiProjectionSnapshot(
        project_id="project-88",
        project_name="Project 88",
        source_partition_position=2,
        current_output_watermark=0,
        source_accepted_at=ACCEPTED_AT,
        notes=(),
        changes=(
            WikiSourceChange(
                partition_position=1,
                operation=WikiChangeOperation.created,
                path="created.md",
                permalink="created",
                title="Created",
                accepted_at=ACCEPTED_AT,
                materialized=True,
                source="web",
            ),
            WikiSourceChange(
                partition_position=2,
                operation=WikiChangeOperation.moved,
                path="moved.md",
                permalink="moved",
                previous_path="old.md",
                title="Moved",
                accepted_at=ACCEPTED_AT,
                materialized=True,
                source="web",
            ),
        ),
    )

    plan = plan_wiki_projection(_request(position=2, scopes=()), snapshot)
    log = next(write.content.decode() for write in plan.writes if write.path == "log.md")

    assert "Created [[created|Created]]" in log
    assert "Moved `old.md` to [[moved|Moved]]" in log


def test_log_keeps_only_the_25_most_recent_changes() -> None:
    changes = tuple(
        WikiSourceChange(
            partition_position=position,
            operation=WikiChangeOperation.updated,
            path="note.md",
            permalink="note",
            title=f"Revision {position}",
            accepted_at=ACCEPTED_AT,
            materialized=True,
            source="web",
        )
        for position in range(1, WIKI_LOG_ENTRY_LIMIT + 2)
    )
    snapshot = WikiProjectionSnapshot(
        project_id="project-88",
        project_name="Project 88",
        source_partition_position=len(changes),
        current_output_watermark=0,
        source_accepted_at=ACCEPTED_AT,
        notes=(),
        changes=changes,
    )

    plan = plan_wiki_projection(_request(position=len(changes), scopes=()), snapshot)
    log = next(write.content.decode() for write in plan.writes if write.path == "log.md")

    assert log.count("\n- ") == WIKI_LOG_ENTRY_LIMIT
    assert f"Updated [[note|Revision {WIKI_LOG_ENTRY_LIMIT + 1}]]" in log
    assert "Updated [[note|Revision 2]]" in log
    assert "Updated [[note|Revision 1]]" not in log


def test_log_preserves_ampersands_in_code_formatted_paths() -> None:
    snapshot = WikiProjectionSnapshot(
        project_id="project-88",
        project_name="Project 88",
        source_partition_position=2,
        current_output_watermark=0,
        source_accepted_at=ACCEPTED_AT,
        notes=(),
        changes=(
            WikiSourceChange(
                partition_position=1,
                operation=WikiChangeOperation.moved,
                path="new.md",
                permalink="new",
                previous_path="old&draft.md",
                title="Moved",
                accepted_at=ACCEPTED_AT,
                materialized=True,
                source="web",
            ),
            WikiSourceChange(
                partition_position=2,
                operation=WikiChangeOperation.deleted,
                path="retired&archived.md",
                permalink="retired-archived",
                title="Deleted",
                accepted_at=ACCEPTED_AT,
                materialized=True,
                source="web",
            ),
        ),
    )

    plan = plan_wiki_projection(_request(position=2, scopes=()), snapshot)
    log = next(write.content.decode() for write in plan.writes if write.path == "log.md")

    assert "Moved `old&draft.md` to [[new|Moved]]" in log
    assert "Deleted `retired&archived.md`" in log
    assert "&amp;" not in log


def test_absolute_paths_are_rejected_at_the_contract_boundary() -> None:
    with pytest.raises(ValueError, match="project-relative"):
        WikiSourceNote(
            path="/outside.md",
            permalink="outside",
            title="Outside",
            note_type="Note",
            checksum="checksum",
        )


@pytest.mark.parametrize("path", ("C:/outside.md", "C:\\outside.md"))
def test_windows_drive_paths_are_rejected_at_the_contract_boundary(path: str) -> None:
    with pytest.raises(ValueError, match="project-relative"):
        WikiSourceNote(
            path=path,
            permalink="outside",
            title="Outside",
            note_type="Note",
            checksum="checksum",
        )


@pytest.mark.parametrize("path", ("notes//foo.md", "notes/./foo.md", "note.md/"))
def test_noncanonical_paths_are_rejected_at_the_contract_boundary(path: str) -> None:
    with pytest.raises(ValueError, match="project-relative"):
        WikiSourceNote(
            path=path,
            permalink="noncanonical",
            title="Noncanonical",
            note_type="Note",
            checksum="checksum",
        )


@pytest.mark.parametrize(
    "path",
    (
        "notes/Session [Image 1].md",
        "notes/Topic: Details.md",
        "notes/alias|target.md",
        "notes/code`span.md",
        "notes/code``span.md",
        "notes/html<tag>.md",
        "notes/cross::project.md",
        "notes/CON.md",
        'notes/question?star*quote".md',
    ),
)
@pytest.mark.parametrize(
    "reason", [WikiProjectionReason.manual_rebuild, WikiProjectionReason.accepted_note]
)
def test_projection_uses_accepted_metadata_for_punctuated_filenames(
    path: str, reason: WikiProjectionReason
) -> None:
    note = WikiSourceNote(
        path=path,
        permalink="stable-address",
        title="Accepted title",
        note_type="Note",
        checksum="sum",
    )
    changes = tuple(
        WikiSourceChange(
            partition_position=position,
            operation=operation,
            path=path,
            previous_path=path if operation is WikiChangeOperation.moved else None,
            permalink=note.permalink,
            title=note.title,
            accepted_at=ACCEPTED_AT,
            materialized=True,
            source="web",
        )
        for position, operation in enumerate(WikiChangeOperation, start=1)
    )
    snapshot = replace(
        _snapshot(),
        notes=(note,),
        changes=changes,
        source_partition_position=len(changes),
        current_output_watermark=0,
    )
    request = _request(position=len(changes), reason=reason, scopes=affected_wiki_scopes(path))

    plan = plan_wiki_projection(request, snapshot)
    rendered = {write.path: write.content.decode() for write in plan.writes}

    assert note.path == path
    assert plan.result.state is WikiProjectionState.current
    assert set(rendered) == {"index.md", "log.md", "notes/index.md", "notes/log.md"}
    assert "[[notes/index|Notes]]" in rendered["index.md"]
    assert "[[stable-address|Accepted title]]" in rendered["notes/index.md"]
    assert "Created [[stable-address|Accepted title]]" in rendered["notes/log.md"]
    assert "Updated [[stable-address|Accepted title]]" in rendered["notes/log.md"]
    # Historical locations are display text, never link targets or Markdown syntax.
    tokens = MarkdownIt().parse(rendered["notes/log.md"].split("\n---\n", 1)[1])
    code_paths = [
        child.content
        for token in tokens
        for child in token.children or []
        if child.type == "code_inline"
    ]
    assert code_paths == [path, path]
    replay = plan_wiki_projection(
        request,
        replace(
            snapshot,
            current_output_watermark=len(changes),
            reserved_documents=tuple(_reserved(write.path, write.content) for write in plan.writes),
        ),
    )
    assert replay.writes == ()


@pytest.mark.parametrize("path", ("notes/line\nbreak.md", "notes/null\x00byte.md"))
def test_source_paths_reject_control_characters(path: str) -> None:
    with pytest.raises(ValueError, match="control character"):
        WikiSourceNote(path=path, permalink="note", title="Note", note_type="Note", checksum="sum")


@pytest.mark.parametrize("path", ("", "note.txt"))
def test_non_markdown_note_paths_are_rejected(path: str) -> None:
    with pytest.raises(ValueError, match="project-relative Markdown"):
        WikiSourceNote(
            path=path,
            permalink="unsupported",
            title="Unsupported",
            note_type="Note",
            checksum="checksum",
        )


def test_parent_segments_are_rejected_at_the_contract_boundary() -> None:
    with pytest.raises(ValueError, match="project-relative and normalized"):
        WikiSourceNote(
            path="notes/../outside.md",
            permalink="outside",
            title="Outside",
            note_type="Note",
            checksum="checksum",
        )


def test_projection_order_is_deterministic_for_case_only_names() -> None:
    notes = (
        WikiSourceNote(
            path="foo.md",
            permalink="foo",
            title="same",
            note_type="Note",
            checksum="lower",
        ),
        WikiSourceNote(
            path="Foo.md",
            permalink="foo-1",
            title="Same",
            note_type="Note",
            checksum="upper",
        ),
    )
    snapshot = WikiProjectionSnapshot(
        project_id="project-88",
        project_name="Project 88",
        source_partition_position=0,
        current_output_watermark=0,
        source_accepted_at=ACCEPTED_AT,
        notes=notes,
        changes=(),
    )
    reverse_snapshot = WikiProjectionSnapshot(
        project_id="project-88",
        project_name="Project 88",
        source_partition_position=0,
        current_output_watermark=0,
        source_accepted_at=ACCEPTED_AT,
        notes=tuple(reversed(notes)),
        changes=(),
    )

    first = plan_wiki_projection(_request(position=0, scopes=()), snapshot)
    second = plan_wiki_projection(_request(position=0, scopes=()), reverse_snapshot)

    assert first.writes == second.writes


def test_projection_links_notes_by_their_canonical_permalinks() -> None:
    snapshot = WikiProjectionSnapshot(
        project_id="project-88",
        project_name="Project 88",
        source_partition_position=0,
        current_output_watermark=0,
        source_accepted_at=ACCEPTED_AT,
        notes=(
            WikiSourceNote(
                path="foo bar.md",
                permalink="foo-bar",
                title="Spaced",
                note_type="Note",
                checksum="spaced",
            ),
            WikiSourceNote(
                path="foo-bar.md",
                permalink="foo-bar-1",
                title="Hyphenated",
                note_type="Note",
                checksum="hyphenated",
            ),
        ),
        changes=(),
    )

    plan = plan_wiki_projection(_request(position=0, scopes=()), snapshot)
    index = next(write.content.decode() for write in plan.writes if write.path == "index.md")

    assert "[[foo-bar|Spaced]]" in index
    assert "[[foo-bar-1|Hyphenated]]" in index


def test_projection_logs_preserve_each_changes_historical_permalink() -> None:
    snapshot = WikiProjectionSnapshot(
        project_id="project-88",
        project_name="Project 88",
        source_partition_position=1,
        current_output_watermark=0,
        source_accepted_at=ACCEPTED_AT,
        notes=(
            WikiSourceNote(
                path="same.md",
                permalink="new-note",
                title="New note",
                note_type="Note",
                checksum="new-note",
            ),
        ),
        changes=(
            WikiSourceChange(
                partition_position=1,
                operation=WikiChangeOperation.created,
                path="same.md",
                permalink="old-note",
                title="Old note",
                accepted_at=ACCEPTED_AT,
                materialized=True,
                source="web",
            ),
        ),
    )

    plan = plan_wiki_projection(_request(position=1, scopes=()), snapshot)
    log = next(write.content.decode() for write in plan.writes if write.path == "log.md")

    assert "Created [[old-note|Old note]]" in log
    assert "[[new-note|Old note]]" not in log


def test_projection_skips_source_permalink_reserved_for_generated_index() -> None:
    snapshot = WikiProjectionSnapshot(
        project_id="project-88",
        project_name="Project 88",
        source_partition_position=0,
        current_output_watermark=0,
        source_accepted_at=ACCEPTED_AT,
        notes=(
            WikiSourceNote(
                path="guides/topic.md",
                permalink="guides/index",
                title="Topic",
                note_type="Note",
                checksum="topic",
            ),
        ),
        changes=(),
    )

    plan = plan_wiki_projection(_request(position=0, scopes=()), snapshot)
    assert {write.path for write in plan.writes} == {"index.md", "log.md"}
    assert plan.result.identity_collisions[0].path == "guides/index.md"
    assert plan.result.state is WikiProjectionState.conflicted
    assert "[[guides/index|Guides]]" not in plan.writes[0].content.decode()


@pytest.mark.parametrize(
    "operation",
    [WikiChangeOperation.created, WikiChangeOperation.updated, WikiChangeOperation.moved],
)
def test_a_permalink_only_history_mentions_is_free_for_the_generated_index(
    operation: WikiChangeOperation,
) -> None:
    # A folder rename journals its generated pages under the old permalink. Reserving it
    # for good marked every later run conflicted and left the folder without its page.
    snapshot = WikiProjectionSnapshot(
        project_id="project-88",
        project_name="Project 88",
        source_partition_position=2,
        current_output_watermark=0,
        source_accepted_at=ACCEPTED_AT,
        notes=(
            WikiSourceNote(
                path="guides/setup.md",
                permalink="guides/setup",
                title="Setup",
                note_type="Note",
                checksum="setup",
            ),
        ),
        changes=(
            WikiSourceChange(
                partition_position=1,
                operation=operation,
                path="handbook/index.md",
                permalink="guides/index",
                previous_path=(
                    "guides/index.md" if operation is WikiChangeOperation.moved else None
                ),
                title="Guides",
                accepted_at=ACCEPTED_AT,
                materialized=True,
                source="web",
            ),
        ),
    )

    plan = plan_wiki_projection(_request(position=2, scopes=("guides",)), snapshot)

    assert {"guides/index.md", "guides/log.md"} <= {write.path for write in plan.writes}
    assert plan.result.identity_collisions == ()
    assert plan.result.state is WikiProjectionState.current


def test_a_users_own_page_keeps_the_permalink_it_states() -> None:
    # A person's index.md can state another folder's address. History used to be what
    # reserved it; the current page has to.
    own_page = _reserved(
        "handbook/index.md", b"---\npermalink: guides/index\n---\n# Mine\n", owned=False
    )
    snapshot = replace(_snapshot(), reserved_documents=(own_page,))

    plan = plan_wiki_projection(_request(), snapshot)

    assert [conflict.path for conflict in plan.result.identity_collisions] == ["guides/index.md"]
    assert "guides/index.md" not in {write.path for write in plan.writes}


def test_projection_escapes_dynamic_markdown_structure() -> None:
    injected_title = "Bad]]\n- relates_to [[evil"
    snapshot = WikiProjectionSnapshot(
        project_id="project-88",
        project_name=f"Project\n{injected_title}",
        source_partition_position=1,
        current_output_watermark=0,
        source_accepted_at=ACCEPTED_AT,
        notes=(
            WikiSourceNote(
                path="safe-target.md",
                permalink="safe-target",
                title=injected_title,
                note_type="Note",
                checksum="unsafe",
            ),
        ),
        changes=(
            WikiSourceChange(
                partition_position=1,
                operation=WikiChangeOperation.updated,
                path="safe-target.md",
                permalink="safe-target",
                title=injected_title,
                accepted_at=ACCEPTED_AT,
                materialized=True,
                source="web",
            ),
        ),
    )

    plan = plan_wiki_projection(_request(position=1, scopes=()), snapshot)
    rendered = {write.path: write.content.decode() for write in plan.writes}

    assert "\n- relates_to [[evil" not in rendered["index.md"]
    assert "\n- relates_to [[evil" not in rendered["log.md"]
    assert "[[safe-target|Bad&#93;&#93; - relates_to &#91;&#91;evil]]" in rendered["index.md"]


@pytest.mark.parametrize(
    ("title", "escaped_title"),
    (
        ("A &amp; B", "A &amp;amp; B"),
        ("A &#93; B", "A &amp;#93; B"),
    ),
)
def test_projection_preserves_literal_entity_looking_titles(
    title: str,
    escaped_title: str,
) -> None:
    snapshot = WikiProjectionSnapshot(
        project_id="project-88",
        project_name="Project 88",
        source_partition_position=1,
        current_output_watermark=0,
        source_accepted_at=ACCEPTED_AT,
        notes=(
            WikiSourceNote(
                path="entity-title.md",
                permalink="entity-title",
                title=title,
                note_type="Note",
                checksum="entity-title",
            ),
        ),
        changes=(
            WikiSourceChange(
                partition_position=1,
                operation=WikiChangeOperation.created,
                path="entity-title.md",
                permalink="entity-title",
                title=title,
                accepted_at=ACCEPTED_AT,
                materialized=True,
                source="web",
            ),
        ),
    )

    plan = plan_wiki_projection(_request(position=1, scopes=()), snapshot)
    rendered = {write.path: write.content.decode() for write in plan.writes}

    assert f"[[entity-title|{escaped_title}]]" in rendered["index.md"]


def _marketing_note(folder: str, name: str) -> WikiSourceNote:
    return WikiSourceNote(
        path=f"marketing/{folder}/{name}.md",
        permalink=f"marketing/{folder.lower()}-{name}",
        title=name.title(),
        note_type="Note",
        checksum=f"{folder}-{name}-checksum",
    )


def test_case_only_folder_collision_does_not_fail_the_rebuild() -> None:
    """`marketing/Teams` and `marketing/teams` must not freeze the project's Wiki (#1787)."""
    base = _snapshot()
    snapshot = replace(
        base,
        notes=(
            *base.notes,
            _marketing_note("Teams", "roster"),
            _marketing_note("teams", "offsite"),
            WikiSourceNote(
                path="marketing/plan.md",
                permalink="marketing/plan",
                title="Plan",
                note_type="Note",
                checksum="plan-checksum",
            ),
        ),
    )

    plan = plan_wiki_projection(
        _request(reason=WikiProjectionReason.manual_rebuild, scopes=()),
        snapshot,
    )

    _assert_scope_collision_skipped(plan, ("marketing/Teams", "marketing/teams"))
    written = {write.path: write.content.decode() for write in plan.writes}
    # Every other scope still projects, including the colliding folders' parent.
    assert set(written) == {
        "index.md",
        "log.md",
        "guides/index.md",
        "guides/log.md",
        "guides/deep/index.md",
        "guides/deep/log.md",
        "marketing/index.md",
        "marketing/log.md",
    }
    assert "[[marketing/plan|Plan]]" in written["marketing/index.md"]
    assert "[[marketing/index|Marketing]]" in written["index.md"]


def test_case_only_folder_collision_does_not_fail_an_incremental_run() -> None:
    """An accepted edit inside one colliding folder still projects its other ancestors."""
    roster = _marketing_note("Teams", "roster")
    offsite = _marketing_note("teams", "offsite")
    change = WikiSourceChange(
        partition_position=1,
        operation=WikiChangeOperation.updated,
        path=offsite.path,
        permalink=offsite.permalink,
        title=offsite.title,
        accepted_at=ACCEPTED_AT,
        materialized=True,
        source="web",
    )
    snapshot = WikiProjectionSnapshot(
        project_id="project-88",
        project_name="Project 88",
        source_partition_position=1,
        current_output_watermark=0,
        source_accepted_at=ACCEPTED_AT,
        notes=(roster, offsite),
        changes=(change,),
    )

    plan = plan_wiki_projection(_request(position=1, scopes=()), snapshot)

    _assert_scope_collision_skipped(plan, ("marketing/Teams", "marketing/teams"))
    assert {write.path for write in plan.writes} == {
        "index.md",
        "log.md",
        "marketing/index.md",
        "marketing/log.md",
    }


@pytest.mark.parametrize("permalink", ["log", "LOG", "guides/index"])
@pytest.mark.parametrize(
    "reason", [WikiProjectionReason.accepted_note, WikiProjectionReason.manual_rebuild]
)
def test_reserved_source_identity_does_not_freeze_other_wiki_outputs(
    permalink: str, reason: WikiProjectionReason
) -> None:
    """Production's historical reserved identity must settle without rewriting source bytes."""
    source = WikiSourceNote(
        path="guides/topic.md",
        permalink=permalink,
        title="Topic",
        note_type="Note",
        checksum="source",
    )
    change = WikiSourceChange(
        partition_position=3,
        operation=WikiChangeOperation.updated,
        path=source.path,
        permalink=source.permalink,
        title=source.title,
        accepted_at=ACCEPTED_AT,
        materialized=True,
        source="web",
    )
    snapshot = replace(_snapshot(), notes=(*_snapshot().notes, source), changes=(change,))
    request = _request(reason=reason)

    plan = plan_wiki_projection(request, snapshot)

    blocked_path = f"{permalink.lower()}.md"
    rendered = {write.path: write.content.decode() for write in plan.writes}
    assert blocked_path not in rendered
    assert "guides/log.md" in rendered
    assert "index.md" in rendered
    assert plan.result.output_watermark == 3
    assert plan.result.state is WikiProjectionState.conflicted
    assert plan.result.identity_collisions[0].path == blocked_path
    assert plan.result.conflicts == ()
    assert any(blocked_path in warning for warning in plan.result.warnings)
    assert snapshot.notes[-1] == source
    if blocked_path == "guides/index.md":
        assert "[[guides/index|Guides]]" not in rendered["index.md"]
    else:
        assert "[[guides/index|Guides]]" in rendered["index.md"]

    replay = plan_wiki_projection(
        request,
        replace(
            snapshot,
            current_output_watermark=3,
            reserved_documents=tuple(_reserved(write.path, write.content) for write in plan.writes),
        ),
    )
    assert replay.writes == ()
    assert replay.result.identity_collisions == plan.result.identity_collisions


# --- Write cost per save (#2193) ---
# Every projector write is saved, indexed and embedded like a user note, so these
# tests pin how many pages a save rewrites, not only what the pages say.


class _ProjectedProject:
    """Accepted notes, journal and projector output carried across projector runs."""

    def __init__(self, notes: tuple[WikiSourceNote, ...]) -> None:
        self.notes = {note.path: note for note in notes}
        self.changes: list[WikiSourceChange] = []
        self.documents: dict[str, WikiReservedDocument] = {}
        self.output_watermark = 0

    def accept(
        self,
        operation: WikiChangeOperation,
        path: str,
        title: str,
        *,
        accepted_at: datetime = ACCEPTED_AT,
    ) -> None:
        permalink = path.removesuffix(".md")
        self.notes[path] = WikiSourceNote(
            path=path,
            permalink=permalink,
            title=title,
            note_type="Note",
            checksum=f"{path}-{len(self.changes) + 1}",
        )
        self.changes.append(
            WikiSourceChange(
                partition_position=len(self.changes) + 1,
                operation=operation,
                path=path,
                permalink=permalink,
                title=title,
                accepted_at=accepted_at,
                materialized=True,
                source="mcp",
            )
        )

    def project(self, reason: WikiProjectionReason = WikiProjectionReason.accepted_note):
        """Run one projection through every accepted change and apply its writes."""
        position = len(self.changes)
        new_changes = self.changes[self.output_watermark :]
        scopes = (
            ()
            if reason is not WikiProjectionReason.accepted_note
            else affected_wiki_scopes(*(change.path for change in new_changes))
        )
        plan = plan_wiki_projection(
            _request(position=position, reason=reason, scopes=scopes),
            WikiProjectionSnapshot(
                project_id="project-88",
                project_name="Project 88",
                source_partition_position=position,
                current_output_watermark=self.output_watermark,
                source_accepted_at=self.changes[-1].accepted_at,
                notes=tuple(self.notes.values()),
                changes=tuple(self.changes),
                reserved_documents=tuple(self.documents.values()),
            ),
        )
        for write in plan.writes:
            self.documents[write.path] = _reserved(write.path, write.content)
        self.output_watermark = plan.result.output_watermark
        return plan


def _project_with_daily_note() -> _ProjectedProject:
    """A project whose Wiki is current, with one note two folders deep."""
    project = _ProjectedProject(notes=())
    project.accept(WikiChangeOperation.created, "overview.md", "Overview")
    project.accept(WikiChangeOperation.created, "team/notes/daily.md", "Daily")
    project.project(WikiProjectionReason.manual_rebuild)
    return project


def _written_paths(plan: WikiProjectionPlan) -> list[str]:
    return [write.path for write in plan.writes]


def test_burst_of_creates_in_one_run_writes_each_affected_page_once() -> None:
    burst_size = 12
    project = _project_with_daily_note()
    for number in range(burst_size):
        project.accept(
            WikiChangeOperation.created, f"team/notes/idea-{number}.md", f"Idea {number}"
        )

    plan = project.project()

    # One run covers the whole burst: the folder's index plus the log of each of the
    # three scopes, once each. Before batching this was 6 writes per save, 72 in all.
    assert _written_paths(plan) == [
        "log.md",
        "team/log.md",
        "team/notes/index.md",
        "team/notes/log.md",
    ]
    assert plan.result.output_watermark == len(project.changes)
    written = {write.path: write.content.decode() for write in plan.writes}
    assert all(
        f"[[team/notes/idea-{number}|Idea {number}]]" in written["team/notes/index.md"]
        for number in range(burst_size)
    )
    assert written["team/notes/log.md"].count("Created [[team/notes/idea-") == burst_size


def test_burst_of_updates_to_one_note_costs_the_same_as_one_update() -> None:
    single = _project_with_daily_note()
    single.accept(WikiChangeOperation.updated, "team/notes/daily.md", "Daily")
    single_plan = single.project()

    burst = _project_with_daily_note()
    for _ in range(20):
        burst.accept(WikiChangeOperation.updated, "team/notes/daily.md", "Daily")
    burst_plan = burst.project()

    # The note's title and folder are unchanged, so no index changes; only the logs
    # of its three scopes gain the day's single "Updated" entry.
    assert _written_paths(single_plan) == ["log.md", "team/log.md", "team/notes/log.md"]
    assert _written_paths(burst_plan) == _written_paths(single_plan)
    assert burst.documents["team/notes/log.md"].content.decode().count("Updated ") == 1


def test_repeated_same_day_updates_rewrite_nothing() -> None:
    project = _project_with_daily_note()
    project.accept(WikiChangeOperation.updated, "team/notes/daily.md", "Daily")
    project.project()
    projected = dict(project.documents)

    plans = []
    for minute in range(1, 6):
        project.accept(
            WikiChangeOperation.updated,
            "team/notes/daily.md",
            "Daily",
            accepted_at=ACCEPTED_AT.replace(minute=ACCEPTED_AT.minute + minute),
        )
        plans.append(project.project())

    # Each run still advances the watermark, but every page already says everything
    # it would say, so nothing is written and the bytes stay the first run's bytes.
    assert all(plan.writes == () for plan in plans)
    assert all(
        plan.result.output_watermark == plan.request.through_partition_position for plan in plans
    )
    assert plans[-1].result.unchanged == len(projected)
    assert project.documents == projected


def test_an_update_on_a_new_day_or_with_a_new_title_is_logged_again() -> None:
    project = _project_with_daily_note()
    project.accept(WikiChangeOperation.updated, "team/notes/daily.md", "Daily")
    project.project()

    project.accept(
        WikiChangeOperation.updated,
        "team/notes/daily.md",
        "Daily",
        accepted_at=ACCEPTED_AT.replace(day=ACCEPTED_AT.day + 1),
    )
    next_day = project.project()
    project.accept(
        WikiChangeOperation.updated,
        "team/notes/daily.md",
        "Daily standup",
        accepted_at=ACCEPTED_AT.replace(day=ACCEPTED_AT.day + 1, hour=19),
    )
    renamed = project.project()

    assert _written_paths(next_day) == ["log.md", "team/log.md", "team/notes/log.md"]
    # A new title changes the folder's listing as well as the logs.
    assert _written_paths(renamed) == [
        "log.md",
        "team/log.md",
        "team/notes/index.md",
        "team/notes/log.md",
    ]
    log = project.documents["team/notes/log.md"].content.decode()
    assert log.count("Updated [[team/notes/daily|Daily]]") == 2
    assert "Updated [[team/notes/daily|Daily standup]]" in log


def test_a_stamp_only_difference_never_rewrites_a_page() -> None:
    project = _project_with_daily_note()
    project.accept(WikiChangeOperation.updated, "team/notes/daily.md", "Daily")
    plan = project.project()

    # Indexes rendered at the new watermark differ from the stored ones only in
    # generated.at and source_watermark, so they are reported unchanged, not written.
    assert {"index.md", "team/index.md", "team/notes/index.md"} <= set(plan.unchanged_paths)
    stored_root_index = project.documents["index.md"].content.decode()
    assert 'source_watermark: "2"' in stored_root_index


@pytest.mark.parametrize(
    ("paths", "problem"),
    [
        (("guides/setup.md",), None),
        (("guides/setup.md", None), None),
        (("archive/Claude Ideas / Priorities.md",), "boundary whitespace: archive/Claude Ideas "),
        (("Notes: 2024/today.md",), "Windows-invalid character"),
        (("archive/ok.md", "archive/Claude Ideas / Priorities.md"), "boundary whitespace"),
    ],
)
def test_wiki_source_path_problem_names_the_unportable_path(
    paths: tuple[str | None, ...], problem: str | None
) -> None:
    result = wiki_source_path_problem(*paths)
    if problem is None:
        assert result is None
    else:
        assert result is not None and problem in result


def test_skipped_sources_are_reported_once_and_the_rest_still_projects() -> None:
    skipped = WikiSkippedSource(
        path="archive/Claude Ideas / Priorities.md",
        reason="Wiki path must not contain boundary whitespace: archive/Claude Ideas ",
    )
    # The current note and its old move entry share one path: one warning.
    snapshot = replace(_snapshot(), skipped_sources=(skipped, skipped))

    plan = plan_wiki_projection(_request(), snapshot)

    assert plan.result.warnings == (skipped.message,)
    assert plan.result.state is WikiProjectionState.current
    assert plan.result.output_watermark == 3
    assert "guides/log.md" in {write.path for write in plan.writes}


def test_skipped_sources_are_reported_while_projection_waits() -> None:
    skipped = WikiSkippedSource(path="Notes: 2024/today.md", reason="Windows-invalid character")
    snapshot = replace(_snapshot(materialized=False), skipped_sources=(skipped,))

    plan = plan_wiki_projection(_request(), snapshot)

    assert plan.result.pending_materialization == (3,)
    assert plan.result.warnings[1:] == (skipped.message,)


def test_skipped_source_keeps_its_permalink_reserved() -> None:
    # A note in an unportable folder whose permalink is `guides/index` still owns
    # that identity, so the generated guides/index.md must not claim it.
    skipped = WikiSkippedSource(
        path="Claude Ideas /hub.md",
        reason="Wiki path must not contain boundary whitespace: Claude Ideas ",
        permalink="guides/index",
    )
    snapshot = replace(_snapshot(), skipped_sources=(skipped,))

    plan = plan_wiki_projection(_request(), snapshot)

    assert [conflict.path for conflict in plan.result.identity_collisions] == ["guides/index.md"]
    assert "guides/index.md" not in {write.path for write in plan.writes}


# --- Removing an emptied folder (#2345) ---
# A folder's generated index.md and log.md used to keep each other alive: deleting one
# left the other as proof the folder existed, so the next run rewrote the deleted page.


class _FolderProject:
    """A projected project whose `projects/` folder was emptied by moving its note out."""

    def __init__(self, *, extra_notes: tuple[WikiSourceNote, ...] = ()) -> None:
        self.notes = {
            note.path: note
            for note in (
                WikiSourceNote(
                    path="overview.md",
                    permalink="overview",
                    title="Overview",
                    note_type="Note",
                    checksum="overview-checksum",
                ),
                *extra_notes,
            )
        }
        self.changes: list[WikiSourceChange] = []
        self.documents: dict[str, WikiReservedDocument] = {}
        self.deleted_pages: set[str] = set()
        self.output_watermark = 0
        self._accept(WikiChangeOperation.created, "overview.md")
        self.notes["projects/plan.md"] = WikiSourceNote(
            path="projects/plan.md",
            permalink="projects/plan",
            title="Plan",
            note_type="Note",
            checksum="plan-checksum",
        )
        self._accept(WikiChangeOperation.created, "projects/plan.md")
        self.project(WikiProjectionReason.manual_rebuild)
        moved = self.notes.pop("projects/plan.md")
        self.notes["plan.md"] = replace(moved, path="plan.md")
        self._accept(WikiChangeOperation.moved, "plan.md", previous_path="projects/plan.md")
        self.project()

    def _accept(
        self,
        operation: WikiChangeOperation,
        path: str,
        *,
        previous_path: str | None = None,
        source: str = "mcp",
    ) -> None:
        self.changes.append(
            WikiSourceChange(
                partition_position=len(self.changes) + 1,
                operation=operation,
                path=path,
                permalink=path.removesuffix(".md"),
                previous_path=previous_path,
                title=PurePosixPath(path).stem.title(),
                accepted_at=ACCEPTED_AT,
                materialized=True,
                source=source,
            )
        )

    def delete_page(self, path: str) -> None:
        """A person deletes one generated page, as bm_delete or the web UI does."""
        del self.documents[path]
        self.deleted_pages.add(path)
        self._accept(WikiChangeOperation.deleted, path)

    def project(
        self,
        reason: WikiProjectionReason = WikiProjectionReason.accepted_note,
    ) -> WikiProjectionPlan:
        """Run one projection and apply its writes and deletes."""
        position = len(self.changes)
        plan = plan_wiki_projection(
            _request(position=position, reason=reason, scopes=()),
            WikiProjectionSnapshot(
                project_id="project-88",
                project_name="Project 88",
                source_partition_position=position,
                current_output_watermark=self.output_watermark,
                source_accepted_at=ACCEPTED_AT,
                notes=tuple(self.notes.values()),
                changes=tuple(self.changes),
                reserved_documents=tuple(self.documents.values()),
                deleted_reserved_paths=tuple(self.deleted_pages),
            ),
        )
        for write in plan.writes:
            self.documents[write.path] = _reserved(write.path, write.content)
        for delete in plan.deletes:
            assert self.documents[delete.path].checksum == delete.expected_checksum
            del self.documents[delete.path]
            self.deleted_pages.add(delete.path)
        self.output_watermark = plan.result.output_watermark
        return plan


def test_an_emptied_folder_keeps_its_pages_until_one_is_deleted() -> None:
    project = _FolderProject()

    # Moving the last note out leaves an empty folder, which still shows in the Wiki.
    assert {"projects/index.md", "projects/log.md"} <= set(project.documents)
    assert "[[projects/index|Projects]]" in project.documents["index.md"].content.decode()


@pytest.mark.parametrize(
    ("deleted", "leftover"),
    [("projects/index.md", "projects/log.md"), ("projects/log.md", "projects/index.md")],
)
def test_deleting_one_page_of_an_empty_folder_removes_the_folder(
    deleted: str, leftover: str
) -> None:
    project = _FolderProject()
    leftover_checksum = project.documents[leftover].checksum

    project.delete_page(deleted)
    plan = project.project()

    # The deleted page is not written back; its generated sibling goes with it.
    assert not any(write.path.startswith("projects/") for write in plan.writes)
    assert plan.deletes == (
        WikiProjectionDelete(path=leftover, expected_checksum=leftover_checksum),
    )
    assert plan.result.deleted == 1
    assert plan.result.state is WikiProjectionState.current
    root_index = next(write for write in plan.writes if write.path == "index.md")
    assert b"[[projects/index|Projects]]" not in root_index.content
    assert not any(path.startswith("projects/") for path in project.documents)


@pytest.mark.parametrize("deleted", ["projects/index.md", "projects/log.md"])
def test_a_removed_folder_stays_removed_on_later_runs(deleted: str) -> None:
    project = _FolderProject()
    project.delete_page(deleted)
    project.project()
    project._accept(WikiChangeOperation.updated, "overview.md")

    later = project.project()
    rebuilt = project.project(WikiProjectionReason.manual_rebuild)

    for plan in (later, rebuilt):
        assert not any(write.path.startswith("projects/") for write in plan.writes)
        assert plan.deletes == ()
    assert not any(path.startswith("projects/") for path in project.documents)
    assert "[[projects/index|Projects]]" not in project.documents["index.md"].content.decode()


def test_a_full_rebuild_removes_a_folder_whose_page_was_deleted() -> None:
    project = _FolderProject()
    project.delete_page("projects/index.md")

    plan = project.project(WikiProjectionReason.manual_rebuild)

    assert [delete.path for delete in plan.deletes] == ["projects/log.md"]
    assert not any(write.path.startswith("projects/") for write in plan.writes)


def test_a_folder_with_a_note_rewrites_its_deleted_page() -> None:
    project = _FolderProject(
        extra_notes=(
            WikiSourceNote(
                path="projects/kept.md",
                permalink="projects/kept",
                title="Kept",
                note_type="Note",
                checksum="kept-checksum",
            ),
        )
    )

    project.delete_page("projects/index.md")
    plan = project.project()

    assert "projects/index.md" in {write.path for write in plan.writes}
    assert plan.deletes == ()


def test_a_folder_with_an_unportable_note_is_kept() -> None:
    project = _FolderProject()
    project.delete_page("projects/index.md")
    position = len(project.changes)

    plan = plan_wiki_projection(
        _request(position=position, scopes=()),
        WikiProjectionSnapshot(
            project_id="project-88",
            project_name="Project 88",
            source_partition_position=position,
            current_output_watermark=project.output_watermark,
            source_accepted_at=ACCEPTED_AT,
            notes=tuple(project.notes.values()),
            changes=tuple(project.changes),
            reserved_documents=tuple(project.documents.values()),
            skipped_sources=(
                WikiSkippedSource(
                    path="projects/ Draft/note.md",
                    reason="boundary whitespace",
                    permalink="projects/draft/note",
                ),
            ),
            deleted_reserved_paths=tuple(project.deleted_pages),
        ),
    )

    assert plan.deletes == ()
    assert "projects/index.md" in {write.path for write in plan.writes}


def test_a_folder_with_a_users_own_page_is_kept() -> None:
    project = _FolderProject()
    project.documents["projects/log.md"] = _reserved(
        "projects/log.md", b"# My own log\n", owned=False
    )

    project.delete_page("projects/index.md")
    plan = project.project()

    # The person's page is theirs to delete; the folder stays and gets its index back.
    assert plan.deletes == ()
    assert "projects/index.md" in {write.path for write in plan.writes}
    assert project.documents["projects/log.md"].content == b"# My own log\n"


def test_a_folder_with_a_subfolder_is_kept() -> None:
    project = _FolderProject()
    sub = plan_wiki_folder_creation(
        _request(
            position=len(project.changes),
            reason=WikiProjectionReason.folder_created,
            scopes=("projects/archive",),
        ),
        WikiProjectionSnapshot(
            project_id="project-88",
            project_name="Project 88",
            source_partition_position=len(project.changes),
            current_output_watermark=project.output_watermark,
            source_accepted_at=ACCEPTED_AT,
            notes=tuple(project.notes.values()),
            changes=tuple(project.changes),
            reserved_documents=tuple(project.documents.values()),
        ),
    )
    for write in sub.writes:
        project.documents[write.path] = _reserved(write.path, write.content)

    project.delete_page("projects/index.md")
    plan = project.project()

    assert plan.deletes == ()
    assert "projects/index.md" in {write.path for write in plan.writes}


def test_creating_a_removed_folder_again_brings_it_back() -> None:
    project = _FolderProject()
    project.delete_page("projects/index.md")
    project.project()
    position = len(project.changes)

    recreated = plan_wiki_folder_creation(
        _request(
            position=position,
            reason=WikiProjectionReason.folder_created,
            scopes=("projects",),
        ),
        WikiProjectionSnapshot(
            project_id="project-88",
            project_name="Project 88",
            source_partition_position=position,
            current_output_watermark=project.output_watermark,
            source_accepted_at=ACCEPTED_AT,
            notes=tuple(project.notes.values()),
            changes=tuple(project.changes),
            reserved_documents=tuple(project.documents.values()),
            deleted_reserved_paths=tuple(project.deleted_pages),
        ),
    )

    assert {"projects/index.md", "projects/log.md"} <= {write.path for write in recreated.writes}
    assert recreated.deletes == ()
    root_index = next(write for write in recreated.writes if write.path == "index.md")
    assert b"[[projects/index|Projects]]" in root_index.content


def test_the_root_pages_are_never_a_removed_folder() -> None:
    project = _FolderProject()
    project.delete_page("index.md")

    plan = project.project()

    assert "index.md" in {write.path for write in plan.writes}
    assert plan.deletes == ()


@pytest.mark.parametrize("path", ["projects/plan.md", "/projects/index.md"])
def test_snapshot_rejects_deleted_paths_that_are_not_reserved_pages(path: str) -> None:
    with pytest.raises(ValueError, match="index.md or log.md|project-relative"):
        replace(_snapshot(), deleted_reserved_paths=(path,))


# --- Pages saved under a sanitized folder name ---
# Hosted writes dropped `&` from a folder name, so the pages of `R & D` were saved in a
# folder `R  D` nobody made, still stating the permalink `R & D/index`.


def _note(path: str) -> WikiSourceNote:
    return WikiSourceNote(
        path=path,
        permalink=path.removesuffix(".md").lower(),
        title=PurePosixPath(path).stem,
        note_type="Note",
        checksum=path,
    )


def _settled_snapshot(
    notes: tuple[WikiSourceNote, ...], documents: dict[str, bytes]
) -> WikiProjectionSnapshot:
    """A project with no change newer than its last run."""
    return WikiProjectionSnapshot(
        project_id="project-88",
        project_name="Project 88",
        source_partition_position=1,
        current_output_watermark=1,
        source_accepted_at=ACCEPTED_AT,
        notes=notes,
        changes=(),
        reserved_documents=tuple(_reserved(path, content) for path, content in documents.items()),
    )


def _misplace(documents: dict[str, bytes], real: str, sanitized: str) -> dict[str, bytes]:
    return {
        path.replace(f"{real}/", f"{sanitized}/", 1): content for path, content in documents.items()
    }


def _rendered(notes: tuple[WikiSourceNote, ...]) -> dict[str, bytes]:
    plan = plan_wiki_projection(
        _request(position=1, reason=WikiProjectionReason.manual_rebuild, scopes=()),
        _settled_snapshot(notes, {}),
    )
    return {write.path: write.content for write in plan.writes}


def _apply(documents: dict[str, bytes], plan: WikiProjectionPlan) -> dict[str, bytes]:
    remaining = dict(documents)
    for delete in plan.deletes:
        del remaining[delete.path]
    return remaining | {write.path: write.content for write in plan.writes}


def test_misplaced_pages_move_to_the_folder_they_describe() -> None:
    notes = (_note("R & D/plan.md"), _note("R & D/sub/deep.md"))
    documents = _misplace(_rendered(notes), "R & D", "R  D")

    plan = plan_wiki_projection(
        _request(position=1, scopes=()), _settled_snapshot(notes, documents)
    )

    assert [delete.path for delete in plan.deletes] == [
        "R  D/index.md",
        "R  D/log.md",
        "R  D/sub/index.md",
        "R  D/sub/log.md",
    ]
    settled = _apply(documents, plan)
    assert settled.keys() == _rendered(notes).keys()
    assert b"R  D/index" not in settled["index.md"]
    replay = plan_wiki_projection(
        _request(position=1, scopes=()), _settled_snapshot(notes, settled)
    )
    assert replay.writes == ()
    assert replay.deletes == ()


def test_a_folder_in_use_is_kept_and_its_misplaced_page_rewritten() -> None:
    real, kept = _note("R & D/plan.md"), _note("R  D/mine.md")
    documents = _misplace(_rendered((real,)), "R & D", "R  D")

    plan = plan_wiki_projection(
        _request(position=1, scopes=()), _settled_snapshot((real, kept), documents)
    )

    assert plan.deletes == ()
    written = {write.path: write.content for write in plan.writes}
    assert {"R & D/index.md", "R  D/index.md"} <= written.keys()
    assert b"R  D/index" in written["R  D/index.md"].split(b"---")[1]


def test_a_folder_a_person_made_with_the_sanitized_name_is_kept() -> None:
    # An empty `QA` folder beside `Q+A`: its pages state its own permalink.
    real = _note("Q+A/plan.md")
    own = {
        path: body for path, body in _rendered((_note("QA/x.md"),)).items() if path != "index.md"
    }

    plan = plan_wiki_projection(_request(position=1, scopes=()), _settled_snapshot((real,), own))

    assert plan.deletes == ()


def test_a_misplaced_folder_holding_a_persons_page_is_kept() -> None:
    notes = (_note("R & D/plan.md"),)
    snapshot = _settled_snapshot(notes, _misplace(_rendered(notes), "R & D", "R  D"))
    mine = _reserved("R  D/sub/index.md", b"# Mine\n", owned=False)

    plan = plan_wiki_projection(
        _request(position=1, scopes=()),
        replace(snapshot, reserved_documents=(*snapshot.reserved_documents, mine)),
    )

    assert plan.deletes == ()
