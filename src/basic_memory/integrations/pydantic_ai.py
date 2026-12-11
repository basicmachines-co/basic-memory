"""Basic Memory for Pydantic AI agents.

`BasicMemory` is one Pydantic AI capability that gives an agent what the Codex and
Claude Code plugins give a coding session:

- **Tools**: the `bm_*` tools of a Basic Memory MCP server the caller names (a URL,
  a FastMCP server, or `local_server()` for `basic-memory mcp` over stdio).
- **Brief**: per-run instructions with active tasks, open decisions, and recent
  `coding_session` notes for the configured repository, built by the same code as
  the SessionStart hook (`basic_memory.hooks.brief`). Graph text is fenced as
  reference data, not instructions.
- **References**: notes the caller names (permalinks or `memory://` URLs), read in
  full into the brief. A reference that cannot be read fails the run.
- **Checkpoint**: `write_checkpoint` writes one `coding_session` note from data the
  caller supplies; pass `checkpoint` to write it when a run finishes.
- **Compaction**: after the agent's history is compacted, the next request asks
  the agent to write a checkpoint, as the Codex plugin does after `/compact`.
- **Skills**: `skills_directory()` is the plugin skills (bm-orient, bm-checkpoint,
  bm-decide, bm-remember, bm-writing), ready for the Pydantic AI Harness `Skills`
  capability.

Unlike the CLI hooks, which fail open so a hook never disrupts an interactive
session, every Basic Memory call here raises on failure: an agent run is not a
session a person can repair by hand, so it must not continue on missing context.

Install with `pip install 'basic-memory[pydantic-ai]'`.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from copy import copy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from importlib.metadata import distribution
from pathlib import Path
from typing import Any, override

from fastmcp.client.transports import StdioTransport
from pydantic_ai import AgentRunResult, RunContext
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.mcp import MCPToolset, MCPToolsetClient
from pydantic_ai.messages import (
    CompactionPart,
    InstructionCapabilityPart,
    ModelMessage,
    ModelResponse,
    OperatorSource,
)
from pydantic_ai.models import ModelRequestContext

from basic_memory.hooks.brief import (
    CODING_SESSION_PROFILE,
    MAX_BRIEF_CHARS,
    PYDANTIC_AI_PROFILE,
    ReferencedNote,
    build_brief,
    clip,
)

AGENT_NAME = "pydantic-ai"
SKILLS_RESOURCE_PATH = "basic_memory/data/pydantic_ai/skills"


# --- Skills ---


def skills_directory() -> Path:
    """The Basic Memory plugin skills, as a skill library directory.

    Pass it to the Pydantic AI Harness `Skills` capability:
    `Skills(directories=[skills_directory()])`. The skills are the Codex plugin's
    own SKILL.md files, shipped in the wheel, not a copy kept here.
    """
    root = distribution("basic-memory").locate_file(SKILLS_RESOURCE_PATH)
    # Trigger: a zipped or partial install. Why: an empty library would silently
    # offer the agent no skills. Outcome: the caller sees the missing directory.
    if not isinstance(root, Path) or not root.is_dir():  # pragma: no cover
        raise RuntimeError(f"Basic Memory skills are missing from the install: {root}")
    return root


# --- MCP server ---


def local_server(
    command: Sequence[str] = ("basic-memory",), env: dict[str, str] | None = None
) -> StdioTransport:
    """`basic-memory mcp` over stdio, reading this machine's Basic Memory config.

    `env` replaces the child's environment; leave it out to pass the usual
    variables (HOME, PATH, USER) through.
    """
    program, *args = command
    return StdioTransport(command=program, args=[*args, "mcp", "--transport", "stdio"], env=env)


# --- Checkpoint data ---


@dataclass(frozen=True)
class PullRequest:
    """The pull request a checkpoint belongs to. The schema wants every field."""

    number: int
    title: str
    url: str
    state: str  # open, closed, or merged
    base_branch: str
    head_branch: str


@dataclass(frozen=True)
class CodingCheckpoint:
    """What the caller knows at the end of the agent's work, for one coding_session note."""

    summary: str
    outcome: str
    branch: str
    git_sha: str
    repo_root: str
    cwd: str
    verification: Sequence[str] = ()
    next_steps: Sequence[str] = ()
    pull_request: PullRequest | None = None
    session_id: str | None = None
    model: str | None = None


@dataclass(kw_only=True)
class CheckpointRequestPart(InstructionCapabilityPart, namespace="basic_memory"):
    """The post-compaction request for a checkpoint, in the application's voice."""


CHECKPOINT_AFTER_COMPACTION = (
    "Basic Memory checkpoint required after compaction. Write one coding_session "
    "note with bm_write now, following the bm-checkpoint skill if it is loaded: the "
    "problem, approach, actual changes, verification, decisions, blockers, and next "
    "action from the compacted context. Do not write a transcript dump."
)


