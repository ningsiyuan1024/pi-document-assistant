"""构建有来源、权限和长度预算的记忆上下文。"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from app.memory.episodic import EpisodicMemory
from app.memory.learning import LearningMemory
from app.memory.organization import OrganizationMemory
from app.memory.user_semantic import UserSemanticMemory
from app.memory.working import WorkingMemory
from app.storage.store import DataStore


@dataclass
class MemoryContext:
    session: dict[str, Any] = field(default_factory=dict)
    user_items: list[dict[str, Any]] = field(default_factory=list)
    org_items: list[dict[str, Any]] = field(default_factory=list)
    procedures: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    evidence_chunks: list[dict[str, Any]] = field(default_factory=list)
    memory_ids: list[str] = field(default_factory=list)

    def prompt_text(self) -> str:
        sections: list[str] = []
        summary = self.session.get("summary")
        entities = self.session.get("entities") or {}
        recent = self.session.get("recent_messages") or []
        if summary:
            sections.append(f"会话摘要：{summary}")
        if entities:
            sections.append(f"会话提及的实体（需核对原文）：{entities}")
        if recent:
            sections.append("最近对话：" + " | ".join(f"{m.get('role')}:{m.get('content')}" for m in recent))
        if self.user_items:
            sections.append("用户明确偏好/资料：" + "；".join(f"{m.get('key')}={m.get('value')}" for m in self.user_items))
        if self.org_items:
            sections.append("组织记忆提示（必须回查其官方来源）：" + "；".join(m.get("content", "") for m in self.org_items))
        return "\n".join(sections)


class MemoryContextBuilder:
    def __init__(
        self, store: DataStore, working: WorkingMemory, episodic: EpisodicMemory,
        user_semantic: UserSemanticMemory, organization: OrganizationMemory, learning: LearningMemory,
        max_chars: int = 6000, user_limit: int = 8, org_limit: int = 8, recent_limit: int = 10,
        *, max_tokens: int = 4096, tokenizer_path: str = "",
    ) -> None:
        self.store = store
        self.working = working
        self.episodic = episodic
        self.user_semantic = user_semantic
        self.organization = organization
        self.learning = learning
        self.max_chars = max_chars
        self.max_tokens = max_tokens
        self.tokenizer = None
        if tokenizer_path:
            try:
                from tokenizers import Tokenizer
            except ImportError as exc:
                raise RuntimeError("Install the tokenizer extra to load a local tokenizer.json") from exc
            self.tokenizer = Tokenizer.from_file(tokenizer_path)
            self.tokenizer.no_truncation()
            self.tokenizer.no_padding()
        self.user_limit = user_limit
        self.org_limit = org_limit
        self.recent_limit = recent_limit

    async def build(
        self, session_id: str, user_id: str, query: str, dept_ids: list[str] | None = None,
        role: str = "student", include_organization: bool = True, *, include_procedures: bool = True,
    ) -> MemoryContext:
        state = await self.working.get_context(session_id)
        summary = await self.episodic.get_summary(session_id, user_id)
        session = {
            "summary": (summary or {}).get("summary", state.get("summary", "")),
            "entities": {**((summary or {}).get("resolved_entities") or {}), **(state.get("entities") or {})},
            "recent_messages": (state.get("messages") or [])[-self.recent_limit:],
            "active_dept_ids": state.get("active_dept_ids") or [],
        }
        users = await self.user_semantic.recall(user_id, query, self.user_limit)
        org = await self.organization.recall(query, dept_ids or [], role, self.org_limit) if include_organization and dept_ids else []
        procedures = await self.learning.recall(query, dept_ids) if include_procedures and dept_ids else {}
        context = MemoryContext(
            session=session, user_items=users, org_items=org, procedures=procedures,
            memory_ids=[m["_id"] for m in users + org],
        )
        self._apply_budget(context)
        scope = None if "dept_all" in (dept_ids or []) else dept_ids
        context.evidence_chunks = await self.organization.source_chunks(context.org_items, scope)
        return context

    def _apply_budget(self, context: MemoryContext) -> None:
        while not self._fits(context.prompt_text()):
            if context.org_items:
                context.org_items.pop()
            elif context.user_items:
                context.user_items.pop()
            elif context.session.get("recent_messages"):
                context.session["recent_messages"].pop(0)
            elif context.session.get("summary"):
                summary = context.session["summary"]
                overflow = max(1, len(context.prompt_text()) - self.max_chars, len(summary) // 8)
                context.session["summary"] = summary[overflow:]
            elif context.session.get("entities"):
                context.session["entities"].pop(next(iter(context.session["entities"])))
            else:
                break
        retained = {item["_id"] for item in context.user_items + context.org_items}
        context.memory_ids = [id_ for id_ in context.memory_ids if id_ in retained]

    def _units(self, text: str) -> int:
        if self.tokenizer is not None:
            return len(self.tokenizer.encode(text, add_special_tokens=False).ids)
        return len(text.encode("utf-8"))

    def _fits(self, text: str) -> bool:
        return len(text) <= self.max_chars and self._units(text) <= self.max_tokens

    def render(self, context: MemoryContext, forwarded: str = "") -> str:
        local = context.prompt_text()
        # Keep retrieved local items whole; only surplus space can carry context
        # forwarded by the orchestrator. Remove the oldest forwarded text first.
        extra = forwarded[-self.max_chars:] if self.max_chars else ""
        while extra:
            combined = "\n".join(part for part in (extra, local) if part)
            if self._fits(combined):
                return combined
            extra = extra[max(1, len(combined) - self.max_chars, len(extra) // 4):]
        return local

    def budget_record(self, rendered: str) -> dict[str, Any]:
        return {"unit": "tokenizer_tokens" if self.tokenizer is not None else "utf8_bytes",
                "used": self._units(rendered), "limit": self.max_tokens,
                "characters": len(rendered), "character_limit": self.max_chars}

    async def record_usage(
        self, context: MemoryContext, session_id: str, trace_id: str, user_id: str = ""
    ) -> None:
        for memory_id in context.memory_ids:
            await self.store.upsert("memory_usage", {
                "_id": "muse_" + uuid.uuid4().hex, "memory_id": memory_id,
                "session_id": session_id, "trace_id": trace_id,
                "user_id": user_id,
                "created_at": datetime.now(timezone.utc),
            })
