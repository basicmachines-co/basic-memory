/**
 * The text an agent reads. A bounded page must say it is one, and a note
 * confirmation must carry the fields the skills quote.
 */

import { describe, expect, it } from "bun:test"
import { renderBmToolResult } from "./render.ts"

describe("bm_search", () => {
  it("reads current_page when it names the next page", () => {
    const text = renderBmToolResult("bm_search", {
      results: [{ title: "a", content: "body", score: 0.5 }],
      current_page: 2,
      has_more: true,
    })
    expect(text).toContain("pass page=3")
  })

  it("previews the matching lines of a lines search", () => {
    const text = renderBmToolResult("bm_search", {
      results: [
        {
          title: "a",
          file_path: "notes/a.md",
          match_count: 2,
          next_match_line: 25,
          windows: [
            {
              start_line: 12,
              end_line: 13,
              match_lines: [12],
              content: "the freeze window\nstated in the plan",
            },
          ],
        },
      ],
      current_page: 1,
      has_more: false,
    })
    expect(text).toContain("2 matching lines")
    expect(text).toContain("lines 12-13:")
    expect(text).toContain("stated in the plan")
    expect(text).toContain("more matches from line 25")
  })

  it("keeps the authored qualifier on an observation hit", () => {
    // Core's own row shape: it strips the qualifier out of `content` and keeps
    // it in `temporal` only, so two successive decisions from one note would
    // otherwise read alike.
    const text = renderBmToolResult("bm_search", {
      results: [
        {
          title: "Launch plan",
          type: "observation",
          category: "decision",
          score: 0.91,
          content: "Launch on Friday",
          file_path: "notes/a.md",
          temporal: [
            {
              kind: "effective",
              valid_during: {
                axis: "date",
                literal: "[2026-06-10,2026-07-27)",
                lower: "2026-06-10",
                upper: "2026-07-27",
                lower_inclusive: true,
                upper_inclusive: false,
                is_empty: false,
              },
              source_text: "@effective[2026-06-10,2026-07-27)",
            },
          ],
        },
        {
          title: "Launch plan",
          type: "observation",
          category: "decision",
          score: 0.88,
          content: "Launch on Thursday",
          file_path: "notes/a.md",
          temporal: [
            {
              kind: "effective",
              valid_during: {
                axis: "date",
                literal: "[2026-07-27,)",
                lower: "2026-07-27",
                upper: null,
                lower_inclusive: false,
                upper_inclusive: false,
                is_empty: false,
              },
              source_text: "@effective:2026-07-27",
            },
          ],
        },
      ],
      current_page: 1,
      has_more: false,
    })
    expect(text).toContain(
      "   @effective[2026-06-10,2026-07-27) Launch on Friday",
    )
    expect(text).toContain("   @effective:2026-07-27 Launch on Thursday")
    expect(text).toContain("2026-06-10")
    expect(text).toContain("2026-07-27")
  })

  it("keeps the date visible when the preview is truncated", () => {
    const text = renderBmToolResult("bm_search", {
      results: [
        {
          title: "a",
          type: "observation",
          category: "decision",
          score: 0.5,
          content: "x".repeat(600),
          matched_chunk: "y".repeat(600),
          file_path: "notes/a.md",
          temporal: [
            {
              kind: "effective",
              valid_during: {
                axis: "date",
                literal: "[2026-07-27,)",
                lower: "2026-07-27",
                upper: null,
                lower_inclusive: false,
                upper_inclusive: false,
                is_empty: false,
              },
              source_text: "@effective:2026-07-27",
            },
          ],
        },
      ],
      current_page: 1,
      has_more: false,
    })
    // The qualifier leads the body, so the cut 500 characters into the preview
    // text cannot take the date with it.
    expect(text).toContain(`\n   @effective:2026-07-27 ${"y".repeat(10)}`)
    expect(text).toContain("...")
  })

  it("keeps both the qualifier and the project-relative path on a merged hit", () => {
    // A merged multi-project search sends the qualifier and the prefixed path
    // on one row, so both hints have to survive the same render.
    const text = renderBmToolResult("bm_search", {
      results: [
        {
          title: "Canary",
          type: "observation",
          category: "decision",
          score: 0.91,
          content: "Launch on Thursday",
          file_path: "oc-check/scratch/Canary.md",
          project: "oc-check",
          project_external_id: "ext-2",
          temporal: [
            {
              kind: "effective",
              valid_during: {
                axis: "date",
                literal: "[2026-07-27,)",
                lower: "2026-07-27",
                upper: null,
                lower_inclusive: false,
                upper_inclusive: false,
                is_empty: false,
              },
              source_text: "@effective:2026-07-27",
            },
          ],
        },
      ],
      current_page: 1,
      page_size: 10,
      has_more: false,
    })
    expect(text).toContain("   @effective:2026-07-27 Launch on Thursday")
    expect(text).toContain("\n   scratch/Canary.md — project oc-check")
    expect(text).toContain(
      'Read it: bm_read(identifier="scratch/Canary.md", project="oc-check")',
    )
    // The emitted path carries the project prefix; printing it would send the
    // agent to a project-relative read of "oc-check/scratch/Canary.md".
    expect(text).not.toContain("oc-check/scratch/Canary.md")
  })

  it("leaves an unqualified note preview alone", () => {
    const text = renderBmToolResult("bm_search", {
      results: [
        {
          title: "a",
          type: "note",
          score: 0.5,
          content: "body",
          file_path: "notes/a.md",
          temporal: null,
        },
      ],
      current_page: 1,
      has_more: false,
    })
    expect(text).toContain("\n   body")
    expect(text).not.toContain("@")
  })

  it("names the project and path of a hit from another project", () => {
    const text = renderBmToolResult("bm_search", {
      results: [
        {
          title: "a",
          content: "body",
          // Core prefixes a merged hit's path once with the project's
          // permalink; the explicit project makes the read project-relative.
          file_path: "research/notes/a.md",
          project: "research",
        },
      ],
      current_page: 1,
      has_more: false,
    })
    expect(text).toContain("notes/a.md — project research")
    expect(text).toContain(
      'bm_read(identifier="notes/a.md", project="research")',
    )
    expect(text).not.toContain("research/notes/a.md")
  })

  it("keeps a single-project hit's path whole, even under a folder named like the project", () => {
    const text = renderBmToolResult("bm_search", {
      results: [
        { title: "a", content: "body", file_path: "research/notes/a.md" },
      ],
      current_page: 1,
      has_more: false,
    })
    expect(text).toContain("research/notes/a.md")
    expect(text).not.toContain("bm_read(identifier=")
  })

  it("counts a display name as one path segment", () => {
    const text = renderBmToolResult("bm_search", {
      results: [
        {
          title: "a",
          content: "body",
          file_path: "my-research/notes/a.md",
          project: "My Research",
        },
      ],
      current_page: 1,
      has_more: false,
    })
    expect(text).toContain(
      'bm_read(identifier="notes/a.md", project="My Research")',
    )
  })

  it("counts a workspace-qualified project as two path segments", () => {
    const text = renderBmToolResult("bm_search", {
      results: [
        {
          title: "a",
          content: "body",
          file_path: "team/docs/notes/a.md",
          project: "team/docs",
        },
      ],
      current_page: 1,
      has_more: false,
    })
    expect(text).toContain(
      'bm_read(identifier="notes/a.md", project="team/docs")',
    )
  })

  it("gives two projects with the same note name distinct reads", () => {
    const text = renderBmToolResult("bm_search", {
      results: [
        {
          title: "Canary",
          content: "one",
          file_path: "oc-check/scratch/Canary.md",
          project: "oc-check",
        },
        {
          title: "Canary",
          content: "two",
          file_path: "oc-other/scratch/Canary.md",
          project: "oc-other",
        },
      ],
      current_page: 1,
      has_more: false,
    })
    expect(text).toContain(
      'bm_read(identifier="scratch/Canary.md", project="oc-check")',
    )
    expect(text).toContain(
      'bm_read(identifier="scratch/Canary.md", project="oc-other")',
    )
  })

  it("never strips a path down to nothing", () => {
    const text = renderBmToolResult("bm_search", {
      results: [
        {
          title: "a",
          content: "body",
          file_path: "oc-check",
          project: "oc-check",
        },
      ],
      current_page: 1,
      has_more: false,
    })
    expect(text).toContain("oc-check — project oc-check")
    expect(text).not.toContain('bm_read(identifier="")')
  })

  it("carries the read hint for a lines hit from another project", () => {
    const text = renderBmToolResult("bm_search", {
      results: [
        {
          title: "a",
          file_path: "research/notes/a.md",
          project: "research",
          match_count: 1,
          windows: [
            { start_line: 3, end_line: 3, content: "the freeze window" },
          ],
        },
      ],
      current_page: 1,
      has_more: false,
    })
    expect(text).toContain("lines 3-3:")
    expect(text).toContain(
      'bm_read(identifier="notes/a.md", project="research")',
    )
  })

  it("says the page is empty when more pages follow", () => {
    const text = renderBmToolResult("bm_search", {
      results: [],
      current_page: 2,
      page_size: 1,
      has_more: true,
    })
    expect(text).toContain("No matches on this page (page 2).")
    expect(text).toContain("pass page=3")
    expect(text).not.toContain("No matching notes found")
  })

  it("reports a global miss only when the search is exhausted", () => {
    const text = renderBmToolResult("bm_search", {
      results: [],
      current_page: 1,
      page_size: 10,
      has_more: false,
    })
    expect(text).toContain("No matching notes found in the knowledge graph.")
    expect(text).not.toContain("on this page")
  })

  it("carries the server's query hint for an empty query", () => {
    const text = renderBmToolResult("bm_search", {
      results: [],
      current_page: 1,
      page_size: 10,
      has_more: false,
      query_hint: "Pass a query to search, or filters to list notes.",
    })
    expect(text).toContain("Pass a query to search, or filters to list notes.")
  })

  it("warns when semantic matches lag the notes", () => {
    const text = renderBmToolResult("bm_search", {
      results: [],
      current_page: 1,
      page_size: 10,
      has_more: false,
      semantic_index_current_as_of: "2026-06-10T00:00:00Z",
    })
    expect(text).toContain(
      "Semantic results current as of 2026-06-10T00:00:00Z",
    )
  })
})

