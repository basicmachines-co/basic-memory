import assert from "node:assert/strict";
import { test } from "node:test";

import { parseNote, parseNoteContext } from "../extensions/bm-mcp.ts";
import { frontmatterView, graphRelations, inspectNote, observationsView } from "../extensions/note-inspector.ts";
import type { ProjectGraph } from "../extensions/project-graph.ts";

const note = parseNote({ title: "Roadmap", frontmatter: { title: "Roadmap" }, file_path: "roadmap.md", content: "---\r\ntitle: Roadmap\r\n# Keep this comment\r\n---\r\n\r\n# Roadmap\r\n" });
const graph: ProjectGraph = {
  nodes: [
    { id: "roadmap", title: "Roadmap", path: "roadmap.md" },
    { id: "plan", title: "Plan", path: "plan.md" },
    { id: "release", title: "Release", path: "release.md" },
  ],
  edges: [
    { from: "plan", to: "roadmap", relation: "informs" },
    { from: "roadmap", to: "release", relation: "depends_on" },
  ],
};

const payload = {
  results: [{
    primary_result: { type: "entity", file_path: "roadmap.md", external_id: "roadmap" },
    observations: [{ category: "decision", content: "Ship the graph." }, { category: "fact", content: "An isolated note still appears." }],
    related_results: [
      { type: "relation", from_entity_external_id: "plan", to_entity_external_id: "roadmap", from_entity: "Plan", file_path: "plan.md", relation_type: "informs" },
      { type: "relation", from_entity_external_id: "roadmap", to_entity_external_id: "release", to_entity: "Release", relation_type: "depends_on" },
      { type: "relation", from_entity_external_id: "roadmap", to_name: "Missing", relation_type: "relates_to" },
      { type: "entity", external_id: "release", file_path: "release.md" },
    ],
  }],
};

test("frontmatter view preserves authored YAML and excludes the Markdown body", () => {
  assert.equal(frontmatterView(note), "```yaml\ntitle: Roadmap\n# Keep this comment\n```");
  assert.equal(frontmatterView(parseNote({ file_path: note.path, content: "# No frontmatter" })), "This note has no YAML frontmatter.");
});

test("context groups observations, preserves relation direction and names the old-server time limit", () => {
  const context = parseNoteContext(payload, note, false, 100);
  assert.match(observationsView(context.observations, context.notice), /364 days[\s\S]*## decision[\s\S]*Ship the graph/);
  assert.deepEqual(context.relations, [
    { direction: "incoming", label: "informs", title: "Plan", target: "plan.md" },
    { direction: "outgoing", label: "depends_on", title: "Release", target: "release.md" },
    { direction: "outgoing", label: "relates_to", title: "Missing", target: undefined },
  ]);
  assert.match(parseNoteContext(payload, note, true, 4).notice ?? "", /limit of 4/);
});

test("recognizes an exact permalink when context qualifies the note's file path", () => {
  const first = payload.results[0]!;
  const qualified = {
    results: [{ ...first, primary_result: { ...first.primary_result, file_path: "main/roadmap.md", permalink: "main/roadmap" } }],
  };
  assert.equal(parseNoteContext(qualified, { ...note, permalink: "main/roadmap" }, true, 100).observations.length, 2);
  assert.throws(() => parseNoteContext(qualified, { ...note, permalink: "main/unrelated" }, true, 100), /did not return indexed context/);
});

test("loads indexed data on demand and follows a relation from the exact graph", async () => {
  const actions = ["Frontmatter", "Observations", "Relations", "Incoming (1)", "1. informs · Plan"];
  const previews: string[] = [];
  let contextReads = 0, graphReads = 0;
  const path = await inspectNote({
    select: async (_title, items) => {
      const choice = actions.shift();
      assert.ok(choice && items.includes(choice));
      return choice;
    },
    preview: async (_title, markdown) => { previews.push(markdown); },
    notify: (message) => assert.fail(message),
  }, note, {
    context: async () => { contextReads++; return parseNoteContext(payload, note, false, 100); },
    graph: async () => { graphReads++; return graph; },
  });
  assert.equal(path, "plan.md");
  assert.equal(contextReads, 1);
  assert.equal(graphReads, 1);
  assert.match(previews[0] ?? "", /# Keep this comment/);
  assert.match(previews[1] ?? "", /## decision/);
  assert.equal(graphRelations(graph, "unknown.md"), undefined);
});

test("the inspector does not treat prose between rules as YAML", () => {
  assert.equal(frontmatterView(parseNote({ file_path: note.path, frontmatter: null, content: "---\nKeep this paragraph.\n---\nTail" })), "This note has no YAML frontmatter.");
});
