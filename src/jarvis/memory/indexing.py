from __future__ import annotations

import hashlib
import re

import numpy as np

EMBEDDING_DIM = 384
_TOKEN_RE = re.compile(r"[a-záéíóúñ0-9_]+", re.IGNORECASE)


def local_hash_embedding(text: str, dim: int = EMBEDDING_DIM) -> bytes:
    """
    Deterministic, 100%-offline L2-normalized dense float32 vector embedding (384 dims)
    using signed token + char-trigram feature hashing over NumPy.
    """
    vec = np.zeros(dim, dtype=np.float32)
    tokens = _TOKEN_RE.findall((text or "").lower())
    if not tokens:
        return vec.tobytes()

    for tok in tokens:
        h = hashlib.blake2b(tok.encode("utf-8"), digest_size=8).digest()
        val = int.from_bytes(h, "little")
        idx = val % dim
        sign = 1.0 if ((val >> 8) & 1) == 0 else -1.0
        vec[idx] += sign * 1.5
        if len(tok) >= 4:
            for i in range(len(tok) - 2):
                tri = tok[i : i + 3]
                ht = hashlib.blake2b(tri.encode("utf-8"), digest_size=4).digest()
                vt = int.from_bytes(ht, "little")
                vec[vt % dim] += 0.45 if (vt & 1) == 0 else -0.45

    norm = float(np.linalg.norm(vec))
    if norm > 1e-8:
        vec /= norm
    return vec.tobytes()


def cosine_from_blobs(query_blob: bytes, doc_blob: bytes) -> float:
    q = np.frombuffer(query_blob, dtype=np.float32)
    d = np.frombuffer(doc_blob, dtype=np.float32)
    if q.shape != d.shape or q.size == 0:
        return 0.0
    return float(np.dot(q, d))
