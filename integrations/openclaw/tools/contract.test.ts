/**
 * The committed contract is the plugin's whole tool surface, so these tests
 * hold it to Core's own definitions: the allowlist, the core tool names the 1.0
 * server retired, and the man pages Core generates from the live registry.
 */

import { describe, expect, it } from "bun:test"
import { existsSync, readFileSync } from "node:fs"
import { dirname, resolve } from "node:path"
import { BM_TOOL_ALLOWLIST } from "../scripts/fetch-contract.ts"
import { BM_TOOL_CONTRACT, type BmToolSpec } from "./contract.generated.ts"

const PACKAGE_DIR = resolve(dirname(import.meta.path), "..")
const REPO_DIR = resolve(PACKAGE_DIR, "..", "..")
const MAN_DIR = resolve(REPO_DIR, "src", "basic_memory", "man", "man3")

// From tests/mcp/test_v1_registration.py: pre-1.0 names no 1.0 server may serve.
const RETIRED_TOOLS = new Set([
  "build_context",
  "cat",
  "edit_note",
  "find",
  "grep",
  "list_memory_projects",
  "ls",
  "man",
  "read_note",
  "recent_activity",
  "search_notes",
  "tail",
  "write_note",
])

function spec(name: string): BmToolSpec {
  const found = BM_TOOL_CONTRACT.find((tool) => tool.name === name)
  if (!found) throw new Error(`${name} is not in the contract`)
  return found
}

function properties(tool: BmToolSpec): string[] {
  const props = tool.inputSchema.properties
  if (props === null || typeof props !== "object") return []
  return Object.keys(props as Record<string, unknown>).sort()
}

function required(tool: BmToolSpec): string[] {
  const value = tool.inputSchema.required
  return Array.isArray(value) ? (value as string[]) : []
}

/** The parameter names a man page documents, in the order it documents them. */
function manPageParameters(name: string): string[] {
  const path = resolve(MAN_DIR, `${name.replaceAll("_", "-")}(3).md`)
  const text = readFileSync(path, "utf-8")
  const section = text.split("## PARAMETERS")[1]?.split("\n## ")[0]
  if (!section) throw new Error(`${path} has no PARAMETERS section`)
  return [...section.matchAll(/^- \*\*([a-z_]+)\*\*/gm)].map(
    (match) => match[1],
  )
}

describe("BM tool contract", () => {
  it("is exactly the auditable allowlist", () => {
    const names = BM_TOOL_CONTRACT.map((tool) => tool.name)
    expect([...names].sort()).toEqual([...BM_TOOL_ALLOWLIST].sort())
    expect(names).toHaveLength(15)
    for (const name of names) expect(name.startsWith("bm_")).toBe(true)
    expect(names).not.toContain("bm_project_create")
    expect(names).not.toContain("bm_man")
  })

  it("registers the search and listing tools the skills rely on", () => {
    for (const name of [
      "bm_search",
      "bm_observations",
      "bm_list",
      "bm_recent",
    ]) {
      expect(BM_TOOL_CONTRACT.map((tool) => tool.name)).toContain(name)
    }
  })

  it("leaves bm_search's query optional", () => {
    expect(properties(spec("bm_search"))).toContain("query")
    expect(required(spec("bm_search"))).not.toContain("query")
    expect(required(spec("bm_search"))).not.toContain("project")
  })

  it("serves no retired pre-1.0 tool name", () => {
    const source = [
      readFileSync(resolve(PACKAGE_DIR, "openclaw.plugin.json"), "utf-8"),
      readFileSync(resolve(PACKAGE_DIR, "README.md"), "utf-8"),
      readFileSync(resolve(PACKAGE_DIR, "docs", "agent-guide.md"), "utf-8"),
    ].join("\n")

    for (const tool of BM_TOOL_CONTRACT) {
      expect(RETIRED_TOOLS.has(tool.name)).toBe(false)
    }
    for (const retired of RETIRED_TOOLS) {
      // A retired name may appear only as prose about the migration, never as a
      // call: `name(` or a quoted tool name next to the other tools.
      expect(source.includes(`${retired}(`)).toBe(false)
    }
  })

  it("matches the arguments Core's man pages document", () => {
    for (const tool of BM_TOOL_CONTRACT) {
      const documented = manPageParameters(tool.name)
      expect(documented.length).toBeGreaterThan(0)
      // `context` is the per-call host handle the plugin never forwards.
      expect(properties(tool)).toEqual(
        documented.filter((name) => name !== "context").sort(),
      )
    }
  })

  it("every entry carries a description for the agent", () => {
    for (const tool of BM_TOOL_CONTRACT) {
      expect(tool.description.length).toBeGreaterThan(0)
      expect(tool.name.startsWith("bm_")).toBe(true)
    }
  })

  it("was generated from the checked-out Basic Memory", () => {
    expect(BM_TOOL_CONTRACT.length).toBeGreaterThan(0)
    // The man pages are shipped from the same registry as the schemas, so their
    // presence means the contract came from this checkout rather than a guess.
    expect(existsSync(resolve(MAN_DIR, "bm-search(3).md"))).toBe(true)
  })
})
