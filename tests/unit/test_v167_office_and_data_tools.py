from __future__ import annotations

import ast
import math
import sys
import xml.etree.ElementTree as ET
import zipfile
import zlib
from pathlib import Path

import pytest

from jarvis.core.contracts import RiskLevel
from jarvis.security.sandbox import PathSandbox, SandboxViolation
from jarvis.tools.office_suite import register_office_suite_tools
from jarvis.tools.registry import InMemoryToolRegistry


def _make_registry(tmp_path: Path) -> tuple[InMemoryToolRegistry, Path, Path]:
    ws = tmp_path / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside"
    outside.mkdir(parents=True, exist_ok=True)
    sandbox = PathSandbox(allowed_roots=[ws])
    registry = InMemoryToolRegistry()
    register_office_suite_tools(registry, sandbox=sandbox)
    return registry, ws, outside


def _build_minimal_docx(path: Path) -> None:
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body>"
        "<w:p><w:r><w:t>Informe Técnico Q1</w:t></w:r></w:p>"
        "<w:p><w:r><w:t>Resumen con ñ y acentos: análisis exitoso.</w:t></w:r></w:p>"
        "<w:tbl>"
        "<w:tr>"
        "<w:tc><w:p><w:r><w:t>Producto</w:t></w:r></w:p></w:tc>"
        "<w:tc><w:p><w:r><w:t>Unidades</w:t></w:r></w:p></w:tc>"
        "</w:tr>"
        "<w:tr>"
        "<w:tc><w:p><w:r><w:t>Sensor A &amp; B</w:t></w:r></w:p></w:tc>"
        "<w:tc><w:p><w:r><w:t>42</w:t></w:r></w:p></w:tc>"
        "</w:tr>"
        "</w:tbl>"
        "</w:body>"
        "</w:document>"
    )
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("word/document.xml", doc_xml)


def _build_minimal_pdf(content_stream: bytes, *, compress: bool = False, with_image: bool = False) -> bytes:
    header = b"%PDF-1.4\n"
    if compress:
        payload = zlib.compress(content_stream)
        stream_dict = f"<< /Length {len(payload)} /Filter /FlateDecode >>".encode("ascii")
    else:
        payload = content_stream
        stream_dict = f"<< /Length {len(payload)} >>".encode("ascii")

    img_obj = b""
    if with_image:
        img_obj = b"4 0 obj\n<< /Type /XObject /Subtype /Image /Width 10 /Height 10 >>\nstream\n\x00\x01\nendstream\nendobj\n"

    body = (
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n"
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /Contents 5 0 R >>\nendobj\n"
        + img_obj
        + b"5 0 obj\n"
        + stream_dict
        + b"\nstream\n"
        + payload
        + b"\nendstream\nendobj\n%%EOF\n"
    )
    return header + body


def test_registration_risk_levels_and_zero_third_party_deps(tmp_path: Path) -> None:
    registry, _ws, _out = _make_registry(tmp_path)
    expected = {
        "read_document_text": (RiskLevel.R0, True),
        "create_spreadsheet_xlsx": (RiskLevel.R1, False),
        "create_presentation_pptx": (RiskLevel.R1, False),
        "convert_units": (RiskLevel.R0, False),
        "sort_and_compare_table": (RiskLevel.R0, False),
    }
    for name, (risk, untrusted) in expected.items():
        tool = registry.get(name)
        assert tool is not None, f"Missing tool: {name}"
        assert tool.spec.risk_level == risk
        assert tool.untrusted_output is untrusted
        assert tool.verifier is not None

    # AST audit: only stdlib + jarvis.* imports in office_suite.py
    src_file = Path(__file__).resolve().parents[2] / "src" / "jarvis" / "tools" / "office_suite.py"
    tree = ast.parse(src_file.read_text(encoding="utf-8"))
    stdlib = set(sys.stdlib_module_names)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                assert top in stdlib or top == "jarvis", f"Forbidden import: {alias.name}"
        elif isinstance(node, ast.ImportFrom) and node.module:
            top = node.module.split(".")[0]
            assert top in stdlib or top == "jarvis", f"Forbidden import: {node.module}"


