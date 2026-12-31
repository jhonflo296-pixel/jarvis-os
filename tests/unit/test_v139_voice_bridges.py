"""Unit tests for Skydive v139 deterministic ES/EN voice bridge router."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from jarvis.core.skydive_v128 import OverlayChecklist, PendingActionTriggerBinding
from jarvis.core.skydive_v139_voice_router import SkydiveVoiceBridgeRouter
from jarvis.voice.live_session import LiveVoiceBridge


class _FakeChecklistOverlay:
    def __init__(self, return_value: int = 1) -> None:
        self.return_value = return_value
        self.calls: list[tuple[OverlayChecklist, dict[str, Any]]] = []

    def show_checklist(self, checklist: OverlayChecklist, **kwargs: Any) -> int:
        self.calls.append((checklist, kwargs))
        return self.return_value


class TestHandsFreeArmRouting:
    @pytest.mark.parametrize(
        ("utterance", "expected_kind", "expected_lang", "expected_action"),
        [
            ("cuando chasquee los dedos, envía el correo", "snap", "es", "envía el correo"),
            ("Oye Nova, cuando aplauda toma una captura", "clap", "es", "toma una captura"),
            ("cuando haga un doble toque, abre notas", "double_tap", "es", "abre notas"),
            ("cuando asienta con la cabeza confirma la cita", "nod", "es", "confirma la cita"),
            ("cuando diga 'listo', envía el reporte", "custom_voice", "es", "envía el reporte"),
            ("envía el correo cuando chasquee los dedos", "snap", "es", "envía el correo"),
            ("when I snap, send", "snap", "en", "send"),
            ("Hey Jarvis, when I snap my fingers, send the email", "snap", "en", "send the email"),
            ("when I clap, take a screenshot", "clap", "en", "take a screenshot"),
            ("when I double tap, mute the mic", "double_tap", "en", "mute the mic"),
            ("when I nod my head, start recording", "nod", "en", "start recording"),
            ("when I say 'go', launch the build", "custom_voice", "en", "launch the build"),
            ("arm snap trigger to open terminal", "snap", "en", "open terminal"),
        ],
    )
    def test_arms_all_trigger_kinds_es_en(
        self,
        utterance: str,
        expected_kind: str,
        expected_lang: str,
        expected_action: str,
    ) -> None:
        router = SkydiveVoiceBridgeRouter()
        calls: list[PendingActionTriggerBinding] = []

        result = router.route(
            utterance,
            action_callback=lambda b: (calls.append(b), "ok")[1],
            now=12.0,
        )

        assert result is not None
        assert result.intent == "hands_free_arm"
        assert result.trigger_kind == expected_kind
        assert result.language == expected_lang
        assert result.action_description == expected_action
        assert result.binding is not None
        assert result.binding.trigger_kind == expected_kind
        assert result.binding.armed_at == 12.0
        assert calls == []
        assert len(router.hands_free.armed_triggers()) == 1

    def test_armed_irreversible_action_still_passes_through_gate(self) -> None:
        router = SkydiveVoiceBridgeRouter()
        fired: list[str] = []

        res = router.route(
            "cuando chasquee los dedos, envía el correo",
            action_callback=lambda b: fired.append(b.action_id),
        )
        assert res is not None and res.intent == "hands_free_arm"

        dispatch = router.hands_free.handle_trigger("snap")
        assert dispatch.status == "awaiting_confirmation"
        assert fired == []

        confirmed = router.hands_free.confirm("sí confirmo")
        assert confirmed.status == "executed"
        assert len(fired) == 1


class TestVideoScrubRouting:
    @pytest.mark.parametrize(
        ("utterance", "expected_lang", "expected_target"),
        [
            ("busca en el video cuando aparece el logo rojo", "es", "el logo rojo"),
            ("encuentra en este video donde sale la gráfica de ventas", "es", "la gráfica de ventas"),
            ("Jarvis, busca en el video las gafas de sol", "es", "las gafas de sol"),
            ("search the video for when the logo appears", "en", "the logo appears"),
            ("find in the video where he opens settings", "en", "he opens settings"),
            ("jump to when the error pops up in the video", "en", "the error pops up"),
        ],
    )
    def test_creates_video_scrub_session_es_en(
        self,
        utterance: str,
        expected_lang: str,
        expected_target: str,
    ) -> None:
        router = SkydiveVoiceBridgeRouter()
        result = router.route(
            utterance,
            video_path="demo.mp4",
            video_duration_s=120.0,
            coarse_step_s=15.0,
        )

        assert result is not None
        assert result.intent == "video_scrub"
        assert result.language == expected_lang
        assert result.scrub_target == expected_target
        assert result.scrub_session is not None
        assert result.scrub_session.video_path == "demo.mp4"
        assert result.scrub_session.duration_s == 120.0
        assert result.scrub_session.coarse_step_s == 15.0
        assert result.scrub_session.target_description == expected_target


class TestQuickClipRouting:
    @pytest.mark.parametrize(
        ("utterance", "expected_lang", "expected_duration", "expected_valid", "expected_draft"),
        [
            ("graba un clip de 3 segundos", "es", 3.0, True, None),
            ("graba un clip de 5.5 segundos de la pantalla", "es", 5.5, True, None),
            ("graba un clip de 3 segundos y adjúntalo al borrador draft-42", "es", 3.0, True, "draft-42"),
            ("captura 4 segundos de pantalla", "es", 4.0, True, None),
            ("graba un clip de 45 segundos", "es", 45.0, False, None),
            ("graba un clip de 0.2 segundos", "es", 0.2, False, None),
            ("record a 3 second screen clip", "en", 3.0, True, None),
            ("record a quick clip for 6 seconds and attach to draft msg-9", "en", 6.0, True, "msg-9"),
            ("capture the screen for 3 seconds", "en", 3.0, True, None),
            ("record a clip of 35 seconds", "en", 35.0, False, None),
        ],
    )
    def test_creates_and_validates_clip_plan_es_en(
        self,
        utterance: str,
        expected_lang: str,
        expected_duration: float,
        expected_valid: bool,
        expected_draft: str | None,
    ) -> None:
        router = SkydiveVoiceBridgeRouter()
        result = router.route(utterance, clip_output_path="out/clip.mp4")

        assert result is not None
        assert result.intent == "quick_clip"
        assert result.language == expected_lang
        assert result.clip_plan is not None
        assert result.clip_duration_s == expected_duration
        assert result.clip_plan.duration_s == expected_duration
        assert result.clip_plan.output_path == "out/clip.mp4"
        assert result.clip_plan.attach_to_draft_id == expected_draft
        assert result.clip_valid is expected_valid
        if expected_valid:
            assert result.clip_error is None
        else:
            assert result.clip_error is not None

    def test_blank_output_path_marks_clip_invalid(self) -> None:
        router = SkydiveVoiceBridgeRouter()
        result = router.route("graba un clip de 3 segundos", clip_output_path="   ")
        assert result is not None
        assert result.intent == "quick_clip"
        assert result.clip_valid is False
        assert result.clip_error == "output_path must not be empty"


class TestWebcamChecklistRouting:
    @pytest.mark.parametrize(
        ("utterance", "expected_lang", "expected_title"),
        [
            ("lee la receta de la cámara", "es", "Receta"),
            ("convierte lo de la cámara en lista", "es", "Webcam items"),
            ("pasa lo que ves en la cámara a una lista de compras", "es", "Lista de compras"),
            ("escanea los ingredientes de la webcam", "es", "Ingredientes"),
            ("read the recipe from the camera", "en", "Recipe"),
            ("turn what's on the camera into a checklist", "en", "Webcam items"),
            ("make a shopping list from the webcam", "en", "Shopping list"),
        ],
    )
    def test_routes_webcam_checklist_es_en(
        self,
        utterance: str,
        expected_lang: str,
        expected_title: str,
    ) -> None:
        overlay = _FakeChecklistOverlay(return_value=1)
        router = SkydiveVoiceBridgeRouter()

        no_ocr = router.route(utterance)
        assert no_ocr is not None
        assert no_ocr.intent == "webcam_checklist"
        assert no_ocr.language == expected_lang
        assert no_ocr.checklist_title == expected_title
        assert no_ocr.checklist_result is None

        with_ocr = router.route(
            utterance,
            webcam_text="- 200g harina\n- 2 huevos",
            overlay=overlay,
        )
        assert with_ocr is not None
        assert with_ocr.intent == "webcam_checklist"
        assert with_ocr.checklist_result is not None
        assert with_ocr.checklist_result.item_count == 2
        assert with_ocr.checklist_result.published is True
        assert with_ocr.checklist_result.checklist.title == expected_title
        assert len(overlay.calls) == 1


class TestFalsePositives:
    @pytest.mark.parametrize(
        "utterance",
        [
            "",
            "   ",
            "hola cómo estás hoy",
            "¿qué hora es en Lima?",
            "abre Chrome y busca noticias",
            "¿qué significa chasquear los dedos?",
            "aplaudió muy fuerte en el concierto",
            "cuando llegues a casa, avísame",
            "cuando pueda te envío el correo",
            "when I get home, I will check my email",
            "what happens when you snap your fingers?",
            "busca un video de gatos en YouTube",
            "search for a video about cooking",
            "pausa el video",
            "pause the video",
            "me gusta cuando aparece ese personaje en el video",
            "ayer grabé un clip de 3 segundos",
            "reproduce el clip de 3 segundos",
            "how do I record a screen clip?",
            "graba un disco de jazz",
            "enciende la cámara",
            "turn on the camera",
            "mira la cámara",
            "haz una lista de compras",
            "¿qué receta puedo cocinar hoy?",
            "lee este correo por favor",
            "cámara lenta en el video",
        ],
    )
    def test_unrelated_phrases_return_none(self, utterance: str) -> None:
        router = SkydiveVoiceBridgeRouter()
        assert router.route(utterance) is None


class TestLiveVoiceBridgeIntegration:
    def test_lazy_router_access_without_init(self) -> None:
        bridge = LiveVoiceBridge.__new__(LiveVoiceBridge)
        bridge.runtime = SimpleNamespace()

        router_1 = bridge.skydive_v139_router
        router_2 = bridge.skydive_v139_router
        assert router_1 is router_2

        res = bridge.route_skydive_v132_intent("graba un clip de 3 segundos")
        assert res is not None
        assert res.intent == "quick_clip"
        assert res.clip_valid is True

        assert bridge.route_skydive_v132_intent("hola buenos días") is None

    def test_uses_runtime_guidance_overlay_when_compatible(self) -> None:
        overlay = _FakeChecklistOverlay(return_value=1)
        bridge = LiveVoiceBridge.__new__(LiveVoiceBridge)
        bridge.runtime = SimpleNamespace(guidance_overlay=overlay)

        res = bridge.route_skydive_v132_intent(
            "lee la receta de la cámara",
            webcam_text="1. 100g azúcar\n2. 1 taza leche",
        )
        assert res is not None
        assert res.intent == "webcam_checklist"
        assert res.checklist_result is not None
        assert res.checklist_result.published is True
        assert len(overlay.calls) == 1
