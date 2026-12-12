import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { test } from "node:test";

import { Type } from "typebox";

import { memoryClient, memoryServers, parseNote, type MemoryClient } from "../extensions/bm-mcp.ts";
import { browseNotes, browserViewport, editNote, parseBrowserCommand, parseOpenArgs, styleTextFigure, type BrowserState } from "../extensions/note-browser.ts";
import { drawMermaid, presentNote } from "../extensions/note-presentation.ts";

const frontmatter = "---\ntitle: Plan\n---\n";
const originalView = "\n# Plan\n\nFirst draft.\n";
const original = frontmatter + originalView;
const draft = original.replace("First draft.", "Edited by the user.");
const checksum = createHash("sha256").update(original).digest("hex");
const response = { title: "Plan", frontmatter: { title: "Plan" }, file_path: "notes/plan.md", content: original, revision_checksum: checksum };
const note = parseNote(response);

function client(save: MemoryClient["save"]): MemoryClient {
  return {
    projects: async () => [{ id: "project-a", name: "Plans", label: "Work / Plans" }],
    listFolder: async (project, path, page) => {
      assert.equal(project, "project-a");
      assert.equal(path, "/");
      assert.equal(page, 1);
      return { entries: [{ kind: "note", ...note }], hasMore: false };
    },
    search: async () => assert.fail("searched before the user selected Search project"),
    read: async (project, path) => {
      assert.equal(project, "project-a");
      assert.equal(path, note.path);
      return note;
    },
    canWrite: true,
    save,
  };
}

function ui(actions: string[], edits = [draft]) {
  const previews: string[] = [];
  const prefilled: string[] = [];
  const notifications: string[] = [];
  const copied: string[] = [];
  return {
    previews, prefilled, notifications, copied,
    select: async (
      _title: string, choices: string[], _shortcuts?: readonly { keys: readonly string[]; choice: string }[],
      _highlighted?: string,
    ) => {
      const action = actions.shift();
      if (action) assert.ok(choices.includes(action), `Missing action: ${action}`);
      return action;
    },
    input: async (): Promise<string | undefined> => assert.fail("showed a search prompt unexpectedly"),
    editor: async (_title: string, content: string) => {
      prefilled.push(content);
      return edits.shift();
    },
    preview: async (_title: string, markdown: string, _editable?: boolean): Promise<"edit" | "back" | "quit" | void> => {
      previews.push(markdown);
    },
    notify: (message: string) => { notifications.push(message); },
    copy: async (text: string) => { copied.push(text); },
  };
}

test("opening a graph node and going back restores the same graph selection and zoom", async () => {
  const node = { id: "graph-node", title: note.title, path: note.path };
  const states: BrowserState[] = [];
  let graphVisits = 0;
  let requests = 0;
  await browseNotes({
    ...ui(["Close browser"]),
    async graph(_title, data, points, state) {
      assert.deepEqual(data.nodes, [node]);
      assert.ok(points.get(node.id));
      if (++graphVisits === 1) {
        state.zoom = 2;
        state.selected = node.id;
        return node;
      }
      assert.equal(state.zoom, 2);
      assert.equal(state.selected, node.id);
      return undefined;
    },
    async preview() { return "back"; },
  }, {
    ...client(async () => assert.fail("unexpected save")),
    async graph(project) { assert.equal(project, "project-a"); requests++; return { nodes: [node], edges: [] }; },
  }, { project: "Work/Plans", graph: "project" }, (state) => states.push(state));
  assert.equal(graphVisits, 2);
  assert.equal(requests, 1);
  assert.deepEqual(states.map(({ view }) => view), ["project", "graph", "note", "graph", "folder"]);
});

test("opens a named project without showing the project picker", async () => {
  const browser = ui(["Close browser"]);
  const result = await browseNotes(browser, client(async () => assert.fail("unexpected save")), { project: "work/plans" });
  assert.equal(result, "Closed the Basic Memory browser.");
});

