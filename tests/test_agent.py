"""Agent grounding with a scripted LLM (no DB: retrieval and catalogue lookups are faked)."""

from __future__ import annotations

import json

import pytest

from app import agent
from app.llm import LLMMessage, LLMResponse
from app.reasoning import UserContext
from app.retrieval import RetrievalResult, ScoreBreakdown


class Scripted:
    """Returns the given replies in order, one per complete() call."""

    def __init__(self, *replies: object) -> None:
        self.replies = [r if isinstance(r, str) else json.dumps(r) for r in replies]
        self.seen_observation = ""  # the last message the model was sent

    def complete(self, messages: list[LLMMessage], *, temperature: float = 0.2, max_tokens: int = 1024) -> LLMResponse:
        self.seen_observation = messages[-1].content
        return LLMResponse(text=self.replies.pop(0), model="scripted")


def _hit(sid: int) -> RetrievalResult:
    breakdown = ScoreBreakdown(text=0.5, node=0.0, capability=0.0)
    return RetrievalResult(sid, f"Service {sid}", "Lab", "RES", 1.0, breakdown)


@pytest.fixture(autouse=True)
def fake_catalogue(monkeypatch: pytest.MonkeyPatch) -> None:
    records = {sid: {"id": sid, "title": f"Service {sid}", "owner": "Lab", "node_code": "RES"} for sid in (1, 2, 3)}
    monkeypatch.setattr(agent, "retrieve", lambda q, f, limit: [_hit(1), _hit(2)])
    monkeypatch.setattr(agent.catalogue, "get_services", lambda ids: {i: records[i] for i in ids if i in records})
    readme = {
        "title": "Service 3",
        "readme": "**Version:** v1.2",
        "readme_url": "https://github.com/ENERTEF/x/blob/a/R",
    }
    monkeypatch.setattr(agent.catalogue, "get_readme", lambda sid: readme if sid == 3 else None)


def test_agent_keeps_only_services_a_tool_returned() -> None:
    provider = Scripted(
        {"thought": "search", "action": "search_catalogue", "input": {"query": "wind forecast"}},
        {
            "answer": "Here you go.",
            "recommendations": [
                {"id": 2, "why": "fits"},
                {"id": 3, "why": "exists in the catalogue but no tool returned it"},
                {"id": 99, "why": "invented"},
                {"id": "2", "why": "duplicate"},
            ],
        },
    )
    result, _ = agent.run_agent("forecast my wind farm", UserContext(), provider)
    assert [r.service_id for r in result.recommendations] == [2]
    assert result.recommendations[0].title == "Service 2"  # from the database, not the model
    assert result.summary == "Here you go."


@pytest.mark.parametrize(
    "replies",
    [
        ("not json",),
        ({"action": "delete_everything", "input": {}},),
        tuple({"action": "search_catalogue", "input": {"query": "x"}} for _ in range(3)),  # never answers
    ],
)
def test_agent_failures_raise_for_pipeline_fallback(replies: tuple) -> None:
    with pytest.raises(agent.AgentError) as exc_info:
        agent.run_agent("anything", UserContext(), Scripted(*replies), max_steps=2)
    assert "delete_everything" not in str(exc_info.value)  # the router logs it: no model text (invariant 7)


def test_agent_reads_a_readme_and_may_recommend_that_service() -> None:
    provider = Scripted(
        {"thought": "details", "action": "get_readme", "input": {"id": 3}},
        {"answer": "According to its README, version v1.2.", "recommendations": [{"id": 3, "why": "asked about"}]},
    )
    result, _ = agent.run_agent("which version is service 3?", UserContext(), provider)
    assert [r.service_id for r in result.recommendations] == [3]
    assert "README of service 3" in provider.seen_observation


def test_agent_get_readme_without_a_readme() -> None:
    text, count = agent._Tools().get_readme({"id": 1})
    assert (text, count) == ("No README for service 1.", 0)


