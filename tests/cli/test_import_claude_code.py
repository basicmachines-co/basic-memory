"""Tests for `bm import claude-code`, using invented sessions only."""

import json
import os
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from basic_memory.cli.app import app
from basic_memory.cli.commands import import_claude_code  # noqa: F401
from basic_memory.config import ConfigManager, ProjectEntry, ProjectMode

runner = CliRunner()


def record(
    role: str, text: str, minute: int, *, uuid: str | None = None, **fields: Any
) -> dict[str, Any]:
    """One transcript line. The uuid defaults to a value unique to its text."""
    return {
        "type": role,
        "uuid": uuid or f"uuid-{text}",
        "timestamp": f"2026-11-20T10:{minute:02d}:00.000Z",
        "message": {"role": role, "content": text},
        **fields,
    }


def write_session(folder: Path, session_id: str, *lines: dict[str, Any] | str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{session_id}.jsonl"
    path.write_text(
        "".join((line if isinstance(line, str) else json.dumps(line)) + "\n" for line in lines),
        encoding="utf-8",
    )
    return path


def run_import(source: Path) -> str:
    result = runner.invoke(
        app, ["import", "claude-code", str(source), "--project", "main", "--folder", "sessions"]
    )
    assert result.exit_code == 0, result.output
    return result.output


@pytest.fixture
def source(tmp_path: Path) -> Path:
    return tmp_path / "source"


@pytest.fixture
def notes(isolated_home: Path):
    """Read the imported notes, keyed by file name."""

    def read() -> dict[str, str]:
        folder = isolated_home / "sessions"
        return {path.name: path.read_text(encoding="utf-8") + "\n" for path in folder.glob("*.md")}

    return read


def test_keeps_only_human_and_assistant_text(source, notes):
    write_session(
        source,
        "aaa",
        {"type": "system", "uuid": "s", "timestamp": "2026-11-20T10:00:00Z", "content": "SYSTEM"},
        record("user", "Which database?", 0),
        record("user", "INJECTED", 1, isMeta=True),
        record("user", "SUMMARY", 1, isCompactSummary=True),
        record("assistant", "SUBAGENT", 1, isSidechain=True),
        record(
            "assistant",
            "blocks",
            2,
            message={
                "id": "msg-1",
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": "THINKING"},
                    {"type": "text", "text": "Use SQLite."},
                    {"type": "tool_use", "name": "Bash", "input": {"command": "TOOL"}},
                ],
            },
        ),
        record(
            "user",
            "tool result",
            3,
            message={
                "role": "user",
                "content": [{"type": "tool_result", "content": "RESULT"}],
            },
        ),
        record("user", "RESULT", 3, toolUseResult={"stdout": "RESULT"}),
    )
    write_session(source / "aaa" / "subagents", "agent-1", record("user", "SUBAGENT", 1))

    output = run_import(source)

    assert "Imported 1 sessions" in output
    assert "Containing 2 messages" in output
    [(name, note)] = notes().items()
    assert name == "20261120-aaa.md"
    assert "type: conversation" in note
    assert "### Human (2026-11-20 10:00:00)\nWhich database?" in note
    assert "### Assistant (2026-11-20 10:02:00)\nUse SQLite." in note
    for excluded in (
        "SYSTEM",
        "INJECTED",
        "SUMMARY",
        "SUBAGENT",
        "THINKING",
        "TOOL",
        "RESULT",
    ):
        assert excluded not in note


def queued(prompt: str, minute: int, mode: str = "prompt", **fields: Any) -> dict[str, Any]:
    """What Claude Code writes when a prompt arrives while the assistant is working."""
    return {
        "type": "attachment",
        "uuid": f"queued-{prompt}",
        "timestamp": f"2026-11-20T10:{minute:02d}:00.000Z",
        "attachment": {
            "type": "queued_command",
            "commandMode": mode,
            "prompt": prompt,
            "source_uuid": f"uuid-{prompt}",
            **fields,
        },
    }


