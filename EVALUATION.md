# EVALUATION.md — Resultados, Verificación y Trazabilidad (JARVIS v2.1)

## 1. Resumen Verificado de Evaluación v2.1
- **Linter (`python -m ruff check src tests main.py scripts/benchmark.py`)**: **`0` errores** (`All checks passed!`).
- **Suite completa (`scripts/test.ps1`)**: **`41 / 41` pruebas aprobadas (`100%`)** en **`67.12 s`** (`pytest --cov=src/jarvis --cov-report=term-missing -v`).
- **Cobertura global verificada (`src/jarvis`)**: **`71%`** (`4615` sentencias, `1326` no cubiertas en pruebas unitarias/integración; módulos críticos: `security/policy.py` **`99%`**, `core/contracts.py` **`99%`**, `security/sandbox.py` **`97%`**, `api/routes.py` **`96%`**, `integrations/hub.py` **`96%`**, `tools/files.py` **`93%`**, `tools/coding.py` **`96%`**, `tools/registry.py` **`100%`**).
- **Autodiagnóstico (`scripts/doctor.ps1`)**: **`31` herramientas registradas**, `sqlite_schema: 1`, proveedores activos `gemini` (`available: true`), `opencode` (`available: true`), `local_offline` (`available: true`); `voice.audio_hardware_available: true`, `stt_installed: true`, `tts_installed: true`.
- **Hardware medido en `--doctor`**: `12th Gen Intel(R) Core(TM) i5-1235U` (`10` núcleos físicos / `12` hilos), `7.68 GB` RAM total, disco `C:` `475.85 GB` (`66.46 GB` libres), GPU integrada `Intel(R) UHD Graphics` (`cuda_vram_available: false`), batería `92%` conectada.
- **Integridad de escritura descubierta y corregida durante pruebas v2.1**: Se detectó fallo real de verificación `atomic_sha256_readback` en `write_text_file` al escribir texto multilínea en Windows por conversión automática de `\n` a `\r\n` en `Path.write_text()`; corregido con escritura atómica por bytes UTF-8 exactos (`write_bytes`) en `src/jarvis/tools/files.py`.

## 2. Benchmark de Referencia Previo (Baseline v2.0, `2026-12-04T21:37:09`, `scripts/benchmark.py`)
*(Medido sobre la misma máquina antes de añadir los conectores v2.1; no re-ejecutado en la sesión v2.1):*
- **Arranque completo de `JarvisRuntime` offline**: `21.93 ms` | **RAM (`RSS`)**: `88.27 MB`.
- **Misión vertical local end-to-end (`get_hardware_telemetry`, N=5)**: `p50` `3472.13 ms` | `p95` `3731.26 ms`.
- **RAG Híbrido Local (`FTS5 + NumPy 384d`)**: `recall@3 = 1.0` (`5/5`), latencia `0.32–1.05 ms`.
- **Sonda nube `GeminiProvider` (`gemini-3.1-flash-lite`)**: `ok: true` (`2543.95 ms`).

## 3. Matriz de Verificación v2.1 (Criterios A–O, Escenarios S1–S12 y Nuevos Requisitos)

| Capacidad / Escenario | Módulo(s) Principal(es) | Prueba Verificadora Real | Estado | Evidencia Verificada |
| :--- | :--- | :--- | :--- | :--- |
| **1. Permisos persistentes, TTL, recursos y R2/R3** | `persistent_permissions.py`, `policy.py`, `api/routes.py` | `test_persistent_permissions_resources_ttl_and_irreversible_guards` | **Aprobado** | Concesiones permanentes/TTL, revocación instantánea, bloqueo de permisos ciegos en `place_real_trade_order`/`delete_file`, comandos destructivos escalados a `R3`. |
| **2. Visión segura, cambio y puerta de privacidad** | `vision/capture.py`, `vision/ocr.py`, `vision/analysis.py` | `test_vision_change_detection_privacy_boundary_and_tool_gate` | **Aprobado** | Permite pestañas Chrome normales (no bloquea genéricamente `"password"`), bloquea `KeePass`/`1Password`, detecta cambios PIL (`0.0` vs `>0.1`), nunca afirma ver si `screen_enabled=False`. |
| **3. Control Windows, archivos, shell y Event Log** | `tools/windows_control.py`, `tools/files.py`, `tools/windows.py` | `test_advanced_files_organize_windows_diag_and_dynamic_app_permission` | **Aprobado** | `search_files`, `organize_directory` (`Documentos`/`Codigo`/`Imagenes`/`Datos`), `manage_window("list")`, `diagnose_system_errors`, `run_approved_shell` (`exit_code=0`) y apps permitidas dinámicamente. |
| **4. Chrome perfiles + Playwright DOM + CAPTCHA** | `tools/browser.py` | `test_chrome_profile_resolution_aliases_and_fuzzy_email`, `test_playwright_chrome_dom_analysis_steps_and_captcha_detection` | **Aprobado** | Resuelve alias `"chanchito"` y correos fuzzy; Playwright Chrome real parsea DOM, rellena/pulsa controles multipaso, envuelve en `<untrusted_data>` y detecta marcadores CAPTCHA sin evadirlos. |
| **5. Trading, Backtest, Paper Trading y límite real** | `tools/trading.py` | `test_trading_technical_indicators_uptrend_and_all_fields`, `test_trading_position_risk_and_warnings`, `test_trading_backtest_paper_portfolio_and_real_order_guard` | **Aprobado** | Indicadores EMA/RSI/MACD/Bollinger/ATR, riesgo R:R, backtesting determinista, cartera persistente Paper `$10,000` -> PnL real, bloqueo R2 de `place_real_trade_order`. |
| **6. Panel Central PySide6 (8 pestañas) + API Loopback** | `ui/desktop.py`, `ui/indicator.py`, `api/routes.py` | `test_ui_v21_tabs_permissions_voice_mode_and_api_routes`, `test_api_requires_token_validates_origin_and_covers_all_endpoints` | **Aprobado** | `8` pestañas instanciadas en offscreen, cambio de modo `wakeword`, alta dinámica de apps, endpoints `/v1/permissions*`, `/v1/trading/paper`, `/v1/integrations`. |
| **7. Misiones E2E Sección 13 y STOP inmediato** | `providers/llm.py`, `orchestrator.py` | `test_section13_master_acceptance_missions`, `test_e2e_scenarios_s2_s3_s6_s7_s8_s10_s12_and_redaction` | **Aprobado** | Inspección de pantalla respeta bloqueo, búsqueda RAG + informe verificado SHA-256, organización de archivos en sandbox y cancelación inmediata `STOP`. |

## 4. Limitaciones Técnicas Honestamente Declaradas
1. **Sesión Live Audio / WebSocket (`src/jarvis/voice/live_session.py`, cobertura unitaria `0%`)**: Requiere micrófono/altavoz físicos y socket en vivo contra `gemini-3.8-live` en sesión de escritorio del usuario; no se simula en pruebas offline automatizadas para evitar resultados ficticios.
2. **Operaciones Financieras con Dinero Real**: No hay credenciales de bróker ni exchange autenticado en el equipo; `place_real_trade_order` exige confirmación humana `R2`, capital máximo y `stop_loss`, e informa explícitamente la ausencia de conector real sin simular dinero real.
3. **Proveedores opcionales offline**: `openai_compatible` (Ollama/LM Studio) y `anthropic` figuran como `available: false` mientras no exista servidor local o clave configurada; correo SMTP/IMAP figura como pendiente de credenciales en `IntegrationHub`.
