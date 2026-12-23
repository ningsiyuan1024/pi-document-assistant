"""Exercise the public SDK and authenticated routes with an offline support desk."""
import asyncio
from contextlib import AsyncExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.harness.work import WorkAgent
from scripts.local_demo import create_local_app
from wenshu import DocumentClient


PACK = Path(__file__).resolve().parents[2] / "examples" / "service-desk"
GOAL = "Desk-D10 按绿色打印键后仍然没有回执，请帮我报修。"


@pytest.fixture
async def desk():
    app = create_local_app(PACK)
    async with AsyncExitStack() as stack:
        await stack.enter_async_context(app.router.lifespan_context(app))

        async def login(name, password):
            http = await stack.enter_async_context(httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://desk.local/", trust_env=False,
            ))
            res = await http.post("api/v1/auth/login", json={"username": name, "password": password})
            http.headers["Authorization"] = "Bearer " + res.raise_for_status().json()["data"]["token"]
            return DocumentClient(http)

        yield (await login("student", "student123"), await login("admin", "admin123"),
               await login("jwc_admin", "admin123"), app.state.container.store)


async def test_private_draft_to_department_queue_and_receipt(desk):
    reader, admin, other, _ = desk
    plan = await reader.work(GOAL)
    draft = plan.draft
    assert draft.status == "draft" and draft.dept_id == "equipment" and draft.planner == "local"
    assert draft.citations == plan.reply.citations and draft.trace_id == plan.reply.trace_id
    assert await admin.list_work(queue=True) == []
    assert (await admin.http.get(f"api/v1/work/{draft.id}")).status_code == 404
    assert (await admin.http.post("api/v1/work", json={"trace_id": draft.trace_id, "goal": GOAL})).status_code == 404
    assert (await reader.http.get("api/v1/work?queue=true")).status_code == 403
    assert (await reader.http.post("api/v1/work", json={
        "trace_id": draft.trace_id, "goal": GOAL, "dept_id": "other", "status": "open",
    })).status_code == 422
    first, second = await asyncio.gather(reader.submit_work(draft.id), reader.submit_work(draft.id))
    assert first == second and first.status == "open"
    assert await reader.prepare_work(GOAL, trace_id=draft.trace_id) == first
    assert await admin.list_work(queue=True) == [first]
    assert await other.list_work(queue=True) == []
    url = f"api/v1/work/{draft.id}"
    assert (await other.http.get(url)).status_code == 404
    assert (await other.http.post(f"{url}/resolve", json={"resolution": "完成"})).status_code == 404
    assert (await reader.http.post(f"{url}/resolve", json={"resolution": "完成"})).status_code == 403
    assert (await admin.http.post(f"{url}/cancel")).status_code == 404
    assert (await admin.http.post(f"{url}/resolve", json={"resolution": " "})).status_code == 422
    results = await asyncio.gather(*(admin.http.post(f"{url}/resolve", json={"resolution": text})
                                     for text in ("清理纸槽", "更换纸卷")))
    assert sorted(r.status_code for r in results) == [200, 409]
    receipt = await reader.get_work(draft.id)
    assert receipt.status == "resolved" and receipt.resolution in {"清理纸槽", "更换纸卷"}
    assert await reader.list_work() == [receipt] and await admin.list_work(queue=True) == []
    assert (await reader.http.post(f"{url}/cancel")).status_code == 409


async def test_clarification_and_withdrawal_do_not_create_queue_items(desk):
    reader, admin, _, _ = desk
    plan = await reader.work("领取回执时按哪个键？")
    assert plan.draft is None and plan.reply.verification.status == "clarification"
    response = await reader.http.post("api/v1/work", json={"trace_id": plan.reply.trace_id, "goal": GOAL})
    assert response.status_code == 409 and await reader.list_work() == []
    draft = (await reader.work(GOAL, session_id=plan.reply.session_id)).draft
    cancelled = await reader.cancel_work(draft.id)
    assert await reader.cancel_work(draft.id) == cancelled
    assert (await reader.http.post(f"api/v1/work/{draft.id}/submit")).status_code == 409
    fresh = await reader.prepare_work("重新报修", trace_id=draft.trace_id)
    await reader.submit_work(fresh.id)
    assert (await reader.cancel_work(fresh.id)).status == "cancelled"
    assert await admin.list_work(queue=True) == []
    assert (await admin.http.post(f"api/v1/work/{fresh.id}/resolve", json={"resolution": "完成"})).status_code == 409


