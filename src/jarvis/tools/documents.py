from __future__ import annotations

import concurrent.futures
import html
import io
import json
import os
import re
import tempfile
import time
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile
import zlib
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as xml_escape

import httpx

from jarvis.core.contracts import DataSensitivity, RiskLevel, ToolSpec, VerificationResult
from jarvis.memory.indexing import fold_accents, tokenize_normalized
from jarvis.observability.logging import redact_secrets
from jarvis.security.sandbox import PathSandbox, PromptInjectionGuard
from jarvis.tools.registry import InMemoryToolRegistry

SUPPORTED_DOC_FORMATS = ("docx", "pdf", "txt", "md")
SUPPORTED_CITATION_STYLES = ("apa", "ieee", "vancouver", "chicago")
SAFE_OPENABLE_DOC_EXTENSIONS = frozenset({".txt", ".md", ".pdf", ".docx", ".csv", ".json", ".rtf"})

_DOC_TYPE_TITLES: dict[str, str] = {
    "monografia": "Monografía de Investigación",
    "articulo": "Artículo Científico-Académico",
    "ensayo": "Ensayo Académico Argumentativo",
    "informe": "Informe Técnico Documentado",
    "documento": "Documento Académico Estructurado",
}

_EXT_MAP = {
    "word": ".docx",
    "doc": ".docx",
    "docx": ".docx",
    "pdf": ".pdf",
    "txt": ".txt",
    "texto": ".txt",
    "md": ".md",
    "markdown": ".md",
}


