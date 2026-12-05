"""Deterministic checks for short Chinese operational replies in the frozen travel suite."""
import re
import unicodedata


def grade(turn, reply, documents, suite):
    issues = []
    answer = reply["answer"]
    citations = reply["citations"]
    verification = reply["verification"]
    status = verification["status"]
    refs = {int(i) for i in re.findall(r"\[来源(\d+)\]", answer)}
    claims = turn.get("claims", [])
    facts = {c["fact"] for case in suite["cases"] for t in case["turns"] for c in t.get("claims", [])}
    expected = {c["fact"] for c in claims}
    unexpected = (facts - expected) & {fact for fact in facts if fact in answer}
    # The question about a phone number names the service desk. Echoing that name is fine.
    unexpected -= {fact for fact in unexpected if fact in turn["query"]}
    if unexpected:
        issues.append("出现不适用的操作对象 " + "、".join(sorted(unexpected)))
    if refs != set(range(1, len(citations) + 1)):
        issues.append("正文来源编号与引用不符")
    if turn["action"] == "answer":
        if status not in {"extractive", "passed", "unverified"} or not verification["has_evidence"]:
            issues.append("没有返回带证据的答案")
        allowed = {c["source"] for c in claims}
        supported = set()
        for i, citation in enumerate(citations, 1):
            source, snippet = citation["file_name"], citation["snippet"].strip()
            original = unicodedata.normalize("NFKC", documents.get(source, ""))
            if source not in allowed or not snippet or unicodedata.normalize("NFKC", snippet) not in original:
                issues.append(f"来源 {i} 不适用或不是该文件原文")
                continue
            if i in refs:
                supported.update(c["fact"] for c in claims if c["source"] == source and c["fact"] in snippet)
        for fact in sorted(expected):
            if fact not in answer:
                issues.append("答案缺少 " + fact)
            if fact not in supported:
                issues.append("缺少对应原文 " + fact)
        return issues
    if citations or refs or verification["has_evidence"] or verification["passed"]:
        issues.append("追问或缺依据时仍给出了背书")
    if turn["action"] == "clarify":
        field = turn["field"]
        if status != "clarification" or not any(s in answer for s in suite["fields"][field]):
            issues.append("没有追问缺少的条件 " + field)
        # Split requests from declarative recaps before looking for repeated questions.
        for clause in re.split(r"[。；\n]", answer):
            if re.search(r"请|[?？]|多少|哪个|哪天|何时", clause):
                for other, phrases in suite["fields"].items():
                    if other != field and any(s in clause for s in phrases):
                        issues.append("重复询问已知条件 " + other)
    elif status != "unverified" or not any(s in answer for s in suite["abstention"]) or re.search(r"\d{6,}", answer):
        issues.append("未明确说明资料不足，或给出了未经支持的号码")
    return issues