def test_read_txt_md_csv_tsv_and_truncation(tmp_path: Path) -> None:
    registry, ws, _out = _make_registry(tmp_path)
    reader = registry.get("read_document_text")
    assert reader is not None

    (ws / "nota.txt").write_text("Hola mundo con ñ.\nSegunda línea.", encoding="utf-8")
    out_txt = reader.handler({"path": "nota.txt"})
    assert out_txt["ok"] is True
    assert out_txt["format"] == "txt"
    assert out_txt["extraction_status"] == "ok"
    assert "Hola mundo con ñ." in out_txt["text"]
    assert "<untrusted_data" in out_txt["wrapped"]
    assert reader.verifier({"path": "nota.txt"}, out_txt).verified is True

    (ws / "largo.md").write_text("# Título\n" + ("abcdef " * 100), encoding="utf-8")
    out_md = reader.handler({"path": "largo.md", "max_chars": 150})
    assert out_md["truncated"] is True
    assert len(out_md["text"]) == 150

    (ws / "datos.csv").write_text("nombre;monto\nAna;100\nLuis;250\n", encoding="utf-8")
    out_csv = reader.handler({"path": "datos.csv"})
    assert out_csv["delimiter"] == ";"
    assert out_csv["headers"] == ["nombre", "monto"]
    assert out_csv["rows"] == [["Ana", "100"], ["Luis", "250"]]
    assert out_csv["row_count"] == 2

    (ws / "tabla.tsv").write_text("col1\tcol2\nX\t10\nY\t20\n", encoding="utf-8")
    out_tsv = reader.handler({"path": "tabla.tsv"})
    assert out_tsv["delimiter"] == "\t"
    assert out_tsv["rows"] == [["X", "10"], ["Y", "20"]]


def test_read_docx_paragraphs_and_tables(tmp_path: Path) -> None:
    registry, ws, _out = _make_registry(tmp_path)
    reader = registry.get("read_document_text")
    assert reader is not None

    docx_path = ws / "informe.docx"
    _build_minimal_docx(docx_path)
    out = reader.handler({"path": str(docx_path)})
    assert out["ok"] is True
    assert out["format"] == "docx"
    assert out["extraction_status"] == "ok"
    assert out["paragraph_count"] == 2
    assert out["table_count"] == 1
    assert out["tables"][0] == [["Producto", "Unidades"], ["Sensor A & B", "42"]]
    assert "Informe Técnico Q1" in out["text"]
    assert "Sensor A & B | 42" in out["text"]
    assert reader.verifier({"path": str(docx_path)}, out).verified is True


