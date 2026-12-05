"""Conservative lexical checks for offline, single-turn fact lookups."""
import re

from app.retrieval.bm25 import tokenize


_QUESTION_WORDS = frozenset(
    "什么 多少 怎样 怎么 如何 哪个 哪些 哪里 是否 需要 请问 可以 应该 这个 是什么 是多少 何时 时候 "
    "为啥 有多少 关于 分别 什么样 什么时候 怎么样 谁是 是谁 具体 谁的 多少人 "
    "what when where which whose how who is was were are the an of in for to at on and does please".split()
)
_YEAR = re.compile(r"(?<![a-z0-9])(?:19|20)\d{2}(?![a-z0-9])", re.I)
_YEAR_RANGE = re.compile(r"((?:19|20)\d{2})\s*年?\s*(?:至|到|[-–—~～])\s*((?:19|20)\d{2})")
_NUMBER = r"(?:\d[\d,.]*|[零一二两三四五六七八九十百千]+)"
_PATTERNS = [
    (r"时间|日期|何时|什么时候|哪天|几月|哪一天|\bwhen\b|\bdate\b",
     rf"{_NUMBER}\s*(?:月|日|号|年|点|时|天|周|季度)|\d{{4}}[-/]\d{{1,2}}|工作日|周[一二三四五六日天]|星期|今天|明天|昨日|次日|当日|"
     r"\b(?:\d+\s+(?:days?|weeks?|months?)|today|tomorrow|yesterday|monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b|"
     r"\b(?:january|february|march|april|may|june|july|august|september|october|november|december)\s+\d{1,4}\b"),
    (r"多少(?:万|亿)?(?:美|欧|港|日)?元|多少钱|金额|奖金|营收|净利润|费用|价格|售价|\b(?:price|fee|cost)\b",
     rf"{_NUMBER}\s*(?:[千万亿]+\s*)?(?:[美欧港日新台加澳]?元|人民币|块钱|dollars?|yuan)|(?:人民币|[￥¥$€£])\s*{_NUMBER}|免费|免收|\b(?:free|waived|no charge)\b"),
    (r"多少人|多少名|人数|人次|\bhow many (?:people|persons)\b",
     rf"{_NUMBER}\s*(?:[百万千亿余多]+)?\s*(?:名|人(?!民)|people|persons)"),
    (r"增长率|出生率|百分比|比例|增长(?:了)?多少|上涨(?:了)?多少|\bpercent(?:age)?\b",
     rf"{_NUMBER}\s*(?:%|％|‰|个百分点|percent)|(?:百|千)分之\s*{_NUMBER}"),
]
_FIELDS = tuple((re.compile(question, re.I), re.compile(value, re.I)) for question, value in _PATTERNS)
_EXPLICIT_ABSENCE = re.compile(r"尚未(?:确定|公布)|暂未(?:确定|公布)|待定|未设置|另行通知|\b(?:not (?:set|announced)|to be determined)\b", re.I)


def supporting_excerpts(query: str, passages: list[dict]) -> list[dict]:
    """Require topical overlap and a plausible value; never interpret these as semantic verification."""
    # A multi-turn procedure can refer to a previous quote. Evaluate the ordinary
    # contextual selector in that case, rather than treating the last turn in isolation.
    if "\n" in query or re.search(r"如何|怎么(?:做|办|操作)|步骤|流程|分别|各自|\bhow (?:do|can|to)\b", query, re.I):
        return passages
    years = set(_YEAR.findall(query))
    field = next(((q, v) for q, v in _FIELDS if q.search(query)), None)
    # Short lookup passages often omit the department or product name supplied
    # in the question. A lexical threshold alone cannot establish insufficiency.
    if not years and not field:
        return passages
    anchors = {t for t in tokenize(query) if len(t) > 1 and t not in _QUESTION_WORDS}
    topic = _YEAR.sub(" ", query)
    if field:
        topic = field[0].sub(" ", topic)
    topic_terms = {t for t in tokenize(topic) if len(t) > 1 and t not in _QUESTION_WORDS}
    retained = []
    for passage in passages:
        body = passage["content"]
        scope = " ".join([passage.get("section_title") or "", *passage.get("section_path", []), body])
        evidence_terms = set(tokenize(scope))
        if len(anchors & evidence_terms) * 2 < len(anchors) or (topic_terms and not topic_terms & evidence_terms):
            continue
        if len(years) == 1:
            year = next(iter(years))
            if year not in _YEAR.findall(scope) and not any(lo <= year <= hi for lo, hi in _YEAR_RANGE.findall(scope)):
                continue
        if field and not field[1].search(body) and not _EXPLICIT_ABSENCE.search(body):
            continue
        retained.append(passage)
    return retained