_WINDOWS_RESERVED_STEMS = frozenset(
    {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
)
_BLOCKED_DIRECT_EXTENSIONS = frozenset({".exe", ".bat", ".ps1", ".cmd", ".vbs", ".js", ".msi", ".scr", ".com", ".pif", ".hta", ".dll"})


def _slugify_filename(text: str, max_len: int = 48) -> str:
    folded = fold_accents(text or "")
    slug = re.sub(r"[^a-z0-9]+", "_", folded).strip("_")
    slug = (slug[:max_len].strip("_")) or f"documento_{int(time.time())}"
    if slug in _WINDOWS_RESERVED_STEMS:
        slug = f"{slug}_doc"
    return slug


def _atomic_write_bytes(path: Path, data: bytes) -> str:
    import hashlib

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".doc_", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except Exception:
            pass
        raise
    return hashlib.sha256(data).hexdigest()


def _strip_xml_illegal(text: str) -> str:
    return "".join(
        ch
        for ch in (text or "")
        if ch in ("\t", "\n", "\r") or (ord(ch) >= 0x20 and ord(ch) not in (0xFFFE, 0xFFFF))
    )


def _split_single_author_name(name: str) -> dict[str, str]:
    clean = re.sub(r"\s+", " ", (name or "").strip(" .;"))
    if not clean:
        return {}
    if "," in clean:
        fam, giv = [p.strip() for p in clean.split(",", 1)]
        return {"family": fam or giv, "given": giv}
    parts = clean.split()
    if len(parts) == 1:
        return {"family": parts[0], "given": ""}
    return {"family": parts[-1], "given": " ".join(parts[:-1])}


def _parse_authors(raw_authors: Any, authors_list: Any = None) -> list[dict[str, str]]:
    parsed: list[dict[str, str]] = []
    if isinstance(authors_list, list):
        for item in authors_list:
            if isinstance(item, dict):
                fam = str(item.get("family") or "").strip()
                giv = str(item.get("given") or "").strip()
                if fam or giv:
                    parsed.append({"family": fam or giv, "given": giv if fam else ""})
            elif isinstance(item, str) and item.strip():
                a = _split_single_author_name(item)
                if a:
                    parsed.append(a)
    if parsed:
        return parsed[:10]

    raw_str = str(raw_authors or "").strip()
    if not raw_str:
        return []
    # Split multi-author strings separated by ';', ' & ', ' y ', ' and ', or comma-separated 'Given Family, Given2 Family2'
    if ";" in raw_str:
        chunks = [c.strip() for c in raw_str.split(";") if c.strip()]
    else:
        chunks_comma = [c.strip() for c in re.split(r"\s*(?:,|&|\band\b|\by\b)\s*", raw_str, flags=re.IGNORECASE) if c.strip()]
        # Detect 'Family, Initial.' single-author form
        if (
            "," in raw_str
            and len(chunks_comma) == 2
            and len(chunks_comma[0].split()) <= 2
            and (len(chunks_comma[1].rstrip(".")) <= 4 or chunks_comma[1].endswith("."))
            and " " not in chunks_comma[1].strip()
        ):
            chunks = [raw_str]
        else:
            chunks = chunks_comma
    for ch in chunks[:10]:
        a = _split_single_author_name(ch)
        if a:
            parsed.append(a)
    return parsed


def _author_initials(given: str) -> str:
    tokens = [t.strip("., ") for t in re.split(r"[\s\-]+", given or "") if t.strip("., ")]
    if not tokens:
        return ""
    return " ".join(f"{tok[0].upper()}." for tok in tokens[:3])


def _author_compact_initials(given: str) -> str:
    tokens = [t.strip("., ") for t in re.split(r"[\s\-]+", given or "") if t.strip("., ")]
    return "".join(tok[0].upper() for tok in tokens[:3])


def normalize_source_record(raw: dict[str, Any], idx: int = 1) -> dict[str, Any]:
    title = re.sub(r"\s+", " ", html.unescape(str(raw.get("title") or f"Documento académico {idx}"))).strip()
    authors_list = _parse_authors(raw.get("authors"), raw.get("authors_list"))
    authors_display = "; ".join(
        f"{a['given']} {a['family']}".strip() if a.get("given") else a["family"]
        for a in authors_list
    )
    year_raw = str(raw.get("year") or "").strip()
    year_m = re.search(r"\b(?:19|20)\d{2}\b", year_raw)
    year = year_m.group(0) if year_m else (year_raw or "s/f")
    doi = str(raw.get("doi") or "").strip()
    doi = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", doi, flags=re.IGNORECASE).strip()
    url = str(raw.get("url") or "").strip()
    if doi and not url:
        url = f"https://doi.org/{doi}"
    if not doi and "doi.org/" in url:
        doi = url.split("doi.org/", 1)[1].strip()
    venue = re.sub(r"\s+", " ", str(raw.get("venue") or raw.get("journal") or raw.get("origin") or "Fuente académica")).strip()
    origin = str(raw.get("origin") or "academic").strip()
    abs_clean = re.sub(r"<[^>]+>", " ", html.unescape(str(raw.get("abstract") or raw.get("text") or "")))
    abs_clean = re.sub(r"\s+", " ", redact_secrets(abs_clean)).strip()
    if abs_clean and PromptInjectionGuard.detect(abs_clean):
        abs_clean = f"Resumen académico indexado sobre «{title}» ({venue}, {year})."
    verified_real = bool(authors_list) and (
        origin in {"Crossref", "OpenAlex", "arXiv", "sources_override", "local_verified"}
        or bool(doi or url.startswith("http"))
    )
    return {
        "source_id": str(raw.get("source_id") or doi or url or f"src_{idx}"),
        "authors_list": authors_list,
        "authors_display": authors_display or "Autor institucional no especificado",
        "year": year,
        "title": title[:240],
        "venue": venue[:160],
        "doi": doi,
        "url": url,
        "abstract": abs_clean[:1800],
        "origin": origin,
        "verified_real_source": verified_real,
    }


def _reconstruct_openalex_abstract(inv_index: Any) -> str:
    if not isinstance(inv_index, dict) or not inv_index:
        return ""
    max_pos = -1
    for positions in inv_index.values():
        if isinstance(positions, list):
            for p in positions:
                if isinstance(p, int) and p > max_pos:
                    max_pos = p
    if max_pos < 0 or max_pos > 2000:
        return ""
    words = [""] * (max_pos + 1)
    for word, positions in inv_index.items():
        if not isinstance(positions, list):
            continue
        for p in positions:
            if isinstance(p, int) and 0 <= p <= max_pos:
                words[p] = str(word)
    return " ".join(w for w in words if w)[:1600]


def _query_crossref(q_enc: str, rows: int, timeout_s: float) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    try:
        r = httpx.get(
            f"https://api.crossref.org/works?query={q_enc}&rows={rows}&select=DOI,title,author,issued,published-print,published-online,container-title,abstract",
            headers={"User-Agent": "NOVA-Agent/4.0 (mailto:research@local.nova)"},
            timeout=timeout_s,
        )
        if r.status_code != 200:
            return out
        for item in (r.json().get("message") or {}).get("items", [])[:rows]:
            t_list = item.get("title") or []
            title = str(t_list[0]).strip() if t_list else ""
            raw_authors = item.get("author") or []
            authors_list = [
                {"family": str(a.get("family") or "").strip(), "given": str(a.get("given") or "").strip()}
                for a in raw_authors[:8]
                if str(a.get("family") or "").strip()
            ]
            if not title or not authors_list:
                continue
            yr = ""
            for fld in ("published-print", "published-online", "issued"):
                dp = ((item.get(fld) or {}).get("date-parts") or [[]])[0]
                if dp and dp[0]:
                    yr = str(dp[0])
                    break
            venue_list = item.get("container-title") or []
            venue = str(venue_list[0]).strip() if venue_list else "Crossref Journal"
            doi = str(item.get("DOI") or "").strip()
            abs_raw = re.sub(r"<[^>]+>", " ", str(item.get("abstract") or "")).strip()
            out.append({
                "source_id": doi or title[:40],
                "title": title,
                "authors_list": authors_list,
                "year": yr or "s/f",
                "venue": venue,
                "doi": doi,
                "url": f"https://doi.org/{doi}" if doi else "",
                "abstract": abs_raw or f"Estudio revisado por pares publicado en {venue} ({yr or 's/f'}).",
                "origin": "Crossref",
            })
    except Exception:
        pass
    return out


def _query_openalex(q_enc: str, rows: int, timeout_s: float) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    try:
        r = httpx.get(
            f"https://api.openalex.org/works?search={q_enc}&per-page={rows}&select=id,doi,title,publication_year,authorships,primary_location,abstract_inverted_index",
            headers={"User-Agent": "NOVA-Agent/4.0"},
            timeout=timeout_s,
        )
        if r.status_code != 200:
            return out
        for item in (r.json().get("results") or [])[:rows]:
            title = str(item.get("title") or "").strip()
            authorships = item.get("authorships") or []
            authors_list: list[dict[str, str]] = []
            for au in authorships[:8]:
                disp = str(((au.get("author") or {}).get("display_name")) or "").strip()
                if disp:
                    parsed = _split_single_author_name(disp)
                    if parsed.get("family"):
                        authors_list.append(parsed)
            if not title or not authors_list:
                continue
            yr = str(item.get("publication_year") or "s/f")
            doi_url = str(item.get("doi") or "").strip()
            doi = doi_url.split("doi.org/", 1)[1] if "doi.org/" in doi_url else doi_url
            url = doi_url or str(item.get("id") or "")
            loc = ((item.get("primary_location") or {}).get("source") or {})
            venue = str(loc.get("display_name") or "OpenAlex Index").strip()
            abstract = _reconstruct_openalex_abstract(item.get("abstract_inverted_index"))
            out.append({
                "source_id": doi or url or title[:40],
                "title": title,
                "authors_list": authors_list,
                "year": yr,
                "venue": venue,
                "doi": doi,
                "url": url,
                "abstract": abstract or f"Publicación académica indexada en {venue} ({yr}).",
                "origin": "OpenAlex",
            })
    except Exception:
        pass
    return out


def _query_arxiv(q_enc: str, rows: int, timeout_s: float) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    try:
        r = httpx.get(
            f"https://export.arxiv.org/api/query?search_query=all:{q_enc}&start=0&max_results={rows}",
            timeout=timeout_s,
        )
        if r.status_code != 200:
            return out
        root = ET.fromstring(r.text)
        ns = {"a": "http://www.w3.org/2005/Atom"}
        for entry in root.findall("a:entry", ns)[:rows]:
            title = re.sub(r"\s+", " ", (entry.findtext("a:title", default="", namespaces=ns) or "")).strip()
            summary = re.sub(r"\s+", " ", (entry.findtext("a:summary", default="", namespaces=ns) or "")).strip()
            published = (entry.findtext("a:published", default="", namespaces=ns) or "")[:4]
            link = (entry.findtext("a:id", default="", namespaces=ns) or "").strip()
            authors_raw = [au.findtext("a:name", default="", namespaces=ns) for au in entry.findall("a:author", ns)][:8]
            authors_list = [_split_single_author_name(a) for a in authors_raw if a]
            authors_list = [a for a in authors_list if a.get("family")]
            if title and summary and authors_list:
                out.append({
                    "source_id": link or title[:40],
                    "title": title,
                    "authors_list": authors_list,
                    "year": published or "s/f",
                    "venue": "arXiv Preprint Repository",
                    "doi": "",
                    "url": link,
                    "abstract": summary,
                    "origin": "arXiv",
                })
    except Exception:
        pass
    return out


def fetch_reliable_academic_sources(
    topic: str,
    *,
    max_sources: int = 6,
    timeout_s: float = 4.5,
) -> list[dict[str, Any]]:
    """
    Fetches real, verifiable academic sources in parallel from Crossref, OpenAlex, and arXiv.
    Never fabricates authors or bibliographic metadata when sources are unavailable.
    """
    clean_topic = re.sub(r"\s+", " ", (topic or "").strip())
    if not clean_topic:
        return []
    lim = max(1, min(20, int(max_sources or 6)))
    t_s = max(1.0, min(20.0, float(timeout_s or 4.5)))
    q_enc = urllib.parse.quote_plus(clean_topic[:180])
    per_src = max(2, min(6, lim))

    collected: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        futs = [
            pool.submit(_query_crossref, q_enc, per_src, t_s),
            pool.submit(_query_openalex, q_enc, per_src, t_s),
            pool.submit(_query_arxiv, q_enc, max(2, per_src // 2 + 1), t_s),
        ]
        try:
            for fut in concurrent.futures.as_completed(futs, timeout=t_s + 2.5):
                try:
                    collected.extend(fut.result(timeout=1.0))
                except Exception:
                    pass
        except concurrent.futures.TimeoutError:
            pass

    normalized: list[dict[str, Any]] = []
    seen_dois: set[str] = set()
    seen_titles: set[str] = set()
    for idx, raw in enumerate(collected, start=1):
        rec = normalize_source_record(raw, idx=idx)
        if not rec.get("verified_real_source"):
            continue
        doi_low = rec["doi"].lower()
        t_key = fold_accents(rec["title"])[:90]
        if doi_low and doi_low in seen_dois:
            continue
        if t_key in seen_titles:
            continue
        if doi_low:
            seen_dois.add(doi_low)
        seen_titles.add(t_key)
        normalized.append(rec)

    normalized.sort(
        key=lambda s: (
            1 if len(str(s.get("abstract") or "")) >= 120 else 0,
            1 if s.get("doi") else 0,
            1 if str(s.get("year") or "").isdigit() else 0,
        ),
        reverse=True,
    )
    return normalized[:lim]


def normalize_citation_style(style: str, learned_rules: list[str] | None = None) -> str:
    low = fold_accents(style or "").strip()
    for cand in SUPPORTED_CITATION_STYLES:
        if cand in low:
            return cand
    if learned_rules:
        joined = fold_accents(" ".join(learned_rules))
        for cand in ("ieee", "vancouver", "chicago", "apa"):
            if cand in joined:
                return cand
    return "apa"


def _author_family_safe(author: Any) -> str:
    if isinstance(author, dict):
        return str(author.get("family") or author.get("given") or "Anónimo").strip() or "Anónimo"
    if isinstance(author, str) and author.strip():
        return author.strip()
    return "Anónimo"


def format_in_text_citation(source: dict[str, Any], style: str, index: int) -> str:
    st = normalize_citation_style(style)
    if st == "ieee":
        return f"[{index}]"
    if st == "vancouver":
        return f"({index})"

    raw_authors = source.get("authors_list") or []
    authors = [a for a in raw_authors if isinstance(a, dict) and (a.get("family") or a.get("given"))]
    yr = str(source.get("year") or "s/f").strip() or "s/f"
    if not authors:
        return f"(Fuente verificada {index}, {yr})" if st == "apa" else f"(Fuente {index} {yr})"

    f0 = _author_family_safe(authors[0])
    if st == "chicago":
        if len(authors) == 1:
            return f"({f0} {yr})"
        if len(authors) == 2:
            return f"({f0} y {_author_family_safe(authors[1])} {yr})"
        return f"({f0} et al. {yr})"

    # APA 7th edition
    if len(authors) == 1:
        return f"({f0}, {yr})"
    if len(authors) == 2:
        return f"({f0} & {_author_family_safe(authors[1])}, {yr})"
    return f"({f0} et al., {yr})"


def format_reference_entry(source: dict[str, Any], style: str, index: int) -> str:
    st = normalize_citation_style(style)
    raw_authors = source.get("authors_list") or []
    authors = [a for a in raw_authors if isinstance(a, dict) and (a.get("family") or a.get("given"))]
    yr = str(source.get("year") or "s/f").strip() or "s/f"
    title = str(source.get("title") or f"Fuente {index}").rstrip(".")
    venue = str(source.get("venue") or source.get("origin") or "Fuente académica").rstrip(".")
    url = str(source.get("url") or "").strip()
    if not url and source.get("doi"):
        clean_doi = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", str(source["doi"]), flags=re.IGNORECASE).strip()
        url = f"https://doi.org/{clean_doi}" if clean_doi else ""

    if st == "ieee":
        au_parts = [
            f"{_author_initials(a.get('given', ''))} {_author_family_safe(a)}".strip()
            for a in authors[:6]
        ] or [str(source.get("authors_display") or "Autor no especificado")]
        if len(au_parts) > 1:
            au_txt = ", ".join(au_parts[:-1]) + f" y {au_parts[-1]}"
        else:
            au_txt = au_parts[0]
        tail = f" Disponible en: {url}" if url else ""
        return f'[{index}] {au_txt}, "{title}," {venue}, {yr}.{tail}'.strip()

    if st == "vancouver":
        au_parts = [
            f"{_author_family_safe(a)} {_author_compact_initials(a.get('given', ''))}".strip()
            for a in authors[:6]
        ] or [str(source.get("authors_display") or "Autor no especificado")]
        if len(authors) > 6:
            au_txt = ", ".join(au_parts) + ", et al."
        else:
            au_txt = ", ".join(au_parts)
        tail = f" Disponible en: {url}" if url else ""
        return f"{index}. {au_txt}. {title}. {venue}. {yr}.{tail}".strip()

    if st == "chicago":
        if authors:
            first = f"{_author_family_safe(authors[0])}, {authors[0].get('given', '')}".strip(", ")
            rest = [f"{a.get('given', '')} {_author_family_safe(a)}".strip() for a in authors[1:6]]
            if not rest:
                au_txt = first
            elif len(rest) == 1:
                au_txt = f"{first}, y {rest[0]}"
            else:
                au_txt = ", ".join([first, *rest[:-1]]) + f", y {rest[-1]}"
        else:
            au_txt = str(source.get("authors_display") or "Autor no especificado")
        tail = f" {url}." if url else ""
        return f'{au_txt}. {yr}. «{title}». {venue}.{tail}'.strip()

    # APA 7th edition (supports 21+ authors with ellipsis before final author)
    def _apa_author(a: dict[str, Any]) -> str:
        return f"{_author_family_safe(a)}, {_author_initials(a.get('given', ''))}".strip(", ")

    if not authors:
        au_txt = str(source.get("authors_display") or "Autor no especificado")
    elif len(authors) == 1:
        au_txt = _apa_author(authors[0])
    elif len(authors) <= 20:
        au_parts = [_apa_author(a) for a in authors]
        au_txt = ", ".join(au_parts[:-1]) + f", & {au_parts[-1]}"
    else:
        au_parts = [_apa_author(a) for a in authors[:19]]
        au_txt = ", ".join(au_parts) + f", ... {_apa_author(authors[-1])}"
    tail = f" {url}" if url else ""
    return f"{au_txt} ({yr}). {title}. {venue}.{tail}".strip()


def build_sorted_references(sources: list[dict[str, Any]], style: str) -> list[str]:
    st = normalize_citation_style(style)
    if st in ("ieee", "vancouver"):
        return [format_reference_entry(src, st, idx) for idx, src in enumerate(sources, start=1)]

    ordered = sorted(
        enumerate(sources, start=1),
        key=lambda item: (
            fold_accents(str(((item[1].get("authors_list") or [{}])[0]).get("family") or item[1].get("title") or "")),
            str(item[1].get("year") or ""),
            fold_accents(str(item[1].get("title") or "")),
        ),
    )
    return [format_reference_entry(src, st, orig_idx) for orig_idx, src in ordered]


def recall_document_rules(
    learning: Any,
    retriever: Any,
    *,
    doc_type: str,
    topic: str,
) -> list[str]:
    rules: list[str] = []
    seen: set[str] = set()

    def _add(txt: str) -> None:
        clean = re.sub(r"\s+", " ", (txt or "").strip())
        key = fold_accents(clean)
        if clean and key not in seen:
            seen.add(key)
            rules.append(clean[:280])

    if learning is not None and hasattr(learning, "recall"):
        queries = [
            f"reglas {doc_type} citas formato",
            doc_type,
            "reglas citas bibliografia apa ieee vancouver",
            "monografia",
            topic,
        ]
        for q in queries:
            if not q.strip():
                continue
            try:
                res = learning.recall(q, top_k=6)
                for item in res.get("lessons") or []:
                    _add(str(item.get("content") or ""))
                for hit in res.get("rag_hits") or []:
                    if "knowledge" in str(hit.get("path") or "").lower():
                        _add(str(hit.get("text") or ""))
            except Exception:
                pass

    if retriever is not None and hasattr(retriever, "search"):
        for q in (f"reglas {doc_type}", "citas bibliografia"):
            try:
                res = retriever.search(q, top_k=3)
                for hit in res.get("hits") or []:
                    if float(hit.get("score") or 0.0) >= 0.10:
                        _add(str(hit.get("text") or ""))
            except Exception:
                pass

    return rules[:10]


def _extract_custom_sections(learned_rules: list[str]) -> list[tuple[str, str]]:
    joined = fold_accents(" ".join(learned_rules))
    custom: list[tuple[str, str]] = []
    optional_catalog = (
        (
            "dedicatoria",
            "Dedicatoria",
            "Este trabajo está dedicado al fortalecimiento del conocimiento riguroso, la investigación basada en evidencia verificable y el aprendizaje continuo.",
        ),
        (
            "agradecimientos",
            "Agradecimientos",
            "Se agradece la disponibilidad de repositorios científicos abiertos y fuentes académicas arbitradas que permiten fundamentar cada afirmación con rigor documental.",
        ),
        (
            "metodologia",
            "Metodología de Revisión Documental",
            "Se aplicó una búsqueda bibliográfica estructurada en índices académicos confiables, seleccionando publicaciones con autoría explícita, año verificable y resumen técnico contrastable.",
        ),
        (
            "hipotesis",
            "Hipótesis y Preguntas de Investigación",
            "El análisis parte de la hipótesis de que la integración sistemática de evidencia empírica y marcos conceptuales actualizados mejora significativamente la precisión explicativa sobre el tema estudiado.",
        ),
        (
            "glosario",
            "Glosario de Términos Clave",
            "Incluye definiciones operativas de los conceptos centrales abordados en la revisión bibliográfica y en el análisis comparado.",
        ),
        (
            "anexos",
            "Anexos Documentales",
            "Los anexos consolidan la matriz de trazabilidad entre secciones del manuscrito y las fuentes bibliográficas reales consultadas.",
        ),
    )
    for kw, heading, default_body in optional_catalog:
        if kw in joined:
            custom.append((heading, default_body))
    return custom


def _try_llm_synthesize_sections(
    *,
    router: Any,
    topic: str,
    doc_type: str,
    citation_style: str,
    learned_rules: list[str],
    sources: list[dict[str, Any]],
) -> dict[str, Any] | None:
    if router is None or getattr(router, "offline_only", True):
        return None
    source_catalog = [
        {
            "id": f"S{i}",
            "autores": s["authors_display"],
            "anio": s["year"],
            "titulo": s["title"],
            "fuente": s["venue"],
            "doi_o_url": s["url"] or s["doi"],
            "cita_exacta_en_texto": format_in_text_citation(s, citation_style, i),
            "resumen": s["abstract"][:450],
        }
        for i, s in enumerate(sources, start=1)
    ]
    prompt = (
        f"Redacta el contenido COMPLETO y extenso en español académico formal de un(a) {doc_type} sobre: '{topic}'.\n"
        f"Estilo de citas obligatorio: {citation_style.upper()}.\n"
        f"Reglas aprendidas del usuario a cumplir estrictamente: {json.dumps(learned_rules, ensure_ascii=False)}\n"
        f"Fuentes reales verificadas disponibles (PROHIBIDO inventar autores ni citas fuera de esta lista): "
        f"{json.dumps(source_catalog, ensure_ascii=False)}\n"
        "Si la lista de fuentes está vacía, dilo explícitamente sin inventar ningún autor.\n"
        "Inserta la cadena exacta 'cita_exacta_en_texto' dentro de los párrafos donde respaldes afirmaciones.\n"
        "Devuelve JSON válido con claves: title (string), subtitle (string), abstract (string), "
        "keywords (lista de 4-6 strings), y sections (lista de objetos con heading, paragraphs [lista de párrafos extensos], bullets [lista opcional])."
    )
    schema = {
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "subtitle": {"type": "string"},
            "abstract": {"type": "string"},
            "keywords": {"type": "array", "items": {"type": "string"}},
            "sections": {"type": "array"},
        },
        "required": ["title", "abstract", "sections"],
    }
    try:
        resp = router.generate(prompt, json_schema=schema, timeout_s=28.0, sensitivity=DataSensitivity.PUBLIC)
    except Exception:
        return None
    if not isinstance(resp, dict) or not resp.get("ok"):
        return None
    parsed = resp.get("json")
    if not isinstance(parsed, dict):
        return None
    sections_raw = parsed.get("sections") or []
    norm_sections: list[dict[str, Any]] = []
    word_total = len(str(parsed.get("abstract") or "").split())
    for sec in sections_raw:
        if not isinstance(sec, dict):
            continue
        heading = str(sec.get("heading") or "").strip()
        paras = [str(p).strip() for p in (sec.get("paragraphs") or []) if str(p).strip()]
        bullets = [str(b).strip() for b in (sec.get("bullets") or []) if str(b).strip()]
        if heading and (paras or bullets):
            word_total += sum(len(p.split()) for p in paras) + sum(len(b.split()) for b in bullets)
            norm_sections.append({"heading": heading, "paragraphs": paras, "bullets": bullets})
    if len(norm_sections) < 3 or word_total < 320:
        return None
    return {
        "title": str(parsed.get("title") or f"{_DOC_TYPE_TITLES.get(doc_type, 'Documento')}: {topic.capitalize()}"),
        "subtitle": str(parsed.get("subtitle") or f"Estilo de citación {citation_style.upper()} · Documento generado por NOVA"),
        "abstract": str(parsed.get("abstract") or "").strip(),
        "keywords": [str(k).strip() for k in (parsed.get("keywords") or []) if str(k).strip()][:6],
        "sections": norm_sections,
        "generation_mode": f"llm_{resp.get('provider', 'router')}",
    }


def _normalize_doc_type(doc_type: str) -> str:
    dt_low = fold_accents(doc_type or "monografia").strip()
    if dt_low in _DOC_TYPE_TITLES:
        return dt_low
    if "monograf" in dt_low:
        return "monografia"
    if "articul" in dt_low:
        return "articulo"
    if "ensay" in dt_low:
        return "ensayo"
    if "inform" in dt_low:
        return "informe"
    return "documento"


def _build_literature_section(
    sec_num: int,
    clean_topic: str,
    norm_sources: list[dict[str, Any]],
    inline_map: dict[int, str],
    local_notes: list[str] | None,
) -> dict[str, Any]:
    lit_paragraphs: list[str] = []
    lit_bullets: list[str] = []
    if norm_sources:
        years = [str(s["year"]) for s in norm_sources if str(s["year"]).isdigit()]
        lit_paragraphs.append(
            f"La revisión de la literatura sobre {clean_topic} reúne contribuciones publicadas entre "
            f"{min(years, default='s/f')} y {max(years, default='s/f')} "
            f"en revistas científicas, actas y repositorios especializados. A continuación se sintetizan las aportaciones principales de cada referencia verificada:"
        )
        for src in norm_sources:
            cite = inline_map[id(src)]
            abs_snippet = src["abstract"][:420].rstrip(" .")
            para = (
                f"En el estudio titulado «{src['title']}», publicado en {src['venue']} ({src['year']}), "
                f"{cite} examina aspectos fundamentales vinculados con {clean_topic}. "
                + (
                    f"La evidencia reportada destaca que {abs_snippet[0].lower() + abs_snippet[1:] if len(abs_snippet) > 1 else abs_snippet}. "
                    if abs_snippet
                    else ""
                )
                + f"Este aporte resulta clave para fundamentar el análisis documental y respaldar la trazabilidad del marco conceptual {cite}."
            )
            lit_paragraphs.append(para)
            lit_bullets.append(f"{cite} {src['title']} — {src['venue']} ({src['year']}).")
    else:
        lit_paragraphs.append(
            f"El marco teórico de {clean_topic} articula definiciones operacionales, relaciones causales y criterios de validación "
            f"propios de su disciplina de estudio. Para preservar la integridad científica, cuando se ejecute con acceso a bases "
            f"académicas en línea (Crossref, OpenAlex y arXiv), cada párrafo de esta sección enlaza autores, año y DOI verificados."
        )
        if local_notes:
            for note in local_notes[:4]:
                lit_bullets.append(f"Nota interna verificada: {note[:200]}")

    return {
        "heading": f"{sec_num}. Marco Teórico y Revisión de la Literatura",
        "paragraphs": lit_paragraphs,
        "bullets": lit_bullets,
    }


def _build_analytic_comparison_section(
    sec_num: int,
    clean_topic: str,
    norm_sources: list[dict[str, Any]],
    inline_map: dict[int, str],
) -> dict[str, Any]:
    if len(norm_sources) >= 2:
        c1 = inline_map[id(norm_sources[0])]
        c2 = inline_map[id(norm_sources[-1])]
        mid_cite = inline_map[id(norm_sources[len(norm_sources) // 2])]
        dev_p1 = (
            f"Al contrastar los enfoques de {c1} y {c2}, se observa una convergencia clara respecto a la necesidad de "
            f"combinar rigor metodológico con validación empírica en el análisis de {clean_topic}. Mientras las primeras aproximaciones "
            f"priorizan la formalización conceptual y la delimitación de variables críticas {c1}, las investigaciones más recientes "
            f"enfatizan la replicabilidad cuantitativa, la evaluación en contextos reales y la mitigación de sesgos de muestreo {c2}."
        )
        dev_p2 = (
            f"Desde una perspectiva aplicada, la integración transversal de estos hallazgos permite diseñar protocolos de evaluación "
            f"más robustos {mid_cite}. En particular, la trazabilidad de datos de entrada, la transparencia en los criterios de "
            f"selección y el contraste sistemático frente a escenarios base constituyen pilares recurrentes en las publicaciones revisadas."
        )
    elif norm_sources:
        c1 = inline_map[id(norm_sources[0])]
        dev_p1 = (
            f"El desarrollo analítico centrado en la evidencia disponible {c1} evidencia que comprender {clean_topic} demanda "
            f"evaluar tanto los factores estructurales subyacentes como los mecanismos operativos observables."
        )
        dev_p2 = (
            f"Los resultados sistematizados sugieren que las intervenciones fundamentadas en indicadores objetivos superan de forma "
            f"consistente a los criterios meramente intuitivos {c1}."
        )
    else:
        dev_p1 = (
            f"El desarrollo analítico sobre {clean_topic} distingue tres dimensiones complementarias: conceptualización normativa, "
            f"instrumentación metodológica y evaluación de impacto. Cada dimensión requiere indicadores verificables que eviten generalizaciones sin respaldo."
        )
        dev_p2 = (
            "En ausencia temporal de consulta bibliográfica externa, se ha priorizado la coherencia interna de los conceptos y la "
            "explicitación transparente del alcance para permitir su ampliación inmediata con artículos arbitrados."
        )

    return {
        "heading": f"{sec_num}. Desarrollo Analítico y Evidencia Comparada",
        "paragraphs": [dev_p1, dev_p2],
        "bullets": [
            "Consistencia conceptual: Articulación entre definiciones teóricas, variables observables y métricas de evaluación.",
            "Trazabilidad empírica: Vinculación explícita de cada afirmación relevante con su fuente documental de origen.",
            "Aplicabilidad práctica: Traducción de hallazgos académicos en criterios accionables para contextos reales.",
        ],
    }


def _build_deterministic_document_body(
    *,
    clean_topic: str,
    dt_low: str,
    doc_label: str,
    style: str,
    norm_sources: list[dict[str, Any]],
    real_sources_count: int,
    inline_map: dict[int, str],
    custom_sections: list[tuple[str, str]],
    local_notes: list[str] | None,
) -> tuple[str, str, str, list[str], list[dict[str, Any]]]:
    title = clean_topic[0].upper() + clean_topic[1:] if len(clean_topic) > 1 else clean_topic.upper()
    subtitle = f"{doc_label} · Normativa de citación {style.upper()}"
    keywords = [tok for tok in tokenize_normalized(clean_topic)][:5] or [clean_topic]

    if norm_sources:
        lead_cites = " ".join(inline_map[id(s)] for s in norm_sources[: min(3, len(norm_sources))])
        abstract = (
            f"El presente trabajo desarrolla una revisión exhaustiva y analítica sobre {clean_topic}, "
            f"integrando evidencia documental y aportes científicos de {real_sources_count} fuente(s) académica(s) "
            f"verificada(s) con autoría explícita {lead_cites}. A lo largo del estudio se examinan los fundamentos conceptuales, "
            f"las metodologías empíricas reportadas en la literatura especializada, los hallazgos comparados y las limitaciones vigentes, "
            f"estructurando las citas en el cuerpo del texto y el aparato bibliográfico final conforme a las normas {style.upper()}."
        )
    else:
        abstract = (
            f"El presente documento desarrolla una exposición estructurada sobre {clean_topic} aplicando las reglas académicas "
            f"almacenadas en memoria y el formato normativo {style.upper()}. Durante la compilación en modo local no se dispuso "
            f"de fuentes bibliográficas externas verificadas, por lo que no se han generado autores ni referencias ficticias; "
            f"las secciones detallan el marco conceptual, la estructura metodológica y los lineamientos de verificación documental."
        )

    sections: list[dict[str, Any]] = []
    for c_heading, c_body in custom_sections:
        if fold_accents(c_heading) in ("dedicatoria", "agradecimientos"):
            sections.append({"heading": c_heading, "paragraphs": [c_body], "bullets": []})

    sec_num = 1
    intro_cite = f" {inline_map[id(norm_sources[0])]}" if norm_sources else ""
    intro_p2_cite = f" {inline_map[id(norm_sources[min(1, len(norm_sources) - 1)])]}" if norm_sources else ""
    sections.append({
        "heading": f"{sec_num}. Introducción y Planteamiento del Tema",
        "paragraphs": [
            (
                f"El estudio de {clean_topic} reviste creciente relevancia científica, técnica y práctica debido a su impacto "
                f"directo en la toma de decisiones contemporánea y en la comprensión de sistemas complejos{intro_cite}. "
                f"Abordar esta temática mediante un formato de {dt_low} exige delimitar claramente su alcance conceptual, "
                f"contrastar antecedentes verificables y articular conclusiones sustentadas en evidencia objetiva."
            ),
            (
                f"En concordancia con la literatura especializada consultada{intro_p2_cite}, una aproximación rigurosa requiere "
                f"distinguir entre postulados teóricos consolidados, resultados empíricos reproducibles y ámbitos abiertos a futura "
                f"indagación. Asimismo, este documento incorpora los lineamientos estructurales aprendidos en el sistema para asegurar "
                f"coherencia expositiva, trazabilidad documental y cumplimiento estricto del estilo {style.upper()}."
            ),
        ],
        "bullets": [
            f"Objetivo general: Analizar integralmente {clean_topic} a partir de fuentes académicas confiables y verificables.",
            "Objetivo específico 1: Sistematizar los conceptos centrales y el estado del arte documentado en publicaciones arbitradas.",
            f"Objetivo específico 2: Contrastar enfoques metodológicos, resultados y limitaciones reportadas con citación formal {style.upper()}.",
        ],
    })
    sec_num += 1

    for c_heading, c_body in custom_sections:
        if fold_accents(c_heading) in ("hipotesis", "metodologia"):
            sections.append({"heading": f"{sec_num}. {c_heading}", "paragraphs": [c_body], "bullets": []})
            sec_num += 1

    sections.append(_build_literature_section(sec_num, clean_topic, norm_sources, inline_map, local_notes))
    sec_num += 1

    sections.append(_build_analytic_comparison_section(sec_num, clean_topic, norm_sources, inline_map))
    sec_num += 1

    disc_cite = " ".join(inline_map[id(s)] for s in norm_sources[:2]) if norm_sources else ""
    disc_suffix = f" {disc_cite}" if disc_cite else ""
    sections.append({
        "heading": f"{sec_num}. Discusión Crítica, Limitaciones y Aplicaciones",
        "paragraphs": [
            (
                f"La triangulación de las evidencias revisadas sobre {clean_topic}{disc_suffix} confirma avances sustanciales en "
                f"la comprensión del fenómeno, aunque también revela desafíos metodológicos relevantes. Entre las limitaciones más "
                f"frecuentes figuran la heterogeneidad entre poblaciones o conjuntos de datos, la sensibilidad a condiciones locales "
                f"y la necesidad de evaluaciones longitudinales de mayor alcance."
            ),
            (
                f"No obstante dichas limitaciones, las implicaciones prácticas son significativas{disc_suffix}: disponer de un marco "
                f"estructurado y debidamente citado habilita la replicación independiente, reduce la arbitrariedad interpretativa y "
                f"facilita la actualización continua conforme surjan nuevas publicaciones arbitradas."
            ),
        ],
        "bullets": [
            "Riesgo de sesgo de cobertura cuando se emplean muestras acotadas temporal o geográficamente.",
            "Necesidad de estandarizar protocolos de medición para comparar resultados entre estudios futuros.",
        ],
    })
    sec_num += 1

    concl_cite = f" {inline_map[id(norm_sources[0])]}" if norm_sources else ""
    sections.append({
        "heading": f"{sec_num}. Conclusiones y Recomendaciones",
        "paragraphs": [
            (
                f"En síntesis, el análisis documental realizado sobre {clean_topic} permite concluir que la solidez de cualquier "
                f"{dt_low} depende de articular con claridad sus fundamentos teóricos, contrastar evidencia empírica verificable "
                f"y mantener un rigor estricto en la citación de fuentes confiables{concl_cite}."
            ),
        ],
        "bullets": [
            f"1. Consolidar la base conceptual de {clean_topic} integrando literatura primaria actualizada y revisada por pares.",
            f"2. Mantener la uniformidad formal en citas dentro del texto y referencias finales bajo el estándar {style.upper()}.",
            "3. Incorporar nuevas evidencias experimentales o longitudinales en futuras revisiones para ampliar la validez externa.",
        ],
    })
    sec_num += 1

    for c_heading, c_body in custom_sections:
        if fold_accents(c_heading) in ("glosario", "anexos"):
            sections.append({"heading": f"{sec_num}. {c_heading}", "paragraphs": [c_body], "bullets": []})
            sec_num += 1

    return title, subtitle, abstract, keywords, sections


def _count_document_words(title: str, abstract: str, sections: list[dict[str, Any]], references: list[str]) -> int:
    return (
        len(title.split())
        + len(abstract.split())
        + sum(
            len(s["heading"].split())
            + sum(len(p.split()) for p in s.get("paragraphs") or [])
            + sum(len(b.split()) for b in s.get("bullets") or [])
            for s in sections
        )
        + sum(len(r.split()) for r in references)
    )


def build_document_model(
    *,
    topic: str,
    doc_type: str = "monografia",
    citation_style: str = "auto",
    learned_rules: list[str] | None = None,
    sources: list[dict[str, Any]] | None = None,
    local_notes: list[str] | None = None,
    router: Any = None,
) -> dict[str, Any]:
    """
    Constructs a complete, multi-section academic document payload with real inline citations
    and formal bibliography sorted according to the requested citation standard.
    """
    clean_topic = re.sub(r"\s+", " ", (topic or "Tema general")).strip() or "Tema general"
    dt_low = _normalize_doc_type(doc_type)
    rules = list(learned_rules or [])
    style = normalize_citation_style(citation_style, rules)
    norm_sources = [normalize_source_record(s, idx=i) for i, s in enumerate(sources or [], start=1) if isinstance(s, dict)]
    real_sources = [s for s in norm_sources if s.get("verified_real_source")]

    inline_map = {
        id(src): format_in_text_citation(src, style, idx)
        for idx, src in enumerate(norm_sources, start=1)
    }

    custom_sections = _extract_custom_sections(rules)
    llm_model = _try_llm_synthesize_sections(
        router=router,
        topic=clean_topic,
        doc_type=dt_low,
        citation_style=style,
        learned_rules=rules,
        sources=norm_sources,
    )

    date_str = time.strftime("%Y-%m-%d")
    doc_label = _DOC_TYPE_TITLES.get(dt_low, "Documento Académico")

    if llm_model is not None:
        title = llm_model["title"]
        subtitle = llm_model["subtitle"]
        abstract = llm_model["abstract"]
        keywords = llm_model["keywords"] or [tok for tok in tokenize_normalized(clean_topic)][:5] or [clean_topic]
        sections = llm_model["sections"]
        existing_headings = {fold_accents(s["heading"]) for s in sections}
        for c_heading, c_body in reversed(custom_sections):
            if fold_accents(c_heading) not in existing_headings:
                sections.insert(0, {"heading": c_heading, "paragraphs": [c_body], "bullets": []})
        gen_mode = llm_model["generation_mode"]
    else:
        gen_mode = "deterministic_grounded"
        title, subtitle, abstract, keywords, sections = _build_deterministic_document_body(
            clean_topic=clean_topic,
            dt_low=dt_low,
            doc_label=doc_label,
            style=style,
            norm_sources=norm_sources,
            real_sources_count=len(real_sources),
            inline_map=inline_map,
            custom_sections=custom_sections,
            local_notes=local_notes,
        )

    references = build_sorted_references(norm_sources, style)
    no_src_note = (
        ""
        if references
        else (
            "Aviso de transparencia bibliográfica: Durante la generación en modo local/sin conexión no se "
            "recuperaron publicaciones externas verificadas. Siguiendo la regla estricta de integridad académica, "
            "no se inventaron autores, años ni enlaces bibliográficos."
        )
    )
    word_count = _count_document_words(title, abstract, sections, references)

    return {
        "title": title,
        "subtitle": subtitle,
        "doc_type": dt_low,
        "doc_label": doc_label,
        "topic": clean_topic,
        "citation_style": style,
        "date": date_str,
        "author_credit": "Generado por NOVA",
        "learned_rules_applied": rules,
        "abstract": abstract,
        "keywords": keywords,
        "toc": [s["heading"] for s in sections] + ["Referencias Bibliográficas"],
        "sections": sections,
        "references": references,
        "no_sources_notice": no_src_note,
        "sources": norm_sources,
        "real_sources_count": len(real_sources),
        "citations_verified": len(real_sources) > 0,
        "word_count": word_count,
        "generation_mode": gen_mode,
    }


def render_markdown(doc: dict[str, Any]) -> str:
    lines: list[str] = [
        f"# {doc['title']}",
        "",
        f"*{doc['subtitle']}*  ",
        f"**Tipo:** {doc['doc_label']} | **Fecha:** {doc['date']} | **Norma de citas:** {doc['citation_style'].upper()} | **Fuentes reales verificadas:** {doc['real_sources_count']}",
        "",
    ]
    if doc.get("learned_rules_applied"):
        lines.append("**Reglas aprendidas aplicadas:**")
        for r in doc["learned_rules_applied"][:5]:
            lines.append(f"- {r}")
        lines.append("")

    lines.extend(["## Índice de Contenidos", ""])
    for item in doc.get("toc") or []:
        lines.append(f"- {item}")
    lines.extend(["", "## Resumen", "", doc.get("abstract") or ""])
    if doc.get("keywords"):
        lines.extend(["", f"**Palabras clave:** {', '.join(doc['keywords'])}."])
    lines.append("")

    for sec in doc.get("sections") or []:
        lines.extend([f"## {sec['heading']}", ""])
        for p in sec.get("paragraphs") or []:
            lines.extend([p, ""])
        for b in sec.get("bullets") or []:
            lines.append(f"- {b}")
        if sec.get("bullets"):
            lines.append("")

    lines.extend(["## Referencias Bibliográficas", ""])
    if doc.get("references"):
        for idx, ref in enumerate(doc["references"], start=1):
            lines.append(f"{idx}. {ref}" if not ref.lstrip().startswith("[") and not re.match(r"^\d+\.", ref.lstrip()) else ref)
    elif doc.get("no_sources_notice"):
        lines.append(doc["no_sources_notice"])
    lines.append("")
    return "\n".join(lines)


def render_plain_text(doc: dict[str, Any]) -> str:
    sep = "=" * 78
    sub_sep = "-" * 78
    lines: list[str] = [
        sep,
        doc["title"].upper(),
        doc["subtitle"],
        f"Tipo: {doc['doc_label']} | Fecha: {doc['date']} | Citas: {doc['citation_style'].upper()} | Fuentes reales: {doc['real_sources_count']}",
        sep,
        "",
    ]
    if doc.get("learned_rules_applied"):
        lines.append("REGLAS APRENDIDAS APLICADAS:")
        for r in doc["learned_rules_applied"][:5]:
            lines.append(f"  * {r}")
        lines.append("")

    lines.extend(["ÍNDICE DE CONTENIDOS", sub_sep])
    for item in doc.get("toc") or []:
        lines.append(f"  - {item}")
    lines.extend(["", "RESUMEN", sub_sep, doc.get("abstract") or ""])
    if doc.get("keywords"):
        lines.extend(["", f"Palabras clave: {', '.join(doc['keywords'])}."])
    lines.append("")

    for sec in doc.get("sections") or []:
        lines.extend([sec["heading"], sub_sep])
        for p in sec.get("paragraphs") or []:
            lines.extend([p, ""])
        for b in sec.get("bullets") or []:
            lines.append(f"  * {b}")
        if sec.get("bullets"):
            lines.append("")

    lines.extend(["REFERENCIAS BIBLIOGRÁFICAS", sub_sep])
    if doc.get("references"):
        for ref in doc["references"]:
            lines.extend([ref, ""])
    elif doc.get("no_sources_notice"):
        lines.extend([doc["no_sources_notice"], ""])
    return "\n".join(lines)


def _docx_paragraph(text: str, *, style: str = "Normal", bold: bool = False, italic: bool = False, hanging: bool = False, page_break_before: bool = False) -> str:
    safe_txt = xml_escape(_strip_xml_illegal(text))
    ppr_parts = [f'<w:pStyle w:val="{xml_escape(style)}"/>']
    if page_break_before:
        ppr_parts.append("<w:pageBreakBefore/>")
    if hanging:
        ppr_parts.append('<w:ind w:left="720" w:hanging="720"/>')
    rpr_parts: list[str] = []
    if bold:
        rpr_parts.append("<w:b/>")
    if italic:
        rpr_parts.append("<w:i/>")
    rpr = f"<w:rPr>{''.join(rpr_parts)}</w:rPr>" if rpr_parts else ""
    return f'<w:p><w:pPr>{"".join(ppr_parts)}</w:pPr><w:r>{rpr}<w:t xml:space="preserve">{safe_txt}</w:t></w:r></w:p>'


def render_docx_bytes(doc: dict[str, Any]) -> bytes:
    """Builds a valid Office Open XML (.docx) document using Python stdlib zipfile + XML."""
    body_parts: list[str] = [
        _docx_paragraph(doc["title"], style="Title"),
        _docx_paragraph(doc["subtitle"], style="Subtitle", italic=True),
        _docx_paragraph(
            f"Tipo: {doc['doc_label']}  |  Fecha: {doc['date']}  |  Norma de citas: {doc['citation_style'].upper()}  |  Fuentes verificadas: {doc['real_sources_count']}",
            style="Normal",
            italic=True,
        ),
    ]
    if doc.get("learned_rules_applied"):
        body_parts.append(_docx_paragraph("Reglas aprendidas aplicadas", style="Heading2"))
        for rule in doc["learned_rules_applied"][:5]:
            body_parts.append(_docx_paragraph(f"• {rule}", style="ListBullet"))

    body_parts.append(_docx_paragraph("Índice de Contenidos", style="Heading1"))
    for item in doc.get("toc") or []:
        body_parts.append(_docx_paragraph(f"• {item}", style="ListBullet"))

    body_parts.append(_docx_paragraph("Resumen", style="Heading1"))
    body_parts.append(_docx_paragraph(doc.get("abstract") or "", style="Normal"))
    if doc.get("keywords"):
        body_parts.append(_docx_paragraph(f"Palabras clave: {', '.join(doc['keywords'])}.", style="Normal", italic=True))

    for sec in doc.get("sections") or []:
        body_parts.append(_docx_paragraph(sec["heading"], style="Heading1"))
        for p in sec.get("paragraphs") or []:
            body_parts.append(_docx_paragraph(p, style="Normal"))
        for b in sec.get("bullets") or []:
            body_parts.append(_docx_paragraph(f"• {b}", style="ListBullet"))

    body_parts.append(_docx_paragraph("Referencias Bibliográficas", style="Heading1", page_break_before=True))
    if doc.get("references"):
        for ref in doc["references"]:
            body_parts.append(_docx_paragraph(ref, style="Normal", hanging=True))
    elif doc.get("no_sources_notice"):
        body_parts.append(_docx_paragraph(doc["no_sources_notice"], style="Normal", italic=True))

    document_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{''.join(body_parts)}"
        '<w:sectPr><w:pgSz w:w="12240" w:h="15840"/>'
        '<w:pgMar w:top="1440" w:right="1440" w:bottom="1440" w:left="1440" w:header="720" w:footer="720" w:gutter="0"/>'
        "</w:sectPr></w:body></w:document>"
    )

    styles_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        '<w:style w:type="paragraph" w:default="1" w:styleId="Normal">'
        '<w:name w:val="Normal"/><w:qFormat/>'
        '<w:pPr><w:spacing w:after="160" w:line="276" w:lineRule="auto"/><w:jc w:val="both"/></w:pPr>'
        '<w:rPr><w:rFonts w:ascii="Calibri" w:hAnsi="Calibri"/><w:sz w:val="22"/></w:rPr>'
        "</w:style>"
        '<w:style w:type="paragraph" w:styleId="Title"><w:name w:val="Title"/><w:basedOn w:val="Normal"/><w:qFormat/>'
        '<w:pPr><w:spacing w:before="120" w:after="80"/><w:jc w:val="left"/></w:pPr>'
        '<w:rPr><w:b/><w:color w:val="1B365D"/><w:sz w:val="36"/></w:rPr></w:style>'
        '<w:style w:type="paragraph" w:styleId="Subtitle"><w:name w:val="Subtitle"/><w:basedOn w:val="Normal"/>'
        '<w:pPr><w:spacing w:after="140"/><w:jc w:val="left"/></w:pPr>'
        '<w:rPr><w:i/><w:color w:val="4A5568"/><w:sz w:val="24"/></w:rPr></w:style>'
        '<w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="heading 1"/><w:basedOn w:val="Normal"/><w:qFormat/>'
        '<w:pPr><w:keepNext/><w:spacing w:before="240" w:after="100"/><w:jc w:val="left"/></w:pPr>'
        '<w:rPr><w:b/><w:color w:val="1B365D"/><w:sz w:val="28"/></w:rPr></w:style>'
        '<w:style w:type="paragraph" w:styleId="Heading2"><w:name w:val="heading 2"/><w:basedOn w:val="Normal"/><w:qFormat/>'
        '<w:pPr><w:keepNext/><w:spacing w:before="180" w:after="80"/><w:jc w:val="left"/></w:pPr>'
        '<w:rPr><w:b/><w:color w:val="2B4C7E"/><w:sz w:val="24"/></w:rPr></w:style>'
        '<w:style w:type="paragraph" w:styleId="ListBullet"><w:name w:val="List Bullet"/><w:basedOn w:val="Normal"/>'
        '<w:pPr><w:ind w:left="480" w:hanging="240"/><w:spacing w:after="100"/><w:jc w:val="left"/></w:pPr></w:style>'
        "</w:styles>"
    )

    content_types_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        '<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
        "</Types>"
    )

    rels_root = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
        "</Relationships>"
    )

    rels_doc = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
        "</Relationships>"
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types_xml.encode("utf-8"))
        zf.writestr("_rels/.rels", rels_root.encode("utf-8"))
        zf.writestr("word/_rels/document.xml.rels", rels_doc.encode("utf-8"))
        zf.writestr("word/styles.xml", styles_xml.encode("utf-8"))
        zf.writestr("word/document.xml", document_xml.encode("utf-8"))
    return buf.getvalue()