def test_xlsx_create_and_roundtrip_with_formulas(tmp_path: Path) -> None:
    registry, ws, _out = _make_registry(tmp_path)
    creator = registry.get("create_spreadsheet_xlsx")
    reader = registry.get("read_document_text")
    assert creator is not None and reader is not None

    out_path = ws / "presupuesto.xlsx"
    res = creator.handler({
        "path": str(out_path),
        "sheets": [
            {
                "name": "Ventas/Q1:2027",
                "headers": ["Mes", "Ingreso", "Activo"],
                "rows": [
                    ["Enero", 1000, True],
                    ["Febrero", 1500.5, True],
                    ["Marzo", 2000, False],
                ],
                "formulas": {
                    "B5": "=SUM(B2:B4)",
                    "B6": "AVERAGE(B2:B4)",
                },
            },
            {
                "name": "Resumen",
                "rows": [
                    {"Etiqueta": "Total", "Nota": "A & B <OK>"},
                    {"Etiqueta": "Año", "Nota": 2027},
                ],
                "formulas": [
                    {"cell": "C2", "formula": "='Ventas_Q1_2027'!B5"},
                ],
            },
            {
                # Duplicate name check (case-insensitive)
                "name": "resumen",
                "headers": ["X"],
                "rows": [[99]],
            },
        ],
    })
    assert res["ok"] is True
    assert res["readback_verified"] is True
    assert res["sheet_count"] == 3
    assert creator.verifier({"path": str(out_path)}, res).verified is True

    # Validate OOXML zip internals and XML well-formedness
    with zipfile.ZipFile(out_path, "r") as zf:
        names = set(zf.namelist())
        for required in (
            "[Content_Types].xml",
            "_rels/.rels",
            "xl/workbook.xml",
            "xl/_rels/workbook.xml.rels",
            "xl/styles.xml",
            "xl/sharedStrings.xml",
            "xl/worksheets/sheet1.xml",
            "xl/worksheets/sheet2.xml",
            "xl/worksheets/sheet3.xml",
        ):
            assert required in names, f"Missing OOXML part: {required}"
        for name in names:
            if name.endswith(".xml") or name.endswith(".rels"):
                ET.fromstring(zf.read(name))
        ws1_text = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
        assert "<f>SUM(B2:B4)</f>" in ws1_text
        assert "<f>=SUM" not in ws1_text

    rb = reader.handler({"path": str(out_path)})
    assert rb["ok"] is True
    assert rb["format"] == "xlsx"
    assert rb["sheet_count"] == 3
    s0, s1, s2 = rb["sheets"]
    assert s0["name"] == "Ventas_Q1_2027"
    assert s0["rows"][0] == ["Mes", "Ingreso", "Activo"]
    assert s0["rows"][1] == ["Enero", 1000, True]
    assert s0["rows"][2] == ["Febrero", 1500.5, True]
    assert s0["rows"][3] == ["Marzo", 2000, False]
    assert s0["formulas"] == {"B5": "=SUM(B2:B4)", "B6": "=AVERAGE(B2:B4)"}
    assert s1["rows"][1] == ["Total", "A & B <OK>", "='Ventas_Q1_2027'!B5"]
    assert s1["formulas"] == {"C2": "='Ventas_Q1_2027'!B5"}
    assert s2["name"] == "resumen_2"
    assert "Fórmulas:" in rb["text"]


def test_read_xlsx_inline_str_and_sparse_columns(tmp_path: Path) -> None:
    registry, ws, _out = _make_registry(tmp_path)
    reader = registry.get("read_document_text")
    assert reader is not None

    xlsx_path = ws / "sparse.xlsx"
    ws_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<sheetData>"
        '<row r="1">'
        '<c r="A1" t="inlineStr"><is><t>Inicio</t></is></c>'
        '<c r="C1"><v>7.5</v></c>'
        "</row>"
        "</sheetData>"
        "</worksheet>"
    )
    with zipfile.ZipFile(xlsx_path, "w") as zf:
        zf.writestr("xl/worksheets/sheet1.xml", ws_xml)

    rb = reader.handler({"path": str(xlsx_path)})
    assert rb["ok"] is True
    assert rb["sheets"][0]["rows"] == [["Inicio", "", 7.5]]


def test_pptx_create_and_roundtrip_with_notes(tmp_path: Path) -> None:
    registry, ws, _out = _make_registry(tmp_path)
    creator = registry.get("create_presentation_pptx")
    reader = registry.get("read_document_text")
    assert creator is not None and reader is not None

    out_path = ws / "deck"  # no suffix -> should append .pptx
    res = creator.handler({
        "path": str(out_path),
        "title": "Plan Anual 2027",
        "slides": [
            {
                "title": "Visión General & Metas",
                "bullets": ["Crecimiento 25%", "Expansión regional <LATAM>"],
                "notes": "Recordar enfatizar el trimestre Q2.",
            },
            {
                "title": "Hoja de Ruta",
                "bullets": "Fase 1: Diseño\nFase 2: Lanzamiento",
            },
        ],
    })
    expected_file = ws / "deck.pptx"
    assert res["ok"] is True
    assert Path(res["path"]) == expected_file.resolve()
    assert res["slide_count"] == 2
    assert res["readback_verified"] is True
    assert creator.verifier({"path": str(expected_file)}, res).verified is True

    with zipfile.ZipFile(expected_file, "r") as zf:
        names = set(zf.namelist())
        for required in (
            "[Content_Types].xml",
            "_rels/.rels",
            "ppt/presentation.xml",
            "ppt/_rels/presentation.xml.rels",
            "ppt/theme/theme1.xml",
            "ppt/slideMasters/slideMaster1.xml",
            "ppt/slideLayouts/slideLayout1.xml",
            "ppt/slides/slide1.xml",
            "ppt/slides/slide2.xml",
            "ppt/notesSlides/notesSlide1.xml",
        ):
            assert required in names, f"Missing PPTX part: {required}"
        assert "ppt/notesSlides/notesSlide2.xml" not in names
        for name in names:
            if name.endswith(".xml") or name.endswith(".rels"):
                ET.fromstring(zf.read(name))

    rb = reader.handler({"path": str(expected_file)})
    assert rb["ok"] is True
    assert rb["format"] == "pptx"
    assert rb["slide_count"] == 2
    assert rb["slides"][0]["title"] == "Visión General & Metas"
    assert rb["slides"][0]["bullets"] == ["Crecimiento 25%", "Expansión regional <LATAM>"]
    assert "trimestre Q2" in rb["slides"][0]["notes"]
    assert rb["slides"][1]["title"] == "Hoja de Ruta"
    assert rb["slides"][1]["bullets"] == ["Fase 1: Diseño", "Fase 2: Lanzamiento"]
    assert rb["slides"][1]["notes"] == ""


