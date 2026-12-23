"""Endpoint tests for the four API routes.

The storage dependency is overridden with a fake so these tests never open a
database connection (see CLAUDE.md); ``fake_storage`` records what would have
been persisted.
"""

import asyncio
import threading
from collections.abc import Callable, Iterator
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi.testclient import TestClient

from api import app, get_llm, get_storage
from dtos.responses import RetrievedChunk

client = TestClient(app)


def _stored_text(fake_storage: MagicMock) -> str:
    """All chunk text a mocked storage was streamed.

    The /process response reports which strategies were stored, not the chunks, so
    tests that check *content* inspect what was streamed via ``insert_chunk``
    (called once per chunk as ``insert_chunk(document_id, strategy, index, chunk)``).
    """
    return " ".join(
        call.args[3].text for call in fake_storage.insert_chunk.call_args_list
    )


@pytest.fixture(autouse=True)
def fake_storage() -> Iterator[MagicMock]:
    """Override the storage dependency with a fake for every request."""
    storage = MagicMock()
    storage.create_document.return_value = 123
    app.dependency_overrides[get_storage] = lambda: storage
    yield storage
    app.dependency_overrides.pop(get_storage, None)


@pytest.fixture
def fake_llm() -> Iterator[MagicMock]:
    """Override the LLM dependency with a fake so no model is called."""
    llm = MagicMock()
    app.dependency_overrides[get_llm] = lambda: llm
    yield llm
    app.dependency_overrides.pop(get_llm, None)


