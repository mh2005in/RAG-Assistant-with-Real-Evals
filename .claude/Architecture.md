# Architecture

How the RAG Assistant is put together, and why. [README.md](../README.md) is the
user-facing description of what the system does; this file is the internal view —
boundaries, contracts, data flow, and the decisions behind them.

**Scope:** what exists today. Anything not yet built is marked *(planned)* and
carries its requirement ID from [Requirements.md](Requirements.md).

---

## 1. Shape of the system

Four processes, one command, no external accounts. Everything — including both
models — runs locally.

```mermaid
flowchart TB
    B["Browser"] -->|"same origin :4200"| FE
    subgraph stack["Docker Compose network"]
      FE["frontend (rag-frontend)<br/>nginx + Angular SPA"] -->|"/process /evaluate<br/>/retrieve /answer"| APP
      APP["app (rag-app)<br/>FastAPI + Uvicorn"] --> DB[("db (rag-postgres)<br/>Postgres 17 + pgvector")]
      APP --> OL["ollama (rag-ollama)<br/>embed + generate"]
      PULL["ollama-pull<br/>(one-shot)"] -.->|"pulls models, exits 0"| OL
    end
```

| Service | Container | Role | Health |
| --- | --- | --- | --- |
| `frontend` | `rag-frontend` | Serves the compiled SPA; reverse-proxies the four API paths to `app:8000` | nginx serves `/` |
| `app` | `rag-app` | The whole RAG pipeline behind four endpoints | `GET /openapi.json` |
| `db` | `rag-postgres` | Document and chunk storage, vector search | `pg_isready` |
| `ollama` | `rag-ollama` | Embeddings **and** generation — the only service doing tensor maths | `ollama list` |
| `ollama-pull` | — | Pulls both models once, then exits | exit 0 |

**Two rules hold this together.** Services address each other by *compose service
name* on the internal network — never `localhost`, never a hardcoded URL. And the
browser only ever talks to one origin, because nginx proxies the API paths; that
is why there is no CORS configuration anywhere in the codebase.

## 2. Pipeline stages

The domain is a pipeline, and the code is organised by stage. Each stage sits
behind a narrow interface so an implementation can be swapped without touching
its neighbours — which is what makes strategies comparable in evals.

| Stage | Interface | Implementations | Location |
| --- | --- | --- | --- |
| Extraction | `Extractor` | `pdf` (PyMuPDF, real pages), `docx` (python-docx), `html` (BeautifulSoup), `text` — one per ingestible `DocType` | `services/extraction/` |
| Chunking | `Chunker` | `fixed`, `semantic`, `structural` | `services/chunking/` |
| Embedding | `Embedder` | Ollama `nomic-embed-text` (768-dim) | `services/embedding/` |
| Storage | `PostgresStorage` | Postgres + pgvector | `services/storage/` |
| Retrieval | — (a service class) | pgvector cosine + role filter | `services/retrieval.py` |
| Generation | `LLMClient` | Ollama (`gemma2:2b` by default), plus the answer-faithfulness metric | `services/generation/` |
| Evaluation | — (a service class) | Labelled retrieval eval over Q&A | `services/evaluation.py` |

**Service layout follows one rule from [CLAUDE.md](../CLAUDE.md): one service class
per endpoint, not a module per step.** Everything `/process` does — detect,
extract, exclude pages, chunk every way, embed, store — is a method on
`FileProcessing`, most of them private. The class's public surface is `process()`.

Extraction is the one step that reaches outside that class, for the same reason
chunking does: it is a *set of swappable strategies*, one per format, and an eval
has to be able to run them against each other. Deciding **which** type a file is
stays on `FileProcessing` (`_detect_doc_type`); **reading** that type lives behind
`Extractor` in `services/extraction/`. A format is added there and nothing
downstream changes.

A stage only becomes its own module when it has several interchangeable
implementations to hold (chunking, embedding, generation), because that is what an
interface is *for*.

