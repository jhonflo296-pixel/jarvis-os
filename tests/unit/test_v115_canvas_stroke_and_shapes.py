from __future__ import annotations

import math
import os
from types import SimpleNamespace
from typing import Any

import pytest

import jarvis.tools.windows_control as wc_mod
from jarvis.tools.windows_control import (
    MOUSEEVENTF_ABSOLUTE,
    MOUSEEVENTF_LEFTDOWN,
    MOUSEEVENTF_LEFTUP,
    MOUSEEVENTF_MOVE,
    MOUSEEVENTF_VIRTUALDESK,
    _dispatch_canvas_stroke_points,
    generate_canvas_shape_strokes,
    open_application,
    perform_canvas_stroke,
    perform_drag_drop,
    send_media_key,
    send_tutorial_playback_control,
    visual_input_cancel_scope,
)


class _EventCollector:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def publish(self, topic: str, payload: dict[str, Any]) -> None:
        self.events.append((topic, dict(payload)))


class _FakeUser32:
    """In-memory Win32 user32 double that records mouse/cursor ops without touching the real OS."""

    def __init__(
        self,
        *,
        cursor_xy: tuple[int, int] = (50, 50),
        screen_w: int = 1920,
        screen_h: int = 1080,
        fail_move_after: int | None = None,
    ) -> None:
        self.cursor_x, self.cursor_y = cursor_xy
        self.screen_w = screen_w
        self.screen_h = screen_h
        self.fail_move_after = fail_move_after
        self.set_cursor_calls: list[tuple[int, int]] = []
        self.mouse_flags: list[int] = []
        self.move_packets: list[tuple[int, int]] = []
        self.left_down_count = 0
        self.left_up_count = 0
        self.button_held = False

    def GetSystemMetrics(self, idx: int) -> int:
        if idx in (wc_mod.SM_XVIRTUALSCREEN, wc_mod.SM_YVIRTUALSCREEN):
            return 0
        if idx == wc_mod.SM_CXVIRTUALSCREEN:
            return self.screen_w
        if idx == wc_mod.SM_CYVIRTUALSCREEN:
            return self.screen_h
        return 0

    def GetCursorPos(self, pt_ref: Any) -> int:
        pt = pt_ref._obj
        pt.x = self.cursor_x
        pt.y = self.cursor_y
        return 1

    def SetCursorPos(self, x: int, y: int) -> int:
        self.cursor_x, self.cursor_y = int(x), int(y)
        self.set_cursor_calls.append((self.cursor_x, self.cursor_y))
        return 1

    def SendInput(self, count: int, ptr: Any, _cb_size: int) -> int:
        inp = ptr._obj
        mi = inp.union.mi
        flags = int(mi.dwFlags)
        self.mouse_flags.append(flags)
        if flags & MOUSEEVENTF_LEFTDOWN:
            self.left_down_count += 1
            self.button_held = True
        if flags & MOUSEEVENTF_LEFTUP:
            self.left_up_count += 1
            self.button_held = False
        if flags & MOUSEEVENTF_MOVE:
            if self.fail_move_after is not None and len(self.move_packets) >= self.fail_move_after:
                raise RuntimeError("simulated_win32_move_failure")
            self.move_packets.append((int(mi.dx), int(mi.dy)))
            self.cursor_x = int(round(int(mi.dx) * (self.screen_w - 1) / 65535))
            self.cursor_y = int(round(int(mi.dy) * (self.screen_h - 1) / 65535))
        return int(count)


def _install_fake_win32(
    monkeypatch: pytest.MonkeyPatch,
    *,
    cursor_xy: tuple[int, int] = (50, 50),
    fail_move_after: int | None = None,
) -> _FakeUser32:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    fake_user32 = _FakeUser32(cursor_xy=cursor_xy, fail_move_after=fail_move_after)
    monkeypatch.setattr(wc_mod.ctypes, "windll", SimpleNamespace(user32=fake_user32))
    return fake_user32


