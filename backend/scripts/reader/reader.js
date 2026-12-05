"use strict";

const form = document.getElementById("ask");
const question = document.getElementById("question");
const send = document.getElementById("send");
const reset = document.getElementById("reset");
const status = document.getElementById("status");
const conversation = document.getElementById("conversation");
const department = document.getElementById("department");
const sample = document.getElementById("sample");
let token = "";
let sessionId = null;
let busy = false;

async function request(path, body, bearer = "") {
  const headers = {};
  if (body) headers["Content-Type"] = "application/json";
  if (bearer) headers.Authorization = "Bearer " + bearer;
  const response = await fetch("/api/v1" + path, {
    method: body ? "POST" : "GET",
    headers,
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!response.ok) {
    const error = new Error("本机服务返回 HTTP " + response.status);
    error.status = response.status;
    throw error;
  }
  const result = await response.json();
  if (result.code !== 0) throw new Error(result.message);
  return result.data;
}

async function login() {
  const data = await request("/auth/login", { username: "student", password: "student123" });
  token = data.token;
}

function setBusy(value) {
  busy = value;
  question.readOnly = value;
  send.disabled = value || !question.value.trim();
  reset.disabled = value || !sessionId;
  department.disabled = value;
  sample.disabled = value;
}

function showTurn(query, data) {
  const article = document.createElement("article");
  const title = document.createElement("h2");
  title.textContent = query;
  const verdict = document.createElement("p");
  verdict.className = "verdict";
  const labels = {
    clarification: "需要补充条件",
    extractive: "原文摘录",
    passed: "已通过校验",
    failed: "校验未通过",
    unverified: data.verification?.has_evidence ? "待核实" : "缺少文档依据",
  };
  verdict.textContent = labels[data.verification?.status] || "待核实";
  const answer = document.createElement("p");
  answer.className = "answer";
  answer.textContent = data.answer;
  article.append(title, verdict, answer);
  for (const [index, citation] of (data.citations || []).entries()) {
    const source = document.createElement("details");
    source.open = true;
    const label = document.createElement("summary");
    label.textContent = "来源 " + (index + 1) + " · " + (citation.file_name || citation.doc_title || "文档");
    const quote = document.createElement("blockquote");
    quote.textContent = citation.snippet;
    source.append(label, quote);
    article.append(source);
  }
  conversation.append(article);
  article.scrollIntoView({ block: "start" });
}

function newConversation() {
  sessionId = null;
  conversation.replaceChildren();
  question.value = "";
  status.textContent = "已开始新对话";
  setBusy(false);
  question.focus();
}

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  const query = question.value.trim();
  if (!query || busy) return;
  setBusy(true);
  status.textContent = "正在查找文档…";
  const body = { query, session_id: sessionId };
  if (department.value) body.dept_ids = [department.value];
  try {
    if (!token) await login();
    let reply;
    try {
      reply = await request("/chat", body, token);
    } catch (error) {
      if (error.status !== 401) throw error;
      await login();
      reply = await request("/chat", body, token);
    }
    sessionId = reply.session_id;
    showTurn(query, reply);
    question.value = "";
    status.textContent = "可继续追问";
  } catch (error) {
    status.textContent = "提问失败。请检查本机服务后重试。" + (error.status ? " HTTP " + error.status : "");
  } finally {
    setBusy(false);
    question.focus({ preventScroll: true });
  }
});

question.addEventListener("input", () => { send.disabled = busy || !question.value.trim(); });
question.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing && event.keyCode !== 229) {
    event.preventDefault();
    form.requestSubmit();
  }
});
sample.addEventListener("click", () => {
  question.value = sample.textContent;
  form.requestSubmit();
});
reset.addEventListener("click", newConversation);
department.addEventListener("change", newConversation);

async function connect() {
  setBusy(true);
  try {
    await login();
    const departments = await request("/departments", null, token);
    for (const item of departments) department.add(new Option(item.name || item._id, item._id));
    document.getElementById("scope").hidden = departments.length < 2;
    status.textContent = "已连接本机资料";
  } catch {
    status.textContent = "连接失败。请检查本机服务，或发送问题重试。";
  } finally {
    setBusy(false);
  }
}
connect();