def _pdf_winansi_literal(text: str) -> bytes:
    replacements = {
        "\u2014": "--",
        "\u2013": "-",
        "\u2022": "*",
        "\u2018": "'",
        "\u2019": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u2026": "...",
    }
    clean = text or ""
    for src, dst in replacements.items():
        clean = clean.replace(src, dst)
    raw = clean.encode("cp1252", errors="replace")
    out = bytearray()
    for b in raw:
        if b in (ord("\\"), ord("("), ord(")")):
            out.append(ord("\\"))
        out.append(b)
    return bytes(out)


def _wrap_pdf_lines(text: str, max_chars: int) -> list[str]:
    limit = max(12, int(max_chars))
    raw_words = (text or "").split()
    if not raw_words:
        return []
    words: list[str] = []
    for w in raw_words:
        if len(w) <= limit:
            words.append(w)
        else:
            for start in range(0, len(w), limit):
                words.append(w[start : start + limit])
    lines: list[str] = []
    cur = words[0]
    for w in words[1:]:
        if len(cur) + 1 + len(w) <= limit:
            cur = f"{cur} {w}"
        else:
            lines.append(cur)
            cur = w
    lines.append(cur)
    return lines


def _build_pdf_draw_lines(doc: dict[str, Any]) -> list[tuple[str, float, float, str, float, float]]:
    draw_lines: list[tuple[str, float, float, str, float, float]] = []
    for line in _wrap_pdf_lines(doc["title"], 52):
        draw_lines.append(("F2", 16.0, 20.0, line, 0.0, 0.0))
    draw_lines.append(("F3", 10.5, 14.0, doc["subtitle"], 0.0, 4.0))
    draw_lines.append((
        "F1",
        9.0,
        13.0,
        f"Tipo: {doc['doc_label']} | Fecha: {doc['date']} | Normativa: {doc['citation_style'].upper()} | Fuentes reales: {doc['real_sources_count']}",
        0.0,
        10.0,
    ))

    if doc.get("learned_rules_applied"):
        draw_lines.append(("F2", 11.0, 16.0, "Reglas aplicadas de memoria", 0.0, 3.0))
        for r in doc["learned_rules_applied"][:5]:
            for idx_w, line in enumerate(_wrap_pdf_lines(r, 82)):
                prefix = "* " if idx_w == 0 else "  "
                draw_lines.append(("F1", 10.0, 14.0, prefix + line, 12.0, 1.5))
        draw_lines.append(("F1", 10.0, 6.0, "", 0.0, 4.0))

    draw_lines.append(("F2", 12.0, 18.0, "Índice de Contenidos", 0.0, 2.0))
    for item in doc.get("toc") or []:
        draw_lines.append(("F1", 10.0, 14.0, f"- {item}", 10.0, 1.0))
    draw_lines.append(("F1", 10.0, 6.0, "", 0.0, 6.0))

    draw_lines.append(("F2", 12.5, 18.0, "Resumen", 0.0, 3.0))
    for line in _wrap_pdf_lines(doc.get("abstract") or "", 86):
        draw_lines.append(("F1", 10.5, 14.5, line, 0.0, 0.0))
    if doc.get("keywords"):
        draw_lines.append(("F3", 10.0, 14.0, f"Palabras clave: {', '.join(doc['keywords'])}.", 0.0, 8.0))

    for sec in doc.get("sections") or []:
        draw_lines.append(("F2", 12.5, 19.0, sec["heading"], 0.0, 3.0))
        for p in sec.get("paragraphs") or []:
            for line in _wrap_pdf_lines(p, 86):
                draw_lines.append(("F1", 10.5, 14.5, line, 0.0, 0.0))
            draw_lines.append(("F1", 10.5, 5.0, "", 0.0, 2.0))
        for b in sec.get("bullets") or []:
            for idx_w, line in enumerate(_wrap_pdf_lines(b, 82)):
                prefix = "* " if idx_w == 0 else "  "
                draw_lines.append(("F1", 10.0, 14.0, prefix + line, 12.0, 1.5))
        draw_lines.append(("F1", 10.0, 6.0, "", 0.0, 3.0))

    draw_lines.append(("F2", 12.5, 19.0, "Referencias Bibliográficas", 0.0, 4.0))
    if doc.get("references"):
        for ref in doc["references"]:
            for idx_w, line in enumerate(_wrap_pdf_lines(ref, 84)):
                draw_lines.append(("F1", 9.8, 13.5, line, 0.0 if idx_w == 0 else 16.0, 0.0))
            draw_lines.append(("F1", 9.8, 5.0, "", 0.0, 2.0))
    elif doc.get("no_sources_notice"):
        for line in _wrap_pdf_lines(doc["no_sources_notice"], 84):
            draw_lines.append(("F3", 10.0, 14.0, line, 0.0, 0.0))
    return draw_lines


