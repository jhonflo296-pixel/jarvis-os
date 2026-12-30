---
name: nova-add-tool
description: >-
  Usa esta skill al diseñar, registrar y verificar una nueva herramienta en NOVA AGENT (`jarvis-os`)
  cumpliendo contratos Pydantic v2, niveles de riesgo R0–R3, verificador independiente y pruebas unitarias.
---

# Procedimiento: Agregar una Nueva Herramienta a NOVA AGENT

1. **Definir contrato y riesgo:**
   - Clasifica el riesgo exacto (`R0` lectura/cálculo, `R1` reversible/acotado, `R2` sensible con `ApprovalGrant`, `R3` prohibido).
   - Nunca registres una herramienta sin `verifier` independiente (`VerificationResult`).
2. **Implementar en el módulo adecuado (`src/jarvis/tools/` o `src/jarvis/providers/`):**
   - Mantener `llm.py` libre de lógica nueva (preferir módulos dedicados).
   - Redactar cualquier dato sensible antes de devolver evidencia o logs.
3. **Cablear en `JarvisRuntime` (`src/jarvis/app.py`) y especialistas (`src/jarvis/agents/supervisor.py`):**
   - Registrar en `self.registry` y añadir el nombre a `allowed_tools` únicamente del especialista correspondiente.
4. **Verificar:**
   - Crear prueba unitaria en `tests/unit/test_vXX_<slug>.py` validando caso feliz, caso error, política de riesgo y `VerificationResult.verified`.
   - Ejecutar `python -m ruff check src tests main.py` y `python -m pytest tests/unit/test_vXX_<slug>.py -v`.
