"""Public wire format shared by the SDK and the OpenAPI schema."""
from __future__ import annotations

from typing import Optional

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
