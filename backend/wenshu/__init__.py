"""Embed document chat in an async application or call a running Wenshu service."""

from .client import DocumentClient, open_documents
from .schema import ChatReply, Source, Verification

__all__ = ["ChatReply", "DocumentClient", "Source", "Verification", "open_documents"]
