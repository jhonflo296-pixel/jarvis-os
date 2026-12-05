# PROGRESS — JARVIS v2.2 (Advanced Autonomous Operator)

## Registro de Fases Completadas (F0 → F11)

- [x] **F0 — Baseline, Checkpoint Git y Dependencias**:
  - Hardware real diagnosticado: `12th Gen Intel(R) Core(TM) i5-1235U`, `7.68 GB RAM`, `Intel(R) UHD Graphics`.
  - Checkpoint Git inicial creado (`1c05ca6`), `PySide6-Essentials` instalado y migración SQLite segura desde memoria previa.
- [x] **F1–F4 — Contratos, Seguridad (`R0–R3`), Router, DAG, Windows, Archivos y RAG Híbrido**:
  - `DeterministicPolicyEngine`, `PathSandbox` (anti-junction/traversal + `PromptInjectionGuard`), `DPAPISecretStore`, redacción de secretos, `ModelRouter` con circuit breaker, `MissionOrchestrator` y `SQLiteMemoryStore` + `HybridRagRetriever`.
- [x] **F5–F9 — Voz (`AdaptiveVoiceGate`), Visión Base, Supervisor, API Loopback, GUI PySide6 + Indicador Desktop (`v2.0`, commit `8fe95cf`)**:
  - `DesktopIndicatorWidget` (franja inferior interactiva) + `CompactOrbWidget` + API Loopback FastAPI (`127.0.0.1:8765`) + `31/31` pruebas baseline.
- [x] **F10 — Actualización Integral JARVIS v2.1 (Auditoría y Capacidades Completas)**:
  - **Visión continua en vivo sin falsos bloqueos**: `ScreenCaptureService` (`capture_stream_jpeg`, `list_monitors`, detector de cambios `_compute_change_ratio`), OCR local Windows (`src/jarvis/vision/ocr.py` con `Windows.Media.Ocr`), exclusión acotada únicamente a bóvedas/pantallas de credenciales en `configs/permissions.json` y verificación estricta de acceso real.
  - **Control avanzado Windows y archivos**: `src/jarvis/tools/windows_control.py` (`keyboard_mouse_action`, `manage_window`, `run_approved_shell`, `diagnose_system_errors`), `search_files` + `organize_directory` en `src/jarvis/tools/files.py`, y lista dinámica de aplicaciones permitidas en `src/jarvis/tools/windows.py`.
  - **Google Chrome + Playwright + Hub de Integraciones**: Resolución de perfiles Chrome por alias/correo fuzzy (`"chanchito"` -> `Profile 1`), navegación e interacción DOM verificada (`analyze_web_page`, `web_search`, `playwright_multi_step`) con detección de marcadores CAPTCHA sin evasión, e `IntegrationHub` (`src/jarvis/integrations/hub.py`).
  - **Permisos Persistentes y Temporales Configurables**: `PersistentPermissionManager` (`data/permissions_state.json`) con toggles por recurso, concesiones permanentes o TTL, revocación instantánea, bloqueo sobre acciones irreversibles/financieras y endpoints API `/v1/permissions*`.
  - **Módulo de Trading y Paper Trading**: `src/jarvis/tools/trading.py` (`analyze_market_ticker`, `calculate_trading_risk`, `backtest_strategy`, `PaperTradingEngine`, `place_real_trade_order` bajo `R2`) + endpoint `/v1/trading/paper`.
  - **Voz Live y Panel de Mando (8 pestañas)**: Modos de escucha (`continuous`, `wakeword`, `push_to_talk`) integrados en `VoiceSubsystem`, `LiveVoiceBridge` y UI (`Permisos y Apps`, `Trading y Simulador`, `Visión, Chrome y Conectores`).
  - **Fix crítico de fiabilidad detectado por pruebas**: `write_text_file` pasó a escritura atómica UTF-8 binaria (`write_bytes`) evitando discrepancias SHA-256 provocadas por conversión CRLF en Windows en archivos multilínea.
  - **Verificación v2.1**: `ruff check` (`0` errores) y `scripts/test.ps1` (**`41/41` pruebas aprobadas**, `71%` cobertura global, **`31` herramientas registradas**).
- [x] **F11 — Audio Live Sin Entrecortes y Motor Cuantitativo de Decisiones Financieras (v2.2)**:
  - **Estabilidad de voz en vivo (`live_session.py`, `vad.py`, `audio.py`, `main.py`)**: Sustituido el stream bloqueante por callback continuo `sd.RawOutputStream` con *jitter pre-buffer* (`7680` bytes / `160 ms`) y `flush_turn_audio()`, eliminado el bypass de eco residual (`rms >= 50`), endurecido *barge-in* sostenido (`barge_in_frames_required=2`, `2600` RMS, `tail_seconds=0.45`), configurada sensibilidad VAD baja + `SessionResumptionConfig`, desacoplada la subida de vídeo cuando JARVIS habla y movida `_enforce_single_gui_instance()` antes de `build_runtime()`.
  - **Director Cuantitativo y Estratega Financiero Integral (`tools/trading.py`, `planner.py`, `llm.py`, `orchestrator.py`, `desktop.py`, `routes.py`)**: Implementadas `evaluate_investment_decision`, `scan_market_opportunities` y `evaluate_financial_scenario` (multi-timeframe, Sharpe/Sortino, puntuación `-100..+100`, ATR SL/TP1/TP2, asignación de portafolio, VAN/TIR/Payback y deuda vs inversión), síntesis automática de resultados reales en `orchestrator.py`, botones IA en UI y rutas API `/v1/trading/decision` y `/v1/trading/scan`.
  - **Verificación v2.2**: `ruff check` (`0` errores), `scripts/test.ps1` (**`44/44` pruebas aprobadas**, `72%` cobertura global) y `--doctor` (**`34` herramientas registradas**).

## Limitaciones Declaradas y Próximos Pasos Opcionales
1. Pruebas continuas de micrófono físico y WebSocket `gemini-3.8-live` requieren ejecución en sesión interactiva activa del usuario (`LiveVoiceBridge` se audita mediante `logs/jarvis.jsonl` y pruebas de estado).
2. `place_real_trade_order` permanece bloqueado sin conector de bróker autenticado ni aprobación humana `R2`; utiliza `paper_trade_simulator` y `backtest_strategy` para simulación y análisis sin riesgo de capital real.
3. Proveedores opcionales `openai_compatible` (Ollama/LM Studio), `anthropic` y correo `email_smtp_imap` figuran inactivos en `IntegrationHub` hasta registrar servidor o secretos locales vía `DPAPISecretStore`.
