import json
from pathlib import Path

import pytest

from app.document_pack import load_document_pack
from app.policy_scope import PolicyMap
from app.utils.file_hash import file_hash
from scripts.local_demo import create_local_app
from wenshu import open_documents


@pytest.fixture
def library_pack(tmp_path):
    """A fresh lending policy with a decimal boundary and separate public material."""
    texts = {
        "lending/fast.txt": "试行续借规则\n学生的欠费低于 5 元时，由自助终端处理续借。",
        "lending/manual.txt": "正式续借规则\n学生的欠费达到 5 元时，由馆员登记处理续借。",
        "public/locker.txt": "馆内导览\n储物柜在西门入口。",
    }
    sources = {}
    for name, clause in texts.items():
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(clause, encoding="utf-8")
        sources[name] = {"department": "library", "file_name": name,
                         "file_hash": file_hash(path), "passage_contains": "处理续借"}
    manifest = {
        "version": 1, "name": "图书馆", "policy": "policy.json",
        "collections": [{"id": "library", "directories": ["lending"]}, {"id": "public", "directories": ["public"]}],
    }
    policy = {
        "version": 1, "scope_terms": ["续借", "欠费"],
        "fields": {
            "card": {"kind": "enum", "pattern": r"(?P<value>学生|访客)", "question": "请提供借阅证类型。"},
            "fee": {"kind": "decimal", "pattern": r"(?<![\d.,])(?P<value>[+-]?\d+(?:\.\d+)?)\s*元",
                    "question": "请问欠费金额是多少？", "ambiguous_pattern": r"(?:超过|不到)\s*\d|\d元左右"},
        },
        "reply_prefixes": ["欠费"],
        "topics": {
            "renew": {
                "terms": ["续借"],
                "rules": [
                    {"when": {"card": {"one_of": ["学生"]}, "fee": {"minimum": "0", "maximum": "5", "max_inclusive": False}},
                     "source": sources["lending/fast.txt"]},
                    {"when": {"card": {"one_of": ["学生"]}, "fee": {"minimum": "5"}},
                     "source": sources["lending/manual.txt"]},
                ],
            },
        },
    }
    for name, contents in [("document-pack.json", manifest), ("policy.json", policy)]:
        (tmp_path / name).write_text(json.dumps(contents, ensure_ascii=False), encoding="utf-8")
    return tmp_path


async def test_independent_policy_and_scope_through_sdk(library_pack):
    async with open_documents(library_pack) as client:
        fast = await client.ask("学生欠费 4.99 元，怎么续借？", collections=["library"])
        assert fast.verification.status == "extractive"
        assert "自助终端" in fast.answer
        assert [source.file_name for source in fast.citations] == ["lending/fast.txt"]

        boundary = await client.ask("更正，欠费 5 元。", session_id=fast.session_id, collections=["library"])
        assert boundary.verification.status == "extractive"
        assert "馆员登记" in boundary.answer
        assert [source.file_name for source in boundary.citations] == ["lending/manual.txt"]

        new_query = await client.ask("欠费 1 元，怎么续借？", session_id=fast.session_id, collections=["library"])
        assert new_query.verification.status == "clarification"
        assert "借阅证类型" in new_query.answer
        assert not new_query.citations

        possible = await client.ask("学生。", session_id=fast.session_id, collections=["library"])
        assert "自助终端" in possible.answer
        isolated = await client.ask("学生。", collections=["library"])
        assert isolated.verification.status == "unverified"
        assert not isolated.citations

        amount = await client.ask("学生欠费不到 5 元，怎么续借？", collections=["library"])
        assert amount.verification.status == "clarification"
        assert "欠费金额" in amount.answer
        wrong_scope = await client.ask("4.99 元", session_id=amount.session_id, collections=["public"])
        assert not wrong_scope.citations
        assert wrong_scope.verification.status == "unverified"

        public = await client.ask("储物柜在什么地方？")
        assert [source.file_name for source in public.citations] == ["public/locker.txt"]

        blocked = await client.ask("学生欠费 5 元，怎么续借？", collections=["public"])
        assert not blocked.citations
        assert blocked.verification.status == "unverified"

        generic_lookup = await client.ask("自助终端在哪？", collections=["library"])
        assert not generic_lookup.citations
        assert generic_lookup.verification.status == "unverified"


