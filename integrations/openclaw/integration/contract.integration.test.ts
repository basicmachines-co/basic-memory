/**
 * The committed contract against a real `bm mcp`: the server must serve every
 * tool the plugin registers with the arguments the contract records, and the
 * tool handlers must run end-to-end on a scratch project.
 *
 * Skipped unless BM_INTEGRATION=1.
 */

import { afterAll, beforeAll, describe, expect, it } from "bun:test"
import { execFile } from "node:child_process"
import { mkdir, mkdtemp, rm, writeFile } from "node:fs/promises"
import { homedir, tmpdir } from "node:os"
import { join, resolve } from "node:path"
import { setTimeout as delay } from "node:timers/promises"
import { promisify } from "node:util"
import { Client } from "@modelcontextprotocol/sdk/client"
import { StdioClientTransport } from "@modelcontextprotocol/sdk/client/stdio.js"
import type { OpenClawPluginApi } from "openclaw/plugin-sdk/plugin-entry"
import { BmClient } from "../bm-client.ts"
import { BM_TOOL_CONTRACT } from "../tools/contract.generated.ts"
import { registerBmTools } from "../tools/register.ts"

const RUN_INTEGRATION = process.env.BM_INTEGRATION === "1"
const BM_BIN = resolveCommand(process.env.BM_BIN ?? "./scripts/bm-local.sh")
const execFileAsync = promisify(execFile)

// A 1x1 PNG: enough to be a real image block, small enough to inline.
const PIXEL_PNG = Buffer.from(
  "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==",
  "base64",
)

function resolveCommand(command: string): string {
  if (command.startsWith("~/")) return join(homedir(), command.slice(2))
  if (command.includes("/")) return resolve(command)
  return command
}

interface RegisteredTool {
  name: string
  parameters: { required?: string[]; properties?: Record<string, unknown> }
  execute: (
    id: string,
    params: Record<string, unknown>,
  ) => Promise<{
    content: Array<{ text: string }>
    details: Record<string, unknown>
  }>
}

