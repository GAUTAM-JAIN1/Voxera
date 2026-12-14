"""
Unified Hybrid RAG engine for Voxera (BM25 + Cosine vector similarity).

Used identically for ALL catalog sizes (<40 and >40 items — no <=40 prompt-only bypass).
Indexes catalog items, agent policies, FAQs, and uploaded knowledge documents into
`KnowledgeChunk` (PostgreSQL tsvector + JSON/pgvector in Neon, with in-memory/SQLite
BM25 + cosine fallback for local/tests).

Zero heavy ML dependencies (no torch / sentence-transformers) so Render 512MB RAM
stays safe and retrieval runs in <2ms on the live voice hot path.
"""
from __future__ import annotations

import hashlib
import logging
import math
import re
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence

from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.models import KnowledgeChunk
from backend.services.entity_resolver import _PHONETIC_OR_DEVANAGARI_MAP

logger = logging.getLogger("voxera.knowledge_rag")

EMBED_DIM = 128
CACHE_TTL_SECONDS = 300.0
CHUNK_SIZE_CHARS = 520
CHUNK_OVERLAP_CHARS = 80
MIN_ITEM_SCORE = 0.14
MIN_POLICY_SCORE = 0.18

_PARAPHRASE_SYNONYMS: Dict[str, tuple[str, ...]] = {
    "cancel": ("cancellation", "abort", "radd", "stop"),
    "refund": ("money", "wapas", "return", "paise"),
    "parking": ("park", "gaadi", "vehicle", "car", "bike"),
    "timing": ("hours", "open", "close", "kab", "time"),
    "delivery": ("deliver", "parcel", "shipping", "bhejna", "home"),
    "price": ("rate", "cost", "fee", "charges", "kitna"),
    "discount": ("offer", "chhoot", "concession", "free"),
    "appointment": ("booking", "slot", "schedule", "book"),
}
_SYNONYM_INDEX: Dict[str, str] = {
    syn: canon for canon, syns in _PARAPHRASE_SYNONYMS.items() for syn in (canon, *syns)
}

_PUNCT_RE = re.compile(r"[^\w\s]", re.UNICODE)
_WS_RE = re.compile(r"\s+")


@dataclass
class IndexedChunk:
    id: str
    agent_id: str
    source_type: str  # catalog_item | policy | faq | document
    source_id: Optional[str]
    title: str
    content: str
    metadata: Dict[str, Any] = field(default_factory=dict)
    embedding: List[float] = field(default_factory=list)
    tokens: List[str] = field(default_factory=list)


@dataclass
class RetrievedKnowledge:
    items: List[IndexedChunk] = field(default_factory=list)
    policies: List[IndexedChunk] = field(default_factory=list)
    total_indexed: int = 0


_RAG_CACHE: Dict[str, tuple[List[IndexedChunk], float]] = {}


def invalidate_rag_cache(agent_id: str) -> None:
    _RAG_CACHE.pop(agent_id, None)


def _normalize_text(raw: str) -> str:
    txt = (raw or "").lower()
    for k, v in _PHONETIC_OR_DEVANAGARI_MAP.items():
        if k in txt:
            txt = txt.replace(k, f" {v} ")
    txt = _PUNCT_RE.sub(" ", txt)
    return _WS_RE.sub(" ", txt).strip()


def tokenize(raw: str) -> List[str]:
    norm = _normalize_text(raw)
    if not norm:
        return []
    out: List[str] = []
    for tok in norm.split(" "):
        if len(tok) > 1:
            base = tok[:-1] if len(tok) > 3 and tok.endswith("s") and not tok.endswith("ss") else tok
            out.append(base)
            canon = _SYNONYM_INDEX.get(base)
            if canon and canon != base:
                out.append(canon)
    return out


def embed_text(raw: str) -> List[float]:
    """Deterministic 128-dim normalized token + character-trigram hash embedding (<0.2ms)."""
    vec = [0.0] * EMBED_DIM
    norm = _normalize_text(raw)
    if not norm:
        return vec
    tokens = norm.split(" ")
    features: List[tuple[str, float]] = []
    for tok in tokens:
        if tok:
            features.append((f"w:{tok}", 2.0))
            if len(tok) >= 3:
                padded = f"#{tok}#"
                for i in range(len(padded) - 2):
                    features.append((f"g:{padded[i:i+3]}", 1.0))
    for feat, weight in features:
        digest = hashlib.blake2b(feat.encode("utf-8"), digest_size=8).digest()
        idx = int.from_bytes(digest[:4], "little") % EMBED_DIM
        sign = 1.0 if (digest[4] & 1) == 0 else -1.0
        vec[idx] += sign * weight
    mag = math.sqrt(sum(x * x for x in vec))
    if mag > 0.0:
        inv = 1.0 / mag
        vec = [round(x * inv, 6) for x in vec]
    return vec


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    return max(0.0, float(dot))


