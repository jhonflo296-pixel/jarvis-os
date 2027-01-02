from __future__ import annotations

import csv
import hashlib
import io
import math
import os
import posixpath
import re
import tempfile
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
import zlib
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as _xml_escape

from jarvis.core.contracts import RiskLevel, ToolSpec, VerificationResult
from jarvis.security.sandbox import PathSandbox, PromptInjectionGuard
from jarvis.tools.registry import InMemoryToolRegistry

# Safety limits for pure-stdlib archive and document parsing
_MAX_TEXT_BYTES = 2_000_000
_MAX_PDF_BYTES = 10_000_000
_MAX_ZIP_ENTRY_BYTES = 20_000_000
_MAX_ZIP_TOTAL_BYTES = 50_000_000
_MAX_XLSX_ROWS = 5_000
_MAX_XLSX_COLS = 256
_DEFAULT_MAX_CHARS = 50_000

_SUPPORTED_READ_EXTS = frozenset({".txt", ".md", ".csv", ".tsv", ".docx", ".xlsx", ".pptx", ".pdf"})
_CELL_REF_RE = re.compile(r"^([A-Za-z]{1,3})([1-9][0-9]{0,6})$")
_INVALID_SHEET_NAME_RE = re.compile(r"[:\\/?*\[\]]")
_SLIDE_NUM_RE = re.compile(r"^ppt/slides/slide(\d+)\.xml$", re.IGNORECASE)
_NOTES_NUM_RE = re.compile(r"notesSlide(\d+)\.xml$", re.IGNORECASE)
_SHEET_NUM_RE = re.compile(r"sheet(\d+)\.xml$", re.IGNORECASE)

# OOXML namespaces
_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_X_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
_P_NS = "http://schemas.openxmlformats.org/presentationml/2006/main"
_R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"


# ---------------------------------------------------------------------------
# Pure-stdlib utilities
# ---------------------------------------------------------------------------


def _fold_accents(text: str) -> str:
    if not text:
        return ""
    if text.isascii():
        return text.lower()
    decomposed = unicodedata.normalize("NFKD", text.lower())
    return "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")


def _strip_xml_illegal(text: str) -> str:
    return "".join(
        ch
        for ch in (text or "")
        if ch in ("\t", "\n", "\r") or (ord(ch) >= 0x20 and ord(ch) not in (0xFFFE, 0xFFFF))
    )


def _escape_xml(text: Any) -> str:
    return _xml_escape(_strip_xml_illegal(str(text)), {'"': "&quot;", "'": "&apos;"})


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _atomic_write_bytes(path: Path, data: bytes) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return _sha256_bytes(data)


def _safe_zip_read(zf: zipfile.ZipFile, member_name: str, *, tracker: list[int] | None = None) -> bytes:
    norm = member_name.lstrip("/")
    if ".." in posixpath.normpath(norm).split("/"):
        raise ValueError(f"Ruta inválida dentro del archivo OOXML: {member_name}")
    info = zf.getinfo(norm)
    if info.file_size > _MAX_ZIP_ENTRY_BYTES:
        raise ValueError(f"Entrada OOXML excede límite de seguridad ({info.file_size} bytes): {norm}")
    with zf.open(info, "r") as fh:
        data = fh.read(_MAX_ZIP_ENTRY_BYTES + 1)
    if len(data) > _MAX_ZIP_ENTRY_BYTES:
        raise ValueError(f"Entrada OOXML descomprimida excede límite de seguridad: {norm}")
    if tracker is not None:
        tracker[0] += len(data)
        if tracker[0] > _MAX_ZIP_TOTAL_BYTES:
            raise ValueError("El tamaño total descomprimido del archivo OOXML excede el límite de seguridad.")
    return data


def _local_tag(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1]
    return tag


def _col_letters_to_index(letters: str) -> int:
    idx = 0
    for ch in letters.upper():
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def _col_index_to_letters(idx: int) -> str:
    if idx < 0:
        raise ValueError(f"Índice de columna inválido: {idx}")
    n = idx + 1
    out: list[str] = []
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out.append(chr(ord("A") + rem))
    return "".join(reversed(out))


def _cell_ref(row_1based: int, col_0based: int) -> str:
    return f"{_col_index_to_letters(col_0based)}{row_1based}"


def _parse_cell_ref(ref: str) -> tuple[int, int] | None:
    m = _CELL_REF_RE.match((ref or "").strip())
    if not m:
        return None
    col_idx = _col_letters_to_index(m.group(1))
    row_idx = int(m.group(2)) - 1
    return row_idx, col_idx


def _sanitize_sheet_name(raw_name: str, fallback: str, used_lower: set[str]) -> str:
    cleaned = _INVALID_SHEET_NAME_RE.sub("_", _strip_xml_illegal(raw_name or "")).strip().strip("'")
    base = (cleaned or fallback)[:31].strip() or fallback
    cand = base
    suffix_n = 2
    while cand.lower() in used_lower:
        tail = f"_{suffix_n}"
        cand = f"{base[: 31 - len(tail)]}{tail}"
        suffix_n += 1
    used_lower.add(cand.lower())
    return cand


def _resolve_output_path(sandbox: PathSandbox, raw_path: str, expected_ext: str) -> Path:
    text = str(raw_path or "").strip()
    if not text:
        raise ValueError(f"Debes indicar la ruta de salida ({expected_ext}).")
    cand = Path(text)
    if not cand.suffix:
        text = f"{text}{expected_ext}"
    elif cand.suffix.lower() != expected_ext:
        raise ValueError(f"Extensión no válida '{cand.suffix}'. Se esperaba '{expected_ext}'.")
    target = sandbox.validate(text)
    if target.exists() and target.is_dir():
        raise IsADirectoryError(f"No se puede sobrescribir un directorio como archivo: {target}")
    return target


def _truncate_text(text: str, max_chars: int) -> tuple[str, bool]:
    if len(text) <= max_chars:
        return text, False
    return text[:max_chars], True


