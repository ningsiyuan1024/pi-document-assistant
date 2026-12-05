"""组织知识记忆：带来源、版本、审核、时效和部门权限的派生知识。"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from app.memory.policy import MemoryPolicy
from app.memory.facts import FactPlane
from app.storage.store import DataStore


class OrganizationMemory:
    def __init__(self, store: DataStore, facts: FactPlane) -> None:
        self.store = store
        self.facts = facts

    async def publish(
        self, scope: str, memory_type: str, title: str, content: str,
        source_refs: list[dict[str, Any]], dept_id: str = "", authority: str = "official_document",
        review_status: str = "approved", access_scope: list[str] | None = None,
        effective_from: Any = None, effective_to: Any = None, actor_id: str = "system",
    ) -> dict[str, Any]:
        if memory_type in {"faq", "procedure_tip", "conflict_resolution"} and not source_refs:
            raise ValueError("组织知识必须绑定官方来源")
        verified_refs = await self.facts.validate_refs(source_refs, [dept_id] if scope == "department" else None)
        if len(verified_refs) != len(source_refs):
            raise ValueError("组织知识来源无效或文档非 active")
        item = {
            "_id": "orgmem_" + uuid.uuid4().hex, "scope": scope, "dept_id": dept_id,
            "type": memory_type, "title": title, "content": content,
            "source_refs": verified_refs, "source_doc_ids": sorted({r["doc_id"] for r in verified_refs}),
            "authority": authority, "confidence": 1.0, "review_status": review_status,
            "effective_from": effective_from, "effective_to": effective_to, "status": "active",
            "access_scope": access_scope or ["student", "teacher", "admin"],
            "usage_count": 0, "revision": 1, "created_by": actor_id,
            "created_at": datetime.now(timezone.utc), "updated_at": datetime.now(timezone.utc),
        }
        await self.store.upsert("org_memory_items", item)
        return item

    async def recall(
        self, query: str, dept_ids: list[str], role: str = "student", limit: int = 8
    ) -> list[dict[str, Any]]:
        from app.retrieval.bm25 import tokenize

        q_tokens = set(tokenize(query))
        candidates = [
            row for row in await self.store.find("org_memory_items", {"status": "active"})
            if MemoryPolicy.org_item_readable(row, dept_ids, role)
        ]
        valid: list[tuple[float, dict[str, Any]]] = []
        for item in candidates:
            refs = item.get("source_refs") or []
            item_scope = [item["dept_id"]] if item.get("scope") == "department" else None
            sources = await self.facts.resolve_refs(refs, item_scope)
            if len(sources) != len(refs):
                await self._mark_stale(item, "source_document_inactive_or_version_changed")
                continue
            if dept_ids and "dept_all" not in dept_ids and any(c["dept_id"] not in dept_ids for c in sources):
                continue
            text_tokens = set(tokenize(f"{item.get('title', '')} {item.get('content', '')}"))
            relevance = len(q_tokens & text_tokens) / max(len(q_tokens), 1) if q_tokens else 0.0
            score = relevance * MemoryPolicy.authority(item)
            if score > 0:
                valid.append((score, item))
        valid.sort(key=lambda pair: pair[0], reverse=True)
        return [item for _, item in valid[:limit]]

    async def source_chunks(self, items: list[dict[str, Any]], dept_ids: list[str] | None = None) -> list[dict[str, Any]]:
        seen: set[str] = set()
        chunks: list[dict[str, Any]] = []
        for item in items:
            refs = item.get("source_refs") or []
            sources = await self.facts.resolve_refs(refs, dept_ids)
            if len(sources) != len(refs):
                continue
            await self.store.increment("org_memory_items", item["_id"], "usage_count", 1)
            for chunk in sources:
                if chunk["id"] not in seen:
                    chunks.append(chunk)
                    seen.add(chunk["id"])
        return chunks

    async def invalidate_document(self, doc_id: str, reason: str = "document_inactive") -> int:
        changed = 0
        for item in await self.store.find("org_memory_items", {"status": "active"}):
            if doc_id in (item.get("source_doc_ids") or []):
                await self._mark_stale(item, reason)
                changed += 1
        return changed

    async def _mark_stale(self, item: dict[str, Any], reason: str) -> None:
        item.update({"status": "stale", "stale_reason": reason, "updated_at": datetime.now(timezone.utc)})
        await self.store.upsert("org_memory_items", item)