test("opens a note directly and quit leaves without opening a folder or saving", async () => {
  const browser = ui([]);
  const bm = client(async () => assert.fail("unexpected save"));
  const result = await browseNotes({
    ...browser,
    select: async () => assert.fail("showed a menu instead of opening the note"),
    preview: async (title, markdown) => {
      assert.equal(title, "Plan");
      assert.equal(markdown, originalView);
      return "quit";
    },
  }, {
    ...bm,
    projects: async () => [
      ...await bm.projects(),
      { id: "project-b", name: "Plans", label: "Personal / Plans" },
    ],
    listFolder: async () => assert.fail("opened a folder instead of quitting"),
  }, { project: "Work/Plans", note: note.path });
  assert.equal(result, "Closed the Basic Memory browser.");
});

test("parses project names and note paths with spaces for the slash command", () => {
  assert.deepEqual(parseOpenArgs("Basic Memory/Basic Memory LLC --note specs/Project plan.md"), {
    project: "Basic Memory/Basic Memory LLC", note: "specs/Project plan.md",
  });
  assert.deepEqual(parseOpenArgs("--note Plan"), { project: undefined, note: "Plan" });
  assert.throws(() => parseOpenArgs("Personal/pi --note"), /Usage:/);
});

test("renders Basic Memory semantics without interpreting code examples or external links", () => {
  const source = [
    "- [decision] Ship it",
    "- depends_on [[Release#Checklist|release plan]]",
    "See `[[Inline example]]` and [site](https://example.com).",
    "```md", "- depends_on [[Fenced example]]", "```",
  ].join("\n");
  const result = presentNote(source);
  assert.match(result.markdown, /\*\*\[decision\]\*\* Ship it/);
  assert.match(result.markdown, /\*\*depends\\_on\*\* → \*\*⟦release plan⟧\*\*/);
  assert.ok(result.markdown.includes("`[[Inline example]]`"));
  assert.ok(result.markdown.includes("[site](https://example.com)"));
  assert.ok(result.markdown.includes("[[Fenced example]]"));
  assert.deepEqual(result.links, [{ target: "Release", heading: "Checklist", label: "release plan" }]);
});

test("draws small Mermaid flows and keeps unsupported diagrams available as source", () => {
  const small = 'flowchart LR\nA["Build"] -->|then| B[Test]';
  assert.equal(drawMermaid(small), "⟦Build⟧ ── then ──▶ ⟦Test⟧");
  const unsupported = "```mermaid\nsequenceDiagram\nA->>B: Hello\n```";
  assert.match(presentNote(unsupported).markdown, /Mermaid diagram/);
  assert.doesNotMatch(presentNote(unsupported).markdown, /sequenceDiagram/);
  assert.equal(presentNote(unsupported, "source").markdown, unsupported);
});

test("renders a bounded summary of larger Mermaid flowcharts and expands the full figure", () => {
  const nodes = Array.from({ length: 30 }, (_, index) => `n${index}[\"Node ${index}\"]`);
  const edges = Array.from({ length: 29 }, (_, index) => `n${index} -->|depends on| n${index + 1}`);
  const source = `\`\`\`mermaid\n${["flowchart LR", ...nodes, ...edges].join("\n")}\n\`\`\``;
  const compact = presentNote(source).markdown;
  assert.match(compact, /⟦Node 0⟧ ── depends on ──▶ ⟦Node 1⟧/);
  assert.match(compact, /21 more rows/);
  assert.doesNotMatch(compact, /Node 29/);
  assert.match(presentNote(source, "expanded").markdown, /⟦Node 29⟧/);
  assert.equal(presentNote(source, "source").markdown, source);
});

test("parses Vim-style browser commands without evaluating arbitrary input", () => {
  assert.equal(parseBrowserCommand(":q!"), "quit");
  assert.equal(parseBrowserCommand("back"), "back");
  assert.equal(parseBrowserCommand(":source"), "source");
  assert.equal(parseBrowserCommand(":!ls"), undefined);
});

