/**
 * The bundled skills call the plugin's tools, so their call sites are a second
 * contract to hold: every tool a shipped skill calls must be registered, and
 * every argument it passes must exist on that tool.
 *
 * Skills are copied verbatim from the monorepo's `skills/` source
 * (`bun run fetch-skills`); this test reads the packaged copies, which are what
 * an agent installs.
 */

import { describe, expect, it } from "bun:test"
import { existsSync, readdirSync, readFileSync } from "node:fs"
import { dirname, resolve } from "node:path"
import { OPENCLAW_OMITTED_SKILLS } from "../scripts/fetch-skills.ts"
import { BM_TOOL_CONTRACT } from "./contract.generated.ts"

const PACKAGE_DIR = resolve(dirname(import.meta.path), "..")
const SKILLS_DIR = resolve(PACKAGE_DIR, "skills")
const MANIFEST_FILE = resolve(SKILLS_DIR, "manifest.json")

/**
 * Skills packaged for every host but not listed for OpenClaw: memory-agents
 * needs the Cloud agent tools, memory-doctor needs a `bm` shell, memory-save-doc
 * needs the Claude Docs connector. The fetch step drops them, so the copied
 * skills, the manifest and the slash commands agree.
 */
const OMITTED_SKILLS = OPENCLAW_OMITTED_SKILLS

const PLUGIN_OMITS = new Set([
  "bm_project_create",
  "bm_project_delete",
  "bm_man",
  "bm_graph",
  "bm_changes",
  // The Cloud app opener. It is not an MCP tool, so the plugin cannot serve it.
  "bm_open",
])

const specByName = new Map(BM_TOOL_CONTRACT.map((spec) => [spec.name, spec]))

export interface CallSite {
  tool: string
  /** Keyword arguments the call passes, in order. */
  kwargs: string[]
}

/**
 * Every `bm_*(...)` call site inside a fenced code block, with its keyword
 * arguments. Prose mentions are skipped: they describe a tool without calling
 * it, and often show only part of a call.
 */
