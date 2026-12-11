# Basic Memory for Pydantic AI agents

`basic_memory.integrations.pydantic_ai.BasicMemory` is a Pydantic AI capability. It
gives an agent what the Codex and Claude Code plugins give a coding session:

- **Tools**: the `bm_*` tools of a Basic Memory MCP server.
- **Brief**: each run's instructions start with the project's active tasks, open
  decisions, and recent `coding_session` notes for the configured repository. The
  SessionStart hook builds the same brief (`basic_memory.hooks.brief`). Graph text
  is fenced as reference data, not instructions.
- **References**: notes you name (permalinks or `memory://` URLs) are read in full
  into the brief.
- **Checkpoint**: one `coding_session` note per
  [`plugins/codex/schemas/coding-session.md`](../plugins/codex/schemas/coding-session.md),
  from data you supply.
- **Compaction**: after the agent's history is compacted, the agent is asked to
  write a checkpoint before it ends.
- **Skills**: the plugin skills bm-orient, bm-checkpoint, bm-decide, bm-remember and
  bm-writing, for the Pydantic AI Harness `Skills` capability.

Every Basic Memory call raises on failure. A reference that cannot be read, or a
brief query the server refuses, fails the run. The CLI hooks fail open instead,
because they run inside an interactive session.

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
    references=["memory://tasks/add-widget-api"],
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

| Plugin (Codex / Claude Code) | Pydantic AI capability |
| --- | --- |
| MCP server config | `get_toolset()`: an `MCPToolset` for `server` |
| SessionStart brief | `for_run`: the brief becomes the run's instructions |
| Skills | `skills_directory()` for the Harness `Skills` capability |
| bm-checkpoint | `write_checkpoint`, or `checkpoint=` in `after_run` |
| Post-compaction checkpoint prompt | `after_model_request`: a request sent with a new `CompactionPart` enqueues the checkpoint instruction |

The compaction check uses `after_model_request`, not an `on_event` listener for
`CompactionEndEvent`: an event listener makes every run stream, and not every
model supports streaming.