def latest_compaction(messages: Sequence[ModelMessage]) -> CompactionPart | None:
    """The newest compaction summary in a history, or None."""
    for message in reversed(messages):
        for part in reversed(message.parts):
            if isinstance(part, CompactionPart):
                return part
    return None


def checkpoint_note(
    checkpoint: CodingCheckpoint,
    *,
    project: str,
    repository: str,
    now: datetime,
) -> tuple[str, str, dict[str, Any]]:
    """Build the coding_session note (title, body, frontmatter) per schemas/coding-session.md."""
    iso = now.isoformat(timespec="seconds")
    # Second precision keeps the title, and so the permalink, unique across
    # checkpoints written in the same minute.
    title = (
        f"{PYDANTIC_AI_PROFILE.checkpoint_title_prefix} {now.strftime('%Y-%m-%d %H:%M:%S')} "
        f"— {clip(checkpoint.summary, 40)}"
    )
    metadata: dict[str, Any] = {
        "status": "open",
        "started": iso,
        "ended": iso,
        "project": project,
        "repository": repository,
        "repo_root": checkpoint.repo_root,
        "cwd": checkpoint.cwd,
        "branch": checkpoint.branch,
        "git_sha": checkpoint.git_sha,
        "agent": AGENT_NAME,
        "capture": "deliberate",
    }
    if checkpoint.session_id:
        metadata["session_id"] = checkpoint.session_id
    if checkpoint.model:
        metadata["model"] = checkpoint.model
    pull_request = checkpoint.pull_request
    if pull_request is not None:
        metadata.update(
            {
                # PR numbers are identifiers, not quantities: strings keep exact
                # metadata queries portable across SQLite and Postgres.
                "pull_request_number": str(pull_request.number),
                "pull_request_title": pull_request.title,
                "pull_request_url": pull_request.url,
                "pull_request_state": pull_request.state,
                "pull_request_base": pull_request.base_branch,
                "pull_request_head": pull_request.head_branch,
            }
        )

    body = [
        f"# {title}",
        "",
        "## Summary",
        checkpoint.summary,
        "",
        "## Outcome",
        checkpoint.outcome,
        "",
        "## Repository",
        f"- Repository: `{repository}`",
        f"- Branch: `{checkpoint.branch}`",
        f"- Git SHA: `{checkpoint.git_sha}`",
    ]
    if pull_request is not None:
        body.append(f"- Pull request: #{pull_request.number} — {pull_request.url}")
    body += [
        "",
        "## Observations",
        f"- [summary] {clip(checkpoint.summary, 300)}",
        f"- [outcome] {clip(checkpoint.outcome, 300)}",
        *[f"- [verification] {item}" for item in checkpoint.verification],
        *[f"- [next_step] {item}" for item in checkpoint.next_steps],
    ]
    return title, "\n".join(body), metadata


# --- The capability ---


