import { existsSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, isAbsolute, join, resolve } from "node:path";

export type BasicMemoryTransport = "cli";

// Trigger: a config still carries the retired pi-mcp-adapter settings.
// Why: Pi owns MCP setup now; silently dropping the keys or switching the
// user's credentials/project would hide a breaking change.
// Outcome: parsing fails with the migration path and changes nothing on disk.
export const LEGACY_MCP_GUIDANCE = [
  "Basic Memory for Pi no longer supports pi-mcp-adapter; nothing was switched or written.",
  "To move to Pi's native MCP:",
  "(1) remove the pi-mcp-adapter package from Pi's package settings;",
  "(2) add Basic Memory to Pi native MCP: "
    + "pi mcp add basic-memory --local --exposure deferred -- bm mcp, "
    + "or for Cloud: pi mcp add basic-memory-cloud --local --url "
    + "https://cloud.basicmemory.com/mcp --exposure deferred;",
  "(3) delete transport (and mcpServerName) from .pi/basic-memory.json.",
  "If you need the adapter, stay on your current release.",
].join("\n");

export interface BasicMemoryPiConfig {
  transport: BasicMemoryTransport;
  bmPath: string;
  bmCommand?: string[];
  project?: string;
  projectId?: string;
  captureFolder: string;
  recallTimeframe: string;
  autoRecall: boolean;
  autoCapture: boolean;
  captureMinChars: number;
  useHookFlow: boolean;
  debug: boolean;
}

const DEFAULT_CONFIG: BasicMemoryPiConfig = {
  transport: "cli",
  bmPath: "bm",
  captureFolder: "pi/sessions",
  recallTimeframe: "7d",
  autoRecall: true,
  autoCapture: true,
  captureMinChars: 80,
  useHookFlow: true,
  debug: false,
};

const ALLOWED_KEYS = new Set([
  "transport",
  "bmPath",
  "bm_path",
  "bmCommand",
  "bm_command",
  "project",
  "projectId",
  "project_id",
  "captureFolder",
  "capture_folder",
  "recallTimeframe",
  "recall_timeframe",
  "autoRecall",
  "auto_recall",
  "autoCapture",
  "auto_capture",
  "captureMinChars",
  "capture_min_chars",
  "useHookFlow",
  "use_hook_flow",
  "debug",
]);

function expandUserPath(path: string): string {
  if (path === "~") return homedir();
  if (path.startsWith("~/")) return join(homedir(), path.slice(2));
  return path;
}

export function resolveConfigPath(cwd: string, explicitPath?: string): string {
  const candidate = explicitPath?.trim();
  if (candidate) {
    const expanded = expandUserPath(candidate);
    return isAbsolute(expanded) ? expanded : resolve(cwd, expanded);
  }

  let current = resolve(cwd);
  while (true) {
    const configPath = join(current, ".pi", "basic-memory.json");
    if (existsSync(configPath)) return configPath;
    const parent = dirname(current);
    if (parent === current) return resolve(cwd, ".pi", "basic-memory.json");
    current = parent;
  }
}

function configValue(data: Record<string, unknown>, primary: string, alias?: string): unknown {
  if (primary in data) return data[primary];
  return alias && alias in data ? data[alias] : undefined;
}

function requiredStringValue(
  data: Record<string, unknown>,
  primary: string,
  fallback: string,
  alias?: string,
): string {
  const value = configValue(data, primary, alias);
  if (value === undefined) return fallback;
  if (typeof value === "string" && value.trim().length > 0) return value.trim();
  throw new Error(`basic-memory Pi config ${primary} must be a non-empty string`);
}

function optionalStringConfigValue(
  data: Record<string, unknown>,
  primary: string,
  alias?: string,
): string | undefined {
  const value = configValue(data, primary, alias);
  if (value === undefined) return undefined;
  if (typeof value === "string" && value.trim().length > 0) return value.trim();
  throw new Error(`basic-memory Pi config ${primary} must be a non-empty string`);
}