def _assert_all_finite_int_strokes(strokes: list[list[tuple[int, int]]]) -> None:
    assert isinstance(strokes, list)
    assert len(strokes) >= 1
    for stroke in strokes:
        assert isinstance(stroke, list)
        assert len(stroke) >= 2
        for pt in stroke:
            assert isinstance(pt, tuple) and len(pt) == 2
            x, y = pt
            assert type(x) is int and type(y) is int
            assert math.isfinite(x) and math.isfinite(y)


# ---------------------------------------------------------------------------
# 1. Deterministic Shape Geometry (`generate_canvas_shape_strokes`)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("alias", ["circle", "círculo", "CIRCULO", "oval", "óvalo", "ellipse", "elipse"])
def test_v115_shape_circle_and_ellipse_closed_48_segments(alias: str) -> None:
    strokes = generate_canvas_shape_strokes(alias, 500, 400, 160, 100)
    _assert_all_finite_int_strokes(strokes)
    assert len(strokes) == 1
    pts = strokes[0]
    assert len(pts) == 49  # 48 unique vertices + closing copy
    assert pts[0] == pts[-1]
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    if alias.lower() in ("circle", "círculo", "circulo"):
        # True circle uses min(rx, ry) = 100
        assert min(xs) == 400 and max(xs) == 600
        assert min(ys) == 300 and max(ys) == 500
    else:
        # Ellipse/oval honors distinct rx=160, ry=100
        assert min(xs) == 340 and max(xs) == 660
        assert min(ys) == 300 and max(ys) == 500


@pytest.mark.parametrize("alias", ["line", "línea"])
def test_v115_shape_line_default_and_custom_params(alias: str) -> None:
    default_strokes = generate_canvas_shape_strokes(alias, 500, 400, 120)
    _assert_all_finite_int_strokes(default_strokes)
    assert default_strokes == [[(380, 400), (620, 400)]]

    custom_strokes = generate_canvas_shape_strokes(
        alias,
        500,
        400,
        120,
        params={"x1": 100, "y1": 200, "x2": 350, "y2": 450},
    )
    assert custom_strokes == [[(100, 200), (350, 450)]]


@pytest.mark.parametrize("alias", ["arrow", "flecha"])
def test_v115_shape_arrow_shaft_and_v_head(alias: str) -> None:
    strokes = generate_canvas_shape_strokes(alias, 500, 400, 120, 80)
    _assert_all_finite_int_strokes(strokes)
    assert len(strokes) == 2
    shaft, head = strokes
    assert shaft == [(380, 400), (620, 400)]
    assert len(head) == 3
    # Crisp V arrowhead meets tip (620, 400) with symmetric wings behind the tip
    assert head[1] == (620, 400)
    assert head[0][0] < 620 and head[2][0] < 620
    assert min(head[0][1], head[2][1]) < 400 < max(head[0][1], head[2][1])
    assert head[0][1] + head[2][1] == 800


@pytest.mark.parametrize(
    "alias,expect_square",
    [
        ("rect", False),
        ("rectangle", False),
        ("rectángulo", False),
        ("square", True),
        ("cuadrado", True),
    ],
)
def test_v115_shape_rect_and_square_closed_5_point_box(alias: str, expect_square: bool) -> None:
    strokes = generate_canvas_shape_strokes(alias, 500, 400, 150, 90)
    _assert_all_finite_int_strokes(strokes)
    assert len(strokes) == 1
    pts = strokes[0]
    assert len(pts) == 5
    assert pts[0] == pts[-1]
    width = max(p[0] for p in pts) - min(p[0] for p in pts)
    height = max(p[1] for p in pts) - min(p[1] for p in pts)
    if expect_square:
        assert width == height == 180
    else:
        assert width == 300 and height == 180


@pytest.mark.parametrize("alias", ["triangle", "triángulo"])
def test_v115_shape_triangle_closed_4_points(alias: str) -> None:
    strokes = generate_canvas_shape_strokes(alias, 500, 400, 100, 120)
    _assert_all_finite_int_strokes(strokes)
    assert len(strokes) == 1
    pts = strokes[0]
    assert len(pts) == 4
    assert pts[0] == pts[-1] == (500, 280)
    assert (600, 520) in pts and (400, 520) in pts