def _decode_text_bytes(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "cp1252"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _try_parse_number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        fval = float(value)
        return fval if math.isfinite(fval) else None
    text = str(value).strip()
    if not text:
        return None
    cleaned = text.replace("$", "").replace("€", "").replace("£", "").replace("¥", "").strip()
    if cleaned.endswith("%"):
        cleaned = cleaned[:-1].strip()
    # Strip thousands commas when formatted like 1,234 or 1,234.56
    if re.fullmatch(r"[+-]?\d{1,3}(?:,\d{3})+(?:\.\d+)?", cleaned):
        cleaned = cleaned.replace(",", "")
    if not re.fullmatch(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?", cleaned):
        return None
    try:
        fval = float(cleaned)
    except ValueError:
        return None
    return fval if math.isfinite(fval) else None


def _coerce_numeric_output(value: float) -> int | float:
    if math.isfinite(value) and value.is_integer() and abs(value) <= 9_007_199_254_740_991:
        return int(value)
    return value


# ---------------------------------------------------------------------------
# Tool 1: read_document_text
# ---------------------------------------------------------------------------


def _read_plain_text(path: Path) -> dict[str, Any]:
    with path.open("rb") as fh:
        raw = fh.read(_MAX_TEXT_BYTES + 1)
    truncated_bytes = len(raw) > _MAX_TEXT_BYTES
    text = _decode_text_bytes(raw[:_MAX_TEXT_BYTES])
    lines = text.splitlines()
    return {
        "extraction_status": "partial" if truncated_bytes else "ok",
        "text": text,
        "line_count": len(lines),
        "word_count": len(text.split()),
        "note": "Archivo truncado al límite de lectura." if truncated_bytes else "",
    }


def _read_delimited_table(path: Path, delimiter: str | None) -> dict[str, Any]:
    with path.open("rb") as fh:
        raw = fh.read(_MAX_TEXT_BYTES + 1)
    truncated_bytes = len(raw) > _MAX_TEXT_BYTES
    content = _decode_text_bytes(raw[:_MAX_TEXT_BYTES])
    if delimiter is None:
        sample = content[:4096]
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
            delim = dialect.delimiter
        except csv.Error:
            delim = ","
    else:
        delim = delimiter

    rows_all = list(csv.reader(io.StringIO(content), delimiter=delim))
    headers = rows_all[0] if rows_all else []
    data_rows = rows_all[1:] if len(rows_all) > 1 else []
    text_lines = [" | ".join(r) for r in rows_all]
    return {
        "extraction_status": "partial" if truncated_bytes else "ok",
        "delimiter": delim,
        "headers": headers,
        "rows": data_rows,
        "tables": [rows_all] if rows_all else [],
        "row_count": len(data_rows),
        "column_count": max((len(r) for r in rows_all), default=0),
        "text": "\n".join(text_lines),
        "note": "Tabla truncada al límite de lectura." if truncated_bytes else "",
    }


def _extract_w_paragraph_text(p_elem: ET.Element) -> str:
    parts: list[str] = []
    for node in p_elem.iter():
        local = _local_tag(node.tag)
        if local == "t" and node.text:
            parts.append(node.text)
        elif local == "tab":
            parts.append("\t")
        elif local in ("br", "cr"):
            parts.append("\n")
    return "".join(parts)


def _read_docx_bytes(data: bytes) -> dict[str, Any]:
    tracker = [0]
    with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
        names = set(zf.namelist())
        if "word/document.xml" not in names:
            raise ValueError("El archivo .docx no contiene 'word/document.xml'.")
        doc_xml = _safe_zip_read(zf, "word/document.xml", tracker=tracker)

    root = ET.fromstring(doc_xml)
    body = root.find(f"{{{_W_NS}}}body")
    if body is None:
        body = root

    paragraphs: list[str] = []
    tables: list[list[list[str]]] = []
    text_blocks: list[str] = []

    for child in body:
        local = _local_tag(child.tag)
        if local == "p":
            txt = _extract_w_paragraph_text(child).strip()
            if txt:
                paragraphs.append(txt)
                text_blocks.append(txt)
        elif local == "tbl":
            tbl_rows: list[list[str]] = []
            for tr in child:
                if _local_tag(tr.tag) != "tr":
                    continue
                row_cells: list[str] = []
                for tc in tr:
                    if _local_tag(tc.tag) != "tc":
                        continue
                    cell_paras = [
                        _extract_w_paragraph_text(p).strip()
                        for p in tc
                        if _local_tag(p.tag) == "p"
                    ]
                    row_cells.append(" / ".join(cp for cp in cell_paras if cp))
                if any(row_cells):
                    tbl_rows.append(row_cells)
            if tbl_rows:
                tables.append(tbl_rows)
                for row in tbl_rows:
                    text_blocks.append(" | ".join(row))

    full_text = "\n".join(text_blocks)
    return {
        "extraction_status": "ok",
        "paragraphs": paragraphs,
        "tables": tables,
        "paragraph_count": len(paragraphs),
        "table_count": len(tables),
        "word_count": len(full_text.split()),
        "text": full_text,
        "note": "",
    }


def _parse_shared_strings(xml_bytes: bytes) -> list[str]:
    root = ET.fromstring(xml_bytes)
    shared: list[str] = []
    for si in root:
        if _local_tag(si.tag) != "si":
            continue
        parts: list[str] = []
        for elem in si.iter():
            if _local_tag(elem.tag) == "t" and elem.text:
                parts.append(elem.text)
        shared.append("".join(parts))
    return shared


def _resolve_xlsx_sheets(zf: zipfile.ZipFile, tracker: list[int]) -> list[tuple[str, str]]:
    names = set(zf.namelist())
    if "xl/workbook.xml" in names:
        rels_map: dict[str, str] = {}
        if "xl/_rels/workbook.xml.rels" in names:
            rels_root = ET.fromstring(_safe_zip_read(zf, "xl/_rels/workbook.xml.rels", tracker=tracker))
            for rel in rels_root:
                if _local_tag(rel.tag) != "Relationship":
                    continue
                rid = rel.attrib.get("Id", "")
                target = rel.attrib.get("Target", "").replace("\\", "/")
                if not rid or not target:
                    continue
                if target.startswith("/"):
                    full_target = target.lstrip("/")
                elif target.startswith("xl/"):
                    full_target = target
                else:
                    full_target = posixpath.normpath(posixpath.join("xl", target))
                rels_map[rid] = full_target

        wb_root = ET.fromstring(_safe_zip_read(zf, "xl/workbook.xml", tracker=tracker))
        sheets: list[tuple[str, str]] = []
        for elem in wb_root.iter():
            if _local_tag(elem.tag) != "sheet":
                continue
            sheet_name = elem.attrib.get("name") or f"Sheet{len(sheets) + 1}"
            rid = elem.attrib.get(f"{{{_R_NS}}}id") or elem.attrib.get("r:id") or ""
            target = rels_map.get(rid, "")
            if target and target in names:
                sheets.append((sheet_name, target))
        if sheets:
            return sheets

    # Fallback: scan xl/worksheets/sheet*.xml sorted numerically
    sheet_files = [n for n in names if n.startswith("xl/worksheets/") and n.lower().endswith(".xml")]

    def _sheet_sort_key(p: str) -> tuple[int, str]:
        m = _SHEET_NUM_RE.search(p)
        return (int(m.group(1)) if m else 999999, p)

    sheet_files.sort(key=_sheet_sort_key)
    return [(Path(p).stem, p) for p in sheet_files]


def _read_xlsx_bytes(data: bytes) -> dict[str, Any]:
    tracker = [0]
    sheets_out: list[dict[str, Any]] = []
    tables_out: list[list[list[str]]] = []
    text_blocks: list[str] = []

    with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
        names = set(zf.namelist())
        shared_strings: list[str] = []
        if "xl/sharedStrings.xml" in names:
            shared_strings = _parse_shared_strings(_safe_zip_read(zf, "xl/sharedStrings.xml", tracker=tracker))
        sheet_entries = _resolve_xlsx_sheets(zf, tracker)
        if not sheet_entries:
            raise ValueError("El archivo .xlsx no contiene hojas de cálculo legibles.")

        truncated_any = False
        for sheet_name, sheet_path in sheet_entries:
            ws_root = ET.fromstring(_safe_zip_read(zf, sheet_path, tracker=tracker))
            cell_values: dict[tuple[int, int], Any] = {}
            formulas: dict[str, str] = {}
            max_r = -1
            max_c = -1
            auto_row = 0

            for elem in ws_root.iter():
                if _local_tag(elem.tag) != "row":
                    continue
                r_attr = elem.attrib.get("r")
                row_idx = (int(r_attr) - 1) if (r_attr and r_attr.isdigit()) else auto_row
                auto_row = row_idx + 1
                if row_idx >= _MAX_XLSX_ROWS:
                    truncated_any = True
                    continue

                auto_col = 0
                for c_elem in elem:
                    if _local_tag(c_elem.tag) != "c":
                        continue
                    ref = c_elem.attrib.get("r", "")
                    parsed_ref = _parse_cell_ref(ref) if ref else None
                    if parsed_ref is not None:
                        c_row, c_col = parsed_ref
                    else:
                        c_row, c_col = row_idx, auto_col
                        ref = _cell_ref(c_row + 1, c_col)
                    auto_col = c_col + 1
                    if c_row >= _MAX_XLSX_ROWS or c_col >= _MAX_XLSX_COLS:
                        truncated_any = True
                        continue

                    c_type = c_elem.attrib.get("t", "")
                    v_text: str | None = None
                    f_text: str | None = None
                    is_parts: list[str] = []
                    for sub in c_elem:
                        st = _local_tag(sub.tag)
                        if st == "v" and sub.text is not None:
                            v_text = sub.text
                        elif st == "f" and sub.text is not None:
                            f_text = sub.text.strip()
                        elif st == "is":
                            for node in sub.iter():
                                if _local_tag(node.tag) == "t" and node.text:
                                    is_parts.append(node.text)

                    val: Any = ""
                    if c_type == "s" and v_text is not None:
                        try:
                            s_idx = int(v_text)
                            val = shared_strings[s_idx] if 0 <= s_idx < len(shared_strings) else ""
                        except ValueError:
                            val = v_text
                    elif c_type == "inlineStr":
                        val = "".join(is_parts)
                    elif c_type == "b" and v_text is not None:
                        val = v_text.strip() in ("1", "true", "TRUE")
                    elif c_type in ("str", "e"):
                        val = v_text or ""
                    elif v_text is not None:
                        parsed_num = _try_parse_number(v_text)
                        val = _coerce_numeric_output(parsed_num) if parsed_num is not None else v_text

                    if f_text:
                        norm_formula = f_text if f_text.startswith("=") else f"={f_text}"
                        formulas[ref.upper()] = norm_formula
                        if val == "" or val is None:
                            val = norm_formula

                    cell_values[(c_row, c_col)] = val
                    if c_row > max_r:
                        max_r = c_row
                    if c_col > max_c:
                        max_c = c_col

            rows_matrix: list[list[Any]] = []
            rows_str_matrix: list[list[str]] = []
            if max_r >= 0 and max_c >= 0:
                for r_i in range(max_r + 1):
                    row_vals = [cell_values.get((r_i, c_i), "") for c_i in range(max_c + 1)]
                    rows_matrix.append(row_vals)
                    rows_str_matrix.append([str(v) if v is not None else "" for v in row_vals])

            sheets_out.append({
                "name": sheet_name,
                "rows": rows_matrix,
                "formulas": formulas,
                "row_count": len(rows_matrix),
                "column_count": (max_c + 1) if max_c >= 0 else 0,
            })
            if rows_str_matrix:
                tables_out.append(rows_str_matrix)

            text_blocks.append(f"[Hoja: {sheet_name}]")
            for row_s in rows_str_matrix:
                if any(cell.strip() for cell in row_s):
                    text_blocks.append(" | ".join(row_s))
            if formulas:
                formula_summary = ", ".join(f"{k}: {v}" for k, v in sorted(formulas.items()))
                text_blocks.append(f"Fórmulas: {formula_summary}")

    return {
        "extraction_status": "partial" if truncated_any else "ok",
        "sheets": sheets_out,
        "sheet_count": len(sheets_out),
        "tables": tables_out,
        "text": "\n".join(text_blocks),
        "note": "Algunas filas o columnas excedieron los límites de lectura." if truncated_any else "",
    }


def _extract_drawing_paragraphs(root: ET.Element) -> list[str]:
    texts: list[str] = []
    for elem in root.iter():
        if _local_tag(elem.tag) != "p":
            continue
        parts: list[str] = []
        for node in elem.iter():
            local = _local_tag(node.tag)
            if local == "t" and node.text:
                parts.append(node.text)
            elif local == "br":
                parts.append("\n")
        line = "".join(parts).strip()
        if line:
            texts.append(line)
    return texts


def _extract_pptx_tables(root: ET.Element) -> list[list[list[str]]]:
    tables: list[list[list[str]]] = []
    for elem in root.iter():
        if _local_tag(elem.tag) != "tbl":
            continue
        rows: list[list[str]] = []
        for tr in elem:
            if _local_tag(tr.tag) != "tr":
                continue
            row: list[str] = []
            for tc in tr:
                if _local_tag(tc.tag) != "tc":
                    continue
                row.append(" / ".join(_extract_drawing_paragraphs(tc)))
            if any(row):
                rows.append(row)
        if rows:
            tables.append(rows)
    return tables


def _read_pptx_bytes(data: bytes) -> dict[str, Any]:
    tracker = [0]
    slides_out: list[dict[str, Any]] = []
    all_tables: list[list[list[str]]] = []
    text_blocks: list[str] = []

    with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
        names = set(zf.namelist())
        slide_entries: list[tuple[int, str]] = []
        for name in names:
            m = _SLIDE_NUM_RE.match(name)
            if m:
                slide_entries.append((int(m.group(1)), name))
        slide_entries.sort(key=lambda item: item[0])
        if not slide_entries:
            raise ValueError("El archivo .pptx no contiene diapositivas en 'ppt/slides/'.")

        for slide_num, slide_path in slide_entries:
            slide_root = ET.fromstring(_safe_zip_read(zf, slide_path, tracker=tracker))
            paragraphs = _extract_drawing_paragraphs(slide_root)
            slide_tables = _extract_pptx_tables(slide_root)
            all_tables.extend(slide_tables)

            # Resolve speaker notes via slide rels if present
            notes_text = ""
            rels_path = f"ppt/slides/_rels/slide{slide_num}.xml.rels"
            notes_target = ""
            if rels_path in names:
                rels_root = ET.fromstring(_safe_zip_read(zf, rels_path, tracker=tracker))
                for rel in rels_root:
                    if _local_tag(rel.tag) != "Relationship":
                        continue
                    rel_type = rel.attrib.get("Type", "")
                    target = rel.attrib.get("Target", "").replace("\\", "/")
                    if "notesSlide" in rel_type or _NOTES_NUM_RE.search(target):
                        if target.startswith("/"):
                            notes_target = target.lstrip("/")
                        else:
                            notes_target = posixpath.normpath(posixpath.join("ppt/slides", target))
                        break
            if not notes_target:
                fallback_notes = f"ppt/notesSlides/notesSlide{slide_num}.xml"
                if fallback_notes in names:
                    notes_target = fallback_notes

            if notes_target and notes_target in names:
                notes_root = ET.fromstring(_safe_zip_read(zf, notes_target, tracker=tracker))
                # Exclude slide number placeholders if any (usually plain digit matching slide_num)
                notes_paras = [p for p in _extract_drawing_paragraphs(notes_root) if p != str(slide_num)]
                notes_text = "\n".join(notes_paras)

            title = paragraphs[0] if paragraphs else ""
            body_texts = paragraphs[1:] if len(paragraphs) > 1 else []
            slides_out.append({
                "number": slide_num,
                "title": title,
                "texts": paragraphs,
                "bullets": body_texts,
                "tables": slide_tables,
                "notes": notes_text,
            })

            text_blocks.append(f"[Diapositiva {slide_num}]")
            for p in paragraphs:
                text_blocks.append(p)
            for tbl in slide_tables:
                for row in tbl:
                    text_blocks.append(" | ".join(row))
            if notes_text:
                text_blocks.append(f"Notas: {notes_text}")

    return {
        "extraction_status": "ok",
        "slides": slides_out,
        "slide_count": len(slides_out),
        "tables": all_tables,
        "text": "\n".join(text_blocks),
        "note": "",
    }


def _decode_pdf_literal_string(raw: bytes) -> str:
    out = bytearray()
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if ch == 0x5C and i + 1 < n:  # backslash
            nxt = raw[i + 1]
            if nxt == ord("n"):
                out.append(0x0A)
                i += 2
            elif nxt == ord("r"):
                out.append(0x0D)
                i += 2
            elif nxt == ord("t"):
                out.append(0x09)
                i += 2
            elif nxt == ord("b"):
                out.append(0x08)
                i += 2
            elif nxt == ord("f"):
                out.append(0x0C)
                i += 2
            elif nxt in (ord("("), ord(")"), ord("\\")):
                out.append(nxt)
                i += 2
            elif nxt in (0x0A, 0x0D):
                i += 2
                if nxt == 0x0D and i < n and raw[i] == 0x0A:
                    i += 1
            elif 0x30 <= nxt <= 0x37:  # octal escape up to 3 digits
                j = i + 1
                oct_digits = []
                while j < n and j < i + 4 and 0x30 <= raw[j] <= 0x37:
                    oct_digits.append(chr(raw[j]))
                    j += 1
                out.append(int("".join(oct_digits), 8) & 0xFF)
                i = j
            else:
                out.append(nxt)
                i += 2
        else:
            out.append(ch)
            i += 1
    if out.startswith(b"\xfe\xff"):
        return out[2:].decode("utf-16-be", errors="replace")
    return out.decode("latin-1", errors="replace")


def _decode_pdf_hex_string(hex_bytes: bytes) -> str:
    cleaned = re.sub(rb"\s+", b"", hex_bytes)
    if len(cleaned) % 2 == 1:
        cleaned += b"0"
    try:
        decoded = bytes.fromhex(cleaned.decode("ascii"))
    except (ValueError, UnicodeDecodeError):
        return ""
    if decoded.startswith(b"\xfe\xff"):
        return decoded[2:].decode("utf-16-be", errors="replace")
    return decoded.decode("latin-1", errors="replace")


def _extract_pdf_text_from_stream(stream_bytes: bytes) -> list[str]:
    snippets: list[str] = []
    for bt_match in re.finditer(rb"\bBT\b(.*?)\bET\b", stream_bytes, flags=re.DOTALL):
        block = bt_match.group(1)
        block_parts: list[str] = []
        i = 0
        n = len(block)
        while i < n:
            b = block[i]
            if b == ord("("):
                # Read balanced literal string
                depth = 1
                i += 1
                start = i
                while i < n and depth > 0:
                    if block[i] == 0x5C and i + 1 < n:
                        i += 2
                        continue
                    if block[i] == ord("("):
                        depth += 1
                    elif block[i] == ord(")"):
                        depth -= 1
                        if depth == 0:
                            break
                    i += 1
                raw_lit = block[start:i]
                i += 1
                txt = _decode_pdf_literal_string(raw_lit)
                if txt:
                    block_parts.append(txt)
            elif b == ord("<") and (i + 1 >= n or block[i + 1] != ord("<")):
                end = block.find(b">", i + 1)
                if end == -1:
                    break
                txt = _decode_pdf_hex_string(block[i + 1 : end])
                if txt:
                    block_parts.append(txt)
                i = end + 1
            elif b == ord("T") and i + 1 < n and block[i + 1] in (ord("*"), ord("d"), ord("D")):
                block_parts.append("\n")
                i += 2
            else:
                i += 1
        joined = "".join(block_parts)
        cleaned = re.sub(r"[ \t]+", " ", joined).strip()
        if cleaned:
            snippets.append(cleaned)
    return snippets


def _is_readable_pdf_text(text: str) -> bool:
    if not text.strip():
        return False
    printable = sum(1 for ch in text if ch.isprintable() or ch in "\n\r\t")
    if printable / max(len(text), 1) < 0.85:
        return False
    alpha_num = sum(1 for ch in text if ch.isalnum())
    return alpha_num >= 3


def _read_pdf_file(path: Path) -> dict[str, Any]:
    with path.open("rb") as fh:
        raw = fh.read(_MAX_PDF_BYTES + 1)
    truncated_bytes = len(raw) > _MAX_PDF_BYTES
    data = raw[:_MAX_PDF_BYTES]

    if not data.lstrip()[:8].startswith(b"%PDF-"):
        return {
            "extraction_status": "invalid_pdf",
            "page_count": 0,
            "text": "",
            "note": "El archivo no tiene una cabecera PDF válida (%PDF-).",
        }

    page_count = len(re.findall(rb"/Type\s*/Page\b(?!s)", data))
    has_images = bool(re.search(rb"/Subtype\s*/Image\b", data))
    has_unsupported_filters = bool(re.search(rb"/(?:DCTDecode|JPXDecode|JBIG2Decode|CCITTFaxDecode)\b", data))

    extracted_parts: list[str] = []
    failed_streams = 0
    total_streams = 0
    decompressed_budget = 0

    for m in re.finditer(rb"(<<.{0,2000}?>>)\s*stream\r?\n(.*?)\r?\n?endstream", data, flags=re.DOTALL):
        total_streams += 1
        header = m.group(1)
        body = m.group(2)
        if b"/FlateDecode" in header:
            try:
                decompressed = zlib.decompress(body)
            except zlib.error:
                failed_streams += 1
                continue
        elif b"/Filter" in header:
            # Image or unsupported stream filter; do not pretend to decode it
            continue
        else:
            decompressed = body

        decompressed_budget += len(decompressed)
        if decompressed_budget > _MAX_ZIP_TOTAL_BYTES:
            truncated_bytes = True
            break

        if b"BT" in decompressed and b"ET" in decompressed:
            extracted_parts.extend(_extract_pdf_text_from_stream(decompressed))

    text = "\n".join(extracted_parts).strip()
    if _is_readable_pdf_text(text):
        partial = truncated_bytes or failed_streams > 0 or (has_images and len(text) < 40)
        note = ""
        if partial:
            note = (
                "Extracción parcial con parser stdlib (el PDF contiene imágenes, streams no "
                "decodificados o fue truncado)."
            )
        return {
            "extraction_status": "partial" if partial else "ok",
            "page_count": page_count,
            "stream_count": total_streams,
            "failed_streams": failed_streams,
            "has_images": has_images,
            "word_count": len(text.split()),
            "text": text,
            "note": note,
        }

    reason_bits: list[str] = []
    if has_images or has_unsupported_filters:
        reason_bits.append("contiene imágenes/streams escaneados")
    if failed_streams > 0:
        reason_bits.append(f"{failed_streams} stream(s) FlateDecode no legibles")
    if not reason_bits:
        reason_bits.append("no se encontraron bloques de texto legibles (BT/ET) o usa fuentes/CMaps codificados")

    return {
        "extraction_status": "unreadable_scanned_pdf",
        "page_count": page_count,
        "stream_count": total_streams,
        "failed_streams": failed_streams,
        "has_images": has_images,
        "word_count": 0,
        "text": "",
        "note": (
            f"PDF no legible con extracción básica stdlib ({'; '.join(reason_bits)}). "
            "Se requiere OCR o un extractor especializado; no se generó texto ficticio."
        ),
    }


def _read_document_text_impl(sandbox: PathSandbox, raw_path: str, max_chars: int = _DEFAULT_MAX_CHARS) -> dict[str, Any]:
    path_str = str(raw_path or "").strip()
    if not path_str:
        raise ValueError("Debes indicar la ruta del documento a leer.")
    target = sandbox.validate(path_str, require_exists=True)
    if not target.is_file():
        raise IsADirectoryError(f"La ruta no es un archivo regular: {target}")

    ext = target.suffix.lower()
    if ext not in _SUPPORTED_READ_EXTS:
        supported = ", ".join(sorted(_SUPPORTED_READ_EXTS))
        raise ValueError(f"Formato no soportado '{ext}'. Formatos válidos: {supported}.")

    cap = max(100, min(200_000, int(max_chars)))
    size_bytes = target.stat().st_size
    file_hash = _sha256_file(target)

    if ext in (".txt", ".md"):
        parsed = _read_plain_text(target)
    elif ext == ".csv":
        parsed = _read_delimited_table(target, delimiter=None)
    elif ext == ".tsv":
        parsed = _read_delimited_table(target, delimiter="\t")
    elif ext == ".docx":
        parsed = _read_docx_bytes(target.read_bytes())
    elif ext == ".xlsx":
        parsed = _read_xlsx_bytes(target.read_bytes())
    elif ext == ".pptx":
        parsed = _read_pptx_bytes(target.read_bytes())
    else:  # .pdf
        parsed = _read_pdf_file(target)

    raw_text = str(parsed.pop("text", "") or "")
    text_out, text_truncated = _truncate_text(raw_text, cap)
    out: dict[str, Any] = {
        "ok": True,
        "path": str(target),
        "format": ext.lstrip("."),
        "size_bytes": size_bytes,
        "sha256": file_hash,
        "text": text_out,
        "truncated": text_truncated,
        "wrapped": PromptInjectionGuard.wrap_untrusted(str(target), text_out),
    }
    out.update(parsed)
    return out


# ---------------------------------------------------------------------------
# Tool 2: create_spreadsheet_xlsx
# ---------------------------------------------------------------------------


def _normalize_formulas(raw_formulas: Any) -> dict[str, str]:
    normalized: dict[str, str] = {}
    if not raw_formulas:
        return normalized
    if isinstance(raw_formulas, dict):
        for ref, formula in raw_formulas.items():
            ref_clean = str(ref or "").strip().upper()
            if _parse_cell_ref(ref_clean) is None:
                raise ValueError(f"Referencia de celda inválida en fórmula: '{ref}'")
            f_clean = str(formula or "").strip()
            if f_clean.startswith("="):
                f_clean = f_clean[1:].strip()
            if not f_clean:
                raise ValueError(f"Fórmula vacía para celda '{ref_clean}'")
            normalized[ref_clean] = f_clean
    elif isinstance(raw_formulas, list):
        for item in raw_formulas:
            if not isinstance(item, dict):
                raise ValueError("Cada entrada en 'formulas' debe ser un objeto con 'cell' y 'formula'.")
            ref_clean = str(item.get("cell") or "").strip().upper()
            if _parse_cell_ref(ref_clean) is None:
                raise ValueError(f"Referencia de celda inválida en fórmula: '{ref_clean}'")
            f_clean = str(item.get("formula") or "").strip()
            if f_clean.startswith("="):
                f_clean = f_clean[1:].strip()
            if not f_clean:
                raise ValueError(f"Fórmula vacía para celda '{ref_clean}'")
            normalized[ref_clean] = f_clean
    else:
        raise ValueError("'formulas' debe ser un diccionario {'B6': '=SUM(B2:B5)'} o una lista de {'cell', 'formula'}.")
    return normalized


def _build_xlsx_bytes(sheets: list[dict[str, Any]], *, creator: str = "Jarvis OS") -> tuple[bytes, list[dict[str, Any]]]:
    if not isinstance(sheets, list) or not sheets:
        raise ValueError("Debes proporcionar una lista no vacía de hojas en 'sheets'.")

    shared_strings: list[str] = []
    shared_index: dict[str, int] = {}

    def _intern_string(val: str) -> int:
        clean = _strip_xml_illegal(val)
        idx = shared_index.get(clean)
        if idx is None:
            idx = len(shared_strings)
            shared_strings.append(clean)
            shared_index[clean] = idx
        return idx

    used_names: set[str] = set()
    prepared_meta: list[dict[str, Any]] = []
    worksheet_xmls: list[bytes] = []

    for s_idx, raw_sheet in enumerate(sheets, start=1):
        if not isinstance(raw_sheet, dict):
            raise ValueError(f"La hoja #{s_idx} debe ser un diccionario.")
        sheet_name = _sanitize_sheet_name(str(raw_sheet.get("name") or ""), f"Sheet{s_idx}", used_names)
        headers = list(raw_sheet.get("headers") or [])
        raw_rows = list(raw_sheet.get("rows") or [])
        formulas = _normalize_formulas(raw_sheet.get("formulas"))

        # Allow rows as list[dict] when headers are given or derivable
        if raw_rows and all(isinstance(r, dict) for r in raw_rows):
            if not headers:
                seen_keys: list[str] = []
                for r in raw_rows:
                    for k in r.keys():
                        ks = str(k)
                        if ks not in seen_keys:
                            seen_keys.append(ks)
                headers = seen_keys
            rows_2d: list[list[Any]] = [[r.get(h, "") for h in headers] for r in raw_rows]
        else:
            rows_2d = [list(r) if isinstance(r, (list, tuple)) else [r] for r in raw_rows]

        # Grid map: row_1based -> {col_0based -> (kind, value, style_idx)}
        grid: dict[int, dict[int, tuple[str, Any, int]]] = {}
        col_widths: dict[int, int] = {}

        def _track_width(c_idx: int, text_repr: str) -> None:
            w = min(50, max(10, len(text_repr) + 3))
            if w > col_widths.get(c_idx, 0):
                col_widths[c_idx] = w

        def _put_cell(r1: int, c0: int, val: Any, style_idx: int = 0) -> None:
            if val is None or val == "":
                return
            row_map = grid.setdefault(r1, {})
            if isinstance(val, bool):
                row_map[c0] = ("b", "1" if val else "0", style_idx)
                _track_width(c0, "TRUE")
            elif isinstance(val, (int, float)):
                if not math.isfinite(float(val)):
                    row_map[c0] = ("s", _intern_string(str(val)), style_idx)
                    _track_width(c0, str(val))
                else:
                    row_map[c0] = ("n", repr(val) if isinstance(val, float) else str(val), style_idx)
                    _track_width(c0, str(val))
            else:
                sval = str(val)
                row_map[c0] = ("s", _intern_string(sval), style_idx)
                _track_width(c0, sval)

        start_row = 1
        if headers:
            for c_idx, h in enumerate(headers):
                _put_cell(1, c_idx, str(h), style_idx=1)
            start_row = 2

        for offset, row in enumerate(rows_2d):
            r1 = start_row + offset
            for c_idx, val in enumerate(row):
                _put_cell(r1, c_idx, val, style_idx=0)

        for ref, expr in formulas.items():
            parsed = _parse_cell_ref(ref)
            assert parsed is not None
            r0, c0 = parsed
            grid.setdefault(r0 + 1, {})[c0] = ("f", _strip_xml_illegal(expr), 2)
            _track_width(c0, expr)

        max_r = max(grid.keys(), default=1)
        max_c = max((max(cols.keys()) for cols in grid.values() if cols), default=0)
        dim_ref = f"A1:{_cell_ref(max_r, max_c)}"

        cols_xml = ""
        if col_widths:
            col_entries = [
                f'<col min="{c + 1}" max="{c + 1}" width="{w}" customWidth="1"/>'
                for c, w in sorted(col_widths.items())
            ]
            cols_xml = f"<cols>{''.join(col_entries)}</cols>"

        row_xml_parts: list[str] = []
        for r1 in sorted(grid.keys()):
            cols_map = grid[r1]
            cell_parts: list[str] = []
            for c0 in sorted(cols_map.keys()):
                kind, payload, style_idx = cols_map[c0]
                ref = _cell_ref(r1, c0)
                if kind == "s":
                    cell_parts.append(f'<c r="{ref}" s="{style_idx}" t="s"><v>{payload}</v></c>')
                elif kind == "n":
                    cell_parts.append(f'<c r="{ref}" s="{style_idx}"><v>{payload}</v></c>')
                elif kind == "b":
                    cell_parts.append(f'<c r="{ref}" s="{style_idx}" t="b"><v>{payload}</v></c>')
                elif kind == "f":
                    cell_parts.append(f'<c r="{ref}" s="{style_idx}"><f>{_escape_xml(payload)}</f></c>')
            if cell_parts:
                row_xml_parts.append(f'<row r="{r1}">{"".join(cell_parts)}</row>')

        ws_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<worksheet xmlns="{_X_NS}" xmlns:r="{_R_NS}">'
            f'<dimension ref="{dim_ref}"/>'
            '<sheetViews><sheetView workbookViewId="0"/></sheetViews>'
            '<sheetFormatPr defaultRowHeight="15"/>'
            f"{cols_xml}"
            f'<sheetData>{"".join(row_xml_parts)}</sheetData>'
            "</worksheet>"
        )
        worksheet_xmls.append(ws_xml.encode("utf-8"))
        prepared_meta.append({
            "name": sheet_name,
            "row_count": len(rows_2d) + (1 if headers else 0),
            "data_row_count": len(rows_2d),
            "formula_count": len(formulas),
            "formulas": {k: f"={v}" for k, v in sorted(formulas.items())},
        })

    # Shared strings XML
    si_parts = [f'<si><t xml:space="preserve">{_escape_xml(s)}</t></si>' for s in shared_strings]
    sst_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<sst xmlns="{_X_NS}" count="{len(shared_strings)}" uniqueCount="{len(shared_strings)}">'
        f'{"".join(si_parts)}'
        "</sst>"
    ).encode("utf-8")

    # Styles XML (0: regular, 1: bold header w/ subtle fill, 2: bold formula)
    styles_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<styleSheet xmlns="{_X_NS}">'
        '<fonts count="2">'
        '<font><sz val="11"/><name val="Calibri"/></font>'
        '<font><b/><sz val="11"/><name val="Calibri"/></font>'
        "</fonts>"
        '<fills count="3">'
        '<fill><patternFill patternType="none"/></fill>'
        '<fill><patternFill patternType="gray125"/></fill>'
        '<fill><patternFill patternType="solid"><fgColor rgb="FFE8EEF5"/><bgColor indexed="64"/></patternFill></fill>'
        "</fills>"
        '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
        '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
        '<cellXfs count="3">'
        '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
        '<xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1"/>'
        '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/>'
        "</cellXfs>"
        '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
        "</styleSheet>"
    ).encode("utf-8")

    sheet_tags = [
        f'<sheet name="{_escape_xml(meta["name"])}" sheetId="{idx}" r:id="rId{idx}"/>'
        for idx, meta in enumerate(prepared_meta, start=1)
    ]
    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<workbook xmlns="{_X_NS}" xmlns:r="{_R_NS}">'
        f'<sheets>{"".join(sheet_tags)}</sheets>'
        "</workbook>"
    ).encode("utf-8")

    wb_rels_parts = [
        f'<Relationship Id="rId{idx}" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        f'Target="worksheets/sheet{idx}.xml"/>'
        for idx in range(1, len(prepared_meta) + 1)
    ]
    next_rid = len(prepared_meta) + 1
    wb_rels_parts.append(
        f'<Relationship Id="rId{next_rid}" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" '
        'Target="styles.xml"/>'
    )
    wb_rels_parts.append(
        f'<Relationship Id="rId{next_rid + 1}" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/sharedStrings" '
        'Target="sharedStrings.xml"/>'
    )
    workbook_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<Relationships xmlns="{_REL_NS}">{"".join(wb_rels_parts)}</Relationships>'
    ).encode("utf-8")

    sheet_overrides = [
        f'<Override PartName="/xl/worksheets/sheet{idx}.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        for idx in range(1, len(prepared_meta) + 1)
    ]
    content_types_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        f'{"".join(sheet_overrides)}'
        '<Override PartName="/xl/styles.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        '<Override PartName="/xl/sharedStrings.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/>'
        '<Override PartName="/docProps/core.xml" '
        'ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>'
        '<Override PartName="/docProps/app.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/>'
        "</Types>"
    ).encode("utf-8")

    root_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<Relationships xmlns="{_REL_NS}">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="xl/workbook.xml"/>'
        '<Relationship Id="rId2" '
        'Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" '
        'Target="docProps/core.xml"/>'
        '<Relationship Id="rId3" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/extended-properties" '
        'Target="docProps/app.xml"/>'
        "</Relationships>"
    ).encode("utf-8")

    core_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/">'
        f"<dc:creator>{_escape_xml(creator)}</dc:creator>"
        "</cp:coreProperties>"
    ).encode("utf-8")

    app_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties">'
        "<Application>Jarvis OS Office Suite</Application>"
        "</Properties>"
    ).encode("utf-8")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types_xml)
        zf.writestr("_rels/.rels", root_rels_xml)
        zf.writestr("docProps/core.xml", core_xml)
        zf.writestr("docProps/app.xml", app_xml)
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", workbook_rels_xml)
        zf.writestr("xl/styles.xml", styles_xml)
        zf.writestr("xl/sharedStrings.xml", sst_xml)
        for idx, ws_bytes in enumerate(worksheet_xmls, start=1):
            zf.writestr(f"xl/worksheets/sheet{idx}.xml", ws_bytes)

    return buf.getvalue(), prepared_meta


