# Basic Memory for Pydantic AI agents

`basic_memory.integrations.pydantic_ai.BasicMemory` is a Pydantic AI capability. It
gives an agent what the harness plugins give a coding session:

- **Tools**: the `bm_*` tools of a Basic Memory MCP server.
- **Brief**: the project's active tasks, open decisions, and recent
  `coding_session` notes for the configured repository, from the same queries as
  the SessionStart hook (`basic_memory.hooks.brief`). They reach the model as data
  (a `MemoryBriefPart` in a `<memory_brief>` frame) ahead of the run's prompt. The
  run's instructions hold only the short guidance on how to use Basic Memory.
- **References**: notes you name (permalinks or `memory://` URLs), each read in
  full into its own data part (`ReferencedNotePart`, `<referenced_note>`). A
  reference may name its project — `specs/...`, `memory://specs/...`,
  `<workspace>/specs/...` — and is then read from that project, the same reading
  the `bm_*` tools give `<project>/path`; any other reference reads from
  `project`. A bare project name is a note title, not a route, and a name two
  workspaces hold raises `AmbiguousReferenceProject` rather than picking one.
  References share a budget of their own, `reference_budget` (100,000 characters
  by default), separate from the brief's 10,000-character cap. A note that does
  not fit fails the run with `ReferenceBudgetExceeded`; it is never truncated.
- **Checkpoint**: one `coding_session` note per
  [`integrations/shared/schemas/coding-session.md`](../integrations/shared/schemas/coding-session.md),
  from data you supply.
- **Compaction**: after the agent's history is compacted, the agent is asked to
  write a checkpoint before it ends.
- **Skills**: the Basic Memory skills bm ships (`skills/memory-*`, the set the MCP
  server serves as `skill://` resources), for the Pydantic AI Harness `Skills`
  capability.

Every Basic Memory call raises on failure. A reference that cannot be read or does
not fit its budget, or a brief query the server refuses, fails the run before the
model is called. The CLI hooks fail open instead, because they run inside an
interactive session.

## Install

```bash
pip install 'basic-memory[pydantic-ai]'
```

## Usage

```python
from pydantic_ai import Agent, AgentRunResult
from pydantic_ai_harness import Skills  # optional: pip install pydantic-ai-harness

from basic_memory.integrations.pydantic_ai import (
    BasicMemory,
    CodingCheckpoint,
    skills_directory,
)


def checkpoint(result: AgentRunResult[str]) -> CodingCheckpoint:
    # The caller knows what was verified; the model does not decide this.
    return CodingCheckpoint(
        summary=result.output,
        outcome="PR opened",
        branch="feature/widgets",
        git_sha="9f2c1e0",
        repo_root="/work/widgets",
        cwd="/work/widgets",
        verification=["just test: passed"],
        next_steps=["address review comments"],
    )


memory = BasicMemory(
    server="https://bm.example.com/mcp",  # or local_server() for `basic-memory mcp`
    headers={"Authorization": "Bearer bmc_..."},  # leave out where a gateway adds auth
    project="engineering",
    repository="acme/widgets",
    # A reference may name its project: this one reads from project `specs`.
    references=["memory://tasks/add-widget-api", "specs/SPEC-94"],
    reference_budget=100_000,  # characters, across all references
    checkpoint=checkpoint,
)

agent = Agent(
    "anthropic:claude-sonnet-5-5",
    capabilities=[memory, Skills(directories=[skills_directory()])],
)
```

`server` takes anything `MCPToolset` accepts: a URL, a FastMCP server, or a
FastMCP transport. `local_server()` starts `basic-memory mcp` over stdio with this
machine's Basic Memory config.

Without `checkpoint`, write the note when you choose:

```python
await memory.write_checkpoint(CodingCheckpoint(...))
```

Checkpoints and the post-compaction request need `repository`. Without it, the
brief recalls tasks and decisions only.

## How the hooks map

| Plugin hook or piece | Pydantic AI capability |
| --- | --- |
| MCP server config | `get_toolset()`: an `MCPToolset` for `server` |
| SessionStart brief | `for_run` reads it; `before_run` enqueues it as data placed before the prompt; `get_instructions()` is the guidance only |
| Skills | `skills_directory()` for the Harness `Skills` capability |
| Checkpoint | `write_checkpoint`, or `checkpoint=` in `after_run` |
| Post-compaction checkpoint prompt | `after_model_request`: a request sent with a new `CompactionPart` enqueues the checkpoint instruction |

The compaction check uses `after_model_request`, not an `on_event` listener for
`CompactionEndEvent`: an event listener makes every run stream, and not every
model supports streaming.
