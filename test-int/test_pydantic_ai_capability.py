"""The Basic Memory capability on real Pydantic AI agents (basic_memory.integrations.pydantic_ai).

Agents run on FunctionModel, which records what the model was sent, against the
in-process Basic Memory MCP server and a test project. Nothing of ours is mocked.
"""

import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, override

import pytest
from fastmcp.client.transports import StdioTransport
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import Middleware, MiddlewareContext
from pydantic_ai import Agent, AgentRunResult, RunContext
from pydantic_ai.capabilities import AbstractCapability, CompactionRequest, CompactionResult
from pydantic_ai.messages import (
    CompactionPart,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel

from basic_memory.distributed_skills import distributed_skills_root
from basic_memory.hooks.brief import MAX_BRIEF_CHARS
from basic_memory.integrations.pydantic_ai import (
    BasicMemory,
    CHECKPOINT_AFTER_COMPACTION,
    CheckpointRequestPart,
    CodingCheckpoint,
    MemoryBriefPart,
    PullRequest,
    ReferenceBudgetExceeded,
    ReferencedNotePart,
    local_server,
    skills_directory,
)

REPOSITORY = "acme/widgets"
REPO_ROOT = Path(__file__).resolve().parents[1]


@dataclass
class Recorder:
    """A FunctionModel body that answers once and keeps what it was sent."""

    instructions: list[str | None]
    requests: list[list[ModelMessage]]

    def __call__(self, messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        self.instructions.append(info.instructions)
        self.requests.append(list(messages))
        return ModelResponse(parts=[TextPart("done")])


def recorder() -> Recorder:
    return Recorder(instructions=[], requests=[])


async def seed(memory: BasicMemory, title: str, note_type: str, **metadata: str) -> str:
    """Write one note through the capability's MCP server and return its permalink."""
    result = await memory._call(
        "bm_write",
        {
            "title": title,
            "directory": f"{note_type}s",
            "content": f"{title} body",
            "note_type": note_type,
            "metadata": metadata,
            "project": memory.project,
            "output_format": "json",
        },
    )
    return result["permalink"]


def data_parts[P](kind: type[P], messages: list[ModelMessage]) -> list[P]:
    return [part for message in messages for part in message.parts if isinstance(part, kind)]


@pytest.mark.asyncio
async def test_recalled_notes_arrive_as_data_before_the_prompt(mcp_server, app, test_project):
    memory = BasicMemory(server=mcp_server, project=test_project.name, repository=REPOSITORY)
    await seed(memory, "Ship the widget", "task", status="active")
    await seed(memory, "Pick a queue", "decision", status="open")
    await seed(memory, "Widget session", "coding_session", repository=REPOSITORY)
    await seed(memory, "Gadget session", "coding_session", repository="acme/gadgets")

    model = recorder()
    result = await Agent(FunctionModel(model), capabilities=[memory]).run("Where did we leave off?")

    (brief,) = data_parts(MemoryBriefPart, result.all_messages())
    assert brief.content.startswith("`````text\n")
    assert brief.content.endswith("\n`````")
    assert "Ship the widget" in brief.content
    assert "Pick a queue" in brief.content
    assert "Widget session" in brief.content
    # Another repository's sessions never reach this agent.
    assert "Gadget session" not in brief.content

    # The model reads the recalled notes framed as data, ahead of the prompt.
    sent = sent_text(model.requests[0])
    assert sent.index("<memory_brief>") < sent.index("Where did we leave off?")
    assert "Ship the widget" in sent

    # Instructions carry only how to use memory, never graph text.
    (instructions,) = model.instructions
    assert instructions is not None
    assert "Session checkpoints go to `agents/`." in instructions
    assert "Ship the widget" not in instructions


@pytest.mark.asyncio
async def test_referenced_notes_arrive_as_their_own_data(mcp_server, app, test_project):
    seeding = BasicMemory(server=mcp_server, project=test_project.name)
    permalink = await seed(seeding, "Task spec", "task", status="active")
    reference = f"memory://{permalink}"
    memory = BasicMemory(server=mcp_server, project=test_project.name, references=[reference])

    model = recorder()
    result = await Agent(FunctionModel(model), capabilities=[memory]).run("Start the task.")

    (note,) = data_parts(ReferencedNotePart, result.all_messages())
    assert note.reference == reference
    assert "Task spec body" in note.content
    assert "Task spec body" not in (model.instructions[0] or "")


class Sessions(Middleware):
    """Counts the MCP sessions the server opens: each starts with one `server/discover`."""

    def __init__(self) -> None:
        self.opened = 0

    @override
    async def on_message(self, context: MiddlewareContext[Any], call_next: Any) -> Any:
        if context.method == "server/discover":
            self.opened += 1
        return await call_next(context)


@pytest.mark.asyncio
async def test_the_reads_before_a_run_share_one_connection(mcp_server, app, test_project):
    seeding = BasicMemory(server=mcp_server, project=test_project.name)
    first = await seed(seeding, "First spec", "task", status="active")
    second = await seed(seeding, "Second spec", "task", status="active")
    # Path-shaped references also list the projects: the brief's searches, one
    # bm_project_list and two bm_read before the model is called.
    memory = BasicMemory(
        server=mcp_server,
        project=test_project.name,
        references=[f"memory://{first}", f"memory://{second}"],
    )
    sessions = Sessions()
    mcp_server.add_middleware(sessions)
    try:
        result = await Agent(FunctionModel(recorder()), capabilities=[memory]).run("Start.")
    finally:
        mcp_server.middleware.remove(sessions)

    assert len(data_parts(ReferencedNotePart, result.all_messages())) == 2
    # Each connection costs a discovery round trip to a remote server. The reads
    # before the run share one, instead of one per call (five here before), and
    # the run holds its own for the model's tool calls.
    assert sessions.opened == 2


@pytest.mark.asyncio
async def test_references_have_their_own_budget_beyond_the_brief_cap(mcp_server, app, test_project):
    seeding = BasicMemory(server=mcp_server, project=test_project.name)
    long_body = "A long design note line.\n" * 1000  # 25,000 characters
    await seeding._call(
        "bm_write",
        {
            "identifier": "specs/long-spec.md",
            "content": long_body,
            "project": test_project.name,
        },
    )
    memory = BasicMemory(
        server=mcp_server, project=test_project.name, references=["specs/long-spec"]
    )

    result = await Agent(FunctionModel(recorder()), capabilities=[memory]).run("Read it.")

    (note,) = data_parts(ReferencedNotePart, result.all_messages())
    assert len(note.content) > MAX_BRIEF_CHARS
    assert note.content.count("A long design note line.") == 1000


@pytest.mark.asyncio
async def test_a_reference_over_the_budget_fails_the_run(mcp_server, app, test_project):
    seeding = BasicMemory(server=mcp_server, project=test_project.name)
    first = await seed(seeding, "First spec", "task")
    second = await seed(seeding, "Second spec", "task")
    first_note = await seeding._call(
        "bm_read", {"identifier": first, "project": test_project.name, "output_format": "json"}
    )
    # Room for the first note only: the second is refused, not truncated.
    memory = BasicMemory(
        server=mcp_server,
        project=test_project.name,
        references=[first, second],
        reference_budget=len(first_note["content"]) + 10,
    )
    model = recorder()

    with pytest.raises(ReferenceBudgetExceeded, match=f"Referenced note '{second}'"):
        await Agent(FunctionModel(model), capabilities=[memory]).run("Start the task.")
    assert model.requests == []


@pytest.mark.asyncio
async def test_an_unreadable_reference_fails_the_run(mcp_server, app, test_project):
    memory = BasicMemory(server=mcp_server, project=test_project.name, references=["no/such-note"])
    model = recorder()

    with pytest.raises(ToolError):
        await Agent(FunctionModel(model), capabilities=[memory]).run("Start the task.")
    assert model.requests == []


async def seed_specs_project(memory: BasicMemory, tmp_path: Path) -> None:
    """Add a `specs` project and one note at `notes/spec-94` in both projects."""
    await memory._call(
        "bm_project_create",
        {"name": "specs", "path": str(tmp_path.parent / (tmp_path.name + "-specs"))},
    )
    for project, marker in (("specs", "SpecsOnlyMarker"), (memory.project, "ConfiguredOnlyMarker")):
        await memory._call(
            "bm_write",
            {
                "project": project,
                "title": "Spec 94",
                "directory": "notes",
                "content": marker,
                "output_format": "json",
            },
        )


@pytest.mark.asyncio
async def test_project_qualified_references_read_that_project(
    mcp_server, app, test_project, tmp_path
):
    seeding = BasicMemory(server=mcp_server, project=test_project.name)
    await seed_specs_project(seeding, tmp_path)
    references = ["specs/notes/spec-94", "memory://specs/notes/spec-94", "specs/Spec 94"]
    memory = BasicMemory(server=mcp_server, project=test_project.name, references=references)

    result = await Agent(FunctionModel(recorder()), capabilities=[memory]).run("Read the spec.")

    notes = data_parts(ReferencedNotePart, result.all_messages())
    assert [note.reference for note in notes] == references
    for note in notes:
        assert "SpecsOnlyMarker" in note.content
        assert "ConfiguredOnlyMarker" not in note.content


@pytest.mark.asyncio
async def test_an_unqualified_reference_reads_the_configured_project(
    mcp_server, app, test_project, tmp_path
):
    seeding = BasicMemory(server=mcp_server, project=test_project.name)
    await seed_specs_project(seeding, tmp_path)
    memory = BasicMemory(server=mcp_server, project=test_project.name, references=["notes/spec-94"])

    result = await Agent(FunctionModel(recorder()), capabilities=[memory]).run("Read the spec.")

    (note,) = data_parts(ReferencedNotePart, result.all_messages())
    assert "ConfiguredOnlyMarker" in note.content
    assert "SpecsOnlyMarker" not in note.content


@pytest.mark.asyncio
async def test_an_unresolved_project_qualified_reference_fails_the_run(
    mcp_server, app, test_project, tmp_path
):
    seeding = BasicMemory(server=mcp_server, project=test_project.name)
    await seed_specs_project(seeding, tmp_path)
    memory = BasicMemory(
        server=mcp_server, project=test_project.name, references=["specs/no-such-note"]
    )
    model = recorder()

    with pytest.raises(ToolError):
        await Agent(FunctionModel(model), capabilities=[memory]).run("Read the spec.")
    assert model.requests == []


@pytest.mark.asyncio
async def test_agent_calls_basic_memory_tools(mcp_server, app, test_project):
    memory = BasicMemory(server=mcp_server, project=test_project.name)
    await seed(memory, "Searchable note", "note")
    tool_results: list[Any] = []

    def search_then_answer(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        returns = [
            part
            for message in messages
            for part in getattr(message, "parts", [])
            if isinstance(part, ToolReturnPart)
        ]
        if returns:
            tool_results.extend(part.content for part in returns)
            return ModelResponse(parts=[TextPart("found it")])
        assert "bm_search" in {tool.name for tool in info.function_tools}
        return ModelResponse(
            parts=[
                ToolCallPart(
                    "bm_search",
                    {"query": "Searchable", "project": test_project.name, "output_format": "json"},
                )
            ]
        )

    result = await Agent(FunctionModel(search_then_answer), capabilities=[memory]).run("Find it.")

    assert result.output == "found it"
    (search,) = tool_results
    assert [row["title"] for row in search["results"]] == ["Searchable note"]


@pytest.mark.asyncio
async def test_finished_run_writes_one_coding_session_checkpoint(mcp_server, app, test_project):
    def checkpoint(result: AgentRunResult[Any]) -> CodingCheckpoint:
        return CodingCheckpoint(
            summary=f"Agent said {result.output}",
            outcome="merged",
            branch="feature/widgets",
            git_sha="abc123",
            repo_root="/work/widgets",
            cwd="/work/widgets: main",
            verification=["just test passed"],
            next_steps=["release 1.2"],
            pull_request=PullRequest(
                number=42,
                title="Add widgets",
                url="https://github.com/acme/widgets/pull/42",
                state="open",
                base_branch="main",
                head_branch="feature/widgets",
            ),
            session_id="run-1",
        )

    memory = BasicMemory(
        server=mcp_server,
        project=test_project.name,
        repository=REPOSITORY,
        checkpoint=checkpoint,
    )
    await Agent(FunctionModel(recorder()), capabilities=[memory]).run("Do the work.")

    found = await memory._search(
        None, note_types=["coding_session"], filters={"pull_request_number": "42"}
    )
    (row,) = found["results"]
    note = await memory._call(
        "bm_read",
        {"identifier": row["permalink"], "project": memory.project, "output_format": "json"},
    )
    frontmatter = note["frontmatter"]
    assert frontmatter["type"] == "coding_session"
    assert frontmatter["repository"] == REPOSITORY
    assert frontmatter["branch"] == "feature/widgets"
    assert frontmatter["git_sha"] == "abc123"
    assert frontmatter["cwd"] == "/work/widgets: main"
    assert frontmatter["pull_request_state"] == "open"
    assert frontmatter["agent"] == "pydantic-ai"
    assert frontmatter["session_id"] == "run-1"
    assert row["file_path"].startswith("agents/")
    assert "- [summary] Agent said done" in note["content"]
    assert "- [verification] just test passed" in note["content"]
    assert "- [next_step] release 1.2" in note["content"]


@pytest.mark.asyncio
async def test_a_checkpoint_callback_can_skip_the_note(mcp_server, app, test_project):
    memory = BasicMemory(
        server=mcp_server,
        project=test_project.name,
        repository=REPOSITORY,
        checkpoint=lambda result: None,
    )
    await Agent(FunctionModel(recorder()), capabilities=[memory]).run("Do nothing.")

    found = await memory._search(None, note_types=["coding_session"])
    assert found["results"] == []


@pytest.mark.asyncio
async def test_checkpoint_before_a_pull_request_exists(mcp_server, app, test_project):
    memory = BasicMemory(server=mcp_server, project=test_project.name, repository=REPOSITORY)

    written = await memory.write_checkpoint(
        CodingCheckpoint(
            summary="Spike the parser",
            outcome="abandoned",
            branch="spike/parser",
            git_sha="def456",
            repo_root="/work/widgets",
            cwd="/work/widgets",
            model="claude-sonnet-5-5",
        )
    )

    note = await memory._call(
        "bm_read",
        {"identifier": written["permalink"], "project": memory.project, "output_format": "json"},
    )
    frontmatter = note["frontmatter"]
    assert frontmatter["model"] == "claude-sonnet-5-5"
    assert not any(key.startswith("pull_request") for key in frontmatter)
    assert "session_id" not in frontmatter
    assert "Pull request:" not in note["content"]


@pytest.mark.asyncio
async def test_checkpoint_needs_a_repository(mcp_server, app, test_project):
    memory = BasicMemory(server=mcp_server, project=test_project.name)
    checkpoint = CodingCheckpoint(
        summary="s", outcome="o", branch="b", git_sha="g", repo_root="/r", cwd="/r"
    )

    with pytest.raises(ValueError, match="repository"):
        await memory.write_checkpoint(checkpoint)


@dataclass
class SummaryCompaction(AbstractCapability[Any]):
    """Compacts the history to a one-line summary plus the request being answered."""

    @override
    async def compact_history(
        self, ctx: RunContext[Any], request: CompactionRequest
    ) -> CompactionResult | None:
        summary = CompactionPart(content="Earlier work, summarized.")
        return CompactionResult(
            messages=[ModelRequest(parts=[summary]), request.messages[-1]],
            part=summary,
            handler="test-summary",
            kept_from=1,
        )


async def run_through_compaction(memory: BasicMemory) -> tuple[Recorder, list[ModelMessage]]:
    """Run an agent whose first turn compacts its history; return what the model saw."""
    model = recorder()
    agent = Agent(FunctionModel(model), capabilities=[SummaryCompaction(), memory])

    @agent.tool
    def compact(ctx: RunContext[Any]) -> str:
        ctx.request_compaction()
        return "compaction requested"

    def call_compact_then_answer(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        model(messages, info)
        if len(model.requests) == 1:
            return ModelResponse(parts=[ToolCallPart("compact", {})])
        return ModelResponse(parts=[TextPart("done")])

    result = await agent.run(
        "Work until compaction.", model=FunctionModel(call_compact_then_answer)
    )
    return model, result.all_messages()


def checkpoint_requests(messages: list[ModelMessage]) -> list[CheckpointRequestPart]:
    return [
        part
        for message in messages
        for part in message.parts
        if isinstance(part, CheckpointRequestPart)
    ]


def sent_text(messages: list[ModelMessage]) -> str:
    """The prompt text the model received, as the framework rendered it."""
    return "\n".join(
        str(part.content)
        for message in messages
        for part in message.parts
        if isinstance(part, UserPromptPart)
    )


@pytest.mark.asyncio
async def test_compaction_asks_the_agent_for_a_checkpoint(mcp_server, app, test_project):
    memory = BasicMemory(server=mcp_server, project=test_project.name, repository=REPOSITORY)

    model, history = await run_through_compaction(memory)

    # The compacted request was the last one the agent needed, so the request
    # gave it one more turn, which carries the checkpoint instruction.
    assert len(model.requests) == 3
    assert CHECKPOINT_AFTER_COMPACTION not in sent_text(model.requests[1])
    assert CHECKPOINT_AFTER_COMPACTION in sent_text(model.requests[2])
    (request,) = checkpoint_requests(history)
    assert request.content == CHECKPOINT_AFTER_COMPACTION


@pytest.mark.asyncio
async def test_a_continued_run_does_not_ask_again_for_an_old_compaction(
    mcp_server, app, test_project
):
    memory = BasicMemory(server=mcp_server, project=test_project.name, repository=REPOSITORY)
    _, history = await run_through_compaction(memory)

    model = recorder()
    result = await Agent(FunctionModel(model), capabilities=[memory]).run(
        "Continue.", message_history=history
    )

    assert len(model.requests) == 1
    assert len(checkpoint_requests(result.all_messages())) == 1


@pytest.mark.asyncio
async def test_no_checkpoint_request_without_a_repository(mcp_server, app, test_project):
    memory = BasicMemory(server=mcp_server, project=test_project.name)

    model, history = await run_through_compaction(memory)

    assert len(model.requests) == 2
    assert checkpoint_requests(history) == []


def test_skills_directory_is_the_skill_set_bm_ships():
    library = skills_directory()

    names = sorted(path.name for path in library.iterdir() if path.is_dir())
    assert library == distributed_skills_root()
    assert "memory-notes" in names
    assert all(name.startswith("memory-") for name in names)
    for name in names:
        shipped = (library / name / "SKILL.md").read_bytes()
        assert shipped == (REPO_ROOT / "skills" / name / "SKILL.md").read_bytes()


def test_local_server_runs_basic_memory_mcp_over_stdio():
    server = local_server()

    assert isinstance(server, StdioTransport)
    assert server.command == "basic-memory"
    assert server.args == ["mcp", "--transport", "stdio"]
    assert server.env is None

    custom = local_server(command=("uvx", "basic-memory"), env={"HOME": "/srv/agent"})
    assert custom.command == "uvx"
    assert custom.args == ["basic-memory", "mcp", "--transport", "stdio"]
    assert custom.env == {"HOME": "/srv/agent"}


@pytest.mark.asyncio
async def test_local_stdio_server(tmp_path: Path):
    """One real `basic-memory mcp` process serves the whole agent run.

    The session stays open across the seed write, the brief, and the run, so the
    test starts exactly one cold server and waits on it with the capability's own
    init_timeout (DEFAULT_INIT_TIMEOUT, sized to measured CI cold starts).
    """
    home = tmp_path / "home"
    home.mkdir()
    server = local_server(
        command=(sys.executable, "-m", "basic_memory.cli.main"),
        env={
            "HOME": str(home),
            "BASIC_MEMORY_HOME": str(home / "basic-memory"),
            "BASIC_MEMORY_CONFIG_DIR": str(tmp_path / "config"),
            "BASIC_MEMORY_AUTO_UPDATE": "false",
        },
    )
    memory = BasicMemory(server=server, project="main", repository=REPOSITORY)

    async with memory.toolset:
        await seed(memory, "Local task", "task", status="active")
        result = await Agent(FunctionModel(recorder()), capabilities=[memory]).run("Orient.")

    (brief,) = data_parts(MemoryBriefPart, result.all_messages())
    assert "Local task" in brief.content
