"""Retrieval evaluation: score retrieve() against a labelled query set.

Usage:
    python -m app.evaluate                  # retrieval as configured, no LLM hints
    python -m app.evaluate --with-llm       # add node/capability hints from the configured LLM, as chat does
    python -m app.evaluate --with-reasoning # full chat path: hints, retrieval, then the LLM drops misfits
    python -m app.evaluate --agent          # chat in agent mode, falling back to the pipeline as chat does
    python -m app.evaluate path/to/set.json

Each case is {"query": str, "expected": [service_id, ...], "irrelevant": [service_id, ...], "tag": str}.
A case with expected ids is a hit when any of them is in the top K results
(K = what chat shows). A case with an empty expected list is off-topic: it
passes only when retrieval returns nothing. "irrelevant" (optional) lists
services that must not be shown for the query; showing one counts in the
"wrong" metric. Services in neither list are unjudged: they count for
nothing in "wrong" and as not relevant in precision@3 and nDCG@5.

Answer cases judge the reply instead of the services shown, for questions a
list of services can't answer (about EnerTEF itself, a service's version):
"no_clarify": true fails the case when the reply is a clarifying question,
and "answer_contains": [str, ...] needs every string in the reply (case
insensitive). They count in "answered", not in the ranking metrics. Every
mode also reports how often the reply was a clarifying question, response
time (p50, p95) and, for --agent, how often it fell back to the pipeline and
how many tool calls it made.
"""

from __future__ import annotations

import argparse
import json
import math
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import sqlalchemy as sa

from app.retrieval import RetrievalFilters, retrieve
from app.sync_db import get_sync_engine

DEFAULT_SET = Path(__file__).parent.parent / "data" / "eval_retrieval.json"
K = 5  # chat returns the top 5
P_AT = 3  # precision@3, KPI Q1


@dataclass
class Run:
    """What one chat turn produced; a search function may return this or just the ids."""

    ids: list[int]
    reply: str = ""
    clarified: bool = False
    fallback: bool = False  # agent mode only: the agent failed and the pipeline answered
    steps: int | None = None  # agent mode only: tool calls in the turn
    fallback_reason: str = ""  # agent mode only: why the agent failed


@dataclass
class CaseResult:
    query: str
    expected: list[int]
    returned: list[int]
    tag: str = ""
    irrelevant: list[int] = field(default_factory=list)
    answer_contains: list[str] = field(default_factory=list)
    no_clarify: bool = False
    reply: str = ""
    clarified: bool = False
    fallback: bool = False
    steps: int | None = None
    fallback_reason: str = ""
    seconds: float = 0.0

    @property
    def answer_case(self) -> bool:
        return bool(self.answer_contains) or self.no_clarify

    @property
    def answered(self) -> bool:
        reply = self.reply.lower()
        return not self.clarified and all(s.lower() in reply for s in self.answer_contains)

    @property
    def wrong(self) -> int:
        return len(set(self.returned) & set(self.irrelevant))

    @property
    def first_hit_rank(self) -> int | None:
        return next((i for i, sid in enumerate(self.returned, 1) if sid in self.expected), None)

    @property
    def precision_at(self) -> float:
        """Share of the first P_AT results shown that are expected; 0 when nothing is shown.

        The denominator is what the user sees (chat may show fewer than P_AT), so
        one correct answer shown alone scores 1.0.
        """
        shown = self.returned[:P_AT]
        return sum(sid in self.expected for sid in shown) / len(shown) if shown else 0.0

    @property
    def ndcg(self) -> float:
        """nDCG@K with binary relevance (expected = 1, anything else = 0)."""
        dcg = sum(1 / math.log2(i + 1) for i, sid in enumerate(self.returned[:K], 1) if sid in self.expected)
        ideal = sum(1 / math.log2(i + 1) for i in range(1, min(len(self.expected), K) + 1))
        return dcg / ideal if ideal else 0.0

    @property
    def passed(self) -> bool:
        if self.answer_case:
            return self.answered
        return not self.returned if not self.expected else self.first_hit_rank is not None


