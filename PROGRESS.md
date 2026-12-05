# PROGRESS — JARVIS v2.0 (Advanced Autonomous Operator)

## Registro de Fases Completadas (F0 → F9)

- [x] **F0 — Baseline, Checkpoint Git y Dependencias**:
  - Hardware real diagnosticado: `12th Gen Intel(R) Core(TM) i5-1235U`, `7.68 GB RAM`, `Intel(R) UHD Graphics`, `86.45 GB` libres.
  - Proceso v1 previo detenido y autoarranque desactivado por defecto (Secciones 16 y 29).
  - Checkpoint Git inicial creado (`1c05ca6`) sin sobreescribir datos del usuario (`jarvis_memory.json` excluido en `.gitignore` y migrado de forma no destructiva a `data/jarvis.db`).
  - Decisión documentada: se instaló `PySide6-Essentials==6.12.1` (`QtCore`, `QtGui`, `QtWidgets`) dado que `PySide6_Addons`/`WebEngine` (180+ MB) quedó estancado en descarga PyPI (~53 KB/s); toda la interfaz escritorio/Orbe 3D funciona nativamente con `PySide6-Essentials`.
- [x] **F1 — Contratos Pydantic v2, Configs, Observabilidad y Seguridad Determinista (`R0–R3`)**:
  - Implementado `contracts.py`, `interfaces.py`, `state.py`, `observability/logging.py` (redactor de secretos), `security/secrets.py` (DPAPI), `sandbox.py` (canonicalización + bloqueo de junctions NTFS + `PromptInjectionGuard`), `approvals.py`, `policy.py`, `audit.py`. **11/11 pruebas F1 aprobadas.**
- [x] **F2 — Proveedores Híbridos, Router con Circuit Breaker, Planificador DAG y `STOP`**:
  - Implementados `GeminiProvider`, `OpenAICompatibleProvider`, `AnthropicProvider`, `OpenCodeProvider`, `LocalHeuristicPlannerProvider`, `ModelRouter`, `CognitivePlanner`, `SafeToolExecutor`, `MissionOrchestrator`. **4/4 pruebas F2 aprobadas.**
- [x] **F3 — Herramientas Windows, Archivos Atómicos, Hardware Real y Perfiles Chrome**:
  - Implementados `tools/files.py` (backups + `os.replace` + SHA-256), `tools/hardware.py`, `tools/windows.py` (`shell=False`, verificación PID y UIA) y `tools/browser.py`. **4/4 pruebas F3 aprobadas.**
- [x] **F4 — Memoria Multicapa SQLite WAL + RAG Híbrido (`FTS5` + NumPy 384d)**:
  - Implementadas migraciones, historial de preferencias/contradicciones, migración v1 (`Richie`) y borrado total sin residuos. **2/2 pruebas F4 aprobadas.**
- [x] **F5–F6 — Pipeline de Voz (`AdaptiveVoiceGate`) y Visión DPI-Aware Segura**:
  - Implementado `voice/vad.py`, `voice/audio.py`, `vision/capture.py` y `vision/analysis.py`. **3/3 pruebas F5–F6 aprobadas.**
- [x] **F7 — Supervisor Multiagente, Asistente de Programación y `PersistentScheduler`**:
  - Implementados `agents/supervisor.py`, `tools/coding.py` (aislando entorno hijo de variables `COV_CORE*`/`PYTEST_*`), `automation/scheduler.py`. **2/2 pruebas F7 aprobadas.**
- [x] **F8 — API Loopback Autenticada (`FastAPI`), GUI PySide6 + Orbe Compacto + Scripts PS1**:
  - Implementados `src/jarvis/app.py`, `api/*`, `ui/desktop.py`, `main.py`, `jarvis_daemon.py` compatible y `scripts/{setup,doctor,run,test,benchmark}.*`. **2/2 pruebas integración API/UI aprobadas.**
- [x] **F9 — Suite E2E S1–S12, Calidad Estática, Benchmark y Entregables**:
  - `python -m ruff check src tests main.py scripts/benchmark.py` -> **`All checks passed!` (`0` errores)**.
  - `powershell -ExecutionPolicy Bypass -File scripts/test.ps1` -> **`31/31` pruebas aprobadas**, **`82%` de cobertura global** (`>90%` en `core` y `security`).
  - Entregables creados: `README.md`, `AGENTS.md`, `CAPABILITIES.md`, `EVALUATION.md`, `PROGRESS.md`.

## Limitaciones Declaradas y Próximos Pasos Opcionales
1. Las pruebas interactivas continuas de voz humana en sala (`faster-whisper` + altavoz real) y automatización visual interactiva sobre sesiones vivas requieren ejecución supervisada en sesión activa del usuario.
2. Proveedores opcionales `openai_compatible` (Ollama/LM Studio) y `anthropic` figuran como `available: false` hasta que se instale un servidor local o se registren claves vía `DPAPISecretStore`.
3. Archivos heredados de v1 (`voice_engine.py`, `live_seaglass_bridge.py`, etc.) permanecen en la raíz respaldados en el commit `1c05ca6`; pueden archivarse en una carpeta `legacy/` tras validar en uso diario que todo el flujo de voz en vivo quede cubierto en v2.