def test_pdf_is_chunked_and_every_strategy_stored(
    make_pdf: Callable[[list[str]], bytes], fake_storage: MagicMock
) -> None:
    pdf = make_pdf(["Page one text.", "Page two text."])
    response = client.post(
        "/process",
        data={
            "name": "report.pdf",
            "access_role": "analyst",
            "chunk_size": "8",
        },
        files={"file": ("doc.pdf", pdf, "application/pdf")},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["processed"] is True
    assert body["doc_type"] == "pdf"
    # The response reports which strategies were stored, not the chunks themselves.
    assert "chunks" not in body
    # Every strategy is chunked and reported; no scoring/winner at process time.
    assert {item["strategy"] for item in body["strategies"]} == {
        "fixed",
        "semantic",
        "structural",
    }
    assert all(item["chunk_count"] > 0 for item in body["strategies"])
    # The document row was created once, and each strategy's chunks streamed in;
    # nothing was pruned.
    assert body["document_id"] == 123
    fake_storage.create_document.assert_called_once_with("report.pdf", "analyst")
    assert {call.args[1] for call in fake_storage.insert_chunk.call_args_list} == {
        "fixed",
        "semantic",
        "structural",
    }
    fake_storage.delete_chunks_except.assert_not_called()


def test_excluded_pages_are_dropped(
    make_pdf: Callable[[list[str]], bytes], fake_storage: MagicMock
) -> None:
    pdf = make_pdf(["KEEPME", "DROPME"])
    response = client.post(
        "/process",
        data={
            "name": "report.pdf",
            "access_role": "analyst",
            "chunk_size": "1000",
            "exclude_pages": "[2]",
        },
        files={"file": ("doc.pdf", pdf, "application/pdf")},
    )

    assert response.status_code == 200
    stored = _stored_text(fake_storage)
    assert "KEEPME" in stored
    assert "DROPME" not in stored


def test_exclude_pages_accepts_mixed_numbers_and_ranges(
    make_pdf: Callable[[list[str]], bytes], fake_storage: MagicMock
) -> None:
    # Regression: the field takes a bare JSON array; a mix of a page number and
    # an inclusive range must be accepted (not "Input should be an object").
    pdf = make_pdf(["ONE", "TWO", "THREE", "FOUR"])
    response = client.post(
        "/process",
        data={
            "name": "report.pdf",
            "access_role": "analyst",
            "chunk_size": "1000",
            "exclude_pages": '[1, {"start": 3, "end": 4}]',
        },
        files={"file": ("doc.pdf", pdf, "application/pdf")},
    )

    assert response.status_code == 200
    stored = _stored_text(fake_storage)
    assert "TWO" in stored
    assert "ONE" not in stored
    assert "THREE" not in stored
    assert "FOUR" not in stored


def test_malformed_exclude_pages_error_names_the_field(
    make_pdf: Callable[[list[str]], bytes],
) -> None:
    # The 422 must say which field was malformed, not just the bare pydantic
    # message with no hint of where it came from.
    pdf = make_pdf(["ONE"])
    response = client.post(
        "/process",
        data={
            "name": "report.pdf",
            "access_role": "analyst",
            "chunk_size": "100",
            "exclude_pages": "not json at all",
        },
        files={"file": ("doc.pdf", pdf, "application/pdf")},
    )

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"][0] == "exclude_pages"


def test_structural_field_tunes_the_structural_candidate(
    make_pdf: Callable[[list[str]], bytes], fake_storage: MagicMock
) -> None:
    # "Clause N" is no marker of the built-in set, so the two pages would be one
    # structural chunk; the caller's pattern makes each of them a section.
    pdf = make_pdf(["Clause 1 Scope.", "Clause 2 Limits."])
    response = client.post(
        "/process",
        data={
            "name": "report.pdf",
            "access_role": "analyst",
            "structural": '{"heading_patterns": ["^Clause \\\\d+"], "min_words": 0}',
        },
        files={"file": ("doc.pdf", pdf, "application/pdf")},
    )

    assert response.status_code == 200
    structural = [
        call.args[3].text
        for call in fake_storage.insert_chunk.call_args_list
        if call.args[1] == "structural"
    ]
    assert structural == ["Clause 1 Scope.", "Clause 2 Limits."]


def test_malformed_structural_error_names_the_field(
    make_pdf: Callable[[list[str]], bytes],
) -> None:
    pdf = make_pdf(["ONE"])
    response = client.post(
        "/process",
        data={
            "name": "report.pdf",
            "access_role": "analyst",
            "structural": '{"heading_patterns": ["^(unclosed"]}',
        },
        files={"file": ("doc.pdf", pdf, "application/pdf")},
    )

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"][0] == "structural"


def test_non_positive_chunk_size_is_rejected(
    make_pdf: Callable[[list[str]], bytes],
) -> None:
    pdf = make_pdf(["ONE"])
    response = client.post(
        "/process",
        data={
            "name": "report.pdf",
            "access_role": "analyst",
            "chunk_size": "0",
        },
        files={"file": ("doc.pdf", pdf, "application/pdf")},
    )

    assert response.status_code == 422


def test_page_exclusion_is_optional_and_independent_of_strategy(
    make_pdf: Callable[[list[str]], bytes], fake_storage: MagicMock
) -> None:
    # No exclude_pages field at all: everything is chunked.
    pdf = make_pdf(["KEEPME", "ALSOME"])
    response = client.post(
        "/process",
        data={
            "name": "report.pdf",
            "access_role": "analyst",
            "chunk_size": "1000",
        },
        files={"file": ("doc.pdf", pdf, "application/pdf")},
    )

    assert response.status_code == 200
    stored = _stored_text(fake_storage)
    assert "KEEPME" in stored
    assert "ALSOME" in stored


def test_invalid_page_exclusion_is_rejected(
    make_pdf: Callable[[list[str]], bytes],
) -> None:
    pdf = make_pdf(["anything"])
    response = client.post(
        "/process",
        data={
            "name": "report.pdf",
            "access_role": "analyst",
            "chunk_size": "1000",
            "exclude_pages": "[0]",
        },
        files={"file": ("doc.pdf", pdf, "application/pdf")},
    )

    assert response.status_code == 422


def test_an_unidentifiable_type_is_reported_but_not_chunked_or_stored(
    fake_storage: MagicMock,
) -> None:
    response = client.post(
        "/process",
        data={
            "name": "mystery.bin",
            "access_role": "analyst",
            "chunk_size": "8",
        },
        files={
            "file": (
                "mystery.bin",
                bytes([0, 1, 2]) + b" opaque bytes",
                "application/octet-stream",
            )
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["doc_type"] == "unknown"
    assert body["strategies"] == []
    assert body["document_id"] is None
    fake_storage.create_document.assert_not_called()
    fake_storage.insert_chunk.assert_not_called()


@pytest.mark.parametrize(
    ("doc_type", "filename", "content", "content_type"),
    [
        ("text", "notes.txt", b"just some plain text to chunk", "text/plain"),
        (
            "html",
            "page.html",
            b"<html><body><p>just some plain text to chunk</p></body></html>",
            "text/html",
        ),
    ],
)
def test_a_non_pdf_document_is_reported_and_stored(
    fake_storage: MagicMock,
    doc_type: str,
    filename: str,
    content: bytes,
    content_type: str,
) -> None:
    """``/process`` accepts the type and reports it in ``doc_type`` (REQ-EXT-04)."""
    response = client.post(
        "/process",
        data={"name": filename, "access_role": "analyst", "chunk_size": "3"},
        files={"file": (filename, content, content_type)},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["doc_type"] == doc_type
    assert body["document_id"] is not None
    assert {stored["strategy"] for stored in body["strategies"]} == {
        "fixed",
        "semantic",
        "structural",
    }
    fake_storage.insert_chunk.assert_called()


def test_chunk_size_is_optional(
    make_pdf: Callable[[list[str]], bytes],
) -> None:
    # No chunk_size: the fixed-size candidate falls back to its default.
    pdf = make_pdf(["Cats purr. Cats nap."])
    response = client.post(
        "/process",
        data={"name": "doc.pdf", "access_role": "analyst"},
        files={"file": ("doc.pdf", pdf, "application/pdf")},
    )

    assert response.status_code == 200
    assert {item["strategy"] for item in response.json()["strategies"]} == {
        "fixed",
        "semantic",
        "structural",
    }


def test_name_and_access_role_are_required(
    make_pdf: Callable[[list[str]], bytes],
) -> None:
    pdf = make_pdf(["anything"])
    response = client.post(
        "/process",
        data={"chunk_size": "8"},
        files={"file": ("doc.pdf", pdf, "application/pdf")},
    )

    assert response.status_code == 422


def test_evaluate_scores_strategies_against_qa_and_prunes_losers(
    fake_storage: MagicMock,
) -> None:
    # Two strategies stored for the document; /evaluate scores each against the
    # caller's Q&A by retrieving and keeps the best.
    fake_storage.read_chunk_texts_by_strategy.return_value = {
        "fixed": ["Cats purr. Cats nap."],
        "semantic": ["Cats purr. Cats nap."],
    }
    fake_storage.search_chunks.return_value = [
        RetrievedChunk(
            document_id=55,
            document_name="doc.pdf",
            chunking_strategy="fixed",
            chunk_index=0,
            page_number=1,
            text="Cats purr when content.",
            score=0.9,
        )
    ]

    response = client.post(
        "/evaluate",
        json={
            "document_id": 55,
            "access_role": "analyst",
            "qa_pairs": [{"question": "what do cats do?", "answer": "cats purr"}],
            "top_k": 3,
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["document_id"] == 55
    # Every stored strategy is scored, exactly one selected, best first.
    assert {item["strategy"] for item in body["evaluations"]} == {"fixed", "semantic"}
    selected = [item for item in body["evaluations"] if item["selected"]]
    assert len(selected) == 1
    assert body["chunking_strategy"] == selected[0]["strategy"]
    sims = [item["answer_similarity"] for item in body["evaluations"]]
    assert sims == sorted(sims, reverse=True)
    assert selected[0] is body["evaluations"][0]
    # Retrieval was scoped to this document, at the requested top_k.
    assert fake_storage.search_chunks.call_args.kwargs["document_id"] == 55
    assert fake_storage.search_chunks.call_args.args[1:] == ("analyst", 3)
    # The document was read back under the request's role, and losers pruned.
    fake_storage.read_chunk_texts_by_strategy.assert_called_once_with(55, "analyst")
    fake_storage.delete_chunks_except.assert_called_once_with(
        55, body["chunking_strategy"]
    )


def test_evaluate_404_when_document_has_no_readable_chunks(
    fake_storage: MagicMock,
) -> None:
    # An unknown document, or one under a different role, reads back nothing.
    fake_storage.read_chunk_texts_by_strategy.return_value = {}

    response = client.post(
        "/evaluate",
        json={
            "document_id": 999,
            "access_role": "analyst",
            "qa_pairs": [{"question": "q", "answer": "a"}],
        },
    )

    assert response.status_code == 404
    fake_storage.delete_chunks_except.assert_not_called()


def test_evaluate_requires_document_role_and_qa_pairs() -> None:
    qa = [{"question": "q", "answer": "a"}]
    # Missing required fields.
    assert (
        client.post(
            "/evaluate", json={"access_role": "analyst", "qa_pairs": qa}
        ).status_code
        == 422
    )
    assert (
        client.post("/evaluate", json={"document_id": 1, "qa_pairs": qa}).status_code
        == 422
    )
    # qa_pairs is required and must be non-empty.
    assert (
        client.post(
            "/evaluate", json={"document_id": 1, "access_role": "analyst"}
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/evaluate",
            json={"document_id": 1, "access_role": "analyst", "qa_pairs": []},
        ).status_code
        == 422
    )
    # document_id must be a positive id.
    assert (
        client.post(
            "/evaluate",
            json={"document_id": 0, "access_role": "analyst", "qa_pairs": qa},
        ).status_code
        == 422
    )


def test_retrieve_returns_matching_chunks(fake_storage: MagicMock) -> None:
    fake_storage.search_chunks.return_value = [
        RetrievedChunk(
            document_id=1,
            document_name="doc.pdf",
            chunking_strategy="fixed",
            chunk_index=0,
            page_number=2,
            text="the matching chunk",
            score=0.87,
        )
    ]

    response = client.post(
        "/retrieve",
        json={"query": "find the chunk", "access_role": "analyst", "top_k": 3},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["query"] == "find the chunk"
    assert body["count"] == 1
    assert body["results"][0]["text"] == "the matching chunk"
    assert body["results"][0]["score"] == 0.87
    # The role and top_k reached the search unchanged.
    _, access_role, top_k, strategy = fake_storage.search_chunks.call_args.args
    assert access_role == "analyst"
    assert top_k == 3
    # No strategy filter requested -> search every strategy.
    assert strategy is None


def test_retrieve_requires_a_query() -> None:
    response = client.post("/retrieve", json={"access_role": "analyst"})

    assert response.status_code == 422


def test_answer_generates_from_retrieved_context(
    fake_storage: MagicMock, fake_llm: MagicMock
) -> None:
    fake_storage.search_chunks.return_value = [
        RetrievedChunk(
            document_id=1,
            document_name="biology.pdf",
            chunking_strategy="fixed",
            chunk_index=0,
            page_number=1,
            text="Plants convert sunlight into energy.",
            score=0.9,
        )
    ]
    fake_llm.generate.return_value = "Plants use photosynthesis [1]."

    response = client.post(
        "/answer",
        json={
            "query": "how do plants get energy",
            "access_role": "student",
            "top_k": 3,
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["query"] == "how do plants get energy"
    assert body["answer"] == "Plants use photosynthesis [1]."
    assert body["sources"][0]["text"] == "Plants convert sunlight into energy."
    # The augmented prompt (context + question) reached the model.
    prompt = fake_llm.generate.call_args.args[0]
    assert "Plants convert sunlight into energy." in prompt
    assert "how do plants get energy" in prompt


def test_answer_requires_a_query(fake_llm: MagicMock) -> None:
    response = client.post("/answer", json={"access_role": "student"})

    assert response.status_code == 422


@pytest.mark.parametrize(
    ("filename", "content", "content_type", "message"),
    [
        ("broken.pdf", b"%PDF-1.7 truncated", "application/pdf", "PDF"),
        # A legacy .doc is not an Office package, so python-docx cannot open it.
        ("old.doc", b"\xd0\xcf\x11\xe0 legacy", "application/msword", "DOCX"),
    ],
)
def test_an_unreadable_file_is_a_422_naming_the_file_field(
    fake_storage: MagicMock,
    filename: str,
    content: bytes,
    content_type: str,
    message: str,
) -> None:
    # The type is recognised but the bytes are not readable as it. That is the
    # caller's input, so it must not surface as an unexplained 500.
    response = TestClient(app, raise_server_exceptions=False).post(
        "/process",
        data={"name": filename, "access_role": "analyst"},
        files={"file": (filename, content, content_type)},
    )

    assert response.status_code == 422
    [error] = response.json()["detail"]
    assert error["loc"] == ["file"]
    assert error["msg"] == f"content is not a readable {message}"
    fake_storage.create_document.assert_not_called()


@pytest.mark.parametrize("path", ["/retrieve", "/answer"])
@pytest.mark.parametrize("strategy", ["recursive", "llm"])
def test_filtering_by_an_unimplemented_strategy_is_rejected(
    fake_llm: MagicMock, path: str, strategy: str
) -> None:
    # No chunk can carry a strategy nothing implements, so accepting the filter
    # would return an empty result that looks like "no match".
    response = client.post(
        path,
        json={"query": "q", "access_role": "analyst", "chunking_strategy": strategy},
    )

    assert response.status_code == 422


class _Gate:
    """A blocking call that reports when it is entered and waits to be released."""

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()

    def __call__(self, *args: object, **kwargs: object) -> None:
        self.entered.set()
        # Bounded, so a regression fails the test instead of hanging the suite.
        self.release.wait(timeout=2)


def _responds_while_blocked(
    gate: _Gate, path: str, **request: object
) -> tuple[bool, int]:
    """Is the API still answering while a ``path`` request is stuck in ``gate``?

    Returns whether ``/openapi.json`` (the container healthcheck) was served
    before the gate opened, and the blocked request's eventual status.
    """

    async def scenario() -> tuple[bool, int]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as http:
            blocked = asyncio.create_task(http.post(path, **request))  # type: ignore[arg-type]
            while not gate.entered.is_set():
                await asyncio.sleep(0.01)
            health = await http.get("/openapi.json")
            served_first = health.status_code == 200 and not blocked.done()
            gate.release.set()
            return served_first, (await blocked).status_code

    return asyncio.run(scenario())


def test_the_api_still_responds_during_a_slow_generation(
    fake_storage: MagicMock, fake_llm: MagicMock
) -> None:
    # Local generation can take minutes. If it ran on the event loop, one /answer
    # would stall every other request and fail the container healthcheck.
    gate = _Gate()
    fake_storage.search_chunks.return_value = [
        RetrievedChunk(
            document_id=1,
            document_name="doc.pdf",
            chunking_strategy="fixed",
            chunk_index=0,
            page_number=1,
            text="context",
            score=0.9,
        )
    ]

    def slow_generate(prompt: str) -> str:
        gate()
        return "an answer"

    fake_llm.generate.side_effect = slow_generate

    assert _responds_while_blocked(
        gate, "/answer", json={"query": "q", "access_role": "analyst"}
    ) == (True, 200)


def test_the_api_still_responds_during_a_slow_ingest(fake_storage: MagicMock) -> None:
    gate = _Gate()
    fake_storage.insert_chunk.side_effect = gate

    assert _responds_while_blocked(
        gate,
        "/process",
        data={"name": "notes.txt", "access_role": "analyst"},
        files={"file": ("notes.txt", b"some text", "text/plain")},
    ) == (True, 200)


def test_ingests_do_not_interleave(fake_storage: MagicMock) -> None:
    # /process replaces a document's chunks one insert at a time, so two of them
    # interleaving on the same document would leave it holding a mix of both.
    gate = _Gate()
    fake_storage.insert_chunk.side_effect = gate

    async def scenario() -> int:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as http:
            uploads = [
                asyncio.create_task(
                    http.post(
                        "/process",
                        data={"name": "notes.txt", "access_role": "analyst"},
                        files={"file": ("notes.txt", b"some text", "text/plain")},
                    )
                )
                for _ in range(2)
            ]
            while not gate.entered.is_set():
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.2)  # ample time for the second to start, if it can
            started = fake_storage.create_document.call_count
            gate.release.set()
            await asyncio.gather(*uploads)
            return started

    assert asyncio.run(scenario()) == 1
    assert fake_storage.create_document.call_count == 2
