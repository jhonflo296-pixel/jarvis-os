"""Unit tests for Skydive v132 LiveMediaAssist."""

from __future__ import annotations

import pytest

from jarvis.core.skydive_v128 import QuickScreenClipAttachmentPlan, VideoScrubSession
from jarvis.core.skydive_v132_media import LiveMediaAssist


class TestScrubToScene:
    def test_finds_scene_and_pauses(self) -> None:
        events: list[tuple[str, str, float]] = []
        session = VideoScrubSession(
            video_path="tutorial.mp4",
            duration_s=50.0,
            target_description="gafas de sol",
            coarse_step_s=15.0,
        )

        def seek_fn(path: str, pos: float) -> None:
            events.append(("seek", path, pos))

        def match_fn(path: str, pos: float, target: str) -> bool:
            assert path == "tutorial.mp4"
            assert target == "gafas de sol"
            return pos >= 30.0

        def pause_fn(path: str, pos: float) -> None:
            events.append(("pause", path, pos))

        assist = LiveMediaAssist(seek_fn=seek_fn, match_fn=match_fn, pause_fn=pause_fn)
        result = assist.scrub_to_scene(session)

        assert result.found is True
        assert result.paused is True
        assert result.position_s == 30.0
        assert result.probes_run == 2
        assert session.found is True
        assert session.next_probe_position() is None
        assert events == [
            ("seek", "tutorial.mp4", 15.0),
            ("seek", "tutorial.mp4", 30.0),
            ("pause", "tutorial.mp4", 30.0),
        ]
        assert [s.action for s in result.steps] == ["seek", "seek", "pause"]

    def test_finds_scene_with_refined_timestamp(self) -> None:
        paused_at: list[float] = []
        session = VideoScrubSession("clip.mp4", duration_s=40.0, target_description="logo", coarse_step_s=20.0)
        assist = LiveMediaAssist()

        result = assist.scrub_to_scene(
            session,
            seek_fn=lambda path, pos: None,
            match_fn=lambda path, pos, target: 17.5 if pos == 20.0 else None,
            pause_fn=lambda path, pos: paused_at.append(pos),
        )

        assert result.found is True
        assert result.paused is True
        assert result.position_s == 17.5
        assert paused_at == [17.5]

    def test_scene_not_found_exhausts_duration_without_pause(self) -> None:
        seeks: list[float] = []
        pauses: list[float] = []
        session = VideoScrubSession("demo.mp4", duration_s=25.0, target_description="unicornio", coarse_step_s=10.0)
        assist = LiveMediaAssist(
            seek_fn=lambda path, pos: seeks.append(pos),
            match_fn=lambda path, pos, target: False,
            pause_fn=lambda path, pos: pauses.append(pos),
        )

        result = assist.scrub_to_scene(session)

        assert result.found is False
        assert result.paused is False
        assert result.position_s is None
        assert result.probes_run == 3
        assert seeks == [10.0, 20.0, 25.0]
        assert pauses == []
        assert session.found is False

    def test_already_found_session_does_not_reprobe(self) -> None:
        called = False
        session = VideoScrubSession("demo.mp4", duration_s=20.0, target_description="intro", coarse_step_s=5.0)
        session.mark_found(7.0)

        def fail_seek(path: str, pos: float) -> None:
            nonlocal called
            called = True

        assist = LiveMediaAssist(
            seek_fn=fail_seek,
            match_fn=lambda path, pos, target: True,
            pause_fn=lambda path, pos: None,
        )
        result = assist.scrub_to_scene(session)

        assert result.found is True
        assert result.position_s == 7.0
        assert result.probes_run == 0
        assert result.paused is False
        assert called is False

    def test_missing_scrub_callbacks_raise(self) -> None:
        session = VideoScrubSession("demo.mp4", duration_s=20.0, target_description="intro")
        with pytest.raises(ValueError):
            LiveMediaAssist().scrub_to_scene(session)


