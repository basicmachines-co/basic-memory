import { matchesKey, truncateToWidth, visibleWidth } from "@earendil-works/pi-tui";
import type { ExtensionContext } from "@earendil-works/pi-coding-agent";

export interface GraphNode {
  id: string;
  title: string;
  path: string;
}

export interface GraphEdge {
  from: string;
  to: string;
  relation: string;
}

export interface ProjectGraph {
  nodes: GraphNode[];
  edges: GraphEdge[];
}

interface Point { x: number; y: number }
export interface GraphState {
  selected?: string;
  center?: Point;
  zoom: number;
  local: boolean;
  inspector: boolean;
}

/** Pack connected components, then relax their layouts with bounded work. */
export function layoutGraph(graph: ProjectGraph): Map<string, Point> {
  const neighbors = new Map(graph.nodes.map(({ id }) => [id, new Set<string>()]));
  for (const { from, to } of graph.edges) {
    if (from === to || !neighbors.has(from) || !neighbors.has(to)) continue;
    neighbors.get(from)?.add(to);
    neighbors.get(to)?.add(from);
  }
  const groups: string[][] = [];
  const unseen = new Set([...neighbors.keys()].sort());
  for (const id of unseen) {
    const group = [id];
    unseen.delete(id);
    for (const node of group) {
      for (const neighbor of [...(neighbors.get(node) ?? [])].sort()) {
        if (unseen.delete(neighbor)) group.push(neighbor);
      }
    }
    groups.push(group);
  }
  groups.sort((a, b) => b.length - a.length);
  const area = groups.reduce((total, group) => total + (Math.ceil(Math.sqrt(group.length)) * 9 + 6) ** 2, 0);
  const rowWidth = Math.max(35, Math.sqrt(area) * 1.3);
  const points = new Map<string, Point>();
  let left = 0, top = 0, rowHeight = 0;
  for (const group of groups) {
    const size = Math.ceil(Math.sqrt(group.length)) * 9 + 6;
    if (left > 0 && left + size > rowWidth) { left = 0; top += rowHeight; rowHeight = 0; }
    const center = { x: left + size / 2, y: top + size / 2 };
    const spread = group.length === 1 ? 0 : size * 0.42;
    const local = new Map(group.map((id, index) => {
      const angle = index * Math.PI * (3 - Math.sqrt(5));
      const radius = Math.sqrt((index + 1) / group.length) * spread;
      return [id, { x: Math.cos(angle) * radius, y: Math.sin(angle) * radius }];
    }));
    // For large components keep the stable radial seed rather than doing quadratic relaxation.
    if (group.length > 1 && group.length <= 100) {
      for (let step = 0; step < 32; step++) {
        const force = new Map<string, Point>();
        for (const [id, point] of local) {
          let dx = -point.x * 0.06, dy = -point.y * 0.06;
          for (const [other, neighbor] of local) {
            if (other === id) continue;
            const x = neighbor.x - point.x, y = neighbor.y - point.y;
            const distance = Math.max(1, Math.hypot(x, y));
            const attraction = neighbors.get(id)?.has(other) ? (distance - 8) * 0.12 : 0;
            const scale = attraction / distance - 18 / distance ** 3;
            dx += x * scale;
            dy += y * scale;
          }
          force.set(id, { x: dx, y: dy });
        }
        for (const [id, point] of local) {
          const delta = force.get(id)!;
          point.x = Math.max(-spread, Math.min(spread, point.x + Math.max(-2, Math.min(2, delta.x))));
          point.y = Math.max(-spread, Math.min(spread, point.y + Math.max(-2, Math.min(2, delta.y))));
        }
      }
    }
    for (const [id, point] of local) points.set(id, { x: center.x + point.x, y: center.y + point.y });
    left += size;
    rowHeight = Math.max(rowHeight, size);
  }
  return points;
}

