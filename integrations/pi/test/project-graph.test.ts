import assert from "node:assert/strict";
import { test } from "node:test";

import { graphFrame, layoutGraph, type GraphState, type ProjectGraph } from "../extensions/project-graph.ts";

const graph: ProjectGraph = {
  nodes: [
    { id: "one", title: "Roadmap", path: "roadmap.md" },
    { id: "two", title: "Scope", path: "scope.md" },
    { id: "three", title: "An isolated note", path: "isolated.md" },
  ],
  edges: [{ from: "one", to: "two", relation: "depends_on" }],
};
const state: GraphState = { selected: "one", zoom: 1, local: false, inspector: true };

function glyphCount(frame: string[], glyph: string): number {
  return frame.join("\n").split(glyph).length - 1;
}

test("lays out every node deterministically, including isolated notes", () => {
  const points = layoutGraph(graph);
  assert.deepEqual(points, layoutGraph({ nodes: [...graph.nodes].reverse(), edges: graph.edges }));
  assert.deepEqual([...points.keys()].sort(), ["one", "three", "two"]);
  assert.equal(new Set([...points.values()].map(({ x, y }) => `${x},${y}`)).size, 3);
});

test("renders a Braille edge and keeps isolated notes out of the one-hop view only", () => {
  const points = layoutGraph(graph);
  const whole = graphFrame(graph, points, state, 70, 20);
  assert.equal(whole.length, 20);
  assert.equal(glyphCount(whole, "◆"), 1);
  assert.equal(glyphCount(whole, "●"), 2);
  assert.match(whole.join("\n"), /[\u2801-\u28ff]/);
  const local = graphFrame(graph, points, { ...state, local: true }, 70, 20);
  assert.equal(glyphCount(local, "●"), 1);
  assert.match(local.join("\n"), /Roadmap/);
});

test("clips edges before rasterizing when the viewport pans away", () => {
  const points = layoutGraph(graph);
  const frame = graphFrame(graph, points, { ...state, center: { x: -100_000, y: 100_000 }, zoom: 35 }, 20, 8);
  assert.equal(frame.length, 8);
  assert.equal(frame.join("").trim(), "");
});