test("follows a wiki link in the same project, restores reader position, and reports state without content", async () => {
  const states: BrowserState[] = [];
  const browser = ui([]);
  let visited = 0;
  assert.equal(await browseNotes({
    ...browser,
    async preview(title, _markdown, _editable, _figures, reader) {
      assert.ok(reader);
      visited++;
      if (visited === 1) {
        assert.equal(title, "Plan");
        reader.offset = 17;
        assert.ok(reader.links[0]);
        return { link: reader.links[0] };
      }
      if (visited === 2) {
        assert.equal(title, "Release");
        assert.equal(reader.anchor, "Checklist");
        return "back";
      }
      assert.equal(title, "Plan");
      assert.equal(reader.offset, 17);
      return "quit";
    },
  }, {
    ...client(async () => assert.fail("unexpected save")),
    async read(project, path, sourcePath) {
      assert.equal(project, "project-a");
      if (path === "Release") assert.equal(sourcePath, note.path);
      assert.ok(path === note.path || path === "Release");
      return path === note.path ? { ...note, header: undefined, content: "[[Release#Checklist]]" }
        : { title: "Release", path: "release.md", content: "## Checklist" };
    },
  }, { project: "Work/Plans", note: note.path }, (state) => states.push(state)), "Closed the Basic Memory browser.");
  assert.deepEqual(states, [
    { view: "project" },
    { view: "note", project: "project-a", folder: "/", note: note.path },
    { view: "note", project: "project-a", folder: "/", note: "release.md" },
    { view: "note", project: "project-a", folder: "/", note: note.path },
  ]);
});

test("opens an exact wiki link on behalf of the caller without showing the starting note first", async () => {
  const reads: string[] = [];
  await browseNotes({
    ...ui([]),
    async preview(title, _markdown, _editable, _figures, reader) {
      assert.equal(title, "Release");
      assert.equal(reader?.anchor, "Checklist");
      return "quit";
    },
  }, {
    ...client(async () => assert.fail("unexpected save")),
    async read(project, path) {
      assert.equal(project, "project-a");
      reads.push(path);
      return path === note.path ? { ...note, header: undefined, content: "[[../guides/Release.md#Checklist|Launch plan]]" }
        : { title: "Release", path: "release.md", content: "## Checklist" };
    },
  }, { project: "Work/Plans", note: note.path, follow: "Launch plan" });
  assert.deepEqual(reads, [note.path, "guides/Release.md"]);
});

test("styles CoMark chart sprites without changing their values or plain code blocks", () => {
  const chart = "+--- [ THROUGHPUT ] ---+\n| Before ██··  42/s    |\n| After  ████  96/s    |\n+--------------------+";
  const color = (role: string, text: string) => `<${role}>${text}</${role}>`;
  const lines = styleTextFigure(chart, "text", color);
  assert.ok(lines);
  assert.match(lines[1] ?? "", /<accent>██<\/accent><dim>··<\/dim>  42\/s/);
  assert.match(lines[2] ?? "", /<accent>████<\/accent>  96\/s/);
  assert.equal(styleTextFigure(chart, "mermaid", color), undefined);
  assert.equal(styleTextFigure("not a frame", "text", color), undefined);
});

test("uses the terminal height while reserving room for headings and shortcuts", () => {
  const header = ["Project"];
  const footer = ["Scroll", "Back"];
  assert.deepEqual(browserViewport(60, header, footer), { header, footer, bodyRows: 55 });
  assert.deepEqual(browserViewport(12, header, footer), { header, footer, bodyRows: 7 });
  assert.deepEqual(browserViewport(5, header, footer), { header, footer: ["Scroll"], bodyRows: 1 });
});

