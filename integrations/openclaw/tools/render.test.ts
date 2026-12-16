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

describe("note tools", () => {
  it("keeps the checksum with the body", () => {
    expect(
      renderBmToolResult("bm_read", { content: "body", checksum: "abc" }),
    ).toBe("body\n\nChecksum: abc")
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
  })

  it("falls back to json for tools without curated text", () => {
    const text = renderBmToolResult("bm_schema_infer", {
      note_type: "contact",
      suggested_schema: {},
    })
    expect(text).toContain('"note_type": "contact"')
  })
})