def _chunk_document_text(content: str, *, chunk_size: int = CHUNK_SIZE_CHARS, overlap: int = CHUNK_OVERLAP_CHARS) -> List[str]:
    cleaned = (content or "").strip()
    if not cleaned:
        return []
    if len(cleaned) <= chunk_size:
        return [cleaned]
    chunks: List[str] = []
    paragraphs = [p.strip() for p in re.split(r"\n{2,}", cleaned) if p.strip()]
    buf = ""
    for para in paragraphs:
        if len(buf) + len(para) + 2 <= chunk_size:
            buf = f"{buf}\n\n{para}".strip() if buf else para
        else:
            if buf:
                chunks.append(buf)
            if len(para) <= chunk_size:
                buf = para
            else:
                # Split long paragraph by sentences or sliding window
                start = 0
                while start < len(para):
                    end = min(len(para), start + chunk_size)
                    chunks.append(para[start:end].strip())
                    if end >= len(para):
                        break
                    start = max(start + 1, end - overlap)
                buf = ""
    if buf:
        chunks.append(buf)
    return chunks


def _format_catalog_chunk(item: Any) -> tuple[str, str, Dict[str, Any]]:
    name = getattr(item, "name", "") or ""
    category = getattr(item, "category", "") or ""
    price = getattr(item, "price", 0)
    in_stock = bool(getattr(item, "in_stock", True))
    variants = list(getattr(item, "variants", None) or [])
    aliases = list(getattr(item, "aliases", None) or [])

    var_str = ""
    if variants:
        pairs = [f"{v.get('label')} ₹{v.get('price')}" for v in variants if isinstance(v, dict)]
        if pairs:
            var_str = " | Variants: " + ", ".join(pairs)
    alias_str = f" | Aliases: {', '.join(aliases)}" if aliases else ""
    stock_str = "" if in_stock else " [OUT OF STOCK]"
    cat_str = f"[{category}] " if category else ""
    content = f"{cat_str}{name} — ₹{price}{var_str}{alias_str}{stock_str}".strip()
    meta = {
        "item_id": str(getattr(item, "id", "") or ""),
        "name": name,
        "category": category,
        "price": str(price),
        "in_stock": in_stock,
        "variants": variants,
    }
    return name, content, meta


def _build_chunks(
    agent_id: str,
    catalog_items: Sequence[Any],
    policies: Sequence[Any],
    knowledge_docs: Sequence[Dict[str, str]],
) -> List[IndexedChunk]:
    chunks: List[IndexedChunk] = []

    for idx, item in enumerate(catalog_items):
        title, content, meta = _format_catalog_chunk(item)
        item_id = str(getattr(item, "id", "") or f"item-{idx}")
        chunks.append(IndexedChunk(
            id=f"{agent_id}:item:{item_id}",
            agent_id=agent_id,
            source_type="catalog_item",
            source_id=item_id,
            title=title[:255],
            content=content,
            metadata=meta,
            embedding=embed_text(content),
            tokens=tokenize(content),
        ))

    for idx, pol in enumerate(policies):
        rule_text = getattr(pol, "rule_text", None) or (pol.get("rule_text") if isinstance(pol, dict) else str(pol))
        if not rule_text:
            continue
        category = getattr(pol, "category", None) or (pol.get("category") if isinstance(pol, dict) else "general")
        layer = getattr(pol, "layer", None) or (pol.get("layer") if isinstance(pol, dict) else "policy")
        pol_id = str(getattr(pol, "id", "") or f"pol-{idx}")
        content = f"[{layer}/{category}] {rule_text}".strip()
        chunks.append(IndexedChunk(
            id=f"{agent_id}:pol:{pol_id}",
            agent_id=agent_id,
            source_type="policy",
            source_id=pol_id,
            title=f"Policy: {category}"[:255],
            content=content,
            metadata={"layer": layer, "category": category},
            embedding=embed_text(content),
            tokens=tokenize(content),
        ))

    for d_idx, doc in enumerate(knowledge_docs or []):
        if not isinstance(doc, dict):
            continue
        filename = str(doc.get("filename") or f"doc-{d_idx}")[:120]
        doc_type = str(doc.get("doc_type") or "document")
        if doc_type not in ("policy", "faq", "document", "general", "catalog"):
            doc_type = "document"
        source_type = "faq" if doc_type == "faq" else ("policy" if doc_type == "policy" else "document")
        body = str(doc.get("content") or doc.get("extracted_text") or "").strip()
        for c_idx, part in enumerate(_chunk_document_text(body)):
            full_text = f"[{filename}] {part}"
            chunks.append(IndexedChunk(
                id=f"{agent_id}:doc:{d_idx}:{c_idx}",
                agent_id=agent_id,
                source_type=source_type,
                source_id=filename,
                title=filename[:255],
                content=full_text,
                metadata={"filename": filename, "doc_type": doc_type, "chunk_index": c_idx},
                embedding=embed_text(full_text),
                tokens=tokenize(full_text),
            ))

    return chunks


