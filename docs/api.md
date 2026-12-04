# EnerTEF AI Consultation — Chat API

## Overview

The API is the product. The thin Jinja2 + JS UI at `GET /` is a disposable
demonstrator that consumes the same JSON API any other client would. All
recommendation logic lives behind these endpoints.

---

## Endpoints

### `POST /api/chat`

Process one chat turn. What happens depends on whether the caller is signed
in (any valid token; no role needed):

| | Anonymous | Signed in |
|---|---|---|
| Retrieval (hybrid search, gate, cutoff) | yes | yes |
| Topic hints | none | stored profile + LLM extraction from this message |
| LLM explanation, drop of misfits, clarifying question | no | yes |
| `why` | `null` | text |
| `used_llm` | `false` | `true` unless the LLM failed |

Each request stands alone: the server keeps no per-user state and sets no
cookie. `ANONYMOUS_LLM=true` (both compose files set it for this draft)
gives anonymous users the signed-in column too, with hints from their
message only.

The table describes the pipeline (`REASONING_MODE=pipeline`, the app's
default). In agent mode (`REASONING_MODE=agent`, the default in both compose
files) the LLM column is the agent instead: it searches with read-only tools
and selects among the services they returned, the stored profile hints go
to it as context rather than as search boosts, and no separate extraction
call is made. When the agent gives no usable answer, the pipeline answers.

**Request**

```json
{
  "message": "tell me more about the second one",
  "history": [
    { "role": "user", "content": "I work for a DSO and need anomaly detection for grid faults" },
    { "role": "assistant", "content": "Two services fit...\nServices shown:\n1. [id 9003] ...\n2. [id 9006] ..." }
  ],
  "focus": [9006]
}
```

`message` must contain at least one non-space character and at most 2,000
characters, otherwise the request is rejected with 422 before any LLM call.

