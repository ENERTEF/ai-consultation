# EnerTEF AI Consultation — Retrieval Layer

Hybrid search: Postgres full-text ranking plus dense embeddings
(embeddinggemma-2), with node and capability boosts and a relevance gate that
returns nothing for off-topic queries.

## Interface contract

```python
from app.retrieval import retrieve, RetrievalFilters, RetrievalResult

results: list[RetrievalResult] = retrieve(
    query="smart charging optimisation",
    filters=RetrievalFilters(
        node_code="EV",
        capability_codes=["OPTIMIZATION_DECISION"],
    ),
    limit=10,
)
```

This signature is the **stable seam**. Future implementations (vector search,
RAG over deliverables) MUST satisfy it unchanged so the reasoning layer
never needs to change.

### Types

```python
@dataclass
class RetrievalFilters:
    node_code: str | None  # optional node hint
    capability_codes: list[str]  # optional capability hints (may be empty)


@dataclass
class ScoreBreakdown:
    text: float  # Postgres ts_rank component
    node: float  # node boost component
    capability: float  # capability boost component (additive per cap matched)


@dataclass
class RetrievalResult:
    service_id: int
    title: str
    owner: str | None
    node_code: str | None
    score: float  # = text + node + capability (+ dense when on)
    score_breakdown: ScoreBreakdown
```

## Scoring model: soft facet boosting

Every published service is a candidate. Facets **boost** score; they do not
exclude. The score is a transparent, additive sum:

```
score = text_score + node_score + capability_score
```

| Component | Value | Condition |
|-----------|-------|-----------|
| `text_score` | `ts_rank(search_tsv, plainto_tsquery(query))`, × `TEXT_WEIGHT = 0.5` when dense search is on | query non-empty; else 0 |
| `node_score` | `NODE_BOOST = 0.4` | `service.node_code == filters.node_code` |
| `capability_score` | `CAPABILITY_BOOST × N = 0.15 × N` | N = # of `filters.capability_codes` the service has |
| `dense_score` | `DENSE_WEIGHT × (sim − min) / (1 − min)` | dense search on; `sim` = cosine similarity, `min` = `DENSE_MIN_SIMILARITY` |

`ts_rank` returns `1e-20`, not 0, when no query word matches; retrieval treats
that floor as 0, so `text_score > 0` means at least one word matched.

### Boost constant rationale

**`NODE_BOOST = 0.4`**  
A node-only match (no text, one node) reaches 0.40. A meaningful text hit
(`ts_rank ≈ 0.5+` for a well-matched document) beats that, confirming text
is the primary signal. A facet match can *nudge* a text-weak service up, but
cannot dominate a service with strong text relevance.

**`CAPABILITY_BOOST = 0.15`**  
One capability match adds 0.15; two adds 0.30. Combined with a node boost
(0.40 + 0.30 = 0.70) a well-faceted service can be competitive, but a very
strong text match (ts_rank > 0.7) still wins. This preserves text primacy
while making multi-capability matches meaningfully better than single matches.

### Tiebreaker

Equal scores are resolved by `source` (`service` before `submission`), then
ascending `service_id`, then `submission_id`. The sort is deterministic:
repeated calls with identical inputs always produce identical output.

### Empty query

An empty or `None` query sets `text_score = 0` for all services. The ordering
is then pure facet boost + ascending `service_id` tiebreaker. This is a valid,
deterministic response — not an error.

### Unknown filter values

Unknown `node_code` or `capability_codes` values boost nothing. They produce
no error and no warning. This matches the soft-boost contract.

## Hybrid search and the relevance gate

Full-text search alone can't match paraphrases ("rating plate" vs
"nameplate") or non-English queries, and can't say "nothing here": every
published item is a candidate, so an off-topic question still got five services.

With `EMBEDDING_BASE_URL` set (docker compose sets it to the `embed` service),
retrieval also uses dense embeddings from embeddinggemma-2, served by a CPU-only
llama.cpp container:

- **Items** are embedded when written: services by the ingest loader on every
  run, submissions when a moderator publishes them. Vectors are stored
  L2-normalised in `embedding vector(768)` (`pgvector`, HNSW index with
  cosine distance).
- **Per query**, retrieval embeds the query (~20 ms on CPU) and PostgreSQL
  computes the cosine similarity (`1 - (embedding <=> query)`) for every
  published item it returns (up to `DENSE_POOL = 200`, chosen by keyword
  order; the whole catalogue today). At this size the planner scans the
  table and the HNSW index is unused; it serves nearest-neighbour queries
  once a table grows.
- **Gate:** items with similarity below `DENSE_MIN_SIMILARITY` are dropped.
  Items without an embedding stay only if they have a full-text match. If
  nothing passes, retrieval returns `[]` and the reasoning layer answers "No
  matching services found".
- **Score:** surviving items get a `dense_score` (0 at the gate,
  `DENSE_WEIGHT = 3.0` at similarity 1) added to the facet components and to
  the full-text score at `TEXT_WEIGHT = 0.5`, and are re-sorted. `ts_rank`
  is ~1.0 for any title sharing a word such as "power" or "forecast", so at
  full weight it hid the difference in meaning between, say, wind and wave
  forecasting.