describe("bm_list", () => {
  it("says how many entries exist beyond the page", () => {
    const text = renderBmToolResult("bm_list", {
      nodes: [{ name: "a.md", type: "file", file_path: "a.md" }],
      page: 1,
      page_size: 10,
      total: 30,
      has_more: true,
    })
    expect(text).toContain("Found 1 of 30 entries (page 1, 10 per page):")
    expect(text).toContain("pass page=2")
  })

  it("counts the whole set when it fits on the page", () => {
    const text = renderBmToolResult("bm_list", {
      nodes: [{ name: "a.md", type: "file", file_path: "a.md" }],
      page: 1,
      page_size: 10,
      total: 1,
      has_more: false,
    })
    expect(text).toContain("Found 1 entries (page 1, 10 per page):")
  })
})

describe("bm_find", () => {
  it("reports the next page of file hits", () => {
    const text = renderBmToolResult("bm_find", {
      results: [{ name: "a.md", file_path: "notes/a.md" }],
      page: 2,
      page_size: 5,
      total: 12,
      has_more: true,
    })
    expect(text).toContain("Found 1 of 12 files (page 2, 5 per page):")
    expect(text).toContain("pass page=3")
  })
})

describe("bm_observations", () => {
  it("hands back the cursor that reads the truncated page on", () => {
    const text = renderBmToolResult("bm_observations", {
      observations: [
        { category: "decision", content: "Ship it", file_path: "notes/a.md" },
      ],
      next_cursor: "cursor-42",
      truncated: true,
    })
    expect(text).toContain("- [decision] Ship it — notes/a.md")
    expect(text).toContain('pass cursor="cursor-42"')
  })

  it("says so when a truncated page carries no cursor", () => {
    const text = renderBmToolResult("bm_observations", {
      observations: [{ category: "decision", content: "Ship it" }],
      truncated: true,
    })
    expect(text).toContain("More observations are available.")
  })

  it("keeps the authored qualifier apart from the content it qualifies", () => {
    const text = renderBmToolResult("bm_observations", {
      observations: [
        {
          category: "decision",
          content: "Launch on Friday",
          file_path: "notes/a.md",
          created_at: "2026-06-12T09:30:00Z",
          inferred: false,
          entity_external_id: "ent-1",
          score: 0.9123,
          temporal: [
            {
              kind: "effective",
              valid_during: { start: "2026-06-10", end: "2026-07-27" },
              source_text: "@effective[2026-06-10,2026-07-27)",
            },
          ],
        },
        {
          category: "decision",
          content: "Launch on Thursday",
          file_path: "notes/a.md",
          temporal: [
            {
              kind: "effective",
              valid_during: { start: "2026-07-27", end: null },
              source_text: "@effective:2026-07-27",
            },
          ],
        },
      ],
      next_cursor: "cursor-42",
      truncated: true,
    })
    // The server strips the qualifier out of `content`, so a past decision and
    // the one that replaced it are only distinguishable by the qualifier, the
    // recorded time and the note they belong to.
    expect(text).toContain(
      "- [decision] (score 0.9123) @effective[2026-06-10,2026-07-27) Launch on Friday — notes/a.md — recorded 2026-06-12T09:30:00Z — entity_external_id=ent-1",
    )
    expect(text).toContain(
      "- [decision] @effective:2026-07-27 Launch on Thursday — notes/a.md",
    )
    expect(text).toContain('pass cursor="cursor-42"')
  })

  it("marks a recorded time the server inferred", () => {
    const text = renderBmToolResult("bm_observations", {
      observations: [
        {
          category: "decision",
          content: "Ship it",
          created_at: "2026-01-01T00:00:00Z",
          inferred: true,
        },
      ],
    })
    expect(text).toContain("recorded 2026-01-01T00:00:00Z (inferred)")
  })

  it("warns when semantic matches lag the notes", () => {
    const text = renderBmToolResult("bm_observations", {
      observations: [{ category: "decision", content: "Ship it" }],
      semantic_index_current_as_of: "2026-06-10T00:00:00Z",
    })
    expect(text).toContain(
      "Semantic results current as of 2026-06-10T00:00:00Z",
    )
  })
})

