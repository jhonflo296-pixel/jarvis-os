"""Unit tests for v133 guide_on_screen resolution & tight text segmentation."""

from __future__ import annotations

import io
from typing import Any

from PIL import Image

from jarvis.tools.visual_agent import (
    _capture_screen_for_monitor,
    _extract_ocr_word_span_candidates,
)
from jarvis.vision.ocr import upscale_image_for_ocr


def _make_jpeg(w: int, h: int, quality: int = 85) -> bytes:
    img = Image.new("RGB", (w, h), (240, 240, 245))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


class TestUpscaleImageForOcr:
    def test_upscales_low_res_frame_and_reports_exact_scale(self) -> None:
        raw = _make_jpeg(640, 360)
        out_bytes, scale, orig_w, orig_h = upscale_image_for_ocr(raw, min_short_edge=1080, max_scale=2.0)
        assert orig_w == 640
        assert orig_h == 360
        assert 1.99 <= scale <= 2.01
        with Image.open(io.BytesIO(out_bytes)) as img:
            assert img.format == "PNG"
            assert img.size == (1280, 720)

    def test_skips_already_hd_frame(self) -> None:
        raw = _make_jpeg(1920, 1080)
        out_bytes, scale, orig_w, orig_h = upscale_image_for_ocr(raw, min_short_edge=1080)
        assert out_bytes == raw
        assert scale == 1.0
        assert (orig_w, orig_h) == (1920, 1080)


class TestCaptureScreenForMonitorHd:
    def test_passes_hd_kwargs_when_supported(self) -> None:
        seen: dict[str, Any] = {}

        class _HdCap:
            def capture_screen(self, **kwargs: Any) -> dict[str, Any]:
                seen.update(kwargs)
                return {"ok": True}

        res = _capture_screen_for_monitor(_HdCap(), monitor_index=2, max_w=1920, max_h=1080, quality=92)
        assert res["ok"] is True
        assert seen == {"monitor_index": 2, "with_local_ocr": False, "max_w": 1920, "max_h": 1080, "quality": 92}

    def test_falls_back_gracefully_for_legacy_mock(self) -> None:
        class _LegacyCap:
            def capture_screen(self, *, with_local_ocr: bool = False) -> dict[str, Any]:
                return {"ok": True, "with_local_ocr": with_local_ocr}

        res = _capture_screen_for_monitor(_LegacyCap(), monitor_index=1, max_w=1920, max_h=1080, quality=92)
        assert res == {"ok": True, "with_local_ocr": False}


class TestTightOcrWordSegmentation:
    def _extract(self, words: list[dict[str, Any]], target_tokens: list[str], phrase: str):
        return _extract_ocr_word_span_candidates(
            words,
            target_tokens,
            phrase,
            sx=1.0,
            sy=1.0,
            ox=0,
            oy=0,
            target_w=1920,
            target_h=1080,
            v_region="",
            h_region="",
            dpi_scale=1.0,
        )

    def test_does_not_merge_adjacent_tight_buttons(self) -> None:
        # "Guardar" (x=100..155) and "como" (x=185..225) separated by 30px on 14px tall text:
        # 14 * 1.45 = 20.3px -> must NOT merge across a 30px gap between separate controls!
        words = [
            {"text": "Guardar", "x": 100, "y": 100, "w": 55, "h": 14},
            {"text": "como", "x": 185, "y": 100, "w": 40, "h": 14},
        ]
        hits = self._extract(words, ["guardar", "como"], "guardar como")
        assert hits == []

    def test_keeps_real_multi_word_label_together(self) -> None:
        # Normal inter-word space (6px) merges cleanly into one tight label box.
        words = [
            {"text": "Guardar", "x": 100, "y": 100, "w": 55, "h": 14},
            {"text": "como", "x": 161, "y": 100, "w": 40, "h": 14},
        ]
        hits = self._extract(words, ["guardar", "como"], "guardar como")
        assert len(hits) == 1
        assert hits[0][1]["bbox"] == [100, 100, 201, 114]

    def test_separates_delimiter_separated_items(self) -> None:
        words = [
            {"text": "Editar", "x": 100, "y": 100, "w": 42, "h": 14},
            {"text": "|", "x": 146, "y": 100, "w": 4, "h": 14},
            {"text": "Ver", "x": 154, "y": 100, "w": 26, "h": 14},
        ]
        hits = self._extract(words, ["editar", "ver"], "editar ver")
        assert hits == []

    def test_separates_tightly_stacked_rows(self) -> None:
        # Two 14px rows with 8.5px center delta (tight menu/list) must NOT collapse into one row.
        words = [
            {"text": "Archivo", "x": 100, "y": 100, "w": 50, "h": 14},
            {"text": "Nuevo", "x": 156, "y": 109, "w": 44, "h": 14},
        ]
        hits = self._extract(words, ["archivo", "nuevo"], "archivo nuevo")
        assert hits == []
