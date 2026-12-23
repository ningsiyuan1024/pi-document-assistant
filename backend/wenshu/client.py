from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator, Optional, Sequence, Union

import httpx

from .schema import ChatReply, WorkOrder, WorkPlan, work_department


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

    async def work(
        self, goal: str, *, collections: Optional[Sequence[str]] = None, session_id: Optional[str] = None,
    ) -> WorkPlan:
        """Look up a request and prepare a private draft when the evidence permits it."""
        goal = goal.strip()
        if not goal or len(goal) > 2000:
            raise ValueError("goal must contain 1 to 2000 characters")
        reply = await self.ask(goal, collections=collections, session_id=session_id)
        applicability = (reply.route or {}).get("applicability")
        if (reply.trace_id and reply.verification.status in {"extractive", "passed"}
                and work_department(reply.citations, applicability)):
            return WorkPlan(reply=reply, draft=await self.prepare_work(goal, trace_id=reply.trace_id))
        return WorkPlan(reply=reply)

    async def prepare_work(self, goal: str, *, trace_id: str) -> WorkOrder:
        """Preview a departmental request grounded in a previous answer."""
        response = await self.http.post("api/v1/work", json={"goal": goal, "trace_id": trace_id})
        return WorkOrder.model_validate(response.raise_for_status().json()["data"])

    async def list_work(self, *, queue: bool = False) -> list[WorkOrder]:
        """List my orders or, for administrators, the department's open queue."""
        response = await self.http.get("api/v1/work", params={"queue": queue})
        return [WorkOrder.model_validate(row) for row in response.raise_for_status().json()["data"]]

    async def _order(self, order_id: str, action: str = "", **body: str) -> WorkOrder:
        if len(order_id) != 64 or any(c not in "0123456789abcdef" for c in order_id):
            raise ValueError("Invalid work order ID")
        url = f"api/v1/work/{order_id}"
        if action:
            response = await self.http.post(f"{url}/{action}", json=body)
        else:
            response = await self.http.get(url)
        return WorkOrder.model_validate(response.raise_for_status().json()["data"])

    async def get_work(self, order_id: str) -> WorkOrder:
        return await self._order(order_id)

    async def submit_work(self, order_id: str) -> WorkOrder:
        return await self._order(order_id, "submit")

    async def cancel_work(self, order_id: str) -> WorkOrder:
        return await self._order(order_id, "cancel")

    async def resolve_work(self, order_id: str, resolution: str) -> WorkOrder:
        return await self._order(order_id, "resolve", resolution=resolution)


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