### The three chunking strategies

They exist to be compared, and they fail in different places on purpose:

- **fixed** — windows of N words, ignoring every boundary. The structure-blind
  baseline the others have to beat. Cheap and deterministic.
- **semantic** — embeds each sentence and breaks where consecutive sentences drift
  apart in meaning. Finds topic shifts nothing marks up; costs one embedding per
  sentence at ingest.
- **structural** — breaks on the markers the document already carries, matched by
  regex over line starts. Needs no embeddings at all. Sections are bounded either
  side: a too-short one merges forward, an over-long one splits at paragraph, then
  sentence, then word boundaries. A document with no markers falls back to
  paragraphs.

## 3. Request flows

### `POST /process` — ingest, without judgement

```mermaid
sequenceDiagram
    participant C as Client
    participant A as FastAPI
    participant F as FileProcessing
    participant O as Ollama
    participant P as Postgres
    C->>A: document + name + access_role (+ chunk_size, exclude_pages, structural)
    A->>F: process(...)
    F->>F: detect type, extract pages (per-format Extractor), apply page exclusions
    loop every strategy, one chunk at a time
      F->>F: next chunk
      F->>O: embed it
      opt first chunk of the document
        F->>P: get or create document row, delete its old chunks
      end
      F->>P: insert it
    end
    opt no strategy found any text
      F->>P: delete the document's old chunks, creating no row
    end
    F-->>C: strategies + chunk counts
```

The design decision worth naming: **`/process` scores nothing.** The caller does
not pick a strategy and no strategy is dropped. Every strategy's chunks are stored
against one `documents` row, numbered from 0 *per strategy*. Ingest needs no
questions, and scoring becomes a separate stage that runs once there are some.

### `POST /evaluate` — score, then prune

```mermaid
sequenceDiagram
    participant C as Client
    participant E as Evaluation
    participant O as Ollama
    participant P as Postgres
    C->>E: document_id + access_role + top_k + qa_pairs
    E->>P: read the document's chunks, by strategy
    E->>O: embed every question and expected answer
    loop each stored strategy
      E->>O: embed its chunks
      loop each question
        E->>P: top-k similarity search (this doc, this strategy)
        E->>E: best cosine match, plus the rank-aware metrics
      end
    end
    E->>E: aggregate per strategy with pandas
    E->>P: delete every losing strategy's chunks
    E-->>C: ranked evaluations, winner marked selected
```

`answer_similarity` — the mean across questions of each question's best match — is
the ranking metric. `hit_rate` is the fraction of questions matched above a
threshold, reported but not used to rank.

**Evaluation is one-way.** Deleting the losers means a second `/evaluate` has only
the winner left to score, so comparing every strategy again means processing the
document again (D4).

**Why embedding similarity and not an LLM judge?** The Q&A pairs are authored
ahead of time, outside the system. So the eval itself makes no LLM calls: it
scores with the same local embedding model used everywhere else. The pipeline
stays fully open-source and free of per-call cost, and `/evaluate` stays a cheap,
deterministic, repeatable scorer. The LLM-judge alternative is scoped as an
*offline* eval, never an endpoint — see `REQ-EVL-05`.

### `POST /retrieve` and `POST /answer`

`/retrieve` embeds the query and runs a pgvector cosine search filtered by
`access_role` (and optionally by strategy). `/answer` does the same, then builds a
prompt grounding the model in those chunks — the *augment* step — and returns the
generated answer with its sources. `/answer` is the only endpoint that calls the
generation model.

Whether the answer is actually *grounded* in those sources is not taken on trust.
`services/generation/faithfulness.py` scores an answer's sentence-level claims
against its context sentences, and `evals/answer_faithfulness_eval.py` runs it
offline over three conditions — the real context, a distractor context, and no
context — so the measure is shown to separate grounded answers from ungrounded
ones rather than just producing a number (`REQ-EVL-06`). The metric is a library,
not a request-path step: `/answer` never scores itself.

