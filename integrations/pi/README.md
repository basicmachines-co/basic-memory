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
  "project": "main",
  "captureFolder": "pi/sessions",
  "useHookFlow": true,
  "autoRecall": true,
  "autoCapture": true
}
```

Keys:

- `transport`: retired. Omit it; CLI is the default. A `"mcp"` value is rejected with migration guidance, and it never controlled Pi's native MCP servers.
- `bmPath`: path to the Basic Memory CLI, default `bm`.
- `bmCommand`: optional argv array that overrides `bmPath` when the CLI needs a wrapper or prefix.
- `project` / `projectId`: explicit Basic Memory routing. `projectId` wins when set.
- `captureFolder`: folder for Pi session checkpoints, default `pi/sessions`.
- `recallTimeframe`: search window for recalls, default `7d`.
- `useHookFlow`: use `bm hook --harness pi` for automatic lifecycle recall/capture, default `true`.
- `autoRecall`: inject one bounded recall before the first agent turn, default `true`; requires `BASIC_MEMORY_PI_TRUST_WORKSPACE=1` before using workspace project mappings automatically.
- `autoCapture`: capture after eligible settled turns and, with `useHookFlow: true`, before compaction. Defaults to `true`; requires `BASIC_MEMORY_PI_TRUST_WORKSPACE=1` before using workspace project mappings automatically.
- `captureMinChars`: minimum session text before auto-capture, default `80`.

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
- `/bm_open` — open the interactive note browser and editor on Pi 1.8 via the `bm_open` tool.
- `bm_browser_state` — get the browser's current or last view, project ID, folder, and note path, without reading note contents.

## Native MCP on Pi 1.x

For regular memory work, connect Basic Memory through Pi's built-in MCP support. For example, add a project-local Cloud connection:

```bash
pi mcp add basic-memory-cloud --local --url https://cloud.basicmemory.com/mcp --exposure deferred
```

In a trusted Pi project, `/reload` to load the server and run `/mcp login basic-memory-cloud` if prompted. Omit `transport` in `.pi/basic-memory.json` for the existing checkpoint commands and hooks. Native MCP works alongside `useHookFlow`, `autoRecall`, and `autoCapture`, but those settings still use `bm` and its own project routing and credentials. Pass the selected project explicitly when calling native MCP tools for Pi session notes.

### Browse and edit notes in Pi

With Basic Memory connected in `/mcp`, say **“open Basic Memory”** or run `/bm_open`. Both start the browser through Pi's `bm_open` tool, which uses the existing MCP connection. Choose a project to open its root folder. Browse subfolders and Markdown notes, or choose **Search project** if you don't know where a note lives. Press Enter on a blank search to see recent notes. Select a note for a scrollable Markdown preview. Press `e` to edit an editable note, Enter for note actions (including **Copy web link** when available), or `h` to go back. Esc or `:` opens the command bar; Esc again dismisses it. In project views, `s` or `/` starts a search. Use `j`/`k` or the arrow keys to navigate menus and scroll previews.

Open a project directly with `/bm_open Personal/pi`, or a note with `/bm_open Personal/pi --note index.md`. The note argument accepts a path, permalink, or exact title. Press `q` or `!q` from a browsing menu or note preview to close the browser. These shortcuts do not submit or discard drafts in the editor.

In a note, `Tab` moves focus from reading to wiki links to the command bar; `Shift+Tab` moves back. With links or commands focused, use the arrow keys or `h`/`l`, then Enter. Wiki links open inside the selected project; `h`, Left, or `:back` returns to the previous note and scroll position. HTTP links aren't included in internal navigation. Observation categories and relation labels are styled in the reader without changing Markdown on disk.

Supported Mermaid flowcharts render as Unicode connection diagrams. Large diagrams show a compact preview; `m` expands or compacts them, and `:source` toggles the original Mermaid source. Unsupported Mermaid syntax remains available as source.

The model can open a project, folder, note, heading, search, or follow an exact link from a starting note through `bm_open`. While the interactive browser owns the terminal the tool waits for the user; the model can't send keystrokes into that open overlay. Pi extensions can subscribe to `basic-memory:browser-state` for live location changes, and the tool returns the final location in its details. Neither includes note bodies.

Notes with `::bm-*` CoMark components use Basic Memory's rendered text view when the MCP server supports it. The server resolves components and live queries; Pi styles the resulting Markdown and colors the Unicode glyphs in framed text charts. This is a terminal view, not the interactive web charts or controls. The editor and diff always use the original Markdown source.

Going back restores the previous note or folder selection. The editor shows a diff before saving, uses the revision checksum to reject stale writes, and reloads the saved note in the preview. If saving fails, you can copy your draft before reopening the latest version. Generated notes and notes whose raw revision cannot be verified remain viewable but not editable. On servers without frontmatter replacement support, Basic Memory preserves existing keys omitted from the draft.

The browser reuses Pi's MCP connection. It does not change where checkpoints are saved, and the browser tool does not return note text to the model. Pi can record nested tool arguments (including saved Markdown) in its local session history.

### Note inspector

Press `i` or type `:inspect` from an open note. **Frontmatter** shows the authored YAML, **Observations** groups indexed observations by category, and **Relations** separates incoming from outgoing links. Select a resolved relation to open its note; `h` returns to the original note. Inspection does not modify the note.

With `bm_graph`, Relations lists all indexed, resolved connections. Otherwise it uses the bounded note context and labels any time or result limit. Observations use the indexed context rather than extracting guesses from Markdown. On older servers that do not advertise `all_time`, the inspector labels the connection's 364-day context window.

### Project graph

On a server that exposes `bm_graph`, run `/bm_open Personal/pi --graph`, choose **Project graph** after opening a project, or type `:graph project` from a note. In a note, `g` or `:graph` opens its one-hop neighborhood. The graph uses the same layout in both views and includes isolated nodes.

Use `hjkl` to pan, `+`/`-` to zoom, `f` to fit, `/` to find a node, and `Tab` to move through nodes. Enter opens the selected note; going back restores your graph selection and camera. Use `i` for the relation inspector and `g` inside the graph to switch scope. Nodes are assembled from indexed paths and resolved edges; the graph tool never fetches note bodies. Older Basic Memory MCP servers need an update before they can supply the full project graph.

## Upgrade from the retired MCP adapter

This is a breaking change: Basic Memory for Pi no longer supports `pi-mcp-adapter`. The extension's runtime MCP registration, its adapter event listener, and the `transport: "mcp"` and `mcpServerName` settings are gone. A config that still sets them fails with migration guidance; the extension changes nothing on disk and does not switch your credentials or project for you. Omitted `transport` and `transport: "cli"` keep working.

To upgrade:

1. Remove the `pi-mcp-adapter` package from Pi's package settings.
2. Add Basic Memory to Pi's native MCP, for example a project-local Cloud connection or a local stdio server:

   ```bash
   pi mcp add basic-memory-cloud --local --url https://cloud.basicmemory.com/mcp --exposure deferred
   pi mcp add basic-memory --local --exposure deferred -- bm mcp
   ```

3. Delete `transport` (and `mcpServerName`) from `.pi/basic-memory.json`.

If you need the adapter, stay on your current release; older package versions keep the adapter mode.

The lifecycle flows still run `bm` over the CLI and need it on Pi's PATH: `bm hook --harness pi`, `bm tool search` and `bm tool write` behind auto recall, auto capture, `/bm-recall`, `/bm-capture`, `bm_recall` and `bm_capture`. Note browsing and editing use Pi's native MCP connection instead, so no adapter is involved there.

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
| Pi | 0.85.1 (checkpoints), 1.8.0 (note browser) | Browsing and editing use Pi's native MCP and terminal UI. |
| Basic Memory CLI | package-matched release | Requires `bm hook --harness pi` for default lifecycle automation; set `useHookFlow: false` to use direct `bm tool write`, `bm tool read`, and `bm tool search` JSON/plain modes. |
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