`history` is optional: up to 6 recent turns (`user` or `assistant`, at most
2,000 characters each), oldest first, kept by the client so follow-up
questions work without server state. The agent mode
([reasoning.md](reasoning.md#agent-mode-reasoning_modeagent)) uses it; the
pipeline and the anonymous list-only mode ignore it. It is never stored or
logged.

`focus` is optional: up to 5 service ids the user selected (the demo UI's
Focus box on a card). In agent mode the turn is then about those services
only: ids that are not published services are ignored, and cards can only
be selected services. If the agent fails on such a turn, the reply lists
the selected services (with `why: null`) and a note instead of running an
unscoped search. If none of the ids is a published service, the turn is
not scoped at all. The pipeline and the anonymous list-only mode ignore
`focus`.

**Response** (signed-in user; an illustrative example: the service, the
deliverable and its link are made up)

```json
{
  "reply": "Here are the most relevant EnerTEF services for your need...",
  "recommendations": [
    {
      "service_id": 9001,
      "title": "Data-Driven Fuel Cell Performance and Degradation Modelling",
      "owner": "Example Lab",
      "node_code": "H2",
      "score": 0.5561,
      "score_breakdown": { "text": 0.0061, "node": 0.4, "capability": 0.15, "dense": null },
      "why": "It predicts fuel cell degradation from operating data...",
      "source": "service",
      "submission_id": null,
      "source_url": "https://enertef.eu/service/details/9001",
      "repository_url": "https://github.com/example/fuel-cell-modelling",
      "readme_url": "https://github.com/example/fuel-cell-modelling/blob/<commit>/README.md",
      "business_need": "Operators need to plan maintenance before efficiency drops...",
      "kpis": ["Prediction error of remaining useful life"],
      "data_provided": ["Degradation forecasts per stack"],
      "evidence": [
        {
          "document": "D5.9 – Demonstration of AI services (1st cycle)",
          "section": "8 TEF H2 > 8.1 Fuel Cell Modelling > 8.1.3 Demonstration Scenario and Results",
          "anchor": "§8.1.3",
          "link": "https://example.eu/D5.9.pdf",
          "figures": [
            {
              "label": "Figure 31",
              "caption": "Figure 31 – Predicted and measured stack voltage",
              "images": ["/api/figures/412"],
              "licence": "CC BY 4.0",
              "licence_url": "https://creativecommons.org/licenses/by/4.0/"
            }
          ]
        }
      ]
    }
  ],
  "context": {
    "node_code": "DSO",
    "capability_codes": ["MONITORING_ANOMALY"]
  },
  "used_llm": true,
  "clarifying_question": null
}
```

`source` is `"service"` for curated catalogue entries and `"submission"` for
published community submissions. Submissions have `service_id: 0` and carry
their UUID in `submission_id`; services have `submission_id: null`.

`evidence` lists passages of project documents (READMEs, files they link
to, public deliverables) that the answer cites for this service, in agent
mode only; it is empty otherwise, and clients that ignore it lose nothing
else. Every field comes from the database, never from model text: the
document's title, the passage's heading path, its anchor (`§8.1.3`, a
deliverable's section number, to show next to the link; or `#inputs`, a
README heading, already part of `link`) and the document's source link.
Only passages a tool returned in this turn for that service are kept
([reasoning.md](reasoning.md#agent-mode-reasoning_modeagent)). `figures`
are figures of that passage the answer cites: label and caption as written
in the document, the image URLs (one caption may cover several images),
and the licence the document states for itself. A client that shows an
image credits it: document title and link (from the evidence item) and the
licence with its link; the demo UI does so under each figure.

`GET /api/figures/{id}` returns a figure image (`image/png` or
`image/jpeg`). It answers 404 unless the figure's document is approved and
its section is linked to a published service, the same rule as for the
passages around it, and only if the figure has a licence.

- `reply` — may use a small Markdown subset (paragraphs, `-` and `1.`
  lists, short `#` headings, `**bold**`, `*italic*`, `` `code` ``). Render it
  as Markdown with HTML escaped, or show it as text. Links in it are not
  meant to be followed: service links come from `recommendations`, which are
  database content; the demo UI shows a Markdown link as its text only.
- `recommendations` — at most 5, each a service that retrieval or an agent
  tool returned in this turn (structural grounding). In the pipeline the
  LLM writes `why` text in the language of the user's message and may
  remove results that don't address the need, never add any; in agent mode
  it selects among the services its tools returned. Anonymous users get the list with
  `why: null`. With hybrid search on, weak tail matches are dropped, and
  the list is empty when nothing passes the relevance gate (off-topic
  question) or the LLM finds none of the results fits.
- `score_breakdown` — the additive components of `score` (they sum to it, up to
  rounding): `text` full-text match, `node` and `capability` facet boosts,
  `dense` semantic similarity above the relevance gate (`null` when hybrid
  search is off). They explain *why* an item ranked where it did; `score` is
  not a calibrated confidence and isn't comparable across queries. `score`
  is 0 for a service no search ranked this turn (looked up by id, such as
  one the user focused on); the demo UI then shows no score. See
  [retrieval.md](retrieval.md#scoring-model-soft-facet-boosting).
- `clarifying_question` — set when the LLM found the message too vague to
  tell which services fit (e.g. "I need AI"). `reply` is then that question
  and `recommendations` is empty; otherwise `null`. The server keeps no
  message history, so a client should send the user's answer together with
  the message it clarifies (the demo UI joins them with a newline).
- `context` — the topic hints used for this turn (empty for anonymous users
  unless `ANONYMOUS_LLM=true`).
- `used_llm` — `false` on the anonymous list-only path, and on the LLM path
  when the LLM call failed or its reply was unusable (e.g. the `stub`
  provider): recommendations are still returned with templated `why` text
  and a fixed summary.
- Rate limited: `RATE_LIMIT_CHAT_PER_MINUTE` requests per caller (the
  authenticated subject, else the client IP); beyond that `429 Too Many
  Requests` with a `Retry-After` header. Profile writes and submission
  creation have their own per-user hourly limits.

### `GET /health`

Liveness check.

```json
{ "status": "ok" }
```

### `GET /`

Serves the thin chat UI (`templates/index.html`). Jinja2-rendered HTML.
No business logic — all recommendation and profiling happens via the API.

---

## No per-user state

The server keeps nothing between requests: no session, no cookie, no
conversation. Anonymous requests touch only the catalogue. For signed-in
users the topic hints are rebuilt on every turn from their stored profile
(`user_profile`, see [auth.md](auth.md)) plus what the LLM extracts from the
current message. Raw prompts and LLM replies are never stored (invariant 7).

Because nothing is kept, the app can run as several processes; only the rate
limits are per process.

---

## Per-turn context extraction (profiling)

In the pipeline, for signed-in users (and anonymous ones with
`ANONYMOUS_LLM=true`), each message goes through a lightweight LLM
extraction step that maps free text to controlled-vocabulary hints:

- **Fail-closed**: every code returned by the LLM is validated against the
  8 known node codes and 7 capability codes from the seeded vocabulary. An
  unknown or invented code is dropped and logged; it is never applied to the
  `UserContext`.
- **Prompt hygiene**: the known vocabulary is in the system message (fixed
  instructions). The user's text is in the user-role message as data
  (AGENTS.md invariant 4).
- **Degradation**: if extraction fails (LLM unavailable, malformed JSON),
  recommendation runs with the profile hints alone.

Extracted hints are merged onto the stored profile's hints:
- `node_code`: an extracted node overrides the profile's; null keeps it.
- `capability_codes`: union of the profile's and the extracted codes.

The known codes are the controlled vocabularies in
[data-model.md](data-model.md#controlled-vocabularies).

---

## Environment variables

Every setting, with its default and what it does, is in
[`.env.example`](../.env.example); the production values are in
[`.env.production.example`](../.env.production.example) and
[deployment.md](deployment.md#what-production-mode-changes).

---

## Replacing the UI

The thin UI at `GET /` is intentionally replaceable. Any client that:

1. POSTs `{"message": "..."}` to `/api/chat` with `Content-Type: application/json`
2. Sends a Keycloak bearer token when the user is signed in, to get explanations
3. Renders `recommendations` from the response

is a fully valid consumer of this API. No UI-specific logic lives in the
backend.
