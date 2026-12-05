"""Declarative selection of source passages using user-supplied policy facts."""
from __future__ import annotations

import calendar
import hashlib
import re
import unicodedata
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Annotated, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.storage.store import DataStore


Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Nonempty = Annotated[list[Text], Field(min_length=1)]
Digest = Annotated[str, Field(pattern=r"^sha256:[a-f0-9]{64}$")]
Kind = Literal["enum", "date", "decimal"]
Value = Union[date, Decimal]
State = Literal["matched", "missing", "excluded"]
_NEGATED = re.compile(
    r"(?:不是|并非|不在|并不在|不等于|\bnot)\s*(?:(?:在|于|为|人民币|[¥￥]|\b(?:on|at|cny|rmb)\b)\s*)?$",
    re.I,
)
_CORRECTION = re.compile(r"^\s*(?:更正|(?:我)?说错了|不是|并非|correction\b|actually\b|not\b)", re.I)
_REPLY_PUNCTUATION = " \t\r\n,.:;?!、。"
_QUESTION = re.compile(r"\?|[吗么呢]\s*[。!]?\s*$|^(?:请问|怎么|如何|哪里|能否|what\b|where\b|how\b)", re.I)
_AFFIRM = {"是", "是的", "对", "确认", "yes"}
_DENY = {"否", "不是", "不对", "no"}


def _normalize(value: str) -> str:
    return unicodedata.normalize("NFKC", value).casefold()


class _Config(BaseModel):
    model_config = ConfigDict(extra="forbid")


class FactField(_Config):
    kind: Kind
    pattern: Text
    question: Text
    ambiguous_pattern: Text | None = None

    @model_validator(mode="after")
    def validate_pattern(self):
        expected = {"year", "month", "day"} if self.kind == "date" else {"value"}
        try:
            groups = re.compile(self.pattern).groupindex
            if self.ambiguous_pattern:
                re.compile(self.ambiguous_pattern)
        except re.error as exc:
            raise ValueError(f"条件提取表达式无效：{exc}") from exc
        if set(groups) != expected:
            raise ValueError(f"{self.kind} 条件表达式须包含命名组 {sorted(expected)}")
        return self


class Condition(_Config):
    one_of: Nonempty | None = None
    required: bool = True
    minimum: Text | None = None
    maximum: Text | None = None
    min_inclusive: bool = True
    max_inclusive: bool = True


class SourcePassage(_Config):
    department: Text
    file_name: Text
    file_hash: Digest
    passage_contains: Text


class Rule(_Config):
    when: dict[str, Condition] = Field(default_factory=dict)
    source: SourcePassage


class Topic(_Config):
    terms: Nonempty
    rules: list[Rule] = Field(min_length=1)


def _parse_bound(kind: Kind, value: str) -> Value:
    if kind == "date":
        result = date.fromisoformat(value)
        if result.isoformat() != value:
            raise ValueError("日期边界须为 YYYY-MM-DD")
        return result
    try:
        result = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError("数值边界无效") from exc
    if not result.is_finite():
        raise ValueError("数值边界须为有限小数")
    return result


class PolicyManifest(_Config):
    version: Literal[1]
    scope_terms: Nonempty
    fields: dict[str, FactField] = Field(default_factory=dict)
    topics: dict[str, Topic] = Field(min_length=1)
    reply_prefixes: list[Text] = Field(default_factory=list)
    reply_suffixes: list[Text] = Field(default_factory=list)

    @property
    def sources(self) -> list[SourcePassage]:
        return [rule.source for topic in self.topics.values() for rule in topic.rules]

    @model_validator(mode="after")
    def validate_conditions(self):
        for topic in self.topics.values():
            for rule in topic.rules:
                for key, condition in rule.when.items():
                    if key not in self.fields:
                        raise ValueError(f"规则使用了未声明的条件：{key}")
                    kind = self.fields[key].kind
                    has_range = condition.minimum is not None or condition.maximum is not None
                    if kind == "enum":
                        if not condition.one_of or has_range:
                            raise ValueError(f"{key} 须使用 one_of")
                        continue
                    if condition.one_of or not has_range:
                        raise ValueError(f"{key} 须使用 minimum 或 maximum")
                    if condition.minimum is not None and condition.maximum is not None:
                        lower = _parse_bound(kind, condition.minimum)
                        upper = _parse_bound(kind, condition.maximum)
                        if lower > upper or (lower == upper and not (condition.min_inclusive and condition.max_inclusive)):
                            raise ValueError(f"{key} 的条件区间为空")
                    elif bound := condition.minimum or condition.maximum:
                        _parse_bound(kind, bound)
        return self


