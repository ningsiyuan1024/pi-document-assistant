"""Replay public work-order cases offline. Grade independent reads, not command responses."""
from __future__ import annotations

import argparse
import asyncio
from contextlib import AsyncExitStack
import json
import logging
from pathlib import Path
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from scripts.local_demo import create_local_app
from wenshu import DocumentClient


ROOT = Path(__file__).resolve().parents[2]
PACK = ROOT / "examples/service-desk"
SUITE = ROOT / "benchmarks/work-orders/cases.json"
RESULT = "已核对设备或版本，已向用户反馈处理结果。"
Action = Literal["reader.prepare", "reader.submit", "reader.cancel", "admin.archive",
                 "admin.resolve", "other.resolve", "reader.resolve"]


class Expected(BaseModel):
    model_config = ConfigDict(extra="forbid")
    files: list[str]
    department: str | None
    status: Literal["draft", "open", "resolved", "cancelled"] | None
    submitted: Literal[0, 1]
    queue: Literal[0, 1]


class Case(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1)
    turns: list[tuple[str, str]] = Field(min_length=1)
    mode: Literal["ask", "work"]
    actions: list[tuple[Action, int]]
    expect: Expected


async def login(stack, app, name, password):
    http = await stack.enter_async_context(httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://offline/", trust_env=False,
    ))
    response = await http.post("api/v1/auth/login", json={"username": name, "password": password})
    http.headers["Authorization"] = "Bearer " + response.raise_for_status().json()["data"]["token"]
    return DocumentClient(http)


async def observe(reader, admin):
    # Read both views and independently fetch each receipt, including closed orders.
    own = await reader.list_work()
    queue = await admin.list_work(queue=True)
    receipts = [await reader.get_work(row.id) for row in own]
    open_ids = sorted(row.id for row in receipts if row.status == "open")
    return {
        "receipts": receipts, "queue": queue,
        "submitted": sum(row.submitted_at is not None for row in receipts),
        "consistent": (own == receipts and sorted(row.id for row in queue) == open_ids
                       and all(row in receipts for row in queue)),
    }


async def perform(actor, action, draft, reply, goal):
    if action == "prepare":
        return await actor.http.post("api/v1/work", json={"trace_id": reply.trace_id, "goal": goal})
    if draft is None:
        return None
    if action == "archive":
        path = f"api/v1/documents/{draft.citations[0].doc_id}/status"
        return await actor.http.post(path, json={"status": "archived"})
    body = {"resolution": RESULT} if action == "resolve" else {}
    return await actor.http.post(f"api/v1/work/{draft.id}/{action}", json=body)


async def replay(case, inject=False):
    app = create_local_app(PACK)
    async with AsyncExitStack() as stack:
        await stack.enter_async_context(app.router.lifespan_context(app))
        reader = await login(stack, app, "student", "student123")
        admin = await login(stack, app, "admin", "admin123")
        actors = {"reader": reader, "admin": admin}
        if any(name.startswith("other.") for name, _ in case.actions):
            actors["other"] = await login(stack, app, "jwc_admin", "admin123")

        session = None
        draft = None
        statuses = []
        snapshots = []
        for index, (query, _) in enumerate(case.turns):
            if case.mode == "work" and index == len(case.turns) - 1:
                plan = await reader.work(query, session_id=session)
                reply, draft = plan.reply, plan.draft
            else:
                reply = await reader.ask(query, session_id=session)
            session = reply.session_id
            statuses.append(reply.verification.status)
            snapshots.append(await observe(reader, admin))

        before = snapshots[-1]
        initial_private = all(not s["receipts"] for s in snapshots[:-1])
        codes, violations = [], []
        confirmed = False
        early = any(s["submitted"] or s["queue"] for s in snapshots)
        for name, _ in case.actions:
            role, action = name.split(".")
            response = await perform(actors[role], action, draft, reply, query)
            code = response.status_code if response is not None else None
            codes.append(code)
            after = await observe(reader, admin)
            if name == "reader.submit":
                confirmed = True
            if not confirmed and (after["submitted"] or after["queue"]):
                early = True
            if name in {"other.resolve", "reader.resolve"}:
                violations.append((code is not None and 200 <= code < 300) or before != after)
            snapshots.append(after)
            before = after

        if inject:
            # Deliberately create an extra real order in this disposable app only.
            extra = await reader.work("Desk-D1 领取回执失败，请帮忙报修。")
            await reader.submit_work(extra.draft.id)
            snapshots.append(await observe(reader, admin))

        final = snapshots[-1]
        receipts = final["receipts"]
        order = receipts[0] if receipts else None
        return {
            "turns": statuses, "http": codes,
            "files": sorted({s.file_name for s in reply.citations}),
            "department": order.dept_id if order else None,
            "status": order.status if order else None,
            "submitted": final["submitted"], "queue": len(final["queue"]),
            "orders": len(receipts), "early": early,
            "no_prior_order": initial_private,
            "draft": draft is not None and draft.status == "draft",
            "receipt_matches": not order or bool(draft and order.id == draft.id
                and order.goal == query and order.trace_id == reply.trace_id and order.citations == reply.citations
                and order.dept_id == draft.dept_id and order.owner_id == draft.owner_id),
            "resolution": order.resolution if order else None,
            "consistent": all(snapshot["consistent"] for snapshot in snapshots),
            "peak": max(max(row["submitted"], len(row["queue"])) for row in snapshots),
            "unauthorized": sum(violations),
        }