def _paginate_pdf_draw_lines(
    draw_lines: list[tuple[str, float, float, str, float, float]],
    citation_style: str,
) -> list[list[bytes]]:
    margin_x = 56.0
    top_y = 738.0
    bottom_y = 62.0
    pages_ops: list[list[bytes]] = []
    cur_ops: list[bytes] = []
    cur_y = top_y

    for font_ref, font_sz, leading, text, indent_x, gap_after in draw_lines:
        if cur_y - leading < bottom_y:
            pages_ops.append(cur_ops)
            cur_ops = []
            cur_y = top_y
        cur_y -= leading
        if text:
            lit = _pdf_winansi_literal(text)
            x = margin_x + indent_x
            cur_ops.append(
                b"BT /" + font_ref.encode("ascii") + f" {font_sz:.1f} Tf 1 0 0 1 {x:.1f} {cur_y:.1f} Tm (".encode("ascii")
                + lit
                + b") Tj ET"
            )
        cur_y -= gap_after
    if cur_ops or not pages_ops:
        pages_ops.append(cur_ops)

    total_pages = len(pages_ops)
    for idx_p, ops in enumerate(pages_ops, start=1):
        footer = _pdf_winansi_literal(f"NOVA · {citation_style.upper()} · Página {idx_p} de {total_pages}")
        ops.append(b"BT /F3 8.5 Tf 1 0 0 1 56.0 34.0 Tm (" + footer + b") Tj ET")
    return pages_ops


