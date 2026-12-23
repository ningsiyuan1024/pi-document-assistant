"""Embed document chat in an async application or call a running Wenshu service."""

from .client import DocumentClient, open_documents
from .schema import ChatReply, Source, Verification, WorkOrder, WorkPlan

__all__ = ["ChatReply", "DocumentClient", "Source", "Verification", "WorkOrder", "WorkPlan", "open_documents"]
