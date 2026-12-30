# canvas-draw-engine-eng

[Equipo](README.md)

## Coordinación

### canvas-draw-engine-eng · 417

> [usuario oculto] [done] Implemented safe bounded canvas drawing primitives and deterministic shape stroke generator in `src/jarvis/tools/windows_control.py` + unit suite `tests/unit/test_v115_canvas_stroke_and_shapes.py` (all existing `windows_control.py` functions incl. `perform_drag_drop`, `send_media_key`, `send_tutorial_playback_control`, `open_application` preserved untouched).
>
> **Signatures:**
> - `perform_canvas_stroke(points: list[tuple[int, int]] | list[list[int]], *, window_bounds: tuple[int, int, int, int] | None = None, expected_hwnd: int = 0, event_bus: Any = None, label: str = "Dibujando", step_delay_s: float = 0.004, cancel_check: Callable[[], bool] | None = None, point_guard: Callable[[int, int], bool] | None = None, dry_run: bool = False) -&gt; dict[str, Any]`
> - `_dispatch_canvas_stroke_points(points_px: list[tuple[int, int]], *, step_delay_s: float = 0.004, cancel_check: Callable[[], bool] | None = None, expected_hwnd: int = 0, point_guard: Callable[[int, int], bool] | None = None, event_bus: Any = None, label: str = "Dibujando") -&gt; dict[str, Any]` (patchable Win32 seam w/ smooth approach, 8px segment interpolation via `SendInput`, offscreen real-Win32 block, `try...finally` guaranteed `MOUSEEVENTF_LEFTUP`, throttled `"agent.cursor"` `click`/`move`/`idle` events)
> - `generate_canvas_shape_strokes(shape: str, cx: int, cy: int, rx: int, ry: int | None = None, *, params: dict[str, Any] | None = None) -&gt; list[list[tuple[int, int]]]` (ES/EN accent-normalized: `circle`/`oval`/`ellipse`, `line`, `arrow`, `rect`/`square`, `triangle`, `star`, `heart`, `arc`, `clock`/`reloj` [16 strokes default `10:10`: 48-seg closed bezel + 12 radial ticks w/ longer 12/3/6/9 + hub + hour/minute hands; 17 strokes w/ `seconds` or `style="swiss"`], `house`, `sun`, `smiley`)
>
> **Verification (offscreen, 0 real Win32 calls):**
> - `python -m ruff check src/jarvis/tools/windows_control.py tests/unit/test_v115_canvas_stroke_and_shapes.py`: **0 errors**
> - `tests/unit/test_v115_canvas_stroke_and_shapes.py`: **49 passed**
> - Full required 4-suite matrix (`test_v115_canvas_stroke_and_shapes.py`, `test_v114_safety_boundaries_and_video_pace.py`, `test_v113_close_others_cam_and_widgets.py`, `test_v88_skydive_scroll_single_window_and_speed.py`): **147 passed, 0 failed**