@pytest.mark.parametrize("alias", ["star", "estrella"])
def test_v115_shape_star_closed_11_points(alias: str) -> None:
    strokes = generate_canvas_shape_strokes(alias, 500, 400, 120)
    _assert_all_finite_int_strokes(strokes)
    assert len(strokes) == 1
    pts = strokes[0]
    assert len(pts) == 11
    assert pts[0] == pts[-1]
    # Alternating outer tips (radius ~120) and inner valleys (radius ~48)
    radii = [math.hypot(x - 500, y - 400) for x, y in pts[:-1]]
    outer_radii = radii[0::2]
    inner_radii = radii[1::2]
    assert all(abs(r - 120.0) <= 2.0 for r in outer_radii)
    assert all(abs(r - 48.0) <= 2.0 for r in inner_radii)


@pytest.mark.parametrize("alias", ["heart", "corazón"])
def test_v115_shape_heart_parametric_40_segments(alias: str) -> None:
    strokes = generate_canvas_shape_strokes(alias, 500, 400, 100, 100)
    _assert_all_finite_int_strokes(strokes)
    assert len(strokes) == 1
    pts = strokes[0]
    assert len(pts) == 41  # 40 segments closed
    assert pts[0] == pts[-1]
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    assert min(xs) >= 400 and max(xs) <= 600
    assert min(ys) >= 300 and max(ys) <= 500
    # Bottom tip at index 20 (t = pi) sits at bottom center (cx, cy + ry)
    assert abs(pts[20][0] - 500) <= 1
    assert abs(pts[20][1] - 500) <= 1


@pytest.mark.parametrize("alias", ["arc", "arco"])
def test_v115_shape_arc_angle_range(alias: str) -> None:
    strokes = generate_canvas_shape_strokes(
        alias,
        500,
        400,
        100,
        100,
        params={"start_deg": 0, "end_deg": 90},
    )
    _assert_all_finite_int_strokes(strokes)
    assert len(strokes) == 1
    pts = strokes[0]
    assert pts[0] == (600, 400)
    assert pts[-1] == (500, 500)
    assert pts[0] != pts[-1]


@pytest.mark.parametrize("alias", ["clock", "reloj", "Reloj Analógico"])
def test_v115_shape_clock_default_10_10_complete_geometry(alias: str) -> None:
    cx, cy, rx, ry = 600, 450, 240, 200
    r = min(rx, ry)  # 200
    strokes = generate_canvas_shape_strokes(alias, cx, cy, rx, ry)
    _assert_all_finite_int_strokes(strokes)

    # 1 bezel + 12 ticks + 1 hub + 1 hour hand + 1 minute hand = 16 strokes
    assert len(strokes) == 16

    # Stroke 1: circular clock face (r = min(rx, ry), 48 vertices closed)
    bezel = strokes[0]
    assert len(bezel) == 49
    assert bezel[0] == bezel[-1]
    assert all(abs(math.hypot(x - cx, y - cy) - r) <= 1.5 for x, y in bezel)

    # Strokes 2..13: 12 radial hour tick marks (longer at 12, 3, 6, 9)
    ticks = strokes[1:13]
    assert len(ticks) == 12
    cardinal_lengths: list[float] = []
    standard_lengths: list[float] = []
    for hour_idx, tick in enumerate(ticks):
        assert len(tick) == 2
        p_out, p_in = tick
        dist_out = math.hypot(p_out[0] - cx, p_out[1] - cy)
        dist_in = math.hypot(p_in[0] - cx, p_in[1] - cy)
        assert dist_in < dist_out < r
        seg_len = math.hypot(p_out[0] - p_in[0], p_out[1] - p_in[1])
        if hour_idx in (0, 3, 6, 9):
            cardinal_lengths.append(seg_len)
        else:
            standard_lengths.append(seg_len)
    assert min(cardinal_lengths) > max(standard_lengths) + 8.0

    # Stroke 14: center hub circle (r_hub = max(4, int(r * 0.05)) = 10)
    hub = strokes[13]
    assert hub[0] == hub[-1]
    expected_r_hub = max(4, int(r * 0.05))
    assert all(abs(math.hypot(x - cx, y - cy) - expected_r_hub) <= 1.5 for x, y in hub)

    # Stroke 15: hour hand at 10:10 -> angle = -pi/2 + 2*pi*(10 + 10/60)/12
    hour_hand = strokes[14]
    assert len(hour_hand) == 2
    assert hour_hand[0] == (cx, cy)
    hx, hy = hour_hand[1]
    expected_hour_angle = -math.pi / 2.0 + (2.0 * math.pi * (10.0 + 10.0 / 60.0)) / 12.0
    assert abs(math.hypot(hx - cx, hy - cy) - 0.52 * r) <= 1.5
    actual_hour_angle = math.atan2(hy - cy, hx - cx)
    hour_diff = abs((actual_hour_angle - expected_hour_angle + math.pi) % (2.0 * math.pi) - math.pi)
    assert hour_diff < 0.03
    assert hx < cx and hy < cy  # upper-left quadrant (~10 o'clock)

    # Stroke 16: minute hand at :10 -> angle = -pi/2 + 2*pi*(10/60) = -pi/6
    min_hand = strokes[15]
    assert len(min_hand) == 2
    assert min_hand[0] == (cx, cy)
    mx, my = min_hand[1]
    expected_min_angle = -math.pi / 2.0 + (2.0 * math.pi * 10.0) / 60.0
    assert abs(math.hypot(mx - cx, my - cy) - 0.76 * r) <= 1.5
    actual_min_angle = math.atan2(my - cy, mx - cx)
    min_diff = abs((actual_min_angle - expected_min_angle + math.pi) % (2.0 * math.pi) - math.pi)
    assert min_diff < 0.03
    assert mx > cx and my < cy  # upper-right quadrant (2 o'clock / 10 min)


