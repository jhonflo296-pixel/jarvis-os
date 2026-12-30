---
name: nova-release-build
description: >-
  Usa esta skill cuando el usuario pida empaquetar una nueva versión de NOVA AGENT (`.exe` de escritorio
  o puente móvil) tras validar pruebas, lint y limpieza de secretos.
---

# Procedimiento: Empaquetado y Release Seguro de NOVA AGENT

1. **Preflight obligatorio:**
   - Correr `nova-qa-verify` (`ruff check`, `scripts\test.ps1`, `python main.py --doctor`).
   - Confirmar que no haya claves reales, tokens DPAPI ni archivos `.env` dentro de `configs/` o `dist/`.
2. **Revisión de configuración:**
   - Verificar `configs/providers.json` (modelos activos, `live_model`, `decision_model`, `tier_routing`) y `pyproject.toml`.
3. **Empaquetado Windows:**
   - Ejecutar `Empaquetar_EXE.bat` y validar existencia y tamaño del artefacto resultante en `dist/`.
4. **Documentación:**
   - Registrar en `PROGRESS.md` el número exacto de pruebas aprobadas, errores `ruff` (`0`) y herramientas registradas.
