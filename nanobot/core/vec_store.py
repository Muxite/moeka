"""Semantic vector store backed by sqlite-vec + sentence-transformers.

Provides four stores:
  - memory_chunks   — MEMORY.md split by section headers
  - history_entries — history.jsonl entries
  - skills          — skill definitions (indexed at startup)
  - capability_embeddings — spec 011 capability vectors, cached by content
                      sha256 and model (``rank_capabilities``)
  - documents       — host-supplied text (append-only), optionally split
                      into named *collections* so a host can keep separate
                      corpora in one vec.db

Documents carry metadata (``source``, ``tags``, ``created_at``) and support
three retrieval modes: ``vec`` (semantic KNN), ``keyword`` (FTS5/BM25, works
without sentence-transformers), and ``hybrid`` (reciprocal-rank fusion of
both). Schema changes are versioned via ``PRAGMA user_version``; a ``meta``
table records the embedding model + dimension so a model change triggers an
automatic re-embed of all stores from their text rows.

All public methods degrade gracefully: if sqlite-vec or
sentence-transformers are unavailable the caller gets None/[] back (keyword
search keeps working with stock sqlite3 + FTS5). Import this module safely;
it never raises at import time.

Embedders: a store embeds through an :class:`Embedder` (``model_name`` plus
``embed(texts) -> list[np.ndarray]``, float32 and L2-normalised; an optional
``available`` attribute says whether it can embed at all). ``VecStore(...,
embedder=e)`` uses *e*, so many stores can share one loaded model (the kernel's
``DocStore`` scopes do). Without one the store lazily loads its own
``SentenceTransformer`` exactly as before.
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, cast, runtime_checkable

from loguru import logger

if TYPE_CHECKING:
    import numpy as np

_SECTION_RE = re.compile(r"^#{1,3} .+", re.MULTILINE)
_MAX_CHUNK_CHARS = 500
_EMBEDDING_DIM = 384
_SCHEMA_VERSION = 2
_RRF_K = 60  # standard reciprocal-rank-fusion constant
_VEC_STORES = ("memory_chunks", "history_entries", "skills", "documents")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@runtime_checkable
class Embedder(Protocol):
    """What a :class:`VecStore` embeds with (see the module docstring)."""

    model_name: str

    def embed(self, texts: list[str]) -> list[np.ndarray]: ...


class SentenceTransformerEmbedder:
    """A lazily loaded ``SentenceTransformer`` shareable by many stores and threads.

    Constructing it is cheap: the model loads on the first :meth:`embed`. The load and
    each ``encode`` run under one lock, so concurrent stores never load it twice.
    """

    def __init__(self, model_name: str = "all-MiniLM-L6-v2") -> None:
        self.model_name = model_name
        self._model: Any = None
        self._lock = threading.Lock()

    @property
    def available(self) -> bool:
        """``sentence-transformers`` is importable (the model itself loads lazily)."""
        try:
            import sentence_transformers  # noqa: F401  # pyright: ignore[reportUnusedImport]
        except ImportError:
            return False
        return True

    def embed(self, texts: list[str]) -> list[np.ndarray]:
        import numpy as np

        with self._lock:
            if self._model is None:
                from sentence_transformers import SentenceTransformer

                logger.debug("VecStore: loading embedding model {}", self.model_name)
                self._model = SentenceTransformer(self.model_name)
            result = self._model.encode(
                texts, convert_to_numpy=True, normalize_embeddings=True,
            )
        if result.ndim == 1:
            return [result.astype(np.float32)]
        return [row.astype(np.float32) for row in result]


def _chunk_markdown(text: str) -> list[str]:
    """Split markdown on section headers; each chunk = heading + its content."""
    if not text.strip():
        return []
    boundaries = [m.start() for m in _SECTION_RE.finditer(text)]
    if not boundaries:
        return [text[:_MAX_CHUNK_CHARS]] if text.strip() else []
    chunks: list[str] = []
    for i, start in enumerate(boundaries):
        end = boundaries[i + 1] if i + 1 < len(boundaries) else len(text)
        chunk = text[start:end].strip()
        if chunk:
            chunks.append(chunk[:_MAX_CHUNK_CHARS])
    return chunks


def _chunk_document(text: str) -> list[str]:
    """Split arbitrary text into <=_MAX_CHUNK_CHARS windows without truncating.

    Prefers markdown-section boundaries when present, then packs paragraphs into
    size-bounded chunks, hard-splitting any single paragraph that overflows. Unlike
    :func:`_chunk_markdown`, no content is dropped — suitable for host documents.
    """
    if not text.strip():
        return []
    units = _chunk_markdown(text) if _SECTION_RE.search(text) else _split_paragraphs(text)
    chunks: list[str] = []
    for unit in units:
        unit = unit.strip()
        while len(unit) > _MAX_CHUNK_CHARS:
            cut = unit.rfind(" ", 0, _MAX_CHUNK_CHARS)
            if cut <= 0:
                cut = _MAX_CHUNK_CHARS
            chunks.append(unit[:cut].strip())
            unit = unit[cut:].strip()
        if unit:
            chunks.append(unit)
    return chunks


def _split_paragraphs(text: str) -> list[str]:
    """Pack blank-line-separated paragraphs into <=_MAX_CHUNK_CHARS groups."""
    paras = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    groups: list[str] = []
    buf = ""
    for para in paras:
        if buf and len(buf) + len(para) + 2 > _MAX_CHUNK_CHARS:
            groups.append(buf)
            buf = para
        else:
            buf = f"{buf}\n\n{para}" if buf else para
    if buf:
        groups.append(buf)
    return groups


def _fts_query(query: str) -> str:
    """Turn free text into a safe FTS5 OR-query of quoted terms."""
    terms = [t for t in re.findall(r"\w+", query) if t]
    if not terms:
        return ""
    return " OR ".join(f'"{t}"' for t in terms)


class VecStore:
    """sqlite-vec backed semantic store for memory, history, skills, and documents."""

    def __init__(
        self,
        db_path: Path,
        model_name: str = "all-MiniLM-L6-v2",
        *,
        log_retrievals: bool = False,
        embedder: Embedder | None = None,
        read_only: bool = False,
        usage_data_dir: Path | None = None,
    ) -> None:
        self._db_path = db_path
        # Spec 010 FR-003: each embedding call adds one ``llm_usage`` row (purpose
        # ``embedding``) to the store under this data dir (``None`` = the legacy data dir).
        self._usage_data_dir = usage_data_dir
        # Read-only: open an existing file ``mode=ro``, no schema setup (spec 005).
        self._read_only = read_only
        # An injected embedder names the model the stored vectors come from.
        self._embedder = embedder
        self._model_name = embedder.model_name if embedder is not None else model_name
        self._model: Any = None  # lazy-loaded (only without an injected embedder)
        self._conn: sqlite3.Connection | None = None
        self._vec_loaded = False  # sqlite-vec extension active on the connection
        self._fts_available = False
        self._embed_dim_checked = False
        self._log_retrievals = log_retrievals
        # Why the file could not be opened at all (None when it opened).
        self.init_error: Exception | None = None
        self._available = self._try_init()

    # ------------------------------------------------------------------
    # Public availability checks
    # ------------------------------------------------------------------

    @property
    def available(self) -> bool:
        """Semantic (vector) retrieval is usable."""
        return self._available

    @property
    def keyword_available(self) -> bool:
        """FTS5 keyword retrieval over documents is usable (no embeddings needed)."""
        return self._fts_available

    # ------------------------------------------------------------------
    # Memory chunks
    # ------------------------------------------------------------------

    def upsert_memory_chunks(self, text: str) -> None:
        """Re-index all MEMORY.md content (full replace)."""
        if not self._available:
            return
        chunks = _chunk_markdown(text)
        try:
            conn = self._connection()
            conn.execute("DELETE FROM memory_chunks_data")
            conn.execute("DELETE FROM memory_chunks_vec")
            if chunks:
                embeddings = self._embed(chunks)
                for chunk, emb in zip(chunks, embeddings):
                    cur = conn.execute(
                        "INSERT INTO memory_chunks_data(text) VALUES (?)", (chunk,)
                    )
                    conn.execute(
                        "INSERT INTO memory_chunks_vec(rowid, embedding) VALUES (?, ?)",
                        (cur.lastrowid, emb.tobytes()),
                    )
            conn.commit()
            logger.debug("VecStore: indexed {} memory chunk(s)", len(chunks))
        except Exception:
            logger.exception("VecStore: upsert_memory_chunks failed")

    def search_memory(self, query: str, k: int = 5, *, caller: str | None = None) -> list[str]:
        """Return the top-k memory chunks semantically closest to *query*."""
        results = self._search_simple_store("memory_chunks", query, k)
        self._log_retrieval("memory_chunks", caller, query, k, results)
        return results

    # ------------------------------------------------------------------
    # History entries
    # ------------------------------------------------------------------

    def upsert_history_entry(self, cursor: int, text: str) -> None:
        """Index a single history.jsonl entry by its cursor value."""
        if not self._available or not text.strip():
            return
        try:
            conn = self._connection()
            existing = conn.execute(
                "SELECT id FROM history_entries_data WHERE id = ?", (cursor,)
            ).fetchone()
            if existing:
                return  # already indexed
            emb = self._embed([text])[0]
            conn.execute(
                "INSERT INTO history_entries_data(id, text) VALUES (?, ?)", (cursor, text)
            )
            conn.execute(
                "INSERT INTO history_entries_vec(rowid, embedding) VALUES (?, ?)",
                (cursor, emb.tobytes()),
            )
            conn.commit()
        except Exception:
            logger.exception("VecStore: upsert_history_entry failed")

    def search_history(self, query: str, k: int = 5, *, caller: str | None = None) -> list[str]:
        """Return the top-k history entries semantically closest to *query*."""
        results = self._search_simple_store("history_entries", query, k)
        self._log_retrieval("history_entries", caller, query, k, results)
        return results

    # ------------------------------------------------------------------
    # Skills
    # ------------------------------------------------------------------

    def upsert_skills(self, skills: list[tuple[str, str]]) -> None:
        """Re-index all skills (full replace). *skills* is a list of (name, text)."""
        if not self._available or not skills:
            return
        try:
            conn = self._connection()
            conn.execute("DELETE FROM skills_data")
            conn.execute("DELETE FROM skills_vec")
            texts = [f"{name}: {text}" for name, text in skills]
            embeddings = self._embed(texts)
            for text, emb in zip(texts, embeddings):
                cur = conn.execute(
                    "INSERT INTO skills_data(text) VALUES (?)", (text,)
                )
                conn.execute(
                    "INSERT INTO skills_vec(rowid, embedding) VALUES (?, ?)",
                    (cur.lastrowid, emb.tobytes()),
                )
            conn.commit()
            logger.debug("VecStore: indexed {} skill(s)", len(skills))
        except Exception:
            logger.exception("VecStore: upsert_skills failed")

    def search_skills(self, query: str, k: int = 5, *, caller: str | None = None) -> list[str]:
        """Return the top-k skill texts semantically closest to *query*."""
        results = self._search_simple_store("skills", query, k)
        self._log_retrieval("skills", caller, query, k, results)
        return results

    # ------------------------------------------------------------------
    # Capabilities (spec 011 FR-008): embeddings cached by content sha256
    # ------------------------------------------------------------------

    def capability_vectors(self, items: list[tuple[str, str]]) -> dict[str, np.ndarray]:
        """Embeddings for ``(content_sha256, text)`` pairs, cached by sha and model.

        Only texts whose sha has no cached vector for the current model are embedded.
        Empty when the store cannot embed.
        """
        if not self._available or not items:
            return {}
        import numpy as np

        try:
            conn = self._connection()
            shas = sorted({sha for sha, _ in items})
            cached: dict[str, np.ndarray] = {}
            for start in range(0, len(shas), 500):
                chunk = shas[start:start + 500]
                rows = conn.execute(
                    "SELECT sha256, vector FROM capability_embeddings WHERE model = ? "
                    f"AND sha256 IN ({','.join('?' * len(chunk))})",
                    (self._model_name, *chunk),
                ).fetchall()
                cached.update({sha: np.frombuffer(blob, dtype=np.float32) for sha, blob in rows})
            missing = {sha: text for sha, text in items if sha not in cached}
            if missing:
                vectors = self._embed(list(missing.values()))
                for sha, vector in zip(missing, vectors):
                    cached[sha] = vector
                    conn.execute(
                        "INSERT OR REPLACE INTO capability_embeddings(sha256, model, vector) "
                        "VALUES (?, ?, ?)",
                        (sha, self._model_name, vector.astype(np.float32).tobytes()),
                    )
                conn.commit()
            return cached
        except Exception:
            logger.exception("VecStore: capability embeddings failed")
            return {}

    def rank_capabilities(
        self, query: str, items: list[tuple[str, str]],
    ) -> dict[str, float] | None:
        """Cosine similarity of *query* with each ``(content_sha256, text)``, keyed by sha.

        ``None`` when the store cannot embed (the caller falls back to lexical scoring).
        """
        if not self._available:
            return None
        if not items or not query.strip():
            return {sha: 0.0 for sha, _ in items}
        vectors = self.capability_vectors(items)
        if not vectors:
            return None
        try:
            import numpy as np

            q = self._embed([query])[0]
            q_norm = float(np.linalg.norm(q)) or 1.0
            return {
                sha: float(np.dot(q, vec) / (q_norm * (float(np.linalg.norm(vec)) or 1.0)))
                for sha, vec in vectors.items()
            }
        except Exception:
            logger.exception("VecStore: capability ranking failed")
            return None

    def _search_simple_store(self, store: str, query: str, k: int) -> list[str]:
        """Shared KNN search over the single-text stores (memory/history/skills)."""
        if not self._available or not query.strip():
            return []
        try:
            conn = self._connection()
            count = conn.execute(f"SELECT count(*) FROM {store}_data").fetchone()[0]
            if count == 0:
                return []
            emb = self._embed([query])[0]
            limit = min(k, count)
            rows = conn.execute(
                f"""
                SELECT d.text
                FROM {store}_vec v
                JOIN {store}_data d ON d.id = v.rowid
                WHERE v.embedding MATCH ?
                  AND k = ?
                ORDER BY distance
                """,
                (emb.tobytes(), limit),
            ).fetchall()
            return [r[0] for r in rows]
        except Exception:
            logger.exception("VecStore: search over {} failed", store)
            return []

    # ------------------------------------------------------------------
    # Host documents (incremental, append-only)
    # ------------------------------------------------------------------

    def add_documents(
        self,
        text: str,
        source: str | None = None,
        *,
        collection: str = "default",
        tags: list[str] | None = None,
    ) -> int:
        """Chunk and index host-supplied *text* incrementally. Returns chunk count.

        ``tags`` are stored as a JSON list and filterable at search time.
        When embeddings are unavailable the chunks are still stored (and
        FTS5-indexed) so keyword retrieval keeps working.
        """
        if not (self._available or self._fts_available) or not text.strip():
            return 0
        chunks = _chunk_document(text)
        if not chunks:
            return 0
        try:
            conn = self._connection()
            tags_json = json.dumps(tags) if tags else None
            created = _now_iso()
            embeddings = self._embed(chunks) if self._available else [None] * len(chunks)
            for chunk, emb in zip(chunks, embeddings):
                cur = conn.execute(
                    "INSERT INTO documents_data(source, text, collection, tags, created_at)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (source, chunk, collection, tags_json, created),
                )
                if emb is not None:
                    conn.execute(
                        "INSERT INTO documents_vec(rowid, embedding) VALUES (?, ?)",
                        (cur.lastrowid, emb.tobytes()),
                    )
            conn.commit()
            logger.debug("VecStore: indexed {} document chunk(s)", len(chunks))
            return len(chunks)
        except Exception:
            logger.exception("VecStore: add_documents failed")
            return 0

    def search_documents(
        self,
        query: str,
        k: int = 5,
        *,
        collection: str | None = "default",
        mode: str = "vec",
        tags: list[str] | None = None,
        since: str | None = None,
        caller: str | None = None,
    ) -> list[str]:
        """Return the top-k host-document chunks for *query* (best first)."""
        return [
            text for _source, text, _score in self.search_documents_scored(
                query, k=k, collection=collection, mode=mode,
                tags=tags, since=since, caller=caller,
            )
        ]

    def search_documents_scored(
        self,
        query: str,
        k: int = 5,
        *,
        collection: str | None = "default",
        mode: str = "vec",
        tags: list[str] | None = None,
        since: str | None = None,
        caller: str | None = None,
    ) -> list[tuple[str | None, str, float]]:
        """Top-k host-document chunks as ``(source, text, score)``, best first.

        Modes:
          - ``"vec"``     — semantic KNN; score is cosine distance (lower = closer).
          - ``"keyword"`` — FTS5/BM25; score is the BM25 rank value (lower = better).
            Works without sentence-transformers.
          - ``"hybrid"``  — reciprocal-rank fusion of both; score is the negated
            RRF value so lower = better, consistent with the other modes. Falls
            back to whichever side is available.

        Filters: ``collection`` (None = all), ``tags`` (all listed tags must be
        present), ``since`` (ISO timestamp; only chunks indexed at/after it).
        """
        rows = self._search_logged(
            query, k, collection=collection, mode=mode, tags=tags, since=since, caller=caller,
        )
        return [(source, text, score) for _id, source, text, score in rows]

    def search_documents_detailed(
        self,
        query: str,
        k: int = 5,
        *,
        collection: str | None = "default",
        mode: str = "vec",
        tags: list[str] | None = None,
        since: str | None = None,
        caller: str | None = None,
    ) -> list[dict[str, Any]]:
        """:meth:`search_documents_scored` with each chunk's metadata, best first.

        Each result is ``{"source", "text", "score", "tags", "collection",
        "created_at"}`` (``tags`` a list, empty when the chunk has none); the ranking
        and scores are exactly :meth:`search_documents_scored`'s.
        """
        rows = self._search_logged(
            query, k, collection=collection, mode=mode, tags=tags, since=since, caller=caller,
        )
        if not rows:
            return []
        try:
            ids = [row[0] for row in rows]
            marks = ",".join("?" * len(ids))
            meta = {
                r[0]: (r[1], r[2], r[3])
                for r in self._connection().execute(
                    f"SELECT id, tags, collection, created_at FROM documents_data"
                    f" WHERE id IN ({marks})",
                    ids,
                ).fetchall()
            }
        except Exception:
            logger.exception("VecStore: search_documents_detailed metadata lookup failed")
            return []
        out: list[dict[str, Any]] = []
        for doc_id, source, text, score in rows:
            tags_json, coll, created = meta.get(doc_id, (None, "default", None))
            try:
                tag_list: object = json.loads(tags_json) if tags_json else []
            except ValueError:
                tag_list = []
            out.append({
                "source": source, "text": text, "score": score,
                "tags": [str(t) for t in cast("list[object]", tag_list)] if isinstance(tag_list, list) else [],
                "collection": coll, "created_at": created,
            })
        return out

    def _search_logged(
        self,
        query: str,
        k: int,
        *,
        collection: str | None,
        mode: str,
        tags: list[str] | None,
        since: str | None,
        caller: str | None,
    ) -> list[tuple[int, str | None, str, float]]:
        """The shared body of the search methods: validate, search, log."""
        if mode not in ("vec", "keyword", "hybrid"):
            raise ValueError(f"unknown search mode {mode!r}")
        if not query.strip():
            return []
        try:
            results = self._search_document_rows(
                query, k, collection=collection, mode=mode, tags=tags, since=since,
            )
        except Exception:
            logger.exception("VecStore: search_documents_scored failed")
            return []
        self._log_retrieval(
            "documents", caller, query, k,
            [text for _id, _s, text, _d in results],
            mode=mode, collection=collection,
        )
        return results

    def _search_document_rows(
        self,
        query: str,
        k: int,
        *,
        collection: str | None,
        mode: str,
        tags: list[str] | None,
        since: str | None,
    ) -> list[tuple[int, str | None, str, float]]:
        """Ranked ``(id, source, text, score)`` rows for one search, best first."""
        vec_ok = self._available
        fts_ok = self._fts_available
        if mode == "vec" and not vec_ok:
            return []
        if mode == "keyword" and not fts_ok:
            return []
        if mode == "hybrid":
            if vec_ok and fts_ok:
                vec_rows = self._vec_documents(query, k, collection, tags, since)
                kw_rows = self._keyword_documents(query, k, collection, tags, since)
                return self._rrf_fuse_rows(vec_rows, kw_rows, k)
            mode = "vec" if vec_ok else "keyword"
            if mode == "vec" and not vec_ok:
                return []
            if mode == "keyword" and not fts_ok:
                return []
        if mode == "keyword":
            return self._keyword_documents(query, k, collection, tags, since)
        return self._vec_documents(query, k, collection, tags, since)

    def _doc_filter_sql(
        self, collection: str | None, tags: list[str] | None, since: str | None,
    ) -> tuple[str, list[Any]]:
        """WHERE-clause fragments (ANDed) + params for document metadata filters."""
        sql = ""
        params: list[Any] = []
        if collection is not None:
            sql += " AND d.collection = ?"
            params.append(collection)
        for tag in tags or ():
            sql += (
                " AND d.tags IS NOT NULL AND EXISTS "
                "(SELECT 1 FROM json_each(d.tags) WHERE json_each.value = ?)"
            )
            params.append(tag)
        if since is not None:
            sql += " AND d.created_at >= ?"
            params.append(since)
        return sql, params

    def _vec_documents(
        self,
        query: str,
        k: int,
        collection: str | None,
        tags: list[str] | None,
        since: str | None,
    ) -> list[tuple[int, str | None, str, float]]:
        """Semantic KNN rows as ``(id, source, text, distance)``, closest first."""
        conn = self._connection()
        total = conn.execute("SELECT count(*) FROM documents_data").fetchone()[0]
        if total == 0:
            return []
        filter_sql, filter_params = self._doc_filter_sql(collection, tags, since)
        in_scope = total
        if filter_sql:
            in_scope = conn.execute(
                f"SELECT count(*) FROM documents_data d WHERE 1=1{filter_sql}",
                filter_params,
            ).fetchone()[0]
            if in_scope == 0:
                return []
        emb = self._embed([query])[0]
        want = min(k, in_scope)
        # Metadata predicates filter *after* the KNN returns its k nearest
        # rows, so with mixed data a plain k would under-return. Over-fetch,
        # escalating to a full scan if needed (vec0 brute-forces either way;
        # only row materialization grows).
        knn_k = want if not filter_sql or in_scope == total else min(
            total, max(want * 4, 32)
        )
        while True:
            sql = f"""
                SELECT d.id, d.source, d.text, v.distance
                FROM documents_vec v
                JOIN documents_data d ON d.id = v.rowid
                WHERE v.embedding MATCH ?
                  AND k = ?{filter_sql}
                ORDER BY distance
            """
            rows = conn.execute(sql, [emb.tobytes(), knn_k, *filter_params]).fetchall()
            out = [(r[0], r[1], r[2], float(r[3])) for r in rows]
            if len(out) >= want or knn_k >= total:
                return out[:want]
            knn_k = total

    def _keyword_documents(
        self,
        query: str,
        k: int,
        collection: str | None,
        tags: list[str] | None,
        since: str | None,
    ) -> list[tuple[int, str | None, str, float]]:
        """FTS5/BM25 rows as ``(id, source, text, bm25)``, best first."""
        match = _fts_query(query)
        if not match:
            return []
        conn = self._connection()
        filter_sql, filter_params = self._doc_filter_sql(collection, tags, since)
        sql = f"""
            SELECT d.id, d.source, d.text, bm25(documents_fts) AS rank
            FROM documents_fts f
            JOIN documents_data d ON d.id = f.rowid
            WHERE documents_fts MATCH ?{filter_sql}
            ORDER BY rank
            LIMIT ?
        """
        rows = conn.execute(sql, [match, *filter_params, k]).fetchall()
        return [(r[0], r[1], r[2], float(r[3])) for r in rows]

    @staticmethod
    def _rrf_fuse(
        vec_rows: list[tuple[int, str | None, str, float]],
        kw_rows: list[tuple[int, str | None, str, float]],
        k: int,
    ) -> list[tuple[str | None, str, float]]:
        """Reciprocal-rank fusion. Returns ``(source, text, -rrf)`` best first."""
        return [
            (source, text, score)
            for _id, source, text, score in VecStore._rrf_fuse_rows(vec_rows, kw_rows, k)
        ]

    @staticmethod
    def _rrf_fuse_rows(
        vec_rows: list[tuple[int, str | None, str, float]],
        kw_rows: list[tuple[int, str | None, str, float]],
        k: int,
    ) -> list[tuple[int, str | None, str, float]]:
        """Reciprocal-rank fusion. Returns ``(id, source, text, -rrf)`` best first."""
        scores: dict[int, float] = {}
        rows_by_id: dict[int, tuple[str | None, str]] = {}
        for rank_list in (vec_rows, kw_rows):
            for rank, (doc_id, source, text, _score) in enumerate(rank_list):
                scores[doc_id] = scores.get(doc_id, 0.0) + 1.0 / (_RRF_K + rank + 1)
                rows_by_id.setdefault(doc_id, (source, text))
        ordered = sorted(scores.items(), key=lambda item: -item[1])[:k]
        return [
            (doc_id, rows_by_id[doc_id][0], rows_by_id[doc_id][1], -score)
            for doc_id, score in ordered
        ]

    @staticmethod
    def _scope_sql(collection: str | None, source: str | None) -> tuple[str, list[Any]]:
        """``WHERE`` clause + params selecting documents by collection and source."""
        clauses: list[str] = []
        params: list[Any] = []
        if collection is not None:
            clauses.append("collection = ?")
            params.append(collection)
        if source is not None:
            clauses.append("source = ?")
            params.append(source)
        return (" WHERE " + " AND ".join(clauses) if clauses else ""), params

    def count_documents(
        self, *, collection: str | None = "default", source: str | None = None,
    ) -> int:
        """Number of indexed document chunks. ``collection=None`` counts all
        collections; ``source`` counts only chunks added under that source."""
        if not (self._available or self._fts_available):
            return 0
        try:
            where, params = self._scope_sql(collection, source)
            row = self._connection().execute(
                f"SELECT count(*) FROM documents_data{where}", params,
            ).fetchone()
            return int(row[0])
        except Exception:
            logger.exception("VecStore: count_documents failed")
            return 0

    def document_sources(self, *, collection: str | None = None) -> dict[str, int]:
        """Chunk count per ``source`` (``collection=None``: across all collections).

        Chunks added without a source are not listed (they still count in
        :meth:`count_documents`).
        """
        if not (self._available or self._fts_available):
            return {}
        try:
            where, params = self._scope_sql(collection, None)
            where = (where + " AND" if where else " WHERE") + " source IS NOT NULL"
            rows = self._connection().execute(
                f"SELECT source, count(*) FROM documents_data{where}"
                " GROUP BY source ORDER BY source",
                params,
            ).fetchall()
            return {str(r[0]): int(r[1]) for r in rows}
        except Exception:
            logger.exception("VecStore: document_sources failed")
            return {}

    def clear_documents(
        self, *, collection: str | None = "default", source: str | None = None,
    ) -> None:
        """Delete indexed document chunks. ``collection=None`` clears all collections;
        ``source`` deletes only chunks added under that source."""
        if not (self._available or self._fts_available):
            return
        try:
            conn = self._connection()
            where, params = self._scope_sql(collection, source)
            if self._vec_loaded:
                # vec rows first, while the data rows still identify them.
                if where:
                    conn.execute(
                        "DELETE FROM documents_vec WHERE rowid IN "
                        f"(SELECT id FROM documents_data{where})",
                        params,
                    )
                else:
                    conn.execute("DELETE FROM documents_vec")
            conn.execute(f"DELETE FROM documents_data{where}", params)
            conn.commit()
        except Exception:
            logger.exception("VecStore: clear_documents failed")

    # ------------------------------------------------------------------
    # Meta + retrieval observability
    # ------------------------------------------------------------------

    def get_meta(self, key: str) -> str | None:
        """Read a value from the ``meta`` table (None when absent/unavailable)."""
        if not (self._available or self._fts_available):
            return None
        try:
            row = self._connection().execute(
                "SELECT value FROM meta WHERE key = ?", (key,)
            ).fetchone()
            return row[0] if row else None
        except Exception:
            logger.exception("VecStore: get_meta failed")
            return None

    def set_meta(self, key: str, value: str) -> None:
        """Write a key/value pair to the ``meta`` table."""
        if not (self._available or self._fts_available):
            return
        try:
            conn = self._connection()
            conn.execute(
                "INSERT INTO meta(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )
            conn.commit()
        except Exception:
            logger.exception("VecStore: set_meta failed")

    def recent_retrievals(self, limit: int = 20) -> list[dict[str, Any]]:
        """Most recent retrieval-log rows (empty unless ``log_retrievals``)."""
        if not (self._available or self._fts_available):
            return []
        try:
            rows = self._connection().execute(
                "SELECT ts, store, caller, query, k, mode, collection, results"
                " FROM retrieval_log ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [
                {
                    "ts": r[0], "store": r[1], "caller": r[2], "query": r[3],
                    "k": r[4], "mode": r[5], "collection": r[6],
                    "results": json.loads(r[7]) if r[7] else [],
                }
                for r in rows
            ]
        except Exception:
            logger.exception("VecStore: recent_retrievals failed")
            return []

    def _log_retrieval(
        self,
        store: str,
        caller: str | None,
        query: str,
        k: int,
        results: list[str],
        *,
        mode: str | None = None,
        collection: str | None = None,
    ) -> None:
        if not self._log_retrievals:
            return
        try:
            conn = self._connection()
            conn.execute(
                "INSERT INTO retrieval_log(ts, store, caller, query, k, mode,"
                " collection, results) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    _now_iso(), store, caller, query, k, mode, collection,
                    json.dumps([r[:200] for r in results]),
                ),
            )
            conn.commit()
        except Exception:
            logger.exception("VecStore: retrieval logging failed")

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _try_init(self) -> bool:
        vec_importable = True
        embed_importable = True
        try:
            import sqlite_vec  # noqa: F401  # pyright: ignore[reportUnusedImport, reportMissingTypeStubs]
        except ImportError:
            vec_importable = False
        if self._embedder is not None:
            embed_importable = bool(getattr(self._embedder, "available", True))
        else:
            try:
                from sentence_transformers import (
                    SentenceTransformer,  # noqa: F401  # pyright: ignore[reportUnusedImport]
                )
            except ImportError:
                embed_importable = False
        if not (vec_importable and embed_importable):
            logger.info(
                "VecStore: sqlite-vec or sentence-transformers not installed; "
                "semantic search disabled (install moeka[vec] to enable; "
                "keyword search over documents stays available)"
            )
        try:
            conn = self._connection()
            if self._read_only:
                self._fts_available = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE name = 'documents_fts'"
                ).fetchone() is not None
            else:
                self._ensure_schema(conn)
        except Exception as exc:
            logger.exception("VecStore: failed to open vec.db")
            self.init_error = exc
            return False
        return vec_importable and embed_importable and self._vec_loaded

    def _connection(self) -> sqlite3.Connection:
        if self._conn is None and self._read_only:
            from urllib.parse import quote

            conn = sqlite3.connect(
                f"file:{quote(str(self._db_path))}?mode=ro", uri=True,
                check_same_thread=False, timeout=30.0,
            )
            conn.row_factory = sqlite3.Row
            with suppress(sqlite3.DatabaseError):
                conn.execute("PRAGMA busy_timeout=10000")
                conn.execute("PRAGMA query_only=ON")
            try:
                import sqlite_vec  # pyright: ignore[reportMissingTypeStubs]

                conn.enable_load_extension(True)
                try:
                    sqlite_vec.load(conn)
                finally:
                    conn.enable_load_extension(False)
                self._vec_loaded = True
            except (ImportError, AttributeError, sqlite3.Error):
                self._vec_loaded = False
            self._conn = conn
        if self._conn is None:
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
            # timeout + busy_timeout + WAL mirror SessionManager._conn() in
            # nanobot/session/manager.py, which had them from the start. This
            # opened with check_same_thread=False and *no* pragmas and no lock,
            # so a concurrent writer raised "database is locked" immediately
            # instead of waiting — and because every query here is wrapped in a
            # catch-all that returns [], a locked database was indistinguishable
            # from "no results", i.e. silently empty RAG context.
            conn = sqlite3.connect(
                str(self._db_path), check_same_thread=False, timeout=30.0,
            )
            conn.row_factory = sqlite3.Row
            with suppress(sqlite3.DatabaseError):
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA busy_timeout=10000")
            try:
                import sqlite_vec  # pyright: ignore[reportMissingTypeStubs]

                # sqlite_vec.load() calls conn.load_extension() directly, which
                # raises OperationalError("not authorized") unless extension
                # loading is enabled first. Python 3.12 / SQLite 3.45 happened to
                # permit it; 3.13 / SQLite 3.50 does not, so the vec store
                # silently reported available=False on newer runtimes — and
                # upstream's CI matrix includes 3.14. Re-disabled immediately:
                # leaving extension loading on widens the attack surface of every
                # subsequent query on this connection.
                conn.enable_load_extension(True)
                try:
                    sqlite_vec.load(conn)
                finally:
                    conn.enable_load_extension(False)
                self._vec_loaded = True
            except (ImportError, AttributeError):
                # AttributeError: some Python builds ship without extension
                # support, in which case keyword search still works.
                self._vec_loaded = False
            self._conn = conn
        return self._conn

    def close(self) -> None:
        """Checkpoint the WAL and release the connection.

        There was no teardown path at all: no close(), no __exit__, no __del__.
        MoekaCore.cleanup() rmtree's its workspace while leaving this connection
        and a SentenceTransformer alive, so a host creating many scoped cores
        leaked both per core. The visible symptom on jifan was a **13 MB
        vec.db-wal against a 1.7 MB database**, orphaned since 2026-05-15 by a
        process that exited without ever checkpointing.

        Idempotent, and safe on a store that never opened a connection.
        """
        conn, self._conn = self._conn, None
        if conn is None:
            return
        try:
            if not self._read_only:
                with suppress(sqlite3.Error):
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            with suppress(sqlite3.Error):
                conn.close()

    def __enter__(self) -> "VecStore":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def _ensure_schema(self, conn: sqlite3.Connection) -> None:
        if self._vec_loaded:
            dim = int(self.get_meta_raw(conn, "embedding_dim") or _EMBEDDING_DIM)
            conn.executescript(f"""
                CREATE TABLE IF NOT EXISTS memory_chunks_data (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    text TEXT NOT NULL
                );
                CREATE VIRTUAL TABLE IF NOT EXISTS memory_chunks_vec
                    USING vec0(embedding FLOAT[{dim}]);

                CREATE TABLE IF NOT EXISTS history_entries_data (
                    id INTEGER PRIMARY KEY,
                    text TEXT NOT NULL
                );
                CREATE VIRTUAL TABLE IF NOT EXISTS history_entries_vec
                    USING vec0(embedding FLOAT[{dim}]);

                CREATE TABLE IF NOT EXISTS skills_data (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    text TEXT NOT NULL
                );
                CREATE VIRTUAL TABLE IF NOT EXISTS skills_vec
                    USING vec0(embedding FLOAT[{dim}]);
            """)
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS documents_data (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source TEXT,
                text TEXT NOT NULL,
                collection TEXT NOT NULL DEFAULT 'default'
            );
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS capability_embeddings (
                sha256 TEXT NOT NULL,
                model TEXT NOT NULL,
                vector BLOB NOT NULL,
                PRIMARY KEY (sha256, model)
            );
            CREATE TABLE IF NOT EXISTS retrieval_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                store TEXT NOT NULL,
                caller TEXT,
                query TEXT NOT NULL,
                k INTEGER NOT NULL,
                mode TEXT,
                collection TEXT,
                results TEXT
            );
        """)
        if self._vec_loaded:
            dim = int(self.get_meta_raw(conn, "embedding_dim") or _EMBEDDING_DIM)
            conn.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS documents_vec"
                f" USING vec0(embedding FLOAT[{dim}])"
            )

        # Versioned column migrations (idempotent; ADD COLUMN with a constant
        # default is metadata-only, safe on live dbs).
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version < _SCHEMA_VERSION:
            cols = {row[1] for row in conn.execute("PRAGMA table_info(documents_data)")}
            if "collection" not in cols:
                conn.execute(
                    "ALTER TABLE documents_data "
                    "ADD COLUMN collection TEXT NOT NULL DEFAULT 'default'"
                )
            if "tags" not in cols:
                conn.execute("ALTER TABLE documents_data ADD COLUMN tags TEXT")
            if "created_at" not in cols:
                conn.execute("ALTER TABLE documents_data ADD COLUMN created_at TEXT")
            conn.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")

        # FTS5 keyword index over documents, kept in sync by triggers.
        try:
            fts_existed = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name = 'documents_fts'"
            ).fetchone() is not None
            conn.executescript("""
                CREATE VIRTUAL TABLE IF NOT EXISTS documents_fts USING fts5(
                    text, content='documents_data', content_rowid='id'
                );
                CREATE TRIGGER IF NOT EXISTS documents_fts_ai
                AFTER INSERT ON documents_data BEGIN
                    INSERT INTO documents_fts(rowid, text) VALUES (new.id, new.text);
                END;
                CREATE TRIGGER IF NOT EXISTS documents_fts_ad
                AFTER DELETE ON documents_data BEGIN
                    INSERT INTO documents_fts(documents_fts, rowid, text)
                        VALUES ('delete', old.id, old.text);
                END;
                CREATE TRIGGER IF NOT EXISTS documents_fts_au
                AFTER UPDATE OF text ON documents_data BEGIN
                    INSERT INTO documents_fts(documents_fts, rowid, text)
                        VALUES ('delete', old.id, old.text);
                    INSERT INTO documents_fts(rowid, text) VALUES (new.id, new.text);
                END;
            """)
            # Backfill rows indexed before the FTS table existed. External-
            # content tables read through to documents_data on SELECT, so the
            # only reliable way to (re)build the actual index is the FTS5
            # 'rebuild' command — run it exactly once, on first creation.
            if not fts_existed:
                conn.execute(
                    "INSERT INTO documents_fts(documents_fts) VALUES ('rebuild')"
                )
            self._fts_available = True
        except sqlite3.OperationalError:
            logger.info("VecStore: FTS5 unavailable; keyword search disabled")
            self._fts_available = False

        conn.commit()

    @staticmethod
    def get_meta_raw(conn: sqlite3.Connection, key: str) -> str | None:
        """Meta lookup usable during schema setup (tolerates a missing table)."""
        try:
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
            return row[0] if row else None
        except sqlite3.OperationalError:
            return None

    def _embed(self, texts: list[str]) -> list[np.ndarray]:
        """Embed *texts*, adding one usage row per call (spec 010 FR-003, fail-open)."""
        from nanobot.llm_usage.side_calls import now_ms, record_side_call

        started = now_ms()
        ok = False
        try:
            vectors = self._embed_unmetered(texts)
            ok = True
            return vectors
        except ImportError:
            started = -1  # no backend: nothing was called, nothing to record
            raise
        finally:
            if started >= 0:
                embedder = self._embedder
                provider = str(getattr(embedder, "provider", None) or "local")
                local = provider == "local"
                record_side_call(
                    "embedding",
                    provider=provider,
                    model=self._model_name,
                    started_at_ms=started,
                    duration_ms=now_ms() - started,
                    ok=ok,
                    key_fp=getattr(embedder, "key_fp", None),
                    units=len(texts),
                    unit="texts",
                    tier="local" if local else getattr(embedder, "tier", None),
                    cost_usd=0.0 if local else None,
                    data_dir=self._usage_data_dir,
                )

    def _embed_unmetered(self, texts: list[str]) -> list[np.ndarray]:
        if self._embedder is not None:
            vectors = list(self._embedder.embed(texts))
            if not self._embed_dim_checked and vectors:
                self._check_embedding_dim(len(vectors[0]))
            return vectors
        if self._model is None:
            from sentence_transformers import SentenceTransformer

            logger.debug("VecStore: loading embedding model {}", self._model_name)
            self._model = SentenceTransformer(self._model_name)
        import numpy as np

        result = self._model.encode(texts, convert_to_numpy=True, normalize_embeddings=True)
        # encode() may return a single array when texts has one element
        if result.ndim == 1:
            vectors = [result.astype(np.float32)]
        else:
            vectors = [row.astype(np.float32) for row in result]
        if not self._embed_dim_checked and vectors:
            self._check_embedding_dim(len(vectors[0]))
        return vectors

    def _check_embedding_dim(self, dim: int) -> None:
        """Detect a model/dimension change and rebuild vec tables when needed.

        The ``meta`` table records which embedding model produced the stored
        vectors. On mismatch the vec tables are recreated at the new dimension
        and re-embedded from their text rows — embeddings are a rebuildable
        cache; the text is the source of truth.
        """
        self._embed_dim_checked = True
        try:
            conn = self._connection()
            stored_model = self.get_meta_raw(conn, "embedding_model")
            stored_dim = self.get_meta_raw(conn, "embedding_dim")
            if stored_model == self._model_name and stored_dim == str(dim):
                return
            if stored_model is None and stored_dim is None:
                # Fresh db (or first run after upgrade): record, and fix the
                # table dim if the default differs from the model's.
                if dim != self._table_dim(conn):
                    self._rebuild_vec_tables(conn, dim)
                self._record_embedding_meta(conn, dim)
                return
            logger.info(
                "VecStore: embedding model changed ({} -> {}); rebuilding vectors",
                stored_model, self._model_name,
            )
            self._rebuild_vec_tables(conn, dim)
            self._record_embedding_meta(conn, dim)
        except Exception:
            logger.exception("VecStore: embedding dimension check failed")

    def _table_dim(self, conn: sqlite3.Connection) -> int:
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'documents_vec'"
        ).fetchone()
        if row and row[0]:
            match = re.search(r"FLOAT\[(\d+)\]", row[0])
            if match:
                return int(match.group(1))
        return _EMBEDDING_DIM

    def _record_embedding_meta(self, conn: sqlite3.Connection, dim: int) -> None:
        for key, value in (("embedding_model", self._model_name), ("embedding_dim", str(dim))):
            conn.execute(
                "INSERT INTO meta(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )
        conn.commit()

    def _rebuild_vec_tables(self, conn: sqlite3.Connection, dim: int) -> None:
        """Recreate all vec virtual tables at *dim* and re-embed stored text."""
        for store in _VEC_STORES:
            conn.execute(f"DROP TABLE IF EXISTS {store}_vec")
            conn.execute(
                f"CREATE VIRTUAL TABLE {store}_vec USING vec0(embedding FLOAT[{dim}])"
            )
        conn.commit()
        for store in _VEC_STORES:
            rows = conn.execute(f"SELECT id, text FROM {store}_data ORDER BY id").fetchall()
            if not rows:
                continue
            texts = [r[1] for r in rows]
            embeddings = self._embed(texts)
            for (row_id, _text), emb in zip(rows, embeddings):
                conn.execute(
                    f"INSERT INTO {store}_vec(rowid, embedding) VALUES (?, ?)",
                    (row_id, emb.tobytes()),
                )
            logger.info("VecStore: re-embedded {} row(s) in {}", len(rows), store)
        conn.commit()
