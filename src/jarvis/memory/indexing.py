from __future__ import annotations

import hashlib
import re
import unicodedata
from functools import lru_cache

import numpy as np

EMBEDDING_DIM = 384
_TOKEN_RE = re.compile(r"[a-z0-9_]+")
_STOP_WORDS = frozenset(
    {
        "de",
        "la",
        "el",
        "en",
        "y",
        "a",
        "los",
        "las",
        "del",
        "se",
        "un",
        "una",
        "por",
        "con",
        "para",
        "que",
        "es",
        "al",
        "lo",
        "como",
        "su",
        "sus",
        "the",
        "and",
        "for",
        "with",
        "from",
        "that",
        "this",
        "are",
        "was",
    }
)


def fold_accents(text: str) -> str:
    """Normalizes Unicode accents/diacritics to ASCII lowercase for robust Spanish/English matching."""
    if not text:
        return ""
    decomposed = unicodedata.normalize("NFKD", text.lower())
    return "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")


def tokenize_normalized(text: str, *, drop_stopwords: bool = True) -> list[str]:
    """Accent-folded tokenizer with optional stopword filtering (falls back to all tokens if empty)."""
    raw_tokens = _TOKEN_RE.findall(fold_accents(text))
    if not raw_tokens or not drop_stopwords:
        return raw_tokens
    filtered = [t for t in raw_tokens if len(t) >= 2 and t not in _STOP_WORDS]
    return filtered or raw_tokens


@lru_cache(maxsize=4096)
def _hash_feature(feature: str, dim: int) -> tuple[int, float]:
    h = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
    val = int.from_bytes(h, "little")
    return val % dim, (1.0 if ((val >> 8) & 1) == 0 else -1.0)


@lru_cache(maxsize=2048)
def _cached_hash_embedding(text: str, dim: int) -> bytes:
    vec = np.zeros(dim, dtype=np.float32)
    tokens = tokenize_normalized(text, drop_stopwords=True)
    if not tokens:
        return vec.tobytes()

    for idx_tok, tok in enumerate(tokens):
        idx, sign = _hash_feature(f"w:{tok}", dim)
        vec[idx] += sign * 1.6
        if idx_tok + 1 < len(tokens):
            b_idx, b_sign = _hash_feature(f"b:{tok}_{tokens[idx_tok + 1]}", dim)
            vec[b_idx] += b_sign * 0.9
        if len(tok) >= 4:
            for i in range(len(tok) - 2):
                t_idx, t_sign = _hash_feature(f"t:{tok[i : i + 3]}", dim)
                vec[t_idx] += t_sign * 0.42

    norm = float(np.linalg.norm(vec))
    if norm > 1e-8:
        vec /= norm
    return vec.tobytes()


def local_hash_embedding(text: str, dim: int = EMBEDDING_DIM) -> bytes:
    """
    Deterministic, 100%-offline L2-normalized dense float32 vector embedding (384 dims)
    using accent-folded signed token, bigram, and char-trigram feature hashing over NumPy.
    """
    return _cached_hash_embedding(text or "", int(dim))


def cosine_from_blobs(query_blob: bytes, doc_blob: bytes) -> float:
    q = np.frombuffer(query_blob, dtype=np.float32)
    d = np.frombuffer(doc_blob, dtype=np.float32)
    if q.shape != d.shape or q.size == 0:
        return 0.0
    return float(np.dot(q, d))


def batch_cosine_scores(query_blob: bytes, doc_matrix: np.ndarray) -> np.ndarray:
    """Single BLAS matrix-vector product for all document embeddings."""
    if doc_matrix.size == 0:
        return np.empty(0, dtype=np.float32)
    q = np.frombuffer(query_blob, dtype=np.float32)
    if doc_matrix.ndim != 2 or doc_matrix.shape[1] != q.size:
        return np.zeros(doc_matrix.shape[0], dtype=np.float32)
    return doc_matrix @ q
