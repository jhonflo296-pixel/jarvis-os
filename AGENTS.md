# AGENTS.md — Reglas Operativas y Arquitectura de JARVIS v2.0

Este archivo define las convenciones persistentes para cualquier agente o desarrollador que trabaje en `C:\Users\HP\.gemini\antigravity\scratch\jarvis-os`.

## 1. Arquitectura Hexagonal (`src/jarvis/`)
- `core/`: Contratos Pydantic v2 (`contracts.py`), protocolos (`interfaces.py`), estado y colas acotadas (`state.py`), planificador DAG (`planner.py`), router con circuit breaker (`router.py`) y orquestador verificable (`orchestrator.py`).
- `security/`: `DPAPISecretStore` (`secrets.py`), `PathSandbox` con bloqueo de traversal/symlinks/junctions NTFS y `PromptInjectionGuard` (`sandbox.py`), `ApprovalManager` vinculado por `task_id` + `params_sha256` + TTL + un solo uso (`approvals.py`), `DeterministicPolicyEngine` (`policy.py`) y `AuditLog` redactado (`audit.py`).
- `providers/`: `GeminiProvider`, `OpenAICompatibleProvider`, `AnthropicProvider`, `OpenCodeProvider` (`opencode-cli.exe`), `LocalHeuristicPlannerProvider`.
- `tools/`: Herramientas tipadas con verificadores independientes (`files.py`, `hardware.py`, `windows.py`, `browser.py`, `coding.py`, `registry.py`).
- `memory/`: SQLite WAL (`store.py`, `migrations.py`), ingesta RAG (`ingestion.py`), hashing vectorial NumPy (`indexing.py`), búsqueda híbrida BM25 FTS5 + coseno RRF (`retrieval.py`).
- `voice/` y `vision/`: Compuerta adaptativa anti-eco + `faster-whisper`/`edge-tts` y captura DPI-aware con exclusión de ventanas de contraseña + UIA.
- `agents/`, `automation/`, `api/`, `ui/`, `observability/`: Supervisor multiagente acotado, `PersistentScheduler`, API FastAPI `127.0.0.1` autenticada por `X-Jarvis-Token` y Desktop PySide6 (`PySide6-Essentials`).

## 2. Reglas Inquebrantables de Seguridad y Calidad
1. **Autorización determinista fuera del LLM**: Toda acción pasa por `DeterministicPolicyEngine`. `R3` siempre se deniega; `R2` exige `ApprovalGrant` único con `params_sha256` exacto.
2. **Sin secretos en repo o trazas**: Toda bitácora y evento pasa por `redact_secrets` / `redact_dict`.
3. **Verificación independiente**: No marcar éxito sin evidencia real (`VerificationResult`).
4. **Cero errores de lint y pruebas antes de cerrar cambios**:
   ```powershell
   python -m ruff check src tests main.py
   powershell -ExecutionPolicy Bypass -File scripts\test.ps1
   ```
5. **Al retomar sesiones**: Leer `PROGRESS.md`, `EVALUATION.md` y verificar `git status` antes de modificar módulos.
