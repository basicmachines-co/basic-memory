"""Claude Code session transcript import service for Basic Memory.

Claude Code writes one JSONL file per session, `<session-id>.jsonl`, and deletes
it after 30 days by default. The format is internal to Claude Code and changes
between versions. The pre-compact hook has its own reader (`_transcript_turns`), which
drops the dates and ids that this one needs to recognize copied messages.
"""

import json
import re
from collections.abc import Hashable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, override

from basic_memory.importers.claude_conversations_importer import ClaudeConversationsImporter

SENDERS = {"user": "human", "assistant": "assistant"}
# Records written under a user or assistant type that neither of them wrote:
# injected context, automatic summaries, subagents, tool results, and API errors.
EXCLUDED_FLAGS = (
    "isMeta",
    "isCompactSummary",
    "isSidechain",
    "toolUseResult",
    "isApiErrorMessage",
)
# What Claude Code itself writes in a person's message: whole blocks, or the start
# of one. The same tags further on are the person writing about them. The arguments
# of a slash command are the person's own words, so only their tags are removed.
# `browser` and `terminal` are common words, so they count only with the attribute
# that Claude Code gives them.
HARNESS_TAGS = (
    "agent-message",
    "bash-exit-code",
    "bash-input",
    "bash-stderr",
    "bash-stdout",
    "browser(?= tabGroupId=)",
    "browser_instruction",
    "command-message",
    "command-name",
    "cross-session-message",
    "ide_opened_file",
    "ide_selection",
    "local-command-caveat",
    "local-command-stderr",
    "local-command-stdout",
    "skill-format",
    "system-reminder",
    "task-notification",
    "teammate-message",
    "terminal(?= name=)",
)
HARNESS_TEXT = re.compile(
    rf"\A(?:\s*<({'|'.join(HARNESS_TAGS)})(?:\s[^>]*)?>.*?</\1>)+"
    r"(?:\s*<command-args>(?P<arguments>.*?)</command-args>)?"
    r"|\A\[Request interrupted by user[^\]]*\]\s*\Z",
    re.DOTALL,
)
MAX_TITLE_LENGTH = 80


@dataclass(slots=True)
class Turn:
    """The text of one transcript line."""

    sender: str
    text: str
    created_at: str
    message_id: str | None
    # Every way a copy of this line in another session can be recognized.
    identities: set[Hashable]


@dataclass(slots=True)
class Session:
    session_id: str
    turns: list[Turn] = field(default_factory=list)
    custom_title: str | None = None
    generated_title: str | None = None
    # The sessions this one was copied from, as far as its lines say.
    sources: set[str] = field(default_factory=set)
    unreadable_lines: int = 0
    unreadable_files: int = 0

    @property
    def title(self) -> str:
        title = self.custom_title or self.generated_title
        if not title:
            prompt = next((turn.text for turn in self.turns if turn.sender == "human"), "")
            title = prompt.partition("\n")[0][:MAX_TITLE_LENGTH].rstrip()
        return " ".join(_encodable(str(title)).split())

    @property
    def is_complete(self) -> bool:
        """Whether all files and lines of the conversation could be read.

        Part of a session must not replace the complete note of an earlier import.
        """
        return bool(self.turns) and not self.unreadable_files and not self.unreadable_lines

    def read(self, path: Path) -> None:
        """Add the conversation stored in one transcript file."""
        for line in path.read_bytes().split(b"\n"):
            if not line.strip():
                continue
            # Trigger: a session still being written can end in half a line.
            # Why: even one missing answer would truncate a previously archived note.
            # Outcome: count bad lines and exclude the entire session from deduplication.
            try:
                self._add_record(json.loads(line))
            except (AttributeError, KeyError, RecursionError, TypeError, ValueError):
                self.unreadable_lines += 1

    def _add_record(self, record: dict[str, Any]) -> None:
        self.custom_title = record.get("customTitle") or self.custom_title
        self.generated_title = record.get("aiTitle") or self.generated_title

        # A prompt written while the assistant works is stored as an attachment, and
        # can be stored again as a user line with the uuid named in `source_uuid`.
        queued = record.get("attachment") or {}
        if queued.get("type") == "queued_command" and queued["commandMode"] == "prompt":
            record = {
                **record,
                "type": "user",
                "origin": queued.get("origin"),
                "isMeta": queued.get("isMeta"),
            }
            message = {"content": queued["prompt"]}
        elif record.get("type") in SENDERS:
            message = record["message"]
        else:
            return
        origin = record.get("origin") or {"kind": "human"}
        if origin["kind"] != "human" or any(record.get(flag) for flag in EXCLUDED_FLAGS):
            return
        if record.get("promptSource") == "system":  # A prompt no person sent.
            return
        if message.get("model") == "<synthetic>":  # A reply no model wrote.
            return

        sender = SENDERS[record["type"]]
        content = message["content"]
        blocks = (
            [content]
            if isinstance(content, str)
            else [block["text"] for block in content if block["type"] == "text"]
        )
        if sender == "human":
            blocks = [HARNESS_TEXT.sub(r"\g<arguments>", block) for block in blocks]
        text = "\n\n".join(block for block in blocks if block.strip())
        text = _encodable(text).replace("\r\n", "\n").strip()
        if not text:
            return
        created_at = record["timestamp"]
        # The conversation importer compares dates, so each one needs a time zone.
        if datetime.fromisoformat(created_at).tzinfo is None:
            raise ValueError(f"No time zone in {created_at}")

        # A copied turn keeps its uuid, or names it in `forkedFrom`, or at least
        # keeps its time and text, depending on how the session was copied.
        identities: set[Hashable] = {(created_at, sender, text)}
        identities |= {record.get("uuid"), queued.get("source_uuid")} - {None}
        if source := record.get("forkedFrom"):
            identities.add(source["messageUuid"])
            self.sources.add(source["sessionId"])
        self.sources.add(record.get("sessionId", self.session_id))

        self.turns.append(Turn(sender, text, created_at, message.get("id"), identities))