@pytest.mark.parametrize(
    "params",
    [
        {"hour": 3, "minute": 0},
        {"hour": 3},
        {"time": "3:00"},
        {"time_hint": "a las 15:00"},
    ],
)
def test_v115_shape_clock_3_00_exact_orthogonal_hands(params: dict[str, Any]) -> None:
    cx, cy, r = 500, 400, 200
    strokes = generate_canvas_shape_strokes("clock", cx, cy, r, params=params)
    assert len(strokes) == 16

    # Hour hand points straight right (3 o'clock): (cx + 0.52*r, cy)
    hour_tip = strokes[14][1]
    assert abs(hour_tip[0] - (cx + int(round(0.52 * r)))) <= 1
    assert abs(hour_tip[1] - cy) <= 1

    # Minute hand points straight up (12 o'clock): (cx, cy - 0.76*r)
    min_tip = strokes[15][1]
    assert abs(min_tip[0] - cx) <= 1
    assert abs(min_tip[1] - (cy - int(round(0.76 * r)))) <= 1


def test_v115_shape_clock_optional_seconds_hand_and_swiss_style() -> None:
    cx, cy, r = 500, 400, 200
    with_sec = generate_canvas_shape_strokes(
        "reloj",
        cx,
        cy,
        r,
        params={"hour": 10, "minute": 10, "seconds": 45},
    )
    assert len(with_sec) == 17
    sec_hand = with_sec[16]
    assert sec_hand[0] == (cx, cy)
    # 45 seconds points straight left (9 o'clock), length ~0.84*r
    assert abs(sec_hand[1][0] - (cx - int(round(0.84 * r)))) <= 1
    assert abs(sec_hand[1][1] - cy) <= 1

    swiss = generate_canvas_shape_strokes("clock", cx, cy, r, params={"style": "swiss"})
    assert len(swiss) == 17
    assert abs(math.hypot(swiss[16][1][0] - cx, swiss[16][1][1] - cy) - 0.84 * r) <= 1.5