def test_keeps_prompts_written_while_the_assistant_works(source, notes):
    write_session(
        source,
        "aaa",
        record("user", "Deploy it", 0),
        queued("Not to production", 1),
        queued("Also here", 2),
        record("user", "Also here", 3),
        queued("BACKGROUND", 4, mode="task-notification"),
        queued("OTHER AGENT", 5, origin={"kind": "peer"}),
        queued("INJECTED", 5, isMeta=True),
        {"type": "attachment", "uuid": "f", "attachment": {"type": "file", "prompt": "FILE"}},
    )

    assert "Containing 3 messages" in run_import(source)

    [note] = notes().values()
    assert "### Human (2026-11-20 10:01:00)\nNot to production\n" in note
    assert note.count("\nAlso here\n") == 1


def test_leaves_out_what_claude_code_writes_as_the_person(source, notes):
    write_session(
        source,
        "aaa",
        record("user", "<command-name>/clear</command-name>\n<command-args></command-args>", 0),
        record("user", "<local-command-stdout>OUTPUT</local-command-stdout>", 1),
        record("user", "<bash-stdout>OUTPUT</bash-stdout><bash-stderr>OUTPUT</bash-stderr>", 2),
        record("user", "NOTICE", 3, origin={"kind": "task-notification"}),
        record("user", "[Request interrupted by user for tool use]\n", 4),
        record("assistant", "API ERROR", 5, isApiErrorMessage=True),
        record(
            "assistant",
            "PLACEHOLDER",
            5,
            message={"model": "<synthetic>", "role": "assistant", "content": "PLACEHOLDER"},
        ),
        record(
            "user",
            "<command-message>COMMAND</command-message>\n<command-name>/COMMAND</command-name>\n"
            "<command-args>Check the payments</command-args>",
            6,
        ),
        record(
            "user", "<system-reminder>\nREMINDER\n</system-reminder>\nCenter this <div>x</div>", 7
        ),
        record("user", "Typed by hand", 8, origin={"kind": "human"}),
        record("user", "SCHEDULED", 9, promptSource="system"),
    )

    assert "Containing 3 messages" in run_import(source)

    [note] = notes().values()
    assert "title: Check the payments\n" in note
    assert ")\nCheck the payments\n" in note
    assert ")\nCenter this <div>x</div>\n" in note
    assert ")\nTyped by hand\n" in note
    for excluded in (
        "OUTPUT",
        "NOTICE",
        "interrupted",
        "API ERROR",
        "PLACEHOLDER",
        "COMMAND",
        "REMINDER",
        "SCHEDULED",
    ):
        assert excluded not in note


def test_leaves_out_every_block_claude_code_adds_before_the_prompt(source, notes):
    tags = """bash-exit-code bash-input bash-stderr bash-stdout browser_instruction
        command-message command-name cross-session-message agent-message ide_opened_file ide_selection local-command-caveat
        local-command-stderr local-command-stdout skill-format system-reminder
        task-notification""".split()
    added = "\n".join(
        [
            *(f"<{tag}>\nADDED\n</{tag}>" for tag in tags),
            '<terminal name="bash">\nADDED\n</terminal>',
            '<browser tabGroupId="1">\nADDED\n</browser>',
            '<teammate-message teammate_id="bob">\nADDED\n</teammate-message>',
        ]
    )
    blocks = [{"type": "text", "text": text} for text in (f"{added}\nFix it", added)]
    message = {"role": "user", "content": blocks}
    write_session(source, "aaa", record("user", "prompt", 0, message=message))

    run_import(source)

    [note] = notes().values()
    assert ")\nFix it\n" in note
    assert "ADDED" not in note


@pytest.mark.parametrize(
    "prompt",
    [
        "Why do I see <system-reminder>be brief</system-reminder> in my logs?",
        "It printed [Request interrupted by user] and stopped",
        "Document <command-args>, <bash-input>ls</bash-input> and </command-args>",
        "<system-reminder> is never closed here",
        "<terminal>ls</terminal> is my own component",
    ],
)
@pytest.mark.parametrize("role", ["user", "assistant"])
def test_keeps_the_same_tags_when_someone_writes_about_them(source, notes, role, prompt):
    write_session(source, "aaa", record(role, prompt, 0))

    run_import(source)

    [note] = notes().values()
    assert f")\n{prompt}\n" in note


def test_keeps_an_assistant_message_that_starts_with_a_tag(source, notes):
    text = "<system-reminder>…</system-reminder> is added by Claude Code."
    write_session(source, "aaa", record("assistant", text, 0))

    run_import(source)

    assert text in notes()["20261120-aaa.md"]