def _assemble_pdf_document(pages_ops: list[list[bytes]]) -> bytes:
    objects: dict[int, bytes] = {
        3: b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
        4: b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>",
        5: b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Oblique /Encoding /WinAnsiEncoding >>",
    }
    page_ids: list[int] = []
    for i, ops in enumerate(pages_ops):
        page_id = 6 + 2 * i
        stream_id = page_id + 1
        page_ids.append(page_id)
        comp_stream = zlib.compress(b"\n".join(ops))
        objects[stream_id] = (
            f"<< /Length {len(comp_stream)} /Filter /FlateDecode >>\nstream\n".encode("ascii")
            + comp_stream
            + b"\nendstream"
        )
        objects[page_id] = (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 3 0 R /F2 4 0 R /F3 5 0 R >> >> "
            f"/Contents {stream_id} 0 R >>"
        ).encode("ascii")

    kids_str = " ".join(f"{pid} 0 R" for pid in page_ids)
    objects[1] = b"<< /Type /Catalog /Pages 2 0 R >>"
    objects[2] = f"<< /Type /Pages /Kids [{kids_str}] /Count {len(page_ids)} >>".encode("ascii")

    max_id = max(objects.keys())
    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets: dict[int, int] = {0: 0}
    for obj_id in range(1, max_id + 1):
        offsets[obj_id] = len(out)
        out.extend(f"{obj_id} 0 obj\n".encode("ascii"))
        out.extend(objects[obj_id])
        out.extend(b"\nendobj\n")

    xref_pos = len(out)
    out.extend(f"xref\n0 {max_id + 1}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for obj_id in range(1, max_id + 1):
        out.extend(f"{offsets[obj_id]:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {max_id + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    return bytes(out)


def render_pdf_bytes(doc: dict[str, Any]) -> bytes:
    """
    Pure-stdlib multi-page PDF 1.4 writer with WinAnsi encoding (full Spanish diacritics),
    automatic line wrapping, compressed page streams, and valid xref offsets.
    """
    draw_lines = _build_pdf_draw_lines(doc)
    pages_ops = _paginate_pdf_draw_lines(draw_lines, str(doc.get("citation_style") or "apa"))
    return _assemble_pdf_document(pages_ops)


def _resolve_default_docs_dir(sandbox: PathSandbox) -> Path:
    for root in sandbox.allowed_roots:
        if root.name.lower() == "workspace":
            return (root / "documents").resolve()
    return (sandbox.allowed_roots[0] / "documents").resolve()


def _normalize_ext_hint(fmt: str) -> str:
    low = fold_accents(fmt or "").strip().lstrip(".")
    return _EXT_MAP.get(low, f".{low}" if low in ("txt", "md", "pdf", "docx") else "")


def _infer_document_ext_hint(raw_query: str, format_hint: str) -> str:
    ext_hint = _normalize_ext_hint(format_hint)
    if ext_hint or not raw_query:
        return ext_hint
    folded = fold_accents(raw_query)
    for kw, mapped_ext in (
        (".docx", ".docx"),
        (".pdf", ".pdf"),
        (".txt", ".txt"),
        (".md", ".md"),
        ("en word", ".docx"),
        ("word", ".docx"),
        ("docx", ".docx"),
        ("en pdf", ".pdf"),
        ("pdf", ".pdf"),
        ("en txt", ".txt"),
        ("txt", ".txt"),
        ("markdown", ".md"),
    ):
        if kw in folded:
            return mapped_ext
    return ""


def _resolve_direct_document_candidate(
    sandbox: PathSandbox,
    raw_query: str,
) -> tuple[Path | None, dict[str, Any] | None]:
    if not raw_query:
        return None, None
    has_sep = "/" in raw_query or "\\" in raw_query
    explicit_ext = Path(raw_query).suffix.lower()
    if explicit_ext in _BLOCKED_DIRECT_EXTENSIONS:
        return None, {
            "ok": False,
            "opened": False,
            "error": f"Extensión bloqueada por seguridad para apertura directa: '{explicit_ext}'.",
        }
    if not (has_sep or re.search(r"\.[a-z0-9]{2,5}$", raw_query, flags=re.IGNORECASE)):
        return None, None
    try:
        validated = sandbox.validate(raw_query, require_exists=True)
        if validated.is_file():
            if validated.suffix.lower() not in SAFE_OPENABLE_DOC_EXTENSIONS:
                return None, {
                    "ok": False,
                    "opened": False,
                    "error": f"Extensión bloqueada por seguridad para apertura directa: '{validated.suffix}'.",
                }
            return validated, None
    except Exception as exc:
        if has_sep or explicit_ext in _BLOCKED_DIRECT_EXTENSIONS:
            return None, {"ok": False, "opened": False, "error": str(exc)}
    return None, None


def _search_workspace_document(sandbox: PathSandbox, raw_query: str, ext_hint: str) -> Path | None:
    docs_dir = _resolve_default_docs_dir(sandbox)
    search_dirs = [docs_dir]
    for r in sandbox.allowed_roots:
        if r.name.lower() == "workspace" and r.exists():
            search_dirs.append(r)
    if not docs_dir.exists() and sandbox.allowed_roots:
        search_dirs.append(sandbox.allowed_roots[0])

    q_tokens = [
        t
        for t in tokenize_normalized(raw_query)
        if t not in {"abre", "abrir", "abreme", "archivo", "documento", "ese", "esa", "el", "la", "en", "txt", "pdf", "word", "docx", "md"}
    ]
    scored: list[tuple[float, float, Path]] = []
    seen_paths: set[Path] = set()
    for base in search_dirs:
        if not base.exists() or not base.is_dir():
            continue
        for p in base.rglob("*"):
            if not p.is_file() or p.suffix.lower() not in SAFE_OPENABLE_DOC_EXTENSIONS:
                continue
            rp = p.resolve()
            if rp in seen_paths or (ext_hint and rp.suffix.lower() != ext_hint):
                continue
            seen_paths.add(rp)
            try:
                sandbox.validate(rp, require_exists=True)
                mtime = rp.stat().st_mtime
            except Exception:
                continue
            stem_fold = fold_accents(rp.stem)
            tok_score = float(sum(1 for tok in q_tokens if tok in stem_fold)) if q_tokens else 0.0
            if base == docs_dir:
                tok_score += 0.25
            scored.append((tok_score, mtime, rp))
    if not scored:
        return None
    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return scored[0][2]


def open_workspace_document_file(
    sandbox: PathSandbox,
    path_or_query: str = "",
    *,
    format_hint: str = "",
    dry_run: bool = False,
) -> dict[str, Any]:
    """
    Safely resolves and opens an authorized workspace document (.txt, .md, .pdf, .docx, .csv, .json).
    Never launches executables or files outside PathSandbox.
    """
    raw_query = (path_or_query or "").strip()
    ext_hint = _infer_document_ext_hint(raw_query, format_hint)
    candidate, err_res = _resolve_direct_document_candidate(sandbox, raw_query)
    if err_res is not None:
        return err_res

    if candidate is None:
        candidate = _search_workspace_document(sandbox, raw_query, ext_hint)

    if candidate is None:
        return {
            "ok": False,
            "opened": False,
            "error": f"No se encontró un documento autorizado coincidente (formato='{ext_hint or 'cualquiera'}').",
        }

    ext = candidate.suffix.lower()
    if ext not in SAFE_OPENABLE_DOC_EXTENSIONS:
        return {
            "ok": False,
            "opened": False,
            "error": f"Extensión no permitida para apertura: '{ext}'.",
        }
    validated_target = sandbox.validate(candidate, require_exists=True)
    if not dry_run and os.name == "nt":
        os.startfile(str(validated_target))
    return {
        "ok": True,
        "opened": not dry_run,
        "dry_run": dry_run,
        "path": str(validated_target),
        "extension": ext,
        "size_bytes": validated_target.stat().st_size,
    }


def _parse_requested_doc_formats(args: dict[str, Any], raw_out_path: str) -> list[str]:
    req_formats: list[str] = []

    def _add_fmt(raw_f: Any) -> None:
        mapped = _normalize_ext_hint(str(raw_f or "")).lstrip(".")
        if mapped in SUPPORTED_DOC_FORMATS and mapped not in req_formats:
            req_formats.append(mapped)

    fmts_raw = args.get("formats")
    if isinstance(fmts_raw, str):
        for token in re.split(r"[,;\s]+", fmts_raw):
            _add_fmt(token)
    elif isinstance(fmts_raw, (list, tuple, set)):
        for f in fmts_raw:
            _add_fmt(f)

    _add_fmt(args.get("format"))

    if raw_out_path:
        out_ext_raw = Path(raw_out_path).suffix.lower()
        if out_ext_raw in _BLOCKED_DIRECT_EXTENSIONS:
            raise ValueError(f"Extensión de salida no permitida por seguridad: '{out_ext_raw}'.")
        out_fmt = _normalize_ext_hint(out_ext_raw).lstrip(".")
        if out_fmt in SUPPORTED_DOC_FORMATS:
            if out_fmt in req_formats:
                req_formats.remove(out_fmt)
            req_formats.insert(0, out_fmt)

    return req_formats or ["docx"]


def _render_document_format_bytes(doc_model: dict[str, Any], fmt: str) -> bytes | None:
    if fmt == "md":
        return render_markdown(doc_model).encode("utf-8")
    if fmt == "txt":
        return render_plain_text(doc_model).encode("utf-8")
    if fmt == "docx":
        return render_docx_bytes(doc_model)
    if fmt == "pdf":
        return render_pdf_bytes(doc_model)
    return None


def register_document_tools(
    registry: InMemoryToolRegistry,
    *,
    sandbox: PathSandbox,
    learning: Any = None,
    retriever: Any = None,
    router: Any = None,
) -> None:
    """Registers complete cited academic document generation & safe document opening tools."""

    def generate_document(args: dict[str, Any]) -> dict[str, Any]:
        topic = str(args.get("topic") or args.get("query") or "Tema de investigación").strip() or "Tema de investigación"
        doc_type = str(args.get("doc_type") or "monografia").strip()
        citation_style = str(args.get("citation_style") or "auto").strip()
        raw_out_path = str(args.get("output_path") or "").strip()
        open_after = bool(args.get("open_after", False))
        dry_run_open = bool(args.get("dry_run", False))
        req_formats = _parse_requested_doc_formats(args, raw_out_path)

        learned_rules = recall_document_rules(learning, retriever, doc_type=doc_type, topic=topic)
        local_notes: list[str] = []
        if retriever is not None and hasattr(retriever, "search"):
            try:
                rag_res = retriever.search(topic, top_k=3)
                for h in rag_res.get("hits") or []:
                    if float(h.get("score") or 0.0) >= 0.08:
                        local_notes.append(str(h.get("text") or "").strip())
            except Exception:
                pass

        sources_override = args.get("sources_override")
        sources: list[dict[str, Any]] = []
        if isinstance(sources_override, list):
            sources = [s for s in sources_override if isinstance(s, dict)]
        else:
            use_web = bool(args.get("use_web", True))
            force_web = bool(args.get("force_web", False))
            is_offline_router = router is not None and bool(getattr(router, "offline_only", False))
            if use_web and (not is_offline_router or force_web):
                sources = fetch_reliable_academic_sources(topic, max_sources=int(args.get("max_sources") or 6))

        doc_model = build_document_model(
            topic=topic,
            doc_type=doc_type,
            citation_style=citation_style,
            learned_rules=learned_rules,
            sources=sources,
            local_notes=local_notes,
            router=router,
        )

        docs_dir = _resolve_default_docs_dir(sandbox)
        default_stem = f"{_slugify_filename(doc_model['doc_type'], 16)}_{_slugify_filename(topic, 32)}"
        is_dir_target = False
        if raw_out_path:
            validated_primary = sandbox.validate(raw_out_path)
            if validated_primary.is_dir() or raw_out_path.endswith(("/", "\\")):
                is_dir_target = True
                base_dir = validated_primary
                base_stem = default_stem
            else:
                base_dir = validated_primary.parent
                base_stem = _slugify_filename(validated_primary.stem, 64) if validated_primary.stem.lower() in _WINDOWS_RESERVED_STEMS else validated_primary.stem
        else:
            base_dir = docs_dir
            base_stem = default_stem

        files_written: list[dict[str, Any]] = []
        for fmt in req_formats:
            use_exact_out = (
                bool(raw_out_path)
                and not is_dir_target
                and len(req_formats) == 1
                and _normalize_ext_hint(Path(raw_out_path).suffix).lstrip(".") == fmt
                and Path(raw_out_path).stem.lower() not in _WINDOWS_RESERVED_STEMS
            )
            target_path = (
                sandbox.validate(raw_out_path)
                if use_exact_out
                else sandbox.validate(base_dir / f"{base_stem}.{fmt}")
            )
            raw_bytes = _render_document_format_bytes(doc_model, fmt)
            if raw_bytes is None:
                continue
            sha = _atomic_write_bytes(target_path, raw_bytes)
            files_written.append({
                "format": fmt,
                "path": str(target_path),
                "bytes": len(raw_bytes),
                "sha256": sha,
            })

        primary_path = files_written[0]["path"] if files_written else ""
        opened = False
        open_result: dict[str, Any] | None = None
        if open_after and primary_path:
            open_result = open_workspace_document_file(sandbox, primary_path, dry_run=dry_run_open)
            opened = bool(open_result.get("opened"))

        return {
            "ok": len(files_written) > 0,
            "doc_type": doc_model["doc_type"],
            "doc_label": doc_model["doc_label"],
            "topic": doc_model["topic"],
            "title": doc_model["title"],
            "citation_style": doc_model["citation_style"],
            "primary_path": primary_path,
            "files": files_written,
            "formats": [f["format"] for f in files_written],
            "word_count": doc_model["word_count"],
            "sections_count": len(doc_model["sections"]),
            "real_sources_count": doc_model["real_sources_count"],
            "citations_verified": doc_model["citations_verified"],
            "applied_rules_count": len(doc_model["learned_rules_applied"]),
            "applied_rules": doc_model["learned_rules_applied"][:5],
            "bibliography": doc_model["references"],
            "generation_mode": doc_model["generation_mode"],
            "opened": opened,
            "open_result": open_result,
        }

    def verify_generate_document(_args: dict[str, Any], out: Any) -> VerificationResult:
        import hashlib

        if not isinstance(out, dict) or not out.get("ok") or not out.get("files"):
            return VerificationResult(verified=False, strategy="multi_format_doc_readback", message="No se generó ningún archivo.")
        verified_files: list[str] = []
        for entry in out.get("files") or []:
            fpath = sandbox.validate(str(entry.get("path") or ""), require_exists=True)
            data = fpath.read_bytes()
            if len(data) < 200 or hashlib.sha256(data).hexdigest() != entry.get("sha256"):
                return VerificationResult(
                    verified=False,
                    strategy="multi_format_doc_readback",
                    message=f"Integridad SHA-256/tamaño inválida en {fpath.name}.",
                )
            fmt = str(entry.get("format") or "").lower()
            if fmt == "docx":
                with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
                    if "word/document.xml" not in zf.namelist():
                        return VerificationResult(verified=False, strategy="multi_format_doc_readback", message="DOCX sin word/document.xml")
                    ET.fromstring(zf.read("word/document.xml"))
            elif fmt == "pdf":
                if not data.startswith(b"%PDF-1.4") or b"%%EOF" not in data[-64:]:
                    return VerificationResult(verified=False, strategy="multi_format_doc_readback", message="PDF sin cabecera o EOF válido")
            verified_files.append(str(fpath))
        return VerificationResult(
            verified=True,
            strategy="multi_format_doc_readback",
            evidence={
                "files": verified_files,
                "word_count": out.get("word_count"),
                "citation_style": out.get("citation_style"),
                "real_sources_count": out.get("real_sources_count"),
            },
        )

    def open_document_tool(args: dict[str, Any]) -> dict[str, Any]:
        return open_workspace_document_file(
            sandbox,
            str(args.get("path_or_query") or args.get("path") or "").strip(),
            format_hint=str(args.get("format_hint") or args.get("format") or "").strip(),
            dry_run=bool(args.get("dry_run", False)),
        )

    def verify_open_document(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok")) and bool(out.get("path"))
        if ok:
            target = sandbox.validate(str(out["path"]), require_exists=True)
            ok = target.is_file() and target.suffix.lower() in SAFE_OPENABLE_DOC_EXTENSIONS
        return VerificationResult(
            verified=ok,
            strategy="workspace_document_opened",
            evidence={"path": (out or {}).get("path"), "extension": (out or {}).get("extension")},
            message="Documento verificado." if ok else str((out or {}).get("error") or "No se pudo verificar el documento."),
        )

    registry.register(
        ToolSpec(
            name="generate_document",
            description=(
                "Redacta documentos académicos completos (monografía, artículo, ensayo, informe) aplicando reglas aprendidas, "
                "fuentes académicas reales verificadas (Crossref, OpenAlex, arXiv; sin autores ficticios), citas formales "
                "(APA 7, IEEE, Vancouver, Chicago) y exportación multi-formato (.docx Word, .pdf, .txt, .md)."
            ),
            risk_level=RiskLevel.R1,
            side_effects=["filesystem_write"],
            reversible=True,
            verification_strategy="multi_format_doc_readback",
            parameters_schema={
                "topic": "string",
                "doc_type": "string",
                "format": "string",
                "formats": "list",
                "citation_style": "string",
                "output_path": "string",
                "use_web": "boolean",
                "open_after": "boolean",
                "dry_run": "boolean",
            },
        ),
        generate_document,
        verify_generate_document,
    )
    registry.register(
        ToolSpec(
            name="open_workspace_document",
            description=(
                "Busca y abre de forma segura un documento generado dentro del workspace autorizado "
                "(.txt, .md, .pdf, .docx, .csv, .json) usando nombre, tema o extensión solicitada."
            ),
            risk_level=RiskLevel.R0,
            verification_strategy="workspace_document_opened",
            parameters_schema={"path_or_query": "string", "format_hint": "string", "dry_run": "boolean"},
        ),
        open_document_tool,
        verify_open_document,
    )