# ---------------------------------------------------------------------------
# Tool 3: create_presentation_pptx
# ---------------------------------------------------------------------------


def _build_pptx_theme_xml() -> bytes:
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<a:theme xmlns:a="{_A_NS}" name="Jarvis Theme">'
        "<a:themeElements>"
        '<a:clrScheme name="Jarvis">'
        '<a:dk1><a:srgbClr val="1E293B"/></a:dk1>'
        '<a:lt1><a:srgbClr val="FFFFFF"/></a:lt1>'
        '<a:dk2><a:srgbClr val="0F172A"/></a:dk2>'
        '<a:lt2><a:srgbClr val="F1F5F9"/></a:lt2>'
        '<a:accent1><a:srgbClr val="2563EB"/></a:accent1>'
        '<a:accent2><a:srgbClr val="0EA5E9"/></a:accent2>'
        '<a:accent3><a:srgbClr val="10B981"/></a:accent3>'
        '<a:accent4><a:srgbClr val="F59E0B"/></a:accent4>'
        '<a:accent5><a:srgbClr val="8B5CF6"/></a:accent5>'
        '<a:accent6><a:srgbClr val="EF4444"/></a:accent6>'
        '<a:hlink><a:srgbClr val="2563EB"/></a:hlink>'
        '<a:folHlink><a:srgbClr val="7C3AED"/></a:folHlink>'
        "</a:clrScheme>"
        '<a:fontScheme name="Jarvis">'
        '<a:majorFont><a:latin typeface="Calibri"/></a:majorFont>'
        '<a:minorFont><a:latin typeface="Calibri"/></a:minorFont>'
        "</a:fontScheme>"
        '<a:fmtScheme name="Jarvis">'
        "<a:fillStyleLst>"
        '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'
        '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'
        '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'
        "</a:fillStyleLst>"
        "<a:lnStyleLst>"
        '<a:ln w="9525"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln>'
        '<a:ln w="25400"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln>'
        '<a:ln w="38100"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln>'
        "</a:lnStyleLst>"
        "<a:effectStyleLst>"
        "<a:effectStyle><a:effectLst/></a:effectStyle>"
        "<a:effectStyle><a:effectLst/></a:effectStyle>"
        "<a:effectStyle><a:effectLst/></a:effectStyle>"
        "</a:effectStyleLst>"
        "<a:bgFillStyleLst>"
        '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'
        '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'
        '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'
        "</a:bgFillStyleLst>"
        "</a:fmtScheme>"
        "</a:themeElements>"
        "</a:theme>"
    ).encode("utf-8")


