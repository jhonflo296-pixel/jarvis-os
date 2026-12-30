"""Unit tests for Skydive v128 helpers."""

from __future__ import annotations

import pytest

from jarvis.core.skydive_v128 import (
    HandsFreeActionTrigger,
    OverlayChecklist,
    QuickScreenClipAttachmentPlan,
    SpeakerTracker,
    VideoScrubSession,
    WebcamObjectActionMapper,
)


class TestOverlayChecklist:
    def test_add_mark_and_progress(self) -> None:
        cl = OverlayChecklist(title="Illustrator tasks")
        a = cl.add("Dibujar círculo")
        b = cl.add("Agregar manecillas")
        assert cl.progress() == (0, 2)
        assert not cl.is_complete()

        assert cl.mark_done(a.item_id, now=10.0)
        assert cl.progress() == (1, 2)
        assert cl.render_lines() == ["[x] Dibujar círculo", "[ ] Agregar manecillas"]

        assert cl.mark_done(b.item_id, now=12.0)
        assert cl.is_complete()
        assert cl.mark_pending(a.item_id)
        assert cl.progress() == (1, 2)

    def test_empty_label_raises(self) -> None:
        with pytest.raises(ValueError):
            OverlayChecklist().add("   ")


class TestSpeakerTracker:
    def test_tracks_primary_and_multiple_speakers(self) -> None:
        tracker = SpeakerTracker(primary_speaker_id="spk-a")
        tracker.register_speaker("spk-a", "Jhon")
        tracker.register_speaker("spk-b", "Invitado")

        tracker.record("spk-a", "Abre el correo", 0.0, 1.4)
        tracker.record("spk-b", "Hola, pásame el agua", 1.5, 3.0)
        tracker.record("spk-a", "Sí, envíalo", 3.1, 4.0)

        assert tracker.label_for("spk-a") == "Jhon"
        assert tracker.label_for("spk-unknown") == "spk-unknown"
        assert tracker.last_speaker() == "spk-a"
        assert tracker.active_speakers() == ["spk-a", "spk-b"]
        assert len(tracker.primary_segments()) == 2


class TestVideoScrubSession:
    def test_probes_and_pauses_when_found(self) -> None:
        session = VideoScrubSession("demo.mp4", duration_s=35.0, target_description="gafas de sol", coarse_step_s=15.0)
        assert session.next_probe_position() == 15.0
        assert session.next_probe_position() == 30.0
        step = session.mark_found(28.5)
        assert step.action == "pause"
        assert step.position_s == 28.5
        assert session.next_probe_position() is None

    def test_invalid_duration_raises(self) -> None:
        with pytest.raises(ValueError):
            VideoScrubSession("demo.mp4", duration_s=0.0, target_description="x")


class TestHandsFreeActionTrigger:
    def test_arm_fire_once_and_disarm(self) -> None:
        trig = HandsFreeActionTrigger()
        trig.arm("snap", "send-email-1", "Send Gmail draft", now=5.0)
        assert len(trig.armed_triggers()) == 1

        fired = trig.fire("snap")
        assert fired is not None and fired.action_id == "send-email-1"
        assert trig.fire("snap") is None

        trig.arm("clap", "capture-1", "Take photo", now=6.0)
        assert trig.disarm("clap") is True
        assert trig.disarm("clap") is False


class TestWebcamObjectActionMapper:
    def test_parses_recipe_into_checklist(self) -> None:
        raw = """
        - 200g harina
        * 2 huevos
        • pizca de sal
        """
        items = WebcamObjectActionMapper.parse_lines(raw)
        assert len(items) == 3
        assert items[0].quantity == "200g"
        assert items[0].text == "harina"

        cl = WebcamObjectActionMapper.to_checklist(raw, title="Receta")
        assert cl.progress() == (0, 3)


class TestQuickScreenClipAttachmentPlan:
    def test_validation(self) -> None:
        ok = QuickScreenClipAttachmentPlan(
            output_path="clip.mp4",
            duration_s=3.0,
            attach_to_draft_id="draft-42",
            region=(0, 0, 640, 360),
        )
        assert ok.is_valid()
        assert not QuickScreenClipAttachmentPlan(output_path="", duration_s=3.0).is_valid()
        assert not QuickScreenClipAttachmentPlan(output_path="clip.mp4", duration_s=60.0).is_valid()
        assert not QuickScreenClipAttachmentPlan(output_path="clip.mp4", duration_s=3.0, region=(-1, 0, 100, 100)).is_valid()
