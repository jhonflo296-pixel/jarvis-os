---
name: nova-qa-verify
description: >-
  Usa esta skill antes de cerrar cualquier versión o cambio importante en NOVA AGENT (`jarvis-os`)
  para ejecutar lint, pruebas unitarias, diagnóstico `--doctor` y revisión cruzada Fresh-Eyes.
---

# Procedimiento: QA y Verificación Integral de NOVA AGENT

1. **Lint estático obligatorio:**
   ```powershell
   python -m ruff check src tests main.py
   ```
2. **Pruebas focalizadas y regresión completa:**
   ```powershell
   powershell -ExecutionPolicy Bypass -File scripts\test.ps1
   ```
3. **Verificación de arranque y registro de herramientas:**
   ```powershell
   python main.py --doctor
   ```
   Confirmar `sqlite_schema`, conteo de herramientas registradas y ausencia de errores de inicialización.
4. **Revisión cruzada (*Fresh-Eyes Review*):**
   - Para cambios de arquitectura, seguridad o `router.py`, pasar el `git diff` por un modelo distinto al constructor (ej. Codex/ChatGPT si editó Gemini) buscando fallos silenciosos, rutas Windows frágiles o brechas de privacidad.