def _build_slide_xml(title: str, bullets: list[str]) -> bytes:
    # 16:9 slide: 12192000 x 6858000 EMU
    bullet_paras: list[str] = []
    for b in bullets:
        b_clean = str(b or "").strip()
        if not b_clean:
            continue
        bullet_paras.append(
            "<a:p>"
            '<a:pPr marL="342900" indent="-228600" algn="l">'
            '<a:spcAft><a:spcPts val="1000"/></a:spcAft>'
            '<a:buClr><a:srgbClr val="2563EB"/></a:buClr>'
            '<a:buChar char="•"/>'
            "</a:pPr>"
            '<a:r><a:rPr lang="es-ES" sz="2000" dirty="0">'
            '<a:solidFill><a:srgbClr val="1E293B"/></a:solidFill>'
            f'</a:rPr><a:t>{_escape_xml(b_clean)}</a:t></a:r>'
            "</a:p>"
        )
    if not bullet_paras:
        bullet_paras.append('<a:p><a:endParaRPr lang="es-ES"/></a:p>')

    title_shape = (
        "<p:sp>"
        "<p:nvSpPr>"
        '<p:cNvPr id="3" name="Title"/>'
        "<p:cNvSpPr><a:spLocks noGrp=\"1\"/></p:cNvSpPr>"
        '<p:nvPr><p:ph type="title"/></p:nvPr>'
        "</p:nvSpPr>"
        "<p:spPr>"
        '<a:xfrm><a:off x="685800" y="548640"/><a:ext cx="10820400" cy="1097280"/></a:xfrm>'
        '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom>'
        "</p:spPr>"
        "<p:txBody>"
        '<a:bodyPr wrap="square" anchor="ctr"/>'
        "<a:lstStyle/>"
        "<a:p>"
        '<a:r><a:rPr lang="es-ES" sz="3200" b="1" dirty="0">'
        '<a:solidFill><a:srgbClr val="0F172A"/></a:solidFill>'
        f'</a:rPr><a:t>{_escape_xml(title)}</a:t></a:r>'
        "</a:p>"
        "</p:txBody>"
        "</p:sp>"
    )

    body_shape = (
        "<p:sp>"
        "<p:nvSpPr>"
        '<p:cNvPr id="4" name="Content"/>'
        "<p:cNvSpPr><a:spLocks noGrp=\"1\"/></p:cNvSpPr>"
        '<p:nvPr><p:ph idx="1"/></p:nvPr>'
        "</p:nvSpPr>"
        "<p:spPr>"
        '<a:xfrm><a:off x="685800" y="1828800"/><a:ext cx="10820400" cy="4343400"/></a:xfrm>'
        '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom>'
        "</p:spPr>"
        "<p:txBody>"
        '<a:bodyPr wrap="square" lIns="91440" tIns="91440" rIns="91440" bIns="91440"/>'
        "<a:lstStyle/>"
        f'{"".join(bullet_paras)}'
        "</p:txBody>"
        "</p:sp>"
    )

    accent_bar = (
        "<p:sp>"
        "<p:nvSpPr>"
        '<p:cNvPr id="2" name="AccentBar"/>'
        "<p:cNvSpPr/>"
        "<p:nvPr/>"
        "</p:nvSpPr>"
        "<p:spPr>"
        '<a:xfrm><a:off x="0" y="0"/><a:ext cx="12192000" cy="114300"/></a:xfrm>'
        '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom>'
        '<a:solidFill><a:srgbClr val="2563EB"/></a:solidFill>'
        "<a:ln><a:noFill/></a:ln>"
        "</p:spPr>"
        "</p:sp>"
    )

    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<p:sld xmlns:a="{_A_NS}" xmlns:r="{_R_NS}" xmlns:p="{_P_NS}">'
        "<p:cSld>"
        '<p:bg><p:bgPr><a:solidFill><a:srgbClr val="FFFFFF"/></a:solidFill><a:effectLst/></p:bgPr></p:bg>'
        "<p:spTree>"
        "<p:nvGrpSpPr>"
        '<p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/>'
        "</p:nvGrpSpPr>"
        "<p:grpSpPr>"
        '<a:xfrm><a:off x="0" y="0"/><a:ext cx="0" cy="0"/>'
        '<a:chOff x="0" y="0"/><a:chExt cx="0" cy="0"/></a:xfrm>'
        "</p:grpSpPr>"
        f"{accent_bar}{title_shape}{body_shape}"
        "</p:spTree>"
        "</p:cSld>"
        "<p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr>"
        "</p:sld>"
    ).encode("utf-8")


