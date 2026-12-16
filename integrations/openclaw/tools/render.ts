/**
 * The text a tool call shows the agent, keyed by canonical tool name.
 *
 * Most results are forwarded JSON, and the plugin adds nothing: the server's own
 * structured payload already says what happened. The tools below are the ones
 * whose text the plugin curates — a short confirmation an agent can quote, or
 * a compact list instead of a page of JSON.
 */

import {
  type ContextResult,
  type ProjectListResult,
  type SchemaValidationResult,
  type SearchResult,
  searchResultText,
} from "../bm-client.ts"

// Long enough to show a whole captured conversation turn from the matched
// chunk, short enough that ten results stay readable.
const MAX_PREVIEW_CHARS = 500

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value)
}

function asString(value: unknown): string | null {
  return typeof value === "string" ? value : null
}

function recordsOf(value: unknown): Record<string, unknown>[] | null {
  if (!Array.isArray(value)) return null
  return value.every(isRecord) ? (value as Record<string, unknown>[]) : null
}

function prettyJson(payload: unknown): string {
  return JSON.stringify(payload, null, 2)
}

function preview(text: string): string {
  return text.length > MAX_PREVIEW_CHARS
    ? `${text.slice(0, MAX_PREVIEW_CHARS)}...`
    : text
}

// --- Search ---

/**
 * The matching lines of a `lines` search.
 *
 * A lines hit carries `windows` (each with its own `content`) and match counts
 * instead of the note body, so without this every hit would preview as nothing.
 */
function linesPreview(row: Record<string, unknown>): string | null {
  const windows = recordsOf(row.windows)
  if (windows === null || windows.length === 0) return null

  const blocks = windows.map((window) => {
    const content = asString(window.content) ?? ""
    const start =
      typeof window.start_line === "number" ? window.start_line : null
    const end = typeof window.end_line === "number" ? window.end_line : null
    const label =
      start !== null && end !== null ? `   lines ${start}-${end}:\n` : ""
    const lines = content
      .split("\n")
      .filter((line) => line.trim().length > 0)
      .map((line) => `     ${line}`)
      .join("\n")
    return `${label}${lines}`
  })

  const matchCount =
    typeof row.match_count === "number" ? row.match_count : null
  const heading =
    matchCount !== null
      ? `   ${matchCount} matching line${matchCount === 1 ? "" : "s"}`
      : "   matching lines"
  return [heading, ...blocks].join("\n")
}

function searchText(payload: Record<string, unknown>): string {
  const results = recordsOf(payload.results)
  if (results === null) return prettyJson(payload)

  const guidance = asString(payload.guidance)
  if (results.length === 0) {
    return guidance
      ? `No matching notes found in the knowledge graph.\n\n${guidance}`
      : "No matching notes found in the knowledge graph."
  }

  const rows = results
    .map((row, index) => {
      const result = row as unknown as SearchResult
      const score =
        typeof result.score === "number"
          ? ` (score ${result.score.toFixed(2)})`
          : ""
      const body =
        linesPreview(row) ?? `   ${preview(searchResultText(result))}`
      return `${index + 1}. **${result.title}**${score}\n${body}`
    })
    .join("\n\n")

  const more = nextPageHint(payload, "results")
  return `Found ${results.length} notes:\n\n${rows}${more}`
}

// --- Notes ---

function readText(payload: Record<string, unknown>): string {
  const content = asString(payload.content)
  if (content === null) return prettyJson(payload)
  // The checksum identifies the revision just read; the model sees only
  // `content`, so it has to travel in the text to reach a guarded write.
  const checksum = asString(payload.checksum)
  return checksum ? `${content}\n\nChecksum: ${checksum}` : content
}

function writeText(payload: Record<string, unknown>): string {
  const title = asString(payload.title)
  const permalink = asString(payload.permalink)
  const filePath = asString(payload.file_path)
  if (!title || !filePath) return prettyJson(payload)

  const checksum = asString(payload.checksum)
  // The agent is told to cite permalink and file_path, so both belong in the
  // text it reads, not only in details.
  const lines = [
    `Note saved: ${title}${permalink ? ` (${permalink})` : ""}`,
    `File: ${filePath}`,
  ]
  if (checksum) lines.push(`Checksum: ${checksum}`)
  return lines.join("\n")
}

function editText(payload: Record<string, unknown>): string {
  const title = asString(payload.title)
  const permalink = asString(payload.permalink)
  const filePath = asString(payload.file_path)
  if (!title || !filePath) return prettyJson(payload)

  const heading = `Note updated: ${title}${permalink ? ` (${permalink})` : ""}`
  const checksum = asString(payload.checksum)
  const lines = [heading, `File: ${filePath}`]
  if (checksum) lines.push(`Checksum: ${checksum}`)
  return lines.join("\n")
}

