/**
 * The committed contract against a real `bm mcp`: the server must serve every
 * tool the plugin registers with the arguments the contract records, and the
 * tool handlers must run end-to-end on a scratch project.
 *
 * Skipped unless BM_INTEGRATION=1.
 */

import { afterAll, beforeAll, describe, expect, it } from "bun:test"
import { execFile } from "node:child_process"
import { mkdir, mkdtemp, rm } from "node:fs/promises"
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

function resolveCommand(command: string): string {
  if (command.startsWith("~/")) return join(homedir(), command.slice(2))
  if (command.includes("/")) return resolve(command)
  return command
}

type ToolHandler = (
  id: string,
  params: Record<string, unknown>,
) => Promise<{
  content: Array<{ text: string }>
  details: Record<string, unknown>
}>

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
    let tools: Map<string, ToolHandler>

    beforeAll(async () => {
      const workspaceDir = await mkdtemp(
        join(tmpdir(), "openclaw-bm-contract-"),
      )
      rootDir = workspaceDir
      const projectPath = join(workspaceDir, "memory")
      const homeDir = join(workspaceDir, "home")
      projectName = `openclaw-contract-${Date.now().toString(36)}`

      await mkdir(projectPath, { recursive: true })
      await mkdir(homeDir, { recursive: true })

      const env: Record<string, string> = {}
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
        registerTool: (tool: { name: string; execute: ToolHandler }) => {
          tools.set(tool.name, tool.execute)
        },
      } as unknown as OpenClawPluginApi
      registerBmTools(api, client)
    })

    afterAll(async () => {
      await client?.stop()
      if (rootDir) await rm(rootDir, { recursive: true, force: true })
    })

    async function call(name: string, params: Record<string, unknown>) {
      const execute = tools.get(name)
      if (!execute) throw new Error(`${name} was not registered`)
      return execute("integration", params)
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
  })
}
