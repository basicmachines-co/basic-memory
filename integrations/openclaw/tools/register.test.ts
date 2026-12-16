/**
 * The forwarding layer: what the plugin registers, and what it sends for one
 * call. These drive the real handler the host would invoke.
 */

import { describe, expect, it, jest } from "bun:test"
import type { OpenClawPluginApi } from "openclaw/plugin-sdk/plugin-entry"
import { type BmClient, BmToolError } from "../bm-client.ts"
import { BM_TOOL_CONTRACT } from "./contract.generated.ts"
import { buildToolArgs, executeBmTool, registerBmTools } from "./register.ts"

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
      // Type.Unsafe hands the schema over unchanged.
      expect(tool.parameters).toMatchObject(contract.inputSchema)
    }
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
