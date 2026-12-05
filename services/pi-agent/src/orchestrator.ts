/**
 * Orchestrator：编排多智能体 DAG（基于 pi Agent loop）。
 *
 * Intent → Rewrite → Retrieve(Python 混合检索) → Answer(pi Agent + 工具) → Verify(≤2 次打回)
 */
import type { AgentTool } from "@earendil-works/pi-agent-core";
import type { Config } from "./config.js";
import {
  ANSWER_PROMPT,
  INTENT_PROMPT,
  REWRITER_PROMPT,
  VERIFIER_PROMPT,
  runAgent,
  runAgentJson,
  type AgentRuntime,
} from "./agents.js";
import { retrieveChunks, type Chunk } from "./backend.js";

export interface AnswerInput {
  query: string;
  sessionId?: string;
  userId?: string;
  deptIds?: string[] | null;
}

export interface Citation {
  doc_id: string;
  doc_title: string;
  dept_id: string;
  chunk_index: number;
  section_path: string[];
  snippet: string;
}

export interface AnswerResult {
  sessionId: string;
  answer: string;
  citations: Citation[];
  deptIds: string[];
  intentType: string;
  confidence: number;
  verification: {
    status: "passed" | "failed" | "unverified" | "extractive";
    passed: boolean; has_evidence: boolean; score: number | null; issues: string[];
  };
}

const MAX_VERIFY_RETRY = 2;

function pickTools(tools: AgentTool[], names: string[]): AgentTool[] {
  return tools.filter((t) => names.includes(t.name));
}

function toCitations(chunks: Chunk[]): Citation[] {
  return chunks.map((c) => ({
    doc_id: c.doc_id ?? "",
    doc_title: c.doc_title ?? c.section_title ?? "",
    dept_id: c.dept_id ?? "",
    chunk_index: c.chunk_index ?? 0,
    section_path: c.section_path ?? [],
    snippet: (c.content ?? "").slice(0, 200),
  }));
}

function formatChunks(chunks: Chunk[]): string {
  return chunks
    .map((c, i) => `[来源${i + 1}] ${c.content ?? ""}`)
    .join("\n\n");
}

export async function answer(
  runtime: AgentRuntime,
  config: Config,
  input: AnswerInput,
): Promise<AnswerResult> {
  const sessionId = input.sessionId ?? crypto.randomUUID();
  const allTools = runtime.tools;

  // 1. Intent
  let intentType = "other";
  let deptIds: string[] = [];
  let needsCrossDept = false;
  try {
    const intent = (await runAgentJson(
      runtime,
      INTENT_PROMPT,
      `用户问题：${input.query}`,
      pickTools(allTools, ["list_departments"]),
    )) as { type?: string; depts?: string[]; needs_cross_dept?: boolean; confidence?: number };
    intentType = intent.type ?? "other";
    deptIds = (intent.depts ?? []).filter((d) => d && d !== "dept_all");
    needsCrossDept = Boolean(intent.needs_cross_dept);
  } catch (err) {
    console.warn("Intent 失败，使用默认:", err);
  }

  // 2. Rewrite
  let queries: string[] = [input.query];
  try {
    const rewriter = (await runAgentJson(
      runtime,
      REWRITER_PROMPT,
      `用户问题：${input.query}\n意图：${intentType}`,
      pickTools(allTools, ["get_glossary"]),
    )) as { queries?: string[] };
    if (Array.isArray(rewriter.queries) && rewriter.queries.length > 0) {
      queries = rewriter.queries.filter(Boolean);
    }
  } catch (err) {
    console.warn("Rewrite 失败，使用原 query:", err);
  }

  // 3. Retrieve（Python 混合检索，多 query 合并去重）
  const resolvedDepts = input.deptIds && input.deptIds.length > 0 ? input.deptIds : deptIds;
  const seen = new Map<string, Chunk>();
  for (const q of queries) {
    const chunks = await retrieveChunks(config, q, resolvedDepts.length ? resolvedDepts : null, 5);
    for (const c of chunks) {
      if (c._id && !seen.has(c._id)) seen.set(c._id, c);
    }
  }
  const chunks = [...seen.values()].filter(c => c.doc_id && c.content?.trim()).slice(0, 8);

  let answerText = "现有文档未提供明确答案。";
  let verification: AnswerResult["verification"] = {
    status: "unverified", passed: false, has_evidence: false, score: null, issues: ["没有可用于核对的原文"],
  };
  let instructions = ANSWER_PROMPT.replace("{chunks}", formatChunks(chunks));
  let citations = toCitations(chunks);
  for (let i = 0; chunks.length && i <= MAX_VERIFY_RETRY; i++) {
    try {
      answerText = await runAgent(runtime, instructions, input.query);
    } catch {
      answerText = "检索到的文档原文：\n" + formatChunks(chunks.slice(0, 3));
      citations = citations.slice(0, 3);
      verification = {
        status: "extractive", passed: false, has_evidence: true, score: null, issues: ["原文摘录，未进行模型事实校验"],
      };
      break;
    }
    const refs = [...answerText.matchAll(/\[来源([0-9]+)\]/g)].map(match => Number(match[1]));
    if (!refs.length || refs.some(ref => ref < 1 || ref > chunks.length)) {
      verification = {status: "failed", passed: false, has_evidence: false, score: null, issues: ["答案缺少有效的正文引用编号"]};
    } else {
      try {
        const verdict = await runAgentJson(runtime, VERIFIER_PROMPT,
          `用户问题：${input.query}\n参考条款：${formatChunks(chunks)}\n答案：${answerText}`) as {
          passed?: unknown; score?: unknown; issues?: unknown;
        };
        if (typeof verdict?.passed !== "boolean") throw new Error("校验模型未返回有效判定");
        verification = {
          status: verdict.passed ? "passed" : "failed", passed: verdict.passed, has_evidence: true,
          score: typeof verdict.score === "number" && verdict.score >= 0 && verdict.score <= 1 ? verdict.score : null,
          issues: Array.isArray(verdict.issues) ? verdict.issues.filter((i): i is string => typeof i === "string") : [],
        };
      } catch {
        verification = {status: "unverified", passed: false, has_evidence: true, score: null, issues: ["校验模型未返回有效判定"]};
      }
    }
    if (verification.status !== "failed") break;
    instructions = ANSWER_PROMPT.replace("{chunks}", formatChunks(chunks)) +
      `\n\n上次回答存在以下问题，请修正：${verification.issues.join("；")}`;
  }

  return {
    sessionId,
    answer: answerText,
    citations,
    deptIds: resolvedDepts,
    intentType,
    confidence: needsCrossDept ? 0.75 : 0.8,
    verification,
  };
}
