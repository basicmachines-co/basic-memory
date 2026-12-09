import type { MemoryNote, NoteContext, ObservationItem, RelationItem } from "./bm-mcp.ts";
import type { ProjectGraph } from "./project-graph.ts";

interface InspectorUI {
  select(title: string, items: string[]): Promise<string | undefined>;
  preview(title: string, markdown: string): Promise<unknown>;
  notify(message: string, level: "info" | "warning" | "error"): void;
}

function singleLine(value: string): string {
  return value.replace(/[\x00-\x1f\x7f-\x9f]/g, " ").replace(/\s+/g, " ").trim();
}

export function frontmatterView(source: string): string {
  const lines = source.replace(/^\uFEFF/, "").split(/\r?\n/);
  const end = lines[0]?.trimEnd() === "---"
    ? lines.findIndex((line, index) => index > 0 && /^(?:---|\.\.\.)\s*$/.test(line)) : -1;
  if (end < 0) return "This note has no YAML frontmatter.";
  const yaml = lines.slice(1, end).join("\n");
  const ticks = (yaml.match(/`+/g) ?? []).reduce((max, run) => Math.max(max, run.length), 2);
  const fence = "`".repeat(ticks + 1);
  return `${fence}yaml\n${yaml}\n${fence}`;
}

export function observationsView(observations: readonly ObservationItem[], notice?: string): string {
  const groups = new Map<string, string[]>();
  for (const { category, content } of observations) {
    const label = singleLine(category);
    const entries = groups.get(label) ?? [];
    entries.push(content);
    groups.set(label, entries);
  }
  const blocks = Array.from(groups).sort(([a], [b]) => a.localeCompare(b)).map(([category, contents]) => {
    const heading = category.replace(/[\\`*_{}\[\]()<>!|]/g, "\\$&");
    return `## ${heading}\n\n${contents.map((content) => `- ${content.replace(/\r?\n/g, "\n  ")}`).join("\n")}`;
  });
  return [notice ? `> ${notice}` : "", ...blocks, ...(blocks.length ? [] : ["No indexed observations in this view."])]
    .filter(Boolean).join("\n\n");
}

export function graphRelations(graph: ProjectGraph, path: string): RelationItem[] | undefined {
  const current = graph.nodes.find((node) => node.path === path);
  if (!current) return undefined;
  const nodes = new Map(graph.nodes.map((node) => [node.id, node]));
  const items: RelationItem[] = [];
  for (const { from, to, relation } of graph.edges) {
    const other = from === current.id ? nodes.get(to) : undefined;
    if (other) items.push({ direction: "outgoing", label: relation, title: other.title, target: other.path });
    const source = to === current.id ? nodes.get(from) : undefined;
    if (source) items.push({ direction: "incoming", label: relation, title: source.title, target: source.path });
  }
  return items;
}

export async function inspectNote(
  ui: InspectorUI, note: MemoryNote,
  source: { context?: () => Promise<NoteContext>; graph?: () => Promise<ProjectGraph> },
): Promise<string | undefined> {
  const title = singleLine(note.title);
  let context: NoteContext | undefined;
  const readContext = async () => context ??= await source.context?.();
  while (true) {
    const selected = await ui.select(`Inspect ${title}`, ["Frontmatter", "Observations", "Relations", "Back to note"]);
    if (selected === undefined || selected === "Back to note") return;
    if (selected === "Frontmatter") {
      await ui.preview(`Frontmatter · ${title}`, frontmatterView(note.content));
      continue;
    }
    if (selected === "Observations") {
      if (!source.context) {
        ui.notify("This connection does not provide indexed observations.", "info");
        continue;
      }
      try {
        const result = await readContext();
        if (result) await ui.preview(`Observations · ${title}`, observationsView(result.observations, result.notice));
      } catch (error) {
        ui.notify(`Could not load observations: ${singleLine(error instanceof Error ? error.message : String(error))}`, "warning");
      }
      continue;
    }
    if (selected !== "Relations") continue;
    let items: RelationItem[] | undefined;
    let notice: string | undefined;
    try {
      if (source.graph) {
        const graph = await source.graph();
        items = graphRelations(graph, note.path);
        if (items) notice = "All indexed, resolved relations.";
      }
      if (!items) {
        const result = await readContext();
        items = result?.relations;
        notice = result?.notice;
      }
    } catch (error) {
      ui.notify(`Could not load relations: ${singleLine(error instanceof Error ? error.message : String(error))}`, "warning");
      continue;
    }
    if (!items) {
      ui.notify("This connection did not provide indexed relations for this note.", "info");
      continue;
    }
    const incoming = items.filter(({ direction }) => direction === "incoming");
    const outgoing = items.filter(({ direction }) => direction === "outgoing");
    const direction = await ui.select([`Relations · ${title}`, notice].filter(Boolean).join("\n"), [
      `Incoming (${incoming.length})`, `Outgoing (${outgoing.length})`, "Back to inspector",
    ]);
    const relations = direction?.startsWith("Incoming") ? incoming : direction?.startsWith("Outgoing") ? outgoing : undefined;
    if (!relations) continue;
    const choices = relations.map(({ label, title: name, target }, index) =>
      `${index + 1}. ${singleLine(label)} · ${singleLine(name)}${target ? "" : " (unresolved)"}`,
    );
    const chosen = await ui.select(`${direction} · ${title}`, [...choices, "Back to inspector"]);
    if (!chosen) continue;
    const relation = relations[choices.indexOf(chosen)];
    if (!relation) continue;
    if (relation.target) return relation.target;
    ui.notify("This relation has no resolved note yet.", "info");
  }
}