if (!RUN_INTEGRATION) {
  describe("contract integration", () => {
    it("skipped (set BM_INTEGRATION=1 to run against a real bm)", () => {
      expect(true).toBe(true)
    })
  })
} else {
  describe("contract integration", () => {
    let client: BmClient
    let rootDir: string
    let projectName: string
    let projectPath: string
    let env: Record<string, string>
    let tools: Map<string, RegisteredTool>

    beforeAll(async () => {
      const workspaceDir = await mkdtemp(
        join(tmpdir(), "openclaw-bm-contract-"),
      )
      rootDir = workspaceDir
      projectPath = join(workspaceDir, "memory")
      const homeDir = join(workspaceDir, "home")
      projectName = `openclaw-contract-${Date.now().toString(36)}`

      await mkdir(projectPath, { recursive: true })
      await mkdir(homeDir, { recursive: true })

      env = {}
      for (const [key, value] of Object.entries(process.env)) {
        if (typeof value === "string") env[key] = value
      }
      env.HOME = homeDir
      env.BASIC_MEMORY_HOME = join(homeDir, ".basic-memory")
      env.BASIC_MEMORY_CONFIG_DIR = join(homeDir, ".config", "basic-memory")
      env.BASIC_MEMORY_CLOUD_MODE = "false"
      delete env.BASIC_MEMORY_PROJECTS

      await execFileAsync(
        BM_BIN,
        ["project", "add", projectName, projectPath, "--default"],
        {
          env,
          timeout: 30_000,
        },
      ).catch((err: unknown) => {
        if (!String(err).toLowerCase().includes("already exists")) throw err
      })

      client = new BmClient(BM_BIN, projectName)
      await client.start({ cwd: workspaceDir, env })

      tools = new Map()
      const api = {
        registerTool: (tool: RegisteredTool) => {
          tools.set(tool.name, tool)
        },
      } as unknown as OpenClawPluginApi
      registerBmTools(api, client)
    })

    afterAll(async () => {
      await client?.stop()
      if (rootDir) await rm(rootDir, { recursive: true, force: true })
    })

    async function call(name: string, params: Record<string, unknown>) {
      const tool = tools.get(name)
      if (!tool) throw new Error(`${name} was not registered`)
      return tool.execute("integration", params)
    }

    it("serves every contract tool with the contracted arguments", async () => {
      const transport = new StdioClientTransport({
        command: BM_BIN,
        args: ["mcp", "--transport", "stdio"],
        stderr: "pipe",
      })
      const raw = new Client(
        { name: "contract-integration", version: "0.1.0" },
        { capabilities: {} },
      )
      try {
        await raw.connect(transport)
        const { tools: live } = await raw.listTools()
        const liveByName = new Map(live.map((tool) => [tool.name, tool]))
        for (const spec of BM_TOOL_CONTRACT) {
          const advertised = liveByName.get(spec.name)
          expect(advertised).toBeDefined()
          expect(advertised?.inputSchema).toEqual(spec.inputSchema)
        }
      } finally {
        await raw.close()
      }
    })

    it("registers project as optional and every other requirement as the server has it", () => {
      for (const spec of BM_TOOL_CONTRACT) {
        const registered = tools.get(spec.name)
        expect(registered).toBeDefined()
        const upstream = (spec.inputSchema.required ?? []) as string[]
        expect(registered?.parameters.required ?? []).toEqual(
          upstream.filter((name) => name !== "project"),
        )
        // The schema still declares the argument, so a caller can name a project.
        const properties = (spec.inputSchema.properties ?? {}) as Record<
          string,
          unknown
        >
        if ("project" in properties) {
          expect(registered?.parameters.properties).toHaveProperty("project")
        }
      }
    })

    it("runs a note through the registered handlers", async () => {
      const written = await call("bm_write", {
        title: "Contract Round Trip",
        directory: "integration",
        content:
          "# Contract Round Trip\n\nBody written by the integration test.",
      })
      expect(written.details.error).toBeUndefined()

      // Indexing is asynchronous; wait for the note to be searchable.
      const deadline = Date.now() + 15_000
      let searched = await call("bm_search", { query: "Contract Round Trip" })
      while (
        searched.details.error === undefined &&
        (searched.details.results as unknown[]).length === 0 &&
        Date.now() < deadline
      ) {
        await delay(250)
        searched = await call("bm_search", { query: "Contract Round Trip" })
      }
      expect(searched.details.error).toBeUndefined()
      expect(searched.content[0].text).toContain("Contract Round Trip")

      const read = await call("bm_read", {
        identifier: "integration/contract-round-trip",
      })
      expect(read.content[0].text).toContain("Checksum: ")
      const checksum = read.details.checksum as string
      expect(typeof checksum).toBe("string")

      // A query-less search by frontmatter filters is what memory-capture needs.
      const filtered = await call("bm_search", {
        filters: { title: "Contract Round Trip" },
      })
      expect(filtered.details.error).toBeUndefined()

      const observations = await call("bm_observations", { query: "Contract" })
      expect(observations.details.error).toBeUndefined()

      const recent = await call("bm_recent", { since: "1d" })
      expect(recent.content[0].text).toContain("Contract Round Trip")

      const listed = await call("bm_list", { path: "integration" })
      expect(listed.details.error).toBeUndefined()

      const found = await call("bm_find", { name: "*contract*" })
      expect(found.details.error).toBeUndefined()
    })

    it("reads a two-project search hit by the project and relative path it names", async () => {
      const otherName = `${projectName}-other`
      const otherPath = join(rootDir, "other")
      await mkdir(join(projectPath, "scratch"), { recursive: true })
      await mkdir(join(otherPath, "scratch"), { recursive: true })
      // Not the default project: the plugin's injected project must stay put.
      await execFileAsync(BM_BIN, ["project", "add", otherName, otherPath], {
        env,
        timeout: 30_000,
      }).catch((err: unknown) => {
        if (!String(err).toLowerCase().includes("already exists")) throw err
      })

      // The same note name at the same relative path in two projects is the
      // ambiguity a merged hit's path has to resolve.
      await writeFile(
        join(projectPath, "scratch", "Canary.md"),
        "# Canary\n\nBody of the default project.\n",
      )
      await writeFile(
        join(otherPath, "scratch", "Canary.md"),
        "# Canary\n\nBody of the other project.\n",
      )
      for (const name of [projectName, otherName]) {
        await execFileAsync(BM_BIN, ["project", "index", name], {
          env,
          timeout: 60_000,
        })
      }

      const deadline = Date.now() + 30_000
      const search = () =>
        call("bm_search", {
          query: "Canary",
          projects: [projectName, otherName],
        })
      let found = await search()
      while (
        found.details.error === undefined &&
        ((found.details.results as unknown[]) ?? []).length < 2 &&
        Date.now() < deadline
      ) {
        await delay(250)
        found = await search()
      }
      expect(found.details.error).toBeUndefined()
      const rows = found.details.results as Array<{
        file_path: string
        project: string
      }>
      const canaries = rows.filter((row) =>
        row.file_path.endsWith("scratch/Canary.md"),
      )
      expect(canaries.length).toBe(2)
      expect(canaries.map((row) => row.project)).toContain(projectName)
      expect(canaries.map((row) => row.project)).toContain(otherName)

      for (const row of canaries) {
        // The raw details keep the prefixed path; the text says what to read.
        expect(row.file_path).not.toBe("scratch/Canary.md")
        expect(found.content[0].text).toContain(
          `bm_read(identifier="scratch/Canary.md", project="${row.project}")`,
        )
        // The location line names the same project-relative path the hint
        // reads, and never the project-prefixed path the payload emits.
        expect(found.content[0].text).toContain(
          `scratch/Canary.md — project ${row.project}`,
        )
        expect(found.content[0].text).not.toContain(row.file_path)
      }

      // The hint it printed is the call that reaches the other project's note.
      const read = await call("bm_read", {
        identifier: "scratch/Canary.md",
        project: otherName,
      })
      expect(read.details.error).toBeUndefined()
      expect(read.content[0].text).toContain("Body of the other project.")
      expect(read.content[0].text).not.toContain("Body of the default project.")
    })

    it("keeps the authored valid time on an observation hit in the text", async () => {
      await call("bm_write", {
        title: "Launch Decisions",
        directory: "integration",
        content: [
          "# Launch Decisions",
          "",
          "- [decision] @effective[2026-06-10,2026-07-27) Launch on Friday",
          "- [decision] @effective:2026-07-27 Launch on Thursday",
        ].join("\n"),
      })

      type Row = {
        type: string
        temporal?: Array<{ source_text: string }>
      }
      const search = async (params: Record<string, unknown>) => {
        const found = await call("bm_search", {
          query: "Launch",
          ...params,
        })
        expect(found.details.error).toBeUndefined()
        return {
          text: found.content[0].text,
          rows: (found.details.results ?? []) as Row[],
        }
      }

      // Core hydrates `temporal` only when the caller asked a valid-time
      // question, so these are the searches whose observation hits carry the
      // qualifier `content` no longer has.
      const filters: Array<[Record<string, unknown>, string]> = [
        [
          { valid_at: "2026-07-27", time_kind: "effective" },
          "@effective:2026-07-27",
        ],
        [
          { valid_overlaps: "[2026-06-01,2026-06-30)" },
          "@effective[2026-06-10,2026-07-27)",
        ],
      ]
      for (const [params, qualifier] of filters) {
        // Indexing is asynchronous; wait for the hit the filter selects.
        const deadline = Date.now() + 30_000
        let found = await search(params)
        while (!found.text.includes(qualifier) && Date.now() < deadline) {
          await delay(250)
          found = await search(params)
        }
        expect(found.text).toContain(`   ${qualifier} `)
        const observations = found.rows.filter(
          (row) => row.type === "observation",
        )
        expect(observations.length).toBeGreaterThan(0)
        for (const row of observations) {
          expect(row.temporal?.length ?? 0).toBeGreaterThan(0)
          for (const assertion of row.temporal ?? []) {
            expect(found.text).toContain(assertion.source_text)
          }
        }
      }
    })

    it("forwards a text-format read of a real note", async () => {
      const read = await call("bm_read", {
        identifier: "integration/contract-round-trip",
        output_format: "text",
      })
      expect(read.details.error).toBeUndefined()
      expect(read.content[0].text).toContain("Contract Round Trip")
      expect(read.content[0].text).toContain(
        "Body written by the integration test.",
      )
    })

    it("names the window and the continuation of a sliced read", async () => {
      const sliced = await call("bm_read", {
        identifier: "integration/contract-round-trip",
        start_line: 1,
        end_line: 2,
      })
      expect(sliced.details.error).toBeUndefined()
      expect(sliced.content[0].text).toMatch(/Lines 1-2 of \d+/)

      // One token is a 4-character budget, so the server really truncates and
      // the continuation it computed has to reach the text.
      const cut = await call("bm_read", {
        identifier: "integration/contract-round-trip",
        max_tokens: 1,
      })
      expect(cut.details.error).toBeUndefined()
      expect(cut.details.truncated).toBe(true)
      expect(cut.content[0].text).toContain("Continue with start_line=")
    })

    it("describes an image read instead of dropping it", async () => {
      await mkdir(join(projectPath, "attachments"), { recursive: true })
      await writeFile(join(projectPath, "attachments", "pixel.png"), PIXEL_PNG)
      await execFileAsync(BM_BIN, ["project", "index", projectName], {
        env,
        timeout: 60_000,
      })

      // bm_find answers with the directory listing's `nodes`, not a search's
      // `results`; the poll has to read the field the tool actually sends.
      const deadline = Date.now() + 15_000
      let found = await call("bm_find", { name: "*pixel*" })
      while (
        found.details.error === undefined &&
        ((found.details.nodes as unknown[]) ?? []).length === 0 &&
        Date.now() < deadline
      ) {
        await delay(250)
        found = await call("bm_find", { name: "*pixel*" })
      }
      expect(found.details.error).toBeUndefined()
      expect(
        (found.details.nodes as Array<{ name: string }>).some((node) =>
          node.name.includes("pixel"),
        ),
      ).toBe(true)

      const read = await call("bm_read", {
        identifier: "attachments/pixel.png",
      })
      expect(read.details.error).toBeUndefined()
      // BM sniffs the image type, so assert the block names an image and the
      // file, not a particular mime type.
      expect(read.content[0].text).toMatch(
        /\[image image\/[a-z]+, \d+ base64 chars\]/,
      )
      expect(read.content[0].text).toContain("file_path: attachments/pixel.png")
    })
  })
}