def load_set(path: Path = DEFAULT_SET) -> list[dict]:
    cases = json.loads(path.read_text())
    for i, case in enumerate(cases):
        if case.get("answer_contains") or case.get("no_clarify"):
            case.setdefault("expected", [])
        if not case.get("query") or not isinstance(case.get("expected"), list):
            raise SystemExit(f"ERROR: case {i} in {path} needs a query and an expected list or answer checks")
        if set(case.get("irrelevant", [])) & set(case["expected"]):
            raise SystemExit(f"ERROR: case {i} in {path} lists a service as both expected and irrelevant")
    return cases


def _plain_search(query: str) -> list[int]:
    return [h.service_id for h in retrieve(query, RetrievalFilters(), limit=K)]


def evaluate(
    cases: list[dict],
    search: Callable[[str], list[int] | Run] = _plain_search,
) -> list[CaseResult]:
    """Run *search* (query -> ranked service ids, or a Run) over *cases*."""
    results = []
    for case in cases:
        started = time.monotonic()
        out = search(case["query"])
        seconds = time.monotonic() - started
        run = out if isinstance(out, Run) else Run(ids=out)
        results.append(
            CaseResult(
                query=case["query"],
                expected=case["expected"],
                returned=run.ids,
                tag=case.get("tag", ""),
                irrelevant=case.get("irrelevant", []),
                answer_contains=case.get("answer_contains", []),
                no_clarify=case.get("no_clarify", False),
                reply=run.reply,
                clarified=run.clarified,
                fallback=run.fallback,
                steps=run.steps,
                fallback_reason=run.fallback_reason,
                seconds=seconds,
            )
        )
    return results


def _percentile(values: list[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, math.ceil(q * len(ordered)) - 1)]


def summarise(results: list[CaseResult]) -> dict[str, float]:
    """Metrics over *results*. Ranking metrics use only cases with expected ids;
    abstain uses only off-topic cases. A metric is omitted when it has no cases."""
    relevant = [r for r in results if r.expected and not r.answer_case]
    offtopic = [r for r in results if not r.expected and not r.answer_case]
    answers = [r for r in results if r.answer_case]
    summary: dict[str, float] = {"queries": len(results)}
    if relevant:
        ranks = [r.first_hit_rank for r in relevant]
        summary[f"hit@{K}"] = sum(rank is not None for rank in ranks) / len(relevant)
        summary[f"mrr@{K}"] = sum(1 / rank for rank in ranks if rank) / len(relevant)
        summary[f"precision@{P_AT}"] = sum(r.precision_at for r in relevant) / len(relevant)
        summary[f"ndcg@{K}"] = sum(r.ndcg for r in relevant) / len(relevant)
        summary[f"recall@{K}"] = sum(len(set(r.returned) & set(r.expected)) / len(r.expected) for r in relevant) / len(
            relevant
        )
        summary["returned"] = sum(len(r.returned) for r in relevant) / len(relevant)
        summary["wrong"] = sum(r.wrong for r in relevant) / len(relevant)
        summary["false_abstain"] = sum(not r.returned for r in relevant) / len(relevant)
    if offtopic:
        summary["abstain"] = sum(not r.returned for r in offtopic) / len(offtopic)
    if answers:
        summary["answered"] = sum(r.answered for r in answers) / len(answers)
    if results:
        summary["clarify"] = sum(r.clarified for r in results) / len(results)
        summary["p50_s"] = _percentile([r.seconds for r in results], 0.5)
        summary["p95_s"] = _percentile([r.seconds for r in results], 0.95)
    agent = [r for r in results if r.steps is not None or r.fallback]
    if agent:
        summary["fallback"] = sum(r.fallback for r in agent) / len(agent)
        steps = [r.steps for r in agent if r.steps is not None]
        if steps:
            summary["steps"] = sum(steps) / len(steps)
    return summary


def coverage(results: list[CaseResult], catalogue_size: int) -> float:
    """Share of catalogue services that appear in at least one top K (KPI Q3, offline)."""
    return len(_services_shown(results)) / catalogue_size if catalogue_size else 0.0


def _services_shown(results: list[CaseResult]) -> set[int]:
    return {sid for r in results for sid in r.returned if sid is not None}  # None: a community submission


def _catalogue_size() -> int:
    with get_sync_engine().connect() as conn:
        return conn.execute(sa.text("SELECT count(*) FROM service WHERE is_published")).scalar_one()