class TestQuickClipAttachment:
    def test_records_and_attaches_3s_clip_to_draft(self) -> None:
        recorded_plans: list[QuickScreenClipAttachmentPlan] = []
        attachments: list[tuple[str, str]] = []
        plan = QuickScreenClipAttachmentPlan(
            output_path="tmp/clip_3s.mp4",
            duration_s=3.0,
            attach_to_draft_id="draft-42",
            region=(10, 20, 640, 360),
        )

        def record_fn(p: QuickScreenClipAttachmentPlan) -> str:
            recorded_plans.append(p)
            return "recordings/final_3s.mp4"

        def attach_fn(clip_path: str, draft_id: str) -> None:
            attachments.append((clip_path, draft_id))

        assist = LiveMediaAssist(record_fn=record_fn, attach_fn=attach_fn)
        result = assist.execute_clip_plan(plan)

        assert result.ok is True
        assert result.attached is True
        assert result.draft_id == "draft-42"
        assert result.recorded_path == "recordings/final_3s.mp4"
        assert result.duration_s == 3.0
        assert result.error is None
        assert recorded_plans == [plan]
        assert attachments == [("recordings/final_3s.mp4", "draft-42")]

    def test_records_without_draft_uses_output_path_fallback(self) -> None:
        plan = QuickScreenClipAttachmentPlan(output_path="clip_only.mp4", duration_s=3.0)
        attached = False

        def attach_fn(clip_path: str, draft_id: str) -> None:
            nonlocal attached
            attached = True

        result = LiveMediaAssist().execute_clip_plan(
            plan,
            record_fn=lambda p: None,
            attach_fn=attach_fn,
        )

        assert result.ok is True
        assert result.attached is False
        assert result.recorded_path == "clip_only.mp4"
        assert attached is False

    @pytest.mark.parametrize(
        "plan",
        [
            QuickScreenClipAttachmentPlan(output_path="   ", duration_s=3.0, attach_to_draft_id="draft-1"),
            QuickScreenClipAttachmentPlan(output_path="clip.mp4", duration_s=0.1, attach_to_draft_id="draft-1"),
            QuickScreenClipAttachmentPlan(output_path="clip.mp4", duration_s=45.0, attach_to_draft_id="draft-1"),
            QuickScreenClipAttachmentPlan(
                output_path="clip.mp4",
                duration_s=3.0,
                attach_to_draft_id="draft-1",
                region=(-1, 0, 100, 100),
            ),
            QuickScreenClipAttachmentPlan(
                output_path="clip.mp4",
                duration_s=3.0,
                attach_to_draft_id="draft-1",
                region=(0, 0, 0, 100),
            ),
            QuickScreenClipAttachmentPlan(output_path="clip.mp4", duration_s=3.0, attach_to_draft_id="  "),
        ],
    )
    def test_rejects_invalid_plan_without_calling_callbacks(self, plan: QuickScreenClipAttachmentPlan) -> None:
        called = False

        def fail_record(p: QuickScreenClipAttachmentPlan) -> str:
            nonlocal called
            called = True
            return p.output_path

        def fail_attach(path: str, draft_id: str) -> None:
            nonlocal called
            called = True

        result = LiveMediaAssist(record_fn=fail_record, attach_fn=fail_attach).execute_clip_plan(plan)

        assert result.ok is False
        assert result.attached is False
        assert result.recorded_path is None
        assert result.error is not None
        assert called is False

    def test_empty_recorded_path_fails_without_attaching(self) -> None:
        plan = QuickScreenClipAttachmentPlan(output_path="clip.mp4", duration_s=3.0, attach_to_draft_id="draft-7")
        attached = False

        def fail_attach(path: str, draft_id: str) -> None:
            nonlocal attached
            attached = True

        result = LiveMediaAssist().execute_clip_plan(
            plan,
            record_fn=lambda p: "   ",
            attach_fn=fail_attach,
        )

        assert result.ok is False
        assert result.attached is False
        assert result.error == "record_fn returned an empty clip path"
        assert attached is False

    def test_missing_attach_fn_raises_before_recording(self) -> None:
        plan = QuickScreenClipAttachmentPlan(output_path="clip.mp4", duration_s=3.0, attach_to_draft_id="draft-9")
        recorded = False

        def record_fn(p: QuickScreenClipAttachmentPlan) -> str:
            nonlocal recorded
            recorded = True
            return p.output_path

        with pytest.raises(ValueError, match="attach_fn"):
            LiveMediaAssist(record_fn=record_fn).execute_clip_plan(plan)

        assert recorded is False