@pytest.mark.parametrize("alias", ["house", "casa"])
def test_v115_shape_house_body_roof_door_window(alias: str) -> None:
    strokes = generate_canvas_shape_strokes(alias, 500, 400, 120, 120)
    _assert_all_finite_int_strokes(strokes)
    assert len(strokes) == 4
    body, roof, door, window = strokes
    assert len(body) == 5 and body[0] == body[-1]
    assert len(roof) == 4 and roof[0] == roof[-1]
    assert len(door) == 5 and door[0] == door[-1]
    assert len(window) == 5 and window[0] == window[-1]
    # Roof apex is above the body, door and window do not overlap horizontally
    assert min(p[1] for p in roof) < min(p[1] for p in body)
    assert max(p[0] for p in door) < min(p[0] for p in window)


@pytest.mark.parametrize("alias", ["sun", "sol"])
def test_v115_shape_sun_circle_and_8_rays(alias: str) -> None:
    strokes = generate_canvas_shape_strokes(alias, 500, 400, 120)
    _assert_all_finite_int_strokes(strokes)
    assert len(strokes) == 9
    core = strokes[0]
    assert len(core) == 49 and core[0] == core[-1]
    rays = strokes[1:]
    assert len(rays) == 8
    for ray in rays:
        assert len(ray) == 2
        d_in = math.hypot(ray[0][0] - 500, ray[0][1] - 400)
        d_out = math.hypot(ray[1][0] - 500, ray[1][1] - 400)
        assert d_out > d_in > 50


@pytest.mark.parametrize("alias", ["smiley", "carita", "cara feliz"])
def test_v115_shape_smiley_face_eyes_and_smile_arc(alias: str) -> None:
    strokes = generate_canvas_shape_strokes(alias, 500, 400, 120)
    _assert_all_finite_int_strokes(strokes)
    assert len(strokes) == 4
    face, left_eye, right_eye, smile = strokes
    assert face[0] == face[-1]
    assert left_eye[0] == left_eye[-1]
    assert right_eye[0] == right_eye[-1]
    # Left eye left of center, right eye right of center, both in upper half
    assert max(p[0] for p in left_eye) < 500 < min(p[0] for p in right_eye)
    assert max(p[1] for p in left_eye) < 400 and max(p[1] for p in right_eye) < 400
    # Smile arc lies in lower half and is open
    assert smile[0] != smile[-1]
    assert all(p[1] > 400 for p in smile)


def test_v115_shape_determinism_and_invalid_inputs() -> None:
    s1 = generate_canvas_shape_strokes("reloj", 500, 400, 150, params={"hour": 10, "minute": 10})
    s2 = generate_canvas_shape_strokes("reloj", 500, 400, 150, params={"hour": 10, "minute": 10})
    assert s1 == s2
    assert generate_canvas_shape_strokes("nonexistent_shape_xyz", 500, 400, 100) == []
    assert generate_canvas_shape_strokes("", 500, 400, 100) == []
    assert generate_canvas_shape_strokes("circle", float("nan"), 400, 100) == []  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 2. Safe Bounded `perform_canvas_stroke` & Win32 Seam Tests (0 real OS calls)
# ---------------------------------------------------------------------------