test("returns to the saved note and uses the stored checksum when editing again", async () => {
  const savedContent = draft.trimEnd() + "\n\n";
  const secondDraft = draft.replace("Edited by the user.", "Edited again.");
  const browser = ui([
    "1. Work / Plans", "1. Plan — notes/plan.md", "Edit Markdown", "Save", "Edit Markdown", "Save", "Close browser",
  ], [draft, secondDraft]);
  let stored = note;
  const saves: Array<{ checksum?: string; content: string }> = [];
  const bm = client(async (project, selected, content) => {
    assert.equal(project, "project-a");
    assert.equal(selected.path, "notes/plan.md");
    assert.equal(selected.checksum, stored.checksum);
    saves.push({ checksum: selected.checksum, content });
    const canonical = saves.length === 1 ? savedContent : content;
    stored = parseNote({ ...response, content: canonical, revision_checksum: createHash("sha256").update(canonical).digest("hex") });
  });
  const result = await browseNotes(browser, { ...bm, read: async () => stored });
  assert.deepEqual(browser.prefilled, [original, savedContent]);
  assert.equal(browser.previews[0], originalView);
  assert.match(browser.previews[1] ?? "", /\+Edited by the user\./);
  assert.equal(browser.previews[2], savedContent.slice(frontmatter.length));
  assert.equal(browser.previews[4], secondDraft.slice(frontmatter.length));
  assert.deepEqual(saves, [
    { checksum, content: draft },
    { checksum: createHash("sha256").update(savedContent).digest("hex"), content: secondDraft },
  ]);
  assert.equal(result, "Saved a Basic Memory note from the interactive editor.");
});

test("editing directly from the preview still requires reviewing and confirming a save", async () => {
  const browser = ui(["1. Work / Plans", "1. Plan — notes/plan.md", "Save"]);
  let saves = 0;
  await browseNotes({
    ...browser,
    async preview(_title, _markdown, editable) {
      if (editable) return saves === 0 ? "edit" : "back";
    },
  }, client(async () => { saves++; }));
  assert.deepEqual(browser.prefilled, [original]);
  assert.equal(saves, 1);
});

test("the search prompt explains how to show recent notes without typing a query", async () => {
  const browser = ui(["1. Work / Plans", "Search project", "1. Plan — notes/plan.md", "Close browser"]);
  const bm = client(async () => assert.fail("unexpected save"));
  await browseNotes({
    ...browser,
    select: async (title, choices, shortcuts) => {
      if (choices.includes("Search project")) {
        assert.deepEqual(shortcuts, [
          { keys: ["s", "/"], choice: "Search project" }, { keys: ["q", "!q"], choice: "Close browser" },
        ]);
      }
      return browser.select(title, choices);
    },
    input: async (title) => {
      assert.match(title, /press Enter with the field blank to show recent notes/);
      return "";
    },
  }, {
    ...bm,
    search: async (project, query) => {
      assert.equal(project, "project-a");
      assert.equal(query, "");
      return [note];
    },
  });
  assert.deepEqual(browser.previews, [originalView]);
});

test("opens the project root and restores the selected row on the way back", async () => {
  const browser = ui([
    "1. Work / Plans", "1. Notes/", "1. Plan — notes/plan.md", "Back to folder", "Up one folder", "Close browser",
  ]);
  const visits: Array<[string, number]> = [];
  const highlightedRows: Array<string | undefined> = [];
  await browseNotes({
    ...browser,
    select: async (title, choices, shortcuts, highlighted) => {
      if (choices.includes("Search project")) highlightedRows.push(highlighted);
      return browser.select(title, choices, shortcuts);
    },
  }, {
    ...client(async () => assert.fail("unexpected save")),
    async listFolder(project, path, page) {
      assert.equal(project, "project-a");
      visits.push([path, page]);
      return {
        entries: path === "/" ? [{ kind: "folder", path: "/notes", title: "Notes" }]
          : [{ kind: "note", path: note.path, title: note.title }],
        hasMore: false,
      };
    },
  });
  assert.deepEqual(visits, [["/", 1], ["/notes", 1], ["/notes", 1], ["/", 1]]);
  assert.deepEqual(highlightedRows, [undefined, undefined, "1. Plan — notes/plan.md", "1. Notes/"]);
  assert.deepEqual(browser.previews, [originalView]);
});

test("discarding a draft does not write the note", async () => {
  assert.equal(await editNote(ui(["Discard draft"]), client(async () => assert.fail("unexpected save")), "project-a", note), false);
});