@dataclass(frozen=True)
class _Facts:
    values: dict[str, list[str]]
    remainder: str


@dataclass(frozen=True)
class PolicyDecision:
    subject: dict | None = None
    sources: tuple[SourcePassage, ...] = ()
    clarification: str | None = None


def _date_value(groups: dict[str, str | None], previous: list[str]) -> str:
    year, month, day = (int(groups[key] or 0) for key in ("year", "month", "day"))
    if groups["year"] is None and previous:
        years = {item[:4] for item in previous}
        if len(years) == 1:
            year = int(years.pop())
    if groups["year"] is not None and not year:
        raise ValueError("invalid year")
    if groups["month"] is not None and not month:
        raise ValueError("invalid month")
    if groups["day"] is not None and not day:
        raise ValueError("invalid day")
    date(year or 2000, month or 1, day or 1)
    return f"{year:04}-{month:02}-{day:02}"


def _parse_facts(
    query: str, fields: dict[str, FactField], patterns: dict[str, re.Pattern], previous: dict[str, list[str]],
) -> _Facts:
    values = {}
    remainder = list(query)
    for key, pattern in patterns.items():
        field = fields[key]
        matches = list(pattern.finditer(query))
        ambiguous = re.search(field.ambiguous_pattern, query, re.IGNORECASE) if field.ambiguous_pattern else None
        for match in [*matches, ambiguous] if ambiguous else matches:
            remainder[match.start():match.end()] = " " * (match.end() - match.start())
        if ambiguous:
            values[key] = []
            continue
        if not matches:
            continue
        parsed = set()
        valid = True
        for match in matches:
            if _NEGATED.search(query[:match.start()]):
                continue
            try:
                if field.kind == "date":
                    value = _date_value(match.groupdict(), previous.get(key, []))
                elif field.kind == "decimal":
                    value = str(_parse_bound("decimal", match["value"].replace(",", "")))
                else:
                    value = _normalize(match["value"])
                parsed.add(value)
            except (ValueError, AttributeError):
                valid = False
        values[key] = sorted(parsed) if valid else []
    return _Facts(values, "".join(remainder))


def _interval(kind: Kind, value: str) -> tuple[Value, Value] | None:
    if kind == "decimal":
        number = _parse_bound(kind, value)
        return number, number
    year, month, day = map(int, value.split("-"))
    if not year:
        return None
    end_month = month or 12
    end_day = day or calendar.monthrange(year, end_month)[1]
    return date(year, month or 1, day or 1), date(year, end_month, end_day)


def _outside(value: Value, bound: Value, relation: Literal["lower", "upper"], inclusive: bool) -> bool:
    if value == bound:
        return not inclusive
    return value < bound if relation == "lower" else value > bound


def _verdict(kind: Kind, values: list[str], condition: Condition) -> State:
    if not values:
        return "missing"
    if kind == "enum":
        allowed = {_normalize(value) for value in condition.one_of}
        matches = set(values).intersection(allowed)
        return "matched" if matches == set(values) else "missing" if matches else "excluded"
    bounds: list[tuple[Value, Literal["lower", "upper"], bool]] = []
    if condition.minimum is not None:
        bounds.append((_parse_bound(kind, condition.minimum), "lower", condition.min_inclusive))
    if condition.maximum is not None:
        bounds.append((_parse_bound(kind, condition.maximum), "upper", condition.max_inclusive))
    states = set()
    for value in values:
        interval = _interval(kind, value)
        if interval is None:
            states.add("missing")
            continue
        start, end = interval
        if any(_outside(end if side == "lower" else start, bound, side, inclusive)
               for bound, side, inclusive in bounds):
            states.add("excluded")
        elif any(_outside(start if side == "lower" else end, bound, side, inclusive)
                 for bound, side, inclusive in bounds):
            states.add("missing")
        else:
            states.add("matched")
    return states.pop() if len(states) == 1 else "missing"


