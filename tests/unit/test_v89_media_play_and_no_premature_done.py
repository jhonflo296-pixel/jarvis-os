from __future__ import annotations

import shutil
import urllib.parse
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import jarvis.tools.visual_agent as vis_mod
from jarvis.app import build_runtime
from jarvis.core.contracts import OperatingMode
from jarvis.tools.visual_agent import (
    _goal_requires_physical_action,
    _open_url_for_operator,
    _should_reject_premature_done,
    build_direct_media_search_url,
    decide_next_visual_step,
)


def _isolated_repo(tmp_path: Path, name: str = "jarvis_v89") -> Path:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    return tmp_repo


def _fake_capture_ok(window_title: str = "YouTube - Google Chrome", screen_changed: bool = True) -> dict[str, Any]:
    return {
        "ok": True,
        "blocked": False,
        "width": 1920,
        "height": 1080,
        "jpeg_bytes": b"fake-jpeg",
        "screen_changed": screen_changed,
        "window_title": window_title,
    }


def test_should_reject_premature_done_helper_rules() -> None:
    # Mutation goals with 0 steps, no override, retries < 2 -> MUST reject
    for goal in (
        "pausa el video en YouTube haciendo clic en el centro del reproductor",
        "pon una música relajante en YouTube",
        "reproduce lo-fi en YouTube",
        "haz clic en el botón Enviar",
        "desliza hacia abajo en la lista",
        "abre configuración y activa modo oscuro",
        "busca y reproduce música jazz",
    ):
        assert _goal_requires_physical_action(goal) is True
        assert _should_reject_premature_done(goal, [], has_override=False, retries=0) is True
        assert _should_reject_premature_done(goal, [], has_override=False, retries=1) is True
        # Retries cap at 2
        assert _should_reject_premature_done(goal, [], has_override=False, retries=2) is False
        # Deterministic override_steps must NEVER be rejected
        assert _should_reject_premature_done(goal, [], has_override=True, retries=0) is False
        # Once at least 1 physical step ran, allow completion
        assert _should_reject_premature_done(goal, [{"step": 1, "action": "click"}], has_override=False, retries=0) is False

    # Pure read-only goals without action verbs -> allowed to complete with 0 physical steps
    for ro_goal in (
        "solo lee lo que dice la pantalla",
        "cuántas notificaciones hay en pantalla",
        "cuantas pestañas visibles",
        "qué dice el mensaje de error",
        "que dice el título",
        "",
    ):
        assert _goal_requires_physical_action(ro_goal) is False
        assert _should_reject_premature_done(ro_goal, [], has_override=False, retries=0) is False


