from __future__ import annotations

import os
import re
import tempfile
import unicodedata
import urllib.parse
import xml.etree.ElementTree as ET
import zlib
from pathlib import Path
from typing import Any

from jarvis.core.contracts import DataSensitivity, RiskLevel, ToolSpec, VerificationResult
from jarvis.observability.logging import redact_secrets
from jarvis.security.sandbox import PathSandbox, PromptInjectionGuard
from jarvis.tools.registry import InMemoryToolRegistry

_EQ_PATTERN = re.compile(r"(\$\$[^$]{3,220}\$\$|\$[^$\n]{3,160}\$|\\begin\{equation\}.*?\\end\{equation\})", re.DOTALL)
_SCI_STOP = {
    "abstract", "introduction", "method", "methods", "results", "conclusion", "references",
    "estudio", "estudios", "modelo", "modelos", "sobre", "entre", "desde", "hasta", "para",
    "como", "with", "from", "that", "this", "have", "were", "using", "based", "analysis",
    "data", "high", "paper", "research", "results", "findings", "section",
}


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = content.encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".sci_", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except Exception:
            pass
        raise


def _extract_pdf_text_stdlib(pdf_bytes: bytes) -> str:
    """Pure-stdlib PDF stream decompressor + literal text extractor (`Tj`/`TJ`) without extra packages."""
    chunks: list[str] = []
    for match in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", pdf_bytes, flags=re.DOTALL):
        raw_stream = match.group(1)
        data = raw_stream
        with_decomp = False
        try:
            data = zlib.decompress(raw_stream)
            with_decomp = True
        except Exception:
            pass
        if with_decomp or b"Tj" in data or b"TJ" in data:
            for txt_m in re.finditer(rb"\(([^()\\]*(?:\\.[^()\\]*)*)\)\s*(?:Tj|'|\"|TJ)", data):
                try:
                    decoded = txt_m.group(1).decode("latin-1", errors="ignore")
                    decoded = decoded.replace("\\n", " ").replace("\\r", " ").replace("\\(", "(").replace("\\)", ")")
                    if any(ch.isalpha() for ch in decoded):
                        chunks.append(decoded)
                except Exception:
                    pass
    if chunks:
        return " ".join(chunks)
    plain = pdf_bytes.decode("latin-1", errors="ignore")
    ascii_runs = re.findall(r"[A-Za-z0-9 ,.;:()%\-+=]{18,}", plain)
    return " ".join(ascii_runs[:120])


def _read_scientific_document(path: Path) -> dict[str, Any]:
    ext = path.suffix.lower()
    if ext == ".pdf":
        text = _extract_pdf_text_stdlib(path.read_bytes())
    else:
        text = path.read_text(encoding="utf-8", errors="replace")

    safe_text = redact_secrets(text[:120000])
    inj_hits = PromptInjectionGuard.detect(safe_text)
    equations = [re.sub(r"\s+", " ", eq.strip()) for eq in _EQ_PATTERN.findall(safe_text)][:12]
    headings = [
        h.strip("# \t")
        for h in re.findall(r"^(?:#{1,4}\s+.+|\\section\*?\{[^}]+\}|(?:Abstract|Resumen|Methodology|Metodolog[íi]a|Results|Resultados|Conclusions?|Conclusiones)\b.*)$", safe_text, flags=re.MULTILINE | re.IGNORECASE)
    ][:15]
    title = headings[0] if headings else path.stem
    return {
        "source_id": path.name,
        "title": title[:160],
        "origin": "local_file",
        "path": str(path),
        "text": safe_text,
        "headings": headings,
        "equations": equations,
        "injection_detected": bool(inj_hits),
    }