def test_separates_the_blocks_of_one_message(source, notes):
    blocks = [{"type": "text", "text": "First"}, {"type": "text", "text": "Second"}]
    message = {"role": "user", "content": blocks}
    write_session(source, "aaa", record("user", "blocks", 0, message=message))

    run_import(source)

    assert ")\nFirst\n\nSecond\n" in notes()["20261120-aaa.md"]


def test_keeps_the_same_words_said_again(source, notes):
    write_session(
        source,
        "aaa",
        record("user", "yes", 0, uuid="u1"),
        record("assistant", "yes", 0, uuid="u2"),
        record("user", "yes", 1, uuid="u3"),
    )

    assert "Containing 3 messages" in run_import(source)


def part(text: str, minute: int) -> dict[str, Any]:
    """One of the lines that store a single assistant message."""
    message = {"id": "msg-1", "role": "assistant", "content": [{"type": "text", "text": text}]}
    return record("assistant", text, minute, message=message)


def test_does_not_join_an_assistant_message_across_a_human_turn(source, notes):
    write_session(source, "aaa", part("One.", 1), record("user", "Wait", 2), part("Two.", 3))

    run_import(source)

    [note] = notes().values()
    assert note.index("One.") < note.index(")\nWait\n") < note.index("Two.")
    assert note.count("### Assistant") == 2


def test_joins_an_assistant_message_split_over_several_lines(source, notes):
    write_session(source, "aaa", record("user", "Go", 0), part("One.", 1), part("Two.", 2))

    run_import(source)

    [note] = notes().values()
    assert note.count("### Assistant") == 1
    assert "One.\n\nTwo." in note


def test_reimport_updates_the_same_note_when_the_title_changes(source, notes):
    question = record("user", "Which database should we use?\nWe have one server.", 0)
    generated = {"type": "ai-title", "aiTitle": "Database choice"}
    renamed = {"type": "custom-title", "customTitle": "Picking SQLite"}

    write_session(source, "aaa", question)
    run_import(source)
    first = notes()
    assert "title: Which database should we use?\n" in first["20261120-aaa.md"]

    run_import(source)
    assert notes() == first

    write_session(source, "aaa", question, generated)
    run_import(source)
    assert "title: Database choice\n" in notes()["20261120-aaa.md"]

    # A title the person chose wins over a generated one written later.
    write_session(source, "aaa", question, renamed, record("user", "Thanks", 5), generated)
    run_import(source)
    [note] = notes().values()
    assert "title: Picking SQLite\n" in note
    assert "Thanks" in note


def test_every_note_has_a_title_of_one_line(source, notes):
    write_session(
        source,
        "aaa",
        record("assistant", "Welcome back", 0),
        record("user", "x" * 79 + " and more", 1),
    )
    write_session(
        source,
        "bbb",
        record("assistant", "Nobody asked", 2),
        {"type": "custom-title", "customTitle": "  "},
    )
    write_session(
        source,
        "ccc",
        record("user", "Hello", 3),
        {"type": "custom-title", "customTitle": "Two\nlines"},
    )

    run_import(source)

    assert f"title: {'x' * 79}\ntype: " in notes()["20261120-aaa.md"]
    assert "title: Conversation bbb\n" in notes()["20261120-bbb.md"]
    assert "title: Two lines\n" in notes()["20261120-ccc.md"]


def test_sessions_with_the_same_title_stay_separate(source, notes):
    title = {"type": "custom-title", "customTitle": "Same title"}
    write_session(source, "aaa", record("user", "First", 0), title)
    write_session(source, "bbb", record("user", "Second", 0), title)

    run_import(source)

    assert set(notes()) == {"20261120-aaa.md", "20261120-bbb.md"}


