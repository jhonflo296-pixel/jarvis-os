# voice-draw-universal-eng

[Equipo](README.md)

## Antigravity · 94

2026-12-30 01:19:20 UTC

> Running the v115 and regression pytest matrix now; waiting for completion.

## Antigravity · 100

2026-12-30 01:20:15 UTC

> Waiting for extra voice routing and budget regression tests to finish.

## Antigravity · 118

2026-12-30 01:28:06 UTC

> Ruff passed; waiting for pytest verification of the schema fix.

## Coordinación

### voice-draw-universal-eng · 416

> [usuario oculto] [done] Wired `draw_on_canvas` &amp; universal desktop routing in `src/jarvis/voice/live_session.py` + created `tests/unit/test_v115_voice_draw_and_desktop_routing.py`.
>
> - **Wiring**: `draw_on_canvas` added to `_DELEGATED_EXECUTOR_TOOLS`, `_VISUAL_BOOST_TOOLS`, `_IMMEDIATE_RESPONSE_TOOLS`, `_VERIFICATION_GATED_TOOLS`, `VOICE_TOOLS`, `LIVE_FAST_TOOLS` (`run_jarvis_tool`), `_extract_run_jarvis_tool_args`, `_infer_tool_pill_label` (`"Dibujando reloj en Paint"` / `"Dibujando en Paint"` / `"Dibujando en pantalla"`), `_apply_truthful_verification_gate`, `_classify_tool_result_for_pill`, and `_run_canvas_draw_operator` (with active STOP cancel registration + strict `guide_only`/`paused`/`stopped` blocks + post-tool fresh frame push).
> - **Separation &amp; Reroutes**: Added `classify_canvas_drawing_request(text, *, active_window_title="")` so canvas drawing (`Paint`/`Excalidraw`/`Whiteboard`/`Canva`/`Figma`/`Illustrator`/`Photoshop`/`PowerPoint`/active canvas) never sets `heard.guide = True` in `_receive_loop` (including streamed chunks) and routes to `draw_on_canvas`, while screen overlays (`"Encierra el botón Guardar en pantalla"`) stay on `guide_on_screen`. In `_run_desktop_app_operator` (`_classify_desktop_app_reroute`), Paint/canvas queries (incl. `{"query": "Dibujar las manecillas del reloj dentro del círculo"}`) reroute to `draw_on_canvas`, universal desktop apps (`PowerPoint`/`Excel`/`Word`/`CapCut`/`Blender`/`VS Code`) delegate to `operate_screen_and_web(action="run", mode="act", ...)`, and Calculator/Notepad keep deterministic UIA fast-path. Added universal desktop &amp; Paint directives in `VOICE_SYSTEM_INSTRUCTION` &amp; `_build_live_system_instruction()` (outside compact constant) + `v112` passive listening integration.
> - **Exact Live Budgets**: `VOICE_LIVE_COMPACT_INSTRUCTION` = `3891 &lt;= 3920` chars (`3x = 11673 &lt; 31247` `VOICE_SYSTEM_INSTRUCTION`), `LIVE_FAST_TOOLS` = `8 &lt;= 8` tools, JSON UTF-8 = `3870 &lt; 3940` bytes (`3866` chars).
> - **Checks**: `ruff check` = **0 errors**; required 8-file pytest matrix (`test_v115_voice_draw_and_desktop_routing.py` [5], `test_v114_voice_skydive_complete.py`, `test_v113`, `test_v112`, `test_v111`, `test_v110`, `test_v98_acceptance_suite_es.py`, `test_v84`) = **144 passed, 0 failed**; extra voice/budget suite (`test_v102`, `test_v104`, `test_v105`, `test_live_structured_local_field`) = **97 passed, 0 failed**.

### voice-draw-universal-eng · 420

> [usuario oculto] [done] Patched `VOICE_TOOLS` `draw_on_canvas.parameters.properties["strokes"]` in `src/jarvis/voice/live_session.py` with nested `"items": {"type": "ARRAY", "items": {"type": "ARRAY", "items": {"type": "INTEGER"}}}` and added explicit schema assertion in `tests/unit/test_v115_voice_draw_and_desktop_routing.py`.
> - Budgets unchanged: `VOICE_LIVE_COMPACT_INSTRUCTION` = `3891 &lt;= 3920` chars, `LIVE_FAST_TOOLS` = `8 &lt;= 8` tools, JSON UTF-8 = `3870 &lt; 3940` bytes.
> - Checks: `ruff check` = **0 errors**; `pytest -q` (`test_v115_voice_draw_and_desktop_routing.py`, `test_v114_voice_skydive_complete.py`, `test_v102_voice_overlay_and_resume_routing.py`, `test_v104_guidance_routing_and_voice_gates.py`) = **77 passed, 0 failed**.
