# AGENTS.md — EnerTEF AI Consultation

This file is the project constitution. Read it fully before any task. It is
operational law, not a suggestion. If a work order conflicts with this file,
stop and report the conflict rather than guessing.

---

## Discovery summary

- **Domain problem:** New and prospective users of the EnerTEF ecosystem (SMEs,
  startups, data providers, energy stakeholders such as TSO/DSO, communities)
  need help finding the right AI services, understanding what exists, and — for
  builders — deciding what they could develop. This implements GA Task 7.4
  (AI-driven recommendation engine for SME/startup service-development consultation).
- **Product shape:** A chat-driven recommendation engine over the EnerTEF
  services catalogue, with project documents (READMEs, the files they link
  to, public deliverables) as evidence and user-submitted ideas behind
  moderation. The
  "intelligence" is an LLM reasoning over a deterministic retrieval spine — NOT
  a trained collaborative-filtering recommender (the corpus is small and has no
  usage history; a trained model would cold-start poorly and be unexplainable).
- **Chosen architecture:** FastAPI backend; PostgreSQL (with `pgvector`) as
  the single datastore; hybrid retrieval (full-text, dense embeddings, facet
  boosts) behind one interface; two reasoning modes over it (`pipeline`,
  `agent`); an LLM provider abstraction with a self-hosted model (llama.cpp)
  behind it; Keycloak for IAM; thin chat frontend; a
  moderation quarantine for submissions and a reviewed ingest for documents.
- **Alternatives rejected:** trained ML recommender (cold-start, opaque);
  Elasticsearch/separate search engine (PostgreSQL full-text search and
  `pgvector` suffice for a few hundred services and documents);
  direct vendor SDK calls (would break LLM swappability); LLM-built knowledge
  graphs (GraphRAG: model-made links and summaries would be stored as if
  they were sources); a separate vector database such as Qdrant (the
  publish and moderation state would have to be kept in step across two
  stores; `pgvector` suffices for a few thousand chunks).
- **First release scope:** the shared retrieval+reasoning spine, plus a thin but
  genuine service-recommendation chat (mode A) on top of it, with project
  documents (READMEs, the files they link to, public deliverables) as cited
  evidence under services.
- **Explicit non-goals for release 1:** see "Forbidden actions" below.

## Mission

Build a recommendation engine that is **explainable, constrained, and honest**.
Because EnerTEF exists to promote *trustworthy* AI in the energy sector and aligns
with the EU AI Act, a recommendation that cannot be explained in the catalogue's
own terms (node, capability, owner) is a defect, not a feature. The core promise
that must never be broken: **recommendations are grounded in real catalogue
content and are explainable; the system never invents services or capabilities
that do not exist in the corpus.**

## Architecture

- **Backend:** Python + FastAPI (async). Automatic OpenAPI docs kept current.
- **Datastore:** PostgreSQL only. Full-text search via native `tsvector`; dense
  embeddings stored as `vector(768)` with `pgvector` and an HNSW index, for
  services, published submissions and published document chunks.
- **Retrieval:** a single internal interface
  `retrieve(query, filters, limit) -> candidates`.
  Project documents (READMEs, files they link to, public deliverables) are
  evidence attached to services, never results of their own: where passages
  are searched, they are returned under the services they are linked to,
  each with a link to its source. The agent searches them with its
  document tools (passages, and figures of documents under a CC BY licence).
  Current implementation = hybrid search: full-text ranking + dense
  similarity (embeddinggemma-2 on a CPU llama.cpp service) + facet boosts, with
  a relevance gate. This interface is sacred: future vector/RAG
  implementations must satisfy it unchanged.
- **Reasoning:** the LLM profiles the user conversationally and explains matches.
  It reasons OVER retrieved candidates; it does not select services from its own
  parametric memory. Two modes (`REASONING_MODE`): `pipeline`, where code
  selects the set and the LLM explains and may only remove; and `agent`, where
  the LLM searches the catalogue with read-only tools and selects among the
  services those tools returned, and code verifies (drops any other id, takes
  titles and owners from the database). The agent falls back to the pipeline
  when the model gives no usable answer (invalid JSON, an unknown tool, the
  step limit; bad tool input goes back to the model as a tool result); a
  failure of retrieval or the database itself is reported, not hidden
  behind a fallback that would fail the same way.
  Document evidence (passage search, citations, figures) is built for agent
  mode, which searches passages only when a question needs them; the
  pipeline, as its fallback, returns services without evidence.
