#!/usr/bin/env python3
"""Validate one public-bench world file (corpus + labeled questions).

Usage: check_world.py worlds/<name>.json [more.json ...]
Checks the shape only; the write contract itself is enforced again at build time.
"""

from __future__ import annotations

import json
import re
import sys
from collections import Counter

CATEGORIES = {"project", "tech", "fact", "correction", "user_pref", "decision",
              "insight", "reference", "pattern", "question"}
RELATIONS = {"part_of", "depends", "requires", "runs_on", "connects_to", "uses",
             "extends", "supersedes", "invalidates", "contradicts"}
QUESTION_COUNTS = {"project_name": 4, "exact_identifier": 4, "exact_path": 3,
                   "config_value": 4, "paraphrase": 6, "relation": 2,
                   "correction": 2, "no_answer_near": 4, "no_answer_far": 1}
FORBIDDEN = re.compile(r"[:\[\]\r\n]")


def check(path: str) -> list[str]:
    errors: list[str] = []
    data = json.load(open(path, encoding="utf-8"))
    memories = data.get("memories") or []
    questions = data.get("questions") or []
    keys = [m.get("key") for m in memories]
    for key, count in Counter(keys).items():
        if count > 1:
            errors.append(f"duplicate key {key}")
    known = set(keys)
    for m in memories:
        key, domain, subject = m.get("key"), m.get("domain", ""), m.get("subject", "")
        if key != f"{domain}:{subject}":
            errors.append(f"{key}: key != domain:subject")
        if not 1 <= len(domain) <= 32 or FORBIDDEN.search(domain):
            errors.append(f"{key}: bad domain")
        if not 1 <= len(subject) <= 80 or FORBIDDEN.search(subject):
            errors.append(f"{key}: bad subject")
        facts = m.get("facts") or []
        if not 1 <= len(facts) <= 12:
            errors.append(f"{key}: {len(facts)} facts")
        if any(len(f) > 1000 or "[Tier=" in f or "::" in f for f in facts):
            errors.append(f"{key}: bad fact")
        if sum(len(f) for f in facts) > 2000:
            errors.append(f"{key}: facts over 2000 chars")
        if m.get("tier") not in (1, 2, 3):
            errors.append(f"{key}: bad tier")
        if m.get("category") not in CATEGORIES:
            errors.append(f"{key}: bad category")
        for rel in m.get("relations") or []:
            if rel.get("type") not in RELATIONS:
                errors.append(f"{key}: bad relation type {rel.get('type')}")
            if rel.get("target_key") not in known:
                errors.append(f"{key}: unknown target {rel.get('target_key')}")
    if len(questions) != 30:
        errors.append(f"{len(questions)} questions, expected 30")
    counts = Counter(q.get("category") for q in questions)
    if dict(counts) != QUESTION_COUNTS:
        errors.append(f"question categories {dict(counts)} != {QUESTION_COUNTS}")
    for q in questions:
        qid = q.get("id")
        if q.get("language") not in ("fr", "en"):
            errors.append(f"{qid}: bad language")
        expected, abstain = q.get("expected_keys") or [], bool(q.get("expect_abstain"))
        if bool(expected) == abstain:
            errors.append(f"{qid}: expected_keys / expect_abstain disagree")
        for key in expected + (q.get("avoid_keys") or []):
            if key not in known:
                errors.append(f"{qid}: unknown key {key}")
    return errors


if __name__ == "__main__":
    failed = False
    for path in sys.argv[1:]:
        problems = check(path)
        failed |= bool(problems)
        print(f"{path}: {'OK' if not problems else 'FAIL'}")
        for problem in problems:
            print("  -", problem)
    sys.exit(1 if failed else 0)
