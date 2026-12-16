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
  })

  it("names the project and path of a hit from another project", () => {
    const text = renderBmToolResult("bm_search", {
      results: [
        {
          title: "a",
          content: "body",
          file_path: "notes/a.md",
          project: "research",
        },
      ],
      current_page: 1,
      has_more: false,
    })
    expect(text).toContain("notes/a.md — project research")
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
          percentage: 100,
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
          percentage: 100,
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

  it("falls back to json for tools without curated text", () => {
    const text = renderBmToolResult("bm_project_info", {
      note_type: "contact",
      suggested_schema: {},
    })
    expect(text).toContain('"note_type": "contact"')
  })
})
