import { afterAll, beforeAll, describe, expect, it } from "bun:test"
import { execFile } from "node:child_process"
import { existsSync } from "node:fs"
import { mkdir, mkdtemp, readFile, rm, stat } from "node:fs/promises"
import { homedir, tmpdir } from "node:os"
import { join, resolve } from "node:path"
import { setTimeout as delay } from "node:timers/promises"
import { promisify } from "node:util"
import type { OpenClawPluginApi } from "openclaw/plugin-sdk/plugin-entry"
import { BmClient } from "../bm-client.ts"
import { registerBmTools } from "../tools/register.ts"

const RUN_INTEGRATION = process.env.BM_INTEGRATION === "1"
const BM_BIN = resolveCommand(process.env.BM_BIN ?? "./scripts/bm-local.sh")
const execFileAsync = promisify(execFile)

type Harness = {
  client: BmClient
  rootDir: string
  workspaceDir: string
  projectPath: string
  projectName: string
  env: Record<string, string>
}

let harness: Harness | null = null

function getHarness(): Harness {
  if (!harness) {
    throw new Error("integration harness is not initialized")
  }
  return harness
}

function resolveCommand(command: string): string {
  if (command.startsWith("~/")) {
    return join(homedir(), command.slice(2))
  }
  if (command.includes("/")) {
    return resolve(command)
  }
  return command
}

function isMissingJsonOutputSupportError(err: unknown): boolean {
  const message =
    err instanceof Error ? err.message.toLowerCase() : String(err).toLowerCase()
  return (
    message.includes("output_format") &&
    message.includes("unexpected keyword argument")
  )
}

async function waitForSearchResult(
  client: BmClient,
  query: string,
  title: string,
): Promise<boolean> {
  const deadline = Date.now() + 10_000
  while (Date.now() < deadline) {
    const results = await client.search(query, 10)
    if (results.some((item) => item.title === title)) {
      return true
    }
    await delay(250)
  }
  return false
}

async function waitForFile(path: string, exists: boolean): Promise<void> {
  const deadline = Date.now() + 10_000
  while (Date.now() < deadline) {
    let present = true
    try {
      await stat(path)
    } catch (error) {
      if (
        !(error instanceof Error) ||
        !("code" in error) ||
        error.code !== "ENOENT"
      ) {
        throw error
      }
      present = false
    }
    if (present === exists) return
    await delay(100)
  }
  throw new Error(
    `File materialization did not converge: ${path}, exists=${exists}`,
  )
}

async function bootstrapProject(
  bmPath: string,
  projectName: string,
  projectPath: string,
  env: Record<string, string>,
): Promise<void> {
  try {
    await execFileAsync(
      bmPath,
      ["project", "add", projectName, projectPath, "--default"],
      {
        env,
        timeout: 30_000,
      },
    )
  } catch (err) {
    const msg =
      err instanceof Error
        ? err.message.toLowerCase()
        : String(err).toLowerCase()
    if (msg.includes("already exists")) {
      return
    }
    throw err
  }
}

async function assertJsonModeSupport(client: BmClient): Promise<void> {
  try {
    await client.listProjects()
  } catch (err) {
    if (isMissingJsonOutputSupportError(err)) {
      throw new Error(
        `BM binary "${BM_BIN}" does not support MCP JSON output mode. Set BASIC_MEMORY_REPO to a newer basic-memory checkout or point BM_BIN to an updated bm binary.`,
      )
    }
    throw err
  }
}