- **LLM access:** always through the provider abstraction module. No FastAPI route
  or reasoning function may import a vendor SDK directly.
- **IAM:** Keycloak. The backend validates Keycloak-issued JWTs. The backend never
  stores passwords or credentials.
- **Data model:** `docs/data-model.md` is authoritative for the schema as
  implemented; update it with every migration. Additive or reversible
  schema changes are explained in the commit. Propose in `internal/` first
  (e.g. `internal/proposal-documents.md`) only destructive changes, changes
  to who can see data or what is retained, or changes that need a
  coordinated rollout.

## Non-negotiable invariants

1. **Grounding.** Recommendations and explanations must be derived from retrieved
   catalogue/corpus content. The LLM must not present a service, capability, owner,
   or node that is not in the retrieved candidates. If retrieval returns nothing,
   the honest answer is "no matching service found," not an invented one.
   What code guarantees: recommendation cards hold only services that
   retrieval or a tool returned in this turn, and every fact shown as a
   field (title, owner, node, link, citation) is rendered from the
   database, never from model text. The model's prose (summary, answer,
   explanations) is instructed to stay within the candidates but is not
   verified; do not describe it as checked.
2. **Catalogue data provenance.** Catalogue/seed content (service titles, owners,
   descriptions, node and capability assignments) MUST be transcribed from an
   authoritative source — the enertef.eu detail page for that service id, or an
   official NTUA export — and MUST NOT be authored, paraphrased, or reconstructed
   from a model's memory. Every seed entry must carry a `source_url` that resolves
   to its real catalogue page. If authoritative content for an entry is not
   available, omit the entry rather than inventing it. Plausible-but-fabricated
   catalogue data is a grounding violation, not a placeholder: it poisons the
   corpus and every recommendation built on it. The execution agent must never
   fill catalogue fields from memory; when content is missing, it stops and asks
   the human to supply the verbatim source text. A second authoritative source
   is the README of the GitHub repository a service's enertef.eu page links
   to, when that repository is in the `ENERTEF` organisation (written by the
   project partner who provides the service): stored verbatim with a
   `readme_url` pinned to the commit it was read at, kept separate from the
   catalogue fields, and attributed to the README wherever it is used.
   Project documents follow the same rule. Their text is stored as extracted
   from the file, never summarised or rewritten by a model; each document has
   a resolving `source_url` (pinned to a commit or record where the source
   has one) and enters only through the corpus manifest. A document's link
   to a service comes from the service page, the manifest or the README that
   links it, never from a model; suggested links are a worklist for a person.
   Figures are stored as extracted, and shown only when the document states
   a CC BY licence, with the credit line that licence requires.
3. **Moderation quarantine.** User submissions enter `PENDING_REVIEW` and are NEVER
   visible to retrieval until a human action moves them to `PUBLISHED`. Retrieval
   reads only `PUBLISHED` content. This contains spam AND prompt injection via
   submitted text. No code path may bypass it. Documents enter unpublished;
   only the reviewed ingest publishes them, and retrieval reads only
   published documents and their chunks.
4. **Untrusted content is data, not instructions.** Catalogue descriptions,
   READMEs, document passages, submissions, tool results and the chat
   history a client sends are untrusted. They go into user-role messages as
   clearly delimited reference data, never into the system prompt; the
   agent's tools are read-only and allow-listed; service ids in the model's
   output are checked against the tool results, and the links shown with
   them come from the database. Service ids a client selects (focus) only
   narrow the agent's tools and are looked up among published services.
   Delimiters reduce prompt injection but do not prevent it: the guarantee
   rests on read-only tools and checked output, not on the model obeying.
5. **Privacy boundary.** Personal data (profiles) exists only for authenticated
   users, keyed by Keycloak subject. Guests are stateless: no profile, no stored
   conversation. Guest chat content is not persisted.
6. **Provider swappability.** The LLM provider is reachable only through the
   abstraction. Adding/swapping a provider (including a local model) must require
   no change to reasoning or routing code.
7. **No data retention beyond design.** Do not store raw prompts or full LLM
   response bodies. Do not log credentials or tokens. Logs carry event
   names, counts and fixed error messages, never user messages, prompts or
   model output.

## Forbidden actions

- Do not author, paraphrase, or reconstruct catalogue/seed content from memory.
  Catalogue data is transcribed from enertef.eu or an official export, with a
  resolving `source_url`. When source content is missing, stop and ask the human.
