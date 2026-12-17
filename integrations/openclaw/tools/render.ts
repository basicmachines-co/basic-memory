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

/**
 * How current semantic matches are, when the server says some notes are still
 * waiting for embeddings. The field is absent when everything is embedded, so
 * ordinary output keeps the shape it had.
 */
function semanticFreshnessNote(payload: Record<string, unknown>): string {
  const asOf = asString(payload.semantic_index_current_as_of)
  if (!asOf) return ""
  return [
    `Semantic results current as of ${asOf}.`,
    "Notes still waiting for embeddings are found by text search but may be",
    "missing from semantic matches.",
  ].join(" ")
}

/**
 * The authored valid-time qualifier a hit carries, ready to prefix its text.
 *
 * Why: core strips the qualifier out of `content` and keeps it only in the
 *   temporal assertions, so a past decision and the one that replaced it read
 *   alike without it.
 * Outcome: the qualifiers and the trailing space that separates them from the
 *   text, or `""` for an ordinary note hit (whose `temporal` is `null`, not an
 *   empty list) — its preview must not change.
 */
function authoredQualifier(row: Record<string, unknown>): string {
  const qualifiers =
    recordsOf(row.temporal)
      ?.map((assertion) => asString(assertion.source_text))
      .filter((text): text is string => !!text) ?? []
  return qualifiers.length > 0 ? `${qualifiers.join(" ")} ` : ""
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
  if (typeof row.next_match_line === "number") {
    blocks.push(`   (more matches from line ${row.next_match_line})`)
  }
  return [heading, ...blocks].join("\n")
}

/**
 * The path `bm_read` needs for a hit that a multi-project search merged in.
 *
 * Trigger: a hit carries `project`, which only a merged multi-project search
 *   adds.
 * Why: core prefixes such a hit's `file_path` once with the project's
 *   permalink, while `bm_read` with an explicit project reads the identifier as
 *   project-relative — so the printed path never resolves. The permalink only
 *   rewrites path segments (it never adds or drops a `/`), so the project's own
 *   spelling already says how many leading segments it owns; no slug is
 *   recomputed here, and `workspace/project` counts as two segments.
 * Outcome: the project-relative path to read, or the emitted path unchanged
 *   when there is no prefix to drop.
 */
function projectRelativePath(filePath: string, project: string): string {
  const owned = project.split("/").length
  const segments = filePath.split("/")
  if (owned < 1 || segments.length <= owned) return filePath
  return segments.slice(owned).join("/")
}

function searchText(payload: Record<string, unknown>): string {
  const results = recordsOf(payload.results)
  if (results === null) return prettyJson(payload)

  // Two different payloads carry the guidance the agent needs after an empty
  // page: bm_search calls it `query_hint` on every response, and only the
  // not-yet-indexed path calls it `guidance`.
  const guidance = asString(payload.query_hint) ?? asString(payload.guidance)
  const tail = [
    nextPageHint(payload, "results").trim(),
    guidance,
    semanticFreshnessNote(payload),
  ].filter((line): line is string => !!line)

  if (results.length === 0) {
    // Trigger: the page is empty but the server says more pages follow.
    // Why: an empty deep page is not an empty search; calling it a miss stops
    //   the agent while matches remain on the next page.
    // Outcome: the text names the page it is empty on and the call that
    //   continues, and only an exhausted search reads as a global miss.
    const page =
      typeof payload.current_page === "number" ? payload.current_page : 1
    const miss =
      payload.has_more === true
        ? `No matches on this page (page ${page}).`
        : "No matching notes found in the knowledge graph."
    return [miss, ...tail].join("\n\n")
  }

  const rows = results
    .map((row, index) => {
      const result = row as unknown as SearchResult
      const score =
        typeof result.score === "number"
          ? ` (score ${result.score.toFixed(2)})`
          : ""
      // The qualifier stays outside `preview()` so truncation cuts only the
      // text and the authored date survives on a long observation hit.
      const body =
        linesPreview(row) ??
        `   ${authoredQualifier(row)}${preview(searchResultText(result))}`
      // A multi-project search merges hits from every project, so the same
      // title can arrive twice; the path and owning project are how the agent
      // tells them apart and reads the one it picked.
      const project = asString(row.project)
      const emitted = asString(row.file_path)
      const path =
        project && emitted ? projectRelativePath(emitted, project) : emitted
      const where = [path, project ? `project ${project}` : null]
        .filter((part): part is string => typeof part === "string" && !!part)
        .join(" — ")
      const location = where ? `\n   ${where}` : ""
      // Only a merged hit needs the call spelled out, and only when its path
      // really carried the project prefix; a single-project hit's path is
      // already what the configured project reads.
      const readIt =
        project && path && path !== emitted
          ? `\n   Read it: bm_read(identifier=${JSON.stringify(path)}, project=${JSON.stringify(project)})`
          : ""
      return `${index + 1}. **${result.title}**${score}\n${body}${location}${readIt}`
    })
    .join("\n\n")

  return [`Found ${results.length} notes:\n\n${rows}`, ...tail].join("\n\n")
}

