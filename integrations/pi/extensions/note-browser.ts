import { posix } from "node:path";
import { copyToClipboard, generateUnifiedPatch, getMarkdownTheme, getSelectListTheme } from "@earendil-works/pi-coding-agent";
import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";
import { Input, Markdown, SelectList, matchesKey, stripTerminalSequences, truncateToWidth, visibleWidth } from "@earendil-works/pi-tui";
import type { Theme } from "@earendil-works/pi-coding-agent";
import { Type } from "typebox";

import { memoryClient, memoryServers, type MemoryClient, type MemoryNote } from "./bm-mcp.ts";
import { inspectNote } from "./note-inspector.ts";
import { presentNote, type DiagramMode, type WikiTarget } from "./note-presentation.ts";
import { layoutGraph, projectGraphView, type GraphNode, type GraphState, type ProjectGraph } from "./project-graph.ts";

const BROWSER_OVERLAY = { overlay: true, overlayOptions: { width: "100%", maxHeight: "100%", margin: 1 } } as const;

interface MenuShortcut {
  keys: readonly ("s" | "/" | "e" | "g" | "q" | "!q")[];
  choice: string;
}

const QUIT: MenuShortcut = { keys: ["q", "!q"], choice: "Close browser" };

interface OpenTarget {
  project?: string;
  note?: string;
  query?: string;
  folder?: string;
  heading?: string;
  follow?: string;
  graph?: "project" | "local";
}

export interface BrowserState {
  view: "project" | "folder" | "search" | "note" | "edit" | "graph" | "inspector" | "closed";
  project?: string;
  folder?: string;
  note?: string;
}

interface NotePosition {
  offset: number;
  diagramMode: DiagramMode;
  anchor?: string;
}

interface Reader extends NotePosition {
  links: readonly WikiTarget[];
  diagrams: boolean;
  graph: boolean;
}

type Command = "edit" | "back" | "quit" | "search" | "diagram" | "source" | "graph" | "project-graph" | "inspect";
type ReaderAction = Command | { link: WikiTarget } | void;

interface NoteBrowserUI {
  select(
    title: string, choices: string[], shortcuts?: readonly MenuShortcut[], highlighted?: string,
  ): Promise<string | undefined>;
  input(title: string): Promise<string | undefined>;
  editor(title: string, content: string): Promise<string | undefined>;
  preview(title: string, markdown: string, editable?: boolean, figures?: boolean, reader?: Reader): Promise<ReaderAction>;
  notify(message: string, level: "info" | "warning" | "error"): void;
  copy(text: string): Promise<void>;
  graph?(title: string, data: ProjectGraph, points: ReturnType<typeof layoutGraph>, state: GraphState): Promise<GraphNode | undefined>;
}

function cleanDisplay(text: string): string {
  return text.replace(/[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]/g, "�");
}

function label(text: string): string {
  return cleanDisplay(text).replace(/\s+/g, " ");
}

async function pick<T>(ui: NoteBrowserUI, title: string, values: T[], describe: (item: T) => string) {
  const choices = values.map((value, index) => `${index + 1}. ${label(describe(value))}`);
  const selected = await ui.select(title, choices, [QUIT]);
  return selected === undefined ? undefined : values[choices.indexOf(selected)];
}

