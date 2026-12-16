/**
 * Register the Basic Memory tools from the committed contract.
 *
 * Every tool is one `api.registerTool` over the server's own JSON Schema, and
 * every call is forwarded to the running `bm mcp` session unchanged. The plugin
 * adds two things only: the configured project when the caller named no scope,
 * and a rendered text for the tools whose output an agent reads.
 */

import { Type } from "@sinclair/typebox"
import type { OpenClawPluginApi } from "openclaw/plugin-sdk/plugin-entry"
import {
  type BmClient,
  describeNoteError,
  describeToolError,
  readToolRefusal,
} from "../bm-client.ts"
import { log } from "../logger.ts"
import { BM_TOOL_CONTRACT, type BmToolSpec } from "./contract.generated.ts"
import { renderBmToolResult } from "./render.ts"

const DEFAULT_OUTPUT_FORMAT = "json"

interface ToolContent {
  type: "text"
  text: string
}

export interface BmToolResponse {
  content: ToolContent[]
  details: unknown
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value)
}

/**
 * The arguments to forward for one call.
 *
 * Trigger: a tool whose schema declares `project`, called with no scope.
 * Why: Core's one-project tools require an explicit project, and the plugin's
 *   configured project is the natural default; a multi-project search, though,
 *   refuses `project` alongside `projects` or `all_projects`, so those calls are
 *   forwarded exactly as the caller wrote them.
 * Outcome: the call names the plugin's project unless the caller named a scope.
 */
export function buildToolArgs(
  spec: BmToolSpec,
  params: Record<string, unknown>,
  defaultProject: string,
): Record<string, unknown> {
  const args: Record<string, unknown> = {}
  for (const [key, value] of Object.entries(params ?? {})) {
    if (value !== undefined) args[key] = value
  }

  const properties = isRecord(spec.inputSchema.properties)
    ? spec.inputSchema.properties
    : {}
  const namesAnotherScope = Boolean(args.projects) || args.all_projects === true

  if ("project" in properties && args.project == null && !namesAnotherScope) {
    args.project = defaultProject
  }
  // JSON is the structured payload the plugin renders from; a caller that asks
  // for text gets the server's text unchanged.
  if ("output_format" in properties && args.output_format === undefined) {
    args.output_format = DEFAULT_OUTPUT_FORMAT
  }

  return args
}

/**
 * The failure text and details for one refused call.
 *
 * Core answers a refused call with a JSON refusal (`{error, message, try_instead}`),
 * so the recovery hint the server wrote is the hint the agent should read; the
 * plugin only adds what a refused write needs in words when the server named no
 * next call.
 */
export function bmToolErrorResponse(
  name: string,
  err: unknown,
): BmToolResponse {
  const refusal = readToolRefusal(err)
  const reason = describeNoteError(err)

  if (refusal?.code === "ALREADY_EXISTS") {
    const text = [
      `${name} failed: ${reason}`,
      refusal.tryInstead ?? "",
      "Use bm_edit for an incremental change, or bm_write with overwrite=true and expected_checksum to replace the revision you read.",
    ].filter(Boolean)
    return {
      content: [{ type: "text", text: text.join("\n\n") }],
      details: { error: "note_already_exists" },
    }
  }

  if (refusal?.code === "REVISION_CONFLICT") {
    const text = [
      `${name} failed: ${reason}`,
      refusal.tryInstead ?? "",
      "Read the note again, confirm it should still be replaced, then retry with the new checksum as expected_checksum.",
    ].filter(Boolean)
    return {
      content: [{ type: "text", text: text.join("\n\n") }],
      details: { error: "note_revision_conflict" },
    }
  }

  // Every other failure reports the server's own reason, and says plainly when
  // the note is missing: an agent that only sees "not found" hunts the wrong
  // problem. A refusal's suggested call is part of that reason.
  const text = [`${name} failed: ${reason}`]
  if (refusal?.tryInstead) text.push(`Try: ${refusal.tryInstead}`)
  return {
    content: [{ type: "text", text: text.join("\n\n") }],
    details: { error: `${name}_failed`, reason: describeToolError(err) },
  }
}

/** Run one contract tool for a tool call. Exported so tests drive the real path. */
export async function executeBmTool(
  client: BmClient,
  spec: BmToolSpec,
  params: Record<string, unknown>,
): Promise<BmToolResponse> {
  const args = buildToolArgs(spec, params, client.getProject())
  log.debug(`${spec.name}: ${JSON.stringify(args)}`)

  try {
    const payload = await client.callBmTool(spec.name, args)
    return {
      content: [{ type: "text", text: renderBmToolResult(spec.name, payload) }],
      details: payload,
    }
  } catch (err) {
    log.error(`${spec.name} failed`, err)
    return bmToolErrorResponse(spec.name, err)
  }
}

export function registerBmTools(
  api: OpenClawPluginApi,
  client: BmClient,
): void {
  for (const spec of BM_TOOL_CONTRACT) {
    api.registerTool(
      {
        name: spec.name,
        label: spec.title ?? spec.name,
        description: spec.description,
        // The contract is the server's JSON Schema; Type.Unsafe hands it over
        // without a second, hand-written schema to drift from it.
        parameters: Type.Unsafe(spec.inputSchema),
        async execute(_toolCallId: string, params: Record<string, unknown>) {
          return executeBmTool(client, spec, params)
        },
      },
      { name: spec.name },
    )
  }
}
