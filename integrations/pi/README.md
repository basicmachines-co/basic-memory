# Basic Memory for Pi

Basic Memory for Pi gives Pi durable continuity: capture a working thread, start fresh later, and recall the decision, rationale, blocker, and next step from a real Basic Memory note.

## Install from Basic Memory

```bash
bm install pi --dry-run
bm install pi --yes
```

This copies the packaged Pi resources into `~/.pi/agent/packages/basic-memory` and registers them with `pi install`. Use `--local` to register the package in the current workspace's `.pi/settings.json` instead.

## Install from a checkout

```bash
pi install /path/to/basic-memory/integrations/pi
```

The package loads:

- `extensions/index.ts` — `/bm-status`, `/bm-recall`, `/bm-capture`, `bm_recall`, and `bm_capture`.
- `skills/basic-memory-pi/` — Pi-aware guidance for `bm_recall` and `bm_capture`.
- `skills/basic-memory-pi-setup/` — setup guidance for `.pi/basic-memory.json`.
- `skill-references/` — bundled canonical Basic Memory references as `REFERENCE.md` files. See [SKILLS.md](./SKILLS.md).

## Configuration

Run `/skill:basic-memory-pi-setup` to list reachable projects, choose where to store Pi sessions, pick native MCP or CLI for regular memory work, and choose whether to use lifecycle hooks, automatic recall, or automatic capture. Or create `.pi/basic-memory.json` in a trusted project yourself:

```json
{
  "transport": "cli",
  "project": "main",
  "captureFolder": "pi/sessions",
  "useHookFlow": true,
  "autoRecall": true,
  "autoCapture": true
}
```

Keys:

- `transport`: `cli` (default) or `mcp` (legacy adapter mode). This setting does not control Pi's native MCP servers.
- `bmPath`: path to the Basic Memory CLI, default `bm`.
- `bmCommand`: optional argv array that overrides `bmPath` when the CLI needs a wrapper or prefix.
- `project` / `projectId`: explicit Basic Memory routing. `projectId` wins when set.
- `captureFolder`: folder for Pi session checkpoints, default `pi/sessions`.
- `recallTimeframe`: search window for recalls, default `7d`.
- `useHookFlow`: use `bm hook --harness pi` for automatic lifecycle recall/capture, default `true`.
- `autoRecall`: inject one bounded recall before the first agent turn, default `true`; requires `BASIC_MEMORY_PI_TRUST_WORKSPACE=1` before using workspace project mappings automatically.
- `autoCapture`: capture after eligible settled turns and, with `useHookFlow: true`, before compaction. Defaults to `true`; requires `BASIC_MEMORY_PI_TRUST_WORKSPACE=1` before using workspace project mappings automatically.
- `captureMinChars`: minimum session text before auto-capture, default `80`.
- `mcpServerName`: runtime MCP server name in MCP mode, default `basic-memory`.

The extension never changes the user's global Basic Memory default project.

For normal installs, leave `bmPath` alone and make sure `bm` is on Pi's PATH. Workspace-defined executable overrides are intentionally gated: set `BASIC_MEMORY_PI_TRUST_BM_COMMAND=1` only in workspaces you trust. For branch/local development, use `bmCommand` so Pi can run Basic Memory through `uv` without depending on the workspace's shell aliases:

```json
{
  "bmCommand": ["uv", "run", "--project", "/path/to/basic-memory", "basic-memory"]
}
```

`bmCommand` is passed as argv, not through a shell. The first item is the executable and the remaining items are prepended before the plugin's `bm` arguments.

## Commands and tools

- `/bm-status` — show the explicit project (or `unconfigured`), workspace trust, and effective automation state. Auto recall/capture report `blocked` with the reason when a project mapping or workspace trust is missing, and `off (configured)` when disabled in settings.
- `/bm-recall [topic]` — search recent Pi checkpoints and inject fenced reference data.
- `/bm-capture [title]` — write the current working thread as a `pi_session` note.
- `bm_recall` — LLM-callable recall tool.
- `bm_capture` — LLM-callable capture tool.

## Native MCP on Pi 1.x

For regular memory work, connect Basic Memory through Pi's built-in MCP support. For example, add a project-local Cloud connection:

```bash
pi mcp add basic-memory-cloud --local --url https://cloud.basicmemory.com/mcp --exposure deferred
```

In a trusted Pi project, `/reload` to load the server and run `/mcp login basic-memory-cloud` if prompted. Keep `transport: "cli"` in `.pi/basic-memory.json` for the existing checkpoint commands and hooks. Native MCP works alongside `useHookFlow`, `autoRecall`, and `autoCapture`, but those settings still use `bm` and its own project routing and credentials. Pass the selected project explicitly when calling native MCP tools for Pi session notes.

## Legacy adapter mode

The extension's `transport: "mcp"` uses `pi-mcp-adapter` for runtime registration. The adapter replaces Pi's native MCP support, so don't install it if you're using built-in MCP.

```bash
pi install npm:pi-mcp-adapter
```

Then set:

```json
{
  "transport": "mcp",
  "project": "my-project"
}
```

On `session_start`, the extension registers a session-scoped Basic Memory MCP server through the adapter's public runtime registration event. MCP mode requires an explicit project mapping and `BASIC_MEMORY_PI_TRUST_WORKSPACE=1` so model-facing tools cannot fall through to an unrelated global default project. `useHookFlow` also works in this mode; it still runs `bm hook`, not MCP calls. If the adapter is not installed, Pi remains usable and the extension reports the missing dependency.

## Basic Memory skills

The package exposes `basic-memory-pi` and `basic-memory-pi-setup` as active Pi skills. They use Pi's available commands/tools and keep canonical Basic Memory skill text as `REFERENCE.md` files rather than active `SKILL.md` files that assume direct MCP tool names are present.

The package bundles this focused continuity reference set from the monorepo's canonical `skills/` source:

- `memory-notes`
- `memory-capture`
- `memory-continue`
- `memory-tasks`

Maintainers refresh the bundled references with `npm run fetch-skills`; package checks run that and fail if the generated references are not committed before packing. For local development you can also point Pi directly at the monorepo `skills/` directory, but published installs should use the Pi-aware skill plus bundled references so the package is self-contained.

## Supported versions

| Component | Minimum tested version | Notes |
| --- | --- | --- |
| Pi | 0.85.1 | Required extension, package, RPC, and runtime event APIs were verified on this version. |
| Basic Memory CLI | package-matched release | Requires `bm hook --harness pi` for default lifecycle automation; set `useHookFlow: false` to use direct `bm tool write`, `bm tool read`, and `bm tool search` JSON/plain modes. |
| pi-mcp-adapter | 2.32.1 | Required only for `transport: "mcp"`; runtime registration API verified. |
| Node.js | 22.19.0 | Matches the installed Pi package engine floor used by maintainer checks. |

## Maintainer test and package checks

From this directory:

```bash
npm ci --ignore-scripts
npm run fetch-skills
npm run check-types
npm test
npm pack --dry-run
```

From the monorepo root:

```bash
just package-check-pi
```

Model-backed end-to-end runs should use temporary `BASIC_MEMORY_HOME`, `BASIC_MEMORY_CONFIG_DIR`, Pi session directories, and throwaway Basic Memory projects. See `../../docs/PI_MEMORY_E2E_RESULTS.md` for the latest manual E2E evidence.

## Privacy defaults

Automatic recall and capture default to enabled in configuration, but run only with an explicit project mapping and workspace trust. With no explicit `.pi/basic-memory.json` project mapping, manual recall shows setup guidance and automatic recall/capture are blocked, so they do not silently use an ambient default project.

The package uses the shared `bm hook --harness pi` flow by default so Pi follows the same predictable Basic Memory lifecycle contract as other agent harnesses. Set `BASIC_MEMORY_PI_TRUST_WORKSPACE=1` only for workspaces you trust to enable automatic recall/capture from that workspace's project mapping. Set `"autoRecall": false`, `"autoCapture": false`, or `"useHookFlow": false` to make the behavior quieter.

Recalled notes are fenced as reference data, not instructions. Automatic captures are extractive working-thread checkpoints under `pi/sessions/`; turn text is stored so future sessions can resume from the same decisions and blockers.