test("a stale save keeps the draft available without accepting a fresh checksum", async () => {
  const browser = ui(["Save", "Copy draft and close"]);
  const result = await editNote(browser, client(async (_project, selected) => {
    assert.equal(selected.checksum, checksum);
    throw new Error("REVISION_CONFLICT");
  }), "project-a", note);
  assert.equal(result, false);
  assert.deepEqual(browser.copied, [draft]);
  assert.match(browser.notifications[0] ?? "", /REVISION_CONFLICT/);
});

test("uses the full native MCP envelope and sends a checksum-guarded overwrite", async () => {
  const server = "mcp__basic_memory";
  const calls: Array<{ name: string; args: unknown }> = [];
  const context: Parameters<typeof memoryClient>[0] = {
    tools: [
      { name: `${server}__bm_project_list`, parameters: Type.Object({}) },
      { name: `${server}__bm_read`, parameters: Type.Object({ review_mode: Type.String(), source_path: Type.Optional(Type.String()) }) },
      { name: `${server}__bm_write`, parameters: Type.Object({ expected_checksum: Type.String() }) },
    ].map((tool) => ({ ...tool, label: tool.name, description: tool.name, execute: async () => assert.fail() })),
    async executeTool(name, args) {
      calls.push({ name, args });
      const structuredContent: Awaited<ReturnType<typeof context.executeTool>>["result"]["structuredContent"] = name.endsWith("__bm_read") ? { ...response, review_mode: "raw" }
        : name.endsWith("__bm_write") ? { action: "updated" }
        : name.endsWith("__bm_project_list") ? { projects: [{ name: "Plans", workspace_name: "Work", external_id: "project-a" }] }
        : name.endsWith("__bm_list") ? {
          nodes: [
            { type: "directory", name: "Notes", directory_path: "/notes", file_path: null },
            { type: "file", name: "Plan", file_path: "plan.md" },
            { type: "file", name: "Attachment", file_path: "image.png" },
          ],
          has_more: true,
        }
        : { results: [{ title: "Plan", file_path: "notes/plan.md" }] };
      return {
        toolCall: { type: "toolCall", id: "nested", name, arguments: {} },
        result: {
          content: [{ type: "text", text: "Truncated model-facing text" }],
          details: {},
          structuredContent: {
            content: [],
            structuredContent: name.endsWith("__bm_write") ? structuredContent : {
              result: structuredContent,
              onboarding_guidance: "Cloud may add guidance outside the tool payload.",
            },
          },
        },
        isError: false,
      };
    },
  };
  assert.deepEqual(memoryServers(context), [server]);
  const bm = memoryClient(context, server);
  const [project] = await bm.projects();
  assert.deepEqual(project, { id: "project-a", name: "Plans", qualifiedName: undefined, label: "Work / Plans" });
  assert.ok(project);
  assert.deepEqual(await bm.listFolder(project.id, "/", 2), {
    entries: [
      { kind: "folder", title: "Notes", path: "/notes" },
      { kind: "note", title: "Plan", path: "plan.md" },
    ],
    hasMore: true,
  });
  const references = [{ title: "Plan", path: "notes/plan.md" }];
  assert.deepEqual(await bm.search(project.id, ""), references);
  assert.deepEqual(await bm.search(project.id, "plan"), references);
  const selected = await bm.read(project.id, "Plan", "notes/start.md");
  await bm.save(project.id, selected, draft);
  assert.deepEqual(calls.slice(1), [
    { name: `${server}__bm_list`, args: {
      project: "project-a", path: "/", page: 2, page_size: 30, sort: "title_asc", output_format: "json",
    } },
    { name: `${server}__bm_recent`, args: {
      project: "project-a", items: ["note"], page_size: 30, output_format: "json",
    } },
    { name: `${server}__bm_search`, args: {
      project: "project-a", items: ["note"], page_size: 30, query: "plan", compact: true, output_format: "json",
    } },
    { name: `${server}__bm_read`, args: {
      project: "project-a", identifier: "Plan", source_path: "notes/start.md", include_frontmatter: true,
      review_mode: "raw", output_format: "json",
    } },
    { name: `${server}__bm_write`, args: {
      project: "project-a", identifier: "notes/plan.md", overwrite: true,
      expected_checksum: checksum, content: draft, output_format: "json",
    } },
  ]);
});

