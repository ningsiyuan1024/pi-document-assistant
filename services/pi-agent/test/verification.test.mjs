import assert from "node:assert/strict";
import { mock, test } from "node:test";

let chunks = [], drafts = [], seen = [], finalVerdict;
mock.module("../dist/backend.js", {
  namedExports: { retrieveChunks: async () => chunks },
});
mock.module("../dist/agents.js", { namedExports: {
  ANSWER_PROMPT: "{chunks}", INTENT_PROMPT: "intent", REWRITER_PROMPT: "rewrite", VERIFIER_PROMPT: "verify",
  runAgent: async () => {
    const next = drafts.shift();
    if (!next) throw new Error("answer model unavailable");
    return next;
  },
  runAgentJson: async (_runtime, role, prompt) => {
    if (role !== "verify") return {};
    seen.push(prompt.split("\n答案：").at(-1));
    return finalVerdict();
  },
} });
const { answer } = await import("../dist/orchestrator.js");
const run = () => answer({tools: []}, {}, {query: "原配电池？"});
const source = {_id: "m:0", doc_id: "m", content: "原配电池是 Cell-14。"};

test("each returned draft has its own verdict, including the second rewrite", async () => {
  chunks = [source];
  seen = [];
  drafts = ["初稿[来源1]", "重写一[来源1]", "重写二[来源1]"];
  finalVerdict = () => ({passed: seen.length === 3});
  const result = await run();
  assert.deepEqual(seen, ["初稿[来源1]", "重写一[来源1]", result.answer]);
  assert.equal(result.verification.status, "passed");
});

test("empty evidence, malformed verifier output and an excerpt stay distinguishable", async () => {
  chunks = [];
  let result = await run();
  assert.equal(result.verification.has_evidence, false);
  assert.equal(result.verification.status, "unverified");
  chunks = [source];
  drafts = ["答案[来源1]"];
  finalVerdict = () => ({passed: "false"});
  result = await run();
  assert.equal(result.verification.has_evidence, true);
  assert.equal(result.verification.status, "unverified");
  result = await run();
  assert.ok(result.answer.includes(source.content));
  assert.equal(result.verification.status, "extractive");
  assert.equal(result.verification.passed, false);
});