def test_v115_perform_canvas_stroke_bounds_clamping_and_out_of_bounds_rejection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    dispatched_batches: list[list[tuple[int, int]]] = []

    def _fake_dispatch(points_px: list[tuple[int, int]], **_kw: Any) -> dict[str, Any]:
        dispatched_batches.append(list(points_px))
        return {
            "ok": True,
            "points_drawn": len(points_px),
            "cancelled": False,
            "released": True,
            "end_xy": list(points_px[-1]),
        }

    monkeypatch.setattr(wc_mod, "_dispatch_canvas_stroke_points", _fake_dispatch)

    # Partial overhang -> clamps strictly into [100, 300] x [150, 350]
    res = perform_canvas_stroke(
        [[50, 120], [200, 250], [450, 500]],
        window_bounds=(100, 150, 300, 350),
    )
    assert res["ok"] is True
    assert res["points_drawn"] == 3
    assert res["total_points"] == 3
    assert res["cancelled"] is False
    assert res["released"] is True
    assert res["dry_run"] is False
    assert res["start_xy"] == [100, 150]
    assert res["end_xy"] == [300, 350]
    assert dispatched_batches == [[(100, 150), (200, 250), (300, 350)]]

    # ALL points outside bounds -> rejected cleanly without calling dispatch
    dispatched_batches.clear()
    out_res = perform_canvas_stroke(
        [(10, 10), (50, 50), (80, 90)],
        window_bounds=(100, 150, 300, 350),
    )
    assert out_res["ok"] is False
    assert out_res["error"] == "stroke_out_of_canvas_bounds"
    assert out_res["points_drawn"] == 0
    assert out_res["released"] is True
    assert dispatched_batches == []

    # Invalid bounds (right <= left or bottom <= top) -> rejected cleanly
    for bad_bounds in [(300, 150, 300, 350), (320, 150, 300, 350), (100, 350, 300, 350), (100, 400, 300, 350)]:
        bad_res = perform_canvas_stroke([(200, 250), (220, 260)], window_bounds=bad_bounds)
        assert bad_res["ok"] is False
        assert bad_res["error"] == "stroke_out_of_canvas_bounds"
        assert bad_res["points_drawn"] == 0
        assert bad_res["released"] is True
    assert dispatched_batches == []


def test_v115_perform_canvas_stroke_invalid_points_and_dry_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    called = False

    def _never_called(*_a: Any, **_kw: Any) -> dict[str, Any]:
        nonlocal called
        called = True
        return {"ok": True}

    monkeypatch.setattr(wc_mod, "_dispatch_canvas_stroke_points", _never_called)
    monkeypatch.setattr(wc_mod, "get_foreground_hwnd", lambda: 999)

    for bad_pts in [[], [(float("nan"), 100), (200, 200)], [(float("inf"), 100)], [(100,)], "bad"]:
        res = perform_canvas_stroke(bad_pts)  # type: ignore[arg-type]
        assert res["ok"] is False
        assert res["points_drawn"] == 0
        assert res["released"] is True

    # dry_run skips expected_hwnd check and NEVER dispatches real input
    dry = perform_canvas_stroke(
        [(120, 200), (250, 200), (250, 320)],
        window_bounds=(100, 150, 400, 400),
        expected_hwnd=12345,  # differs from foreground 999, allowed in dry_run
        dry_run=True,
    )
    assert dry == {
        "ok": True,
        "points_drawn": 3,
        "total_points": 3,
        "cancelled": False,
        "released": True,
        "start_xy": [120, 200],
        "end_xy": [250, 320],
        "dry_run": True,
    }
    assert called is False


def test_v115_offscreen_real_win32_safety_blocks_unpatched_dispatch() -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    res = _dispatch_canvas_stroke_points([(200, 200), (300, 200)], step_delay_s=0.0)
    assert res["ok"] is False
    assert res["error"] == "offscreen_real_win32_blocked"
    assert res["points_drawn"] == 0
    assert res["released"] is True