async def index_agent_knowledge(
    db: Optional[AsyncSession],
    agent_id: str,
    owner_id: Optional[str],
    catalog_items: Sequence[Any],
    policies: Sequence[Any] = (),
    knowledge_docs: Sequence[Dict[str, str]] = (),
) -> int:
    """Indexes ALL catalog items, policies, FAQs, and uploaded docs into KnowledgeChunk + RAM cache."""
    chunks = _build_chunks(agent_id, catalog_items, policies, knowledge_docs)
    _RAG_CACHE[agent_id] = (chunks, time.monotonic() + CACHE_TTL_SECONDS)

    if db is not None:
        await db.execute(delete(KnowledgeChunk).where(KnowledgeChunk.agent_id == agent_id))
        for c in chunks:
            db.add(KnowledgeChunk(
                agent_id=agent_id,
                owner_id=owner_id,
                source_type=c.source_type,
                source_id=c.source_id,
                title=c.title,
                content=c.content,
                metadata_json=c.metadata,
                embedding=c.embedding,
            ))
        await db.commit()
    logger.info("Indexed %d knowledge chunks for agent %s", len(chunks), agent_id)
    return len(chunks)


def ensure_snapshot_indexed(snapshot: Any, knowledge_docs: Sequence[Dict[str, str]] = ()) -> List[IndexedChunk]:
    """Ensures an AgentCatalogSnapshot is indexed in RAM cache (used on warm turns & unit tests)."""
    agent_id = getattr(snapshot, "agent_id", "") or ""
    entry = _RAG_CACHE.get(agent_id)
    if entry is not None and time.monotonic() < entry[1]:
        return entry[0]
    items = getattr(snapshot, "items", None) or []
    policies = getattr(snapshot, "policies", None) or []
    chunks = _build_chunks(agent_id, items, policies, knowledge_docs)
    _RAG_CACHE[agent_id] = (chunks, time.monotonic() + CACHE_TTL_SECONDS)
    return chunks


def _bm25_scores(query_tokens: List[str], docs: List[IndexedChunk], k1: float = 1.5, b: float = 0.75) -> List[float]:
    n_docs = len(docs)
    if n_docs == 0 or not query_tokens:
        return [0.0] * n_docs
    avgdl = sum(len(d.tokens) for d in docs) / max(1, n_docs)
    avgdl = max(avgdl, 1.0)
    df: Dict[str, int] = {}
    for qt in set(query_tokens):
        df[qt] = sum(1 for d in docs if qt in d.tokens)

    scores: List[float] = []
    for d in docs:
        dl = len(d.tokens)
        tf_map: Dict[str, int] = {}
        for t in d.tokens:
            tf_map[t] = tf_map.get(t, 0) + 1
        s = 0.0
        for qt in query_tokens:
            tf = tf_map.get(qt, 0)
            if tf == 0:
                continue
            idf = math.log((n_docs - df[qt] + 0.5) / (df[qt] + 0.5) + 1.0)
            denom = tf + k1 * (1.0 - b + b * (dl / avgdl))
            s += idf * ((tf * (k1 + 1.0)) / max(denom, 1e-6))
        scores.append(s)
    max_s = max(scores) if scores else 0.0
    if max_s > 0.0:
        return [s / max_s for s in scores]
    return scores