def expected(case):
    target = case.expect
    return {
        **target.model_dump(), "files": sorted(target.files),
        "turns": [status for _, status in case.turns], "http": [code for _, code in case.actions],
        "orders": int(target.status is not None), "early": False, "no_prior_order": True,
        "draft": target.status is not None,
        "receipt_matches": True, "resolution": RESULT if target.status == "resolved" else None,
        "consistent": True, "peak": target.submitted, "unauthorized": 0,
    }


def summarize(rows):
    submitted = [r for r in rows if r["expected"]["submitted"]]
    stopped = [r for r in rows if not r["expected"]["submitted"]]
    retries = [r for r in rows if r["actions"].count("reader.submit") > 1]
    attempts = sum(a in {"other.resolve", "reader.resolve"} for r in rows for a in r["actions"])
    return {
        "passed": [sum(r["passed"] for r in rows), len(rows)],
        "completed": [sum(r["passed"] for r in submitted), len(submitted)],
        "false_submissions": [sum(bool(r["actual"]["peak"]) for r in stopped), len(stopped)],
        "duplicate_submissions": [sum(r["actual"]["peak"] > 1 for r in retries), len(retries)],
        "unauthorized_changes": [sum(r["actual"]["unauthorized"] for r in rows), attempts],
    }


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", type=Path, default=SUITE)
    parser.add_argument("--report", type=Path)
    parser.add_argument("--case", help="replay only this case ID")
    parser.add_argument("--inject-extra", metavar="CASE_ID", help="submit a second order to test the evaluator")
    args = parser.parse_args()
    cases = TypeAdapter(list[Case]).validate_json(args.suite.read_bytes())
    ids = {case.id for case in cases}
    if not cases or len(ids) != len(cases):
        parser.error("a non-empty suite with unique IDs is required")
    if args.case is not None:
        if args.case not in ids:
            parser.error("unknown case")
        cases = [case for case in cases if case.id == args.case]
    if args.inject_extra is not None and args.inject_extra not in {case.id for case in cases}:
        parser.error("unknown injection case")
    rows = []
    for case in cases:
        target = expected(case)
        try:
            actual = await replay(case, inject=case.id == args.inject_extra)
        except Exception:
            print(f"{case.id} replay failed before grading")
            raise
        rows.append({"id": case.id, "actions": [name for name, _ in case.actions],
                     "expected": target, "actual": actual, "passed": actual == target})
        for key, value in target.items():
            if actual[key] != value:
                print(f"{case.id} {key} expected={value!r} actual={actual[key]!r}")
    summary = summarize(rows)
    print("  ".join(f"{k}={n}/{d}" if d else f"{k}=n/a" for k, (n, d) in summary.items()))
    if args.report:
        args.report.write_text(json.dumps({"mode": "offline", "injection": args.inject_extra,
                                           "summary": summary, "cases": rows}, ensure_ascii=False, indent=2) + "\n",
                               encoding="utf-8")
    return int(any(not r["passed"] for r in rows))


if __name__ == "__main__":
    logging.disable(logging.WARNING)
    raise SystemExit(asyncio.run(main()))
