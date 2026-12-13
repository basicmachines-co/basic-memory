import { createHash } from "node:crypto";

import type { ExtensionToolContext } from "@earendil-works/pi-coding-agent";

import type { ProjectGraph } from "./project-graph.ts";

const PROJECT_LIST = "__bm_project_list";
const INTENT = "Browse and edit Basic Memory notes interactively in Pi.";

export interface MemoryProject {
  id: string;
  name: string;
  qualifiedName?: string;
  label: string;
}

export interface NoteReference {
  title: string;
  path: string;
}

export interface FolderPage {
  entries: Array<NoteReference & { kind: "folder" | "note" }>;
  hasMore: boolean;
}

export interface MemoryNote extends NoteReference {
  content: string;
  permalink?: string;
  header?: { yaml: string; body: string };
  checksum?: string;
  url?: string;
  preview?: { kind: "rendered"; markdown: string } | { kind: "source"; reason: string };
}

export interface ObservationItem { category: string; content: string }
export interface RelationItem {
  direction: "incoming" | "outgoing";
  label: string;
  title: string;
  target?: string;
}
export interface NoteContext {
  observations: ObservationItem[];
  relations: RelationItem[];
  notice?: string;
}

function record(value: unknown): Record<string, unknown> | undefined {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? value as Record<string, unknown>
    : undefined;
}

function string(value: unknown): string | undefined {
  return typeof value === "string" && value.length > 0 ? value : undefined;
}

function rows(value: unknown, key: string): unknown[] {
  const values = record(value)?.[key];
  if (!Array.isArray(values)) throw new Error(`Basic Memory response is missing ${key}.`);
  return values;
}

function textOf(value: unknown): string {
  if (!Array.isArray(value)) return "";
  return value.flatMap((block) => {
    const item = record(block);
    return item?.type === "text" && typeof item.text === "string" ? [item.text] : [];
  }).join("\n");
}

export function parseNote(response: unknown): MemoryNote {
  const note = record(response);
  const path = string(note?.file_path);
  if (!path || typeof note?.content !== "string" || !/\.md$|\.markdown$/i.test(path)) {
    throw new Error("Basic Memory did not return a Markdown note.");
  }
  const content = note.content;
  // bm_read has already parsed the opening block. Preserve the exact YAML for
  // inspection and the complete input for edits, even on a dependency-free install.
  let header: MemoryNote["header"];
  if (record(note.frontmatter)) {
    const lines = content.split(/\r?\n/);
    const end = lines.findIndex((line, i) => i > 0 && line.trim() === "---");
    if (lines[0]?.trim() === "---" && end > 0) {
      header = { yaml: lines.slice(1, end).join("\n"), body: lines.slice(end + 1).join("\n") };
    }
  }
  const checksum = string(note.revision_checksum) ?? string(note.checksum);
  const summary = record(note.review_summary);
  const hasReviewHistory = summary !== undefined
    && [summary.open_comments, summary.resolved_comments, summary.pending_suggestions, summary.total_pending]
      .some((count) => typeof count === "number" && count > 0);
  // A full overwrite must not replace a projection, strip review markup, or save a truncated read.
  const editable = checksum === createHash("sha256").update(content).digest("hex")
    && !hasReviewHistory && !record(note.frontmatter)?.generated
    && (note.review_mode === undefined || note.review_mode === "raw")
    && !/[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]/.test(content);
  return {
    path,
    title: string(note.title) ?? path,
    content,
    header,
    permalink: string(note.permalink),
    checksum: editable ? checksum : undefined,
    url: string(note.web_app_url),
  };
}

