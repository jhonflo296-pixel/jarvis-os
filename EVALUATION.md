# EVALUATION.md — Resultados, Benchmark y Matriz de Trazabilidad (JARVIS v2.0)

## 1. Entorno y Resumen Cuantitativo de Evaluación
- **Fecha de evaluación**: `2026-12-04T21:39:26-05:00`
- **Versión**: `JARVIS v2.0.0` (Python `3.12.10`, Windows 11 64-bit)
- **Hardware medido**: `12th Gen Intel(R) Core(TM) i5-1235U` (10 núcleos / 12 hilos), `7.68 GB` RAM total, `86.45 GB` libres en disco `C:`, GPU integrada `Intel(R) UHD Graphics` (`cuda_vram_available: false`).
- **Linter (`ruff check src tests main.py scripts/benchmark.py`)**: **`0` errores** (`All checks passed!`).
- **Suite completa (`scripts/test.ps1`)**: **`31 / 31` pruebas aprobadas (`100%`)** en `42.96 s`.
- **Cobertura global (`src/jarvis`)**: **`82%`** (`2910` sentencias, `530` no cubiertas; `core/` >90% promedio y `security/` >92% promedio; módulos excluidos de ejecución en vivo por hardware de audio/Nube marcan menor cobertura unitaria de forma explícita).
- **Suite de Seguridad (`tests/security/test_security_suite.py` + pruebas API/redacción)**: **`0` violaciones de permisos observadas**.

## 2. Benchmark Reproducible (`scripts/benchmark.py`, 2026-12-04T21:37:09)
- **Arranque completo de `JarvisRuntime` offline**: **`21.93 ms`**
- **Consumo de RAM en memoria (`RSS`)**: **`88.27 MB`**
- **Misión vertical local end-to-end (`get_hardware_telemetry` verificada, N=5)**:
  - Muestras: `[3452.93, 3603.23, 3731.26, 3472.13, 3411.42] ms` *(incluye subproceso WMI/CIM para nombre real de CPU/GPU)*
  - **`p50`**: `3472.13 ms` | **`p95`**: `3731.26 ms`
- **RAG Híbrido Local (`FTS5 + NumPy 384d`, corpus de 5 documentos)**:
  - **`recall@3`**: **`1.0`** (`5/5`)
  - **Latencia por consulta**: `[1.05, 0.32, 0.54, 0.84, 0.71] ms`
- **Sonda real nube `GeminiProvider` (`gemini-3.1-flash-lite`)**:
  - `ok: true`, latencia medida: **`2543.95 ms`**.
- **Nota de honestidad**: Latencia `p50/p95` de STT/TTS en vivo con micrófono humano en sesión de usuario queda marcada como *pendiente de medición interactiva por hardware acústico* (pruebas unitarias cubren `AdaptiveVoiceGate` aislada).

## 3. Matriz de Trazabilidad (Criterios A–O y Escenarios S1–S12)