describe("bm_context", () => {
  it("addresses a compact primary result that has no body", () => {
    const text = renderBmToolResult("bm_context", {
      results: [
        {
          primary_result: {
            title: "a",
            permalink: "notes/a",
            file_path: "notes/a.md",
          },
          observations: [{ category: "decision", content: "Ship it" }],
          related_results: [],
        },
      ],
    })
    expect(text).toContain("## a")
    expect(text).toContain("notes/a.md")
    expect(text).toContain("notes/a")
    expect(text).not.toContain("undefined")
    // Without the body there is nothing to de-duplicate against, so every
    // observation is news and has to be listed.
    expect(text).toContain("### Observations\n- [decision] Ship it")
  })

  it("keeps the body when the payload carries one", () => {
    const text = renderBmToolResult("bm_context", {
      results: [
        {
          primary_result: {
            title: "a",
            permalink: "notes/a",
            file_path: "notes/a.md",
            content: "body",
          },
          observations: [],
          related_results: [],
        },
      ],
    })
    expect(text).toBe("## a\nbody")
  })

  it("names the next page of a paged context", () => {
    const text = renderBmToolResult("bm_context", {
      results: [
        {
          primary_result: {
            title: "a",
            permalink: "notes/a",
            file_path: "notes/a.md",
            content: "body",
          },
          observations: [],
          related_results: [],
        },
      ],
      page: 2,
      page_size: 10,
      has_more: true,
    })
    expect(text).toContain("More results are available: pass page=3")
    expect(text).not.toContain("undefined")
  })

  it("names the next page for a compact page too", () => {
    const text = renderBmToolResult("bm_context", {
      results: [
        {
          primary_result: {
            title: "a",
            permalink: "notes/a",
            file_path: "notes/a.md",
          },
          observations: [{ category: "decision", content: "Ship it" }],
          related_results: [],
        },
      ],
      page: 2,
      page_size: 10,
      has_more: true,
    })
    expect(text).toContain("More results are available: pass page=3")
    expect(text).toContain("## a")
    expect(text).toContain("notes/a.md")
    expect(text).toContain("### Observations\n- [decision] Ship it")
  })

  it("leaves the last page without a hint", () => {
    const text = renderBmToolResult("bm_context", {
      results: [
        {
          primary_result: {
            title: "a",
            permalink: "notes/a",
            file_path: "notes/a.md",
            content: "body",
          },
          observations: [],
          related_results: [],
        },
      ],
      page: 3,
      page_size: 10,
      has_more: false,
    })
    expect(text).not.toContain("More results are available")
    expect(text).not.toContain("pass page=")
  })

  it("prints the primary note's authored summary above its body", () => {
    const text = renderBmToolResult("bm_context", {
      results: [
        {
          primary_result: {
            title: "a",
            permalink: "notes/a",
            file_path: "notes/a.md",
            content: "body",
            summary: "Launch moved to Friday",
          },
          observations: [],
          related_results: [],
        },
      ],
    })
    expect(text).toBe("## a\nSummary: Launch moved to Friday\nbody")
  })

  it("prints the summary of a compact result too", () => {
    const text = renderBmToolResult("bm_context", {
      results: [
        {
          primary_result: {
            title: "a",
            permalink: "notes/a",
            file_path: "notes/a.md",
            summary: "Launch moved to Friday",
          },
          observations: [],
          related_results: [],
        },
      ],
    })
    expect(text).toContain("## a")
    expect(text).toContain("notes/a.md")
    expect(text).toContain("Summary: Launch moved to Friday")
    expect(text).not.toContain("undefined")
  })

  it("appends a related note's summary", () => {
    const text = renderBmToolResult("bm_context", {
      results: [
        {
          primary_result: {
            title: "a",
            permalink: "notes/a",
            file_path: "notes/a.md",
            content: "body",
          },
          observations: [],
          related_results: [
            {
              type: "entity",
              title: "b",
              permalink: "notes/b",
              file_path: "notes/b.md",
              summary: "Neighbour gist",
            },
          ],
        },
      ],
    })
    expect(text).toContain("— summary: Neighbour gist")
  })
})