def test_operate_screen_and_web_rejects_premature_done_and_executes_real_pause(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    synthetic_verifier,
) -> None:
    rt = build_runtime(_isolated_repo(tmp_path, "v89_no_premature_done"), offline=True)
    decisions = synthetic_verifier(rt, lambda frame, title: clicks == [(960, 486)] and "YouTube" in title)
    try:
        clicks: list[tuple[int, int]] = []
        seen_resume_notes: list[str] = []

        monkeypatch.setattr(rt.capture, "capture_screen", lambda **_kw: _fake_capture_ok("Video Musical - YouTube - Google Chrome"))
        monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", lambda *_a, **_kw: [])
        monkeypatch.setattr(vis_mod, "_focus_target_environment", lambda **_kw: {"ok": True})
        monkeypatch.setattr(vis_mod, "_focus_any_browser_or_previous_window", lambda **_kw: {"ok": True})
        monkeypatch.setattr(vis_mod, "_get_physical_cursor_pos", lambda: None)
        monkeypatch.setattr(vis_mod, "perform_click_at", lambda x, y, **_kw: clicks.append((int(x), int(y))) or (int(x), int(y)))
        monkeypatch.setattr(vis_mod.time, "sleep", lambda _s: None)

        # Step 1: Gemini hallucinates completed/done with 0 steps.
        # Step 2: After retry_hint injection, Gemini executes click on player center.
        # Step 3: Gemini sees video paused and returns completed/done.
        scripted = [
            {"ok": True, "status": "completed", "blocker_type": "none", "action": "done", "thought": "Video pausado."},
            {
                "ok": True,
                "status": "continue",
                "blocker_type": "none",
                "action": "click",
                "x_norm": 500,
                "y_norm": 450,
                "px": 960,
                "py": 486,
                "has_coords": True,
                "element_label": "Centro del reproductor YouTube",
                "thought": "Haciendo clic en el centro del reproductor para pausar.",
            },
            {"ok": True, "status": "completed", "blocker_type": "none", "action": "done", "thought": "El video quedó pausado."},
        ]
        call_idx = {"i": 0}

        def _fake_decide(*_a: Any, **kw: Any) -> dict[str, Any]:
            seen_resume_notes.append(str(kw.get("resume_note") or ""))
            out = scripted[min(call_idx["i"], len(scripted) - 1)]
            call_idx["i"] += 1
            return out

        monkeypatch.setattr(vis_mod, "decide_next_visual_step", _fake_decide)

        res, _, _ = rt.executor.execute_step(
            task_id="t_v89_pause",
            step_id="s1",
            correlation_id="c1",
            tool_name="operate_screen_and_web",
            arguments={
                "goal": "pausa el video en YouTube haciendo clic en el centro del reproductor",
                "speed": "turbo",
                "dry_run": False,
            },
            mode=OperatingMode.OPERATOR,
        )
        assert res.ok and res.verified
        assert res.output["status"] == "completed"
        assert res.output["steps_completed"] == 1
        assert len(res.output["steps_log"]) == 1
        assert res.output["steps_log"][0]["action"] == "click"
        assert clicks == [(960, 486)]
        assert seen_resume_notes[0] == ""
        assert "AÚN NO HAS EJECUTADO NINGÚN PASO FÍSICO" in seen_resume_notes[1]
        assert seen_resume_notes[2] == ""

        # Deterministic override_steps with step-1 done must NOT be blocked
        res_ov, _, _ = rt.executor.execute_step(
            task_id="t_v89_ov",
            step_id="s1",
            correlation_id="c2",
            tool_name="operate_screen_and_web",
            arguments={
                "goal": "pausa el video en YouTube",
                "dry_run": True,
                "override_steps": [{"status": "completed", "action": "done", "thought": "Override directo."}],
            },
            mode=OperatingMode.OPERATOR,
        )
        assert res_ov.ok and res_ov.output["status"] == "completed"
        assert res_ov.output["steps_completed"] == 0
        assert decisions == [True]
    finally:
        rt.shutdown()