function clean(text: string): string {
  return text.replace(/[\x00-\x1f\x7f-\x9f]/g, " ");
}

type Tone = "dim" | "text" | "accent";

export function graphFrame(
  graph: ProjectGraph, points: Map<string, Point>, state: GraphState, width: number, height: number,
  paint: (tone: Tone, value: string) => string = (_tone, value) => value,
): string[] {
  const selectedEdges = graph.edges.filter((edge) => edge.from === state.selected || edge.to === state.selected);
  const neighbors = new Set(selectedEdges.flatMap(({ from, to }) => [from, to]));
  if (state.selected) neighbors.add(state.selected);
  const nodes = graph.nodes.filter(({ id }) => !state.local || neighbors.has(id));
  const visible = new Set(nodes.map(({ id }) => id));
  let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
  for (const { id } of nodes) {
    const point = points.get(id);
    if (!point) continue;
    minX = Math.min(minX, point.x); maxX = Math.max(maxX, point.x);
    minY = Math.min(minY, point.y); maxY = Math.max(maxY, point.y);
  }
  if (!nodes.length || minX === Infinity) return ["No nodes to display."];
  const center = state.center ?? { x: (minX + maxX) / 2, y: (minY + maxY) / 2 };
  const scale = Math.min(Math.max(1, width - 10) / Math.max(8, maxX - minX), Math.max(1, height - 4) * 2 / Math.max(8, maxY - minY)) * state.zoom;
  const plot = (p: Point): Point => ({ x: (p.x - center.x) * scale + width / 2, y: (p.y - center.y) * scale / 2 + height / 2 });
  const area = width * height;
  const braille = new Uint8Array(area), accent = new Uint8Array(area);
  const bits = [[1, 2, 4, 64], [8, 16, 32, 128]];
  function line(from: Point, to: Point, emphasized: boolean) {
    const ax = from.x * 2, ay = from.y * 4, dx = (to.x - from.x) * 2, dy = (to.y - from.y) * 4;
    let start = 0, end = 1;
    // Clip before rasterizing so zooming off screen never expands the drawing work.
    for (const [base, delta, max] of [[ax, dx, width * 2 - 1], [ay, dy, height * 4 - 1]]) {
      if (delta === 0) { if (base! < 0 || base! > max!) return; continue; }
      const lo = -base! / delta!, hi = (max! - base!) / delta!;
      start = Math.max(start, Math.min(lo, hi)); end = Math.min(end, Math.max(lo, hi));
      if (end < start) return;
    }
    const steps = Math.max(1, Math.ceil((end - start) * Math.max(Math.abs(dx), Math.abs(dy))));
    for (let i = 0; i <= steps; i++) {
      const t = start + (end - start) * i / steps;
      const x = Math.round(ax + dx * t), y = Math.round(ay + dy * t);
      const index = Math.floor(y / 4) * width + Math.floor(x / 2);
      braille[index] = (braille[index] ?? 0) | (bits[x % 2]?.[y % 4] ?? 0);
      if (emphasized) accent[index] = 1;
    }
  }
  let drawn = 0;
  const dimBudget = area * 3;
  for (const edge of graph.edges) {
    if (!visible.has(edge.from) || !visible.has(edge.to)) continue;
    const highlighted = edge.from === state.selected || edge.to === state.selected;
    if (!highlighted && drawn++ >= dimBudget) continue;
    const from = points.get(edge.from), to = points.get(edge.to);
    if (from && to) line(plot(from), plot(to), highlighted);
  }
  const glyphs = Array.from({ length: area }, (_, index) => braille[index] ? String.fromCharCode(0x2800 + braille[index]!) : " ");
  const tones: Tone[] = Array.from({ length: area }, (_, index) => accent[index] ? "accent" : "dim");
  for (const { id } of nodes) {
    const p = points.get(id);
    if (!p) continue;
    const { x: col, y: row } = plot(p);
    const x = Math.round(col), y = Math.round(row);
    if (x < 0 || x >= width || y < 0 || y >= height) continue;
    const index = y * width + x;
    if (glyphs[index] === "◆") continue;
    glyphs[index] = id === state.selected ? "◆" : "●";
    tones[index] = neighbors.has(id) ? "accent" : "text";
  }
  const selected = nodes.find(({ id }) => id === state.selected);
  const position = selected && points.get(selected.id);
  if (selected && position) {
    const p = plot(position), x = Math.round(p.x), y = Math.round(p.y);
    if (x >= 0 && x < width && y >= 0 && y < height) {
      const name = truncateToWidth(clean(selected.title), Math.max(0, width - 2));
      const nameWidth = visibleWidth(name);
      const labelStart = x + 2 + nameWidth <= width ? x + 2 : Math.max(0, x - nameWidth - 1);
      const index = y * width + labelStart;
      if (nameWidth && (labelStart > x || labelStart + nameWidth < x)) {
        glyphs[index] = name;
        tones[index] = "accent";
        for (let i = 1; i < nameWidth; i++) glyphs[index + i] = "";
      }
    }
  }
  const lines = Array.from({ length: height }, (_, row) => {
    let text = "", run = "", tone: Tone = "dim";
    for (let x = 0; x < width; x++) {
      const index = row * width + x;
      if (tones[index] !== tone) { text += paint(tone, run); run = ""; tone = tones[index] ?? "dim"; }
      run += glyphs[index] ?? "";
    }
    return text + paint(tone, run);
  });
  if (drawn > dimBudget) lines[height - 1] = truncateToWidth("Some dim edges hidden at this zoom.", width);
  return lines;
}