@pytest.mark.parametrize(
    "copied",
    [
        # `/branch` keeps the uuid and names the source record.
        {"sessionId": "aaa", "forkedFrom": {"sessionId": "zzz", "messageUuid": "uuid-Shared"}},
        # A desktop fork keeps the parent's session id on the copies.
        {"sessionId": "zzz"},
        # A resumed copy carries only the new session id.
        {"sessionId": "aaa"},
        # Same, had the uuid been regenerated: time, author and text still match.
        {"sessionId": "aaa", "uuid": "regenerated"},
        # The Agent SDK regenerates the uuid and can restamp a copy.
        {
            "sessionId": "aaa",
            "uuid": "regenerated",
            "timestamp": "2026-11-20T10:30:00.000Z",
            "forkedFrom": {"sessionId": "zzz", "messageUuid": "uuid-Shared"},
        },
    ],
    ids=["branch", "desktop-fork", "resume", "new-uuid", "sdk-fork"],
)
def test_copied_turns_are_imported_once(source, notes, copied):
    write_session(
        source,
        "zzz",
        record("user", "Shared", 0, sessionId="zzz"),
        record("user", "Only in parent", 1, sessionId="zzz"),
    )
    write_session(
        source,
        "aaa",
        {**record("user", "Shared", 0), **copied},
        record("user", "Only in copy", 40, sessionId="aaa"),
    )

    run_import(source)

    assert len(notes()) == 2
    everything = "".join(notes().values())
    assert everything.count(")\nShared\n") == 1
    assert everything.count(")\nOnly in parent\n") == 1
    assert everything.count(")\nOnly in copy\n") == 1


def test_marked_copies_yield_to_the_source_session(source, notes):
    # Work went on in the source after the copy ended, so dates alone would mislead.
    write_session(
        source,
        "zzz",
        record("user", "Shared", 0, sessionId="zzz"),
        record("user", "Later", 30, sessionId="zzz"),
    )
    write_session(
        source,
        "aaa",
        record("user", "Shared", 0, sessionId="zzz"),
        record("user", "New", 9, sessionId="aaa"),
    )

    run_import(source)

    assert ")\nShared\n" in notes()["20261120-zzz.md"]
    assert ")\nShared\n" not in notes()["20261120-aaa.md"]


def test_a_copy_keeps_its_turns_when_the_note_of_the_source_cannot_be_written(
    source, notes, isolated_home
):
    copied = record("user", "Shared", 0, sessionId="zzz")
    write_session(source, "aaa", copied, record("user", "New", 9, sessionId="aaa"))
    run_import(source)
    write_session(source, "zzz", copied)
    blocked = isolated_home / "sessions" / "20261120-zzz.md"
    blocked.mkdir()

    result = runner.invoke(
        app, ["import", "claude-code", str(source), "--project", "main", "--folder", "sessions"]
    )

    assert result.exit_code == 1
    blocked.rmdir()
    assert ")\nShared\n" in notes()["20261120-aaa.md"]


def test_a_chain_of_forks_leaves_each_turn_in_the_session_that_wrote_it(source, notes):
    def fork(turn: dict[str, Any], session_id: str, minute: int) -> dict[str, Any]:
        """A copy with its own uuid and time, which only names the line it came from."""
        return {
            **turn,
            "uuid": f"{turn['uuid']}-{session_id}",
            "timestamp": f"2026-11-20T10:{minute:02d}:00.000Z",
            "sessionId": session_id,
            "forkedFrom": {"sessionId": turn["sessionId"], "messageUuid": turn["uuid"]},
        }

    first = record("user", "First", 0, sessionId="aaa")
    second = record("user", "Second", 10, sessionId="zzz")
    first_copy = fork(first, "zzz", 5)
    write_session(source, "aaa", first, record("user", "Later", 30, sessionId="aaa"))
    write_session(source, "zzz", first_copy, second)
    write_session(
        source,
        "mmm",
        fork(first_copy, "mmm", 15),
        fork(second, "mmm", 16),
        record("user", "Third", 20, sessionId="mmm"),
    )

    run_import(source)

    for session_id, own in (("aaa", "First"), ("zzz", "Second"), ("mmm", "Third")):
        note = notes()[f"20261120-{session_id}.md"]
        written = [text for text in ("First", "Second", "Third") if f")\n{text}\n" in note]
        assert written == [own]


def test_an_unmarked_copy_leaves_shared_turns_in_the_session_that_ended_first(source, notes):
    shared = record("user", "Shared", 0)
    write_session(source, "zzz", shared)
    run_import(source)
    write_session(source, "aaa", shared, record("user", "New", 9))

    run_import(source)

    assert ")\nShared\n" in notes()["20261120-zzz.md"]
    assert ")\nShared\n" not in notes()["20261120-aaa.md"]