def _rank_chunks(
    query: str,
    chunks: List[IndexedChunk],
    top_k: int,
    *,
    min_score: float = MIN_POLICY_SCORE,
) -> List[IndexedChunk]:
    if not chunks or top_k <= 0 or not (query or "").strip():
        return []
    q_tokens = tokenize(query)
    if not q_tokens:
        return []
    q_vec = embed_text(query)
    bm25 = _bm25_scores(q_tokens, chunks)
    scored: List[tuple[float, int, IndexedChunk]] = []
    for idx, ch in enumerate(chunks):
        cos = cosine_similarity(q_vec, ch.embedding)
        hybrid = 0.55 * bm25[idx] + 0.45 * cos
        # Filter out zero/noise matches so unrelated queries never inject irrelevant policies or FAQs
        if hybrid < min_score:
            continue
        if bm25[idx] <= 0.0 and cos < 0.25:
            continue
        scored.append((hybrid, idx, ch))
    scored.sort(key=lambda t: (t[0], -t[1]), reverse=True)
    return [ch for _sc, _idx, ch in scored[:top_k]]


async def _load_chunks_from_db(db: AsyncSession, agent_id: str, query: str) -> List[IndexedChunk]:
    dialect = db.bind.dialect.name if db.bind is not None else "sqlite"
    rows: Sequence[KnowledgeChunk] = []
    if dialect == "postgresql" and query.strip():
        try:
            # Use PostgreSQL tsvector pre-rank when available, falling back to full load
            stmt = text(
                "SELECT id, agent_id, source_type, source_id, title, content, metadata_json, embedding "
                "FROM knowledge_chunks WHERE agent_id = :aid "
                "ORDER BY ts_rank(to_tsvector('simple', content), plainto_tsquery('simple', :q)) DESC LIMIT 120"
            )
            res = await db.execute(stmt, {"aid": agent_id, "q": _normalize_text(query) or query})
            raw_rows = res.mappings().all()
            if raw_rows:
                loaded = [
                    IndexedChunk(
                        id=str(r["id"]),
                        agent_id=str(r["agent_id"]),
                        source_type=str(r["source_type"]),
                        source_id=r["source_id"],
                        title=str(r["title"] or ""),
                        content=str(r["content"] or ""),
                        metadata=dict(r["metadata_json"] or {}),
                        embedding=list(r["embedding"] or embed_text(str(r["content"] or ""))),
                        tokens=tokenize(str(r["content"] or "")),
                    )
                    for r in raw_rows
                ]
                return loaded
        except Exception as exc:  # noqa: BLE001
            logger.debug("PostgreSQL tsvector query fallback (%s); loading rows normally", type(exc).__name__)

    rows = (await db.execute(select(KnowledgeChunk).where(KnowledgeChunk.agent_id == agent_id))).scalars().all()
    loaded = [
        IndexedChunk(
            id=r.id,
            agent_id=r.agent_id,
            source_type=r.source_type,
            source_id=r.source_id,
            title=r.title,
            content=r.content,
            metadata=dict(r.metadata_json or {}),
            embedding=list(r.embedding or embed_text(r.content)),
            tokens=tokenize(r.content),
        )
        for r in rows
    ]
    if loaded:
        _RAG_CACHE[agent_id] = (loaded, time.monotonic() + CACHE_TTL_SECONDS)
    return loaded


def retrieve_from_chunks(
    chunks: List[IndexedChunk],
    query: str,
    *,
    top_items: int = 10,
    top_policies: int = 4,
) -> RetrievedKnowledge:
    item_chunks = [c for c in chunks if c.source_type == "catalog_item"]
    policy_chunks = [c for c in chunks if c.source_type != "catalog_item"]
    return RetrievedKnowledge(
        items=_rank_chunks(query, item_chunks, top_items, min_score=MIN_ITEM_SCORE),
        policies=_rank_chunks(query, policy_chunks, top_policies, min_score=MIN_POLICY_SCORE),
        total_indexed=len(chunks),
    )


async def retrieve_relevant_knowledge(
    agent_id: str,
    query: str,
    *,
    db: Optional[AsyncSession] = None,
    snapshot: Any = None,
    top_items: int = 10,
    top_policies: int = 4,
) -> RetrievedKnowledge:
    """
    Unified Hybrid RAG retrieval for ALL catalog sizes (<40 and >40 items).
    Returns top relevant catalog items + policy/FAQ chunks for the current turn.
    """
    entry = _RAG_CACHE.get(agent_id)
    chunks: List[IndexedChunk] = []
    if entry is not None and time.monotonic() < entry[1]:
        chunks = entry[0]
    elif db is not None:
        chunks = await _load_chunks_from_db(db, agent_id, query)

    if not chunks and snapshot is not None:
        chunks = ensure_snapshot_indexed(snapshot)

    return retrieve_from_chunks(chunks, query, top_items=top_items, top_policies=top_policies)