export async function projectGraphView(
  ctx: ExtensionContext, title: string, graph: ProjectGraph, points: Map<string, Point>, state: GraphState,
): Promise<GraphNode | undefined> {
  const byId = new Map(graph.nodes.map((node) => [node.id, node]));
  const sorted = [...graph.nodes].sort((a, b) => a.title.localeCompare(b.title) || a.id.localeCompare(b.id));
  while (true) {
    const action = await ctx.ui.custom<"search" | "open" | "back">((tui, theme, _keys, done) => ({
      render(width) {
        const rows = Math.max(3, tui.terminal.rows - 2);
        const selected = state.selected && byId.get(state.selected);
        const connected = selected ? graph.edges.filter(({ from, to }) => from === selected.id || to === selected.id) : [];
        const side = state.inspector && width >= 78 ? 34 : 0;
        const graphWidth = Math.max(1, width - side);
        const inspector = selected ? [
          clean(selected.title), clean(selected.path), "", "Outgoing",
          ...connected.filter(({ from }) => from === selected.id).map(({ to, relation }) => `→ ${clean(relation)} · ${clean(byId.get(to)?.title ?? to)}`),
          "", "Incoming",
          ...connected.filter(({ to }) => to === selected.id).map(({ from, relation }) => `← ${clean(relation)} · ${clean(byId.get(from)?.title ?? from)}`),
        ] : ["Select a node with / or Tab."];
        const graphRows = rows - (state.inspector && !side ? 3 : 2);
        const canvas = graphFrame(graph, points, state, graphWidth, Math.max(1, graphRows), (tone, text) => text ? theme.fg(tone, text) : "");
        return [
          truncateToWidth(theme.fg("accent", ` ${clean(title)} · ${state.local ? "Neighborhood" : "Project graph"} · ${graph.nodes.length} nodes · ${graph.edges.length} edges`), width),
          ...canvas.map((line, index) => side ? `${line}${" ".repeat(Math.max(0, graphWidth - visibleWidth(line)))}│${truncateToWidth(inspector[index] ?? "", side - 1)}` : line),
          ...(state.inspector && !side ? [truncateToWidth(selected ? `${clean(selected.title)} · ${connected.length} relations` : inspector[0]!, width)] : []),
          truncateToWidth(theme.bg("selectedBg", " hjkl Pan · +/- Zoom · f Fit · / Find · Tab Node · Enter Open · i Inspector · g Local · h/← Pan · Esc Back"), width),
        ];
      },
      invalidate() {},
      handleInput(data) {
        if (matchesKey(data, "escape") || matchesKey(data, "q")) return done("back");
        if (matchesKey(data, "/")) return done("search");
        if (matchesKey(data, "enter") && state.selected) return done("open");
        if (matchesKey(data, "i")) state.inspector = !state.inspector;
        else if (matchesKey(data, "g") && state.selected) { state.local = !state.local; state.center = undefined; state.zoom = 1; }
        else if (matchesKey(data, "f")) { state.center = undefined; state.zoom = 1; }
        else if (matchesKey(data, "+") || matchesKey(data, "=")) {
          state.center ??= state.selected ? points.get(state.selected) : undefined;
          state.zoom = Math.min(35, state.zoom * 1.25);
        } else if (matchesKey(data, "-")) state.zoom = Math.max(0.2, state.zoom / 1.25);
        else if (matchesKey(data, "tab") || matchesKey(data, "shift+tab")) {
          const candidates = state.local ? sorted.filter(({ id }) => id === state.selected
            || graph.edges.some(({ from, to }) => (from === state.selected && to === id) || (to === state.selected && from === id))) : sorted;
          const index = candidates.findIndex(({ id }) => id === state.selected);
          const next = index < 0 ? 0 : (index + candidates.length + (matchesKey(data, "tab") ? 1 : -1)) % candidates.length;
          state.selected = candidates[next]?.id;
          if (state.zoom > 1) state.center = state.selected ? points.get(state.selected) : undefined;
        } else {
          const dx = matchesKey(data, "h") || matchesKey(data, "left") ? -1 : matchesKey(data, "l") || matchesKey(data, "right") ? 1 : 0;
          const dy = matchesKey(data, "k") || matchesKey(data, "up") ? -1 : matchesKey(data, "j") || matchesKey(data, "down") ? 1 : 0;
          if (!dx && !dy) return;
          const center = state.center ?? (state.selected ? points.get(state.selected) : undefined) ?? graphCenter(points);
          state.center = { x: center.x + dx * 12 / state.zoom, y: center.y + dy * 12 / state.zoom };
        }
        tui.requestRender();
      },
    }), { overlay: true, overlayOptions: { width: "100%", maxHeight: "100%", margin: 1 } });
    if (action === "back") return;
    if (action === "open" && state.selected) return byId.get(state.selected);
    if (action === "search") {
      const query = await ctx.ui.input("Find a graph node by title or path");
      if (query === undefined) continue;
      const term = query.trim().toLowerCase();
      const matches = sorted.filter(({ title, path }) => title.toLowerCase().includes(term) || path.toLowerCase().includes(term));
      if (!matches.length) { ctx.ui.notify("No matching graph nodes.", "info"); continue; }
      const choices = matches.map(({ title, path }, index) => `${index + 1}. ${clean(title)} — ${clean(path)}`);
      const choice = await ctx.ui.select("Select a graph node", choices);
      const node = choice === undefined ? undefined : matches[choices.indexOf(choice)];
      if (!node) continue;
      state.selected = node.id;
      state.center = points.get(node.id);
      state.zoom = Math.max(1.5, state.zoom);
    }
  }
}

function graphCenter(points: ReadonlyMap<string, Point>): Point {
  let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
  for (const { x, y } of points.values()) {
    minX = Math.min(minX, x); minY = Math.min(minY, y);
    maxX = Math.max(maxX, x); maxY = Math.max(maxY, y);
  }
  return points.size ? { x: (minX + maxX) / 2, y: (minY + maxY) / 2 } : { x: 0, y: 0 };
}
