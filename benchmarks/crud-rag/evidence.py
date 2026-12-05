"""Map official news excerpts to exact spans over the raw retrieval corpus."""
from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from hashlib import sha256
import re

import ahocorasick

from corpus import passages


def normalized(text):
    return "".join(text.split())


def split_for_event(event):
    digest = sha256(("crud-topic-v1:" + str(event)).encode()).hexdigest()
    return "dev" if int(digest[:8], 16) % 4 == 0 else "holdout"


def occurrences(paths, rows):
    # Match all complete gold strings, never inferred title or fuzzy similarity.
    terms = {normalized(text) for q in rows for text in q["sources"]}
    if "" in terms:
        raise ValueError("Empty source excerpt in official data")
    matcher = ahocorasick.Automaton()
    for term in sorted(terms):
        matcher.add_word(term, term)
    matcher.make_automaton()
    alternatives = defaultdict(set)
    max_len = max(map(len, terms))
    boundaries = {}
    offsets = {}
    ordinal = 0

    def find(text, starts, ids, *, crossing=None):
        for end, term in matcher.iter(text):
            begin = end + 1 - len(term)
            if crossing is not None and not (begin < crossing <= end):
                continue
            start_i, end_i = bisect_right(starts, begin) - 1, bisect_right(starts, end) - 1
            alternatives[term].add(tuple(ids[start_i:end_i + 1]))

    for path in paths:
        parts, ids, starts = [], [], []
        size = 0
        offsets[path.name] = ordinal
        for number, line in passages(path):
            text = normalized(line)
            starts.append(size)
            ids.append(ordinal)
            parts.append(text)
            ordinal += 1
            size += len(text)
        body = "".join(parts)
        find(body, starts, ids)
        # Upstream names consecutive parts of the same file using _part_N.
        # Search their boundary windows as well. Do not join unrelated shards.
        group, part = re.fullmatch(r"(.+)_part_(\d+)", path.name).groups()
        k = max_len - 1
        tail_start = max(0, len(body) - k)
        first_tail = bisect_right(starts, tail_start) - 1
        boundaries[group, int(part)] = (
            (body[:k], [(p, i) for p, i in zip(starts, ids) if p < k]),
            (body[tail_start:], [(max(0, p - tail_start), i)
                                 for p, i in zip(starts[first_tail:], ids[first_tail:])]),
        )
    within_shard = {key: set(val) for key, val in alternatives.items()}
    for (group, part), (_, (tail, left)) in boundaries.items():
        after = boundaries.get((group, part + 1))
        if after is None:
            continue
        head, right = after[0]
        spans = left + [(len(tail) + p, i) for p, i in right]
        find(tail + head, [p for p, _ in spans], [i for _, i in spans], crossing=len(tail))
    resolved = []
    for q in rows:
        excerpts = [normalized(text) for text in q["sources"]]
        resolved.append({
            "qid": q["qid"], "source_count": q["source_count"], "split": split_for_event(q["event"]),
            "gold": [sorted(alternatives[text]) for text in excerpts],
        })
    audit = {
        "rows": ordinal, "shard_start_rows": offsets, "unique_excerpts": len(terms),
        "mapped_excerpts": sum(bool(alternatives[t]) for t in terms),
        "multiple_occurrences": sum(len(alternatives[t]) > 1 for t in terms),
        "only_spanning_multiple_rows": sum(bool(alternatives[t]) and min(map(len, alternatives[t])) > 1 for t in terms),
        "has_cross_shard_occurrence": sum(bool(alternatives[t] - within_shard.get(t, set())) for t in terms),
    }
    return resolved, audit


def covered(gold, retrieved):
    ids = set(retrieved)
    return [any(all(i in ids for i in alternative) for alternative in matches) for matches in gold]
