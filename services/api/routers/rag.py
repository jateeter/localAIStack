import os
import tempfile

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from langchain_core.documents import Document
from langchain_text_splitters import RecursiveCharacterTextSplitter
from pydantic import BaseModel, Field

from core import llm_drift, rag_documents
from core.aauth_resource import require_rag_aauth
from core.document_loaders import LOADERS
from core.graph_run import run_graph
from core.vector_store import get_health_vector_store, get_qdrant_client, get_vector_store
from graphs.rag_graph import get_rag_graph

router = APIRouter(prefix="/rag", tags=["rag"])

SPLITTER = RecursiveCharacterTextSplitter(chunk_size=1000, chunk_overlap=150)


class IngestTextRequest(BaseModel):
    text: str
    source: str | None = "manual"
    metadata: dict | None = {}


class QueryRequest(BaseModel):
    question: str


class QueryResponse(BaseModel):
    answer: str
    sources: list[str]
    rewrite_count: int


def _collection(name: str | None) -> str:
    try:
        return rag_documents.check_collection(name)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


def _store_for(collection: str):
    """The vector store of a logical collection (core.rag_documents.collections)."""
    from config import get_settings

    if collection == get_settings().health_collection_name:
        return get_health_vector_store()
    return get_vector_store()


@router.post("/ingest/text", dependencies=[Depends(require_rag_aauth)])
async def ingest_text(req: IngestTextRequest, collection: str | None = Query(None)):
    """Chunk and embed ``text`` into ``collection`` (default ``localai_docs``)."""
    coll = _collection(collection)
    doc = Document(
        page_content=req.text,
        metadata={
            "source": req.source,
            **(req.metadata or {}),
            "ingested_at": rag_documents.now_iso(),
        },
    )
    chunks = SPLITTER.split_documents([doc])
    ids = _store_for(coll).add_documents(chunks)
    return {"ingested_chunks": len(ids), "source": req.source, "collection": coll}


@router.post("/ingest/file", dependencies=[Depends(require_rag_aauth)])
async def ingest_file(file: UploadFile = File(...), collection: str | None = Query(None)):
    """Load, chunk and embed an uploaded file into ``collection`` (default ``localai_docs``)."""
    coll = _collection(collection)
    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in LOADERS:
        raise HTTPException(400, f"Unsupported file type: {ext}. Supported: {list(LOADERS)}")

    with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as tmp:
        tmp.write(await file.read())
        tmp_path = tmp.name

    try:
        loader = LOADERS[ext](tmp_path)
        docs = loader.load()
        at = rag_documents.now_iso()
        for d in docs:
            d.metadata["source"] = file.filename
            d.metadata["ingested_at"] = at
        chunks = SPLITTER.split_documents(docs)
        ids = _store_for(coll).add_documents(chunks)
        return {"filename": file.filename, "ingested_chunks": len(ids), "collection": coll}
    finally:
        os.unlink(tmp_path)


# ── The Manager's localAI panel (Manager#298): what each collection holds ─────


@router.get("/documents", dependencies=[Depends(require_rag_aauth)])
async def list_documents(collection: str | None = Query(None)):
    """Each source in ``collection`` with its chunk count, seed flag and ingest time."""
    coll = _collection(collection)
    _store_for(coll)  # ensures the collection exists for this embedder
    return rag_documents.list_sources(get_qdrant_client(), coll)


@router.delete("/documents", dependencies=[Depends(require_rag_aauth)])
async def delete_document(source: str = Query(...), collection: str | None = Query(None)):
    """Remove ``source`` and every chunk of it from ``collection``.

    A default-corpus source returns at the next start while the seed is on
    (``returnsOnRestart``). The source is a query parameter: names carry slashes
    (``health/sleep_quality.md``).
    """
    from config import get_settings

    coll = _collection(collection)
    _store_for(coll)
    res = rag_documents.delete_source(
        get_qdrant_client(), coll, source, get_settings().rag_seed_on_startup
    )
    if not res["deleted"]:
        raise HTTPException(404, f"no source {source!r} in {coll}")
    return res


class InspectRequest(BaseModel):
    question: str
    collection: str | None = None
    k: int = Field(5, ge=1, le=50)


@router.post("/inspect", dependencies=[Depends(require_rag_aauth)])
async def inspect(req: InspectRequest):
    """The top-k chunks for a question, with scores: what retrieval would rank.

    A read: no threshold, no re-rank and no retrieval signal, so inspecting the
    index never writes an engine's perceptual space (``/rag/retrieve`` does).
    """
    coll = _collection(req.collection)
    return {
        "collection": coll,
        "question": req.question,
        "chunks": rag_documents.inspect(_store_for(coll), req.question, req.k),
    }


@router.get("/status")
async def status():
    """The embedder, each collection's state and the last default-corpus seed."""
    from config import get_settings
    from core import collections as coll_mod
    from core import rag_seed
    from core.health_docs import default_docs_dir

    s = get_settings()
    try:
        inventory = coll_mod.inventory(
            get_qdrant_client(), s.embed_model, s.embed_dim, rag_documents.collections()
        )
        error = None
    except Exception as e:  # noqa: BLE001 — Qdrant down is a status, not a 500
        inventory, error = [], str(e)[:300]
    return {
        "embedder": {"model": s.embed_model, "dim": s.embed_dim},
        "collections": inventory,
        "error": error,
        "seed": {
            "enabled": s.rag_seed_on_startup,
            "directory": str(default_docs_dir()),
            "tag": rag_seed.SEED_TAG,
            "last": rag_seed.LAST,
        },
    }


@router.post("/query", response_model=QueryResponse, dependencies=[Depends(require_rag_aauth)])
async def query(req: QueryRequest):
    graph = get_rag_graph()
    # Off the event loop, under the configured recursion limit (core/graph_run, #173).
    result = await run_graph(graph, {"question": req.question, "documents": [], "rewrite_count": 0})

    sources = list({d.metadata.get("source", "unknown") for d in result.get("documents", [])})
    answer = result.get("generation", "No answer generated.")

    # An engine-initiated query got its own generation; record it against other
    # engines' answers to the same question. Observed, never cached
    # (core/llm_drift, RealityEngine_CI#518).
    llm_drift.observe(
        "rag.query",
        {"question": req.question},
        {
            "answer": answer,
            "sources": sorted(sources),
            "rewrite_count": result.get("rewrite_count", 0),
        },
    )

    return QueryResponse(
        answer=answer,
        sources=sources,
        rewrite_count=result.get("rewrite_count", 0),
    )


class RetrieveRequest(BaseModel):
    question: str


class RetrieveResponse(BaseModel):
    doc_count: int
    sources: list[str]


@router.post(
    "/retrieve", response_model=RetrieveResponse, dependencies=[Depends(require_rag_aauth)]
)
async def retrieve_only(req: RetrieveRequest):
    """Retrieval alone: search, re-rank, and write the retrieval signal — no LLM.

    The same ``retrieve`` step the RAG graph runs, so the engine sees the same
    retrieval signal a full query would write. An engine that names itself
    (``X-RE-Instance``) gets the signal alone; otherwise every registered engine
    gets it (core/engine_fanout). This is what a test uses to give each engine
    under test its own retrieval without depending on a generation model
    (RealityEngine_CI#518).
    """
    from graphs.rag_graph import retrieve

    docs = retrieve({"question": req.question, "documents": [], "rewrite_count": 0})["documents"]
    return RetrieveResponse(
        doc_count=len(docs),
        sources=sorted({d.metadata.get("source", "unknown") for d in docs}),
    )
