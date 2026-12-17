"""Tests for portable batch link-text resolution."""

from contextlib import asynccontextmanager
from typing import AsyncIterator, cast
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import basic_memory.indexing.link_resolution as link_resolution_module
from basic_memory.indexing.link_resolution import (
    LinkResolutionTarget,
    resolve_link_texts,
    resolve_project_link_texts,
)


class FakeResult:
    def all(self) -> list[tuple[int, str, str, str]]:
        return [(42, "lookup-target", "Lookup Target", "folder/lookup-target.md")]


def test_resolve_link_texts_matches_permalink_title_and_file_path() -> None:
    resolved = resolve_link_texts(
        [
            "Lookup Target",
            "lookup-target",
            "folder/lookup-target.md",
            "folder/lookup-target",
            "Missing Target",
        ],
        [
            LinkResolutionTarget(
                entity_id=42,
                permalink="lookup-target",
                title="Lookup Target",
                file_path="folder/lookup-target.md",
            )
        ],
    )

    assert resolved == {
        "Lookup Target": 42,
        "lookup-target": 42,
        "folder/lookup-target.md": 42,
        "folder/lookup-target": 42,
        "Missing Target": None,
    }


def test_resolve_link_texts_registers_extensionless_alias_for_markdown_suffix() -> None:
    # Regression: only ".md" used to get the extensionless alias, so a note
    # named foo.markdown could not be linked as [[folder/foo]].
    resolved = resolve_link_texts(
        ["folder/lookup-target"],
        [
            LinkResolutionTarget(
                entity_id=42,
                permalink=None,
                title=None,
                file_path="folder/lookup-target.markdown",
            )
        ],
    )

    assert resolved == {"folder/lookup-target": 42}


def test_resolve_link_texts_normalizes_wikilinks_and_aliases() -> None:
    resolved = resolve_link_texts(
        [
            "[[Lookup Target]]",
            "[[lookup-target|Read this]]",
            " lookup-target ",
        ],
        [
            LinkResolutionTarget(
                entity_id=42,
                permalink="lookup-target",
                title="Lookup Target",
                file_path="folder/lookup-target.md",
            )
        ],
    )

    assert resolved == {
        "[[Lookup Target]]": 42,
        "[[lookup-target|Read this]]": 42,
        " lookup-target ": 42,
    }


def test_resolve_link_texts_keeps_first_title_match() -> None:
    resolved = resolve_link_texts(
        ["Shared Title"],
        [
            LinkResolutionTarget(
                entity_id=1,
                permalink="first",
                title="Shared Title",
                file_path="first.md",
            ),
            LinkResolutionTarget(
                entity_id=2,
                permalink="second",
                title="Shared Title",
                file_path="second.md",
            ),
        ],
    )

    assert resolved == {"Shared Title": 1}


def test_resolve_link_texts_ignores_targets_without_ids() -> None:
    resolved = resolve_link_texts(
        ["No Id"],
        [
            LinkResolutionTarget(
                entity_id=None,
                permalink="no-id",
                title="No Id",
                file_path="no-id.md",
            )
        ],
    )

    assert resolved == {"No Id": None}


def test_resolve_link_texts_resolves_the_note_a_heading_fragment_names() -> None:
    """A forward reference spelled `[[Note#Heading]]` resolves to the note (#135).

    The fragment is authored navigation, so this pass -- the one that repairs links
    authored before their target existed -- must agree with the bulk and single
    resolvers, or a link resolves on reindex but never on repair.
    """
    resolved = resolve_link_texts(
        [
            "Meeting Notes#Budget Discussion",
            "meeting-notes#Budget Discussion",
            "Notes/Meeting Notes.md#Decisions",
            "Meeting Notes#^block-id",
            "Missing Note#Heading",
        ],
        [
            LinkResolutionTarget(
                entity_id=7,
                permalink="meeting-notes",
                title="Meeting Notes",
                file_path="Notes/Meeting Notes.md",
            )
        ],
    )

    assert resolved == {
        "Meeting Notes#Budget Discussion": 7,
        "meeting-notes#Budget Discussion": 7,
        "Notes/Meeting Notes.md#Decisions": 7,
        # A block anchor is not split, so it names no note.
        "Meeting Notes#^block-id": None,
        "Missing Note#Heading": None,
    }


def test_resolve_link_texts_does_not_lend_the_fragment_to_a_slug_neighbour() -> None:
    """`Plan#Budget` is `Plan`: its slug is unrelated `Plan Budget`'s permalink (#135)."""
    resolved = resolve_link_texts(
        ["Plan#Budget", "Plan Budget"],
        [
            LinkResolutionTarget(entity_id=7, permalink="plan", title="Plan", file_path="Plan.md"),
            LinkResolutionTarget(
                entity_id=8,
                permalink="plan-budget",
                title="Plan Budget",
                file_path="Plan Budget.md",
            ),
        ],
    )

    assert resolved == {"Plan#Budget": 7, "Plan Budget": 8}


def test_resolve_link_texts_prefers_a_note_named_with_a_hash() -> None:
    """The literal spelling is looked up before any heading split (#135)."""
    resolved = resolve_link_texts(
        ["C# Notes"],
        [
            LinkResolutionTarget(entity_id=7, permalink="c", title="C", file_path="C.md"),
            LinkResolutionTarget(
                entity_id=8,
                permalink="c-notes",
                title="C# Notes",
                file_path="C# Notes.md",
            ),
        ],
    )

    assert resolved == {"C# Notes": 8}


@pytest.mark.asyncio
async def test_resolve_project_link_texts_loads_project_targets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_maker = cast(async_sessionmaker[AsyncSession], object())
    fake_execute = AsyncMock(return_value=FakeResult())
    fake_session = cast(
        AsyncSession,
        type("FakeSession", (), {"execute": fake_execute})(),
    )

    @asynccontextmanager
    async def fake_scoped_session(
        scoped_session_maker: async_sessionmaker[AsyncSession],
    ) -> AsyncIterator[AsyncSession]:
        assert scoped_session_maker is session_maker
        yield fake_session

    monkeypatch.setattr(
        link_resolution_module.db,
        "scoped_session",
        fake_scoped_session,
    )

    resolved = await resolve_project_link_texts(
        [
            "Lookup Target",
            "folder/lookup-target",
            "Lookup Target#Budget Discussion",
            "Missing Target",
        ],
        session_maker=session_maker,
        project_id=7,
    )

    assert resolved == {
        "Lookup Target": 42,
        "folder/lookup-target": 42,
        # The repair pass splits a heading fragment too (#135).
        "Lookup Target#Budget Discussion": 42,
        "Missing Target": None,
    }
    fake_execute.assert_awaited_once()