export function callSites(markdown: string): CallSite[] {
  const sites: CallSite[] = []
  for (const block of markdown.matchAll(/```[a-z]*\n([\s\S]*?)```/g)) {
    const code = block[1]
    for (const match of code.matchAll(/\b(bm_[a-z_]+)\(/g)) {
      const open = (match.index ?? 0) + match[0].length - 1
      let depth = 0
      let end = open
      while (end < code.length) {
        if (code[end] === "(") depth += 1
        else if (code[end] === ")") {
          depth -= 1
          if (depth === 0) break
        }
        end += 1
      }
      sites.push({
        tool: match[1],
        kwargs: keywordArguments(code.slice(open + 1, end)),
      })
    }
  }
  return sites
}

/** Keyword names at the call's own depth, skipping nested calls and collections. */
function keywordArguments(body: string): string[] {
  const names: string[] = []
  let depth = 0
  let quote: string | null = null
  let token = ""

  for (const char of body) {
    if (quote) {
      if (char === quote) quote = null
      continue
    }
    if (char === '"' || char === "'") {
      quote = char
      continue
    }
    if ("([{".includes(char)) depth += 1
    else if (")]}".includes(char)) depth -= 1

    if (
      depth === 0 &&
      char === "=" &&
      token.trim() &&
      !names.includes(token.trim())
    ) {
      names.push(token.trim())
      token = ""
      continue
    }
    // A newline ends an argument too, so a comment on its own line never
    // becomes part of the next keyword's name.
    token =
      depth === 0 && (char === "," || char === "=" || char === "\n")
        ? ""
        : token + char
  }
  return names
}

/** The skills the plugin actually ships, in manifest order. */
function shippedSkills(): string[] {
  const plugin = JSON.parse(
    readFileSync(resolve(PACKAGE_DIR, "openclaw.plugin.json"), "utf-8"),
  ) as { skills: string[] }
  const shipped = new Set(
    plugin.skills.map((entry) => entry.replace("skills/", "")),
  )
  return readManifest()
    .map((entry) => entry.dir)
    .filter((dir) => shipped.has(dir))
}

function readManifest(): Array<{ dir: string }> {
  return JSON.parse(readFileSync(MANIFEST_FILE, "utf-8")) as Array<{
    dir: string
  }>
}

const SKILLS_PRESENT = existsSync(MANIFEST_FILE)

describe("bundled skills match the tool contract", () => {
  it.skipIf(!SKILLS_PRESENT)("calls only registered tools", () => {
    const problems: string[] = []
    for (const dir of shippedSkills()) {
      const text = readFileSync(resolve(SKILLS_DIR, dir, "SKILL.md"), "utf-8")
      for (const site of callSites(text)) {
        if (!specByName.has(site.tool) && !PLUGIN_OMITS.has(site.tool)) {
          problems.push(`${dir}: ${site.tool} is not registered`)
        }
      }
    }
    expect(problems).toEqual([])
  })

  it.skipIf(!SKILLS_PRESENT)("passes only arguments its tool declares", () => {
    const problems: string[] = []
    for (const dir of shippedSkills()) {
      const text = readFileSync(resolve(SKILLS_DIR, dir, "SKILL.md"), "utf-8")
      for (const site of callSites(text)) {
        const spec = specByName.get(site.tool)
        if (!spec) continue
        const properties = new Set(
          Object.keys(
            (spec.inputSchema.properties ?? {}) as Record<string, unknown>,
          ),
        )
        for (const kwarg of site.kwargs) {
          if (!properties.has(kwarg)) {
            problems.push(`${dir}: ${site.tool} has no argument ${kwarg}`)
          }
        }
      }
    }
    expect(problems).toEqual([])
  })

  it.skipIf(!SKILLS_PRESENT)(
    "supplies every required argument, or leaves project to the plugin",
    () => {
      const problems: string[] = []
      for (const dir of shippedSkills()) {
        const text = readFileSync(resolve(SKILLS_DIR, dir, "SKILL.md"), "utf-8")
        for (const site of callSites(text)) {
          const spec = specByName.get(site.tool)
          if (!spec) continue
          const required = (spec.inputSchema.required ?? []) as string[]
          for (const name of required) {
            // `project` is filled in from the plugin's config when the call names
            // no scope, so a skill need not repeat it.
            if (name === "project") continue
            if (!site.kwargs.includes(name)) {
              problems.push(`${dir}: ${site.tool} needs ${name}`)
            }
          }
        }
      }
      expect(problems).toEqual([])
    },
  )

  it.skipIf(!SKILLS_PRESENT)(
    "ships exactly the skills the manifest lists",
    () => {
      const onDisk = readdirSync(SKILLS_DIR).filter((name) =>
        existsSync(resolve(SKILLS_DIR, name, "SKILL.md")),
      )
      const manifest = readManifest().map((entry) => entry.dir)
      const plugin = JSON.parse(
        readFileSync(resolve(PACKAGE_DIR, "openclaw.plugin.json"), "utf-8"),
      ) as { skills: string[] }
      const declared = plugin.skills.map((entry) =>
        entry.replace("skills/", ""),
      )

      // One inventory: the packaged copies, the manifest and the plugin's own
      // list name the same skills, and none of them names an omitted one.
      expect([...manifest].sort()).toEqual([...onDisk].sort())
      expect([...declared].sort()).toEqual([...onDisk].sort())
      expect(onDisk.filter((dir) => OMITTED_SKILLS.has(dir))).toEqual([])
      expect(shippedSkills()).toHaveLength(17)
    },
  )
})

describe("skills contract scanner", () => {
  it("reads keyword arguments through nested calls and strings", () => {
    const markdown = [
      "```python",
      'bm_write(title="a (b)", directory="tasks", metadata={"k": 1}, content=bm_read(identifier="x"))',
      "```",
    ].join("\n")
    expect(callSites(markdown)).toEqual([
      {
        tool: "bm_write",
        kwargs: ["title", "directory", "metadata", "content"],
      },
      { tool: "bm_read", kwargs: ["identifier"] },
    ])
  })

  it("ignores prose that mentions a tool without calling it", () => {
    const markdown =
      'Read it with `bm_read(identifier="x", view="text")` first.'
    expect(callSites(markdown)).toEqual([])
  })
})