## 4. Data model

Two tables. The interesting design is in the constraints.

```mermaid
erDiagram
    documents ||--o{ chunks : "cascade delete"
    documents {
        bigint id PK
        text name
        text access_role
        timestamptz created_at
    }
    chunks {
        bigint id PK
        bigint document_id FK
        text chunking_strategy
        int chunk_index
        int page_number
        text text
        vector_768 embedding
    }
```

- `UNIQUE (name, access_role)` on `documents` — **re-processing replaces, it never
  duplicates.** One row per document, because the chunks already record which
  strategy produced them; nothing needs a second row. A run that yields no text
  still clears the old chunks and keeps the row, so the document's id is stable.
- `UNIQUE (document_id, chunking_strategy, chunk_index)` on `chunks` — chunks are
  numbered per strategy, which is what lets several strategies live under one
  document at once and get deleted in bulk by strategy.
- `vector(768)` matches `nomic-embed-text`. pgvector columns are fixed-dimension,
  so **the column is coupled to the model** — a different-dimension model needs a
  schema change today (`REQ-EMB-02`).
- HNSW index with `vector_cosine_ops` — cosine is the metric retrieval ranks by,
  and the index has to match. **Measured caveat:** at the corpus sizes tested the
  planner does not actually use it (see D15), so search is exact rather than
  approximate today.

**Access roles are a column, filtered on in the application layer.** Every read
filters on `access_role`, but the caller supplies the role and nothing verifies it:
the filter separates documents, it does not protect them. That is acceptable only
because the stack listens on loopback (D17). It's deliberately simple; when
a document needs several roles the column becomes a `document_roles` join table
(`REQ-SEC-02`), and the schema already says so.

## 5. Contracts

All structured input and output crosses module boundaries as Pydantic models, not
raw dicts, and they live in dedicated folders — `backend/dtos/requests/` and
`backend/dtos/responses/` — never inline in a route.

Route handlers are thin. Each one validates, delegates to exactly one service, and
returns. Two dependencies are injected per request:

- `get_storage()` — one connection per request, closed after. Simple and
  thread-safe.
- `get_llm()` — the Ollama client built from environment.

Both exist so tests can override them with fakes, which is why the default test run
needs no database and no network.

One nuance in `/process`: two of its fields (`exclude_pages` and `structural`)
arrive as JSON strings inside a multipart form, so they are validated by hand and
their errors re-raised as a 422 whose `loc` names the offending field. Otherwise a
bad regex would surface as an unattributed "Input should be an object". A file that
cannot be read as its detected type gets the same treatment: the extractor raises
`UnreadableDocumentError`, and the route turns it into a 422 on `file`.

**Slow work stays off the event loop.** The services are synchronous and wait on
Ollama and Postgres, sometimes for minutes. `/retrieve` and `/answer` are plain
`def` routes, which FastAPI runs in its thread pool. `/process` and `/evaluate` hand
off to the same pool while holding a lock, because each changes a document's chunks
and must not interleave with another run (D18).

## 6. Frontend

An Angular 20 SPA of standalone components, two routes:

- `core/` — the API client, DTO types mirroring the backend responses, and a
  session service holding the access role that every request carries.
- `user/` — the **Ask** tab: question in, answer with cited sources or the raw
  ranked chunks out.
- `admin/` — the **Admin** tab: upload and process a document (PDF, DOCX, HTML or
  plain text), then evaluate the stored
  strategies against Q&A pairs. The upload pre-fills the document id for the
  evaluate form, because that is the actual workflow.

In the stack, nginx serves the built bundle and proxies the API paths. In
development, the Angular dev server proxies the same four paths. Same-origin in
both, so the deployed and the development topology don't diverge.

## 7. Decision record

Short entries, kept because the reasoning matters more than the choice.

