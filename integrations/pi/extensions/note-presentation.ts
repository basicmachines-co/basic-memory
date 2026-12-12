import { isMap, parseDocument } from "yaml";

export interface WikiTarget {
  target: string;
  heading?: string;
  label: string;
}

export type DiagramMode = "compact" | "expanded" | "source";

export interface NotePresentation {
  markdown: string;
  links: WikiTarget[];
  hasDiagrams: boolean;
}

const WIKI_LINK = /(?<![\\!])\[\[([^\[\]\r\n]+)\]\]/g;
const FENCE = /^( {0,3})(`{3,}|~{3,})(.*)$/;

function markdownText(value: string): string {
  return value.replace(/[\\`*_{}\[\]()<>!|]/g, "\\$&");
}

function wikiLine(line: string, links: WikiTarget[]): string {
  // Match code spans and links in one pass so examples cannot become navigation targets.
  const relation = line.match(/^(\s*[-*+]\s+)([\w][\w -]{0,39})\s+((?:\[\[[^\]]+\]\][\s,]*)+)$/);
  if (relation) line = `${relation[1]}**${markdownText((relation[2] ?? "").trim())}** → ${relation[3]}`;
  line = line.replace(/^(\s*[-*+]\s+)\[([a-z][\w-]*)\](?=\s)/i, (match, prefix: string, category: string) =>
    category.toLowerCase() === "x" ? match : `${prefix}**[${markdownText(category)}]**`,
  );
  return line.replace(new RegExp(`(?<ticks>\x60+)(?!\x60).*?(?<!\x60)\\k<ticks>(?!\x60)|${WIKI_LINK.source}`, "g"),
    (match, ticks: string | undefined, reference: string | undefined) => {
      if (ticks || !reference) return match;
      const aliasIndex = reference.indexOf("|");
      const destination = (aliasIndex < 0 ? reference : reference.slice(0, aliasIndex)).trim();
      const hash = destination.indexOf("#");
      const target = (hash < 0 ? destination : destination.slice(0, hash)).trim();
      const heading = hash < 0 ? undefined : destination.slice(hash + 1).trim() || undefined;
      if ((!target && !heading) || /^[a-z][a-z\d+.-]*:/i.test(target)) return match;
      const label = (aliasIndex < 0 ? "" : reference.slice(aliasIndex + 1)).trim() || destination;
      const link = { target, heading, label };
      if (!links.some((item) => item.target === target && item.heading === heading && item.label === label)) links.push(link);
      return `**⟦${markdownText(label)}⟧**`;
    });
}

/** Draw a small, deliberately bounded subset of Mermaid without a browser or running note code. */
export function drawMermaid(source: string, expanded = false): string | undefined {
  const lines = source.split("\n").map((line) => line.trim()).filter((line) => line && !line.startsWith("%%"));
  if (!/^(?:flowchart|graph)\s+(?:LR|RL|TD|TB|BT)\s*;?$/i.test(lines.shift() ?? "") || lines.length > 400) return;
  const nodePattern = /^([\w-]+)(?:\["?([^\]\"]+)"?\])?$/;
  const edgePattern = /^(.+?)\s*-->\s*(?:\|([^|]+)\|\s*)?(.+)$/;
  const labels = new Map<string, string>();
  const edges: Array<{ from: string; to: string; label?: string }> = [];
  function node(value: string): string | undefined {
    const parsed = nodePattern.exec(value.trim());
    if (!parsed) return;
    const [, id, label] = parsed;
    if (!id) return;
    if (label || !labels.has(id)) labels.set(id, label ?? id);
    return id;
  }
  for (const line of lines) {
    const statement = line.replace(/;$/, "");
    const edge = edgePattern.exec(statement);
    if (!edge) {
      if (!node(statement)) return;
      continue;
    }
    const from = node(edge[1] ?? "");
    const to = node(edge[3] ?? "");
    if (!from || !to) return;
    edges.push({ from, to, label: edge[2] });
    if (edges.length > 250 || labels.size > 200) return;
  }
  if (!edges.length) return;
  const box = (id: string) => `⟦${labels.get(id) ?? id}⟧`;
  const used = new Set(edges.flatMap(({ from, to }) => [from, to]));
  const figure = [
    ...edges.map(({ from, to, label }) => `${box(from)} ──${label ? ` ${label.trim()} ──` : ""}▶ ${box(to)}`),
    ...[...labels.keys()].filter((id) => !used.has(id)).map(box),
  ];
  if (!expanded && figure.length > 12) {
    return [...figure.slice(0, 8), `… ${figure.length - 8} more rows · m expand · :source show Mermaid`].join("\n");
  }
  return figure.join("\n");
}

export function openingFrontmatterEnd(lines: string[]): number {
  if (lines[0]?.trim() !== "---") return -1;
  const end = lines.findIndex((line, index) => index > 0 && line.trim() === "---");
  if (end < 0) return -1;
  // Inspect the YAML syntax tree without expanding aliases or reserializing the source.
  const doc = parseDocument(lines.slice(1, end).join("\n"));
  return !doc.errors.length && (doc.contents === null || isMap(doc.contents)) ? end : -1;
}

export function presentNote(markdown: string, diagramMode: DiagramMode = "compact", source = markdown): NotePresentation {
  const links: WikiTarget[] = [];
  let hasDiagrams = false;
  function transform(input: string, output: boolean): string {
    const lines = input.split("\n");
    const rendered: string[] = [];
    // YAML may contain link examples, but isn't part of the note body.
    const frontmatterEnd = openingFrontmatterEnd(lines);
    for (let index = frontmatterEnd + 1; index < lines.length; index++) {
      const line = lines[index] ?? "";
      const fence = FENCE.exec(line);
      if (!fence) {
        rendered.push(/^(?: {4}|\t)/.test(line) ? line : wikiLine(line, links));
        continue;
      }
      const marker = fence[2] ?? "```";
      const closing = new RegExp(`^ {0,3}${marker[0]}{${marker.length},}\\s*$`);
      let end = index + 1;
      while (end < lines.length && !closing.test(lines[end] ?? "")) end++;
      if (end < lines.length && fence[3]?.trim().toLowerCase() === "mermaid") {
        if (output) hasDiagrams = true;
        const body = lines.slice(index + 1, end).join("\n");
        if (diagramMode === "source") rendered.push(...lines.slice(index, end + 1));
        else {
          const figure = drawMermaid(body, diagramMode === "expanded");
          if (figure) rendered.push("```text", figure, "```");
          else rendered.push("> **Unsupported Mermaid diagram** · `:source` to show Mermaid");
        }
      } else rendered.push(...lines.slice(index, end + 1));
      index = end;
    }
    return rendered.join("\n");
  }
  const display = transform(markdown, true);
  // Server-rendered CoMark may replace component Markdown; its authored wiki links still work.
  if (source !== markdown) transform(source, false);
  return { markdown: display, links, hasDiagrams };
}
