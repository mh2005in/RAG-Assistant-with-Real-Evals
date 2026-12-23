"""FastAPI service exposing the RAG pipeline.

Four endpoints: ``/process``, ``/evaluate``, ``/retrieve`` and ``/answer``.

Run with:
    uv run uvicorn api:app --host 127.0.0.1 --port 8000

**Nothing slow runs on the event loop.** The services are synchronous and spend
their time waiting on Ollama and Postgres, for minutes at a time when a model runs
on CPU. Called directly from an ``async def`` handler, one request would stall
every other one, the container healthcheck included. So the read-only routes are
plain ``def`` handlers, which FastAPI runs in its thread pool, and the two that
rewrite a document's chunks hand off to that pool explicitly (see
``_chunk_writes``).
"""

import asyncio
from collections.abc import Iterator
from typing import Any

from fastapi import Depends, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.concurrency import run_in_threadpool
from pydantic import ValidationError

from dtos.requests import (
    AnswerRequest,
    EvaluateRequest,
    FixedSizeChunkingRequest,
    PageExclusion,
    RetrievalRequest,
    StructuralChunkingRequest,
)
from dtos.responses import (
    AnswerResponse,
    EvaluateResponse,
    ProcessResponse,
    RetrievalResponse,
)
from services.answering import Answering
from services.evaluation import Evaluation
from services.extraction import UnreadableDocumentError
from services.file_processing import FileProcessing
from services.generation import LLMClient, OllamaClient
from services.retrieval import Retrieval
from services.storage import PostgresStorage

app = FastAPI(title="RAG Assistant")

file_processing = FileProcessing()
evaluation = Evaluation()
retrieval = Retrieval()
answering = Answering()

# Held by /process and /evaluate, so only one request rewrites chunks at a time.
# /process commits chunk by chunk, and /evaluate deletes the losers of a scoring it
# began earlier; interleaved on the same document, either could leave it with a mix
# of two runs. An asyncio lock keeps the waiting requests off the thread pool. It covers a single
# server process, which is how the app is deployed (see backend/Dockerfile).
_chunk_writes = asyncio.Lock()


def get_storage() -> Iterator[PostgresStorage]:
    """Yield a storage handle for one request, closing its connection after.

    Connects using ``$DATABASE_URL`` (see :meth:`PostgresStorage.connect`). A new
    connection per request keeps things simple and thread-safe; tests override
    this dependency with a fake so they never touch a database.
    """
    storage = PostgresStorage.connect()
    try:
        yield storage
    finally:
        storage.close()


def _validation_detail(field: str, exc: ValidationError) -> list[dict[str, Any]]:
    """Build a 422 detail for a JSON-carrying form field.

    Each error's ``loc`` is prefixed with the form field name, so a caller can
    tell *which* field was malformed instead of getting a bare "Input should be
    an object". ``include_context=False`` keeps the raw ValueError from a
    validator (which is not JSON-serializable) out of the response body.
    """
    return [
        {**error, "loc": (field, *error["loc"])}
        for error in exc.errors(include_context=False)
    ]


def get_llm() -> LLMClient:
    """Provide the LLM client for a request (Ollama, from the ``$OLLAMA_*`` env).

    Tests override this dependency with a fake so they never call a real model.
    """
    return OllamaClient.from_env()