| # | Decision | Why | Cost accepted |
| --- | --- | --- | --- |
| D1 | Everything local (Ollama for both models, Postgres for vectors) | No API keys, no per-call cost, runs on a laptop | A small local model is a weaker generator and a weaker judge |
| D2 | Chunk every strategy at ingest; score in a separate endpoint | Ingest needs no questions, and scoring can wait until there are some | Storage holds several strategies until `/evaluate` prunes |
| D3 | Rank strategies by embedding similarity, not an LLM judge | Deterministic, free, repeatable; Q&A pairs are authored externally anyway | Can't see answer *quality* — only retrieval quality |
| D4 | `/evaluate` deletes the losing strategies | The document ends in one clean state; retrieval isn't polluted by dead chunks | Re-comparing means re-processing the document |
| D5 | One service class per endpoint | Keeps the call graph obvious; avoids a module-per-step maze | A large service class, mitigated by private methods |
| D6 | Single `access_role` column | Simplest thing that enforces the requirement | Needs a join table for multi-role documents |
| D7 | Frontend proxies the API (single origin) | No CORS configuration to get wrong, in any environment | The frontend container must know the API paths |
| D8 | pgvector over a dedicated vector database | One datastore, one backup story, SQL joins to document metadata | Fixed-dimension column; HNSW tuning is manual |
| D9 | Rank-aware metrics are reported, not used to select the winner | Adding them alongside `answer_similarity` measures the ranking without silently changing which strategy `/evaluate` keeps; the two changes stay separable and reviewable | The eval shows the kept strategy is sometimes *not* the best-ranked one, so the selection rule is now a known open question rather than an answered one |
| D10 | Measure answer faithfulness with embedding similarity, not an LLM judge | Same reasoning as D3, applied to generation: deterministic, free, offline, and unblocked by the judge-model decision `REQ-EVL-05` is still waiting on | Similarity is not entailment — a claim that contradicts the context while resembling it scores as supported, and an honest "I don't know" scores as unfaithful |
| D11 | Score claims against context **sentences**, not whole chunks | A chunk embedding is dominated by its overall topic, so chunk-level matching passed invented on-topic claims; the first version of the metric could not separate grounded from ungrounded answers at all | One embedding per context sentence instead of per chunk, and a sentence→chunk map to keep citations scorable |
| D12 | The storage eval runs against a live pgvector, breaking the DB-free pattern every other eval follows | An approximate index is the one thing a stand-in cannot imitate: an in-memory ranker is exact by construction, so it would report the index as perfect no matter how it behaved | One eval needs the compose stack up, and it loads (then deletes) thousands of rows to reach a size where the index is worth having |
| D13 | Embed bare text, not `nomic-embed-text`'s documented `search_query:` / `search_document:` prefixes | Measured, not assumed: the prefixes lift paraphrase similarity (0.604 → 0.658) but lift arbitrary-pair similarity far more — 85% of corpus sentence pairs would clear `ANSWER_MATCH_THRESHOLD` against 21% today, and easy-negative accuracy falls | Probably leaving retrieval quality on the table. Adopting them is a recalibration of both thresholds plus a re-run of the retrieval and faithfulness evals, not a switch |
| D14 | Treat cosine similarity as a topic signal, not a meaning signal | The embedding eval's triplets are unambiguous: neither the shipped embedder nor a TF-IDF baseline ever ranks a paraphrase above a same-vocabulary contradiction (0 of 16), while both separate topics comfortably | Every threshold in the system inherits this. It is why D11 scores against sentences rather than chunks, and why an entailment-aware judge (`REQ-EVL-05`) is the only real fix |
| D15 | Keep the HNSW index even though nothing currently uses it | The storage eval reads `EXPLAIN` for all three `search_chunks` call shapes and the planner picks none of them: it gathers the role's chunks by foreign key and sorts them exactly, because a plan's cost ignores detoasting the 3 kB vector. Forced to use the index, recall stays 1.000 at every `ef_search` — so nothing is lost by leaving it in place, and it is already there for the corpus size that will need it | Index maintenance on every insert (folded into the ~56 rows/s the eval measures) buying nothing on any read today; whether the FK-and-sort plan still wins at 10× the rows is unmeasured |
| D16 | One pinned Compose project name shared by every checkout, rather than per-directory isolation | The services carry fixed `container_name`s while Compose derives the project from the directory, so a stack started in a worktree became a second project competing for the same names and ports — and the post-merge hook then deleted the worktree, stranding containers whose bind mounts pointed nowhere and which blocked every later `up`. Pinning the name makes `up` adopt and `down` clean up from anywhere | Two checkouts cannot run the stack at once — no loss, since they already shared the published ports — and all checkouts share one set of volumes. A worktree must also be pointed at the root checkout's `.env`, or `up` recreates the shared containers with the defaults |
| D17 | Publish the stack's ports on loopback only (`127.0.0.1` and `::1`) | The API has no login, `access_role` is taken on trust, and the default database password is public. A bare port mapping listens on every interface, which offered all of that to the local network | Reaching the UI from another device needs a deliberate change, and authentication first. Each port is listed twice, because with `::1` missing a `localhost` database connection on Windows hung for minutes |
| D18 | One process-wide lock around `/process` and `/evaluate` | `/process` commits chunk by chunk and `/evaluate` deletes on the strength of an earlier read, so two runs on one document could mix. Blocking the event loop used to prevent that by accident; the lock keeps the guarantee without stalling every other request | Uploads and evaluations queue behind one another, even for different documents; more than one server process would need a database lock instead |