export async function editNote(
  ui: NoteBrowserUI,
  client: MemoryClient,
  project: string,
  note: MemoryNote,
): Promise<boolean> {
  if (!client.canWrite || !note.checksum) return false;
  let draft = note.content;
  while (true) {
    const updated = await ui.editor(`Edit ${label(note.path)}`, draft);
    if (updated === undefined || updated === note.content) return false;
    draft = updated;
    const diff = generateUnifiedPatch(label(note.path), note.content, draft);
    // Render the diff literally: note-authored Markdown cannot turn changed lines into UI.
    const ticks = (diff.match(/`+/g) ?? []).reduce((max, run) => Math.max(max, run.length), 2);
    const fence = "`".repeat(ticks + 1);
    await ui.preview("Review changes", `${fence}diff\n${diff}\n${fence}`);
    const action = await ui.select("Save these changes?", ["Save", "Continue editing", "Discard draft"]);
    if (action === undefined || action === "Continue editing") continue;
    if (action !== "Save") return false;
    try {
      await client.save(project, note, draft);
      return true;
    } catch (error) {
      ui.notify(`Save failed: ${label(error instanceof Error ? error.message : String(error))}`, "error");
      // Retain the original checksum. Reloading it behind the user's back defeats the write guard.
      const recovery = await ui.select("Draft not saved. Copy it before reopening the latest note?", [
        "Copy draft and close", "Continue editing", "Discard draft",
      ]);
      if (recovery === undefined || recovery === "Continue editing") continue;
      if (recovery === "Copy draft and close") {
        await ui.copy(draft);
        ui.notify("Draft copied. Reopen the note to read the latest revision.", "info");
      }
      return false;
    }
  }
}

export async function browseNotes(
  ui: NoteBrowserUI, client: MemoryClient, target: OpenTarget = {}, onState?: (state: BrowserState) => void,
): Promise<string> {
  onState?.({ view: "project" });
  const projects = await client.projects();
  if (projects.length === 0) return "No Basic Memory projects are available on this connection.";
  const normalizeProject = (name: string) => name.trim().toLowerCase().replace(/\s*\/\s*/g, "/");
  const requested = target.project && normalizeProject(target.project);
  const matches = requested ? projects.filter((item) =>
    [item.id, item.name, item.label, item.qualifiedName].some((name) => name && normalizeProject(name) === requested),
  ) : projects;
  if (!matches.length) throw new Error(`Basic Memory project not found: ${label(target.project ?? "")}`);
  const project = requested && matches.length === 1 ? matches[0]
    : await pick(ui, "Basic Memory: choose a project", matches, (item) => item.label);
  if (!project) return "Closed the Basic Memory browser.";
  const parents: Array<{ path: string; page: number; selectedPath?: string }> = [];
  const pathSegments = (target.folder ?? "").split("/").filter(Boolean);
  for (let index = 0; index < pathSegments.length; index++) {
    parents.push({ path: `/${pathSegments.slice(0, index).join("/")}`, page: 1 });
  }
  let folder: (typeof parents)[number] = { path: `/${pathSegments.join("/")}`, page: 1 };
  let query = target.query?.trim() || undefined;
  let pendingNote = target.note?.trim() || undefined;
  let pendingHeading = target.heading?.trim() || undefined;
  let pendingGraph = target.graph;
  let showGraph = pendingGraph !== undefined;
  let graphData: ProjectGraph | undefined;
  const graph = client.graph;
  const loadGraph = graph ? async () => graphData ??= await graph(project.id) : undefined;
  let graphPoints: ReturnType<typeof layoutGraph> | undefined;
  const graphState: GraphState = { zoom: 1, local: false, inspector: true };
  let graphOrigin: { path: string; position: NotePosition } | undefined;
  let pendingPosition: NotePosition | undefined;
  let fromGraph = false;
  let pendingLink = target.follow?.trim() || undefined;
  if (pendingLink && !pendingNote) throw new Error("Specify a starting note to follow a wiki link.");
  let searchSelection: string | undefined;
  let saved = false;
  const closeMessage = () => saved ? "Saved a Basic Memory note from the interactive editor."
    : "Closed the Basic Memory browser.";
  const askSearch = () => ui.input(
    `Search ${label(project.label)}\nType a query, or press Enter with the field blank to show recent notes.`,
  );
  while (true) {
    if (showGraph) {
      if (!loadGraph || !ui.graph) throw new Error("This connection does not provide bm_graph. Update the Basic Memory MCP server to open the project graph.");
      const data = await loadGraph();
      graphPoints ??= layoutGraph(data);
      if (pendingGraph) {
        graphState.selected = data.nodes.find(({ id, path, title }) => pendingNote === id || pendingNote === path || pendingNote === title)?.id;
        if (pendingGraph === "local" && !graphState.selected && pendingNote) {
          const anchor = await client.read(project.id, pendingNote);
          graphState.selected = data.nodes.find(({ path }) => path === anchor.path)?.id;
        }
        graphState.local = pendingGraph === "local" && graphState.selected !== undefined;
        graphState.center = undefined;
        graphState.zoom = 1;
        pendingGraph = undefined;
        pendingNote = undefined;
      }
      onState?.({ view: "graph", project: project.id, folder: folder.path });
      const selected = await ui.graph(project.label, data, graphPoints, graphState);
      if (selected && !/\.(?:md|markdown)$/i.test(selected.path)) {
        ui.notify("This graph node is not a Markdown note.", "info");
        continue;
      }
      showGraph = false;
      fromGraph = selected !== undefined;
      pendingNote = selected?.path ?? graphOrigin?.path;
      if (!selected) {
        pendingPosition = graphOrigin?.position;
        graphOrigin = undefined;
      }
    }
    if (pendingNote) {
      let note = await client.read(project.id, pendingNote);
      pendingNote = undefined;
      let position: NotePosition = pendingPosition ?? { offset: 0, diagramMode: "compact", anchor: pendingHeading };
      pendingPosition = undefined;
      pendingHeading = undefined;
      const history: Array<{ note: MemoryNote; position: NotePosition }> = [];
      while (true) {
        const editable = client.canWrite && note.checksum !== undefined;
        const preview = note.preview;
        const viewTitle = preview?.kind === "rendered" ? `${label(note.title)} — CoMark view` : label(note.title);
        const body = note.header?.body ?? note.content;
        const markdown = preview?.kind === "rendered" ? preview.markdown : preview?.kind === "source"
          ? `> ${preview.reason} Showing Markdown source.\n\n${body}` : body;
        const presentation = presentNote(markdown, position.diagramMode, body);
        const reader = { ...position, links: presentation.links, diagrams: presentation.hasDiagrams, graph: Boolean(client.graph && ui.graph) };
        onState?.({ view: "note", project: project.id, folder: folder.path, note: note.path });
        let previewAction: ReaderAction;
        if (pendingLink) {
          const linkTarget = pendingLink;
          pendingLink = undefined;
          const candidates = presentation.links.filter(({ label, target }) => label === linkTarget || target === linkTarget);
          if (candidates.length !== 1 || !candidates[0]) {
            throw new Error(`Expected one wiki link named ${label(linkTarget)}, found ${candidates.length}.`);
          }
          previewAction = { link: candidates[0] };
        } else {
          previewAction = await ui.preview(viewTitle, presentation.markdown, editable, preview?.kind === "rendered", reader);
        }
        position = reader;
        if (previewAction === "quit") return closeMessage();
        if (previewAction === "inspect") {
          onState?.({ view: "inspector", project: project.id, folder: folder.path, note: note.path });
          const context = client.context;
          const destination = await inspectNote(ui, note, {
            context: context ? () => context(project.id, note) : undefined,
            graph: loadGraph,
          });
          if (destination) {
            try {
              const followed = await client.read(project.id, destination);
              history.push({ note, position });
              note = followed;
              position = { offset: 0, diagramMode: "compact" };
            } catch (error) {
              ui.notify(`Could not open related note: ${label(error instanceof Error ? error.message : String(error))}`, "warning");
            }
          }
          continue;
        }
        if (previewAction === "graph" || previewAction === "project-graph") {
          if (!fromGraph) graphOrigin = { path: note.path, position };
          pendingNote = note.path;
          pendingGraph = previewAction === "graph" ? "local" : "project";
          showGraph = true;
          break;
        }
        if (previewAction === "diagram" || previewAction === "source") {
          position.diagramMode = previewAction === "source"
            ? position.diagramMode === "source" ? "compact" : "source"
            : position.diagramMode === "expanded" ? "compact" : "expanded";
          continue;
        }
        if (previewAction === "search") {
          const entered = await askSearch();
          if (entered === undefined) continue;
          fromGraph = false;
          graphOrigin = undefined;
          query = entered.trim();
          searchSelection = undefined;
          break;
        }
        if (typeof previewAction === "object" && previewAction.link) {
          const { target: destination, heading } = previewAction.link;
          try {
            let identifier = destination;
            if (!client.supportsSourcePath && (destination.startsWith("./") || destination.startsWith("../"))) {
              identifier = posix.join(posix.dirname(note.path), destination);
              if (identifier === ".." || identifier.startsWith("../")) {
                throw new Error("The link leaves this project.");
              }
            }
            const followed = identifier ? await client.read(project.id, identifier, note.path) : note;
            history.push({ note, position });
            note = followed;
            position = { offset: 0, diagramMode: "compact", anchor: heading };
          } catch (error) {
            ui.notify(`Can't open ${label(previewAction.link.label)}: ${label(error instanceof Error ? error.message : String(error))}`, "warning");
          }
          continue;
        }
        if (previewAction === "back") {
          const previous = history.pop();
          if (!previous) break;
          ({ note, position } = previous);
          continue;
        }
        const noteActions = [history.length ? "Back to previous note" : query === undefined ? "Back to folder" : "Back to results", QUIT.choice];
        const shortcuts = [QUIT];
        if (note.url) noteActions.unshift("Copy web link");
        if (editable) {
          noteActions.unshift("Edit Markdown");
          shortcuts.push({ keys: ["e"], choice: "Edit Markdown" });
        } else ui.notify("This note is read-only in Pi. A safe overwrite is not available.", "info");
        const action = previewAction === "edit" ? "Edit Markdown" : await ui.select(label(note.path), noteActions, shortcuts);
        if (action === "Edit Markdown") {
          onState?.({ view: "edit", project: project.id, folder: folder.path, note: note.path });
          if (await editNote(ui, client, project.id, note)) {
            saved = true;
            ui.notify(`Saved ${label(note.path)}`, "info");
            // Show the stored revision and use its checksum if the user edits again.
            note = await client.read(project.id, note.path);
          }
          continue;
        }
        if (action === "Copy web link" && note.url) {
          await ui.copy(note.url);
          ui.notify("Basic Memory link copied.", "info");
          continue;
        }
        if (action === QUIT.choice) return closeMessage();
        const previous = history.pop();
        if (!previous) break;
        ({ note, position } = previous);
      }
      if (showGraph || fromGraph) {
        showGraph = true;
        continue;
      }
    }
    onState?.({ view: query === undefined ? "folder" : "search", project: project.id, folder: folder.path });
    const listing = query === undefined
      ? await client.listFolder(project.id, folder.path, folder.page)
      : undefined;
    const entries = listing?.entries ?? (await client.search(project.id, query ?? ""))
      .map((note) => ({ ...note, kind: "note" as const }));
    const choices = entries.map((entry, index) => `${index + 1}. ${label(entry.title)}${
      entry.kind === "folder" ? "/" : ` — ${label(entry.path)}`
    }`);
    const actions = ["Search project"];
    if (client.graph && ui.graph) actions.push("Project graph");
    if (listing) {
      if (parents.length > 0) actions.push("Up one folder");
      if (folder.page > 1) actions.push("Previous page");
      if (listing.hasMore) actions.push("Next page");
    } else {
      actions.push("Back to folders");
    }
    const location = listing ? `${folder.path}${folder.page > 1 ? ` (page ${folder.page})` : ""}`
      : query ? `Search: ${query}` : "Recent notes";
    const empty = entries.length === 0 ? (listing ? "\nNo folders or Markdown notes here." : "\nNo matching notes.") : "";
    const selectedPath = listing ? folder.selectedPath : searchSelection;
    const highlighted = choices[entries.findIndex((entry) => entry.path === selectedPath)];
    const selected = await ui.select(
      `${label(project.label)} — ${label(location)}${empty}`,
      [...choices, ...actions, QUIT.choice],
      [{ keys: ["s", "/"], choice: "Search project" },
        ...(client.graph && ui.graph ? [{ keys: ["g"] as const, choice: "Project graph" }] : []), QUIT],
      highlighted,
    );
    if (selected === "Search project") {
      const entered = await askSearch();
      if (entered !== undefined) {
        query = entered.trim();
        searchSelection = undefined;
      }
      continue;
    }
    if (selected === "Project graph") {
      pendingGraph = "project";
      showGraph = true;
      continue;
    }
    if (selected === QUIT.choice) return closeMessage();
    if (selected === "Back to folders" || (selected === undefined && !listing)) {
      query = undefined;
      continue;
    }
    if (selected === "Up one folder" || selected === undefined) {
      const parent = parents.pop();
      if (!parent) return closeMessage();
      folder = parent;
      continue;
    }
    if (selected === "Previous page" || selected === "Next page") {
      folder.page += selected === "Next page" ? 1 : -1;
      continue;
    }
    const reference = entries[choices.indexOf(selected)];
    if (!reference) continue;
    // Preserve the item by path so a reordered listing still highlights the same note or folder.
    if (listing) folder.selectedPath = reference.path;
    else searchSelection = reference.path;
    if (reference.kind === "folder") {
      parents.push(folder);
      folder = { path: reference.path, page: 1 };
      continue;
    }
    pendingNote = reference.path;
  }
}

export function browserViewport(rows: number, header: readonly string[], footer: readonly string[]) {
  const available = Math.max(1, rows - 2 * BROWSER_OVERLAY.overlayOptions.margin);
  const visibleHeader = header.slice(0, Math.max(0, available - 1));
  const visibleFooter = footer.slice(0, Math.max(0, available - visibleHeader.length - 1));
  return { header: visibleHeader, footer: visibleFooter, bodyRows: available - visibleHeader.length - visibleFooter.length };
}

function padRows(lines: string[], rows: number): string[] {
  return [...lines, ...Array<string>(Math.max(0, rows - lines.length)).fill("")];
}

export function styleTextFigure(
  code: string, language: string | undefined, color: (role: "accent" | "dim", text: string) => string,
): string[] | undefined {
  if (language !== "text") return undefined;
  const lines = code.trimEnd().split("\n");
  const [top, ...rest] = lines;
  const bottom = rest.pop();
  if (!top || !bottom || !/^\+-+(?: \[ .* \] -+)?\+$/.test(top) || !/^\+-+\+$/.test(bottom)
    || !rest.every((line) => line.startsWith("|") && line.endsWith("|"))) return undefined;
  return [
    color("accent", top),
    ...rest.map((line) => `${color("dim", "|")}${line.slice(1, -1)
      .replace(/[█▓▒■●▸]+|[░·]+/g, (glyphs) => color(/^[░·]/.test(glyphs) ? "dim" : "accent", glyphs))}${color("dim", "|")}`),
    color("dim", bottom),
  ];
}

export function parseBrowserCommand(input: string): Command | undefined {
  const command = input.trim().replace(/^:+/, "").toLowerCase();
  switch (command) {
    case "q": case "q!": case "!q": case "quit": return "quit";
    case "b": case "back": return "back";
    case "s": case "/": case "search": return "search";
    case "e": case "edit": return "edit";
    case "m": case "diagram": return "diagram";
    case "source": return "source";
    case "g": case "graph": return "graph";
    case "graph project": return "project-graph";
    case "i": case "inspect": return "inspect";
    default: return undefined;
  }
}

function statusLine(theme: Theme, value: string, width: number): string {
  const text = truncateToWidth(value, width);
  return theme.bg("selectedBg", text + " ".repeat(Math.max(0, width - visibleWidth(text))));
}

function noteBrowserUI(ctx: ExtensionContext): NoteBrowserUI {
  return {
    graph: (title, data, points, state) => projectGraphView(ctx, title, data, points, state),
    select: (title, options, shortcuts = [], highlighted) => ctx.ui.custom<string | undefined>((tui, theme, _keys, done) => {
      const items = options.map((value) => ({ value, label: value }));
      const heading = title.split("\n");
      let commandFocused = false;
      let commandIndex = 0;
      let typing = false;
      let focused = false;
      let commandError = "";
      const available = ["back", "q", ...shortcuts.flatMap(({ keys }) => [
        ...(keys.includes("s") ? ["search"] : []), ...(keys.includes("e") ? ["edit"] : []),
        ...(keys.includes("g") ? ["graph"] : []),
      ])];
      const input = new Input({ prompt: ":", placeholder: available.join(" · ") });
      const hints = [shortcuts.length ? "j/k Move · Enter Select · h Back · Esc or : Command" : "j/k Move · Enter Select · Esc Back"];
      const commandLabels = shortcuts.map(({ keys, choice }) => `${keys.join(" or ")} ${choice}`);
      let list: SelectList | undefined;
      let listHeight = 0;
      input.onEscape = () => { typing = false; input.focused = false; commandError = ""; };
      input.onSubmit = (value) => {
        const command = parseBrowserCommand(value);
        if (command === "back") return done(undefined);
        if (command === "quit") return done(QUIT.choice);
        const key = command === "search" ? "s" : command === "edit" ? "e"
          : command === "graph" || command === "project-graph" ? "g" : undefined;
        const option = key && shortcuts.find(({ keys }) => keys.includes(key));
        if (option) return done(option.choice);
        commandError = key === "g" ? "Graph unavailable: this connection does not provide bm_graph." : "Unavailable command";
      };
      return {
        get focused() { return focused; },
        set focused(value: boolean) { focused = value; input.focused = value && typing; },
        render(width) {
          const commandBar = commandLabels.map((command, index) => commandFocused && index === commandIndex ? `[${command}]` : command).join(" · ");
          const status = commandBar ? ` BM COMMANDS  ${commandBar}` : "";
          const { header, footer, bodyRows } = browserViewport(tui.terminal.rows, heading,
            status ? [...hints, status] : hints);
          // SelectList owns scrolling and adds a counter row when the list overflows.
          const height = options.length <= bodyRows ? bodyRows : Math.max(1, bodyRows - 1);
          if (!list || height !== listHeight) {
            const selection = list?.getSelectedItem()?.value ?? highlighted;
            list = new SelectList(items, height, getSelectListTheme());
            listHeight = height;
            if (selection !== undefined) list.setSelectedIndex(options.indexOf(selection));
            list.onSelect = (item) => done(item.value);
            list.onCancel = () => done(undefined);
          }
          return [
            ...header.map((line) => truncateToWidth(theme.fg("accent", line), width)),
            ...padRows(list.render(width).slice(0, bodyRows), bodyRows),
            ...footer.map((line) => line === status
              ? statusLine(theme, typing ? (input.render(width)[0] ?? ":") : theme.bold(status), width)
              : truncateToWidth(theme.fg("muted", commandError || (typing ? "Type a command, then Enter · Esc Cancel" : line)), width)),
          ];
        },
        invalidate: () => list?.invalidate(),
        handleMouse(event) {
          if (event.type !== "wheel") return;
          list?.handleMouse(event);
          // Even at a menu boundary the wheel belongs to the overlay, not the transcript.
          return { handled: true };
        },
        handleInput(data) {
          if (typing) {
            input.handleInput(data);
            tui.requestRender();
            return;
          }
          if (shortcuts.length && (matchesKey(data, "escape") || matchesKey(data, ":"))) {
            typing = true;
            input.setValue("");
            input.focused = focused;
            tui.requestRender();
            return;
          }
          if (shortcuts.length && matchesKey(data, "h") && !commandFocused) return done(undefined);
          const shortcut = shortcuts.find(({ keys }) => keys.some((key) => key === "!q" ? data === key : matchesKey(data, key)));
          if (shortcut) return done(shortcut.choice);
          if (shortcuts.length && (matchesKey(data, "tab") || matchesKey(data, "shift+tab"))) {
            commandFocused = !commandFocused;
            tui.requestRender();
            return;
          }
          if (commandFocused) {
            if (matchesKey(data, "enter")) return done(shortcuts[commandIndex]?.choice);
            if (matchesKey(data, "escape")) commandFocused = false;
            else if (matchesKey(data, "left") || matchesKey(data, "h")) commandIndex = (commandIndex + shortcuts.length - 1) % shortcuts.length;
            else if (matchesKey(data, "right") || matchesKey(data, "l")) commandIndex = (commandIndex + 1) % shortcuts.length;
            tui.requestRender();
            return;
          }
          if (!list) return;
          if (matchesKey(data, "j") || matchesKey(data, "k")) {
            const selected = list.getSelectedItem();
            const index = selected ? options.indexOf(selected.value) : 0;
            list.setSelectedIndex(index + (matchesKey(data, "j") ? 1 : -1));
          } else {
            list.handleInput(data);
          }
          tui.requestRender();
        },
      };
    }, { ...BROWSER_OVERLAY, blocked: { kind: "question", message: title } }),
    input: (title) => ctx.ui.input(title),
    editor: (title, content) => ctx.ui.editor(title, content),
    notify: (message, level) => ctx.ui.notify(message, level),
    copy: copyToClipboard,
    preview: (title, markdown, editable, figures, reader) => ctx.ui.custom<ReaderAction>((tui, theme, _keybindings, done) => {
      const markdownTheme = getMarkdownTheme();
      const document = new Markdown(cleanDisplay(markdown), 0, 0, figures ? {
        ...markdownTheme,
        // CoMark supplies the chart layout and data; add terminal color without re-parsing its numbers.
        highlightCode: (code, language) => styleTextFigure(code, language, (role, text) => theme.fg(role, text))
          ?? markdownTheme.highlightCode?.(code, language) ?? code.split("\n"),
      } : markdownTheme);
      const commands = [
        { label: "/ Search", action: "search" },
        ...(editable ? [{ label: "e Edit", action: "edit" } as const] : []),
        ...(reader?.diagrams ? [{ label: reader.diagramMode === "expanded" ? "m Compact diagrams" : "m Expand diagrams", action: "diagram" } as const] : []),
        ...(reader?.graph ? [{ label: "g Graph", action: "graph" } as const] : []),
        ...(reader ? [{ label: "i Inspect", action: "inspect" } as const] : []),
        { label: "q Quit", action: "quit" },
      ] as const;
      const regions = reader?.links.length ? ["note", "links", "commands"] : ["note", "commands"];
      let region = 0;
      let item = 0;
      let typing = false;
      let focused = false;
      let commandError = "";
      const input = new Input({ prompt: ":", placeholder: [
        "search", ...(editable ? ["edit"] : []), "inspect", "back", ...(reader?.graph ? ["graph"] : []), "q",
      ].join(" · ") });
      const hints = () => {
        const lines = [typing ? "Type a command, then Enter · Esc Cancel"
          : reader ? "j/k Scroll · Tab Links/Commands · h Back · Esc or : Command" : "j/k Scroll · PgUp/PgDn · Enter Continue"];
        if (reader?.links.length) {
          const index = regions[region] === "links" ? item : 0;
          const link = reader.links[index];
          lines.push(`${regions[region] === "links" ? "[Links ←/→]" : "Links"} ${index + 1}/${reader.links.length} · ${label(link?.label ?? "")}`);
        }
        if (reader) lines.push(` BM COMMANDS  ${commands.map(({ label: name }, index) =>
          regions[region] === "commands" && index === item ? `[${name}]` : name,
        ).join(" · ")}`);
        return lines;
      };
      const viewport = () => browserViewport(tui.terminal.rows, [title], hints());
      let offset = reader?.offset ?? 0;
      let end = 0;
      function finish(action?: ReaderAction) {
        if (reader) reader.offset = offset;
        done(action);
      }
      input.onEscape = () => { typing = false; input.focused = false; commandError = ""; };
      input.onSubmit = (value) => {
        const command = parseBrowserCommand(value);
        if (command === "back" || commands.some(({ action }) => action === command)
          || (command === "source" && reader?.diagrams)
          || (command === "project-graph" && reader?.graph)) return finish(command);
        commandError = command === "graph" || command === "project-graph"
          ? "Graph unavailable: this connection does not provide bm_graph."
          : "Unavailable command";
      };
      return {
        get focused() { return focused; },
        set focused(value: boolean) { focused = value; input.focused = value && typing; },
        render(width) {
          const lines = document.render(width);
          const { header, footer, bodyRows } = viewport();
          end = Math.max(0, lines.length - bodyRows);
          if (reader?.anchor) {
            const heading = reader.anchor.trim().toLowerCase();
            const slug = (value: string) => value.replace(/[^\p{L}\p{N}]+/gu, "-").replace(/^-|-$/g, "");
            const index = lines.findIndex((line) => {
              const visible = stripTerminalSequences(line).trim().toLowerCase();
              return visible === heading || slug(visible) === heading;
            });
            if (index >= 0) offset = index;
            reader.anchor = undefined;
          }
          offset = Math.max(0, Math.min(offset, end));
          return [
            ...header.map((line) => truncateToWidth(theme.fg("accent", line), width)),
            ...padRows(lines.slice(offset, offset + bodyRows), bodyRows),
            ...footer.map((line, index) => line.startsWith(" BM COMMANDS")
              ? statusLine(theme, typing ? (input.render(width)[0] ?? ":") : theme.bold(line), width)
              : truncateToWidth(theme.fg("muted", index === 0 && commandError ? commandError : line), width)),
          ];
        },
        invalidate: () => document.invalidate(),
        handleMouse(event) {
          if (event.type !== "wheel") return;
          offset += event.wheelDelta ?? 0;
          // Consume wheel events at the ends too so Pi does not scroll behind the note.
          return { handled: true };
        },
        handleInput(data) {
          if (typing) {
            input.handleInput(data);
            tui.requestRender();
            return;
          }
          // Reader shortcuts do not apply to the draft's diff screen.
          if (reader && (matchesKey(data, "q") || data === "!q")) return finish("quit");
          if (reader && (matchesKey(data, "escape") || matchesKey(data, ":"))) {
            typing = true;
            input.setValue("");
            input.focused = focused;
            tui.requestRender();
            return;
          }
          if (matchesKey(data, "escape") || (regions[region] === "note" && (matchesKey(data, "h") || matchesKey(data, "left")))) return finish("back");
          if (editable && matchesKey(data, "e")) return finish("edit");
          if (reader && (matchesKey(data, "s") || matchesKey(data, "/"))) return finish("search");
          if (reader?.diagrams && matchesKey(data, "m")) return finish("diagram");
          if (reader?.graph && matchesKey(data, "g")) return finish("graph");
          if (reader && matchesKey(data, "i")) return finish("inspect");
          if (reader && (matchesKey(data, "tab") || matchesKey(data, "shift+tab"))) {
            region = (region + regions.length + (matchesKey(data, "tab") ? 1 : -1)) % regions.length;
            item = 0;
            tui.requestRender();
            return;
          }
          if (reader && regions[region] !== "note") {
            const linkMode = regions[region] === "links";
            const count = linkMode ? reader.links.length : commands.length;
            if (matchesKey(data, "enter")) {
              const link = linkMode ? reader.links[item] : undefined;
              return finish(linkMode ? (link ? { link } : undefined) : commands[item]?.action);
            }
            if (matchesKey(data, "left") || matchesKey(data, "h") || matchesKey(data, "k")) item = (item + count - 1) % count;
            else if (matchesKey(data, "right") || matchesKey(data, "l") || matchesKey(data, "j")) item = (item + 1) % count;
            tui.requestRender();
            return;
          }
          if (matchesKey(data, "enter")) return finish();
          if (matchesKey(data, "up") || matchesKey(data, "k")) offset -= 1;
          else if (matchesKey(data, "down") || matchesKey(data, "j")) offset += 1;
          else if (matchesKey(data, "pageUp")) offset -= viewport().bodyRows;
          else if (matchesKey(data, "pageDown")) offset += viewport().bodyRows;
          else if (matchesKey(data, "home")) offset = 0;
          else if (matchesKey(data, "end")) offset = end;
          else return;
          tui.requestRender();
        },
      };
    }, { ...BROWSER_OVERLAY, blocked: { kind: "question", message: title } }),
  };
}

export function parseOpenArgs(args: string): OpenTarget {
  const graph = /^(.*?)\s*--graph\s*$/.exec(args);
  if (graph) return { project: graph[1]?.trim() || undefined, graph: "project" };
  const delimiter = /(?:^|\s)--note(?=\s|$)/.exec(args);
  if (!delimiter) return { project: args.trim() || undefined };
  const project = args.slice(0, delimiter.index).trim();
  const note = args.slice(delimiter.index + delimiter[0].length).trim();
  if (!note) throw new Error("Usage: /bm_open [workspace/project] [--note path or title]");
  return { project: project || undefined, note };
}

export function registerNoteBrowser(pi: ExtensionAPI): void {
  // Older Pi releases still support the original checkpoint extension.
  if (typeof pi.registerMcpServer !== "function") return;
  let browserState: BrowserState = { view: "closed" };
  pi.on("session_start", () => { browserState = { view: "closed" }; });
  pi.registerTool({
    name: "bm_browser_state",
    label: "Basic Memory Browser State",
    description: "Read the in-Pi browser's current or last view, project ID, folder, and note path. Returns no note content.",
    parameters: Type.Object({}),
    annotations: { readOnlyHint: true },
    async execute() {
      return { content: [{ type: "text", text: JSON.stringify(browserState) }], details: { state: browserState } };
    },
  });
  pi.registerTool({
    name: "bm_open",
    label: "Open Basic Memory",
    description: "Open the Basic Memory project and note browser inside Pi when the user says 'open Basic Memory' or asks to browse or edit notes interactively. The user chooses the project and confirms every save. Does not return note contents to the model.",
    promptGuidelines: [
      "When the user says 'open Basic Memory', call bm_open directly to open the in-Pi browser. Pass the project or note if requested. Use the web app only when the user specifically asks for it.",
    ],
    parameters: Type.Object({
      project: Type.Optional(Type.String({ description: "Project name, workspace/project, or project ID. Omit to show the project picker." })),
      note: Type.Optional(Type.String({ description: "Note path, permalink, or exact title to open directly in the project." })),
      folder: Type.Optional(Type.String({ description: "Project-relative folder to open instead of the root." })),
      heading: Type.Optional(Type.String({ description: "Heading to scroll to when opening a particular note." })),
      query: Type.Optional(Type.String({ description: "Optional initial note search instead of the project root." })),
      follow: Type.Optional(Type.String({ description: "Open the exact wiki-link label or target from the starting note before showing the reader. Requires note." })),
      graph: Type.Optional(Type.Union([Type.Literal("project"), Type.Literal("local")], {
        description: "Open the full project graph, or a local neighborhood centered on the given note.",
      })),
    }),
    reachesTools: () => "all",
    executionMode: "sequential",
    annotations: { readOnlyHint: false },
    async execute(_id, target, signal, _update, ctx) {
      if (!ctx.hasUI || ctx.mode !== "tui") throw new Error("The Basic Memory browser requires interactive Pi.");
      const ui = noteBrowserUI(ctx);
      const servers = memoryServers(ctx);
      if (servers.length === 0) throw new Error("Connect a Basic Memory MCP server in /mcp first.");
      const server = servers.length === 1 ? servers[0]
        : await pick(ui, "Choose a Basic Memory connection", servers, (name) => name.slice(5));
      const report = (next: BrowserState) => {
        browserState = next;
        pi.events.emit("basic-memory:browser-state", next);
      };
      report({ view: "project" });
      let text: string;
      try {
        text = server ? await browseNotes(ui, memoryClient(ctx, server, signal), target, report)
          : "Closed the Basic Memory browser.";
      } finally {
        report({ ...browserState, view: "closed" });
      }
      return { content: [{ type: "text", text }], details: { state: browserState } };
    },
  });
  pi.registerCommand("bm_open", {
    description: "Open Basic Memory in Pi: /bm_open [workspace/project] [--note path or title]",
    handler: async (args, ctx) => {
      if (!ctx.hasUI || ctx.mode !== "tui") {
        ctx.ui.notify("The Basic Memory browser requires interactive Pi.", "error");
        return;
      }
      if (!ctx.isIdle()) {
        ctx.ui.notify("Wait for the current turn to finish before opening Basic Memory.", "info");
        return;
      }
      let target: OpenTarget;
      try {
        target = parseOpenArgs(args);
      } catch (error) {
        ctx.ui.notify(error instanceof Error ? error.message : String(error), "warning");
        return;
      }
      // Only the extension tool context can make nested calls using Pi's existing MCP connection.
      const request = "Open Basic Memory inside Pi now. Call the bm_open tool, not the web app.";
      pi.sendUserMessage(target.project || target.note || target.graph ? `${request} Tool arguments: ${JSON.stringify(target)}` : request);
    },
  });
}
