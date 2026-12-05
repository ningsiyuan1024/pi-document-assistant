from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator, Optional, Sequence, Union

import httpx

from .schema import ChatReply


class DocumentClient:
    """Use an authenticated httpx client. Its caller owns the connection and credentials."""

    def __init__(self, http: httpx.AsyncClient):
        self.http = http

    async def ask(
        self, question: str, *, session_id: Optional[str] = None,
        collections: Optional[Sequence[str]] = None,
    ) -> ChatReply:
        if not question.strip():
            raise ValueError("question must contain text")
        body = {"query": question}
        if session_id is not None:
            body["session_id"] = session_id
        if collections is not None:
            if isinstance(collections, str) or not collections or any(not key.strip() for key in collections):
                raise ValueError("collections must be a nonempty sequence of collection IDs")
            body["dept_ids"] = list(collections)
        response = await self.http.post("api/v1/chat", json=body)
        response.raise_for_status()
        envelope = response.json()
        if envelope["code"] != 0:
            raise RuntimeError(envelope.get("message") or "chat request failed")
        return ChatReply.model_validate(envelope["data"])


@asynccontextmanager
async def open_documents(
    path: Union[str, Path], *, embedding_directory: Optional[Union[str, Path]] = None, strict_excerpts: bool = False,
) -> AsyncIterator[DocumentClient]:
    """Open a private offline workspace for one trusted host application, for this context's lifetime."""
    from scripts.local_demo import create_local_app

    app = create_local_app(Path(path), embedding_directory=Path(embedding_directory) if embedding_directory else None,
                           strict_excerpts=strict_excerpts)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://wenshu.local/", trust_env=False,
    ) as http:
        login = await http.post("api/v1/auth/login", json={"username": "student", "password": "student123"})
        login.raise_for_status()
        http.headers["Authorization"] = "Bearer " + login.json()["data"]["token"]
        yield DocumentClient(http)
