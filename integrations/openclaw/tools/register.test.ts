/**
 * The forwarding layer: what the plugin registers, and what it sends for one
 * call. These drive the real handler the host would invoke.
 */

import { describe, expect, it, jest } from "bun:test"
import type { OpenClawPluginApi } from "openclaw/plugin-sdk/plugin-entry"
import { type BmClient, BmToolError } from "../bm-client.ts"
import { initLogger, type LoggerBackend } from "../logger.ts"
import { BM_TOOL_CONTRACT } from "./contract.generated.ts"
import {
  buildToolArgs,
  executeBmTool,
  registerBmTools,
  registrationSchema,
} from "./register.ts"

const DEFAULT_PROJECT = "plugin-project"
const SERVER_PROJECT_NOTE = "a server-side note"

interface RegisteredTool {
  name: string
  label: string
  description: string
  parameters: unknown
  execute: (id: string, params: Record<string, unknown>) => Promise<unknown>
}

function fakeApi(): { api: OpenClawPluginApi; tools: RegisteredTool[] } {
  const tools: RegisteredTool[] = []
  const api = {
    registerTool: (tool: RegisteredTool, _opts?: { name?: string }) => {
      tools.push(tool)
    },
  } as unknown as OpenClawPluginApi
  return { api, tools }
}

function fakeClient(callBmTool: jest.Mock): BmClient {
  return {
    getProject: () => DEFAULT_PROJECT,
    callBmTool,
  } as unknown as BmClient
}

function specNamed(name: string) {
  const found = BM_TOOL_CONTRACT.find((tool) => tool.name === name)
  if (!found) throw new Error(`${name} is not in the contract`)
  return found
}

async function callTool(name: string, params: Record<string, unknown>) {
  const callBmTool = jest.fn().mockResolvedValue({ ok: true })
  const result = await executeBmTool(
    fakeClient(callBmTool),
    specNamed(name),
    params,
  )
  const [toolName, args] = callBmTool.mock.calls[0] as [
    string,
    Record<string, unknown>,
  ]
  return { toolName, args, result }
}