async def test_software_issue_routes_by_source_and_limits_department_queue(desk):
    reader, admin, operator, store = desk
    account = await store.get("users", "jwc_admin")
    await store.upsert("users", {**account, "dept_id": "software"})
    device = (await reader.work(GOAL)).draft
    await reader.submit_work(device.id)
    issue = (await reader.work("云笺 2.10 怎样导出回执？请帮忙排查。")).draft
    assert issue.dept_id == "software" and issue.citations[0].file_name == "software/2.10.txt"
    submitted = await reader.submit_work(issue.id)
    assert len(await admin.list_work(queue=True)) == 2
    assert await operator.list_work(queue=True) == [submitted]
    assert (await operator.resolve_work(issue.id, "已指导用户下载归档")).status == "resolved"
    assert await operator.list_work(queue=True) == []


async def test_one_relevant_excerpt_cannot_narrow_a_two_department_request(desk):
    reader, admin, _, _ = desk
    goal = "Desk-D10 和云笺 2.10 都不能下载归档，请排查。"
    plan = await reader.work(goal)
    assert {doc["department"] for doc in plan.reply.route["applicability"]["documents"]} == {"equipment", "software"}
    assert plan.reply.citations
    assert plan.draft is None
    response = await reader.http.post("api/v1/work", json={"goal": goal, "trace_id": plan.reply.trace_id})
    assert response.status_code == 409
    assert await reader.list_work() == [] and await admin.list_work(queue=True) == []

    scoped = await reader.work("云笺 2.10 无法下载归档，请排查。", collections=["software"])
    assert scoped.draft.dept_id == "software"


@pytest.mark.parametrize("hidden", ["archived", "restricted"])
async def test_missing_named_device_cannot_turn_a_joint_request_into_a_software_order(desk, hidden):
    reader, admin, _, store = desk
    if hidden == "archived":
        device = await reader.ask("Desk-D10 领取回执时按哪个键？")
        path = f"api/v1/documents/{device.citations[0].doc_id}/status"
        assert (await admin.http.post(path, json={"status": "archived"})).json()["code"] == 0
    else:
        account = await store.get("users", "student")
        await store.upsert("users", {**account, "dept_id": "software"})

    goal = "Desk-D10 领取回执和云笺 2.10 导出回执均失败，请排查。"
    plan = await reader.work(goal)
    assert {s.file_name for s in plan.reply.citations} == {"software/2.10.txt"}
    assert plan.draft is None
    response = await reader.http.post("api/v1/work", json={"goal": goal, "trace_id": plan.reply.trace_id})
    assert response.status_code == 409
    assert await reader.list_work() == [] and await admin.list_work(queue=True) == []
    single = await reader.work("云笺 2.10 导出回执失败，请排查。")
    assert single.draft.dept_id == "software"


async def test_archive_between_preview_and_approval_stops_submission(desk):
    reader, admin, _, store = desk
    draft = (await reader.work(GOAL)).draft
    await store.update_document(draft.citations[0].doc_id, {"status": "archived"})
    response = await reader.http.post(f"api/v1/work/{draft.id}/submit")
    assert response.status_code == 409 and await admin.list_work(queue=True) == []
    assert (await reader.get_work(draft.id)).status == "draft"


async def test_pi_cannot_override_route_or_grant_approval(desk):
    reader, admin, _, store = desk
    reply = await reader.ask(GOAL)
    trace = await store.get("traces", reply.trace_id)
    pi = SimpleNamespace(enabled=True, settings=SimpleNamespace(pi_runtime_timeout_work_plan=5),
                         run_json=AsyncMock(return_value={"title": "x", "steps": ["ok"],
                                                          "status": "open", "dept_id": "other"}))
    order = await WorkAgent(store, pi).prepare({"id": trace["user_id"], "role": "student"}, reply.trace_id, GOAL)
    assert pi.run_json.await_args.kwargs["allowed_tools"] == []
    assert order.planner == "local" and order.status == "draft" and order.dept_id == "equipment"
    assert await admin.list_work(queue=True) == []
