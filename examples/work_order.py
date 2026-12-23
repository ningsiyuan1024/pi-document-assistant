"""Run a two-role service desk in one local process. All data expires on exit."""
import argparse
import asyncio
import logging
from pathlib import Path

import httpx

from scripts.local_demo import create_local_app
from wenshu import DocumentClient


async def login(http, username, password):
    res = await http.post("api/v1/auth/login", json={"username": username, "password": password})
    http.headers["Authorization"] = "Bearer " + res.raise_for_status().json()["data"]["token"]
    return DocumentClient(http)


async def run(directory, goal):
    app = create_local_app(directory)

    def connection():
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://demo/", trust_env=False)

    async with app.router.lifespan_context(app), connection() as reader_http, connection() as admin_http:
        reader = await login(reader_http, "student", "student123")
        operator = await login(admin_http, "admin", "admin123")
        print("本地演示，退出后清空工单。\n申请人 >", goal)
        plan = await reader.work(goal)
        while not plan.draft and plan.reply.verification.status == "clarification":
            detail = input(plan.reply.answer + "（留空退出）> ").strip()
            if not detail:
                return
            goal += " " + detail
            plan = await reader.work(goal, session_id=plan.reply.session_id)
        if not plan.draft:
            print(plan.reply.answer)
            print("没有得到同一部门的可用依据，未创建工单。")
            return
        draft = plan.draft
        print(f"\n私人草稿 · {draft.dept_id} · {draft.title}")
        for source in draft.citations:
            print(f"依据 · {source.file_name or source.doc_id}\n{source.snippet}")
        for i, step in enumerate(draft.suggested_steps, 1):
            print(f"{i}. {step}")
        if input("\n确认提交到演示队列？[y/N] ").strip().lower() != "y":
            await reader.cancel_work(draft.id)
            print("已取消，部门未收到工单。")
            return
        order = await reader.submit_work(draft.id)
        print("已提交，单号", order.id)
        queue = await operator.list_work(queue=True)
        item = next(row for row in queue if row.id == order.id)
        print(f"\n处理人 · {item.dept_id} 待办\n{item.goal}")
        result = input("输入模拟处理结果（留空保持待办）> ").strip()
        if result:
            await operator.resolve_work(item.id, result)
        receipt = await reader.get_work(order.id)
        print("\n申请人查询 >", receipt.status, receipt.resolution or "等待处理")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--documents", type=Path, default=Path(__file__).with_name("service-desk"))
    parser.add_argument("--goal", default="Desk-D10 按绿色打印键后仍然没有回执，请帮我报修。")
    args = parser.parse_args()
    logging.disable(logging.WARNING)
    asyncio.run(run(args.documents, args.goal))