def _build_notes_slide_xml(notes_text: str) -> bytes:
    paras = [
        f'<a:p><a:r><a:rPr lang="es-ES" sz="1200"/><a:t>{_escape_xml(line)}</a:t></a:r></a:p>'
        for line in notes_text.splitlines()
        if line.strip()
    ]
    if not paras:
        paras = ['<a:p><a:endParaRPr lang="es-ES"/></a:p>']

    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<p:notes xmlns:a="{_A_NS}" xmlns:r="{_R_NS}" xmlns:p="{_P_NS}">'
        "<p:cSld>"
        "<p:spTree>"
        '<p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>'
        '<p:grpSpPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="0" cy="0"/>'
        '<a:chOff x="0" y="0"/><a:chExt cx="0" cy="0"/></a:xfrm></p:grpSpPr>'
        "<p:sp>"
        "<p:nvSpPr>"
        '<p:cNvPr id="2" name="NotesPlaceholder"/>'
        '<p:cNvSpPr><a:spLocks noGrp="1"/></p:cNvSpPr>'
        '<p:nvPr><p:ph type="body" idx="1"/></p:nvPr>'
        "</p:nvSpPr>"
        "<p:spPr/>"
        "<p:txBody>"
        "<a:bodyPr/><a:lstStyle/>"
        f'{"".join(paras)}'
        "</p:txBody>"
        "</p:sp>"
        "</p:spTree>"
        "</p:cSld>"
        "<p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr>"
        "</p:notes>"
    ).encode("utf-8")