async def test_policy_subject_appears_only_for_authorized_user_and_active_source(library_pack, tmp_path):
    app = create_local_app(library_pack)
    async with app.router.lifespan_context(app):
        container = app.state.container
        answer = container.orchestrator.answer
        question = "学生欠费 4.99 元，怎么续借？"
        original = await answer(question, session_id="same", user_id="reader")
        assert original["verification"]["status"] == "extractive"
        unauthorized_subject = await answer("更正，欠费 5 元。", session_id="same", user_id="other")
        assert unauthorized_subject["verification"]["status"] == "unverified"
        assert not unauthorized_subject["citations"]

        replacement = tmp_path / "replacement.txt"
        replacement.write_text("更新规则\n学生的欠费低于 5 元时，由流通处处理续借。", encoding="utf-8")
        await container.indexer.ingest(replacement, "library", source_name="lending/fast.txt")
        current = await answer(question, user_id="reader")
        assert current["verification"]["status"] == "unverified"
        assert not current["citations"]


def test_invalid_or_stale_policy_pack(library_pack):
    file = library_pack / "lending/fast.txt"
    assert load_document_pack(library_pack).policy_path == library_pack / "policy.json"
    file.write_text("rules changed", encoding="utf-8")
    with pytest.raises(ValueError, match="哈希匹配"):
        load_document_pack(library_pack)


async def test_pending_lending_fee_and_other_transactions(library_pack):
    async with open_documents(library_pack) as client:
        initial = await client.ask("学生想续借，怎么办？")
        assert "欠费金额" in initial.answer
        session = initial.session_id

        wrong_field = await client.ask("访客", session_id=session)
        assert wrong_field.verification.status == "clarification" and "欠费金额" in wrong_field.answer

        ambiguous = await client.ask("复印资料花了12元。", session_id=session)
        assert ambiguous.verification.status == "clarification"
        assert "欠费金额" in ambiguous.answer and "12元" in ambiguous.answer
        assert not ambiguous.citations
        denied = await client.ask("不是。", session_id=session)
        assert denied.verification.status == "clarification" and "欠费金额" in denied.answer

        labeled = await client.ask("欠费金额是3元。", session_id=session)
        assert [c.file_name for c in labeled.citations] == ["lending/fast.txt"]
        corrected = await client.ask("更正，欠费是8元。", session_id=session)
        assert [c.file_name for c in corrected.citations] == ["lending/manual.txt"]

        initial = await client.ask("学生想续借，怎么办？")
        uncertain = await client.ask("我在账单上看到是6元。", session_id=initial.session_id)
        assert uncertain.verification.status == "clarification" and "6元" in uncertain.answer
        confirmed = await client.ask("是的。", session_id=initial.session_id)
        assert [c.file_name for c in confirmed.citations] == ["lending/manual.txt"]

        initial = await client.ask("学生想续借，怎么办？")
        different_question = await client.ask("储物柜收2元吗？", session_id=initial.session_id)
        assert different_question.verification.status != "clarification"
        assert not any(c.file_name.startswith("lending/") for c in different_question.citations)


def test_pending_session_before_field_names_were_saved(library_pack):
    policy = PolicyMap.from_path(library_pack / "policy.json")
    ask = policy.decide("欠费4元该怎么办理续借？", "reader", [], None)
    legacy = {**ask.subject, "pending": True}
    response = policy.decide("借阅证类型是学生。", "reader", [], legacy)
    assert [s.file_name for s in response.sources] == ["lending/fast.txt"]


async def test_negated_currency_amount_does_not_select_a_rule(library_pack):
    async with open_documents(library_pack) as client:
        excluded = await client.ask("学生欠费并非人民币4元，怎么续借？", collections=["library"])
        assert excluded.verification.status == "clarification"
        assert "欠费金额" in excluded.answer and not excluded.citations

        corrected = await client.ask("更正，欠费并非人民币4元，是6元。", session_id=excluded.session_id,
                                     collections=["library"])
        assert corrected.verification.status == "extractive"
        assert [source.file_name for source in corrected.citations] == ["lending/manual.txt"]


def test_negated_date_does_not_select_a_rule():
    manifest = Path(__file__).resolve().parents[2] / "examples/travel-policy/policy.json"
    policy = PolicyMap.from_path(manifest)
    excluded = policy.decide("北区并非在2026年6月30日出差，报销1020元，审批人是谁？", "reader", ["travel"], None)
    assert excluded.clarification == "请问出差开始日期是哪一天？"
    assert not excluded.sources

    corrected = policy.decide("更正，日期是2026年7月1日。", "reader", ["travel"], excluded.subject)
    assert [source.file_name for source in corrected.sources] == ["travel/north-new.txt"]
