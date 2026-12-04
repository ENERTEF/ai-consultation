"""Unit tests for the retrieval evaluation harness (no DB needed)."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from app.evaluate import DEFAULT_SET, CaseResult, Run, coverage, evaluate, load_set, summarise

CATALOGUE = Path(__file__).parent.parent / "data" / "services.json"  # generated, not in git


def test_eval_set_references_only_catalogue_services() -> None:
    if not CATALOGUE.exists():
        pytest.skip("data/services.json not generated (python -m app.catalogue_fetch / catalogue_sync)")
    catalogue_ids = {row["id"] for row in json.loads(CATALOGUE.read_text())}
    unknown = [
        (c["query"], i)
        for c in load_set(DEFAULT_SET)
        for i in c["expected"] + c.get("irrelevant", [])
        if i not in catalogue_ids
    ]
    assert unknown == []


def test_eval_set_covers_every_tag() -> None:
    tags = {c["tag"] for c in load_set(DEFAULT_SET)}
    assert tags == {"direct", "paraphrase", "multilingual", "offtopic", "vague", "about", "readme", "multi"}
    assert all(not c["expected"] for c in load_set(DEFAULT_SET) if c["tag"] in {"offtopic", "vague"})


def test_summarise_metrics() -> None:
    results = [
        CaseResult("a", [1], [1, 2]),  # hit at rank 1
        CaseResult("b", [3], [1, 3]),  # hit at rank 2
        CaseResult("c", [9], [1, 2], irrelevant=[1, 2, 5]),  # miss, two wrong items shown
        CaseResult("d", [9], []),  # miss, and wrongly abstained
        CaseResult("e", [], []),  # off-topic, correctly empty
        CaseResult("f", [], [4]),  # off-topic, wrongly answered
    ]
    summary = summarise(results)
    assert summary["queries"] == 6
    assert summary["hit@5"] == 0.5
    assert summary["mrr@5"] == (1 + 0.5) / 4
    assert summary["false_abstain"] == 0.25
    assert summary["recall@5"] == (1 + 1 + 0 + 0) / 4
    assert summary["returned"] == (2 + 2 + 2 + 0) / 4
    assert summary["wrong"] == 2 / 4
    assert summary["abstain"] == 0.5
    # precision@3 over what is shown: a 1/2, b 1/2, c 0/2, d nothing shown = 0
    assert summary["precision@3"] == pytest.approx((0.5 + 0.5 + 0 + 0) / 4)
    # nDCG@5, one expected service each: rank 1 -> 1, rank 2 -> 1/log2(3)
    assert summary["ndcg@5"] == pytest.approx((1 + 1 / math.log2(3)) / 4)
    assert [r.passed for r in results] == [True, True, False, False, True, False]


def test_summarise_omits_metrics_without_cases() -> None:
    assert "abstain" not in summarise([CaseResult("a", [1], [1])])
    assert "hit@5" not in summarise([CaseResult("e", [], [])])


def test_load_set_rejects_overlapping_labels(tmp_path: Path) -> None:
    path = tmp_path / "set.json"
    path.write_text(json.dumps([{"query": "q", "expected": [1], "irrelevant": [1]}]))
    with pytest.raises(SystemExit):
        load_set(path)


def test_precision_and_ndcg_edge_cases() -> None:
    shown_alone = CaseResult("a", [7], [7])
    assert shown_alone.precision_at == 1.0
    assert shown_alone.ndcg == 1.0
    two_expected = CaseResult("b", [1, 2], [2, 9, 1, 8])  # hits at ranks 1 and 3; only the top 3 count for P@3
    assert two_expected.precision_at == pytest.approx(2 / 3)
    ideal = 1 + 1 / math.log2(3)
    assert two_expected.ndcg == pytest.approx((1 + 1 / math.log2(4)) / ideal)
    assert CaseResult("c", [1], [5, 6, 7, 8, 9, 1]).ndcg == 0.0  # hit beyond the top 5


def test_coverage_counts_distinct_services() -> None:
    results = [CaseResult("a", [1], [1, 2]), CaseResult("b", [2], [2, 3]), CaseResult("e", [], [])]
    assert coverage(results, 10) == pytest.approx(0.3)
    assert coverage(results, 0) == 0.0


def test_answer_cases_judge_the_reply_and_stay_out_of_ranking() -> None:
    cases = [
        {"query": "version?", "expected": [], "answer_contains": ["v1.2", "IJS"], "tag": "readme"},
        {"query": "what is it?", "expected": [], "no_clarify": True, "tag": "about"},
        {"query": "what is it, again?", "expected": [], "no_clarify": True, "tag": "about"},
        {"query": "wind", "expected": [1], "tag": "direct"},
    ]
    replies = {
        "version?": Run([], "Version V1.2, by ijs and COMS."),
        "what is it?": Run([4], "A catalogue."),
        "what is it, again?": Run([], "Which task?", clarified=True),
        "wind": Run([1], "Here.", fallback=True),
    }
    results = evaluate(cases, replies.__getitem__)
    assert [r.passed for r in results] == [True, True, False, True]
    summary = summarise(results)
    assert summary["answered"] == 2 / 3
    assert summary["hit@5"] == 1.0  # only the ranking case counts
    assert "abstain" not in summary  # answer cases with no services are not off-topic cases
    assert summary["clarify"] == 1 / 4
    assert summary["fallback"] == 1.0  # the only agent-mode turn fell back
    assert "steps" not in summary


def test_agent_turn_metrics() -> None:
    results = [
        CaseResult("a", [1], [1], steps=1, seconds=2.0),
        CaseResult("b", [1], [1], steps=3, seconds=4.0),
        CaseResult("c", [1], [1], fallback=True, seconds=9.0),
    ]
    summary = summarise(results)
    assert summary["steps"] == 2.0
    assert summary["fallback"] == pytest.approx(1 / 3)
    assert (summary["p50_s"], summary["p95_s"]) == (4.0, 9.0)