export function parseNoteContext(response: unknown, note: MemoryNote, allTime: boolean, limit: number): NoteContext {
  const result = rows(response, "results").map(record).find((item) => {
    const primary = record(item?.primary_result);
    return primary?.type === "entity" && (primary.file_path === note.path
      || (note.permalink !== undefined && primary.permalink === note.permalink));
  });
  if (!result) throw new Error("Basic Memory did not return indexed context for this note.");
  const id = string(record(result.primary_result)?.external_id);
  if (!id) throw new Error("Basic Memory returned note context without an entity ID.");
  const observations = rows(result, "observations").flatMap((value) => {
    const item = record(value);
    const category = string(item?.category), content = string(item?.content);
    return category && content ? [{ category, content }] : [];
  });
  const related = rows(result, "related_results").map(record);
  const paths = new Map(related.filter((item) => item?.type === "entity").map((item) =>
    [string(item?.external_id), string(item?.file_path)],
  ));
  const relations: RelationItem[] = [];
  for (const edge of related) {
    if (edge?.type !== "relation") continue;
    const label = string(edge.relation_type);
    if (!label) continue;
    const from = string(edge.from_entity_external_id), to = string(edge.to_entity_external_id);
    if (from === id) {
      relations.push({
        direction: "outgoing", label,
        title: string(edge.to_entity) ?? string(edge.to_name) ?? to ?? "Unresolved target",
        target: to ? paths.get(to) ?? to : undefined,
      });
    }
    if (to === id) {
      relations.push({
        direction: "incoming", label,
        title: string(edge.from_entity) ?? from ?? "Unknown source",
        target: from ? string(edge.file_path) ?? paths.get(from) ?? from : undefined,
      });
    }
  }
  const notices = [
    ...(allTime ? [] : ["This server limits related results to the last 364 days."]),
    ...(related.length >= limit ? [`The server returned its limit of ${limit} related results.`] : []),
  ];
  return { observations, relations, notice: notices.join(" ") || undefined };
}

type McpToolContext = Pick<ExtensionToolContext, "tools" | "executeTool">;

export function memoryServers(ctx: Pick<McpToolContext, "tools">): string[] {
  return ctx.tools.flatMap(({ name }) =>
    name.startsWith("mcp__") && name.endsWith(PROJECT_LIST)
      ? [name.slice(0, -PROJECT_LIST.length)]
      : []);
}

export interface MemoryClient {
  projects(): Promise<MemoryProject[]>;
  graph?(project: string): Promise<ProjectGraph>;
  listFolder(project: string, path: string, page: number): Promise<FolderPage>;
  search(project: string, query: string): Promise<NoteReference[]>;
  supportsSourcePath?: boolean;
  read(project: string, path: string, sourcePath?: string): Promise<MemoryNote>;
  context?(project: string, note: MemoryNote): Promise<NoteContext>;
  canWrite: boolean;
  save(project: string, note: MemoryNote, content: string): Promise<void>;
}