def _llm_search(*, reasoning: bool) -> Callable[[str], list[int] | Run]:
    from app.llm import get_provider  # noqa: PLC0415 — only needed with an LLM
    from app.profiling import extract_context  # noqa: PLC0415
    from app.reasoning import UserContext, recommend  # noqa: PLC0415

    provider = get_provider()

    def search(query: str) -> list[int] | Run:
        ctx = extract_context(query, provider)
        if reasoning:
            context = UserContext(node_code=ctx["node_code"], capability_codes=ctx["capability_codes"])
            result = recommend(query, context, limit=K, provider=provider)
            return Run(
                [r.service_id for r in result.recommendations], result.summary, bool(result.clarifying_question)
            )
        filters = RetrievalFilters(node_code=ctx["node_code"], capability_codes=ctx["capability_codes"])
        return [h.service_id for h in retrieve(query, filters, limit=K)]

    return search


def _agent_search() -> Callable[[str], Run]:
    """Chat in agent mode for an anonymous user: the agent, or the pipeline when it fails."""
    from app.agent import AgentError, run_agent  # noqa: PLC0415 — only needed with an LLM
    from app.llm import LLMMessage, LLMResponse, get_provider  # noqa: PLC0415
    from app.reasoning import UserContext  # noqa: PLC0415

    class Counting:
        """Counts complete() calls: an agent turn makes one per tool call plus the final answer."""

        def __init__(self) -> None:
            self.inner, self.calls = get_provider(), 0

        def complete(
            self, messages: list[LLMMessage], *, temperature: float = 0.2, max_tokens: int = 1024
        ) -> LLMResponse:
            self.calls += 1
            return self.inner.complete(messages, temperature=temperature, max_tokens=max_tokens)

    provider = Counting()
    pipeline = _llm_search(reasoning=True)

    def search(query: str) -> Run:
        provider.calls = 0
        try:
            result, _ = run_agent(query, UserContext(), provider)
        except AgentError as exc:
            out = pipeline(query)
            run = out if isinstance(out, Run) else Run(out)
            run.fallback = True
            cause = f": {type(exc.__cause__).__name__}: {exc.__cause__}" if exc.__cause__ else ""
            run.fallback_reason = f"{exc}{cause}"[:300]
            return run
        ids = [r.service_id for r in result.recommendations]
        return Run(ids, result.summary, bool(result.clarifying_question), steps=provider.calls - 1)

    return search


def _format(summary: dict[str, float]) -> str:
    return "  ".join(f"{k}={v:.3f}" if isinstance(v, float) else f"{k}={v}" for k, v in summary.items())


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("path", nargs="?", type=Path, default=DEFAULT_SET)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--with-llm", action="store_true", help="use LLM-extracted node/capability hints")
    mode.add_argument("--with-reasoning", action="store_true", help="full chat path, including the LLM's filter")
    mode.add_argument("--agent", action="store_true", help="chat in agent mode, with the pipeline as fallback")
    args = parser.parse_args(argv)

    if args.agent:
        search: Callable[[str], list[int] | Run] = _agent_search()
    elif args.with_llm or args.with_reasoning:
        search = _llm_search(reasoning=args.with_reasoning)
    else:
        search = _plain_search
    results = evaluate(load_set(args.path), search)
    for r in results:
        if r.passed:
            continue
        if r.answer_case:
            why = "a clarifying question" if r.clarified else f"missing {r.answer_contains}"
            print(f"FAIL  [{r.tag}] {r.query!r}: {why}; reply {r.reply[:160]!r}")
        else:
            print(f"FAIL  [{r.tag}] {r.query!r}: expected {r.expected or 'nothing'}, got {r.returned}")
    for r in results:
        if r.fallback:
            print(f"FALLBACK  [{r.tag}] {r.query!r}: {r.fallback_reason}")
    print()
    for tag in sorted({r.tag for r in results}):
        print(f"{tag or '(untagged)':>13}  {_format(summarise([r for r in results if r.tag == tag]))}")
    print(f"{'ALL':>13}  {_format(summarise(results))}")
    size = _catalogue_size()
    shown = len(_services_shown(results))
    print(f"{'coverage':>13}  {coverage(results, size):.3f}  ({shown} of {size} services in some top {K})")


if __name__ == "__main__":
    main()