## 8. Extension points

Where new work attaches, and what it must not disturb:

- **A new chunking strategy** — implement `Chunker`, register it in the strategy
  set, add it to the comparison eval. `/process` picks it up; `/evaluate` starts
  scoring it. Nothing else changes. (`REQ-CHK-06`, `REQ-CHK-07`)
- **A new extraction source** — OCR, another file type, or a scraped URL
  implements `Extractor` in `services/extraction/`, is registered against a
  `DocType`, and must produce the same per-page structure (a source with no page
  boundaries of its own returns exactly one page). It joins
  `evals/extraction_formats_eval.py` as another arm so its fidelity is measured
  against the PDF baseline rather than asserted. Nothing downstream changes.
  (`REQ-EXT-03`, `REQ-EXT-05`)
- **A different embedding model** — swap by environment if it is 768-dim;
  otherwise the schema needs the change described in `REQ-EMB-02`. **Both**
  thresholds are calibrated per embedding model, so re-run
  `evals/embedding_quality_eval.py` (which reports where arbitrary corpus pairs sit
  relative to `ANSWER_MATCH_THRESHOLD`) and the faithfulness eval's
  `threshold_sweep` before trusting either old cut. Add the model as an arm rather
  than replacing the incumbent, so the two are comparable.
- **A different generation model or prompt** — the faithfulness eval generates
  through the shipped `Answering.build_prompt`, so re-running it measures the
  change directly. The client is seeded, but generation is not bit-reproducible:
  compare the *ordering* across the eval's conditions, not single digits.
- **Richer eval metrics** — rank-aware metrics now attach to the same labelled
  Q&A set `/evaluate` already takes (`REQ-EVL-04`, shipped); a further metric adds
  a function to `services/rank_metrics.py` and a column to the aggregation, and
  must stay out of the selection rule. Answer-quality metrics attach instead to
  `services/generation/faithfulness.py` and its offline eval (`REQ-EVL-06`). The
  LLM-judge eval stays *offline* in `backend/evals/`, never in the request path
  (`REQ-EVL-05`).

The constraint that governs all of them: **a stage isn't done until an eval
measures it.** The interfaces exist to keep that comparison honest — same data,
same harness, one variable changed.
