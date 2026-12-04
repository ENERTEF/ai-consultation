# Architecture

One FastAPI app, one PostgreSQL database (with `pgvector`), a CPU
embedding service and an LLM reached through the provider abstraction.
Content is prepared offline by two command-line steps; the app never
fetches from the web at runtime. Dashed boxes are not built yet.

## Offline: from public sources to the database

```mermaid
flowchart LR
    sources[("enertef.eu service pages<br/>GitHub READMEs and the files they link to<br/>Zenodo, arXiv, CORDIS")]
    deliverables[("public deliverables<br/>(DOCX, copied in by hand)")]

    fetch["<b>1. fetch</b><br/>catalogue_fetch<br/>robots.txt, allow-list, one hop"]
    corpus[("corpus/ (git-ignored)<br/>sources.csv: path, source link,<br/>kind, services, found in")]

    subgraph load["<b>2. load</b> (catalogue_sync, ingest, document_ingest in order)"]
        direction LR
        prepare["prepare<br/>page → service record<br/>README, notebook, record → sections"]
        docx["DOCX → numbered sections,<br/>tables, captions"]
        chunk["chunk<br/>along headings"]
        embed_write["embed and write<br/>one transaction,<br/>one review diff"]
        prepare --> chunk --> embed_write
        docx --> chunk
    end

    embed["Embedding service<br/>embeddinggemma-2 (CPU)"]
    db[("PostgreSQL + pgvector<br/>services: published<br/>documents: unpublished")]
    review(["review the diff,<br/>then load --approve"])

    sources --> fetch --> corpus --> prepare
    deliverables --> corpus
    corpus --> docx
    embed_write <--> embed
    embed_write --> db --> review

    classDef planned stroke-dasharray: 5 5,fill:#f5f5f5,color:#666;
```

`load` runs the three modules in order; each can still run on its own
([ingestion.md](ingestion.md)). Production loads services from
`data/services.json` in the image at start-up; documents are loaded and
approved on the server with `load` against the checkout's corpus folder
([deployment.md](deployment.md#documents-and-agent-mode)).

## Online: one chat turn

```mermaid
flowchart LR
    user(["Browser<br/>guest or signed in"])
    keycloak(["Keycloak"])

    subgraph app["FastAPI app"]
        direction TB
        routes["/api/chat<br/>/api/profile · /api/submissions<br/>/api/moderation"]
        listonly["Guest list-only<br/>no LLM (unless ANONYMOUS_LLM)"]
        agent["<b>Agent (ReAct)</b><br/>one search with the message,<br/>more tools only when needed;<br/>code checks ids, fields from DB"]
        pipeline["Pipeline<br/>fallback when the agent fails;<br/>services, no evidence"]
        tools["Read-only tools<br/>search_catalogue · get_service<br/>get_readme · catalogue_overview"]
        searchdocs["search_documents · get_figures<br/>passages and figures under their services"]
        retrieve["retrieve()<br/>full-text + dense + facets,<br/>relevance gate, published only"]
        llm["LLM provider abstraction"]

        routes --> listonly --> retrieve
        routes --> agent --> tools --> retrieve
        agent -. "on failure" .-> pipeline --> retrieve
        agent --> searchdocs
        agent --> llm
        pipeline --> llm
    end

    db[("PostgreSQL + pgvector<br/>catalogue · submissions<br/>profiles · documents")]
    embed["Embedding service"]
    llmhost["llama.cpp server<br/>(self-hosted)"]

    user -- "HTTPS via reverse proxy" --> routes
    user -. "sign in" .-> keycloak
    routes -. "JWT, JWKS" .-> keycloak
    routes -- "profiles, submissions,<br/>moderation" --> db
    retrieve --> db
    retrieve --> embed
    searchdocs --> db
    llm --> llmhost

    classDef planned stroke-dasharray: 5 5,fill:#f5f5f5,color:#666;
```

Each turn starts with one catalogue search on the message as written;
the agent then decides whether it needs more: a service's details, its
README, the catalogue overview, document passages or figures. Cited passages
appear under the service cards ("From the documents"), with document,
section and link from the database, and any figure the answer cites
with its caption as written.

## Not yet done

- The corpus has not yet been loaded on a production server (the steps are
  in [deployment.md](deployment.md#documents-and-agent-mode)).
- D5.1's sections are not linked to services, so its passages are never
  returned; D5.3 is not yet public.
- PDF and HTML documents are skipped by the ingest.

## Boundaries

- **Grounding:** recommendation cards hold only services that retrieval or a
  tool returned in the current turn; titles, owners, nodes and links come
  from the database ([reasoning.md](reasoning.md)).
- **Published only:** retrieval reads published services, published
  submissions and the passages and figures of published documents.
  Submissions are published by a moderator; documents by the reviewed
  ingest ([submissions.md](submissions.md), [ingestion.md](ingestion.md)).
- **Provenance:** catalogue fields come from enertef.eu pages, README text
  from the linked repository at a pinned commit, document links from the
  manifest (`sources.csv`), never from a model.
- **Privacy:** guests are stateless; only signed-in users have a profile
  ([auth.md](auth.md)).
- **Swappable LLM:** reasoning code calls the provider abstraction, never a
  vendor SDK ([llm-provider.md](llm-provider.md)).