class PolicyMap:
    def __init__(self, manifest: PolicyManifest):
        self.manifest = manifest
        self.digest = hashlib.sha256(manifest.model_dump_json().encode()).hexdigest()
        self.patterns = {key: re.compile(field.pattern, re.IGNORECASE) for key, field in manifest.fields.items()}
        self.managed_names = {(source.department, source.file_name) for source in manifest.sources}

    @classmethod
    def from_path(cls, path: str | Path | None) -> PolicyMap | None:
        if not path:
            return None
        return cls(PolicyManifest.model_validate_json(Path(path).read_text(encoding="utf-8-sig")))

    def decide(
        self, query: str, user_id: str, departments: list[str] | None, previous: dict | None,
    ) -> PolicyDecision | None:
        text = _normalize(query)
        topics = [key for key, topic in self.manifest.topics.items()
                  if any(_normalize(term) in text for term in topic.terms)]
        is_scoped = any(_normalize(term) in text for term in self.manifest.scope_terms)
        correction = _CORRECTION.match(text)
        scope = sorted(set(departments)) if departments else []
        if previous and (previous["user_id"], previous["scope"], previous["config"]) != (user_id, scope, self.digest):
            previous = None

        correction_to_subject = correction and previous and (not topics or topics == previous["topics"])
        if previous and (correction_to_subject or not (is_scoped and topics)):
            facts = _parse_facts(text, self.manifest.fields, self.patterns, previous["facts"])
            if previous["pending"] and not topics and not _QUESTION.search(text):
                # Older sessions stored only the boolean. Re-evaluate their original facts
                # to recover the field that the reader was asked to supply.
                if previous["pending"] is True:
                    prior = self._resolve(user_id, scope, previous["topics"], previous["facts"])
                    previous = prior.subject
                if previous["pending"]:
                    pending = self._pending_reply(text, facts, previous, bool(correction))
                    if pending is not None:
                        return pending
            if correction_to_subject:
                if facts.values:
                    return self._resolve(user_id, scope, previous["topics"], {**previous["facts"], **facts.values})
                return PolicyDecision()
            return PolicyDecision() if is_scoped else None
        if not (is_scoped and topics):
            return PolicyDecision() if is_scoped else None
        values = _parse_facts(text, self.manifest.fields, self.patterns, {}).values
        return self._resolve(user_id, scope, topics, values)

    def _pending_reply(self, text: str, facts: _Facts, previous: dict, correction: bool) -> PolicyDecision | None:
        key = previous["pending"]
        field = self.manifest.fields[key]
        statement = text.strip(_REPLY_PUNCTUATION)
        subject = {k: v for k, v in previous.items() if k != "confirmation"}
        candidate = previous.get("confirmation")
        if candidate and statement in _AFFIRM:
            values = candidate
        elif candidate and statement in _DENY:
            return PolicyDecision(subject=subject, clarification=field.question)
        elif correction or not facts.values:
            return None
        elif key not in facts.values or len(facts.values[key]) != 1:
            return PolicyDecision(subject=subject, clarification=field.question)
        else:
            values = facts.values[key]
            if len(facts.values) != 1 or not self._fact_reply(facts.remainder, field):
                # A recognized value can refer to another transaction or person.
                # Do not commit it to the policy facts until the reader confirms it.
                matches = list(self.patterns[key].finditer(text))
                if len(matches) != 1:
                    return PolicyDecision(subject=subject, clarification=field.question)
                subject["confirmation"] = values
                prompt = f"{field.question} 您指的是「{matches[0].group().strip()}」吗？请回答是或否。"
                return PolicyDecision(subject=subject, clarification=prompt)
        return self._resolve(subject["user_id"], subject["scope"], subject["topics"], {**subject["facts"], key: values})

    def _resolve(self, user_id: str, scope: list[str], topics: list[str], values: dict) -> PolicyDecision:
        subject = {"user_id": user_id, "scope": scope, "config": self.digest, "topics": topics,
                   "facts": values, "pending": False}
        chosen = []
        missing = set()
        for key in topics:
            possible = []
            for rule in self.manifest.topics[key].rules:
                if scope and rule.source.department not in scope:
                    continue
                states = {name: _verdict(self.manifest.fields[name].kind, values.get(name, []), condition)
                          for name, condition in rule.when.items() if condition.required or name in values}
                if "excluded" not in states.values():
                    possible.append((rule.source, {name for name, state in states.items() if state == "missing"}))
            if not possible:
                return PolicyDecision(subject=subject)
            confirmed = {source.model_dump_json(): source for source, unknown in possible if not unknown}
            possible_sources = {source.model_dump_json() for source, _ in possible}
            if len(confirmed) > 1:
                return PolicyDecision(subject=subject)
            if len(confirmed) == len(possible_sources) == 1:
                chosen.extend(confirmed.values())
                continue
            missing.update(name for _, unknown in possible for name in unknown)

        if missing:
            key = next(name for name in self.manifest.fields if name in missing)
            subject["pending"] = key
            return PolicyDecision(subject=subject, clarification=self.manifest.fields[key].question)
        return PolicyDecision(subject=subject, sources=tuple(chosen))

    def _fact_reply(self, remainder: str, field: FactField) -> bool:
        remainder = remainder.strip(_REPLY_PUNCTUATION)
        # A reader can echo the field from the actual prompt ("欠费金额是 …").
        label = re.fullmatch(r"([\w -]+?)\s*(?:是|为|[:=]|\bis\b)\s*(.*)", remainder)
        if label and len(label[1].strip()) >= 2 and label[1].strip() in _normalize(field.question):
            remainder = label[2].strip()
        for prefix in self.manifest.reply_prefixes:
            remainder = remainder.removeprefix(_normalize(prefix)).strip(_REPLY_PUNCTUATION)
        for suffix in self.manifest.reply_suffixes:
            remainder = remainder.removesuffix(_normalize(suffix)).strip(_REPLY_PUNCTUATION)
        return not remainder

    async def ordinary_document_ids(self, store: DataStore, departments: list[str] | None) -> set[str] | None:
        """Keep managed policy sources out of ordinary retrieval, including newer revisions."""
        if departments is not None and not any(dept in departments for dept, _ in self.managed_names):
            return None
        documents = await store.list_documents(status="active")
        usable = []
        managed = False
        for doc in documents:
            department = doc.get("dept_id")
            if departments is not None and department not in departments:
                continue
            name = (doc.get("source") or {}).get("file_name")
            if (department, name) in self.managed_names:
                managed = True
            else:
                usable.append(doc["_id"])
        return set(usable) if managed else None

    async def evidence(self, decision: PolicyDecision, store: DataStore) -> list[tuple[dict, str]]:
        authorized = {}
        excerpts = []
        for source in decision.sources:
            department = source.department
            if department not in authorized:
                authorized[department] = await store.list_documents(dept_id=department, status="active")
            docs = [doc for doc in authorized[department]
                    if (doc.get("source") or {}).get("file_name") == source.file_name]
            if len(docs) != 1 or (docs[0].get("source") or {}).get("file_hash") != source.file_hash:
                return []
            doc = docs[0]
            chunks = await store.list_active_chunks(department, doc_ids={doc["_id"]})
            matches = {}
            for chunk in chunks:
                for line in chunk["content"].splitlines():
                    if _normalize(source.passage_contains) in _normalize(line):
                        matches.setdefault(line.strip(), chunk)
            if len(matches) != 1:
                return []
            snippet, chunk = matches.popitem()
            item = ({**chunk, "doc_title": doc.get("title", "")}, snippet)
            if item not in excerpts:
                excerpts.append(item)
        return excerpts