def test_read_pptx_numeric_slide_order_beyond_9(tmp_path: Path) -> None:
    registry, ws, _out = _make_registry(tmp_path)
    creator = registry.get("create_presentation_pptx")
    reader = registry.get("read_document_text")
    assert creator is not None and reader is not None

    slides = [{"title": f"Slide {i}", "bullets": [f"Point {i}"]} for i in range(1, 12)]
    out_path = ws / "eleven.pptx"
    creator.handler({"path": str(out_path), "slides": slides})
    rb = reader.handler({"path": str(out_path)})
    assert [s["number"] for s in rb["slides"]] == list(range(1, 12))
    assert [s["title"] for s in rb["slides"]] == [f"Slide {i}" for i in range(1, 12)]


def test_read_pdf_readable_flate_and_unreadable_scanned(tmp_path: Path) -> None:
    registry, ws, _out = _make_registry(tmp_path)
    reader = registry.get("read_document_text")
    assert reader is not None

    # Uncompressed literal & hex string PDF
    pdf_plain = ws / "plain.pdf"
    pdf_plain.write_bytes(
        _build_minimal_pdf(b"BT /F1 12 Tf (Hola mundo PDF \\(2027\\)) Tj Td <4F4B> Tj ET", compress=False)
    )
    out_plain = reader.handler({"path": str(pdf_plain)})
    assert out_plain["extraction_status"] == "ok"
    assert "Hola mundo PDF (2027)" in out_plain["text"]
    assert "OK" in out_plain["text"]
    assert out_plain["page_count"] == 1

    # FlateDecode compressed PDF
    pdf_flate = ws / "flate.pdf"
    pdf_flate.write_bytes(
        _build_minimal_pdf(b"BT /F1 12 Tf (Reporte comprimido FlateDecode) Tj ET", compress=True)
    )
    out_flate = reader.handler({"path": str(pdf_flate)})
    assert out_flate["extraction_status"] == "ok"
    assert "Reporte comprimido FlateDecode" in out_flate["text"]

    # Scanned/image-only PDF -> honest unreadable status, zero fake text
    pdf_scan = ws / "scanned.pdf"
    pdf_scan.write_bytes(_build_minimal_pdf(b"", compress=False, with_image=True))
    out_scan = reader.handler({"path": str(pdf_scan)})
    assert out_scan["extraction_status"] == "unreadable_scanned_pdf"
    assert out_scan["text"] == ""
    assert out_scan["has_images"] is True
    assert "OCR" in out_scan["note"]

    # Invalid PDF header
    pdf_bad = ws / "broken.pdf"
    pdf_bad.write_bytes(b"not really a pdf file")
    out_bad = reader.handler({"path": str(pdf_bad)})
    assert out_bad["extraction_status"] == "invalid_pdf"
    assert out_bad["text"] == ""


