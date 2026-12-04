# EnerTEF AI Consultation — Catalogue Ingestion

## Overview

Services are loaded into the database from a seed file, `data/services.json`.
The file is generated from the public enertef.eu service pages (see
[Catalogue sync](#catalogue-sync-from-saved-pages)) and is **not kept in git**:
the catalogue changes on the site, and the file can always be regenerated.
The application never fetches from enertef.eu at runtime; the loader reads
only the file, which keeps ingestion reproducible, auditable and offline.

Tests use a made-up catalogue, `tests/fixtures/services.json` (fictional
services 9001–9012), so the suite and CI run without the real one.

## Seed file format

`data/services.json` is a JSON array of service objects:

```json
[
  {
    "id": 96,
    "title": "Real-Time Power Management for TSO-DSO Operations",
    "owner": "ELGO/ELES",
    "node_code": "TSO",
    "description": "Full plain-text description ...",
    "source_url": "https://enertef.eu/service/details/96",
    "capability_codes": ["PREDICTIVE_PRESCRIPTIVE", "OPTIMIZATION_DECISION"]
  }
]
```

| Field | Required | Notes |
|---|---|---|
| `id` | yes | Positive integer, unique in the file. Mirrors the enertef.eu `/service/details/{id}` identifier. |
| `title` | yes | Short display title (non-empty). |
| `description` | yes | Full service description, plain text (non-empty). |
| `node_code` | yes | Must be one of the 8 seeded `tef_node.code` values. |
| `source_url` | yes | Exactly `https://enertef.eu/service/details/{id}` for the row's `id`: every entry points at the catalogue page it was transcribed from. |
| `owner` | no | Partner or organisation name (non-empty if present). |
| `capability_codes` | no | Array of seeded `capability.code` values, no duplicates (may be empty). |
| `business_need`, `repository_url` | no | Verbatim page fields (non-empty if present). |
| `kpis`, `data_provided` | no | Arrays of verbatim page items. |
| `readme`, `readme_url` | no | Together or not at all; `readme_url` must be a README in the `ENERTEF` GitHub organisation pinned to a commit. |

Any other field is an error, so a misspelt field name (`capabilty_codes`)
stops the load instead of being dropped silently.

### Valid controlled vocabulary values

`node_code` and `capability_codes` take the codes listed in
[data-model.md](data-model.md#controlled-vocabularies).

## Adding services

Regenerate `data/services.json` from the saved catalogue pages (below); a
service appears once it is published on enertef.eu. Check the added, removed
and changed ids the sync prints before ingesting. The loader validates all
entries on every run, so a broken file is caught before anything is
written.

## Catalogue sync from saved pages

Two steps, run by hand: `app.catalogue_fetch` saves the service pages from
enertef.eu, and the README of the GitHub repository each page links to, into
a corpus folder, and `app.catalogue_sync` turns the saved pages into
`data/services.json` without touching the network:

```
corpus/                             git-ignored (third-party content)
  sources.csv                       path,source_url,kind,services,found_in
  enertef.eu/service-183.html       the page saved from its source_url
  github.com/<owner>/<repo>/README.md   the README of a repository a page links to
  github.com/<owner>/<repo>/docs/eval.ipynb   a file in that repository the README links to
  zenodo.org/<record>/record.json   a Zenodo record a README links to, with its document files
  arxiv.org/<id>.xml                title, authors and abstract of an arXiv paper a README links to
  cordis.europa.eu/…, enertef.eu/pages/…   other pages a README links to
```

```csv
path,source_url,kind,services,found_in
enertef.eu/service-183.html,https://enertef.eu/service/details/183,service_page,,
github.com/<owner>/<repo>/README.md,https://github.com/<owner>/<repo>/blob/<commit>/README.md,readme,183,
zenodo.org/<record>/record.json,https://zenodo.org/records/<record>,zenodo_record,183,github.com/<owner>/<repo>/README.md
```

(Illustrative rows: `<…>` stands for real values the fetch fills in.)

A manifest from before `found_in` was added (four columns) is still read.

```bash
python -m app.catalogue_fetch corpus/         # 1. saves the pages and READMEs, writes sources.csv rows
python -m app.load corpus/                    # 2. services and documents into the database, prints the review diff
python -m app.load corpus/ --approve          #    after reviewing it: the app may use the documents
```

`app.load` runs three modules in order, which can still be run on their
own: `app.catalogue_sync` rewrites `data/services.json` from the saved
pages and prints the added, removed and changed ids; `app.ingest` loads
that file (services are published: enertef.eu is the source); and
`app.document_ingest` writes the documents unpublished (below). It stops
at the first failure. Check the service ids in the diff as well as the
documents: services are loaded, not held for review.

**Fetch.** The script walks the public listing (`/services-catalogue?page=0`,
`1`, … until a page lists no services), downloads each service page and
takes the service id from the page itself (`data-history-node-id`). It honours
robots.txt, waits one second between requests (`--delay`) and sends the
User-Agent `enertef-catalogue-sync/1.0`. Every page is downloaded before
anything is written: a failed request, a page without an id, a service listed
twice or an empty listing aborts the run and leaves the folder as it was, so
a network problem can never drop services. The `enertef.eu/` subfolder
belongs to the script: pages of services no longer listed are deleted and
their manifest rows removed; rows of other kinds are kept. The run prints the
ids that are new or gone since the last fetch.

**READMEs.** For each GitHub repository the pages link to (the Github Link
field) that is in the `ENERTEF` organisation, where the project partners keep
their service repositories, the script reads the default branch's current commit over the git
protocol (`info/refs`, as `git ls-remote` does; no API and no token) and
downloads the README at that commit from `raw.githubusercontent.com` into
`github.com/<owner>/<repo>/`. The manifest row (kind `readme`) pins
`source_url` to that commit, so the text matches the link even after the
README changes, and lists the services whose pages link the repository
(`7;9` when two share one). A repository that is gone, private, empty or
has no README is reported and its previously saved README deleted with its
row: it is gone for a reason, so no stale copy is kept. Any other failed
request aborts the run before anything is written. READMEs of repositories
no page links any more are deleted the same way. A link outside the
organisation is reported and not fetched.

**Links in READMEs.** The links in each saved README are followed one hop;
links in the files fetched this way are not followed, so no cycle can form.

| Link | Saved | Manifest kind |
|---|---|---|
| A file in the same repository (relative, or a `github.com/…/blob/…` or `raw.githubusercontent.com` link to it) | The file at the README's commit, whatever branch the link names; documents only (`.md`, `.rst`, `.txt`, `.pdf`, `.docx`, `.pptx`, `.html`, `.ipynb`), no code, data, images or directories | `repo_file` |
| A Zenodo record (`zenodo.org/records/<id>`, `doi.org/10.5281/zenodo.<id>`) | The record's metadata from the Zenodo API, and its document files | `zenodo_record`, `zenodo_file` |
| An arXiv paper (`/abs/`, `/pdf/`, any version) | Title, authors and abstract from the arXiv API, never the paper; 3 s between requests, as arXiv asks | `arxiv_abstract` |
| A CORDIS page or file | The page or file; robots.txt honoured | `cordis_page` |
| An enertef.eu page other than a service page | The page; robots.txt honoured | `web_page` |

A target several READMEs link to is saved once, with the services of all of
them and every README in `found_in`. CORDIS project pages and enertef.eu
pages describe the whole project, so their rows list no service. An
enertef.eu service page is already in the catalogue and is not fetched again.
The run report lists links to any other site ("linked, not fetched"), links
to other repositories, targets linked from three or more repositories
(probably boilerplate, for a person to judge) and targets that are gone
(401, 403, 404, 410), which are not saved. Files over 20 MB are skipped. Any
other failed request aborts the run before anything is written. The
`zenodo.org/`, `arxiv.org/`, `cordis.europa.eu/` and `enertef.eu/pages/`
folders belong to the script, like `github.com/`: they hold exactly what this
run saved. The catalogue sync ignores these rows; the document ingest reads
the formats it supports (below) and reports the others, such as PDF and
HTML pages, as skipped.

**Sync.** The pages are server-rendered (Drupal), so the parser reads the field markup
with the standard-library HTML parser; no browser and no LLM. Fields are
copied as the page shows them:

| Page field | services.json |
|---|---|
| Title | `title` |
| Description | `description` (paragraph breaks kept, other whitespace collapsed) |
| TEF (`TEF H2`) | `node_code` (`H2`) |
| End User | `owner` |
| Core Capabilities (labels) | `capability_codes`, through a fixed label → code table matching the vocabulary migration |
| Business Need | `business_need` (optional) |
| Key Performance Indicators (items) | `kpis` (optional list) |
| Data Provided (items) | `data_provided` (optional list) |
| Github Link (href) | `repository_url` (optional) |
| — | `id` and `source_url` from the manifest row (`/service/details/{id}`) |
| README (`readme` manifest row) | `readme` (the whole text, verbatim) and `readme_url` (pinned to the commit), on every service the row lists (optional) |

The README is the second authoritative source: written by the project
partner who provides the service, and accepted only from the `ENERTEF`
organisation (sync and ingest both reject any other `readme_url`). It is kept
apart from the page fields, never searched or used for ranking, and read
whole by the agent's `get_readme` tool to answer what the page doesn't say
(version, authors, methods, validation).

The run is fail-closed and lists every problem at once; nothing is written if
any check fails:

- a file in the folder with no manifest row, or a row whose file is missing;
- a `source_url` that is not `https://enertef.eu/service/details/{id}`, or a
  page whose own service id (`data-history-node-id`) is missing or differs;
- a missing or repeated single-value field (title, description, TEF);
- a node or capability label the table doesn't know (a new label on the site
  needs a code change, never a guess);
- any rule the loader itself checks (see the field table above).

Rows of other kinds (deliverables, other documents) are skipped; they are
for a later document ingest. Services whose pages are no longer in the
manifest drop out of the file, and the loader then unpublishes them. The
output keeps the file's layout (two-space indent, capability codes on one
line, sorted by id descending) so the diff shows only real changes.

## Running the loader

Ensure `DATABASE_URL` is set, then:

```bash
python -m app.ingest                      # loads data/services.json
python -m app.ingest path/to/other.json   # loads an alternative file
```

Output on success:
```
Ingested 64 service(s), 119 capability link(s), 64 embedding(s); unpublished 0 removed service(s).
```

When services were removed from the file, their ids are listed (example):
```
Ingested 63 service(s), 117 capability link(s), 63 embedding(s); unpublished 1 removed service(s): [183].
```

Migrations must be applied before running the loader:
```bash
DATABASE_URL=postgresql://... alembic upgrade head
python -m app.ingest
```

## Fail-closed guarantee

Before writing a single row the loader:

1. Reads all rows from the file into memory.
2. Fetches the full set of valid `tef_node.code` and `capability.code` values
   from the database.
3. Validates every row: the field rules in the table above (required and
   unknown fields, types, non-empty text, the `source_url` pattern, duplicate
   ids and capability codes) and the codes against those sets. All errors are
   collected and reported together.
4. **If any row fails, the entire load is aborted with a descriptive error and
   nothing is written to the database.**

Partial loads are not possible. This prevents the catalogue from ending up in an
inconsistent state due to a typo or a vocabulary drift (the same class of bug
that once hit the seed data).

## Idempotency

The loader uses `INSERT … ON CONFLICT (id) DO UPDATE` for `service` rows and
replaces `service_capability` rows per service atomically. Running the loader
multiple times is safe and gives the same services, links and published
state; `updated_at` and the embeddings are rewritten on every run.

## Removing services

The seed file is the source of truth for what is published. A service whose id
is no longer in the file is set to `is_published = FALSE` in the same
transaction — kept for audit, never returned by retrieval. If the id comes back
in a later version of the file, it is published again. An empty seed file is
rejected, because it would unpublish the whole catalogue.

## Embeddings

When `EMBEDDING_BASE_URL` is set, the loader embeds every service ("title +
description") through the embedding service and stores the vector in
`service.embedding`, re-embedding all services on every run (~3 s for 64 on
CPU). If the embedding service fails, the load still completes, with
embeddings cleared to NULL and a warning: retrieval then needs a full-text
match for those services rather than using stale vectors. Embedding goes to
the project's own embedding service only; no catalogue content leaves the
deployment.

## Document ingest

Project documents (READMEs, the files they link to, public deliverables) are
loaded from the same corpus folder as evidence for services; the agent
searches them for passages and figures
([retrieval.md](retrieval.md#passages-from-project-documents)).

```bash
python -m app.document_ingest corpus/            # write new and changed documents, unpublished
python -m app.document_ingest corpus/ --approve  # after reviewing the printed diff: the app may use them
```

`python -m app.load corpus/` runs this after the services, with the same
diff and `--approve`.

- **Source:** every `sources.csv` row except service pages. A file without a
  row is never read. Each becomes a `document` keyed by its path, split into
  `document_chunk` rows along its headings (at most 2,000 characters each,
  heading path and GitHub anchor kept), with its `source_url`, the commit or
  record revision it was read at, and a content hash.
- **Text is stored as extracted,** never rewritten by a model. Formats today:
  Markdown and plain text, Jupyter notebooks (Markdown cells and text
  outputs; no code, no images), Zenodo records (title and description) and
  arXiv abstracts, and DOCX deliverables (below). PDF and HTML are
  reported as skipped.
- **DOCX deliverables** are read as the zipped XML they are, with the
  standard library (`app/docx_reader.py`): one chunk per numbered section
  (split when long), its heading path ("3 TEF RES > 3.1 Anomaly Detection >
  3.1.2 Service Description and Architecture") and its number as the
  anchor ("§3.1.2"), which the DOCX and the published PDF share. Headings
  come from Word's `heading N` styles and the template's `EnerTEF Heading
  N`; the numbers are counted the way Word numbers them and checked
  against the document's table of contents, and a document whose numbers
  disagree (a table of contents not refreshed) fails instead of being
  cited wrongly. Of the unnumbered front matter only the executive summary
  is kept (not the document history or consortium list). Tables become
  one line per row, cells separated by ` | `; captions stay in their
  section; a hyperlink keeps its text and adds its target. The title is
  the title page's "D5.2 – …" line.
- **Figures** of DOCX deliverables: a caption paragraph ("Figure 12 – …")
  and the images directly above or below it, on the one side that has
  them (deliverables use both, even in one document; a caption with images
  on both sides waits until its neighbour has claimed one side, and two
  captions competing for the same images get neither). Each image becomes
  a `document_figure` row with the caption as written and its section.
  Uncaptioned images (logos) and formats a browser can't show (EMF, Word
  charts) are left out. A figure carries the licence its document states
  in its copyright message ("CC BY 4.0" and the licence link, read from
  the text, never assumed); a document without one has no figures. The
  reader accepts any licence named "CC BY…" (CC BY-SA, CC BY-NC as well)
  and shows it as written, so the reviewer checks that it is the right one. A
  figure is approved with its document; a
  document whose stored image count (with a licence) differs from what the reader finds now
  counts as changed and goes back to review.
- **Service links come from the manifest:** a README's services are the
  pages that link its repository (origin `service_page`); a file reached
  through a README inherits that README's services (`readme_link`) and gets
  a `document_found_in` edge to it; any other row is written by a person
  (`manifest`). No model takes part. A link names the whole document
  (`84`) or one section of it (`84#§3.1`, which also covers §3.1.1,
  §3.1.2 …; `84#inputs` for a Markdown heading), so a deliverable that
  reports several services links each to its own section, and each chunk
  is embedded with the titles of the services its section is linked to. A
  link to a section the document does not have fails the row.
- **Unpublished until reviewed:** a run writes new and changed documents
  unpublished and prints the review diff: new, changed, unchanged, removed,
  skipped and failed files, and a warning for documents that contain e-mail
  addresses (personal data in a public document is still worth a look).
  Two things no code checks are the reviewer's: that every file is public
  (dissemination level PU; the database records `PU` but nothing in the
  run detects it), and that the figures' licence is the one stated.
  `--approve` then publishes (in the database, for the app) the documents still listed whose file and
  manifest row (source link, services, found-in) are the ones the run
  wrote; a document whose file or row changed since the run stays
  unpublished until the next run is reviewed. A changed
  file or changed links make a published document unpublished again; a row
  removed from the manifest unpublishes its document.
- **Failures** (a missing file, an unknown service id, a non-https
  `source_url`) leave that file out and are listed; the other files are
  still written. A file with nothing beyond a heading is skipped.
- **Embeddings:** each chunk is embedded with its document title, heading
  path and service titles in front, for embedding only (the stored text is
  the chunk as extracted). If the embedding service fails, chunks are written
  without embeddings and a warning is logged.
- **Unchanged files** (same content, `source_url` and links) are not
  rewritten, so their published state stays.

Run it where the corpus folder and the database are reachable, e.g. in the
app image on the compose network with the folder mounted. A full corpus of
some 70 documents takes a few minutes on CPU, mostly for embeddings.

## Out of scope by design

Runtime fetching of content from enertef.eu (or any external URL) is explicitly
excluded. Ingestion's only HTTP call is to the embedding service, and no
scheduled job or startup hook fetches data from the live site. Fetching is a
separate command a person runs; catalogue sync reads only pages already saved
in the corpus folder. The seed file is the only
source the loader reads; updating it is a deliberate, reviewed, human action.