def test_build_direct_media_search_url_and_start_url_auto_upgrade(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    synthetic_verifier,
) -> None:
    u_relax = build_direct_media_search_url("pon una música relajante en YouTube")
    assert u_relax is not None
    assert u_relax.startswith("https://www.youtube.com/results?search_query=")
    assert urllib.parse.parse_qs(urllib.parse.urlparse(u_relax).query)["search_query"] == ["música relajante"]

    u_lofi = build_direct_media_search_url("reproduce lo-fi en YouTube")
    assert u_lofi == "https://www.youtube.com/results?search_query=lo-fi"

    u_beats = build_direct_media_search_url("reproduce lofi beats en YouTube")
    assert u_beats is not None
    assert urllib.parse.parse_qs(urllib.parse.urlparse(u_beats).query)["search_query"] == ["lofi beats"]

    for random_goal in (
        "pon música cualquiera random en YouTube",
        "pon música cualquiera en YouTube",
        "pon una canción cualquiera en YouTube",
    ):
        u_rand = build_direct_media_search_url(random_goal)
        assert u_rand is not None
        assert urllib.parse.parse_qs(urllib.parse.urlparse(u_rand).query)["search_query"] == ["música relajante mix"]

    # Non-YouTube or non-play goals must return None
    for non_media_goal in (
        "pon una música relajante en Spotify",
        "pausa el video en YouTube haciendo clic en el centro del reproductor",
        "abre YouTube",
        "lee los comentarios en YouTube",
        "reproduce el video en YouTube",
        "busca recetas de pasta en Google",
        "",
    ):
        assert build_direct_media_search_url(non_media_goal) is None

    # Verify operate_screen_and_web upgrades empty & bare YouTube start_url and clicks first video before finishing
    rt = build_runtime(_isolated_repo(tmp_path, "v89_yt_upgrade"), offline=True)
    decisions = synthetic_verifier(rt, lambda frame, title: clicked_xy == [(672, 346)] and opened_urls == [u_relax])
    try:
        opened_urls: list[str] = []
        clicked_xy: list[tuple[int, int]] = []

        monkeypatch.setattr(
            vis_mod,
            "_open_url_for_operator",
            lambda url, _prof="", **_kw: opened_urls.append(url) or {"opened": url, "reused_window": True},
        )
        monkeypatch.setattr(rt.capture, "capture_screen", lambda **_kw: _fake_capture_ok("música relajante - YouTube - Google Chrome"))
        monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", lambda *_a, **_kw: [])
        monkeypatch.setattr(vis_mod, "_focus_target_environment", lambda **_kw: {"ok": True})
        monkeypatch.setattr(vis_mod, "_focus_any_browser_or_previous_window", lambda **_kw: {"ok": True})
        monkeypatch.setattr(vis_mod, "_get_physical_cursor_pos", lambda: None)
        monkeypatch.setattr(vis_mod, "perform_click_at", lambda x, y, **_kw: clicked_xy.append((int(x), int(y))) or (int(x), int(y)))
        monkeypatch.setattr(vis_mod.time, "sleep", lambda _s: None)

        scripted = [
            # Step 1 tries to finish on search results -> rejected!
            {"ok": True, "status": "completed", "blocker_type": "none", "action": "done", "thought": "Resultados listos."},
            # Step 2 clicks first video thumbnail
            {
                "ok": True,
                "status": "continue",
                "blocker_type": "none",
                "action": "click",
                "x_norm": 350,
                "y_norm": 320,
                "px": 672,
                "py": 346,
                "has_coords": True,
                "element_label": "Primer video música relajante",
                "thought": "Abriendo el primer video.",
            },
            {"ok": True, "status": "completed", "blocker_type": "none", "action": "done", "thought": "Música relajante sonando."},
        ]
        idx = {"i": 0}
        notes: list[str] = []

        def _fake_decide(*_a: Any, **kw: Any) -> dict[str, Any]:
            notes.append(str(kw.get("resume_note") or ""))
            out = scripted[min(idx["i"], len(scripted) - 1)]
            idx["i"] += 1
            return out

        monkeypatch.setattr(vis_mod, "decide_next_visual_step", _fake_decide)

        res1, _, _ = rt.executor.execute_step(
            task_id="t_v89_yt1",
            step_id="s1",
            correlation_id="c1",
            tool_name="operate_screen_and_web",
            arguments={"goal": "pon una música relajante en YouTube", "start_url": "https://www.youtube.com", "speed": "turbo"},
            mode=OperatingMode.OPERATOR,
        )
        assert res1.ok and res1.output["status"] == "completed"
        assert opened_urls == [u_relax]
        assert clicked_xy == [(672, 346)]
        assert "RESULTADOS DE YOUTUBE" in notes[1]
        assert res1.output["steps_completed"] == 2  # open_url + click

        # Also verify empty start_url upgrades automatically
        opened_urls.clear()
        res2, _, _ = rt.executor.execute_step(
            task_id="t_v89_yt2",
            step_id="s1",
            correlation_id="c2",
            tool_name="operate_screen_and_web",
            arguments={
                "goal": "reproduce lo-fi en YouTube",
                "dry_run": True,
                "override_steps": [{"status": "completed", "action": "done", "thought": "OK"}],
            },
            mode=OperatingMode.OPERATOR,
        )
        assert res2.ok
        assert opened_urls == ["https://www.youtube.com/results?search_query=lo-fi"]
        assert decisions == [True]
    finally:
        rt.shutdown()