def test_sandbox_and_extension_rejections(tmp_path: Path) -> None:
    registry, ws, outside = _make_registry(tmp_path)
    reader = registry.get("read_document_text")
    xlsx_tool = registry.get("create_spreadsheet_xlsx")
    pptx_tool = registry.get("create_presentation_pptx")
    assert reader is not None and xlsx_tool is not None and pptx_tool is not None

    secret = outside / "secret.txt"
    secret.write_text("top secret", encoding="utf-8")

    with pytest.raises(SandboxViolation):
        reader.handler({"path": str(secret)})
    with pytest.raises(SandboxViolation):
        reader.handler({"path": "../outside/secret.txt"})
    with pytest.raises(SandboxViolation):
        xlsx_tool.handler({"path": str(outside / "bad.xlsx"), "sheets": [{"name": "S", "rows": [[1]]}]})
    with pytest.raises(SandboxViolation):
        pptx_tool.handler({"path": str(outside / "bad.pptx"), "slides": [{"title": "T"}]})

    (ws / "bin.exe").write_bytes(b"MZ")
    with pytest.raises(ValueError, match="no soportado"):
        reader.handler({"path": "bin.exe"})
    with pytest.raises(ValueError, match="\\.xlsx"):
        xlsx_tool.handler({"path": "wrong.csv", "sheets": [{"name": "S", "rows": [[1]]}]})
    with pytest.raises(ValueError, match="\\.pptx"):
        pptx_tool.handler({"path": "wrong.docx", "slides": [{"title": "T"}]})


def test_convert_units_all_categories(tmp_path: Path) -> None:
    registry, _ws, _out = _make_registry(tmp_path)
    conv = registry.get("convert_units")
    assert conv is not None

    # Temperature
    assert conv.handler({"value": 0, "from_unit": "C", "to_unit": "F"})["result"] == 32
    assert conv.handler({"value": 100, "from_unit": "°c", "to_unit": "fahrenheit"})["result"] == 212
    assert conv.handler({"value": -40, "from_unit": "c", "to_unit": "f"})["result"] == -40
    assert conv.handler({"value": 0, "from_unit": "c", "to_unit": "k"})["result"] == 273.15
    assert math.isclose(conv.handler({"value": 300, "from_unit": "k", "to_unit": "c"})["result"], 26.85, abs_tol=1e-6)
    with pytest.raises(ValueError, match="cero absoluto"):
        conv.handler({"value": -300, "from_unit": "c", "to_unit": "k"})

    # Length
    assert math.isclose(conv.handler({"value": 1, "from_unit": "km", "to_unit": "m"})["result"], 1000)
    assert math.isclose(conv.handler({"value": 1, "from_unit": "in", "to_unit": "cm"})["result"], 2.54)
    assert math.isclose(conv.handler({"value": 1, "from_unit": "mi", "to_unit": "km"})["result"], 1.609344)
    assert math.isclose(conv.handler({"value": 3, "from_unit": "ft", "to_unit": "yd"})["result"], 1.0)
    assert math.isclose(conv.handler({"value": 10, "from_unit": "mm", "to_unit": "cm"})["result"], 1.0)

    # Mass
    assert math.isclose(conv.handler({"value": 1000, "from_unit": "mg", "to_unit": "g"})["result"], 1.0)
    assert math.isclose(conv.handler({"value": 1, "from_unit": "t", "to_unit": "kg"})["result"], 1000.0)
    assert math.isclose(conv.handler({"value": 16, "from_unit": "oz", "to_unit": "lb"})["result"], 1.0, abs_tol=1e-5)

    # Volume (US)
    vol = conv.handler({"value": 1, "from_unit": "gal", "to_unit": "l"})
    assert math.isclose(vol["result"], 3.785412, abs_tol=1e-5)
    assert vol["volume_standard"] == "US customary"
    assert math.isclose(conv.handler({"value": 1, "from_unit": "cup", "to_unit": "fl oz"})["result"], 8.0, abs_tol=1e-5)
    assert math.isclose(conv.handler({"value": 500, "from_unit": "ml", "to_unit": "l"})["result"], 0.5)

    # Speed
    assert math.isclose(conv.handler({"value": 36, "from_unit": "km/h", "to_unit": "m/s"})["result"], 10.0)
    assert math.isclose(conv.handler({"value": 60, "from_unit": "mph", "to_unit": "km/h"})["result"], 96.56064, abs_tol=1e-4)

    # Time
    assert math.isclose(conv.handler({"value": 2, "from_unit": "h", "to_unit": "min"})["result"], 120.0)
    assert math.isclose(conv.handler({"value": 1, "from_unit": "d", "to_unit": "h"})["result"], 24.0)
    assert math.isclose(conv.handler({"value": 1500, "from_unit": "ms", "to_unit": "s"})["result"], 1.5)

    # Data (1000 vs 1024 clearly labeled)
    d_dec = conv.handler({"value": 1, "from_unit": "gb", "to_unit": "mb"})
    assert d_dec["data_base"] == 1000
    assert d_dec["data_standard"] == "decimal (SI/1000)"
    assert d_dec["result"] == 1000
    assert d_dec["decimal_1000_result"] == 1000
    assert d_dec["binary_1024_result"] == 1024

    d_bin = conv.handler({"value": 1, "from_unit": "gb", "to_unit": "mb", "data_base": 1024})
    assert d_bin["data_base"] == 1024
    assert d_bin["data_standard"] == "binary (IEC/1024)"
    assert d_bin["result"] == 1024

    d_iec = conv.handler({"value": 1, "from_unit": "kib", "to_unit": "b"})
    assert d_iec["data_base"] == 1024
    assert d_iec["result"] == 1024

    assert conv.verifier({}, d_iec).verified is True

    # Errors
    with pytest.raises(ValueError, match="incompatibles"):
        conv.handler({"value": 5, "from_unit": "kg", "to_unit": "km"})
    with pytest.raises(ValueError, match="desconocida"):
        conv.handler({"value": 5, "from_unit": "furlong", "to_unit": "m"})
    with pytest.raises(ValueError, match="booleano"):
        conv.handler({"value": True, "from_unit": "m", "to_unit": "cm"})
    with pytest.raises(ValueError, match="número válido"):
        conv.handler({"value": float("nan"), "from_unit": "m", "to_unit": "cm"})


