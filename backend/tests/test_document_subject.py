"""The caller's declared subject survives uncertain generation; new conditions override it."""
from pathlib import Path

import pytest

from app.integrations.pi_runtime import PiAgentRuntimeClient
from wenshu import open_documents


PACK = Path(__file__).resolve().parents[2] / "examples" / "service-desk"


@pytest.mark.asyncio
@pytest.mark.parametrize("question,followup,correction,first_source,next_source", [
    ("Desk-D10 的领取回执操作是什么？", "那接下来怎么领取回执？", "我说错了，不是 Desk-D10，是 Desk-D1",
     "equipment/D10.md", "equipment/D1.md"),
    ("云笺 2.10 怎样导出回执？", "那接下来怎么导出回执？", "更正，不是 2.10，是 2.1",
     "software/2.10.txt", "software/2.1.txt"),
])
async def test_unverified_model_does_not_own_subject(monkeypatch, question, followup, correction,
                                                      first_source, next_source):
    async def generated(self, agent_type, *args, **kwargs):
        return "也许是 Desk-D1 或云笺 2.1。[来源1]" if agent_type == "answer" else None

    monkeypatch.setattr(PiAgentRuntimeClient, "run_text", generated)
    async with open_documents(PACK) as docs:
        first = await docs.ask(question)
        assert first.verification.status == "unverified"
        assert first.trace_id
        follow = await docs.ask(followup, session_id=first.session_id)
        assert {s.file_name for s in follow.citations} == {first_source}
        assert follow.route["applicability"]["selection"] == "session"
        assert follow.trace_id != first.trace_id
        assert follow.route["applicability"]["documents"][0]["file_name"] == first_source
        corrected = await docs.ask(correction, session_id=first.session_id)
        assert {s.file_name for s in corrected.citations} == {next_source}
        again = await docs.ask(followup, session_id=first.session_id)
        assert {s.file_name for s in again.citations} == {next_source}


@pytest.mark.asyncio
async def test_clarify_and_decline_when_the_manual_has_no_answer():
    async with open_documents(PACK) as docs:
        unclear = await docs.ask("云笺怎样导出回执？")
        assert unclear.verification.status == "clarification" and not unclear.citations
        identified = await docs.ask("2.10", session_id=unclear.session_id)
        assert "下载归档" in identified.answer
        missing = await docs.ask("云笺 2.10 的保温杯直径是多少？", session_id=unclear.session_id)
        assert missing.verification.status == "unverified" and not missing.citations
        resumed = await docs.ask("那接下来怎么导出回执？", session_id=unclear.session_id)
        assert {s.file_name for s in resumed.citations} == {"software/2.10.txt"}