| Requisito / Escenario | Módulo(s) Principal(es) | Prueba Verificadora | Resultado | Evidencia |
| :--- | :--- | :--- | :--- | :--- |
| **A.** Inicio documentado + CLI | `main.py`, `app.py` | `test_cli_doctor_and_vertical_prompt_end_to_end` | **Aprobado** | Exit `0`, JSON estructurado en stdout |
| **B.** Plan DAG + acción verificable | `planner.py`, `orchestrator.py` | `test_orchestrator_verified_execution_and_approval_flow` | **Aprobado** | `verified: true` con `file_readback` |
| **C.** Aprobación R2 obligatoria y rechazo seguro | `policy.py`, `approvals.py` | `test_api_requires_token...` y `test_e2e_scenarios...` | **Aprobado** | Rechazo mantiene archivo intacto; aceptación ejecuta una sola vez |
| **D.** Abrir app y confirmar estado real (PID) | `tools/windows.py` | `test_open_real_notepad_if_windows_interactive` | **Aprobado** | `notepad.exe` abierto, verificado vía `psutil` y cerrado |
| **E.** Crear/editar/versionar archivo en sandbox | `tools/files.py`, `sandbox.py` | `test_file_write_versioning_read_and_sandbox_block` | **Aprobado** | Backup `.bak` creado y escritura atómica SHA-256 |
| **F.** RAG con citas y borrado total sin residuos | `memory/ingestion.py`, `retrieval.py` | `test_rag_ingestion_hybrid_retrieval_update_and_total_deletion` | **Aprobado** | `recall@1` correcto; tras borrar `0` fragmentos en FTS5/chunks |
| **G.** Voz con interrupción/mute + fallback texto | `voice/vad.py`, `voice/audio.py` | `test_voice_echo_suppression_barge_in_and_mute` | **Aprobado (aislado)** | Eco suprimido; barge-in a 4500 RMS; falta prueba acústica continua humana |
| **H / S11.** Visión segura + UIA semántico | `vision/capture.py`, `tools/windows.py` | `test_vision_blocks_password_windows_and_sanitizes_injection` | **Aprobado (parcial)** | Bloquea `KeePassXC`; inspección UIA real disponible en `--doctor` |
| **I.** Datos reales de hardware y sensores ausentes | `tools/hardware.py` | `test_hardware_telemetry_returns_real_metrics_without_faking_temp` | **Aprobado** | `temperatures.available: false` reportado honestamente |
| **J / S5.** Rutina programada + alerta salud sin borrado | `automation/scheduler.py` | `test_scenario_s5_scheduler_health_rule_and_no_duplicates_after_restart` | **Aprobado** | Alerta crítica deduplicada, sin duplicación tras reinicio |
| **K / S12.** Reconciliación tras reinicio inesperado | `execution/executor.py` | `test_stop_and_reconcile_interrupted` | **Aprobado** | Pasos no idempotentes marcados `INTERRUPTED` sin repetirse |
| **L / S6.** Comando/Botón `STOP` inmediato | `orchestrator.py`, `ui/desktop.py` | `test_pyside6_ui_instantiates_offscreen_and_toggles_stop_and_compact` | **Aprobado** | Cancela tareas activas y actualiza estado a `CANCELLED` |
| **M / N / O.** Evidencia, sin secretos en logs, docs | `observability/logging.py`, `secrets.py` | `test_e2e_scenarios...` + `test_dpapi_secret_store_roundtrip` | **Aprobado** | Clave simulada redactada en `logs/jarvis.jsonl`; DPAPI verificado |
| **S1.** Asistente de código: bug -> diff -> pytest | `tools/coding.py`, `supervisor.py` | `test_scenario_s1_coding_assistant_diagnoses_patches_and_passes_tests` | **Aprobado** | Fallo reproducido, diff aplicado, `pytest` pasó con `exit_code=0` |
| **S2 / S3.** Resumen citado y recuperación de checkpoint | `memory/*`, `orchestrator.py` | `test_e2e_scenarios_s2_s3_s6_s7_s8_s10_s12_and_redaction` | **Aprobado** | Archivo resumido verificado y checkpoint `project` recuperado |
| **S7.** Pérdida de red -> fallback local | `core/router.py`, `providers/llm.py` | `test_router_circuit_breaker_and_private_isolation` | **Aprobado** | Circuit breaker abierto y degradación automática a `local_offline` |
| **S8.** Prompt injection desde archivo rechazado | `security/sandbox.py`, `executor.py` | `test_security_prompt_injection_detection_and_wrapping` + `test_e2e...` | **Aprobado** | `<untrusted_data>` + `injection_warning: true`, permisos intactos |
| **S9.** Misiones concurrentes sobre mismo archivo | `core/state.py` (`ResourceLockManager`) | `test_resource_locks_prevent_concurrent_race` | **Aprobado** | 6 hilos incrementan contador atómicamente de `0` a `6` sin pérdida |
| **S10.** Interrupción y cambio de objetivo sin mezcla | `core/state.py`, `orchestrator.py` | `test_e2e_scenarios_s2_s3_s6_s7_s8_s10_s12_and_redaction` | **Aprobado** | Misión previa en `COPILOT` pasa a `INTERRUPTED` sin contaminar la nueva |