describe("bm_project_list", () => {
  it("names the workspace a project belongs to", () => {
    const text = renderBmToolResult("bm_project_list", {
      projects: [
        {
          name: "p",
          path: "/p",
          workspace_name: "my-org",
          workspace_slug: "my-org",
          workspace_type: "team",
        },
      ],
    })
    expect(text).toContain("Workspace: my-org [team]")
  })

  it("shows a slug that differs from its display name", () => {
    const text = renderBmToolResult("bm_project_list", {
      projects: [
        {
          name: "p",
          path: "/p",
          workspace_name: "My Org",
          workspace_slug: "my-org",
        },
      ],
    })
    expect(text).toContain("Workspace: My Org (my-org)")
  })

  it("leaves the workspace line out for a local project", () => {
    const text = renderBmToolResult("bm_project_list", {
      projects: [{ name: "p", path: "/p" }],
    })
    expect(text).not.toContain("Workspace:")
  })
})

describe("note tools", () => {
  it("keeps the checksum with the body", () => {
    expect(
      renderBmToolResult("bm_read", { content: "body", checksum: "abc" }),
    ).toBe("body\n\nChecksum: abc")
  })

  it("names the lines of a sliced read and where it continues", () => {
    const text = renderBmToolResult("bm_read", {
      content: "line one\nline two",
      checksum: "abc",
      start_line: 1,
      end_line: 2,
      total_lines: 9,
      has_more: true,
      next_start_line: 3,
      next_end_line: 4,
    })
    expect(text).toContain("Lines 1-2 of 9 (document, including frontmatter)")
    expect(text).toContain("line one\nline two")
    expect(text).toContain("Checksum: abc")
    expect(text).toContain("More: read on with start_line=3 (to 4).")
  })

  it("names the line a token-budgeted read continues from", () => {
    // A max_tokens cut carries has_more as well; only continue_line names the
    // line the server actually stopped at, so it wins over the paging range.
    const text = renderBmToolResult("bm_read", {
      content: "cut body",
      start_line: 1,
      end_line: 40,
      total_lines: 212,
      has_more: true,
      next_start_line: 41,
      next_end_line: 80,
      truncated: true,
      continue_line: 38,
    })
    expect(text).toContain("Lines 1-40 of 212")
    expect(text).toContain("Continue with start_line=38.")
    expect(text).not.toContain("start_line=41")
  })

  it("renders a named section", () => {
    const text = renderBmToolResult("bm_read", {
      content: "section body",
      section: "Decisions",
    })
    expect(text).toContain("Section: Decisions")
  })

  it("renders the fields of a metadata-only read", () => {
    const text = renderBmToolResult("bm_read", {
      content: null,
      title: "a",
      permalink: "notes/a",
      file_path: "notes/a.md",
      checksum: "abc",
      updated_at: "2026-01-01T00:00:00Z",
    })
    expect(text).toContain("title: a")
    expect(text).toContain("permalink: notes/a")
    expect(text).toContain("file_path: notes/a.md")
    expect(text).toContain("checksum: abc")
    expect(text).toContain("updated_at: 2026-01-01T00:00:00Z")
  })

  it("renders every checklist item, marker and count", () => {
    const text = renderBmToolResult("bm_read", {
      title: "Release Checklist",
      file_path: "plans/Release Checklist.md",
      permalink: "demo/plans/release-checklist",
      checksum: "aa0a12e4",
      section: null,
      total: 3,
      completed: 1,
      checklist_items: [
        {
          line: 4,
          depth: 1,
          checked: false,
          marker: " ",
          text: "Write docs",
          headings: ["Launch"],
        },
        {
          line: 5,
          depth: 2,
          checked: true,
          marker: "x",
          text: "Publish",
          headings: ["Launch"],
        },
        {
          line: 9,
          depth: 1,
          checked: false,
          marker: "-",
          text: "Deferred",
          headings: [],
        },
      ],
    })
    expect(text).toContain("Release Checklist")
    expect(text).toContain(
      "plans/Release Checklist.md — demo/plans/release-checklist",
    )
    expect(text).toContain("Checklists: 3 total, 1 completed")
    expect(text).toContain("### Launch\n- [ ] Write docs  (line 4)")
    expect(text).toContain("  - [x] Publish  (line 5)")
    expect(text).toContain("### (no heading)\n- [-] Deferred  (line 9)")
    expect(text).toContain("Checksum: aa0a12e4")
    // A checklist payload has no body, so the metadata fallback must not run.
    expect(text).not.toContain("file_path: ")
    expect(text).not.toContain("undefined")
  })

  it("still counts an empty checklist", () => {
    const text = renderBmToolResult("bm_read", {
      title: "Empty",
      file_path: "plans/empty.md",
      checksum: "abc",
      section: null,
      total: 0,
      completed: 0,
      checklist_items: [],
    })
    expect(text).toContain("Checklists: 0 total, 0 completed")
    expect(text).toContain("(no checklist items)")
  })

  it("names the section a checklist read was scoped to", () => {
    const text = renderBmToolResult("bm_read", {
      title: "Release Checklist",
      file_path: "plans/Release Checklist.md",
      checksum: "abc",
      section: "Launch steps",
      total: 1,
      completed: 0,
      checklist_items: [
        {
          line: 4,
          depth: 1,
          checked: false,
          marker: " ",
          text: "Write docs",
          headings: ["Launch steps"],
        },
      ],
    })
    expect(text).toContain("Section: Launch steps")
  })

  it("renders both of bm_move's outcomes", () => {
    expect(
      renderBmToolResult("bm_move", {
        action: "moved",
        path: "notes",
        destination: "archive/notes/",
        total_files: 2,
      }),
    ).toBe("Moved: notes → archive/notes/ (2 files)")

    expect(
      renderBmToolResult("bm_move", {
        action: "moved",
        title: "a",
        previous_file_path: "notes/a.md",
        file_path: "archive/a.md",
      }),
    ).toBe("Moved: notes/a.md → archive/a.md")
  })

  it("names the note bm_delete removed", () => {
    expect(
      renderBmToolResult("bm_delete", { title: "a", file_path: "notes/a.md" }),
    ).toBe("Deleted: a (notes/a.md)")
  })

  it("passes a text-format result through unchanged", () => {
    expect(renderBmToolResult("bm_read", "plain body")).toBe("plain body")
    expect(
      renderBmToolResult("bm_read", "[image image/png, 4 base64 chars]"),
    ).toBe("[image image/png, 4 base64 chars]")
  })

  it("renders the schema reports instead of raw json", () => {
    const inferred = renderBmToolResult("bm_schema_infer", {
      note_type: "contact",
      notes_analyzed: 2,
      suggested_required: ["name"],
      suggested_optional: ["fax"],
      suggested_schema: { name: "string" },
      field_frequencies: [
        {
          name: "name",
          source: "observation",
          count: 2,
          total: 2,
          percentage: 1,
        },
      ],
      excluded: ["fax"],
    })
    expect(inferred).toContain("**Type:** contact")
    expect(inferred).toContain("**Notes analyzed:** 2")
    expect(inferred).toContain("**Suggested required:** name")
    expect(inferred).toContain("**Suggested optional:** fax")
    expect(inferred).toContain("  - name [observation], 2/2 (100%)")
    expect(inferred).toContain("**Excluded (below threshold):** fax")
    expect(inferred).not.toContain('"note_type"')

    const drift = renderBmToolResult("bm_schema_diff", {
      note_type: "contact",
      schema_found: true,
      notes_compared: 2,
      new_fields: [
        {
          name: "fax",
          source: "observation",
          count: 2,
          total: 2,
          percentage: 1,
        },
      ],
      dropped_fields: [],
      cardinality_changes: ["name may repeat"],
    })
    expect(drift).toContain("**Type:** contact")
    expect(drift).toContain("**Schema found:** yes")
    expect(drift).toContain("**Notes compared:** 2")
    expect(drift).toContain("  - fax [observation], 2/2 (100%)")
    expect(drift).toContain("  - name may repeat")

    // A refusal stays the server's own message.
    expect(
      renderBmToolResult("bm_schema_infer", {
        error: "no schema for that type",
      }),
    ).toBe("no schema for that type")
  })

  it("scales the server's 0..1 field ratio to a percentage", () => {
    // Core sends count / total as a 0..1 ratio (picoschema/inference.py), so a
    // half-present field used to render as "1%" and a universal one as "1%".
    const inferred = renderBmToolResult("bm_schema_infer", {
      note_type: "contact",
      notes_analyzed: 5,
      field_frequencies: [
        {
          name: "name",
          source: "observation",
          count: 5,
          total: 5,
          percentage: 1,
        },
        {
          name: "owner",
          source: "observation",
          count: 4,
          total: 5,
          percentage: 0.8,
        },
        {
          name: "fax",
          source: "observation",
          count: 0,
          total: 5,
          percentage: 0,
        },
      ],
    })
    expect(inferred).toContain("  - name [observation], 5/5 (100%)")
    expect(inferred).toContain("  - owner [observation], 4/5 (80%)")
    expect(inferred).toContain("  - fax [observation], 0/5 (0%)")

    const drift = renderBmToolResult("bm_schema_diff", {
      note_type: "contact",
      schema_found: true,
      notes_compared: 5,
      new_fields: [
        {
          name: "owner",
          source: "observation",
          count: 4,
          total: 5,
          percentage: 0.8,
        },
      ],
      dropped_fields: [
        {
          name: "fax",
          source: "observation",
          count: 0,
          total: 5,
          percentage: 0,
        },
      ],
      cardinality_changes: [],
    })
    expect(drift).toContain("  - owner [observation], 4/5 (80%)")
    expect(drift).toContain("  - fax [observation], 0/5 (0%)")

    const half = renderBmToolResult("bm_schema_infer", {
      note_type: "contact",
      field_frequencies: [
        {
          name: "name",
          source: "observation",
          count: 1,
          total: 2,
          percentage: 0.5,
        },
      ],
    })
    expect(half).toContain("  - name [observation], 1/2 (50%)")
    expect(half).not.toContain("(1%)")
  })

  it("falls back to json for tools without curated text", () => {
    const text = renderBmToolResult("bm_project_info", {
      note_type: "contact",
      suggested_schema: {},
    })
    expect(text).toContain('"note_type": "contact"')
  })
})