def _build_pptx_bytes(
    slides: list[dict[str, Any]],
    *,
    deck_title: str = "Presentation",
    author: str = "Jarvis OS",
) -> tuple[bytes, list[dict[str, Any]]]:
    if not isinstance(slides, list) or not slides:
        raise ValueError("Debes proporcionar una lista no vacía de diapositivas en 'slides'.")

    prepared_meta: list[dict[str, Any]] = []
    slide_xmls: list[tuple[int, bytes, bytes | None]] = []

    for idx, raw_slide in enumerate(slides, start=1):
        if not isinstance(raw_slide, dict):
            raise ValueError(f"La diapositiva #{idx} debe ser un diccionario.")
        title = str(raw_slide.get("title") or "").strip()
        raw_bullets = raw_slide.get("bullets")
        if raw_bullets is None:
            bullets: list[str] = []
        elif isinstance(raw_bullets, str):
            bullets = [ln.strip() for ln in raw_bullets.splitlines() if ln.strip()]
        elif isinstance(raw_bullets, list):
            bullets = [str(b).strip() for b in raw_bullets if str(b).strip()]
        else:
            raise ValueError(f"'bullets' en la diapositiva #{idx} debe ser una lista de textos.")
        notes = str(raw_slide.get("notes") or "").strip()

        s_xml = _build_slide_xml(title, bullets)
        n_xml = _build_notes_slide_xml(notes) if notes else None
        slide_xmls.append((idx, s_xml, n_xml))
        prepared_meta.append({
            "number": idx,
            "title": title,
            "bullet_count": len(bullets),
            "has_notes": bool(notes),
        })

    slide_count = len(slide_xmls)
    notes_indices = [idx for idx, _s, n in slide_xmls if n is not None]

    sld_overrides = "".join(
        f'<Override PartName="/ppt/slides/slide{idx}.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.presentationml.slide+xml"/>'
        for idx in range(1, slide_count + 1)
    )
    notes_overrides = "".join(
        f'<Override PartName="/ppt/notesSlides/notesSlide{idx}.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.presentationml.notesSlide+xml"/>'
        for idx in notes_indices
    )
    content_types_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/ppt/presentation.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"/>'
        '<Override PartName="/ppt/slideMasters/slideMaster1.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.presentationml.slideMaster+xml"/>'
        '<Override PartName="/ppt/slideLayouts/slideLayout1.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.presentationml.slideLayout+xml"/>'
        '<Override PartName="/ppt/theme/theme1.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.theme+xml"/>'
        f"{sld_overrides}{notes_overrides}"
        '<Override PartName="/docProps/core.xml" '
        'ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>'
        '<Override PartName="/docProps/app.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/>'
        "</Types>"
    ).encode("utf-8")

    root_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<Relationships xmlns="{_REL_NS}">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="ppt/presentation.xml"/>'
        '<Relationship Id="rId2" '
        'Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" '
        'Target="docProps/core.xml"/>'
        '<Relationship Id="rId3" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/extended-properties" '
        'Target="docProps/app.xml"/>'
        "</Relationships>"
    ).encode("utf-8")

    sld_id_entries = "".join(
        f'<p:sldId id="{255 + idx}" r:id="rId{idx + 2}"/>'
        for idx in range(1, slide_count + 1)
    )
    presentation_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<p:presentation xmlns:a="{_A_NS}" xmlns:r="{_R_NS}" xmlns:p="{_P_NS}">'
        '<p:sldMasterIdLst><p:sldMasterId id="2147483648" r:id="rId1"/></p:sldMasterIdLst>'
        f"<p:sldIdLst>{sld_id_entries}</p:sldIdLst>"
        '<p:sldSz cx="12192000" cy="6858000" type="screen16x9"/>'
        '<p:notesSz cx="6858000" cy="9144000"/>'
        "</p:presentation>"
    ).encode("utf-8")

    pres_rels_parts = [
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideMaster" '
        'Target="slideMasters/slideMaster1.xml"/>',
        '<Relationship Id="rId2" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/theme" '
        'Target="theme/theme1.xml"/>',
    ]
    for idx in range(1, slide_count + 1):
        pres_rels_parts.append(
            f'<Relationship Id="rId{idx + 2}" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" '
            f'Target="slides/slide{idx}.xml"/>'
        )
    pres_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<Relationships xmlns="{_REL_NS}">{"".join(pres_rels_parts)}</Relationships>'
    ).encode("utf-8")

    slide_master_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<p:sldMaster xmlns:a="{_A_NS}" xmlns:r="{_R_NS}" xmlns:p="{_P_NS}">'
        "<p:cSld>"
        '<p:bg><p:bgRef idx="1001"><a:schemeClr val="bg1"/></p:bgRef></p:bg>'
        "<p:spTree>"
        '<p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>'
        '<p:grpSpPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="0" cy="0"/>'
        '<a:chOff x="0" y="0"/><a:chExt cx="0" cy="0"/></a:xfrm></p:grpSpPr>'
        "</p:spTree>"
        "</p:cSld>"
        '<p:clrMap bg1="lt1" tx1="dk1" bg2="lt2" tx2="dk2" accent1="accent1" accent2="accent2" '
        'accent3="accent3" accent4="accent4" accent5="accent5" accent6="accent6" hlink="hlink" folHlink="folHlink"/>'
        '<p:sldLayoutIdLst><p:sldLayoutId id="2147483649" r:id="rId1"/></p:sldLayoutIdLst>'
        "</p:sldMaster>"
    ).encode("utf-8")

    slide_master_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<Relationships xmlns="{_REL_NS}">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideLayout" '
        'Target="../slideLayouts/slideLayout1.xml"/>'
        '<Relationship Id="rId2" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/theme" '
        'Target="../theme/theme1.xml"/>'
        "</Relationships>"
    ).encode("utf-8")

    slide_layout_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<p:sldLayout xmlns:a="{_A_NS}" xmlns:r="{_R_NS}" xmlns:p="{_P_NS}" type="titleAndBody" preserve="1">'
        '<p:cSld name="Title and Content">'
        "<p:spTree>"
        '<p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>'
        '<p:grpSpPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="0" cy="0"/>'
        '<a:chOff x="0" y="0"/><a:chExt cx="0" cy="0"/></a:xfrm></p:grpSpPr>'
        "</p:spTree>"
        "</p:cSld>"
        "<p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr>"
        "</p:sldLayout>"
    ).encode("utf-8")

    slide_layout_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<Relationships xmlns="{_REL_NS}">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideMaster" '
        'Target="../slideMasters/slideMaster1.xml"/>'
        "</Relationships>"
    ).encode("utf-8")

    core_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/">'
        f"<dc:title>{_escape_xml(deck_title)}</dc:title>"
        f"<dc:creator>{_escape_xml(author)}</dc:creator>"
        "</cp:coreProperties>"
    ).encode("utf-8")

    app_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties">'
        "<Application>Jarvis OS Office Suite</Application>"
        f"<Slides>{slide_count}</Slides>"
        "</Properties>"
    ).encode("utf-8")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types_xml)
        zf.writestr("_rels/.rels", root_rels_xml)
        zf.writestr("docProps/core.xml", core_xml)
        zf.writestr("docProps/app.xml", app_xml)
        zf.writestr("ppt/presentation.xml", presentation_xml)
        zf.writestr("ppt/_rels/presentation.xml.rels", pres_rels_xml)
        zf.writestr("ppt/theme/theme1.xml", _build_pptx_theme_xml())
        zf.writestr("ppt/slideMasters/slideMaster1.xml", slide_master_xml)
        zf.writestr("ppt/slideMasters/_rels/slideMaster1.xml.rels", slide_master_rels_xml)
        zf.writestr("ppt/slideLayouts/slideLayout1.xml", slide_layout_xml)
        zf.writestr("ppt/slideLayouts/_rels/slideLayout1.xml.rels", slide_layout_rels_xml)
        for idx, s_bytes, n_bytes in slide_xmls:
            zf.writestr(f"ppt/slides/slide{idx}.xml", s_bytes)
            s_rels = (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                f'<Relationships xmlns="{_REL_NS}">'
                '<Relationship Id="rId1" '
                'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideLayout" '
                'Target="../slideLayouts/slideLayout1.xml"/>'
            )
            if n_bytes is not None:
                s_rels += (
                    '<Relationship Id="rId2" '
                    'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/notesSlide" '
                    f'Target="../notesSlides/notesSlide{idx}.xml"/>'
                )
            s_rels += "</Relationships>"
            zf.writestr(f"ppt/slides/_rels/slide{idx}.xml.rels", s_rels.encode("utf-8"))
            if n_bytes is not None:
                zf.writestr(f"ppt/notesSlides/notesSlide{idx}.xml", n_bytes)
                n_rels = (
                    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                    f'<Relationships xmlns="{_REL_NS}">'
                    '<Relationship Id="rId1" '
                    'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" '
                    f'Target="../slides/slide{idx}.xml"/>'
                    "</Relationships>"
                )
                zf.writestr(f"ppt/notesSlides/_rels/notesSlide{idx}.xml.rels", n_rels.encode("utf-8"))

    return buf.getvalue(), prepared_meta


# ---------------------------------------------------------------------------
# Tool 4: convert_units
# ---------------------------------------------------------------------------