// --- Notes ---

/** The slice coordinates a sliced read reports, when it reports them. */
function readWindow(payload: Record<string, unknown>): string {
  const start =
    typeof payload.start_line === "number" ? payload.start_line : null
  const end = typeof payload.end_line === "number" ? payload.end_line : null
  const total =
    typeof payload.total_lines === "number" ? payload.total_lines : null
  if (start === null || end === null || total === null) return ""
  return `Lines ${start}-${end} of ${total} (document, including frontmatter)`
}

/**
 * Where a sliced or token-budgeted read continues.
 *
 * A partial body without this reads as the whole note, so the agent stops
 * early; the server already computed the next range, it just travels in
 * `details` where the model never looks.
 */
function readContinuation(payload: Record<string, unknown>): string {
  // A token-budgeted cut also sets has_more, but only continue_line says where
  // the server stopped mid-slice, so it is checked before the paging range.
  const continueLine =
    typeof payload.continue_line === "number" ? payload.continue_line : null
  if (payload.truncated === true || continueLine !== null) {
    return continueLine !== null
      ? `Continue with start_line=${continueLine}.`
      : "More content follows: read on with a larger max_tokens."
  }

  if (payload.has_more === true) {
    const next =
      typeof payload.next_start_line === "number"
        ? payload.next_start_line
        : null
    const nextEnd =
      typeof payload.next_end_line === "number" ? payload.next_end_line : null
    if (next !== null) {
      return nextEnd !== null
        ? `More: read on with start_line=${next} (to ${nextEnd}).`
        : `More: read on with start_line=${next}.`
    }
  }

  return ""
}

/** The projected fields of a metadata-only read (`include_content: false`). */
function metadataOnlyText(payload: Record<string, unknown>): string {
  const fields = ["title", "permalink", "file_path", "checksum", "updated_at"]
  const lines: string[] = []
  for (const field of fields) {
    const value = asString(payload[field])
    if (value) lines.push(`${field}: ${value}`)
  }
  return lines.join("\n")
}

/**
 * A heading path as one printable line.
 *
 * Core joins only the string entries of `headings`; anything else would print as
 * `[object Object]` and make two different paths look alike.
 */
function headingKey(value: unknown): string {
  if (!Array.isArray(value)) return ""
  return value
    .filter((heading): heading is string => typeof heading === "string")
    .join(" › ")
}

/**
 * A `checklists_only` read: the note's checklist rows under their heading path.
 *
 * Trigger: `bm_read(checklists_only: true)` answers with `checklist_items`,
 *   `total` and `completed` and no `content` key at all.
 * Why: `readText` reads a missing body as a metadata-only read, so without this
 *   every item, its authored marker and the counts stay invisible to the agent.
 * Outcome: the items print in authored order with their markers and line
 *   numbers, and the counts print even for an empty note; a payload this cannot
 *   read falls back to JSON rather than throwing.
 */
