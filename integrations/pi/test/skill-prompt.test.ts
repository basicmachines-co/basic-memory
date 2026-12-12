import assert from "node:assert/strict";
import test from "node:test";

import { captureUserText, deriveUserRequest, MAX_REQUEST_CHARS } from "../extensions/skill-prompt.ts";

const SKILL_BODY = "x".repeat(14_412);

function envelope(name: string | undefined, body: string, args: string): string {
  const nameAttribute = name === undefined ? "" : ` name="${name}"`;
  return `<skill${nameAttribute} location="/skills/investigate/SKILL.md">\n${body}\n</skill>\n\n${args}`;
}

test("a plain prompt is kept as the request", () => {
  assert.equal(deriveUserRequest("  explain the search index  "), "explain the search index");
});

test("a skill envelope becomes the command that opened the session", () => {
  assert.equal(deriveUserRequest(envelope("investigate", SKILL_BODY, "NUM-8080")), "/investigate NUM-8080");
  assert.equal(deriveUserRequest(envelope("investigate", SKILL_BODY, "")), "/investigate");
});

test("the skill body never reaches the request", () => {
  const request = deriveUserRequest(envelope("investigate", SKILL_BODY, "NUM-8080"));
  assert.ok(request.length < 100, request);
  assert.ok(!request.includes("SKILL.md"), request);
});

test("an empty prompt falls back to a generic recall query", () => {
  assert.equal(deriveUserRequest(undefined), "Pi session");
  assert.equal(deriveUserRequest("   "), "Pi session");
});

test("the request stays under the Basic Memory search cap", () => {
  const args = "a".repeat(MAX_REQUEST_CHARS + 500);
  const request = deriveUserRequest(envelope("investigate", SKILL_BODY, args));
  assert.equal(request.length, MAX_REQUEST_CHARS);
  assert.ok(request.startsWith("/investigate a"));
});

test("a malformed envelope is clipped rather than dropped", () => {
  const request = deriveUserRequest(`<skill name="investigate">${"y".repeat(5_000)}`);
  assert.equal(request.length, MAX_REQUEST_CHARS);
  assert.ok(request.startsWith("<skill"));
});

test("an envelope without a name keeps the arguments", () => {
  assert.equal(deriveUserRequest(envelope(undefined, SKILL_BODY, "NUM-8080")), "NUM-8080");
});

test("a skill body containing its own closing tag does not cut the envelope short", () => {
  const body = `Example:\n<skill name="inner">x</skill>\n${"z".repeat(200)}`;
  const prompt = `<skill name="investigate" location="/skills/investigate/SKILL.md">\n${body}\n</skill>\n\nNUM-8080`;
  assert.equal(deriveUserRequest(prompt), "/investigate NUM-8080");
});

test("capture text keeps a long ordinary prompt in full", () => {
  const prompt = `Investigate this log:\n${"l".repeat(9_000)}\nEND-OF-LOG`;
  assert.equal(captureUserText(prompt), prompt);
});

test("capture text rewrites only a skill envelope", () => {
  assert.equal(captureUserText(envelope("investigate", SKILL_BODY, "NUM-8080")), "/investigate NUM-8080");
  assert.equal(captureUserText("plain request"), "plain request");
});