_UNIT_ALIASES: dict[str, tuple[str, str]] = {
    # temperature
    "c": ("temperature", "c"),
    "°c": ("temperature", "c"),
    "celsius": ("temperature", "c"),
    "f": ("temperature", "f"),
    "°f": ("temperature", "f"),
    "fahrenheit": ("temperature", "f"),
    "k": ("temperature", "k"),
    "kelvin": ("temperature", "k"),
    # length
    "mm": ("length", "mm"),
    "cm": ("length", "cm"),
    "m": ("length", "m"),
    "km": ("length", "km"),
    "in": ("length", "in"),
    "inch": ("length", "in"),
    "inches": ("length", "in"),
    "ft": ("length", "ft"),
    "foot": ("length", "ft"),
    "feet": ("length", "ft"),
    "yd": ("length", "yd"),
    "yard": ("length", "yd"),
    "yards": ("length", "yd"),
    "mi": ("length", "mi"),
    "mile": ("length", "mi"),
    "miles": ("length", "mi"),
    # mass
    "mg": ("mass", "mg"),
    "g": ("mass", "g"),
    "kg": ("mass", "kg"),
    "oz": ("mass", "oz"),
    "lb": ("mass", "lb"),
    "lbs": ("mass", "lb"),
    "t": ("mass", "t"),
    "ton": ("mass", "t"),
    "tonne": ("mass", "t"),
    # volume (US customary for gal, cup, floz)
    "ml": ("volume", "ml"),
    "l": ("volume", "l"),
    "lt": ("volume", "l"),
    "gal": ("volume", "gal"),
    "gallon": ("volume", "gal"),
    "cup": ("volume", "cup"),
    "cups": ("volume", "cup"),
    "floz": ("volume", "floz"),
    "fl_oz": ("volume", "floz"),
    "fl.oz": ("volume", "floz"),
    # speed
    "m/s": ("speed", "m/s"),
    "mps": ("speed", "m/s"),
    "km/h": ("speed", "km/h"),
    "kmh": ("speed", "km/h"),
    "kph": ("speed", "km/h"),
    "mph": ("speed", "mph"),
    # time
    "ms": ("time", "ms"),
    "s": ("time", "s"),
    "sec": ("time", "s"),
    "min": ("time", "min"),
    "h": ("time", "h"),
    "hr": ("time", "h"),
    "d": ("time", "d"),
    "day": ("time", "d"),
    # data
    "b": ("data", "b"),
    "byte": ("data", "b"),
    "bytes": ("data", "b"),
    "kb": ("data", "kb"),
    "mb": ("data", "mb"),
    "gb": ("data", "gb"),
    "tb": ("data", "tb"),
    "kib": ("data", "kib"),
    "mib": ("data", "mib"),
    "gib": ("data", "gib"),
    "tib": ("data", "tib"),
}

_LINEAR_FACTORS: dict[str, dict[str, float]] = {
    "length": {
        "mm": 0.001,
        "cm": 0.01,
        "m": 1.0,
        "km": 1000.0,
        "in": 0.0254,
        "ft": 0.3048,
        "yd": 0.9144,
        "mi": 1609.344,
    },
    "mass": {
        "mg": 1e-6,
        "g": 1e-3,
        "kg": 1.0,
        "oz": 0.028349523125,
        "lb": 0.45359237,
        "t": 1000.0,
    },
    "volume": {
        "ml": 0.001,
        "l": 1.0,
        "gal": 3.785411784,
        "cup": 0.2365882365,
        "floz": 0.0295735295625,
    },
    "speed": {
        "m/s": 1.0,
        "km/h": 1000.0 / 3600.0,
        "mph": 0.44704,
    },
    "time": {
        "ms": 0.001,
        "s": 1.0,
        "min": 60.0,
        "h": 3600.0,
        "d": 86400.0,
    },
}

_DATA_EXPONENTS: dict[str, tuple[int, bool]] = {
    "b": (0, False),
    "kb": (1, False),
    "mb": (2, False),
    "gb": (3, False),
    "tb": (4, False),
    "kib": (1, True),
    "mib": (2, True),
    "gib": (3, True),
    "tib": (4, True),
}


def _normalize_unit_key(raw: str) -> str:
    return re.sub(r"\s+", " ", str(raw or "").strip().lower()).replace("fl oz", "floz")


def _convert_temperature(value: float, src: str, dst: str) -> float:
    if src == "c":
        kelvin = value + 273.15
    elif src == "f":
        kelvin = (value - 32.0) * (5.0 / 9.0) + 273.15
    else:
        kelvin = value

    if kelvin < -1e-9:
        raise ValueError(f"Temperatura por debajo del cero absoluto ({kelvin:.2f} K).")
    if src == dst:
        return value
    if dst == "c":
        return kelvin - 273.15
    if dst == "f":
        return (kelvin - 273.15) * (9.0 / 5.0) + 32.0
    return kelvin


def _resolve_data_base(raw_base: Any, src: str, dst: str) -> int:
    if raw_base is not None and str(raw_base).strip() != "":
        norm = str(raw_base).strip().lower()
        if norm in ("1024", "binary", "iec", "bin"):
            return 1024
        if norm in ("1000", "decimal", "si", "dec"):
            return 1000
        raise ValueError(f"'data_base' inválido: '{raw_base}'. Usa 1000 (decimal/SI) o 1024 (binary/IEC).")
    if src.endswith("ib") or dst.endswith("ib"):
        return 1024
    return 1000


def _convert_data_bytes(value: float, src: str, dst: str, base_override: int | None) -> float:
    s_exp, s_iec = _DATA_EXPONENTS[src]
    d_exp, d_iec = _DATA_EXPONENTS[dst]
    s_base = 1024 if s_iec else (base_override or 1000)
    d_base = 1024 if d_iec else (base_override or 1000)
    in_bytes = value * (s_base**s_exp)
    return in_bytes / (d_base**d_exp)


def convert_units_value(
    value: Any,
    from_unit: str,
    to_unit: str,
    *,
    precision: int = 6,
    data_base: Any = None,
) -> dict[str, Any]:
    if isinstance(value, bool):
        raise ValueError("'value' debe ser numérico, no booleano.")
    num = _try_parse_number(value)
    if num is None:
        raise ValueError(f"'value' no es un número válido: {value!r}")

    src_key = _normalize_unit_key(from_unit)
    dst_key = _normalize_unit_key(to_unit)
    if src_key not in _UNIT_ALIASES:
        raise ValueError(f"Unidad de origen desconocida: '{from_unit}'.")
    if dst_key not in _UNIT_ALIASES:
        raise ValueError(f"Unidad de destino desconocida: '{to_unit}'.")

    src_cat, src_canon = _UNIT_ALIASES[src_key]
    dst_cat, dst_canon = _UNIT_ALIASES[dst_key]
    if src_cat != dst_cat:
        raise ValueError(
            f"No se pueden convertir unidades incompatibles: '{src_canon}' ({src_cat}) -> '{dst_canon}' ({dst_cat})."
        )

    prec = max(0, min(12, int(precision)))
    out: dict[str, Any] = {
        "ok": True,
        "value": num,
        "from_unit": src_canon,
        "to_unit": dst_canon,
        "category": src_cat,
    }

    if src_cat == "temperature":
        exact = _convert_temperature(num, src_canon, dst_canon)
    elif src_cat == "data":
        chosen_base = _resolve_data_base(data_base, src_canon, dst_canon)
        exact = _convert_data_bytes(num, src_canon, dst_canon, chosen_base)
        dec_exact = _convert_data_bytes(num, src_canon, dst_canon, 1000)
        bin_exact = _convert_data_bytes(num, src_canon, dst_canon, 1024)
        out["data_base"] = chosen_base
        out["data_standard"] = "binary (IEC/1024)" if chosen_base == 1024 else "decimal (SI/1000)"
        out["decimal_1000_result"] = round(dec_exact, prec)
        out["binary_1024_result"] = round(bin_exact, prec)
    else:
        factors = _LINEAR_FACTORS[src_cat]
        exact = num * factors[src_canon] / factors[dst_canon]
        if src_cat == "volume":
            out["volume_standard"] = "US customary"

    rounded = round(exact, prec)
    if rounded == 0.0:
        rounded = 0.0  # avoid -0.0
    out["exact_result"] = exact
    out["result"] = rounded
    out["formatted"] = f"{_coerce_numeric_output(num)} {src_canon} = {rounded:g} {dst_canon}"
    if src_cat == "data":
        out["formatted"] += f" [{out['data_standard']}]"
    return out


# ---------------------------------------------------------------------------
# Tool 5: sort_and_compare_table
# ---------------------------------------------------------------------------


def sort_and_compare_table_data(
    rows: list[dict[str, Any]],
    *,
    sort_by: str | None = None,
    descending: bool = False,
    numeric_columns: list[str] | None = None,
) -> dict[str, Any]:
    if not isinstance(rows, list):
        raise ValueError("'rows' debe ser una lista de diccionarios.")
    copied_rows: list[dict[str, Any]] = []
    columns: list[str] = []
    seen_cols: set[str] = set()
    for idx, r in enumerate(rows):
        if not isinstance(r, dict):
            raise ValueError(f"La fila #{idx} debe ser un diccionario.")
        copied = dict(r)
        copied_rows.append(copied)
        for k in copied.keys():
            ks = str(k)
            if ks not in seen_cols:
                seen_cols.add(ks)
                columns.append(ks)

    def _is_missing(val: Any) -> bool:
        return val is None or (isinstance(val, str) and not val.strip())

    # Sort rows (missing values always placed at the end)
    sort_mode = "none"
    sort_col = str(sort_by).strip() if sort_by else ""
    if sort_col:
        present_vals = [r.get(sort_col) for r in copied_rows if not _is_missing(r.get(sort_col))]
        parsed_nums = [_try_parse_number(v) for v in present_vals]
        all_numeric = bool(present_vals) and all(n is not None for n in parsed_nums)
        non_missing = [r for r in copied_rows if not _is_missing(r.get(sort_col))]
        missing = [r for r in copied_rows if _is_missing(r.get(sort_col))]

        if all_numeric:
            sort_mode = "numeric"
            non_missing.sort(key=lambda r: float(_try_parse_number(r.get(sort_col)) or 0.0), reverse=bool(descending))
        else:
            sort_mode = "text"
            non_missing.sort(key=lambda r: _fold_accents(str(r.get(sort_col, ""))), reverse=bool(descending))
        sorted_rows = non_missing + missing
    else:
        sorted_rows = copied_rows

    # Compute summary stats for numeric columns
    explicit_numeric = set(str(c) for c in (numeric_columns or []))
    stats: dict[str, dict[str, Any]] = {}
    for col in columns:
        non_missing_vals = [r.get(col) for r in sorted_rows if not _is_missing(r.get(col))]
        if not non_missing_vals:
            continue
        nums: list[float] = []
        non_numeric_found = False
        for v in non_missing_vals:
            n = _try_parse_number(v)
            if n is None:
                non_numeric_found = True
                if col not in explicit_numeric:
                    break
            else:
                nums.append(n)
        if not nums:
            continue
        if non_numeric_found and col not in explicit_numeric:
            continue

        min_v = min(nums)
        max_v = max(nums)
        sum_v = sum(nums)
        avg_v = sum_v / len(nums)
        stats[col] = {
            "count": len(nums),
            "min": _coerce_numeric_output(min_v),
            "max": _coerce_numeric_output(max_v),
            "sum": _coerce_numeric_output(round(sum_v, 10)),
            "avg": _coerce_numeric_output(round(avg_v, 10)),
            "range": _coerce_numeric_output(round(max_v - min_v, 10)),
        }

    return {
        "ok": True,
        "columns": columns,
        "row_count": len(sorted_rows),
        "sorted_by": sort_col or None,
        "sort_mode": sort_mode,
        "descending": bool(descending),
        "rows": sorted_rows,
        "stats": stats,
    }