def test_decide_next_visual_step_prompt_contains_youtube_media_rules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_prompts: list[str] = []

    def _fake_post(_url: str, *, headers: Any = None, json: Any = None) -> Any:
        captured_prompts.append(json["input"][0]["content"][1]["text"])
        return SimpleNamespace(
            status_code=200,
            json=lambda: {
                "steps": [
                    {
                        "type": "model_output",
                        "content": [
                            {
                                "type": "text",
                                "text": '{"status": "continue", "action": "click", "x_norm": 400, "y_norm": 350, "element_label": "Primer video", "thought": "Abriendo video"}',
                            }
                        ],
                    }
                ]
            },
        )

    monkeypatch.setattr(vis_mod._VISION_HTTP, "post", _fake_post)
    step = decide_next_visual_step(
        b"fake",
        1920,
        1080,
        "pon una música relajante en YouTube",
        api_key="test-key",
        window_title="música relajante - YouTube - Google Chrome",
    )
    assert step["ok"] is True and step["action"] == "click"
    prompt = captured_prompts[0]
    assert "REGLAS DE VIDEO / YOUTUBE / MULTIMEDIA" in prompt
    assert "youtube.com/results" in prompt
    assert "Saltar anuncio" in prompt
    assert "hotkey='k'" in prompt
    assert "space" in prompt
    assert "0 pasos" in prompt