@app.post("/process", response_model=ProcessResponse)
async def process(
    file: UploadFile = File(...),
    name: str = Form(..., description="Name to store the document under."),
    access_role: str = Form(
        ..., description="Role permitted to access the stored document."
    ),
    chunk_size: int | None = Form(
        None,
        gt=0,
        description=(
            "Words per chunk for the fixed-size candidate (default 200). "
            "Other strategies pick their own boundaries."
        ),
    ),
    exclude_pages: str | None = Form(
        None,
        description=(
            "JSON array of pages to skip: page numbers and/or inclusive ranges "
            '(e.g. [1, {"start": 10, "end": 12}]). '
            "Optional, and applies to every chunking strategy."
        ),
    ),
    structural: str | None = Form(
        None,
        description=(
            "JSON object tuning the structural candidate: heading_patterns "
            "(regexes marking a new section), min_words, max_words (e.g. "
            '{"heading_patterns": ["^Clause \\\\d+"], "max_words": 300}). '
            "Optional; omit to use the strategy's built-in markers and bounds."
        ),
    ),
    storage: PostgresStorage = Depends(get_storage),
) -> ProcessResponse:
    """Chunk a file every way, embed, and store them all.

    The caller does not choose a chunking strategy. Every implemented strategy
    chunks the document and all of their chunks are stored against one document
    row — none is scored or dropped here. Call ``/evaluate`` to compare the stored
    strategies and keep the best. The response reports which strategies were
    stored and their chunk counts.

    A file whose type cannot be identified is reported as ``unknown`` and not
    stored; one that is corrupt, or not really the type it claims, is a 422.

    Processing a document again replaces its chunks. If the new run finds no text,
    the old chunks are still removed and ``document_id`` is null.
    """
    fixed_request = (
        FixedSizeChunkingRequest(chunk_size=chunk_size)
        if chunk_size is not None
        else None
    )

    exclusion: PageExclusion | None = None
    if exclude_pages is not None:
        try:
            exclusion = PageExclusion.from_json_array(exclude_pages)
        except ValidationError as exc:
            raise HTTPException(
                status_code=422, detail=_validation_detail("exclude_pages", exc)
            ) from exc

    structural_request: StructuralChunkingRequest | None = None
    if structural is not None:
        try:
            structural_request = StructuralChunkingRequest.model_validate_json(
                structural
            )
        except ValidationError as exc:
            raise HTTPException(
                status_code=422, detail=_validation_detail("structural", exc)
            ) from exc

    content = await file.read()
    try:
        async with _chunk_writes:
            return await run_in_threadpool(
                file_processing.process,
                content,
                name,
                access_role,
                fixed_size=fixed_request,
                page_exclusion=exclusion,
                structural=structural_request,
                filename=file.filename,
                content_type=file.content_type,
                storage=storage,
            )
    except UnreadableDocumentError as exc:
        # Same shape as the other 422s, so the caller learns which field was bad.
        raise HTTPException(
            status_code=422,
            detail=[{"type": "unreadable_document", "loc": ("file",), "msg": str(exc)}],
        ) from exc


@app.post("/evaluate", response_model=EvaluateResponse)
async def evaluate(
    request: EvaluateRequest,
    storage: PostgresStorage = Depends(get_storage),
) -> EvaluateResponse:
    """Score a stored document's chunking strategies on a labelled Q&A set.

    ``/process`` stores every strategy without judging it; this retrieves against
    each strategy for the caller's ``qa_pairs`` (question/expected-answer pairs),
    ranks the strategies by how well their retrievals match the expected answers,
    keeps the winner's chunks and deletes the rest, so the document ends up
    holding one strategy. Only a document matching the request's ``access_role``
    can be evaluated; a 404 is returned when it has no readable chunks.
    """
    async with _chunk_writes:
        result = await run_in_threadpool(evaluation.evaluate, request, storage)
    if not result.evaluations:
        raise HTTPException(
            status_code=404,
            detail=(
                f"no chunks found for document {request.document_id} "
                f"with access role '{request.access_role}'"
            ),
        )
    return result


@app.post("/retrieve", response_model=RetrievalResponse)
def retrieve(
    request: RetrievalRequest,
    storage: PostgresStorage = Depends(get_storage),
) -> RetrievalResponse:
    """Embed the query and return the most similar stored chunks.

    Only chunks of documents with the request's ``access_role`` are searched.
    """
    return retrieval.retrieve(request, storage)


@app.post("/answer", response_model=AnswerResponse)
def answer(
    request: AnswerRequest,
    storage: PostgresStorage = Depends(get_storage),
    llm: LLMClient = Depends(get_llm),
) -> AnswerResponse:
    """Retrieve context for the question and generate a grounded answer.

    Retrieves chunks of documents with the request's ``access_role``, passes them
    to the LLM as context, and returns the answer with those chunks as sources.
    """
    return answering.answer(request, storage, llm)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=8000)