# ---------------------------------------------------------------------------
# Registry wiring
# ---------------------------------------------------------------------------


def register_office_suite_tools(registry: InMemoryToolRegistry, *, sandbox: PathSandbox) -> None:
    """Register pure-stdlib Office read/write, unit conversion, and table comparison tools."""

    def read_document_text_handler(args: dict[str, Any]) -> dict[str, Any]:
        return _read_document_text_impl(
            sandbox,
            str(args.get("path") or ""),
            max_chars=int(args.get("max_chars") or _DEFAULT_MAX_CHARS),
        )

    def verify_read_document_text(_args: dict[str, Any], out: Any) -> VerificationResult:
        if not isinstance(out, dict) or not out.get("ok") or not out.get("path"):
            return VerificationResult(verified=False, strategy="office_doc_read_sha256", message="Lectura inválida.")
        target = sandbox.validate(str(out["path"]), require_exists=True)
        actual_hash = _sha256_file(target)
        ok = actual_hash == out.get("sha256")
        return VerificationResult(
            verified=ok,
            strategy="office_doc_read_sha256",
            evidence={
                "path": str(target),
                "format": out.get("format"),
                "extraction_status": out.get("extraction_status"),
                "sha256": actual_hash,
            },
        )

    def create_spreadsheet_xlsx_handler(args: dict[str, Any]) -> dict[str, Any]:
        target = _resolve_output_path(sandbox, str(args.get("path") or ""), ".xlsx")
        sheets = args.get("sheets")
        xlsx_bytes, meta = _build_xlsx_bytes(sheets, creator=str(args.get("creator") or "Jarvis OS"))
        file_hash = _atomic_write_bytes(target, xlsx_bytes)
        readback = _read_document_text_impl(sandbox, str(target))
        if not readback.get("ok") or readback.get("sheet_count") != len(meta):
            raise RuntimeError("La verificación de lectura del .xlsx generado falló.")
        return {
            "ok": True,
            "path": str(target),
            "bytes": len(xlsx_bytes),
            "sha256": file_hash,
            "sheet_count": len(meta),
            "sheets": meta,
            "readback_verified": True,
        }

    def verify_create_spreadsheet_xlsx(_args: dict[str, Any], out: Any) -> VerificationResult:
        if not isinstance(out, dict) or not out.get("ok") or not out.get("path"):
            return VerificationResult(verified=False, strategy="xlsx_roundtrip_readback", message="No se creó el .xlsx.")
        target = sandbox.validate(str(out["path"]), require_exists=True)
        actual_hash = _sha256_file(target)
        if actual_hash != out.get("sha256"):
            return VerificationResult(verified=False, strategy="xlsx_roundtrip_readback", message="Hash SHA-256 inválido.")
        rb = _read_document_text_impl(sandbox, str(target))
        ok = rb.get("ok") and rb.get("sheet_count") == out.get("sheet_count")
        return VerificationResult(
            verified=ok,
            strategy="xlsx_roundtrip_readback",
            evidence={"path": str(target), "sheet_count": rb.get("sheet_count"), "sha256": actual_hash},
        )

    def create_presentation_pptx_handler(args: dict[str, Any]) -> dict[str, Any]:
        target = _resolve_output_path(sandbox, str(args.get("path") or ""), ".pptx")
        slides = args.get("slides")
        pptx_bytes, meta = _build_pptx_bytes(
            slides,
            deck_title=str(args.get("title") or target.stem),
            author=str(args.get("author") or "Jarvis OS"),
        )
        file_hash = _atomic_write_bytes(target, pptx_bytes)
        readback = _read_document_text_impl(sandbox, str(target))
        if not readback.get("ok") or readback.get("slide_count") != len(meta):
            raise RuntimeError("La verificación de lectura del .pptx generado falló.")
        return {
            "ok": True,
            "path": str(target),
            "bytes": len(pptx_bytes),
            "sha256": file_hash,
            "slide_count": len(meta),
            "slides": meta,
            "readback_verified": True,
        }

    def verify_create_presentation_pptx(_args: dict[str, Any], out: Any) -> VerificationResult:
        if not isinstance(out, dict) or not out.get("ok") or not out.get("path"):
            return VerificationResult(verified=False, strategy="pptx_roundtrip_readback", message="No se creó el .pptx.")
        target = sandbox.validate(str(out["path"]), require_exists=True)
        actual_hash = _sha256_file(target)
        if actual_hash != out.get("sha256"):
            return VerificationResult(verified=False, strategy="pptx_roundtrip_readback", message="Hash SHA-256 inválido.")
        rb = _read_document_text_impl(sandbox, str(target))
        ok = rb.get("ok") and rb.get("slide_count") == out.get("slide_count")
        return VerificationResult(
            verified=ok,
            strategy="pptx_roundtrip_readback",
            evidence={"path": str(target), "slide_count": rb.get("slide_count"), "sha256": actual_hash},
        )

    def convert_units_handler(args: dict[str, Any]) -> dict[str, Any]:
        return convert_units_value(
            args.get("value"),
            str(args.get("from_unit") or ""),
            str(args.get("to_unit") or ""),
            precision=int(args.get("precision", 6)),
            data_base=args.get("data_base"),
        )

    def verify_convert_units(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok")) and isinstance(out.get("result"), (int, float))
        return VerificationResult(
            verified=ok,
            strategy="deterministic_unit_conversion",
            evidence={"formatted": (out or {}).get("formatted"), "category": (out or {}).get("category")},
        )

    def sort_and_compare_table_handler(args: dict[str, Any]) -> dict[str, Any]:
        order_raw = str(args.get("order") or "").strip().lower()
        descending = bool(args.get("descending", False))
        if order_raw in ("desc", "descending"):
            descending = True
        elif order_raw in ("asc", "ascending"):
            descending = False
        return sort_and_compare_table_data(
            args.get("rows") or [],
            sort_by=args.get("sort_by"),
            descending=descending,
            numeric_columns=args.get("numeric_columns"),
        )

    def verify_sort_and_compare_table(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok")) and isinstance(out.get("rows"), list)
        return VerificationResult(
            verified=ok,
            strategy="deterministic_table_stats",
            evidence={"row_count": (out or {}).get("row_count"), "sort_mode": (out or {}).get("sort_mode")},
        )

    registry.register(
        ToolSpec(
            name="read_document_text",
            description=(
                "Extrae texto y tablas de archivos autorizados (.txt, .md, .csv, .tsv, .docx, .xlsx, .pptx, .pdf) "
                "usando solo stdlib. Reporta estado honesto ('partial' / 'unreadable_scanned_pdf') para PDFs no legibles."
            ),
            risk_level=RiskLevel.R0,
            verification_strategy="office_doc_read_sha256",
            parameters_schema={"path": "string", "max_chars": "integer"},
        ),
        read_document_text_handler,
        verify_read_document_text,
        untrusted_output=True,
    )
    registry.register(
        ToolSpec(
            name="create_spreadsheet_xlsx",
            description=(
                "Genera un libro OOXML .xlsx válido desde hojas con encabezados, filas y fórmulas opcionales "
                "({'B6': '=SUM(B2:B5)'} o [{'cell': 'B6', 'formula': 'SUM(B2:B5)'}]) verificando lectura de vuelta."
            ),
            risk_level=RiskLevel.R1,
            side_effects=["filesystem_write"],
            reversible=True,
            verification_strategy="xlsx_roundtrip_readback",
            parameters_schema={"path": "string", "sheets": "list", "creator": "string"},
        ),
        create_spreadsheet_xlsx_handler,
        verify_create_spreadsheet_xlsx,
    )
    registry.register(
        ToolSpec(
            name="create_presentation_pptx",
            description=(
                "Genera una presentación OOXML .pptx válida (16:9) desde diapositivas con título, viñetas y "
                "notas del orador opcionales, verificando lectura de vuelta."
            ),
            risk_level=RiskLevel.R1,
            side_effects=["filesystem_write"],
            reversible=True,
            verification_strategy="pptx_roundtrip_readback",
            parameters_schema={"path": "string", "slides": "list", "title": "string", "author": "string"},
        ),
        create_presentation_pptx_handler,
        verify_create_presentation_pptx,
    )
    registry.register(
        ToolSpec(
            name="convert_units",
            description=(
                "Convierte unidades de forma determinista: temperatura (c, f, k), longitud, masa, volumen (US), "
                "velocidad, tiempo y datos (base 1000 SI y base 1024 IEC claramente etiquetadas)."
            ),
            risk_level=RiskLevel.R0,
            verification_strategy="deterministic_unit_conversion",
            parameters_schema={
                "value": "number",
                "from_unit": "string",
                "to_unit": "string",
                "precision": "integer",
                "data_base": "integer_or_string",
            },
        ),
        convert_units_handler,
        verify_convert_units,
    )
    registry.register(
        ToolSpec(
            name="sort_and_compare_table",
            description=(
                "Ordena filas (lista de diccionarios) por columna (numérico o texto sin acentos, asc/desc) "
                "y calcula estadísticas (count, min, max, sum, avg, range) para columnas numéricas."
            ),
            risk_level=RiskLevel.R0,
            verification_strategy="deterministic_table_stats",
            parameters_schema={
                "rows": "list",
                "sort_by": "string",
                "descending": "boolean",
                "order": "string",
                "numeric_columns": "list",
            },
        ),
        sort_and_compare_table_handler,
        verify_sort_and_compare_table,
    )