def test_v115_real_dispatch_interpolation_dot_tap_and_throttled_cursor_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_u32 = _install_fake_win32(monkeypatch, cursor_xy=(100, 100))
    monkeypatch.setattr(wc_mod, "get_foreground_hwnd", lambda: 777)
    bus = _EventCollector()

    # 1. Long 240px straight segment -> interpolates smoothly with multiple MOVE packets between DOWN and UP
    res = perform_canvas_stroke(
        [(200, 300), (440, 300)],
        window_bounds=(150, 200, 800, 600),
        expected_hwnd=777,
        event_bus=bus,
        label="Trazando línea",
        step_delay_s=0.0,
    )
    assert res["ok"] is True
    assert res["points_drawn"] == 2
    assert res["total_points"] == 2
    assert res["cancelled"] is False
    assert res["released"] is True
    assert fake_u32.left_down_count == 1
    assert fake_u32.left_up_count == 1
    assert fake_u32.button_held is False
    assert len(fake_u32.move_packets) >= 20  # 240px / 8px = 30 interpolated substeps
    assert fake_u32.mouse_flags[0] == MOUSEEVENTF_LEFTDOWN
    assert fake_u32.mouse_flags[-1] == MOUSEEVENTF_LEFTUP
    assert all(
        flag == (MOUSEEVENTF_MOVE | MOUSEEVENTF_VIRTUALDESK | MOUSEEVENTF_ABSOLUTE)
        for flag in fake_u32.mouse_flags[1:-1]
    )

    states = [payload["state"] for topic, payload in bus.events if topic == "agent.cursor"]
    assert states[0] == "click"
    assert "move" in states
    assert states[-1] == "idle"

    # 2. Throttling on 49-point circle: fewer cursor move events than total vertices
    bus.events.clear()
    circle = generate_canvas_shape_strokes("circle", 400, 400, 80)[0]
    res_circle = perform_canvas_stroke(
        circle,
        window_bounds=(150, 200, 800, 600),
        expected_hwnd=777,
        event_bus=bus,
        step_delay_s=0.0,
    )
    assert res_circle["ok"] is True
    assert res_circle["points_drawn"] == len(circle)
    assert res_circle["released"] is True
    circle_states = [p["state"] for t, p in bus.events if t == "agent.cursor"]
    move_count = sum(1 for s in circle_states if s == "move")
    assert circle_states[0] == "click"
    assert circle_states[-1] == "idle"
    assert 2 <= move_count < len(circle)

    # 3. Single-point dot tap
    down_before = fake_u32.left_down_count
    up_before = fake_u32.left_up_count
    dot_res = perform_canvas_stroke([(300, 300)], window_bounds=(150, 200, 800, 600), step_delay_s=0.0)
    assert dot_res["ok"] is True
    assert dot_res["points_drawn"] == 1
    assert dot_res["total_points"] == 1
    assert dot_res["released"] is True
    assert fake_u32.left_down_count == down_before + 1
    assert fake_u32.left_up_count == up_before + 1
    assert fake_u32.button_held is False


