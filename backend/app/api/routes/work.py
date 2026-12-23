"""Authenticated work order API. The request body cannot set routing or status."""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from app.api.deps import require_admin, require_user, scope_dept
from app.api.schemas import ApiResponse
from app.harness.work import WorkAgent, WorkConflict, WorkNotFound
from wenshu.schema import WorkOrder


router = APIRouter(prefix="/work", tags=["work"])


class DraftRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    trace_id: str = Field(min_length=1, max_length=128)
    goal: str = Field(min_length=1, max_length=2000)


class Resolution(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    resolution: str = Field(min_length=1, max_length=2000)


class OrderResponse(ApiResponse):
    data: WorkOrder


class ListResponse(ApiResponse):
    data: list[WorkOrder]


async def work_agent(request: Request):
    container = request.app.state.container
    try:
        yield WorkAgent(container.store, container.pi_runtime)
    except WorkNotFound as exc:
        raise HTTPException(404, "找不到对应的记录") from exc
    except WorkConflict as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("")
async def prepare(body: DraftRequest, user: dict = Depends(require_user),
                  agent: WorkAgent = Depends(work_agent)) -> OrderResponse:
    return OrderResponse(data=await agent.prepare(user, body.trace_id, body.goal))


@router.get("")
async def orders(queue: bool = False, user: dict = Depends(require_user),
                 agent: WorkAgent = Depends(work_agent)) -> ListResponse:
    if queue and user["role"] != "admin":
        raise HTTPException(403, "需要部门处理权限")
    query = {"status": "open"} if queue else {"owner_id": user["id"]}
    if dept := scope_dept(user):
        query["dept_id"] = dept
    return ListResponse(data=await agent.store.find("work_orders", query))


@router.get("/{order_id}")
async def read(order_id: str, user: dict = Depends(require_user),
               agent: WorkAgent = Depends(work_agent)) -> OrderResponse:
    return OrderResponse(data=await agent.read(user, order_id))


@router.post("/{order_id}/resolve")
async def resolve(order_id: str, body: Resolution, user: dict = Depends(require_admin),
                  agent: WorkAgent = Depends(work_agent)) -> OrderResponse:
    return OrderResponse(data=await agent.transition(user, order_id, "resolve", body.resolution))


@router.post("/{order_id}/{action}")
async def act(order_id: str, action: Literal["submit", "cancel"], user: dict = Depends(require_user),
              agent: WorkAgent = Depends(work_agent)) -> OrderResponse:
    return OrderResponse(data=await agent.transition(user, order_id, action))