def test_open_url_for_operator_blank_tab_cooldown_prevents_overwrite(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if vis_mod.os.name != "nt":
        pytest.skip("Windows blank-tab cooldown test")

    combos: list[str] = []
    pasted: list[str] = []
    clock = {"now": 100.0}

    monkeypatch.setattr(vis_mod, "_LAST_OP_BLANK_TAB_REUSE_TS", 0.0)
    monkeypatch.setattr(vis_mod.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(vis_mod.time, "sleep", lambda _s: None)
    monkeypatch.setattr(vis_mod, "focus_chrome_foreground", lambda *_a, **_kw: True)
    monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: "Nueva pestaña - Google Chrome")
    monkeypatch.setattr(vis_mod, "send_vk_combo", lambda c: combos.append(c) or True)
    monkeypatch.setattr(
        vis_mod,
        "_paste_or_type_text",
        lambda txt, *, replace_text=False, prefer_paste=False: pasted.append(txt) or "clipboard_ctrl_v",
    )

    # First call on blank tab reuses it in place (Ctrl+L)
    r1 = _open_url_for_operator("https://www.youtube.com/results?search_query=lo-fi", dry_run=False)
    assert r1["reused_window"] is True
    assert r1["reused_blank_tab"] is True
    assert combos == ["ctrl+l", "enter"]

    # Second call 1.0s later while tab title is still 'Nueva pestaña' MUST open a new tab (Ctrl+T), NOT overwrite!
    combos.clear()
    clock["now"] = 101.0
    r2 = _open_url_for_operator("https://mail.google.com", dry_run=False)
    assert r2["reused_window"] is True
    assert r2["reused_blank_tab"] is False
    assert combos == ["ctrl+t", "enter"]

    # After cooldown expires (>= 4.0s), blank tab reuse is allowed again
    combos.clear()
    clock["now"] = 104.5
    r3 = _open_url_for_operator("https://github.com", dry_run=False)
    assert r3["reused_window"] is True
    assert r3["reused_blank_tab"] is True
    assert combos == ["ctrl+l", "enter"]
    assert pasted == [
        "https://www.youtube.com/results?search_query=lo-fi",
        "https://mail.google.com",
        "https://github.com",
    ]


def test_control_chrome_tabs_infers_goto_new_and_list_from_shorthand_args(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt = build_runtime(_isolated_repo(tmp_path, "v89_tabs_infer"), offline=True)
    try:
        focus_calls: list[str] = []
        combos: list[str] = []
        typed: list[str] = []
        clicks: list[tuple[int, int]] = []

        monkeypatch.setattr(vis_mod, "focus_chrome_foreground", lambda title_hint="": focus_calls.append(title_hint) or True)
        monkeypatch.setattr(vis_mod, "send_vk_combo", lambda c: combos.append(c) or True)
        monkeypatch.setattr(vis_mod, "send_unicode_text", lambda txt: typed.append(txt) or len(txt))
        monkeypatch.setattr(vis_mod, "perform_click_at", lambda x, y, **_kw: clicks.append((int(x), int(y))) or (int(x), int(y)))
        monkeypatch.setattr(vis_mod, "list_chrome_tab_strip", lambda **_kw: ["YouTube - Google Chrome", "Gmail - Google Chrome"])
        monkeypatch.setattr(vis_mod, "list_open_browser_windows", lambda: [{"raw_title": "YouTube - Google Chrome", "tab_name": "YouTube", "app": "Google Chrome"}])
        monkeypatch.setattr(vis_mod.time, "sleep", lambda _s: None)
        monkeypatch.setattr(rt.capture, "capture_screen", lambda **_kw: _fake_capture_ok("YouTube - Google Chrome"))

        # 1. Missing action + target -> infers action='goto'
        r_target, _, _ = rt.executor.execute_step(
            task_id="t_v89_tab_target",
            step_id="s1",
            correlation_id="c1",
            tool_name="control_chrome_tabs",
            arguments={
                "target": "YouTube",
                "dry_run": False,
                "grounding_override": {"found": True, "x_norm": 200, "y_norm": 25, "element_label": "YouTube"},
            },
            mode=OperatingMode.OPERATOR,
        )
        assert r_target.ok and r_target.verified
        assert r_target.output["action"] == "goto"
        assert r_target.output["tab_hint"] == "YouTube"
        assert focus_calls == ["YouTube"]
        assert clicks == [(384, 27)]

        # 2. Empty action + query -> infers action='goto'
        r_query, _, _ = rt.executor.execute_step(
            task_id="t_v89_tab_query",
            step_id="s1",
            correlation_id="c2",
            tool_name="control_chrome_tabs",
            arguments={
                "action": "",
                "query": "Gmail",
                "dry_run": True,
                "grounding_override": {"found": True, "x_norm": 350, "y_norm": 25, "element_label": "Gmail"},
            },
            mode=OperatingMode.OPERATOR,
        )
        assert r_query.ok and r_query.output["action"] == "goto"
        assert r_query.output["tab_hint"] == "Gmail"

        # 3. Missing action + url -> infers action='new'
        r_new, _, _ = rt.executor.execute_step(
            task_id="t_v89_tab_new",
            step_id="s1",
            correlation_id="c3",
            tool_name="control_chrome_tabs",
            arguments={"url": "https://www.youtube.com", "dry_run": False},
            mode=OperatingMode.OPERATOR,
        )
        assert r_new.ok and r_new.verified
        assert r_new.output["action"] == "new"
        assert r_new.output["url"] == "https://www.youtube.com"
        assert combos == ["ctrl+t", "enter"]
        assert typed == ["https://www.youtube.com"]

        # 4. Missing action and no target/query/url -> infers action='list'
        r_list, _, _ = rt.executor.execute_step(
            task_id="t_v89_tab_list",
            step_id="s1",
            correlation_id="c4",
            tool_name="control_chrome_tabs",
            arguments={"action": "", "dry_run": False},
            mode=OperatingMode.OPERATOR,
        )
        assert r_list.ok and r_list.verified
        assert r_list.output["action"] == "list"
        assert r_list.output["count"] == 2
        assert r_list.output["tabs"] == ["YouTube - Google Chrome", "Gmail - Google Chrome"]

        # 5. Shorthand tab_name & index aliases from Live Voice forwarding work seamlessly
        r_tab_name, _, _ = rt.executor.execute_step(
            task_id="t_v89_tab_name",
            step_id="s1",
            correlation_id="c5",
            tool_name="control_chrome_tabs",
            arguments={
                "tab_name": "Facebook",
                "dry_run": True,
                "grounding_override": {"found": True, "x_norm": 480, "y_norm": 25, "element_label": "Facebook"},
            },
            mode=OperatingMode.OPERATOR,
        )
        assert r_tab_name.ok and r_tab_name.output["action"] == "goto"
        assert r_tab_name.output["tab_hint"] == "Facebook"

        r_idx, _, _ = rt.executor.execute_step(
            task_id="t_v89_tab_idx",
            step_id="s1",
            correlation_id="c6",
            tool_name="control_chrome_tabs",
            arguments={"index": 3, "dry_run": True},
            mode=OperatingMode.OPERATOR,
        )
        assert r_idx.ok and r_idx.output["action"] == "index"
        assert r_idx.output["tab_index"] == 3
    finally:
        rt.shutdown()