function moveText(payload: Record<string, unknown>): string {
  // A folder move reports the folders; a note move reports the note's paths.
  const destination = asString(payload.destination)
  const sourcePath = asString(payload.path)
  if (destination) {
    const total =
      typeof payload.total_files === "number" ? payload.total_files : null
    const suffix =
      total === null ? "" : ` (${total} file${total === 1 ? "" : "s"})`
    return `Moved: ${sourcePath ?? "(folder)"} → ${destination}${suffix}`
  }

  const filePath = asString(payload.file_path)
  if (!filePath) return prettyJson(payload)
  const previous = asString(payload.previous_file_path)
  return previous ? `Moved: ${previous} → ${filePath}` : `Moved: ${filePath}`
}

function deleteText(payload: Record<string, unknown>): string {
  const title = asString(payload.title)
  const filePath = asString(payload.file_path)
  if (!title || !filePath) return prettyJson(payload)
  return `Deleted: ${title} (${filePath})`
}

function contextText(payload: Record<string, unknown>): string {
  const context = payload as unknown as ContextResult
  if (!Array.isArray(context.results) || context.results.length === 0) {
    return "No context found."
  }

  const sections: string[] = []
  for (const result of context.results) {
    const primary = result.primary_result
    sections.push(`## ${primary.title}\n${primary.content}`)

    // The note body already contains its observations as "- [category] text"
    // lines, so listing them again doubled the output. Only observations
    // missing from the shown body (for example when the server truncates a long
    // note) are listed.
    const unseen = (result.observations ?? []).filter(
      (o) => !primary.content?.includes(`[${o.category}] ${o.content}`),
    )
    if (unseen.length > 0) {
      const obs = unseen.map((o) => `- [${o.category}] ${o.content}`).join("\n")
      sections.push(`### Observations\n${obs}`)
    }

    if (result.related_results?.length > 0) {
      const rels = result.related_results
        .map((r) => {
          if (r.type === "relation") {
            return r.to_entity
              ? `- ${r.relation_type} → **${r.to_entity}**`
              : `- ${r.relation_type} → **${r.to_name ?? "unknown"}** (no note yet)`
          }
          const label = r.relation_type
            ? `${r.relation_type} → **${r.title}**`
            : `**${r.title}**`
          return r.permalink ? `- ${label} (${r.permalink})` : `- ${label}`
        })
        .join("\n")
      sections.push(`### Related\n${rels}`)
    }
  }

  return sections.join("\n\n")
}

// --- Observations and listings ---

function observationsText(payload: Record<string, unknown>): string {
  const observations = recordsOf(payload.observations)
  if (observations === null) return prettyJson(payload)
  if (observations.length === 0) return "No observations found."

  const rows = observations.map((observation) => {
    const category = asString(observation.category) ?? "observation"
    const content = asString(observation.content) ?? ""
    const filePath = asString(observation.file_path)
    const score =
      typeof observation.score === "number"
        ? ` (score ${observation.score.toFixed(4)})`
        : ""
    const where = filePath ? ` — ${filePath}` : ""
    return `- [${category}]${score} ${content}${where}`
  })
  const nextCursor = asString(payload.next_cursor)
  const truncated = payload.truncated === true
  // A truncated page carries the cursor that reads on; without it in the text
  // the agent cannot see that there is more.
  const more = nextCursor
    ? `\n\nMore observations are available: pass cursor="${nextCursor}" to continue.`
    : truncated
      ? "\n\nMore observations are available."
      : ""
  return `${rows.join("\n")}${more}`
}

/** The page window a page-shaped payload reports, when it reports one. */
function pageWindow(payload: Record<string, unknown>): string {
  const page = typeof payload.page === "number" ? payload.page : null
  const pageSize =
    typeof payload.page_size === "number" ? payload.page_size : null
  if (page === null || pageSize === null) return ""
  return ` (page ${page}, ${pageSize} per page)`
}

/** "Found 10 of 30 entries (page 1, 10 per page):" */
function pagedHeading(
  noun: string,
  shown: number,
  payload: Record<string, unknown>,
): string {
  const total = typeof payload.total === "number" ? payload.total : null
  const window = pageWindow(payload)
  return total !== null && total !== shown
    ? `Found ${shown} of ${total} ${noun}${window}:`
    : `Found ${shown} ${noun}${window}:`
}

/** The next page's request, so a bounded page never looks like the whole set. */
function nextPageHint(payload: Record<string, unknown>, noun: string): string {
  if (payload.has_more !== true) return ""
  // bm_search names the page `current_page`; the listing tools call it `page`.
  const page =
    typeof payload.current_page === "number"
      ? payload.current_page
      : typeof payload.page === "number"
        ? payload.page
        : 1
  return `\n\nMore ${noun} are available: pass page=${page + 1} to see the next page.`
}

function nodesText(
  nodes: Record<string, unknown>[],
  heading: string,
): string | null {
  const rows: string[] = []
  for (const node of nodes) {
    const name = asString(node.name)
    if (!name) return null
    const type = asString(node.type)
    const path = asString(node.file_path)
    const suffix = path && path !== name ? ` (${path})` : ""
    rows.push(`- ${name}${type ? ` [${type}]` : ""}${suffix}`)
  }
  return `${heading}\n\n${rows.join("\n")}`
}

