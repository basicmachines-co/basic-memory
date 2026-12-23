import assert from "node:assert/strict";
import { mkdir, mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";

import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";

import basicMemoryPi from "../extensions/index.ts";

test("automatic capture saves the checkpoint without replacing the current status", async (t) => {
  const cwd = await mkdtemp(join(tmpdir(), "bm-pi-"));
  t.after(() => rm(cwd, { recursive: true, force: true }));
  for (const key of ["BASIC_MEMORY_PI_TRUST_WORKSPACE", "BASIC_MEMORY_PI_TRUST_BM_COMMAND"]) {
    const previous = process.env[key];
    t.after(() => {
      if (previous === undefined) delete process.env[key];
      else process.env[key] = previous;
    });
    process.env[key] = "1";
  }
  await mkdir(join(cwd, ".pi"));
  await writeFile(join(cwd, ".pi", "basic-memory.json"), JSON.stringify({
    project: "research",
    bmCommand: [process.execPath, "-e", "console.log('Captured checkpoint')", "--"],
  }));

  const entries: { kind: string; message: string }[] = [];
  type Handler = (event: unknown, ctx: ExtensionContext) => Promise<void>;
  let settled!: Handler;
  basicMemoryPi({
    on(event: string, handler: Handler) {
      if (event === "agent_settled") settled = handler;
    },
    appendEntry(_type: string, data: { kind: string; message: string }) { entries.push(data); },
    registerCommand() {},
    registerTool() {},
  } as unknown as ExtensionAPI);

  let status = "Turn telemetry";
  await settled({}, {
    cwd,
    hasUI: true,
    ui: { notify(message: string) { status = message; } },
    sessionManager: {
      getBranch: () => [{ type: "message", message: { role: "user", content: "x".repeat(100) } }],
    },
  } as unknown as ExtensionContext);

  assert.equal(entries.length, 1);
  assert.equal(entries[0].kind, "capture");
  assert.equal(entries[0].message, "Captured checkpoint");
  assert.equal(status, "Turn telemetry");
});