def _encodable(text: str) -> str:
    """Replace half of a split emoji, which JSON can hold but a UTF-8 file cannot."""
    return text.encode("utf-8", "replace").decode("utf-8")


def read_sessions(source: Path) -> list[Session]:
    """Read one transcript, or every transcript under a directory."""
    paths = sorted(source.rglob("*.jsonl")) if source.is_dir() else [source]
    sessions: dict[str, Session] = {}
    for path in paths:
        # Subagents write their own `agent-*.jsonl` files next to the sessions.
        if path.name.startswith("agent-"):
            continue
        # The file name identifies the session: the lines of a desktop fork still
        # carry the parent's session id.
        session = sessions.setdefault(path.stem, Session(path.stem))
        try:
            session.read(path)
        except OSError:
            session.unreadable_files += 1
    # One session can be stored in two folders, and the paths do not follow its dates.
    for session in sessions.values():
        session.turns.sort(key=lambda turn: datetime.fromisoformat(turn.created_at))
    return list(sessions.values())


def _sources_first(sessions: list[Session]) -> list[Session]:
    """Order sessions so that each one comes after those it was copied from."""
    pending = {session.session_id: session for session in sessions if session.is_complete}
    ordered: list[Session] = []

    def place(session_id: str) -> None:
        if session := pending.pop(session_id, None):
            for source in sorted(session.sources, key=str):
                place(source)
            ordered.append(session)

    # A copy that does not name its source continued after the source stopped.
    for session in sorted(
        pending.values(),
        key=lambda session: (session.turns[-1].created_at, session.session_id),
    ):
        place(session.session_id)
    return ordered


def to_conversations(sessions: list[Session]) -> list[dict[str, Any]]:
    """Convert sessions to the claude.ai export shape, with each turn only once.

    A resumed or forked session starts with a copy of its source. The source is
    read first, when the copy names it, and keeps those turns.
    """
    conversations: list[dict[str, Any]] = []
    owners: dict[Hashable, str] = {}
    for session in _sources_first(sessions):
        messages: list[dict[str, Any]] = []
        shared_with: set[str] = set()
        previous_id: str | None = None
        for turn in session.turns:
            # A fork of a fork can name an intermediate UUID. Carry the original
            # owner forward so even a copy with no new turns points to its source.
            sources = {owners[key] for key in turn.identities if key in owners}
            owner = min(sources) if sources else session.session_id
            for key in turn.identities:
                owners.setdefault(key, owner)
            if sources:
                shared_with.update(sources)
                continue
            # One assistant message is stored as several lines sharing a message id.
            if turn.message_id and turn.message_id == previous_id:
                messages[-1]["text"] += f"\n\n{turn.text}"
            else:
                messages.append(
                    {"sender": turn.sender, "text": turn.text, "created_at": turn.created_at}
                )
            previous_id = turn.message_id

        # A copy imported alone may already have a note. Rewrite it in place
        # after its sources succeed, even when no unique messages remain.
        title = (
            session.title if messages else "Messages archived in " + ", ".join(sorted(shared_with))
        )
        conversations.append(
            {
                "uuid": session.session_id,
                "name": title,
                # The first line of the file, copied or not: this date is part of
                # the note's path, which must not depend on what else is imported.
                "created_at": session.turns[0].created_at,
                "updated_at": session.turns[-1].created_at,
                "chat_messages": messages,
            }
        )
    return conversations


class ClaudeCodeImporter(ClaudeConversationsImporter):
    """Service for importing Claude Code session transcripts."""

    @override
    def write_order(self, chats: list[dict[str, Any]]) -> list[dict[str, Any]]:
        # Sources come first. If one cannot be written, the import stops before it
        # removes the shared turns from the older note of a copy.
        return chats

    @override
    def path_name(self, chat: dict[str, Any], chat_name: str) -> str:
        # A session's title changes while it is in use; its id does not.
        return chat["uuid"]