function checklistText(payload: Record<string, unknown>): string {
  const items = recordsOf(payload.checklist_items)
  if (items === null) return prettyJson(payload)

  const parts: string[] = []
  const title = asString(payload.title)
  if (title) parts.push(`## ${title}`)

  const address = [asString(payload.file_path), asString(payload.permalink)]
    .filter((part): part is string => !!part)
    .join(" — ")
  if (address) parts.push(address)

  const section = asString(payload.section)
  if (section) parts.push(`Section: ${section}`)

  // The checksum identifies the revision just read, so a guarded write can use
  // it: the model sees only this text.
  const checksum = asString(payload.checksum)
  if (checksum) parts.push(`Checksum: ${checksum}`)

  // The server's counts are the answer: with `section=` they count only that
  // section, so recomputing them from the rows would mask a truncated read.
  const total = typeof payload.total === "number" ? payload.total : items.length
  const completed =
    typeof payload.completed === "number"
      ? payload.completed
      : items.filter((item) => item.checked === true).length
  parts.push(`Checklists: ${total} total, ${completed} completed`)

  if (items.length === 0) {
    parts.push("(no checklist items)")
    return parts.join("\n\n")
  }

  const rows: string[] = []
  let headingPath = ""
  for (const item of items) {
    const text = asString(item.text)
    const marker = asString(item.marker)
    if (text === null || marker === null) return prettyJson(payload)
    const key = headingKey(item.headings)
    if (key !== headingPath) {
      headingPath = key
      if (rows.length > 0) rows.push("")
      rows.push(`### ${key || "(no heading)"}`)
    }
    const depth = typeof item.depth === "number" ? Math.max(1, item.depth) : 1
    const line = typeof item.line === "number" ? `  (line ${item.line})` : ""
    // The marker prints as authored: an extended marker such as `-` keeps its
    // own character rather than being guessed at.
    rows.push(`${"  ".repeat(depth - 1)}- [${marker}] ${text}${line}`)
  }
  parts.push(rows.join("\n"))

  return parts.join("\n\n")
}

function readText(payload: Record<string, unknown>): string {
  // Trigger: the read asked for the note's checklists instead of its text.
  // Why: such a payload carries `checklist_items`, `total` and `completed` and
  //   no `content` key at all, so the metadata fallback below would print the
  //   projected fields and drop every item, marker and count.
  // Outcome: the checklist rows print instead; every other read is unchanged.
  if (Array.isArray(payload.checklist_items)) return checklistText(payload)

  const content = asString(payload.content)
  if (content === null) {
    // A metadata-only read has no body to show; its projected fields are the
    // whole answer, and JSON would bury them.
    const fields = metadataOnlyText(payload)
    return fields || prettyJson(payload)
  }

  const parts: string[] = []
  const header = [
    asString(payload.section) ? `Section: ${asString(payload.section)}` : "",
    readWindow(payload),
  ].filter(Boolean)
  if (header.length > 0) parts.push(header.join("\n"))
  parts.push(content)

  // The checksum identifies the revision just read; the model sees only
  // `content`, so it has to travel in the text to reach a guarded write.
  const checksum = asString(payload.checksum)
  if (checksum) parts.push(`Checksum: ${checksum}`)

  const continuation = readContinuation(payload)
  if (continuation) parts.push(continuation)

  return parts.join("\n\n")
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
    const title = asString(primary.title) ?? "Untitled"
    const body = asString(primary.content)
    // The authored frontmatter summary arrives only when the call asked for
    // `include_summaries`, and only for a note that has one.
    const summary = asString(primary.summary)
    if (body === null) {
      // A compact request omits note bodies on purpose, so the address is the
      // answer; printing the field anyway writes "undefined" to the agent.
      const where = [asString(primary.file_path), asString(primary.permalink)]
        .filter((part): part is string => !!part)
        .join(" — ")
      const header = [
        `## ${title}`,
        where,
        summary ? `Summary: ${summary}` : "",
      ]
        .filter(Boolean)
        .join("\n")
      sections.push(header)
    } else {
      sections.push(
        [
          summary ? `## ${title}\nSummary: ${summary}` : `## ${title}`,
          body,
        ].join("\n"),
      )
    }

    // The note body already contains its observations as "- [category] text"
    // lines, so listing them again doubled the output. Only observations
    // missing from the shown body (for example when the server truncates a long
    // note) are listed.
    const unseen = (result.observations ?? []).filter(
      (o) => !(body ?? "").includes(`[${o.category}] ${o.content}`),
    )
    if (unseen.length > 0) {
      const obs = unseen.map((o) => `- [${o.category}] ${o.content}`).join("\n")
      sections.push(`### Observations\n${obs}`)
    }

    if (result.related_results?.length > 0) {
      const rels = result.related_results
        .map((r) => {
          // Same gate as the primary result: core prints a neighbor's summary
          // only when the call asked for summaries and the note has one. Named
          // apart from the primary `summary` so the two do not shadow.
          const relatedSummary = asString(r.summary)
          const note = relatedSummary ? ` — summary: ${relatedSummary}` : ""
          if (r.type === "relation") {
            return r.to_entity
              ? `- ${r.relation_type} → **${r.to_entity}**${note}`
              : `- ${r.relation_type} → **${r.to_name ?? "unknown"}** (no note yet)${note}`
          }
          const label = r.relation_type
            ? `${r.relation_type} → **${r.title}**`
            : `**${r.title}**`
          return `${r.permalink ? `- ${label} (${r.permalink})` : `- ${label}`}${note}`
        })
        .join("\n")
      sections.push(`### Related\n${rels}`)
    }
  }

  // Trigger: the server says more context pages follow this one.
  // Why: a page is bounded by page_size, so without the hint page 1 (or 2) of 3
  //   reads as the whole graph and the agent stops before the rest.
  // Outcome: the text names the call that continues, exactly as bm_search and
  //   the listing tools do; an exhausted page is unchanged.
  return sections.join("\n\n") + nextPageHint(payload, "results")
}