def _fetch_online_papers(query: str, max_papers: int = 5) -> list[dict[str, Any]]:
    """Queries arXiv Atom XML + Crossref Works REST APIs concisely."""
    import httpx

    papers: list[dict[str, Any]] = []
    q_enc = urllib.parse.quote_plus(query.strip()[:180])
    per_src = max(1, min(5, max_papers // 2 + 1))

    # 1. arXiv Atom XML API
    try:
        r = httpx.get(
            f"https://export.arxiv.org/api/query?search_query=all:{q_enc}&start=0&max_results={per_src}",
            timeout=5.0,
        )
        if r.status_code == 200:
            root = ET.fromstring(r.text)
            ns = {"a": "http://www.w3.org/2005/Atom"}
            for entry in root.findall("a:entry", ns)[:per_src]:
                title = re.sub(r"\s+", " ", (entry.findtext("a:title", default="", namespaces=ns) or "")).strip()
                summary = re.sub(r"\s+", " ", (entry.findtext("a:summary", default="", namespaces=ns) or "")).strip()
                published = (entry.findtext("a:published", default="", namespaces=ns) or "")[:4]
                link = (entry.findtext("a:id", default="", namespaces=ns) or "").strip()
                authors = [au.findtext("a:name", default="", namespaces=ns) for au in entry.findall("a:author", ns)][:3]
                if title and summary:
                    papers.append({
                        "source_id": link or title[:32],
                        "title": title[:180],
                        "authors": ", ".join(a for a in authors if a),
                        "year": published or "s/f",
                        "origin": "arXiv",
                        "url": link,
                        "text": summary,
                        "equations": _EQ_PATTERN.findall(summary)[:6],
                    })
    except Exception:
        pass

    # 2. Crossref REST API
    try:
        rc = httpx.get(
            f"https://api.crossref.org/works?query={q_enc}&rows={per_src}&select=DOI,title,author,published-print,abstract",
            headers={"User-Agent": "JARVIS-v3/1.0 (local-research-assistant)"},
            timeout=5.0,
        )
        if rc.status_code == 200:
            for item in (rc.json().get("message") or {}).get("items", [])[:per_src]:
                t_list = item.get("title") or []
                title = str(t_list[0]).strip() if t_list else ""
                abs_raw = re.sub(r"<[^>]+>", " ", str(item.get("abstract") or "")).strip()
                doi = str(item.get("DOI") or "")
                yr_parts = ((item.get("published-print") or {}).get("date-parts") or [[""]])[0]
                year = str(yr_parts[0]) if yr_parts and yr_parts[0] else "s/f"
                au_list = [f"{a.get('given', '')} {a.get('family', '')}".strip() for a in (item.get("author") or [])[:3]]
                if title:
                    papers.append({
                        "source_id": doi or title[:32],
                        "title": title[:180],
                        "authors": ", ".join(a for a in au_list if a),
                        "year": year,
                        "origin": "Crossref",
                        "url": f"https://doi.org/{doi}" if doi else "",
                        "text": abs_raw or title,
                        "equations": _EQ_PATTERN.findall(abs_raw)[:4],
                    })
    except Exception:
        pass

    return papers[:max_papers]


def synthesize_scientific_corpus(
    *,
    query_or_topic: str,
    local_docs: list[dict[str, Any]],
    online_papers: list[dict[str, Any]],
    router: Any = None,
) -> dict[str, Any]:
    all_docs = [
        d for d in [*(local_docs if isinstance(local_docs, list) else []), *(online_papers if isinstance(online_papers, list) else [])]
        if isinstance(d, dict)
    ]
    if not all_docs:
        return {
            "ok": False,
            "error": "No se encontraron textos locales ni fuentes académicas para sintetizar.",
        }

    key_findings: list[str] = []
    equations_all: list[str] = []
    methodologies: list[str] = []
    limitations: list[str] = []
    term_freq: dict[str, int] = {}
    bibliography: list[str] = []

    finding_re = re.compile(
        r"\b(?:demuestra|demuestran|muestra|indica|concluye|reduce|mejora|aumenta|achieves|outperforms|demonstrates|shows|significant|p\s*<\s*0\.\d+)\b",
        re.IGNORECASE,
    )
    method_re = re.compile(
        r"\b(?:monte carlo|ewma|garch|ridge|regresi[óo]n|bayesian|transformer|ensamble|simulaci[óo]n|experimento|cross-validation|meta-an[áa]lisis|m[ée]todo|algoritmo)\b",
        re.IGNORECASE,
    )
    limit_re = re.compile(
        r"\b(?:limitaci[óo]n|limitaciones|sesgo|riesgo|supuesto|fuera de muestra|future work|limitation|caveat|uncertainty)\b",
        re.IGNORECASE,
    )

    for idx, doc in enumerate(all_docs, start=1):
        title = str(doc.get("title") or f"Fuente {idx}")
        yr = str(doc.get("year") or "local")
        origin = str(doc.get("origin") or "local")
        ref_extra = doc.get("url") or doc.get("path") or ""
        au = f"{doc['authors']} — " if doc.get("authors") else ""
        bibliography.append(f"[{idx}] {au}{title} ({origin}, {yr}) {ref_extra}".strip())

        txt = str(doc.get("text") or "")
        for eq in doc.get("equations") or []:
            if eq not in equations_all:
                equations_all.append(eq)

        sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", txt) if len(s.strip()) >= 20]
        for s in sentences[:45]:
            if finding_re.search(s) and len(key_findings) < 10:
                key_findings.append(f"[{idx}] {s[:240]}")
            if method_re.search(s) and len(methodologies) < 8:
                methodologies.append(f"[{idx}] {s[:200]}")
            if limit_re.search(s) and len(limitations) < 6:
                limitations.append(f"[{idx}] {s[:200]}")

        ascii_txt = "".join(c for c in unicodedata.normalize("NFKD", txt.lower()) if not unicodedata.combining(c))
        for tok in re.findall(r"[a-z]{5,}", ascii_txt):
            if tok not in _SCI_STOP:
                term_freq[tok] = term_freq.get(tok, 0) + 1

    if not key_findings:
        key_findings = [f"[{i + 1}] {d.get('title')}: {str(d.get('text') or '')[:200]}" for i, d in enumerate(all_docs[:5])]
    if not methodologies:
        methodologies = ["Análisis comparativo de corpus científico y extracción cuantitativa de evidencias."]
    if not limitations:
        limitations = ["Validar reproducibilidad experimental y vigencia temporal de parámetros fuera de muestra."]

    emerging_trends = [t for t, _cnt in sorted(term_freq.items(), key=lambda kv: kv[1], reverse=True)[:10]]
    executive_summary = (
        f"Síntesis científica sobre '{query_or_topic}' ({len(all_docs)} fuentes analizadas, "
        f"{len(key_findings)} hallazgos clave, {len(equations_all)} fórmulas/modelos): "
        + " ".join(key_findings[:2])
    )

    if router is not None and not getattr(router, "offline_only", True):
        try:
            prompt = (
                f"Tema científico: {query_or_topic}\nFuentes: {bibliography[:5]}\n"
                f"Hallazgos: {key_findings[:5]}\nEcuaciones: {equations_all[:4]}\n"
                "Redacta en máximo 4 frases técnicas precisas en español una síntesis integradora citando [1], [2], etc."
            )
            cloud = router.route_and_generate(
                prompt,
                sensitivity=DataSensitivity.WORKSPACE,
                task_tier="plan",
                system="Eres el especialista en investigación académica avanzada de JARVIS v3.0. Usa citas [n] reales.",
            )
            txt = str(cloud.get("text") or "").strip()
            if txt and cloud.get("provider") != "local_offline":
                executive_summary = txt[:650]
        except Exception:
            pass

    return {
        "ok": True,
        "topic": query_or_topic,
        "sources_analyzed": len(all_docs),
        "executive_summary": executive_summary,
        "key_findings": key_findings,
        "equations_and_models": equations_all,
        "methodologies": methodologies,
        "emerging_trends": emerging_trends,
        "limitations_and_open_questions": limitations,
        "bibliography": bibliography,
    }


def register_scientific_research_tool(
    registry: InMemoryToolRegistry,
    *,
    sandbox: PathSandbox,
    learning: Any = None,
    router: Any = None,
    offline_only: bool = False,
) -> None:
    def research_handler(args: dict[str, Any]) -> dict[str, Any]:
        topic = redact_secrets(str(args.get("query_or_topic") or args.get("topic") or "").strip())
        raw_local_arg = args.get("local_paths")
        if isinstance(raw_local_arg, str):
            local_raw = [raw_local_arg] if raw_local_arg.strip() else []
        elif isinstance(raw_local_arg, (list, tuple)):
            local_raw = [x for x in raw_local_arg if x is not None and str(x).strip()]
        else:
            local_raw = []
        include_online = bool(args.get("include_online", True))
        try:
            max_papers = max(1, min(15, int(args.get("max_papers") or 8)))
        except (TypeError, ValueError):
            max_papers = 8
        save_to_rag = bool(args.get("save_to_rag", True))
        export_raw = str(args.get("export_path") or "").strip()
        online_override = args.get("online_papers_override")

        if not topic and not local_raw:
            return {"ok": False, "error": "Indica 'query_or_topic' o rutas locales científicas en 'local_paths'."}

        local_docs: list[dict[str, Any]] = []
        for raw_p in local_raw:
            safe_p = sandbox.validate(str(raw_p))
            if safe_p.exists() and safe_p.is_file():
                local_docs.append(_read_scientific_document(safe_p))

        safe_export = sandbox.validate(export_raw) if export_raw else None

        online_papers: list[dict[str, Any]] = []
        if isinstance(online_override, list):
            online_papers = [p for p in online_override if isinstance(p, dict)][:max_papers]
        elif include_online and not offline_only and topic:
            online_papers = _fetch_online_papers(topic, max_papers=max_papers)

        synth = synthesize_scientific_corpus(
            query_or_topic=topic or (local_docs[0]["title"] if local_docs else "Síntesis científica"),
            local_docs=local_docs,
            online_papers=online_papers,
            router=router,
        )
        if not synth.get("ok"):
            return synth

        saved = False
        if save_to_rag and learning is not None:
            try:
                body = (
                    f"{synth['executive_summary']}\nTendencias: {', '.join(synth['emerging_trends'][:6])}\n"
                    f"Referencias: {' | '.join(synth['bibliography'][:4])}"
                )
                lr = learning.learn(
                    f"Investigación: {synth['topic'][:55]}",
                    body,
                    category="investigacion_cientifica",
                    source="scientific_synthesis",
                    confidence=0.9,
                    tags=["investigacion", "ciencia", *synth["emerging_trends"][:3]],
                )
                saved = bool(lr.get("ok"))
            except Exception:
                saved = False
        synth["saved_to_rag"] = saved

        if safe_export is not None:
            md = [
                f"# Síntesis de Investigación: {synth['topic']}",
                f"\n## Resumen Ejecutivo\n{synth['executive_summary']}",
                "\n## Hallazgos Clave",
                *[f"- {f}" for f in synth["key_findings"]],
                "\n## Ecuaciones y Modelos",
                *([f"- `{eq}`" for eq in synth["equations_and_models"]] or ["- Sin ecuaciones explícitas detectadas."]),
                "\n## Tendencias Emergentes",
                f"- {', '.join(synth['emerging_trends'])}",
                "\n## Limitaciones y Preguntas Abiertas",
                *[f"- {lim}" for lim in synth["limitations_and_open_questions"]],
                "\n## Bibliografía",
                *[f"- {b}" for b in synth["bibliography"]],
            ]
            _atomic_write_text(safe_export, "\n".join(md) + "\n")
            synth["exported_path"] = str(safe_export)

        return synth

    def verify_research(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = (
            isinstance(out, dict)
            and bool(out.get("ok"))
            and int(out.get("sources_analyzed", 0)) >= 1
            and len(out.get("bibliography") or []) >= 1
        )
        return VerificationResult(
            verified=ok,
            strategy="scientific_synthesis_with_citations",
            evidence={
                "sources_analyzed": (out or {}).get("sources_analyzed", 0),
                "saved_to_rag": (out or {}).get("saved_to_rag", False),
            },
        )

    registry.register(
        ToolSpec(
            name="synthesize_scientific_research",
            description=(
                "Procesa y sintetiza textos científicos, técnicos o teóricos especializados (MD, TXT, LaTeX, PDF) "
                "y literatura académica en línea (arXiv + Crossref), extrayendo ecuaciones, hallazgos con citas [n], "
                "metodologías y tendencias."
            ),
            risk_level=RiskLevel.R1,
            side_effects=["memory_write", "rag_index"],
            verification_strategy="scientific_synthesis_with_citations",
            parameters_schema={
                "query_or_topic": "string",
                "local_paths": "array",
                "include_online": "boolean",
                "max_papers": "integer",
                "save_to_rag": "boolean",
                "export_path": "string",
            },
        ),
        research_handler,
        verify_research,
    )
