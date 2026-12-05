"""A cited excerpt has to answer the requested field or part of a comparison."""
import pytest

from wenshu import open_documents


@pytest.mark.parametrize(("query", "lines", "expected"), [
    ("附带的电源线是什么型号？",
     ["根据电源线型号和计算机型号不同，可能需要更改接口设定。", "出厂提供一根 CB-312 电源线。"],
     {"出厂提供一根 CB-312 电源线。"}),
    ("年报初审和终审分别由谁负责？",
     ["年报初审由编辑负责。", "年报终审报请主任批准。", "往年年报可在档案室查阅。"],
     {"年报初审由编辑负责。", "年报终审报请主任批准。"}),
])
async def test_requested_facts_have_distinct_source_spans(fresh_container, query, lines, expected):
    chunks = [{"doc_id": "guide", "chunk_index": i, "content": line} for i, line in enumerate(lines)]
    answer = await fresh_container.orchestrator.answer_agent.generate(query, chunks)
    assert answer.extractive
    assert {citation.snippet for citation in answer.citations} == expected


async def test_strict_excerpts_require_the_requested_field_and_year(tmp_path):
    (tmp_path / "shipping.txt").write_text("2022年寄件费用为18元。", encoding="utf8")
    (tmp_path / "rent.txt").write_text("2023年至2025年，场地租赁费用为每小时120元。", encoding="utf8")
    (tmp_path / "repair.txt").write_text("维修服务已登记，申请号为66198。", encoding="utf8")
    async with open_documents(tmp_path, strict_excerpts=True) as client:
        for question in ["2025年寄件费用是多少？", "维修服务费用是多少？"]:
            answer = await client.ask(question)
            assert not answer.citations and not answer.verification.has_evidence
        supported = await client.ask("2024年场地租赁费用是多少？")
        assert "120元" in supported.answer
        assert {citation.file_name for citation in supported.citations} == {"rent.txt"}