// --- Observations and listings ---

/** The recorded time, and whether the server inferred it from the note's creation. */
function recordedStamp(observation: Record<string, unknown>): string {
  const recordedAt = asString(observation.created_at)
  if (!recordedAt) return ""
  const inferred = observation.inferred === true ? " (inferred)" : ""
  return ` — recorded ${recordedAt}${inferred}`
}

/** The id bm_observations' own description tells the agent to pass to bm_read. */
function entityStamp(observation: Record<string, unknown>): string {
  const externalId = asString(observation.entity_external_id)
  return externalId ? ` — entity_external_id=${externalId}` : ""
}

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
    // The qualifier the author wrote (`@effective[2026-06-10,2026-07-27)`) lives
    // only in the temporal assertions: `content` arrives stripped of it, so
    // without this a past decision and the one that replaced it read alike.
    const qualifier = authoredQualifier(observation)
    const where = filePath ? ` — ${filePath}` : ""
    const stamps = `${recordedStamp(observation)}${entityStamp(observation)}`
    return `- [${category}]${score} ${qualifier}${content}${where}${stamps}`
  })
  const nextCursor = asString(payload.next_cursor)
  const truncated = payload.truncated === true
  // A truncated page carries the cursor that reads on; without it in the text
  // the agent cannot see that there is more.
  const more = nextCursor
    ? `More observations are available: pass cursor="${nextCursor}" to continue.`
    : truncated
      ? "More observations are available."
      : ""
  return [rows.join("\n"), semanticFreshnessNote(payload), more]
    .filter(Boolean)
    .join("\n\n")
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

