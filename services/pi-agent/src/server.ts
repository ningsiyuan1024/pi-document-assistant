/**
 * Fastify HTTP 服务：对外暴露 /answer 与 /loop/run，供 Python 后端（或前端）调用。
 */
import Fastify, { type FastifyInstance } from "fastify";
import { Type } from "typebox";
import { Value } from "typebox/value";
import type { Config } from "./config.js";
import type { Runtime } from "./runtime.js";
import { answer } from "./orchestrator.js";
import { runLoop } from "./loop.js";
import { AGENT_TYPES, executeAgent } from "./agents.js";
import { timingSafeEqual } from "node:crypto";

const AgentRequest = Type.Object({
  agentType: Type.Union(AGENT_TYPES.map((type) => Type.Literal(type))),
  systemPrompt: Type.String({ minLength: 1 }),
  prompt: Type.String({ minLength: 1 }),
  outputMode: Type.Optional(Type.Union([Type.Literal("text"), Type.Literal("json")])),
  allowedTools: Type.Optional(Type.Array(Type.String())),
  timeoutMs: Type.Optional(Type.Number()),
  traceId: Type.Optional(Type.String()),
});
const TOOL_NAMES = new Set([
  "retrieve_documents", "lookup_calendar", "list_departments", "get_glossary",
  "submit_feedback", "list_pending_feedback", "save_skill", "save_hook", "save_rule",
]);

function internalAuthorized(config: Config, header: string | string[] | undefined): boolean {
  if (!config.internalApiToken || typeof header !== "string") return false;
  // 长度不同直接失败；长度相同再用 timingSafeEqual，避免共享令牌时序泄漏。
  const expected = Buffer.from(config.internalApiToken);
  const supplied = Buffer.from(header);
  return expected.length === supplied.length && timingSafeEqual(expected, supplied);
}

export function buildApp(config: Config, runtime: Runtime): FastifyInstance {
  const app = Fastify({ logger: false });

  app.get("/health", async () => ({ status: "ok", service: "wenshu-pi-agent" }));

  app.post("/v1/agent/run", async (req, reply) => {
    if (!internalAuthorized(config, req.headers["x-internal-token"])) {
      return reply.code(config.internalApiToken ? 401 : 503).send({
        code: 1, message: config.internalApiToken ? "内部服务令牌无效" : "内部服务令牌未配置",
      });
    }
    const body = req.body;
    if (!Value.Check(AgentRequest, body)) {
      return reply.code(400).send({ code: 1, message: "Agent 请求参数非法" });
    }
    if (body.systemPrompt.length > 32_000 || body.prompt.length > 128_000) {
      return reply.code(413).send({ code: 1, message: "Agent prompt 超出大小限制" });
    }
    const outputMode = body.outputMode ?? "json";
    const allowedTools = body.agentType === "work_plan"
      ? [] : (body.allowedTools ?? []).filter((name) => TOOL_NAMES.has(name));
    const timeoutMs = Math.max(250, Math.min(body.timeoutMs ?? 30_000, 120_000));
    const controller = new AbortController();
    let timeoutHandle: ReturnType<typeof setTimeout> | undefined;
    try {
      const timeout = new Promise<never>((_, reject) => {
        timeoutHandle = setTimeout(() => {
          reject(new Error(`pi agent timeout after ${timeoutMs}ms`));
          controller.abort();
        }, timeoutMs);
      });
      const execution = executeAgent(
        runtime.runtime, body.agentType, body.systemPrompt, body.prompt, outputMode, allowedTools, controller.signal,
      );
      const result = await Promise.race([execution, timeout]);
      return {
        code: 0, message: "ok",
        data: { ...result, traceId: body.traceId ?? "", allowedTools },
      };
    } catch (err) {
      req.log.error(err);
      return reply.code(502).send({ code: 1, message: String(err) });
    } finally {
      if (timeoutHandle !== undefined) clearTimeout(timeoutHandle);
    }
  });

  app.post("/answer", async (req, reply) => {
    if (!internalAuthorized(config, req.headers["x-internal-token"])) {
      return reply.code(config.internalApiToken ? 401 : 503).send({ code: 1, message: "内部服务未授权" });
    }
    const body = (req.body ?? {}) as {
      query?: string;
      sessionId?: string;
      userId?: string;
      deptIds?: string[] | null;
    };
    if (!body.query) {
      return reply.code(400).send({ code: 1, message: "query 必填" });
    }
    try {
      const result = await answer(runtime.runtime, config, {
        query: body.query,
        sessionId: body.sessionId,
        userId: body.userId ?? "anonymous",
        deptIds: body.deptIds ?? null,
      });
      console.log(`[pi-agent] /answer handled: "${body.query.slice(0, 40)}" -> ${result.answer.length} chars, intent=${result.intentType}`);
      return { code: 0, message: "ok", data: result };
    } catch (err) {
      req.log.error(err);
      return reply.code(500).send({ code: 1, message: String(err) });
    }
  });

  app.post("/loop/run", async (req, reply) => {
    if (!internalAuthorized(config, req.headers["x-internal-token"])) {
      return reply.code(config.internalApiToken ? 401 : 503).send({ code: 1, message: "内部服务未授权" });
    }
    const data = await runLoop(runtime.runtime, config);
    return { code: 0, message: "ok", data };
  });

  return app;
}