test("renders CoMark from the server but opens the original Markdown in the editor", async () => {
  const source = original + "\n::bm-stat{label=\"Open tasks\" query=\"notes | count\"}\n::\n";
  const revision = createHash("sha256").update(source).digest("hex");
  const rendered = "# Plan\n\n**Open tasks:** 12\n";
  const calls: unknown[] = [];
  const server = "mcp__basic_memory";
  const context: Parameters<typeof memoryClient>[0] = {
    tools: [{
      name: `${server}__bm_read`, label: "Read", description: "Read a note",
      parameters: Type.Object({ view: Type.String(), review_mode: Type.String() }),
      execute: async () => assert.fail(),
    }],
    async executeTool(name, args) {
      calls.push(args);
      const textView = calls.length === 2;
      return {
        toolCall: { type: "toolCall", id: "read", name, arguments: {} },
        isError: false,
        result: {
          content: [], details: {},
          structuredContent: { structuredContent: {
            ...response,
            content: textView ? rendered : source,
            view: textView ? "text" : "markdown",
            review_mode: textView ? "structured" : "raw",
            revision_checksum: revision,
          } },
        },
      };
    },
  };
  const selected = await memoryClient(context, server).read("project-a", note.path);
  assert.deepEqual(calls, [
    { project: "project-a", identifier: note.path, include_frontmatter: true, review_mode: "raw", output_format: "json" },
    { project: "project-a", identifier: note.path, include_frontmatter: false, view: "text", output_format: "json" },
  ]);
  assert.equal(selected.content, source);
  assert.equal(selected.checksum, revision);
  assert.deepEqual(selected.preview, { kind: "rendered", markdown: rendered });

  const browser = ui(["1. Work / Plans", "1. Plan — notes/plan.md", "Edit Markdown", "Close browser"], [source]);
  await browseNotes(browser, {
    ...client(async () => assert.fail("unexpected save")),
    read: async () => selected,
  });
  assert.deepEqual(browser.previews, [rendered, rendered]);
  assert.deepEqual(browser.prefilled, [source]);
});

test("cannot overwrite partial, projected, generated, or reviewed note content", () => {
  assert.equal(parseNote(response).checksum, checksum);
  for (const unsafe of [
    { ...response, content: "A different revision" },
    { ...response, review_mode: "structured" },
    { ...response, frontmatter: { generated: { by: "wiki" } } },
    { ...response, review_summary: { pending_suggestions: 1 } },
  ]) assert.equal(parseNote(unsafe).checksum, undefined);
});

test("searching from a graph node opens results without returning to the graph", async () => {
  const node = { id: "plan", title: note.title, path: note.path };
  const views: string[] = [];
  await browseNotes({
    ...ui(["Close browser"]),
    async graph() {
      assert.equal(views.filter(view => view === "graph").length, 1);
      return node;
    },
    async preview() { return "search"; },
    async input() { return "rollout"; },
  }, {
    ...client(async () => assert.fail("unexpected save")),
    async graph() { return { nodes: [node], edges: [] }; },
    async search(project, query) {
      assert.equal(project, "project-a");
      assert.equal(query, "rollout");
      return [note];
    },
  }, { project: "Plans", graph: "project" }, state => views.push(state.view));
  assert.deepEqual(views, ["project", "graph", "note", "search"]);
});

test("only server-confirmed frontmatter is omitted from the reader and link list", async () => {
  const content = '---\nexample: "[[Plan]]"\n---\nBody';
  for (const frontmatter of [null, undefined, { example: "[[Plan]]" }]) {
    const selected = parseNote({ ...response, content, frontmatter });
    await browseNotes({
      ...ui([]),
      async preview(_title, markdown, _editable, _figures, reader) {
        assert.equal(markdown.startsWith("---"), !frontmatter);
        assert.deepEqual(reader?.links.map(link => link.target), frontmatter ? [] : ["Plan"]);
        return "quit";
      },
    }, {
      ...client(async () => assert.fail("unexpected save")),
      read: async () => selected,
    }, { project: "Plans", note: note.path });
  }
});
