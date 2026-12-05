"""对话接口：非流式 + SSE 流式 + 会话历史。"""
from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse

from app.api.schemas import ApiResponse, ChatRequest, ChatResponse
from app.api.deps import require_user
from app.utils.logging import get_logger

logger = get_logger(__name__)
router = APIRouter(prefix="/chat", tags=["chat"])


async def _assert_session_owner(container, session_id: str, user_id: str, *, require_exists: bool = False) -> None:
    if not session_id:
        return
    traces = await container.store.find("traces", {"session_id": session_id}, limit=1)
    events = await container.store.find("conversation_events", {"session_id": session_id}, limit=1)
    owner = (events[0].get("user_id") if events else None) or (traces[0].get("user_id") if traces else None)
    if require_exists and not owner:
        raise HTTPException(status_code=404, detail="会话不存在")
    if owner and owner != user_id:
        raise HTTPException(status_code=404, detail="会话不存在")


def _chat_departments(requested: list[str] | None, user: dict) -> list[str] | None:
    department = user.get("dept_id")
    if not department:
        return requested
    if requested and any(value != department for value in requested):
        raise HTTPException(status_code=403, detail="无权访问该部门")
    return [department]


@router.post("", response_model=ChatResponse, response_model_exclude_unset=True)
async def chat(req: ChatRequest, request: Request, user: dict = Depends(require_user)):
    container = request.app.state.container
    await _assert_session_owner(container, req.session_id or "", user["id"])
    result = await container.orchestrator.answer(
        query=req.query,
        session_id=req.session_id or "",
        user_id=user["id"],
        dept_ids=_chat_departments(req.dept_ids, user),
        authenticated_role=user.get("role") or "",
    )
    return ApiResponse(data=result)


@router.post("/stream")
async def chat_stream(req: ChatRequest, request: Request, user: dict = Depends(require_user)):
    container = request.app.state.container
    await _assert_session_owner(container, req.session_id or "", user["id"])

    departments = _chat_departments(req.dept_ids, user)

    result = await container.orchestrator.answer(
        req.query, session_id=req.session_id or "", user_id=user["id"], dept_ids=departments,
        authenticated_role=user.get("role") or "",
    )
    content = result["answer"]
    metadata = {key: value for key, value in result.items() if key != "answer"}

    async def event_stream():
        for start in range(0, len(content), 16):
            delta = json.dumps({"delta": content[start:start + 16]}, ensure_ascii=False)
            yield f"data: {delta}\n\n"
        final = json.dumps({"delta": "", **metadata}, ensure_ascii=False)
        yield f"event: result\ndata: {final}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(event_stream(), media_type="text/event-stream")


async def _history_from_traces(container, session_id: str) -> list[dict]:
    """从持久化 trace 重建会话历史（Redis 工作记忆过期后仍可恢复）。"""
    traces = await container.store.find("traces", {"session_id": session_id})
    traces.sort(key=lambda t: t.get("created_at", ""))
    messages: list[dict] = []
    for t in traces:
        messages.append({"role": "user", "content": t.get("query", "")})
        messages.append(
            {
                "role": "assistant",
                "content": t.get("answer", ""),
                "citations": t.get("citations") or [],
                "verification": t.get("verification") or {},
                "query": t.get("query", ""),
            }
        )
    return messages


async def _history_from_events(container, session_id: str, user_id: str) -> list[dict]:
    events = await container.episodic_memory.session_events(session_id, user_id)
    messages: list[dict] = []
    for event in events:
        if event.get("type") not in {"user_message", "assistant_message"}:
            continue
        row = {"role": "user" if event["type"] == "user_message" else "assistant", "content": event.get("content", "")}
        if event["type"] == "assistant_message":
            row["citations"] = (event.get("metadata") or {}).get("citations", [])
            row["verification"] = (event.get("metadata") or {}).get("verification", {})
        messages.append(row)
    return messages


@router.get("/sessions", response_model=ApiResponse)
async def list_sessions(request: Request, user: dict = Depends(require_user)):
    """列出某用户的历史会话（按最近活跃时间倒序），供前端“最近”边栏使用。"""
    container = request.app.state.container
    summaries = await container.store.find("conversation_summaries", {"user_id": user["id"]})
    if summaries:
        def _session_title(summary: dict) -> str:
            raw = (summary.get("summary") or "新对话").split(" | ", 1)[0].strip()
            return (raw[5:] if raw.startswith("user:") else raw)[:50] or "新对话"

        sessions = [
            {
                "session_id": s["session_id"], "title": _session_title(s),
                "message_count": await container.store.count("conversation_events", {"session_id": s["session_id"]}),
                "updated_at": str(s.get("updated_at", "")),
            } for s in summaries
        ]
        return ApiResponse(data=sorted(sessions, key=lambda s: s["updated_at"], reverse=True))
    traces = await container.store.find("traces", {"user_id": user["id"]})
    # 按时间升序，保证 title 取会话首条提问
    traces.sort(key=lambda t: t.get("created_at", ""))
    groups: dict[str, dict] = {}
    for t in traces:
        sid = t.get("session_id") or ""
        if not sid:
            continue
        g = groups.setdefault(
            sid,
            {"session_id": sid, "title": "", "message_count": 0, "updated_at": ""},
        )
        if not g["title"]:
            g["title"] = (t.get("query") or "")[:50]
        g["message_count"] += 2  # 一问一答
        ts = t.get("created_at", "") or ""
        if ts > g["updated_at"]:
            g["updated_at"] = ts
    sessions = sorted(groups.values(), key=lambda s: s["updated_at"], reverse=True)
    return ApiResponse(data=sessions)


@router.get("/{session_id}/history", response_model=ApiResponse)
async def history(session_id: str, request: Request, user: dict = Depends(require_user)):
    container = request.app.state.container
    await _assert_session_owner(container, session_id, user["id"], require_exists=True)
    # 优先用持久化 trace 重建完整历史；空会话回退工作记忆
    messages = await _history_from_events(container, session_id, user["id"])
    if not messages:
        messages = await _history_from_traces(container, session_id)
    if not messages:
        messages = await container.working_memory.history(session_id)
    return ApiResponse(data=messages)


@router.delete("/{session_id}", response_model=ApiResponse)
async def clear_session(session_id: str, request: Request, user: dict = Depends(require_user)):
    container = request.app.state.container
    await _assert_session_owner(container, session_id, user["id"], require_exists=True)
    await container.working_memory.clear(session_id)
    await container.episodic_memory.delete_session(session_id, user["id"])
    # 同步删除该会话的持久 trace，使其从“最近”历史列表中移除
    for t in await container.store.find("traces", {"session_id": session_id}):
        await container.store.delete("traces", t["_id"])
    return ApiResponse(data={"cleared": session_id})