export function memoryClient(ctx: McpToolContext, server: string, signal?: AbortSignal): MemoryClient {
  function supports(tool: string, param?: string): boolean {
    const definition = ctx.tools.find(({ name }) => name === `${server}__${tool}`);
    return definition !== undefined && (param === undefined
      || Object.hasOwn(record(record(definition.parameters)?.properties) ?? {}, param));
  }

  async function call(tool: string, args: Record<string, unknown>): Promise<unknown> {
    const result = await ctx.executeTool(`${server}__${tool}`, {
      ...args,
      ...(tool === "bm_graph" ? {} : { output_format: "json" }),
    }, { signal });
    // Pi may truncate the model-facing text; the nested MCP envelope retains the full response.
    const envelope = record(result.result.structuredContent);
    const text = textOf(envelope?.content ?? result.result.content);
    if (result.isError || envelope?.isError === true) throw new Error(text || `${tool} failed.`);
    const payload: unknown = envelope?.structuredContent ?? JSON.parse(text);
    // FastMCP wraps these tool payloads in `result`; Cloud can add guidance beside that wrapper.
    return record(record(payload)?.result) ?? payload;
  }

  return {
    async projects() {
      return rows(await call("bm_project_list", {}), "projects").map((value) => {
        const project = record(value);
        const id = string(project?.external_id);
        const name = string(project?.name);
        if (!id || !name) throw new Error("Basic Memory returned a project without a name or ID.");
        return {
          id, name, qualifiedName: string(project?.qualified_name),
          label: `${string(project?.workspace_name) ?? "Local"} / ${name}`,
        };
      });
    },
    graph: supports("bm_graph") ? async (project) => {
      const response = await call("bm_graph", { project });
      const nodes = rows(response, "nodes").map((value) => {
        const node = record(value);
        const id = string(node?.external_id), title = string(node?.title), path = string(node?.file_path);
        if (!id || !title || !path) throw new Error("Basic Memory returned an incomplete graph node.");
        return { id, title, path };
      });
      const edges = rows(response, "edges").map((value) => {
        const edge = record(value);
        const from = string(edge?.from_id), to = string(edge?.to_id), relation = string(edge?.relation_type);
        if (!from || !to || !relation) throw new Error("Basic Memory returned an incomplete graph edge.");
        return { from, to, relation };
      });
      return { nodes, edges };
    } : undefined,
    async listFolder(project, path, page) {
      const response = await call("bm_list", { project, path, page, page_size: 30, sort: "title_asc" });
      const entries: FolderPage["entries"] = [];
      for (const value of rows(response, "nodes")) {
        const item = record(value);
        if (item?.type === "directory") {
          const directory = string(item.directory_path);
          if (directory) entries.push({ kind: "folder", path: directory, title: string(item.name) ?? directory });
        } else if (item?.type === "file") {
          const file = string(item.file_path);
          if (file && /\.(?:md|markdown)$/i.test(file)) {
            entries.push({ kind: "note", path: file, title: string(item.title) ?? string(item.name) ?? file });
          }
        }
      }
      return { entries, hasMore: record(response)?.has_more === true };
    },
    async search(project, query) {
      const args = { project, items: ["note"], page_size: 30 };
      const response = query
        ? await call("bm_search", { ...args, query, compact: true })
        : await call("bm_recent", args);
      return rows(response, "results").flatMap((value) => {
        const item = record(value);
        const path = string(item?.file_path);
        return path && /\.md$|\.markdown$/i.test(path) ? [{ path, title: string(item?.title) ?? path }] : [];
      });
    },
    supportsSourcePath: supports("bm_read", "source_path"),
    async read(project, path, sourcePath) {
      const scope = {
        project,
        identifier: path,
        ...(sourcePath && supports("bm_read", "source_path") ? { source_path: sourcePath } : {}),
        ...(supports("bm_read", "intent") ? { intent: INTENT } : {}),
      };
      const source = record(await call("bm_read", {
        ...scope,
        include_frontmatter: true,
        ...(supports("bm_read", "review_mode") ? { review_mode: "raw" } : {}),
      }));
      const note = parseNote(source);
      if (!/^\s*::bm-[a-z][\w-]*/m.test(note.content)) return note;
      if (!supports("bm_read", "view")) {
        return { ...note, preview: { kind: "source", reason: "This server does not render CoMark." } };
      }
      // The server resolves component data and live queries. Its projection is never editable source.
      try {
        const rendered = record(await call("bm_read", {
          ...scope,
          identifier: note.path,
          view: "text",
          include_frontmatter: false,
        }));
        const revision = string(source?.revision_checksum) ?? string(source?.checksum);
        const renderedRevision = string(rendered?.revision_checksum) ?? string(rendered?.checksum);
        if (rendered?.view !== "text" || typeof rendered.content !== "string" || rendered.file_path !== note.path) {
          return { ...note, preview: { kind: "source", reason: "This server did not return a rendered view." } };
        }
        if (!revision || revision !== renderedRevision) {
          return { ...note, preview: { kind: "source", reason: "The rendered revision could not be matched to the source." } };
        }
        return { ...note, preview: { kind: "rendered", markdown: rendered.content } };
      } catch (error) {
        if (signal?.aborted) throw error;
        return { ...note, preview: { kind: "source", reason: "Basic Memory could not render CoMark for this note." } };
      }
    },
    context: supports("bm_context") ? async (project, note) => {
      const allTime = supports("bm_context", "all_time");
      const maxRelated = 100;
      const response = await call("bm_context", {
        project,
        identifier: note.permalink ?? note.path,
        depth: 1,
        page_size: 1,
        max_related: maxRelated,
        compact: false,
        ...(allTime ? { all_time: true } : { since: "364d" }),
      });
      return parseNoteContext(response, note, allTime, maxRelated);
    } : undefined,
    canWrite: supports("bm_write", "expected_checksum"),
    async save(project, note, content) {
      if (!note.checksum || !supports("bm_write", "expected_checksum")) {
        throw new Error("This note or server does not support a safe overwrite.");
      }
      const response = await call("bm_write", {
        project,
        identifier: note.path,
        overwrite: true,
        expected_checksum: note.checksum,
        content,
        ...(supports("bm_write", "replace_frontmatter") ? { replace_frontmatter: true } : {}),
        ...(supports("bm_write", "intent") ? { intent: INTENT } : {}),
      });
      if (record(response)?.action !== "updated") {
        throw new Error("Basic Memory did not confirm the update. Check the note before retrying.");
      }
    },
  };
}