- Do not call any LLM vendor SDK outside the provider abstraction module.
- Do not let retrieval read non-`PUBLISHED` submissions.
- Do not store guest conversations or guest personal data.
- Do not commit real provider API keys, Keycloak secrets, or any credential.
- Do not put internal hostnames, organisation-specific settings or other
  internal information in tracked files: the repository will be public. Use
  generic defaults and `example.eu` placeholders; real values go in git-ignored
  `docker-compose.override.yml`, `.env` or `.env.production`.
- Do not cite this repository's commit SHAs or merge-request numbers in
  tracked files: the public repository is a squashed release, so they would
  not resolve; rationale belongs in the docs. Upstream commit ids, record
  revisions and content hashes used as provenance are fine.
- Do not let a model decide which service a document belongs to, or store
  model-written text as document content (no LLM summaries, no
  LLM-extracted entity graph).
- Do not ingest a file that has no `sources.csv` row, or one that is not
  public (`PU`). Code enforces the row; whether a file is public is checked
  by the person who adds the row and approves the run.
- Do not add a heavy frontend framework or turn this into a large SPA project
  without an explicit work order saying so.
- Do not report skipped or unrun tests as passing.
- Do not widen scope beyond the current work order to "be helpful." Finish
  the requested outcome, including the wiring and compatibility work it
  needs; leave unrelated refactors and features out; ask the maintainer
  before changing a product boundary, expanding what a release delivers,
  or making a decision that cannot be undone.

## Workflow

- Verify actual repo state; do not trust a stale handoff over the live
  repository.
- Every change goes through a pull request against `main`: one branch per
  task, in reviewable commits, holding only files related to the task.
  Merging is a human decision.
- Do not commit, push or merge to `main` directly.
- **No tool attribution in repository artifacts.** Do not add "Generated with
  Claude Code", "Co-Authored-By: Claude", 🤖 markers, or any similar
  AI-attribution lines to commit messages, PR titles, PR descriptions, code
  comments, or docs. Commits and PRs should read as ordinary project work.
  The repository's audit trail is its diffs, tests, and reviews — not tool
  branding.

## Testing

- **Unit tests** for the retrieval layer are mandatory and must run without an
  LLM (retrieval is deterministic — this is why it is a separate layer).
- **Grounding tests:** prove the reasoning layer cannot put a service absent
  from the retrieved candidate set into a recommendation card, and that card
  fields come from the database (use a fake/stub provider).
- **Quarantine tests:** prove non-`PUBLISHED` submissions never appear in
  retrieval results.
- **Auth tests:** prove guest requests cannot read or write profiles; prove
  profile access requires a valid Keycloak subject.
- **Document tests:** prove unpublished documents and their chunks never
  appear in retrieval or agent tool results; prove a citation's link comes
  from the database, not from LLM text; prove a file without a manifest row
  is not ingested.
- **When:** features come first. Keep the existing suite passing; add a
  focused test when a change touches one of the boundaries above, and other
  tests or evaluation runs when the maintainer asks. Before a release: the
  full suite, plus a manual check of one guest flow from a question to a
  published passage, its source link and a figure.
- Report test results honestly: passed / failed / skipped / not run / blocked.
  Never write "all tests passed" unless the named suite literally passed.

## Documentation

- `docs/` holds neutral reference documentation only and never links into
  `internal/`. Roadmap, KPIs, remediation backlog, test strategy, work
  orders and design proposals live in `internal/`, which is git-ignored:
  kept locally, never committed or published.
- Schema changes: see Architecture → Data model.
- Keep `docs/architecture.md` and the security notes (`docs/auth.md`, the
  security sections of `docs/reasoning.md` and `docs/llm-provider.md`)
  current as features land.
- Do not claim production readiness. Release language must match evidence
  (prototype / RC-beta / etc.), never aspirational.

## LLM provider notes

One real provider is wired behind the abstraction: llama.cpp (self-hosted),
so prompts stay on infrastructure the project operates. A hosted API (an
EU-hosted one was planned) may be added later with a work order, after
confirming its data residency and models at that time. Keep each provider's
quirks inside its own module, never in shared code.

## Final report format (every task)

- Branch and commit SHA(s).
- Summary of what was implemented.
- Which invariants the change touches, and how it preserves them.
- Tests run, with exact pass/fail/skip results.
- Any local tools/dependencies installed (inside the execution VM).
- Docs changed.
- Risks, skipped tests, and follow-up recommended.