def test_a_copy_imported_without_its_source_keeps_the_whole_conversation(source, notes):
    path = write_session(
        source,
        "aaa",
        record("user", "Shared", 0, sessionId="zzz"),
        record("user", "New", 9, sessionId="aaa"),
    )

    run_import(path)

    [note] = notes().values()
    assert ")\nShared\n" in note and ")\nNew\n" in note


def test_the_note_of_a_copy_keeps_its_path_when_the_source_is_imported_too(source, notes):
    next_day = "2026-11-21T10:00:00.000Z"
    write_session(source, "zzz", record("user", "Shared", 0))
    copy = write_session(
        source, "aaa", record("user", "Shared", 0), record("user", "New", 0, timestamp=next_day)
    )

    run_import(copy)
    assert set(notes()) == {"20261120-aaa.md"}

    run_import(source)
    assert set(notes()) == {"20261120-aaa.md", "20261120-zzz.md"}


def test_one_session_stored_in_two_folders_becomes_one_note(source, notes):
    write_session(source / "one", "aaa", record("user", "Shared", 0), record("user", "Later", 2))
    write_session(source / "two", "aaa", record("user", "Shared", 0), record("user", "Sooner", 1))

    run_import(source)

    [note] = notes().values()
    assert note.count(")\nShared\n") == 1
    assert note.index("Shared") < note.index("Sooner") < note.index("Later")
    assert "\nmodified: '2026-11-20T10:02:00.000Z'\n" in note


def test_reimport_of_a_fully_shared_fork_names_the_source(source, notes):
    shared = record("user", "Shared prompt", 0, sessionId="zzz")
    write_session(source, "zzz", shared)
    copy = write_session(source, "aaa", shared)
    run_import(copy)
    assert "Shared prompt" in notes()["20261120-aaa.md"]

    run_import(source)
    assert "Shared prompt" in notes()["20261120-zzz.md"]
    assert "Shared prompt" not in notes()["20261120-aaa.md"]
    assert "Messages archived in zzz" in notes()["20261120-aaa.md"]


def test_unreadable_lines_preserve_the_previously_imported_session(source, notes):
    write_session(source, "aaa", record("user", "Good", 0), record("assistant", "Answer", 1))
    run_import(source)
    complete = notes()["20261120-aaa.md"]
    write_session(source, "bbb", record("user", "Other", 2))
    path = write_session(
        source,
        "aaa",
        record("user", "Good", 0),
        "",
        "[]",
        {"type": "user", "message": {"role": "user", "content": "No timestamp"}},
        {"type": "user", "message": {"role": "user", "content": None}},
        "[" * 200_000,
        record("user", "No time zone", 0, timestamp="2026-11-20T10:00:00"),
    )
    with path.open("ab") as file:
        file.write(b'{"type": "user", "message": {"content": "half \xc3')

    output = run_import(source)

    assert "6 unreadable lines" in output
    assert notes()["20261120-aaa.md"] == complete
    assert "Other" in notes()["20261120-bbb.md"]


def test_an_unexpected_session_id_does_not_stop_the_import(source, notes):
    write_session(
        source,
        "aaa",
        record("user", "Good", 0, sessionId="aaa"),
        record("user", "Odd", 1, sessionId=None),
    )

    run_import(source)

    [note] = notes().values()
    assert ")\nGood\n" in note and ")\nOdd\n" in note


def test_a_file_that_cannot_be_read_is_skipped_and_reported(source, notes):
    write_session(source, "bbb", record("user", "Good", 1))
    (source / "aaa.jsonl").mkdir()  # Reading a directory fails on every platform.

    output = run_import(source)

    assert "Skipped 1 unreadable files" in output
    assert set(notes()) == {"20261120-bbb.md"}


def test_a_session_with_an_unreadable_file_keeps_its_complete_note(source, notes):
    write_session(source / "one", "aaa", record("user", "First", 0))
    second = write_session(source / "two", "aaa", record("user", "Second", 1))
    write_session(source, "bbb", record("user", "Other", 2))
    run_import(source)
    complete = notes()
    assert "First" in complete["20261120-aaa.md"] and "Second" in complete["20261120-aaa.md"]

    second.unlink()
    second.mkdir()  # Reading a directory fails on every platform.
    output = run_import(source)

    assert "Skipped 1 unreadable files" in output
    assert "Imported 1 sessions" in output
    assert notes() == complete


