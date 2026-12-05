"""An offline contact lookup needs a contact value or an explicit source statement."""
import pytest


@pytest.mark.parametrize(("query", "content", "expected"), [
    ("器材借用的热线号码是多少？", "借用器材后请保留受理编号 418207。", None),
    ("售后服务电话是多少？", "售后服务电话：010-5555-8136。", "010-5555-8136"),
    ("器材值班电话是多少？", "器材室值班分机：4301。", "4301"),
    ("退换货的电子邮箱是什么？", "退换货仅接受书面申请。", None),
    ("What is the support email address?", "The support email address is help@example.org.", "help@example.org"),
    ("客服热线是什么？", "本服务未设客服热线，请使用服务台表单。", "未设客服热线"),
    ("如何修改绑定的电话号码？", "修改绑定的电话号码时，请先在账户设置里核验身份。", "核验身份"),
    ("客服电话的服务时间是几点？", "客服电话的服务时间为工作日九点至十七点。", "九点"),
])
async def test_offline_contact_lookup(fresh_container, query, content, expected):
    c = fresh_container
    answer = await c.orchestrator.answer_agent.generate(query, [{"_id": "line", "doc_id": "guide",
        "chunk_index": 0, "section_title": "服务联系方式", "content": content}])
    if expected is None:
        assert answer.origin == "no_evidence" and not answer.citations
    else:
        assert answer.extractive and expected in answer.content and answer.citations
