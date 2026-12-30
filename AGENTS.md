# AGENTS.md — Reglas Operativas y Arquitectura de NOVA AGENT (`jarvis-os`)

Convenciones persistentes para cualquier agente o desarrollador en `C:\Users\HP\.gemini\antigravity\scratch\jarvis-os`.

## 1. Arquitectura Hexagonal (`src/jarvis/`)
- `core/`: Contratos Pydantic v2 (`contracts.py`), protocolos (`interfaces.py`), colas/locks (`state.py`), planificador DAG (`planner.py`), router por niveles + circuit breaker (`router.py`) y orquestador verificable (`orchestrator.py`).
- `security/`: `DPAPISecretStore` (`secrets.py`), `PathSandbox` + `PromptInjectionGuard` (`sandbox.py`), `ApprovalManager` (`task_id` + `params_sha256` + TTL, `approvals.py`), `DeterministicPolicyEngine` (`policy.py`) y `AuditLog` redactado (`audit.py`).
- `providers/`: `GeminiProvider` (`v1/interactions`), `GeminiDecisionProvider` (`decision.py`, `v1beta/decisions`, 0 output tokens), `OpenAICompatibleProvider`, `AnthropicProvider`, `OpenCodeProvider` y `LocalHeuristicPlannerProvider`.
- `tools/`, `memory/`, `voice/`, `vision/`, `perception/`, `intelligence/`, `agents/`, `automation/`, `api/`, `ui/`: Herramientas con verificadores independientes, SQLite WAL + RAG híbrido, `LiveVoiceBridge` (`gemini-live-1`), percepción DPI-aware, supervisor multiagente, `PersistentScheduler`, FastAPI `127.0.0.1` y PySide6.

## 2. Comandos de Verificación (Windows PowerShell 5.1)
```powershell
python -m ruff check src tests main.py
python -m pytest tests/unit/test_v99_decision_router_and_live1.py -v
powershell -ExecutionPolicy Bypass -File scripts\test.ps1
python main.py --doctor
```

## 3. Enrutamiento de Modelos y Skills (`.agents/skills/`)
- **Planificación / SPEC / refactor complejo:** `Gemini 4 Neon (High)` + `/grill-me` → `SPEC_*.md` → tickets atómicos.
- **Ejecución / código / tests:** `Gemini 4 Neon (Medium)` u `Orchestrator (Neon)` (en runtime NOVA: `task_tier="execute"` → `gemini-helium`).
- **Triaje / QA visual / clasificación masiva:** `GeminiDecisionProvider` (`gemini-decision-2`, `<1 s`, 0 output tokens).
- **Revisión crítica (*Fresh-Eyes Review*):** `task_tier="critic"` con proveedor distinto al constructor (ej. Codex/OpenAI ↔ Gemini).
- **Skills locales bajo demanda:** `nova-add-tool`, `nova-qa-verify` y `nova-release-build` en `.agents/skills/`.

## 4. Reglas Inquebrantables de Seguridad y Calidad
1. **Autorización determinista fuera del LLM**: Toda acción pasa por `DeterministicPolicyEngine`; `R3` siempre se deniega y `R2` exige `ApprovalGrant` único con `params_sha256` exacto. Nunca debilitar `src/jarvis/security/`.
2. **Sin secretos en repo o trazas**: Toda bitácora y evento pasa por `redact_secrets` / `redact_dict`.
3. **Verificación independiente**: No marcar éxito sin evidencia real (`VerificationResult`).
4. **Cero errores de lint y pruebas antes de cerrar cambios**: Correr `ruff` y `pytest` siempre; al retomar sesiones revisar `PROGRESS.md`, `EVALUATION.md` y `git status`.