@dataclass(kw_only=True)
class BasicMemory(AbstractCapability[Any]):
    """Basic Memory tools, brief, references, and checkpoints for a Pydantic AI agent.

    `server` is anything `MCPToolset` accepts: a URL (with `headers` for auth), a
    FastMCP server, or `local_server()`. `project` names the Basic Memory project
    every call reads and writes. With `repository` (owner/name), the brief recalls
    that repository's coding sessions and checkpoints can be written.
    """

    server: MCPToolsetClient
    project: str
    headers: dict[str, str] | None = None
    repository: str | None = None
    references: Sequence[str] = ()
    recall_timeframe: str = PYDANTIC_AI_PROFILE.default_recall_timeframe
    checkpoint_folder: str = PYDANTIC_AI_PROFILE.default_capture_folder
    checkpoint_on_compact: bool = True
    # Called with the finished run's result; a CodingCheckpoint is written, None skips.
    checkpoint: Callable[[AgentRunResult[Any]], CodingCheckpoint | None] | None = None
    id: str | None = "basic-memory"

    toolset: MCPToolset[Any] = field(init=False, repr=False)
    # Per-run state, set on the copy `for_run` returns: the run's brief and the
    # newest compaction already answered with a checkpoint request.
    _instructions: str | None = field(default=None, init=False, repr=False)
    _latest_compaction: CompactionPart | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        # An explicit toolset id keeps tool names stable under durable execution.
        self.toolset = MCPToolset(self.server, id="basic-memory", headers=self.headers)

    @override
    def get_toolset(self) -> MCPToolset[Any]:
        return self.toolset

    @override
    def get_instructions(self) -> str | None:
        return self._instructions

    @override
    async def for_run(self, ctx: RunContext[Any]) -> BasicMemory:
        # A shallow copy shares the toolset (one server connection per run) and
        # carries this run's brief, so concurrent runs never see each other's.
        run = copy(self)
        run._instructions = await self.brief()
        return run

    # --- Basic Memory calls through the MCP server ---

    async def _call(self, tool: str, arguments: dict[str, Any]) -> Any:
        """Call one Basic Memory tool; a tool error raises `fastmcp.exceptions.ToolError`."""
        async with self.toolset:
            result = await self.toolset.client.call_tool(tool, arguments)
        return result.data

    async def _search(
        self,
        project: str | None,
        /,
        *,
        note_types: list[str],
        filters: dict[str, Any] | None = None,
        since: str | None = None,
    ) -> dict[str, Any]:
        """The brief's search, as bm_search: five note rows for these filters."""
        arguments: dict[str, Any] = {
            "project": project or self.project,
            "note_types": note_types,
            "page_size": 5,
            "output_format": "json",
        }
        if filters is not None:
            arguments["filters"] = filters
        if since is not None:
            arguments["since"] = since
        return await self._call("bm_search", arguments)

    async def read_reference(self, reference: str) -> ReferencedNote:
        """Read one referenced note in full, frontmatter included."""
        result = await self._call(
            "bm_read",
            {"identifier": reference, "project": self.project, "output_format": "json"},
        )
        return ReferencedNote(reference=reference, content=result["content"])

    async def brief(self) -> str:
        """Build this run's brief: the session-start brief plus the referenced notes."""
        references = [await self.read_reference(reference) for reference in self.references]
        cfg: dict[str, Any] = {
            "primaryProject": self.project,
            "recallTimeframe": self.recall_timeframe,
            "captureFolder": self.checkpoint_folder,
        }
        if self.repository is not None:
            cfg["sessionProfile"] = CODING_SESSION_PROFILE
            cfg["repository"] = self.repository
        brief = await build_brief(
            self._search, PYDANTIC_AI_PROFILE, cfg, configured=True, references=references
        )
        return brief[:MAX_BRIEF_CHARS]

    async def write_checkpoint(self, checkpoint: CodingCheckpoint) -> dict[str, Any]:
        """Write one coding_session note and return bm_write's JSON result."""
        if self.repository is None:
            raise ValueError("BasicMemory needs `repository` to write a coding_session checkpoint")
        title, content, metadata = checkpoint_note(
            checkpoint,
            project=self.project,
            repository=self.repository,
            now=datetime.now(timezone.utc),
        )
        return await self._call(
            "bm_write",
            {
                "title": title,
                "directory": self.checkpoint_folder,
                "content": content,
                "note_type": PYDANTIC_AI_PROFILE.coding_session_note_type,
                "tags": list(PYDANTIC_AI_PROFILE.checkpoint_tags),
                # Frontmatter as metadata: bm_write quotes it, so a YAML-special
                # value (a cwd with a colon) cannot break the note.
                "metadata": metadata,
                "project": self.project,
                "output_format": "json",
            },
        )

    # --- Run hooks ---

    @override
    async def before_run(self, ctx: RunContext[Any]) -> None:
        # A compaction already in the history passed to this run was handled by
        # the run that made it.
        self._latest_compaction = latest_compaction(ctx.messages)

    @override
    async def after_run(
        self, ctx: RunContext[Any], *, result: AgentRunResult[Any]
    ) -> AgentRunResult[Any]:
        # Trigger: the caller asked for a checkpoint when a run finishes.
        # Why: the caller, not the model, knows the verified outcome, branch and SHA.
        # Outcome: one coding_session note, or none when the callback returns None.
        if self.checkpoint is not None:
            checkpoint = self.checkpoint(result)
            if checkpoint is not None:
                await self.write_checkpoint(checkpoint)
        return result

    @override
    async def after_model_request(
        self,
        ctx: RunContext[Any],
        *,
        request_context: ModelRequestContext,
        response: ModelResponse,
    ) -> ModelResponse:
        # Trigger: the request just answered was sent with a compaction this run
        #          has not seen yet.
        # Why: the details a checkpoint needs now exist only in the summary; the
        #      Codex plugin asks for the checkpoint at the same point. An event
        #      listener would also see the compaction, but listening to events
        #      makes every run stream, which not every caller's model supports.
        # Outcome: the next request carries the checkpoint instruction; when the
        #          agent would otherwise end, it gets one more turn to write it.
        compaction = latest_compaction(request_context.messages)
        if compaction is not None and compaction != self._latest_compaction:
            self._latest_compaction = compaction
            if self.checkpoint_on_compact and self.repository is not None:
                ctx.enqueue(
                    CheckpointRequestPart(
                        content=CHECKPOINT_AFTER_COMPACTION, source=OperatorSource()
                    )
                )
        return response