function optionalStringListConfigValue(
  data: Record<string, unknown>,
  primary: string,
  alias?: string,
): string[] | undefined {
  const value = configValue(data, primary, alias);
  if (value === undefined) return undefined;
  if (!Array.isArray(value) || value.length === 0) {
    throw new Error(`basic-memory Pi config ${primary} must be a non-empty string array`);
  }
  const strings = value.map((item) => (typeof item === "string" ? item.trim() : ""));
  if (strings.some((item) => item.length === 0)) {
    throw new Error(`basic-memory Pi config ${primary} must be a non-empty string array`);
  }
  return strings;
}

function booleanConfigValue(
  data: Record<string, unknown>,
  primary: string,
  fallback: boolean,
  alias?: string,
): boolean {
  const value = configValue(data, primary, alias);
  if (value === undefined) return fallback;
  if (typeof value === "boolean") return value;
  throw new Error(`basic-memory Pi config ${primary} must be a boolean`);
}

function numberConfigValue(
  data: Record<string, unknown>,
  primary: string,
  fallback: number,
  alias?: string,
): number {
  const value = configValue(data, primary, alias);
  if (value === undefined) return fallback;
  if (typeof value === "number" && Number.isFinite(value) && value >= 0) return value;
  throw new Error(`basic-memory Pi config ${primary} must be a non-negative number`);
}

export function parseConfig(raw: unknown = {}): BasicMemoryPiConfig {
  if (raw === null || typeof raw !== "object" || Array.isArray(raw)) {
    throw new Error("basic-memory Pi config must be a JSON object");
  }
  const data = raw as Record<string, unknown>;

  // The retired adapter keys are checked before the unknown-key check so a real
  // legacy config reports the migration path instead of a cryptic key error.
  const legacyServerName = configValue(data, "mcpServerName", "mcp_server_name");
  if (data.transport === "mcp" || legacyServerName !== undefined) {
    throw new Error(LEGACY_MCP_GUIDANCE);
  }

  const unknown = Object.keys(data).filter((key) => !ALLOWED_KEYS.has(key));
  if (unknown.length > 0) {
    throw new Error(`basic-memory Pi config has unknown keys: ${unknown.join(", ")}`);
  }

  const rawTransport = data.transport ?? DEFAULT_CONFIG.transport;
  if (rawTransport !== "cli") {
    throw new Error('basic-memory Pi config transport must be "cli"');
  }

  return {
    transport: rawTransport,
    bmPath: requiredStringValue(data, "bmPath", DEFAULT_CONFIG.bmPath, "bm_path"),
    bmCommand: optionalStringListConfigValue(data, "bmCommand", "bm_command"),
    project: optionalStringConfigValue(data, "project"),
    projectId: optionalStringConfigValue(data, "projectId", "project_id"),
    captureFolder: requiredStringValue(
      data,
      "captureFolder",
      DEFAULT_CONFIG.captureFolder,
      "capture_folder",
    ),
    recallTimeframe: requiredStringValue(
      data,
      "recallTimeframe",
      DEFAULT_CONFIG.recallTimeframe,
      "recall_timeframe",
    ),
    autoRecall: booleanConfigValue(data, "autoRecall", DEFAULT_CONFIG.autoRecall, "auto_recall"),
    autoCapture: booleanConfigValue(
      data,
      "autoCapture",
      DEFAULT_CONFIG.autoCapture,
      "auto_capture",
    ),
    captureMinChars: numberConfigValue(
      data,
      "captureMinChars",
      DEFAULT_CONFIG.captureMinChars,
      "capture_min_chars",
    ),
    useHookFlow: booleanConfigValue(data, "useHookFlow", DEFAULT_CONFIG.useHookFlow, "use_hook_flow"),
    debug: booleanConfigValue(data, "debug", DEFAULT_CONFIG.debug),
  };
}