- **Tail cutoff:** items scoring below `RELATIVE_MIN_SCORE = 0.6` of the top
  item's score are dropped.
- **Known limit:** items that share the node, capability and keyword
  components still sit close in total score, and embeddinggemma-2 itself puts
  some near-neighbours close together: "we need to forecast wind power for our
  farm" retrieves the wave and PV forecasting services in 3rd and 5th place. A
  cutoff on the dense part alone would drop them but costs hit@5 (0.969 →
  0.938 on the evaluation set). Instead the reasoning layer lets the LLM drop such
  clear mismatches from the top 5 ([reasoning.md](reasoning.md#grounding-model-structural)).
- **Fallback:** if embedding the query fails, retrieval logs a warning and
  returns the full-text ranking without a gate (`dense` is `None` in every
  breakdown).

The gate reads only rows the SQL query returned, so the published-only guard
below is unchanged. With `EMBEDDING_BASE_URL` empty (the default, used in CI)
retrieval is the deterministic full-text ranking; unit tests use fake
embeddings.

**Calibration.** `DENSE_MIN_SIMILARITY = 0.65` comes from the evaluation set:
the most similar service to any off-topic query scored 0.6449, the least
similar expected service of a relevant query 0.6602. That margin is narrow —
embeddinggemma-2 similarities sit in a tight 0.58–0.77 band — so recalibrate
whenever the model, its prompts, or the eval set change. The weights and the
tail cutoff were chosen together on the eval set, see Evaluation.

## Published-only guard

Every query carries a published-only guard: `WHERE s.is_published = TRUE`
in the service arm and `WHERE sub.status = 'PUBLISHED'` in the submission
arm. This guard is mandatory for two reasons:

1. **Moderation quarantine**: a user submission in `PENDING_REVIEW` or
   `APPROVED` must never be retrievable. The
   retrieval layer enforces this unconditionally — no caller can opt out.
2. **Explainability**: the LLM reasoning layer can only cite content
   that retrieval returned. The published-only filter ensures the LLM can
   never be asked to explain a service that a human has not cleared.

This guard must be preserved by any future retrieval implementation.
Passages follow the same rule: only approved documents, under published services (below).

## Implementation notes

- Uses Postgres `plainto_tsquery` (not `to_tsquery`) for natural-language
  queries — handles multi-word phrases and unexpected punctuation gracefully.
- `search_tsv` is a `GENERATED ALWAYS AS STORED` column: title tokens are
  weighted `A` (higher), description tokens `B` (lower). This means a query
  matching the title ranks above an equivalent match in the description.
- The SQL uses a CTE for capability boosts to keep the main query readable
  and avoid fan-out from a JOIN.
- A module-level sync SQLAlchemy engine is lazy-initialised once and reused
  across calls.

## Evaluation

`data/eval_retrieval.json` holds labelled queries: realistic user phrasings,
each with the catalogue service ids that should be recommended (`expected`)
and, for 53 of them, services that clearly should not be (`irrelevant`, 134
in total). Services in neither list are unjudged — adjacent or partly useful.
The `irrelevant` labels cover every service that any tested weighting put in
the top 5. All labels are a first draft made from service titles and need
review by domain partners.

Each case has a tag:

| Tag | Cases | What it tests |
|---|---|---|
| `direct` | 36 | Wording close to the service titles |
| `paraphrase` | 16 | Same needs without the catalogue's vocabulary |
| `multilingual` | 12 | Slovenian, Greek, French, German, Italian, Spanish (need native-speaker review) |
| `offtopic` | 8 | Unrelated questions; `expected` is `[]`, the right answer is nothing |
| `vague` | 10 | Needs with no concrete task ("I need AI"); `expected` is `[]`, the right answer is a clarifying question, which only `--with-reasoning` and `--agent` can give |
| `multi` | 5 | Needs spanning several services (forecast *and* maintain); `expected` lists all of them, so `recall@5` shows how many were found |
| `about` | 5 | Questions about EnerTEF itself; answer case (below): no clarifying question, and for two of them a fact the reply must contain |
| `readme` | 7 | A service's version, authors or origin, which only its README states; answer case with the strings from the README the reply must contain |

**Answer cases** judge the reply instead of the services shown: `no_clarify`
fails the case when the reply is a clarifying question, `answer_contains`
lists strings the reply must contain (case-insensitive). They count in
`answered` and stay out of the ranking metrics and `abstain`. Only modes that
write a reply (`--with-reasoning`, `--agent`) can pass them.

```bash
python -m app.evaluate              # retrieval as configured (hybrid when EMBEDDING_BASE_URL is set)
python -m app.evaluate --with-llm   # adds node/capability hints from the configured LLM, as chat does
python -m app.evaluate --with-reasoning  # full chat path: hints, retrieval, then the LLM drops misfits
python -m app.evaluate --agent      # chat in agent mode, falling back to the pipeline as chat does
```

It prints every failing case and, per tag and overall: `hit@5` (share of
answerable queries with an expected service in the top 5, which is what chat
shows), `mrr@5`, `recall@5` (share of all expected services found),
`precision@3` (share of the first three results shown that are expected;
the denominator is what is shown, so one right answer shown alone scores
1.0, and unjudged services count as not relevant), `ndcg@5` (binary
relevance), `returned` (average results per answerable query), `wrong`
(average labelled-irrelevant services shown per answerable query),
`false_abstain` (answerable queries that got nothing) and `abstain`
(off-topic and vague queries correctly answered with no results),
`answered` (answer cases passed), `clarify` (share of all replies that were a
clarifying question), `p50_s` and `p95_s` (seconds per turn), and with
`--agent` also `fallback` (turns where the agent failed and the pipeline
answered; each is printed as a `FALLBACK` line with the reason) and `steps` (tool calls per agent turn). A last line gives catalogue
`coverage`: the share of published services that appear in at least one top 5. Run it before and after any change to ranking,
prompts, thresholds, or models.

Results on 2026-12-04 with the default model, Qwen3.6 35B-A3B (Q4), with
document passages and figures (65 services, all 99 cases; ranges over 2
runs per mode, since LLM runs vary by several cases):

| Mode | hit@5 | precision@3 | ndcg@5 | wrong | abstain | answered | p50 / p95 s | coverage | fallback |
|---|---|---|---|---|---|---|---|---|---|
| pipeline (`--with-reasoning`) | 0.971 | 0.783–0.797 | 0.909–0.915 | 0.072–0.087 | 0.833–0.889 | 0.083–0.167 | 3.4–3.5 / 6.3–6.4 | 59–60 of 65 | — |
| agent (`--agent`) | 0.986 | 0.908–0.913 | 0.913–0.917 | 0.014–0.029 | 0.889–0.944 | 0.917–1.000 | 7.8–8.3 / 18.6–22.3 | 55–56 of 65 | 2 of 99 |

- **Agent:** 1.2 tool calls per turn. The fallbacks were three replies
  naming a tool that does not exist and one turn that reached the step
  limit. It shows fewer services per query than the pipeline, so fewer
  services appear anywhere (coverage).
- **Pipeline:** README questions fail (it has no README access), and most
  "what is EnerTEF?" questions get a clarifying question.
- **Both:** miss "we keep losing supply on the high-voltage grid" (95), and
  a few vague cases get services instead of a clarifying question.
- **Caveat:** the relevance threshold, weights and cutoff were tuned on this
  same set, and the `irrelevant` labels were made alongside the tuning, so
  these numbers are optimistic; a held-out set is needed before quoting
  them externally.

## Passages from project documents

`retrieve_passages(query, service_ids=None, limit=5) -> list[Passage]`
searches the chunks of project documents (READMEs, the files they link to,
public deliverables; see [ingestion.md](ingestion.md#document-ingest)). It
sits beside `retrieve()`, not inside it: a passage is evidence for a
service, never a result of its own.

- **What can come back:** only chunks of documents a person approved
  (`document.is_published`), and only chunks a link to a published service
  covers: a link without a section covers the whole document, `§4.1`
  covers §4.1 and §4.1.x, `inputs` covers the README heading `#inputs`.
  A chunk of an unapproved document, or of a section no link covers (a
  deliverable section not yet linked), is never returned. Each passage
  carries the ids of the services it is evidence for; `service_ids` keeps
  passages linked to any of those services (the agent passes one service,
  or the services the user selected).
- **Scoring:** as for services: `ts_rank` (times `TEXT_WEIGHT` with dense
  search on) plus the rescaled dense similarity, the same relevance gate
  (`DENSE_MIN_SIMILARITY`) and relative floor; without embeddings a passage
  needs a full-text match. Chunks were embedded with their document title,
  heading path and the titles of their linked services as context.
- **Link:** `Passage.link` is the document's source link, plus the heading
  anchor where the page has one (a README on GitHub); a deliverable's
  section number (`§4.1.3`) is cited next to the link, since the published
  file has no anchors.
- **Figures:** a passage carries the figures of its section whose caption
  is in its text (`Passage.figures`: label, caption, image ids). An image
  is served (`figure_image`) only under the same rule as the passage:
  approved document, section linked to a published service.
  `service_figures(service_id)` lists the passages of one service's linked
  sections that hold figures, in document order and without ranking, for
  the agent's `get_figures` tool: a request for figures then doesn't
  depend on a search ranking the right passage first.

The agent reaches passages through its `search_documents` tool
([reasoning.md](reasoning.md#agent-mode-reasoning_modeagent)).

## Future seam for vector/RAG

Dense embeddings are in place (above) in `pgvector` columns with HNSW
indexes; passages have their own search (above). The `retrieve()`
interface — inputs, outputs, types — stays identical. The scoring model may change internally, but
`score_breakdown` must still expose components that explain the result.