def test_windows_line_endings_do_not_double_the_line_breaks(source, isolated_home):
    write_session(source, "aaa", record("user", "First line\r\nSecond line", 0))

    run_import(source)

    [path] = (isolated_home / "sessions").glob("*.md")
    assert f"First line{os.linesep}Second line".encode() in path.read_bytes()


def test_text_that_cannot_be_encoded_does_not_stop_the_import(source, notes):
    half_emoji = "\ud83d"
    write_session(source, "aaa", record("user", f"Broken {half_emoji} text", 0))
    write_session(
        source,
        "bbb",
        record("user", "Next", 1),
        {"type": "custom-title", "customTitle": f"Title {half_emoji}"},
    )

    run_import(source)

    assert "Broken ? text" in notes()["20261120-aaa.md"]
    assert "title: Title ?\n" in notes()["20261120-bbb.md"]


def test_session_without_conversation_creates_no_note(source, notes):
    write_session(source, "aaa", {"type": "mode", "mode": "plan"})
    write_session(source, "bbb", record("user", "Good", 0))

    output = run_import(source)

    assert "Imported 1 sessions" in output
    assert "Skipped" not in output
    assert set(notes()) == {"20261120-bbb.md"}


@pytest.mark.parametrize("name", [None, "notes.txt", "export.json"])
def test_says_so_when_there_is_nothing_to_import(source, name):
    source.mkdir()
    if name:
        source = source / name
        source.write_text('[{"title": "Not a session"}]', encoding="utf-8")

    result = runner.invoke(app, ["import", "claude-code", str(source), "--project", "main"])

    assert result.exit_code == 1
    assert "No readable Claude Code conversations" in result.output
    assert "Import complete" not in result.output


def test_writes_only_to_the_named_project(source, tmp_path):
    write_session(source, "aaa", record("user", "Private", 0))
    config_manager = ConfigManager()
    config = config_manager.load_config()
    config.projects["other"] = ProjectEntry(path=str(tmp_path / "other"))
    config_manager.save_config(config)

    result = runner.invoke(app, ["import", "claude-code", str(source), "--project", "other"])

    assert result.exit_code == 0, result.output
    [note] = tmp_path.rglob("20261120-aaa.md")
    assert note.parent == tmp_path / "other" / "conversations"
    assert "permalink: other/conversations/20261120-aaa\n" in note.read_text(encoding="utf-8")


def test_refuses_a_project_without_a_local_directory(source, tmp_path, monkeypatch):
    """A cloud-only project has an empty path, which would mean the current directory."""
    write_session(source, "aaa", record("user", "Private", 0))
    config_manager = ConfigManager()
    config = config_manager.load_config()
    config.projects["remote"] = ProjectEntry(path="", mode=ProjectMode.CLOUD)
    config_manager.save_config(config)
    current = tmp_path / "current"
    current.mkdir()
    monkeypatch.chdir(current)

    result = runner.invoke(app, ["import", "claude-code", str(source), "--project", "remote"])

    assert result.exit_code == 1
    assert "Project 'remote' has no local directory" in result.output
    assert list(current.iterdir()) == []


def test_requires_an_existing_source_and_a_known_project(tmp_path, source):
    missing = runner.invoke(
        app, ["import", "claude-code", str(tmp_path / "missing"), "--project", "main"]
    )
    assert missing.exit_code == 2

    write_session(source, "aaa", record("user", "Hello", 0))
    no_project = runner.invoke(app, ["import", "claude-code", str(source)])
    assert no_project.exit_code == 2

    empty = runner.invoke(app, ["import", "claude-code", str(source), "--project", ""])
    assert empty.exit_code == 2

    unknown = runner.invoke(app, ["import", "claude-code", str(source), "--project", "nope"])
    assert unknown.exit_code == 1
    assert "Project 'nope' not found" in unknown.output


def test_help_warns_about_pasted_secrets_and_replaced_notes():
    output = runner.invoke(app, ["import", "claude-code", "--help"]).output

    assert "password" in output
    assert "replaces its note" in output
