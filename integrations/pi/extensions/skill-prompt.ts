/**
 * Pi expands a `/skill:<name>` command into an envelope before any extension
 * sees it: a `<skill name="…" location="…">` block holding the whole SKILL.md,
 * followed by the user's arguments. Recall and checkpoint capture must act on
 * the request, not the skill body, so both derive it here.
 *
 * The search text is kept under Basic Memory's 4,000-character cap
 * (`MAX_SEARCH_TEXT_CHARS`), so a large skill can never turn the recall search
 * into a validation error. Captured turns have no such limit and keep their
 * full text.
 */
export const MAX_REQUEST_CHARS = 4_000;

/**
 * The wrapper Pi inserts around an expanded skill. The body is greedy so a
 * SKILL.md that itself contains a literal `</skill>` (an XML example) does not
 * end the envelope early; the real closing tag is the last one.
 */
const SKILL_ENVELOPE = /^\s*<skill\b([^>]*)>([\s\S]*)<\/skill>\s*([\s\S]*)$/u;
const SKILL_NAME = /\bname\s*=\s*"([^"]*)"/u;

function clip(value: string, limit: number): string {
  if (value.length <= limit) return value;
  const ellipsis = "…";
  return `${value.slice(0, Math.max(0, limit - ellipsis.length)).trimEnd()}${ellipsis}`;
}

/**
 * The text to store for one user turn.
 *
 * Only a recognised skill envelope is rewritten, to `/<name> <arguments>`.
 * Every other prompt is returned unchanged, because a note body has no length
 * limit and truncating it would lose the tail of a long pasted request.
 */
export function captureUserText(prompt: string | undefined): string {
  const raw = typeof prompt === "string" ? prompt.trim() : "";
  if (!raw) return raw;

  const envelope = SKILL_ENVELOPE.exec(raw);
  if (!envelope) return raw;

  const name = SKILL_NAME.exec(envelope[1])?.[1].trim();
  const args = envelope[3].trim();
  return [name ? `/${name}` : "", args].filter(Boolean).join(" ") || raw;
}

/**
 * The user's actual request inside a Pi prompt, bounded for a recall search.
 *
 * A plain prompt is returned trimmed and capped; a skill envelope becomes
 * `/<name> <arguments>`.
 *
 * @param prompt - The prompt Pi passes to `before_agent_start`.
 * @param limit - Maximum length of the returned text.
 */
export function deriveUserRequest(
  prompt: string | undefined,
  limit: number = MAX_REQUEST_CHARS,
): string {
  const raw = typeof prompt === "string" ? prompt.trim() : "";
  if (!raw) return "Pi session";
  return clip(captureUserText(raw), limit);
}
