"""Public wire format shared by the SDK and the OpenAPI schema."""
from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field


class Source(BaseModel):
    model_config = ConfigDict(extra="allow")
    doc_id: str
    dept_id: str
    chunk_index: int
    snippet: str
    file_name: str = ""
    doc_title: str = ""
    section_path: list[str] = Field(default_factory=list)


def work_department(citations: list[Source], applicability: Optional[dict]) -> Optional[str]:
    """An answer may cite only a subset of the documents matched for this request."""
    if not citations or not citations[0].dept_id:
        return None
    scope = applicability or {}
    documents = scope.get("documents", [])
    models = set(scope.get("terms", {}).get("models", []))
    if len(models) > 1 and not models.issubset({doc.get("model") for doc in documents}):
        return None
    departments = {source.dept_id for source in citations}
    departments.update(doc.get("department") for doc in documents)
    return citations[0].dept_id if len(departments) == 1 else None


class Verification(BaseModel):
    model_config = ConfigDict(extra="allow")
    status: str
    passed: bool
    score: Optional[float] = None
    has_evidence: bool
    issues: list[str] = Field(default_factory=list)


class ChatReply(BaseModel):
    model_config = ConfigDict(extra="allow")
    session_id: str
    trace_id: Optional[str] = None
    route: Optional[dict] = None
    answer: str
    citations: list[Source]
    verification: Verification


class WorkOrder(BaseModel):
    id: str
    trace_id: str
    owner_id: str
    dept_id: str
    goal: str
    title: str
    suggested_steps: list[str]
    planner: Literal["pi", "local"]
    citations: list[Source]
    status: Literal["draft", "open", "resolved", "cancelled"]
    created_at: str
    submitted_at: Optional[str] = None
    closed_at: Optional[str] = None
    resolved_by: Optional[str] = None
    resolution: Optional[str] = None


class WorkPlan(BaseModel):
    reply: ChatReply
    draft: Optional[WorkOrder] = None