if (!RUN_INTEGRATION) {
  describe("BmClient integration", () => {
    it("skipped (set BM_INTEGRATION=1 to run real BM integration tests)", () => {
      expect(true).toBe(true)
    })
  })
} else {
  describe("BmClient integration", () => {
    beforeAll(async () => {
      const rootDir = await mkdtemp(join(tmpdir(), "openclaw-bm-int-"))
      const workspaceDir = join(rootDir, "workspace")
      const projectPath = join(workspaceDir, "memory")
      const homeDir = join(rootDir, "home")
      const projectName = `openclaw-int-${Date.now().toString(36)}`

      await mkdir(projectPath, { recursive: true })
      await mkdir(homeDir, { recursive: true })

      const childEnv: Record<string, string> = {}
      for (const [key, value] of Object.entries(process.env)) {
        if (typeof value === "string") {
          childEnv[key] = value
        }
      }
      childEnv.HOME = homeDir
      childEnv.BASIC_MEMORY_HOME = join(homeDir, ".basic-memory")
      // BM resolves its config from BASIC_MEMORY_CONFIG_DIR, then
      // XDG_CONFIG_HOME, before HOME; pin it so the run never registers the
      // temp project in the developer's real Basic Memory config.
      childEnv.BASIC_MEMORY_CONFIG_DIR = join(
        homeDir,
        ".config",
        "basic-memory",
      )
      childEnv.BASIC_MEMORY_CLOUD_MODE = "false"
      delete childEnv.BASIC_MEMORY_PROJECTS

      await bootstrapProject(BM_BIN, projectName, projectPath, childEnv)

      const client = new BmClient(BM_BIN, projectName)
      await client.start({ cwd: workspaceDir, env: childEnv })
      await assertJsonModeSupport(client)

      harness = {
        client,
        rootDir,
        workspaceDir,
        projectPath,
        projectName,
        env: childEnv,
      }
    })

    afterAll(async () => {
      if (!harness) return

      await harness.client.stop()
      await rm(harness.rootDir, { recursive: true, force: true })
    })

    it("runs note lifecycle end-to-end against a real BM MCP session", async () => {
      const { client, projectPath } = getHarness()

      const created = await client.writeNote(
        "Integration Lifecycle Note",
        "# Integration Lifecycle Note\n\nInitial content.",
        "integration",
      )
      expect(created.title).toBe("Integration Lifecycle Note")
      expect(created.file_path).toContain("integration/")

      const createdPath = resolve(projectPath, created.file_path)
      await waitForFile(createdPath, true)

      const readBefore = await client.readNote(
        "integration/integration-lifecycle-note",
      )
      expect(readBefore.content).toContain("Initial content.")

      await client.editNote(
        "integration/integration-lifecycle-note",
        "append",
        "\n\nAppended from integration test.",
      )

      const readAfter = await client.readNote(
        "integration/integration-lifecycle-note",
      )
      expect(readAfter.content).toContain("Appended from integration test.")

      const foundBySearch = await waitForSearchResult(
        client,
        "Integration Lifecycle Note",
        "Integration Lifecycle Note",
      )
      expect(foundBySearch).toBe(true)

      const context = await client.buildContext("integration/*", 1)
      expect(context.results.length).toBeGreaterThan(0)

      const recent = await client.recentActivity("7d")
      expect(
        recent.some((item) => item.title === "Integration Lifecycle Note"),
      ).toBe(true)

      const moved = await client.moveNote(
        "integration/integration-lifecycle-note",
        "archive",
      )
      expect(moved.file_path.startsWith("archive/")).toBe(true)

      const movedPath = resolve(projectPath, moved.file_path)
      await waitForFile(movedPath, true)

      const movedIdentifier = moved.file_path.replace(/\.md$/i, "")
      await client.deleteNote(movedIdentifier)

      await waitForFile(movedPath, false)
    })

    it("round-trips Memory Quest fields through the OpenClaw tools", async () => {
      const { client, projectName, projectPath } = getHarness()
      type ToolResult = {
        content: Array<{ type: "text"; text: string }>
        details: Record<string, any>
      }
      const tools = new Map<
        string,
        (id: string, params: Record<string, unknown>) => Promise<ToolResult>
      >()
      const api = {
        registerTool: (tool: { name: string; execute: any }) => {
          tools.set(tool.name, tool.execute)
        },
      } as unknown as OpenClawPluginApi
      registerBmTools(api, client)
      const call = (name: string, params: Record<string, unknown>) => {
        const execute = tools.get(name)
        if (!execute) throw new Error(`tool ${name} was not registered`)
        return execute("integration", params)
      }

      // list_memory_projects keeps the routing fields the skill selects on.
      const listed = await call("bm_project_list", {})
      const project = listed.details.projects.find(
        (item: { name: string }) => item.name === projectName,
      )
      expect(project.source).toBe("local")
      expect(project.external_id).toMatch(/^[0-9a-f-]{36}$/)
      expect(listed.content[0].text).toContain(`ID: ${project.external_id}`)
      expect(listed.content[0].text).toContain("Source: local")

      const writeArgs = {
        title: "Memory Master",
        content: "Memory Master body.",
        directory: "memory-quest",
        note_type: "memory_master",
        project: project.external_id,
        metadata: {
          memory_quest_code: "MQ-TEST-0000-0001",
          memory_quest_guidance: "active",
        },
        overwrite: false,
      }

      // Files materialize asynchronously; the accepted note (what bm_read
      // returns) is the canonical state these assertions check.
      const readBack = () =>
        call("bm_read", {
          identifier: "memory-quest/memory-master",
          project: project.external_id,
          include_frontmatter: true,
        })

      const created = await call("bm_write", writeArgs)
      expect(created.details.error).toBeUndefined()

      // overwrite=false with unchanged content is a no-op the server reports,
      // not an error: bm_write answers `unchanged` and leaves the note alone.
      const refused = await call("bm_write", writeArgs)
      expect(refused.details.error).toBeUndefined()
      expect(refused.details.action).toBe("unchanged")
      expect(refused.content[0].text).toContain("Note saved: Memory Master")

      // bm_read by project surfaces the metadata as frontmatter and the
      // checksum that guards a replacement.
      const read = await readBack()
      expect(read.details.frontmatter).toMatchObject({
        type: "memory_master",
        memory_quest_code: "MQ-TEST-0000-0001",
        memory_quest_guidance: "active",
      })
      expect(read.content[0].text).toContain("type: memory_master")
      expect(read.content[0].text).toContain(
        "memory_quest_code: MQ-TEST-0000-0001",
      )
      const checksum = read.details.checksum
      expect(typeof checksum).toBe("string")
      expect(read.content[0].text).toContain(`Checksum: ${checksum}`)

      // A stale checksum is refused with the structured conflict, and the
      // note's bytes are left exactly as they were.
      const notePath = resolve(projectPath, created.details.file_path as string)
      await waitForFile(notePath, true)
      const bytesBefore = await readFile(notePath, "utf-8")

      const stale = await call("bm_write", {
        ...writeArgs,
        content: "Stale replacement.",
        overwrite: true,
        expected_checksum: "0".repeat(64),
      })
      // The server refuses a stale checksum itself; the plugin forwards that
      // refusal as the structured conflict the typed writeNote raises.
      expect(stale.details.error).toBe("note_revision_conflict")
      expect(stale.details.current_checksum).toBe(checksum)
      expect(stale.content[0].text.toLowerCase()).toContain("checksum")
      await waitForFile(notePath, true)
      expect(await readFile(notePath, "utf-8")).toBe(bytesBefore)
      expect((await readBack()).content[0].text).toContain(
        "Memory Master body.",
      )

      // A different body with overwrite=false is a real duplicate, not the
      // unchanged no-op above, and leaves the file alone too.
      const duplicate = await call("bm_write", {
        ...writeArgs,
        content: "A different body.",
      })
      expect(duplicate.details.error).toBe("note_already_exists")
      expect(duplicate.content[0].text).toContain("bm_edit")
      await waitForFile(notePath, true)
      expect(await readFile(notePath, "utf-8")).toBe(bytesBefore)

      // The checksum that was read guards a successful replacement.
      const replaced = await call("bm_write", {
        ...writeArgs,
        content: "Replaced body.",
        metadata: {
          memory_quest_code: "MQ-TEST-0000-0002",
          memory_quest_guidance: "active",
        },
        overwrite: true,
        expected_checksum: checksum,
      })
      expect(replaced.details.error).toBeUndefined()
      const after = await readBack()
      expect(after.content[0].text).toContain("Replaced body.")
      expect(after.details.frontmatter.memory_quest_code).toBe(
        "MQ-TEST-0000-0002",
      )
      expect(after.details.checksum).not.toBe(checksum)
    })

    // Regression (#1997): the schema tools read field names BM never sent
    // (entity_type, identifier, valid, declared_in), so every note rendered as
    // "**undefined** — invalid". Unit fixtures are hand-written; this checks
    // the plugin against real schema tool responses.
    it("renders schema tool results from real schema tool responses", async () => {
      const { client } = getHarness()
      const tools = new Map<
        string,
        (
          id: string,
          params: Record<string, unknown>,
        ) => Promise<{ content: Array<{ text: string }> }>
      >()
      const api = {
        registerTool: (tool: { name: string; execute: any }) => {
          tools.set(tool.name, tool.execute)
        },
      } as unknown as OpenClawPluginApi
      registerBmTools(api, client)
      const text = async (name: string, params: Record<string, unknown>) => {
        const execute = tools.get(name)
        if (!execute) throw new Error(`tool ${name} was not registered`)
        return (await execute("integration", params)).content[0].text
      }

      await client.writeNote(
        "Contact",
        "# Contact",
        "schema",
        undefined,
        false,
        {
          noteType: "schema",
          metadata: {
            entity: "contact",
            version: 1,
            schema: { name: "string, full name", "fax?": "string, legacy" },
            settings: { validation: "warn" },
          },
        },
      )
      await client.writeNote(
        "Ada",
        "# Ada\n\n- [name] Ada Lovelace",
        "contacts",
        undefined,
        false,
        { noteType: "contact" },
      )
      await client.writeNote(
        "Bob",
        "# Bob\n\n- [role] Analyst",
        "contacts",
        undefined,
        false,
        { noteType: "contact" },
      )

      // The raw payload carries every field the plugin's types declare.
      const raw = await client.schemaValidate("contact")
      expect(raw.note_type).toBe("contact")
      expect(raw.results.map((r) => [r.note_identifier, r.passed])).toEqual(
        expect.arrayContaining([
          ["Ada", true],
          ["Bob", true],
        ]),
      )

      const validated = await text("bm_schema_validate", {
        note_type: "contact",
      })
      expect(validated).toContain("**Type:** contact")
      expect(validated).toMatch(/- \*\*Ada\*\* — valid/)
      // Warn mode: a missing required field is a warning, and the note passes.
      expect(validated).toMatch(/- \*\*Bob\*\* — valid\n {2}- warning: /)
      expect(validated).not.toContain("undefined")

      // bm_schema_infer and bm_schema_diff are reports, not JSON dumps: an
      // agent has to read the suggested fields and the drift from the text.
      const inferred = await text("bm_schema_infer", { note_type: "contact" })
      expect(inferred).toContain("**Type:** contact")
      expect(inferred).toContain("**Notes analyzed:** 2")
      expect(inferred).toContain("**Suggested required:**")
      expect(inferred).toContain("name")
      expect(inferred).not.toContain('"note_type"')
      expect(inferred).not.toContain("undefined")

      // Core sends `percentage` as count/total, a 0..1 ratio. Ada carries a
      // name and Bob does not, so the rendered text must say 50%, not 1%.
      const rawInfer = await client.schemaInfer("contact")
      const nameField = rawInfer.field_frequencies.find(
        (field) => field.name === "name",
      )
      expect(nameField?.count).toBe(1)
      expect(nameField?.total).toBe(2)
      expect(nameField?.percentage).toBe(0.5)
      expect(inferred).toContain(", 1/2 (50%)")

      const drift = await text("bm_schema_diff", { note_type: "contact" })
      expect(drift).toContain("**Type:** contact")
      expect(drift).toContain("**Schema found:** yes")
      expect(drift).toContain("fax")
      expect(drift).not.toContain('"note_type"')
      expect(drift).not.toContain("undefined")

      // `fax` is declared and absent from every note, so the server hardcodes
      // its ratio to 0.0 and the dropped-field row reads 0%.
      const rawDiff = await client.schemaDiff("contact")
      const faxField = rawDiff.dropped_fields.find(
        (field) => field.name === "fax",
      )
      expect(faxField?.count).toBe(0)
      expect(faxField?.percentage).toBe(0)
      expect(drift).toContain(", 0/2 (0%)")
    })

    // The unit fixtures hand Core's ratio a value; this checks the ratio the
    // real server sends at 1.0 and 0.8, in both schema reports.
    it("renders the real field ratios of both schema reports", async () => {
      const { client } = getHarness()
      const tools = new Map<
        string,
        (
          id: string,
          params: Record<string, unknown>,
        ) => Promise<{ content: Array<{ text: string }> }>
      >()
      const api = {
        registerTool: (tool: { name: string; execute: any }) => {
          tools.set(tool.name, tool.execute)
        },
      } as unknown as OpenClawPluginApi
      registerBmTools(api, client)
      const text = async (name: string, params: Record<string, unknown>) => {
        const execute = tools.get(name)
        if (!execute) throw new Error(`tool ${name} was not registered`)
        return (await execute("integration", params)).content[0].text
      }

      // A fresh type keeps this off the contact fixtures the test above counts.
      await client.writeNote(
        "Perccheck",
        "# Perccheck",
        "schema",
        undefined,
        false,
        {
          noteType: "schema",
          metadata: {
            entity: "perccheck",
            version: 1,
            schema: { name: "string, full name", fax: "string, legacy" },
            // Warn mode: the absent `fax` is a warning, so the writes land.
            settings: { validation: "warn" },
          },
        },
      )
      for (let index = 1; index <= 5; index += 1) {
        // Four of five notes carry an owner, and every one carries a name.
        const owner = index === 5 ? "" : `\n\n- [owner] Owner ${index}`
        await client.writeNote(
          `Perccheck ${index}`,
          `# Perccheck ${index}\n\n- [name] Name ${index}${owner}`,
          "percchecks",
          undefined,
          false,
          { noteType: "perccheck" },
        )
      }

      const rawInfer = await client.schemaInfer("perccheck")
      const nameField = rawInfer.field_frequencies.find(
        (field) => field.name === "name",
      )
      const ownerField = rawInfer.field_frequencies.find(
        (field) => field.name === "owner",
      )
      expect(nameField?.count).toBe(5)
      expect(nameField?.total).toBe(5)
      expect(nameField?.percentage).toBe(1)
      expect(ownerField?.count).toBe(4)
      expect(ownerField?.percentage).toBe(0.8)

      const inferred = await text("bm_schema_infer", { note_type: "perccheck" })
      expect(inferred).toContain(", 5/5 (100%)")
      expect(inferred).toContain(", 4/5 (80%)")
      expect(inferred).not.toContain("undefined")

      const rawDiff = await client.schemaDiff("perccheck")
      const faxField = rawDiff.dropped_fields.find(
        (field) => field.name === "fax",
      )
      const newOwnerField = rawDiff.new_fields.find(
        (field) => field.name === "owner",
      )
      expect(faxField?.percentage).toBe(0)
      expect(newOwnerField?.percentage).toBe(0.8)

      const drift = await text("bm_schema_diff", { note_type: "perccheck" })
      expect(drift).toContain(", 0/5 (0%)")
      expect(drift).toContain(", 4/5 (80%)")
      expect(drift).not.toContain("undefined")
    })

    it("lists the integration project through real BM MCP", async () => {
      const { client, projectName } = getHarness()
      const projects = await client.listProjects()
      expect(projects.some((project) => project.name === projectName)).toBe(
        true,
      )
    })

    // The host validates arguments before execute runs, so a required
    // `project` used to reject every call that meant to use the configured
    // project. The registered schema makes it optional, and the routing it
    // enables is only real if a live write lands in the right folder.
    it("routes a call without project to the configured project", async () => {
      const { client, projectName, projectPath, workspaceDir, env } =
        getHarness()
      const secondName = `${projectName}-second`
      const secondPath = join(workspaceDir, "memory-second")
      await mkdir(secondPath, { recursive: true })
      await execFileAsync(BM_BIN, ["project", "add", secondName, secondPath], {
        env,
        timeout: 30_000,
      })

      const tools = new Map<
        string,
        (
          id: string,
          params: Record<string, unknown>,
        ) => Promise<{ content: Array<{ text: string }>; details: any }>
      >()
      const api = {
        registerTool: (tool: { name: string; execute: any }) => {
          tools.set(tool.name, tool.execute)
        },
      } as unknown as OpenClawPluginApi
      registerBmTools(api, client)
      const call = async (name: string, params: Record<string, unknown>) => {
        const execute = tools.get(name)
        if (!execute) throw new Error(`tool ${name} was not registered`)
        return execute("integration", params)
      }

      const routed = await call("bm_write", {
        title: "Default Routed",
        content: "Landed in the configured project.",
        directory: "routing",
      })
      expect(routed.details.error).toBeUndefined()
      await waitForFile(resolve(projectPath, routed.details.file_path), true)

      const explicit = await call("bm_write", {
        title: "Explicit Routed",
        content: "Landed in the second project.",
        directory: "routing",
        // Named project: the plugin fills nothing in and the server routes it.
        project: secondName,
      })
      expect(explicit.details.error).toBeUndefined()
      await waitForFile(resolve(secondPath, explicit.details.file_path), true)
      expect(existsSync(resolve(projectPath, explicit.details.file_path))).toBe(
        false,
      )
    })

    // Regression (#1988): the harness project is stored at <workspace>/memory,
    // and BM 1.0 refuses a same-name create at the workspace root (#1846).
    describe("startup against a project stored at another folder", () => {
      async function startAtWorkspaceRoot(
        adoptExistingProject: boolean,
      ): Promise<BmClient> {
        const { projectName, workspaceDir, env } = getHarness()
        const client = new BmClient(BM_BIN, projectName)
        await client.start({
          cwd: workspaceDir,
          env,
          projectPath: workspaceDir,
          adoptExistingProject,
        })
        return client
      }

      it("adopts the stored folder when projectPath is the default", async () => {
        const { projectPath } = getHarness()
        const client = await startAtWorkspaceRoot(true)
        try {
          expect(client.projectUnavailableReason()).toBeNull()

          const created = await client.writeNote(
            "Adopted Project Note",
            "Written after adopting the stored project.",
            "adopted",
          )
          await waitForFile(resolve(projectPath, created.file_path), true)
          await client.deleteNote("adopted/adopted-project-note")
        } finally {
          await client.stop()
        }
      })

      it("reports the refusal for a configured path but still lists projects", async () => {
        const { projectName, projectPath } = getHarness()
        const client = await startAtWorkspaceRoot(false)
        try {
          expect(client.projectUnavailableReason()).toContain("ALREADY_EXISTS")

          const listed = (await client.listProjects()).find(
            (project) => project.name === projectName,
          )
          expect(listed?.path).toBe(projectPath)

          await expect(client.recentActivity("7d")).rejects.toThrow(
            "ALREADY_EXISTS",
          )
        } finally {
          await client.stop()
        }
      })
    })
  })
}