function workspaceLine(
  project: ReturnType<typeof normalizeProject>,
): string | null {
  if (!project.workspace_name && !project.workspace_slug) return null
  const name = project.workspace_name ?? project.workspace_slug ?? ""
  const slug =
    project.workspace_slug && project.workspace_slug !== name
      ? ` (${project.workspace_slug})`
      : ""
  const type = project.workspace_type ? ` [${project.workspace_type}]` : ""
  return `   Workspace: ${name}${slug}${type}`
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
        // The workspace is how a cloud project is told apart from a local one,
        // and the old client-side workspace filter is gone: a caller that
        // wants one workspace has to see this to filter it itself.
        workspaceLine(project),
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

/** One drift field per line: name, source, how many notes carry it. */
function driftFields(rows: Record<string, unknown>[] | null): string {
  if (rows === null || rows.length === 0) return "  (none)"
  return rows
    .map((row) => {
      const name = asString(row.name) ?? "(unnamed)"
      const source = asString(row.source)
      const count = typeof row.count === "number" ? row.count : null
      const total = typeof row.total === "number" ? row.total : null
      // Core sends a 0..1 ratio (picoschema inference), so scale before rounding.
      const percentage =
        typeof row.percentage === "number"
          ? ` (${(row.percentage * 100).toFixed(0)}%)`
          : ""
      const seen = count !== null && total !== null ? `, ${count}/${total}` : ""
      return `  - ${name}${source ? ` [${source}]` : ""}${seen}${percentage}`
    })
    .join("\n")
}

function schemaInferText(payload: Record<string, unknown>): string {
  // A refusal is the server's own message, as for bm_schema_validate.
  const error = asString(payload.error)
  if (error) return error

  const lines: string[] = []
  const noteType = asString(payload.note_type)
  if (noteType) lines.push(`**Type:** ${noteType}`)
  if (typeof payload.notes_analyzed === "number") {
    lines.push(`**Notes analyzed:** ${payload.notes_analyzed}`)
  }

  const names = (value: unknown): string[] =>
    Array.isArray(value)
      ? value.filter((name): name is string => typeof name === "string")
      : []
  const required = names(payload.suggested_required)
  const optional = names(payload.suggested_optional)
  lines.push(`**Suggested required:** ${required.join(", ") || "(none)"}`)
  lines.push(`**Suggested optional:** ${optional.join(", ") || "(none)"}`)

  const frequencies = recordsOf(payload.field_frequencies)
  if (frequencies !== null && frequencies.length > 0) {
    lines.push("", "**Field frequencies:**", driftFields(frequencies))
  }

  const excluded = names(payload.excluded)
  if (excluded.length > 0) {
    lines.push("", `**Excluded (below threshold):** ${excluded.join(", ")}`)
  }

  if (isRecord(payload.suggested_schema)) {
    const suggested = JSON.stringify(payload.suggested_schema, null, 2)
    if (suggested !== "{}") lines.push("", "**Suggested schema:**", suggested)
  }

  return lines.join("\n")
}

function schemaDiffText(payload: Record<string, unknown>): string {
  const error = asString(payload.error)
  if (error) return error

  const lines: string[] = []
  const noteType = asString(payload.note_type)
  if (noteType) lines.push(`**Type:** ${noteType}`)
  lines.push(
    `**Schema found:** ${payload.schema_found === true ? "yes" : "no"}`,
  )
  if (typeof payload.notes_compared === "number") {
    lines.push(`**Notes compared:** ${payload.notes_compared}`)
  }

  lines.push("", "**New fields:**", driftFields(recordsOf(payload.new_fields)))
  lines.push(
    "",
    "**Dropped fields:**",
    driftFields(recordsOf(payload.dropped_fields)),
  )

  const cardinality = Array.isArray(payload.cardinality_changes)
    ? payload.cardinality_changes.filter(
        (change): change is string => typeof change === "string",
      )
    : []
  lines.push(
    "",
    "**Cardinality changes:**",
    cardinality.length > 0
      ? cardinality.map((change) => `  - ${change}`).join("\n")
      : "  (none)",
  )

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
    bm_schema_infer: schemaInferText,
    bm_schema_diff: schemaDiffText,
  }

export function renderBmToolResult(name: string, payload: unknown): string {
  // A text-format result is already the text to show.
  if (typeof payload === "string") return payload
  if (payload === null || payload === undefined) return ""

  const renderer = RENDERERS[name]
  if (!renderer || !isRecord(payload)) return prettyJson(payload)
  return renderer(payload)
}