def test_v115_cancel_mid_stroke_guarantees_mouse_release(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_u32 = _install_fake_win32(monkeypatch, cursor_xy=(200, 200))
    bus = _EventCollector()
    pts = [(200 + i * 20, 300) for i in range(10)]

    # Cancel after 2 vertices have been dispatched (when move_packets reaches 6)
    def _cancel_mid() -> bool:
        return len(fake_u32.move_packets) >= 6

    res = perform_canvas_stroke(
        pts,
        window_bounds=(100, 100, 900, 700),
        event_bus=bus,
        step_delay_s=0.0,
        cancel_check=_cancel_mid,
    )
    assert res["ok"] is False
    assert res["cancelled"] is True
    assert res["released"] is True
    assert 1 <= res["points_drawn"] < len(pts)
    assert fake_u32.left_down_count == 1
    assert fake_u32.left_up_count == 1
    assert fake_u32.button_held is False
    assert bus.events[-1][1]["state"] == "idle"

    # Also verify visual_input_cancel_scope aborts mid-stroke with guaranteed LEFTUP
    fake_u32_2 = _install_fake_win32(monkeypatch, cursor_xy=(200, 200))
    with visual_input_cancel_scope(lambda: len(fake_u32_2.move_packets) >= 4):
        res2 = perform_canvas_stroke(pts, step_delay_s=0.0)
    assert res2["ok"] is False
    assert res2["cancelled"] is True
    assert res2["released"] is True
    assert fake_u32_2.left_down_count == 1
    assert fake_u32_2.left_up_count == 1
    assert fake_u32_2.button_held is False


def test_v115_focus_loss_pre_and_mid_stroke_guarantees_mouse_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Pre-stroke focus loss: NEVER sends LEFTDOWN
    fake_pre = _install_fake_win32(monkeypatch)
    monkeypatch.setattr(wc_mod, "get_foreground_hwnd", lambda: 9999)
    res_pre = perform_canvas_stroke(
        [(200, 200), (300, 200)],
        expected_hwnd=4242,
        step_delay_s=0.0,
    )
    assert res_pre["ok"] is False
    assert res_pre["error"] == "focus_lost"
    assert res_pre["points_drawn"] == 0
    assert res_pre["released"] is True
    assert fake_pre.left_down_count == 0
    assert fake_pre.left_up_count == 0

    # Mid-stroke focus loss: sends LEFTUP inside finally so mouse is never stuck down
    fake_mid = _install_fake_win32(monkeypatch)
    monkeypatch.setattr(
        wc_mod,
        "get_foreground_hwnd",
        lambda: 4242 if len(fake_mid.move_packets) < 5 else 8888,
    )
    pts = [(200 + i * 25, 300) for i in range(8)]
    res_mid = perform_canvas_stroke(pts, expected_hwnd=4242, step_delay_s=0.0)
    assert res_mid["ok"] is False
    assert res_mid["error"] == "focus_lost"
    assert res_mid["released"] is True
    assert 1 <= res_mid["points_drawn"] < len(pts)
    assert fake_mid.left_down_count == 1
    assert fake_mid.left_up_count == 1
    assert fake_mid.button_held is False


def test_v115_point_guard_and_win32_exception_always_release_mouse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Pre-stroke point_guard rejection NEVER sends LEFTDOWN
    fake_pre_guard = _install_fake_win32(monkeypatch)
    res_pre_guard = perform_canvas_stroke(
        [(200, 300), (260, 300)],
        point_guard=lambda _x, _y: False,
        step_delay_s=0.0,
    )
    assert res_pre_guard["ok"] is False
    assert res_pre_guard["error"] == "point_guard_rejected"
    assert res_pre_guard["points_drawn"] == 0
    assert res_pre_guard["released"] is True
    assert fake_pre_guard.left_down_count == 0
    assert fake_pre_guard.left_up_count == 0

    # Mid-stroke point_guard rejection releases left button
    fake_guard = _install_fake_win32(monkeypatch)
    pts = [(200, 300), (240, 300), (350, 300), (400, 300)]
    res_guard = perform_canvas_stroke(
        pts,
        point_guard=lambda x, _y: x < 300,
        step_delay_s=0.0,
    )
    assert res_guard["ok"] is False
    assert res_guard["error"] == "point_guard_rejected"
    assert res_guard["released"] is True
    assert res_guard["points_drawn"] == 2
    assert fake_guard.left_down_count == 1
    assert fake_guard.left_up_count == 1
    assert fake_guard.button_held is False

    # Exception raised inside SendInput mid-stroke STILL releases left button via finally
    fake_exc = _install_fake_win32(monkeypatch, fail_move_after=3)
    res_exc = perform_canvas_stroke(
        [(200, 300), (400, 300)],
        step_delay_s=0.0,
    )
    assert res_exc["ok"] is False
    assert "RuntimeError" in str(res_exc.get("error", ""))
    assert res_exc["released"] is True
    assert fake_exc.left_down_count == 1
    assert fake_exc.left_up_count == 1
    assert fake_exc.button_held is False


def test_v115_dispatch_seam_bool_and_int_return_normalization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    monkeypatch.setattr(wc_mod, "_dispatch_canvas_stroke_points", lambda _pts, **_kw: True)
    res_bool = perform_canvas_stroke([(100, 100), (200, 200)])
    assert res_bool["ok"] is True
    assert res_bool["points_drawn"] == 2
    assert res_bool["released"] is True

    monkeypatch.setattr(wc_mod, "_dispatch_canvas_stroke_points", lambda _pts, **_kw: 1)
    res_int = perform_canvas_stroke([(100, 100), (200, 200), (300, 300)])
    assert res_int["ok"] is False
    assert res_int["points_drawn"] == 1
    assert res_int["total_points"] == 3
    assert res_int["released"] is True


def test_v115_existing_windows_control_primitives_preserved() -> None:
    assert callable(perform_drag_drop)
    assert callable(send_media_key)
    assert callable(send_tutorial_playback_control)
    assert callable(open_application)
    media = send_media_key("play_pause", dry_run=True)
    assert media["ok"] is True and media["dry_run"] is True
    tut = send_tutorial_playback_control("speed_up", dry_run=True)
    assert tut["ok"] is True and tut["dry_run"] is True