describe("registerBmTools", () => {
  it("registers every contract tool once, from the server's own schema", () => {
    const { api, tools } = fakeApi()
    registerBmTools(api, fakeClient(jest.fn()))

    expect(tools).toHaveLength(15)
    expect(tools.map((tool) => tool.name)).toEqual(
      BM_TOOL_CONTRACT.map((tool) => tool.name),
    )
    for (const [index, tool] of tools.entries()) {
      const contract = BM_TOOL_CONTRACT[index]
      expect(tool.description).toBe(contract.description)
      expect(tool.label).toBe(contract.title ?? contract.name)
      // Type.Unsafe hands the schema over as the host validates it: the
      // server's schema with `project` no longer required.
      expect(tool.parameters).toMatchObject(registrationSchema(contract))
      expect((tool.parameters as { required?: string[] }).required).toEqual(
        registrationSchema(contract).required,
      )
      expect(
        (tool.parameters as { required?: string[] }).required ?? [],
      ).not.toContain("project")
    }
  })

  it("keeps project declared but optional, and the contract untouched", () => {
    const upstreamRequired = (name: string) =>
      (specNamed(name).inputSchema.required ?? []) as string[]

    for (const spec of BM_TOOL_CONTRACT) {
      const required = upstreamRequired(spec.name)
      if (!required.includes("project")) continue

      // The contract is the server's own schema and keeps `project` required.
      expect(spec.inputSchema.required).toContain("project")
      // The host validates against the same schema minus that one requirement.
      const registered = registrationSchema(spec).required as string[]
      expect(registered).not.toContain("project")
      expect(registered).toEqual(required.filter((name) => name !== "project"))
    }

    // Every argument the tool genuinely needs survives the filter.
    expect(registrationSchema(specNamed("bm_read")).required).toContain(
      "identifier",
    )
    expect(registrationSchema(specNamed("bm_write")).required).toContain(
      "content",
    )
    expect(registrationSchema(specNamed("bm_edit")).required).toEqual([
      "identifier",
      "command",
    ])
    expect(registrationSchema(specNamed("bm_move")).required).toContain(
      "destination",
    )
    expect(registrationSchema(specNamed("bm_schema_infer")).required).toContain(
      "note_type",
    )
    // A tool without `project` in its schema is registered unchanged.
    expect(registrationSchema(specNamed("bm_search"))).toEqual(
      specNamed("bm_search").inputSchema,
    )
  })

  it("validates a call that leaves project to the plugin", () => {
    // The host validates against this schema. `provideProject` is what the
    // plugin fills in, so a call naming only the tool's own arguments is valid
    // and a call naming none of them is not.
    const { api, tools } = fakeApi()
    registerBmTools(api, fakeClient(jest.fn()))
    const read = tools.find((tool) => tool.name === "bm_read")
    const schema = read?.parameters as {
      required?: string[]
      properties?: Record<string, unknown>
    }

    expect(schema.required).toEqual(["identifier"])
    expect(schema.properties).toHaveProperty("identifier")
    expect(schema.properties).toHaveProperty("project")
    expect(schema.required).not.toContain("project")
  })

  it("forwards the caller's arguments unchanged", async () => {
    const { toolName, args } = await callTool("bm_read", {
      identifier: "notes/a",
    })
    expect(toolName).toBe("bm_read")
    expect(args).toEqual({
      identifier: "notes/a",
      output_format: "json",
      project: DEFAULT_PROJECT,
    })
  })

  it("drops undefined arguments instead of sending them", () => {
    const args = buildToolArgs(
      specNamed("bm_read"),
      { identifier: "notes/a", since: undefined },
      DEFAULT_PROJECT,
    )
    expect("since" in args).toBe(false)
  })

  it("injects the configured project when the caller named no scope", () => {
    expect(
      buildToolArgs(
        specNamed("bm_observations"),
        { query: "x" },
        DEFAULT_PROJECT,
      ),
    ).toEqual({ query: "x", output_format: "json", project: DEFAULT_PROJECT })
  })

  it("keeps an explicit project", async () => {
    const { args } = await callTool("bm_read", {
      identifier: "notes/a",
      project: "other-project",
    })
    expect(args.project).toBe("other-project")
  })

  it("never injects a project alongside a multi-project search", () => {
    const base = specNamed("bm_search")
    expect(buildToolArgs(base, { query: "x" }, DEFAULT_PROJECT).project).toBe(
      DEFAULT_PROJECT,
    )
    expect(
      buildToolArgs(
        base,
        { query: "x", projects: ["a", "b"] },
        DEFAULT_PROJECT,
      ),
    ).toEqual({ query: "x", projects: ["a", "b"], output_format: "json" })
    expect(
      buildToolArgs(base, { query: "x", all_projects: true }, DEFAULT_PROJECT),
    ).toEqual({ query: "x", all_projects: true, output_format: "json" })
  })

  it("never injects a project into a tool whose schema has none", async () => {
    const { toolName, args } = await callTool("bm_project_list", {})
    expect(toolName).toBe("bm_project_list")
    expect(args).toEqual({ output_format: "json" })
  })

  it("defaults output_format to json and keeps a caller's choice", () => {
    expect(
      buildToolArgs(specNamed("bm_read"), { identifier: "a" }, "p")
        .output_format,
    ).toBe("json")
    expect(
      buildToolArgs(
        specNamed("bm_read"),
        { identifier: "a", output_format: "text" },
        "p",
      ).output_format,
    ).toBe("text")
  })

  it("returns the rendered text beside the payload", async () => {
    const callBmTool = jest.fn().mockResolvedValue({
      title: "a",
      permalink: "notes/a",
      file_path: "notes/a.md",
      content: "body",
      checksum: "abc123",
    })
    const result = (await executeBmTool(
      fakeClient(callBmTool),
      specNamed("bm_read"),
      { identifier: "notes/a" },
    )) as {
      content: Array<{ type: string; text: string }>
      details: Record<string, unknown>
    }

    expect(result.content[0].type).toBe("text")
    expect(result.content[0].text).toBe("body\n\nChecksum: abc123")
    expect(result.details.checksum).toBe("abc123")
  })

  it("renders a checklist read as items with their counts", async () => {
    const callBmTool = jest.fn().mockResolvedValue({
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
    const result = (await executeBmTool(
      fakeClient(callBmTool),
      specNamed("bm_read"),
      { identifier: "plans/Release Checklist.md", checklists_only: true },
    )) as { content: Array<{ type: string; text: string }> }

    expect(callBmTool).toHaveBeenCalledWith("bm_read", {
      identifier: "plans/Release Checklist.md",
      checklists_only: true,
      output_format: "json",
      project: DEFAULT_PROJECT,
    })
    expect(result.content[0].text).toContain("- [x] Publish")
    expect(result.content[0].text).toContain("Checklists: 3 total, 1 completed")
  })

  it("forwards include_summaries to bm_context", async () => {
    const { toolName, args } = await callTool("bm_context", {
      identifier: "notes/a",
      include_summaries: true,
    })
    expect(toolName).toBe("bm_context")
    expect(args).toEqual({
      identifier: "notes/a",
      include_summaries: true,
      output_format: "json",
      project: DEFAULT_PROJECT,
    })
  })
})

describe("tool failures", () => {
  it("explains that a missing note does not exist", async () => {
    const callBmTool = jest
      .fn()
      .mockRejectedValue(
        new BmToolError(
          "bm_read",
          JSON.stringify({ error: "NOT_FOUND", message: "Missing note" }),
        ),
      )
    const result = (await executeBmTool(
      fakeClient(callBmTool),
      specNamed("bm_read"),
      {
        identifier: "notes/gone",
      },
    )) as { content: Array<{ text: string }>; details: Record<string, unknown> }

    expect(result.content[0].text).toContain("it does not exist.")
    expect(result.details.error).toBe("bm_read_failed")
  })

  it("keeps the write hints for an existing note", async () => {
    // A refusal is what callBmTool throws; the plugin reads the server's own
    // recovery hint from it.
    const callBmTool = jest.fn().mockRejectedValue(
      new BmToolError(
        "bm_write",
        JSON.stringify({
          error: "ALREADY_EXISTS",
          message: "A note already exists at 'd/X.md'. Nothing was written.",
          try_instead: 'bm_read(identifier="d/X")',
        }),
      ),
    )
    const result = (await executeBmTool(
      fakeClient(callBmTool),
      specNamed("bm_write"),
      { title: "X", directory: "d", content: "x", overwrite: false },
    )) as { content: Array<{ text: string }>; details: Record<string, unknown> }

    expect(result.content[0].text).toContain('bm_read(identifier="d/X")')
    expect(result.content[0].text).toContain("bm_edit")
    expect(result.content[0].text).toContain("expected_checksum")
    expect(result.details.error).toBe("note_already_exists")
  })

  it("keeps the revision-conflict hints", async () => {
    const callBmTool = jest.fn().mockRejectedValue(
      new BmToolError(
        "bm_edit",
        JSON.stringify({
          error: "REVISION_CONFLICT",
          message: "Note changed since checksum abc was captured",
          try_instead: 'bm_read(identifier="notes/a")',
        }),
      ),
    )
    const result = (await executeBmTool(
      fakeClient(callBmTool),
      specNamed("bm_edit"),
      { identifier: "notes/a", command: "append", content: "x" },
    )) as { content: Array<{ text: string }>; details: Record<string, unknown> }

    expect(result.content[0].text).toContain("checksum")
    expect(result.content[0].text).toContain('bm_read(identifier="notes/a")')
    expect(result.details.error).toBe("note_revision_conflict")
  })

  it("carries the structured refusal of a duplicate write", async () => {
    // The 1.0 payload names no permalink field on a refusal, so the details
    // carry the server's own message and the title the caller asked for.
    const callBmTool = jest.fn().mockRejectedValue(
      new BmToolError(
        "bm_write",
        JSON.stringify({
          error: "ALREADY_EXISTS",
          message: "A note already exists at 'd/X.md'. Nothing was written.",
          try_instead: 'bm_read(identifier="d/X", output_format="json")',
        }),
      ),
    )
    const result = (await executeBmTool(
      fakeClient(callBmTool),
      specNamed("bm_write"),
      {
        title: "X",
        directory: "d",
        content: "a different body",
        overwrite: false,
      },
    )) as { content: Array<{ text: string }>; details: Record<string, unknown> }

    expect(result.details).toMatchObject({
      error: "note_already_exists",
      message: "A note already exists at 'd/X.md'. Nothing was written.",
      permalink: "",
    })
    expect(result.content[0].text).toContain("Nothing was written.")
    expect(result.content[0].text).toContain("bm_edit")
    expect(result.content[0].text).toContain("expected_checksum")
  })

  it("carries the current checksum of a revision conflict", async () => {
    const callBmTool = jest.fn().mockRejectedValue(
      new BmToolError(
        "bm_write",
        JSON.stringify({
          error: "REVISION_CONFLICT",
          message:
            "'d/X' changed since you read it (current checksum abc123abc123). Nothing was written.",
          try_instead: 'bm_read(identifier="d/X")',
        }),
      ),
    )
    const result = (await executeBmTool(
      fakeClient(callBmTool),
      specNamed("bm_write"),
      {
        title: "X",
        directory: "d",
        content: "a different body",
        overwrite: true,
      },
    )) as { content: Array<{ text: string }>; details: Record<string, unknown> }

    expect(result.details).toMatchObject({
      error: "note_revision_conflict",
      permalink: null,
      // The 1.0 refusal puts the revision in the message, not a field.
      current_checksum: "abc123abc123",
    })
    expect(result.content[0].text).toContain("Read the note again")
  })

  it("never writes a note body to the debug log", async () => {
    const body = `secret note body ${"x".repeat(500)}`
    const lines: string[] = []
    const capture: LoggerBackend = {
      info: (msg: string) => lines.push(msg),
      warn: (msg: string) => lines.push(msg),
      error: (msg: string) => lines.push(msg),
      debug: (msg: string) => lines.push(msg),
    }
    initLogger(capture, true)
    try {
      const callBmTool = jest.fn().mockResolvedValue({
        title: "Log",
        permalink: "log/log",
        file_path: "log/log.md",
      })
      await executeBmTool(fakeClient(callBmTool), specNamed("bm_write"), {
        title: "Log",
        directory: "log",
        content: body,
      })
    } finally {
      initLogger({ info() {}, warn() {}, error() {}, debug() {} }, false)
    }

    const debugLines = lines.filter((line) => line.includes("[debug]"))
    expect(debugLines.length).toBeGreaterThan(0)
    for (const line of debugLines) {
      expect(line).not.toContain("secret note body")
      expect(line).not.toContain("xxxx")
      expect(line).toContain(`<${body.length} chars>`)
    }
  })

  it("keeps a move onto an occupied path a move failure", async () => {
    // bm_move answers ALREADY_EXISTS for an occupied destination; the write
    // repair (overwrite the file) would replace what the caller is moving onto.
    const callBmTool = jest.fn().mockRejectedValue(
      new BmToolError(
        "bm_move",
        JSON.stringify({
          error: "ALREADY_EXISTS",
          message:
            "Destination 'archive/b.md' already exists. Nothing was moved.",
          try_instead: 'bm_read(identifier="archive/b", output_format="json")',
        }),
      ),
    )
    const result = (await executeBmTool(
      fakeClient(callBmTool),
      specNamed("bm_move"),
      { identifier: "notes/a", destination: "archive/b.md" },
    )) as { content: Array<{ text: string }>; details: Record<string, unknown> }

    expect(result.details.error).toBe("bm_move_failed")
    expect(result.content[0].text).toContain("Nothing was moved.")
    expect(result.content[0].text).toContain(
      'Try: bm_read(identifier="archive/b", output_format="json")',
    )
    expect(result.content[0].text).not.toContain("overwrite=true")
    expect(result.content[0].text).not.toContain("bm_edit")
  })

  it("names the tool that failed for any other error", async () => {
    const callBmTool = jest
      .fn()
      .mockRejectedValue(new Error("database is locked"))
    const result = (await executeBmTool(
      fakeClient(callBmTool),
      specNamed("bm_search"),
      { query: SERVER_PROJECT_NOTE },
    )) as { content: Array<{ text: string }>; details: Record<string, unknown> }

    expect(result.content[0].text).toStartWith("bm_search failed: ")
    expect(result.content[0].text).toContain("database is locked")
    expect(result.details.error).toBe("bm_search_failed")
  })
})