def test_agent_runs_only_the_first_of_several_actions_in_one_reply() -> None:
    first = {"thought": "search", "action": "search_catalogue", "input": {"query": "wind"}}
    second = {"thought": "then", "action": "get_readme", "input": {"id": 3}}
    provider = Scripted(
        json.dumps(first) + "\n" + json.dumps(second),
        {"answer": "Done.", "recommendations": [{"id": 3, "why": "never looked up"}]},
    )
    result, _ = agent.run_agent("wind", UserContext(), provider)
    assert result.recommendations == []  # the README was never read, so service 3 is unknown


def test_agent_may_answer_from_the_search_of_the_message_as_written() -> None:
    provider = Scripted({"answer": "Service 1 fits.", "recommendations": [{"id": 1, "why": "fits"}]})
    result, _ = agent.run_agent("forecast my wind farm", UserContext(), provider)
    assert [r.service_id for r in result.recommendations] == [1]  # found by the first search, no tool call
    assert "with the user's message as written" in provider.seen_observation


def test_cited_passages_come_from_the_database(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.retrieval import Passage, PassageFigure

    def passage(chunk_id: int, sid: int) -> Passage:
        url = f"https://example.eu/D5.9-{chunk_id}"
        figure = PassageFigure(
            "Figure 4", f"Figure 4 - Buoys {chunk_id}", [chunk_id * 10], "CC BY 4.0", "https://cc.example"
        )
        return Passage(
            chunk_id,
            "D5.9 - Wave services",
            "deliverable",
            url,
            "4 TEF RES > 4.1 Wave",
            "§4.1",
            "MAE 3 %",
            [sid],
            1.0,
            [figure],
        )

    monkeypatch.setattr(agent, "retrieve_passages", lambda q, service_ids=None: [passage(10, 2), passage(11, 3)])
    provider = Scripted(
        {"thought": "how was it validated", "action": "search_documents", "input": {"query": "wave validation"}},
        {
            "answer": "Validated with buoys (D5.9, §4.1).",
            "recommendations": [
                {"id": 2, "why": "validated", "evidence": ["P1", "P2", "P7", "F2", "https://evil.example"]},
                {"id": 3, "why": "reached through a passage only", "evidence": ["F2"]},
            ],
        },
    )
    result, _ = agent.run_agent("how was the wave service validated?", UserContext(), provider)
    by_id = {r.service_id: r for r in result.recommendations}
    # P2 and its figure F2 are about service 3, P7 was never returned, a link is not an id: dropped for service 2
    assert [(e.document, e.anchor, e.link, e.figures) for e in by_id[2].evidence] == [
        ("D5.9 - Wave services", "§4.1", "https://example.eu/D5.9-10", [])
    ]
    # a passage's services are grounded; a cited figure brings its passage, caption and images from the database
    [only] = by_id[3].evidence
    assert only.link == "https://example.eu/D5.9-11"
    assert [(f.caption, f.image_ids, f.licence) for f in only.figures] == [("Figure 4 - Buoys 11", [110], "CC BY 4.0")]
    assert "[F2] Figure 4 - Buoys 11" in provider.seen_observation
    assert "cite as: D5.9, §4.1" in provider.seen_observation  # the short form the answer names


def test_get_figures_lists_a_services_figures_and_they_can_be_cited(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.retrieval import Passage, PassageFigure

    def figures(sid: int) -> list[Passage]:
        if sid != 3:
            return []
        fig = PassageFigure(
            "Figure 19", "Figure 19 - Dashboard of CCT per generator", [124], "CC BY 4.0", "https://cc"
        )
        return [
            Passage(
                70,
                "D5.9 - Grid services",
                "deliverable",
                "https://example.eu/D5.9",
                "5 TSO > 5.1.3 Demo",
                "§5.1.3",
                "Figure 19 - Dashboard of CCT per generator",
                [3],
                0.0,
                [fig],
            )
        ]

    monkeypatch.setattr(agent, "service_figures", figures)
    provider = Scripted(
        {"thought": "figures", "action": "get_figures", "input": {"id": 3}},
        {
            "answer": "No performance plot; the closest is the dashboard (D5.9, §5.1.3).",
            "recommendations": [{"id": 3, "why": "asked about", "evidence": ["F1"]}],
        },
    )
    result, _ = agent.run_agent("show me performance figures of service 3", UserContext(), provider)
    assert "[F1] Figure 19 - Dashboard of CCT per generator" in provider.seen_observation
    assert "cite as: D5.9, §5.1.3" in provider.seen_observation
    [rec] = result.recommendations  # service 3 is grounded by the tool that listed its figures
    [evidence] = rec.evidence
    assert (evidence.anchor, [(f.label, f.image_ids) for f in evidence.figures]) == ("§5.1.3", [("Figure 19", [124])])
    assert agent._Tools().get_figures({"id": 1}) == ("No figures in the documents of service 1.", 0)


def test_figures_and_passages_named_in_the_answer_reach_the_card(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.retrieval import Passage, PassageFigure

    def passage(chunk_id: int, anchor: str, label: str) -> Passage:
        fig = PassageFigure(label, f"{label} - Caption {chunk_id}", [chunk_id * 10], "CC BY 4.0", "https://cc")
        return Passage(
            chunk_id, "D5.9 - Grid", "deliverable", "https://example.eu/D5.9", "5 TSO", anchor, "x", [3], 0.0, [fig]
        )

    passages = [passage(70, "§5.1.3", "Figure 19"), passage(71, "§5.1.2", "Figure 7"), passage(72, "§6.1", "Figure 7")]
    monkeypatch.setattr(agent, "service_figures", lambda sid: passages if sid == 3 else [])
    provider = Scripted(
        {"thought": "figures", "action": "get_figures", "input": {"id": 3}},
        # no recommendations and no ids: the answer names Service 3, Figure 19, a section, and an ambiguous label
        {
            "answer": "Service 3 has a dashboard, Figure 19, and two charts both labelled Figure 7 (D5.9, §5.1.2).",
            "recommendations": [],
        },
    )
    result, _ = agent.run_agent("show me figures of service 3", UserContext(), provider)
    [rec] = result.recommendations  # the one service a tool returned whose title the answer names
    assert rec.service_id == 3
    assert [(e.anchor, [f.label for f in e.figures]) for e in rec.evidence] == [
        ("§5.1.2", []),  # named as "(D5.9, §5.1.2)"; its Figure 7 is ambiguous with the one in §6.1
        ("§5.1.3", ["Figure 19"]),
    ]


def test_no_card_when_the_answer_names_several_services() -> None:
    provider = Scripted({"answer": "Service 1 and Service 2 both forecast wind.", "recommendations": []})
    result, _ = agent.run_agent("compare", UserContext(), provider)
    assert result.recommendations == []


def test_focus_scopes_the_turn_to_the_selected_services(monkeypatch: pytest.MonkeyPatch) -> None:
    searched: list = []
    monkeypatch.setattr(agent, "retrieve_passages", lambda q, service_ids=None: searched.append(service_ids) or [])
    provider = Scripted(
        {"thought": "look elsewhere", "action": "search_catalogue", "input": {"query": "wind"}},
        {"thought": "another service", "action": "get_readme", "input": {"id": 1}},
        {"thought": "documents", "action": "search_documents", "input": {"query": "validation"}},
        {"answer": "About service 3.", "recommendations": [{"id": 1, "why": "seen earlier"}, {"id": 3, "why": "x"}]},
    )
    # 99 is not a published service: ignored, never a card
    result, _ = agent.run_agent("how was it validated?", UserContext(), provider, focus=[3, 99], max_steps=4)
    assert [r.service_id for r in result.recommendations] == [3]  # the selected service only
    assert searched == [[3]]  # document search limited to the selection


def test_focused_turn_starts_from_the_selected_records() -> None:
    provider = Scripted(
        {"thought": "other id", "action": "get_figures", "input": {"id": 2}},
        {"answer": "Service 3 it is.", "recommendations": [{"id": 3, "why": "selected"}]},
    )
    agent.run_agent("tell me more", UserContext(), provider, focus=[3])
    assert "Error: the user selected services [3]" in provider.seen_observation
