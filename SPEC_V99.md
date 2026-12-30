# SPEC v99 — NOVA AGENT: Decision 2, ModelRouter por Niveles, `.agents/` y Live 1

## Objetivo
Incorporar en `jarvis-os` (**NOVA AGENT**) la arquitectura de alto apalancamiento validada (Decisions API `v1beta`, enrutamiento por complejidad y revisión cruzada, entorno Antigravity `.agents/` con hooks/skills y actualización del modelo Live por defecto) manteniendo **100 % de compatibilidad** con la suite de pruebas existente y las reglas inquebrantables de seguridad (`DeterministicPolicyEngine`, `DPAPISecretStore`, `VerificationResult`).

## Restricciones Verificadas
- **SO / Shell:** Windows + PowerShell 5.1; pruebas y lint vía `python -m ruff check src tests main.py` y `pytest`.
- **Compatibilidad retroactiva:**
  - `configs/providers.json` mantiene `fast_model: "gemini-3.1-flash-lite"` para no romper `test_v85_skydive_visual_engine.py`, añadiendo `execute_model`, `plan_model` y `decision_model`.
  - `LiveVoiceBridge` conserva aceptación de `model=...` explícito para todos los tests existentes (`test_v63..v98`), pero actualiza su valor por defecto y fallback de `gemini-3.8-live` → `gemini-live-1`.
- **Privacidad y Presupuesto:** `GeminiDecisionProvider` respeta `offline_only`, `DataSensitivity.PRIVATE`, `HardwareAndCostGovernor`, circuit breaker y redactado de secretos.

## Tickets Atómicos

### Ticket 1 — `GeminiDecisionProvider` (`src/jarvis/providers/decision.py`)
- **Alcance:** Cliente dedicado (sin inflar `llm.py`) contra `POST {api_base}/v1beta/decisions` usando `model="gemini-decision-2"` (0 output tokens).
- **Capacidades:**
  - `decide(input_blocks, questions, timeout_s)` con soporte nativo para `noul`, `choice`, `score`, texto, imágenes inline base64 (`type: "image"`, `resolution`) y PDFs (`type: "document"`).
  - Helpers de alto nivel: `triage_choice(...)` (selección de especialista/ruta con umbral de confianza) y `verify_visual_condition(image_bytes, instruction, threshold)` (verificación visual real <1 s).
  - Fallback determinista seguro cuando `offline_only=True`, falta `GEMINI_API_KEY` o sensibilidad `PRIVATE`.
- **Verificación:** Pruebas unitarias con transporte mockeado cubriendo `noul`, `choice`, `score`, imagen base64, PDF, privacidad y fallback offline.

### Ticket 2 — `ModelRouter` por Niveles y *Fresh-Eyes Critic* (`router.py`, `llm.py`, `providers.json`, `app.py`)
- **Alcance:**
  - `configs/providers.json`: añadir `execute_model: "gemini-helium"`, `plan_model: "gemini-4-neon"`, `decision_model: "gemini-decision-2"` y mapa `tier_routing`.
  - `GeminiProvider.generate(...)`: aceptar `model: str | None = None` y `thinking_level: str | None = None` opcionales (manteniendo `self.model` por defecto).
  - `ModelRouter`: añadir `task_tier: str | None = None` (`triage | fast | execute | plan | critic`), `exclude_providers: set[str] | None = None`, y `route_decision(...)` conectado a `GeminiDecisionProvider`.
  - En `task_tier="critic"`, priorizar un proveedor distinto al constructor (revisión cruzada *Fresh-Eyes*) con degradación segura si solo hay un proveedor disponible.
  - Registrar herramienta `evaluate_calibrated_decision` (`RiskLevel.R0`, verificador independiente) en `JarvisRuntime` y exponerla al especialista `critic` y `verification`.
- **Verificación:** Pruebas unitarias de enrutamiento por nivel, *Fresh-Eyes* cross-model y `route_decision` respetando `DataSensitivity.PRIVATE`.

### Ticket 3 — Entorno Antigravity Nativo (`jarvis-os/.agents/` y `AGENTS.md`)
- **Alcance:**
  - Actualizar `AGENTS.md` (≤55 líneas) incorporando la tabla de **Enrutamiento de Modelos y Skills** y referencias a `.agents/`.
  - Crear `.agents/hooks.json` + scripts ligeros en `.agents/hooks/`:
    - `post_ruff_check.py` (`PostToolUse` sobre `edit_file|write_file`): valida `ruff check` solo cuando el archivo modificado es `.py` dentro del repo.
    - `pre_security_guard.py` (`PreToolUse` sobre `run_command`): exige confirmación (`force_ask`) ante comandos destructivos o modificaciones sobre `src/jarvis/security/`.
  - Crear 3 skills enfocadas en `.agents/skills/`: `nova-add-tool`, `nova-qa-verify` y `nova-release-build`.
- **Verificación:** Validar JSON de `hooks.json`, simular stdin/stdout protojson de ambos scripts de hook y comprobar longitud ≤55 líneas de `AGENTS.md`.

### Ticket 4 — Migración Segura de Live API (`gemini-3.8-live` → `gemini-live-1`)
- **Alcance:**
  - Actualizar `live_model` por defecto en `configs/providers.json`, `src/jarvis/app.py` y `src/jarvis/voice/live_session.py` (`__init__` + fallback de `extended-thinking`) a `gemini-live-1` (modelo estable oficial compatible con `BidiGenerateContent` WebSocket).
  - Mantener `voice_name` y `thinking_config` compatibles (UPPERCASE `thinking_level` en `BidiGenerateContent`) y compatibilidad completa cuando tests pasan `model="gemini-3.8-live"` explícitamente.
- **Verificación:** `ruff check src tests main.py` (0 errores), suite nueva `tests/unit/test_v99_decision_router_and_live1.py` y regresión completa de pruebas existentes.
