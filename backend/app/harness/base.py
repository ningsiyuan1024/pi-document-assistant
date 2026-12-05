"""Harness 层共享类型：Intent / Answer / VerificationResult / Trace。"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import PureWindowsPath
from typing import Any, Literal

INTENT_TYPES = ("regulation_consult", "process_guide", "deadline_query", "complaint", "chitchat", "other")
SOURCE_REFERENCE = re.compile(r"\[来源([0-9]+)\]")


@dataclass
class Intent:
    type: str = "other"
    depts: list[str] = field(default_factory=list)
    user_role: str = "reader"
    entities: dict[str, Any] = field(default_factory=dict)
    needs_cross_dept: bool = False
    confidence: float = 0.5
    raw: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Intent":
        if not isinstance(data, dict):
            return cls()
        t = data.get("type", "other")
        if t not in INTENT_TYPES:
            t = "other"
        return cls(
            type=t,
            depts=[str(d) for d in (data.get("depts") or [])],
            user_role=str(data.get("user_role", "reader")),
            entities=data.get("entities") or {},
            needs_cross_dept=bool(data.get("needs_cross_dept", False)),
            confidence=float(data.get("confidence", 0.5)),
            raw=data,
        )


@dataclass
class Citation:
    doc_id: str = ""
    doc_title: str = ""
    dept_id: str = ""
    chunk_index: int = 0
    section_path: list[str] = field(default_factory=list)
    snippet: str = ""
    file_name: str = ""

    def attach_document(self, document: dict[str, Any]) -> None:
        self.doc_title = self.doc_title or document.get("title", "")
        self.dept_id = document.get("dept_id", self.dept_id)
        name = (document.get("source") or {}).get("file_name")
        if name:
            # Older records can contain a host path. Only expose a pack-relative name.
            path = PureWindowsPath(name)
            self.file_name = path.name if path.anchor or ".." in path.parts else path.as_posix()

    def to_dict(self) -> dict[str, Any]:
        return {
            "doc_id": self.doc_id,
            "doc_title": self.doc_title,
            "dept_id": self.dept_id,
            "chunk_index": self.chunk_index,
            "section_path": self.section_path,
            "snippet": self.snippet,
            "file_name": self.file_name,
        }


@dataclass
class Answer:
    content: str = ""
    citations: list[Citation] = field(default_factory=list)
    dept_ids: list[str] = field(default_factory=list)
    confidence: float = 0.5
    verification: dict[str, Any] = field(default_factory=dict)
    origin: Literal["model", "excerpt", "no_evidence"] = "model"

    @property
    def extractive(self) -> bool:
        return self.origin == "excerpt"

    def apply_verdict(self, verdict: VerificationResult) -> None:
        self.verification = verdict.to_dict()
        if verdict.status == "failed":
            self.content = "现有证据未能通过核验，无法给出可靠答复。"
            self.citations = []
            self.confidence = 0.0
            self.verification.update(has_evidence=False, issues=["最终答复未通过核验"])
        elif self.origin == "model" and verdict.has_evidence:
            # Publish the verified text and its actual sources in reading order.
            markers = list(dict.fromkeys(SOURCE_REFERENCE.findall(self.content)))
            self.citations = [self.citations[int(marker) - 1] for marker in markers]
            numbers = {marker: i for i, marker in enumerate(markers, start=1)}
            self.content = SOURCE_REFERENCE.sub(lambda m: f"[来源{numbers[m[1]]}]", self.content)
            self.verification["has_evidence"] = bool(self.citations)

    def to_dict(self) -> dict[str, Any]:
        return {
            "content": self.content,
            "citations": [c.to_dict() for c in self.citations],
            "dept_ids": self.dept_ids,
            "confidence": self.confidence,
            "verification": self.verification,
        }


@dataclass
class VerificationResult:
    status: Literal["passed", "failed", "extractive", "unverified"] = "unverified"
    score: float | None = None
    issues: list[str] = field(default_factory=list)
    has_evidence: bool = False

    @property
    def passed(self) -> bool:
        return self.status == "passed"

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "VerificationResult":
        passed = data.get("passed") if isinstance(data, dict) else None
        if not isinstance(passed, bool):
            return cls(issues=["校验模型未返回有效判定"], has_evidence=True)
        score = data.get("score")
        if type(score) not in (float, int) or not 0 <= score <= 1:
            score = None
        issues = data.get("issues")
        if not isinstance(issues, list) or not all(isinstance(i, str) for i in issues):
            issues = []
        return cls("passed" if passed else "failed", score, issues, has_evidence=True)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status, "passed": self.passed, "score": self.score,
            "issues": self.issues, "has_evidence": self.has_evidence,
        }