function listingText(payload: Record<string, unknown>): string {
  const nodes = recordsOf(payload.nodes)
  if (nodes === null) return prettyJson(payload)
  if (nodes.length === 0) return "No entries found."
  const body = nodesText(nodes, pagedHeading("entries", nodes.length, payload))
  return (body ?? prettyJson(payload)) + nextPageHint(payload, "entries")
}

function findText(payload: Record<string, unknown>): string {
  const hits = recordsOf(payload.results)
  if (hits !== null) {
    if (hits.length === 0) return "No matching files found."
    const body = nodesText(hits, pagedHeading("files", hits.length, payload))
    return (body ?? prettyJson(payload)) + nextPageHint(payload, "files")
  }
  return listingText(payload)
}

function recentText(payload: Record<string, unknown>): string {
  const rows = recordsOf(payload.results)
  if (rows === null) return prettyJson(payload)
  const guidance = asString(payload.guidance)
  if (rows.length === 0) {
    return guidance ? `No recent changes.\n\n${guidance}` : "No recent changes."
  }

  const lines: string[] = []
  for (const row of rows) {
    const title = asString(row.title)
    const filePath = asString(row.file_path)
    const createdAt = asString(row.created_at)
    if (!title || !filePath) return prettyJson(payload)
    const when = createdAt ? ` — ${createdAt}` : ""
    lines.push(`- **${title}** (${filePath})${when}`)
  }
  const more = nextPageHint(payload, "changes")
  return `${lines.join("\n")}${more}`
}

// --- Projects and schemas ---

function normalizeProject(project: ProjectListResult) {
  return {
    name: project.name,
    external_id: project.external_id ?? null,
    qualified_name: project.qualified_name ?? null,
    source: project.source ?? null,
    path: project.path,
    display_name: project.display_name ?? null,
    is_private: project.is_private === true,
    is_default: project.is_default === true || project.isDefault === true,
    workspace_name: project.workspace_name ?? null,
    workspace_slug: project.workspace_slug ?? null,
    workspace_type: project.workspace_type ?? null,
    workspace_tenant_id: project.workspace_tenant_id ?? null,
  }
}

function projectListText(payload: Record<string, unknown>): string {
  const projects = recordsOf(payload.projects)
  if (projects === null) return prettyJson(payload)
  if (projects.length === 0) return "No Basic Memory projects found."

  const text = projects
    .map((row) => normalizeProject(row as unknown as ProjectListResult))
    .map((project, index) => {
      const defaultSuffix = project.is_default ? " (default)" : ""
      const lines = [
        `${index + 1}. **${project.name}**${defaultSuffix}`,
        project.external_id ? `   ID: ${project.external_id}` : null,
        project.source ? `   Source: ${project.source}` : null,
        `   Path: ${project.path}`,
        `   Private: ${project.is_private}`,
        project.display_name
          ? `   Display Name: ${project.display_name}`
          : null,
        project.qualified_name
          ? `   Qualified Name: ${project.qualified_name}`
          : null,
      ]
      return lines.filter((line) => line !== null).join("\n")
    })
    .join("\n\n")

  return `Found ${projects.length} project(s):\n\n${text}`
}

function schemaValidateText(payload: Record<string, unknown>): string {
  const error = asString(payload.error)
  if (error) return error

  const result = payload as unknown as SchemaValidationResult
  const lines: string[] = []
  if (result.note_type) {
    lines.push(`**Type:** ${result.note_type}`)
  }
  lines.push(
    `**Notes:** ${result.total_notes ?? 0} | **Valid:** ${result.valid_count ?? 0} | **Warnings:** ${result.warning_count ?? 0} | **Errors:** ${result.error_count ?? 0}`,
  )

  if (result.results && result.results.length > 0) {
    lines.push("")
    for (const row of result.results) {
      // passed is true when there are no errors; warnings still pass.
      const status = row.passed ? "valid" : "invalid"
      lines.push(`- **${row.note_identifier}** — ${status}`)
      for (const warning of row.warnings) {
        lines.push(`  - warning: ${warning}`)
      }
      for (const failure of row.errors) {
        lines.push(`  - error: ${failure}`)
      }
    }
  }

  return lines.join("\n")
}

// --- Rendering ---

const RENDERERS: Record<string, (payload: Record<string, unknown>) => string> =
  {
    bm_search: searchText,
    bm_read: readText,
    bm_write: writeText,
    bm_edit: editText,
    bm_move: moveText,
    bm_delete: deleteText,
    bm_list: listingText,
    bm_find: findText,
    bm_observations: observationsText,
    bm_context: contextText,
    bm_recent: recentText,
    bm_project_list: projectListText,
    bm_schema_validate: schemaValidateText,
  }

export function renderBmToolResult(name: string, payload: unknown): string {
  // A text-format result is already the text to show.
  if (typeof payload === "string") return payload
  if (payload === null || payload === undefined) return ""

  const renderer = RENDERERS[name]
  if (!renderer || !isRecord(payload)) return prettyJson(payload)
  return renderer(payload)
}