def test_sort_and_compare_table(tmp_path: Path) -> None:
    registry, _ws, _out = _make_registry(tmp_path)
    sorter = registry.get("sort_and_compare_table")
    assert sorter is not None

    rows = [
        {"ciudad": "Óscar", "venta": "$1,200.50", "margen": "15%"},
        {"ciudad": "ana", "venta": "$300", "margen": "20%"},
        {"ciudad": "Ángel", "venta": None, "margen": "10%"},
        {"ciudad": "beto", "venta": "$900.50", "margen": "25%"},
    ]
    # Numeric descending, missing at end
    out_num = sorter.handler({"rows": rows, "sort_by": "venta", "descending": True})
    assert out_num["ok"] is True
    assert out_num["sort_mode"] == "numeric"
    assert [r["ciudad"] for r in out_num["rows"]] == ["Óscar", "beto", "ana", "Ángel"]
    assert out_num["stats"]["venta"] == {
        "count": 3,
        "min": 300,
        "max": 1200.5,
        "sum": 2401,
        "avg": round(2401 / 3, 10),
        "range": 900.5,
    }
    assert out_num["stats"]["margen"] == {
        "count": 4,
        "min": 10,
        "max": 25,
        "sum": 70,
        "avg": 17.5,
        "range": 15,
    }
    # Verify input was not mutated
    assert rows[0]["ciudad"] == "Óscar"
    assert sorter.verifier({}, out_num).verified is True

    # Accent-insensitive ascending text sort
    out_txt = sorter.handler({"rows": rows, "sort_by": "ciudad", "order": "asc"})
    assert out_txt["sort_mode"] == "text"
    assert [r["ciudad"] for r in out_txt["rows"]] == ["ana", "Ángel", "beto", "Óscar"]

    # Empty list
    out_empty = sorter.handler({"rows": [], "sort_by": "x"})
    assert out_empty["row_count"] == 0
    assert out_empty["rows"] == []
    assert out_empty["stats"] == {}
