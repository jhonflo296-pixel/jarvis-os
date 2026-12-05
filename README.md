# JARVIS v2.0 — Advanced Autonomous Operator (Windows)

Asistente agéntico conversacional, modular y verificable para Windows 11/10, diseñado con arquitectura hexagonal, motor de seguridad determinista (`R0–R3`), memoria multicapa SQLite WAL + RAG híbrido (`FTS5` + NumPy), API loopback autenticada y Centro de Mando PySide6 con modo Orbe 3D compacto.

## Requisitos Reales Verificados del Entorno
- **OS**: Windows 11 / 10 (64 bits), pantalla `1920x1080` con soporte DPI (`SetProcessDpiAwareness(2)`).
- **Hardware de referencia medido**: CPU `12th Gen Intel(R) Core(TM) i5-1235U` (10 núcleos / 12 hilos), **7.68 GB RAM**, GPU `Intel(R) UHD Graphics` integrada (perfil automático `equilibrado`, ~88.3 MB RSS en reposo).
- **Python**: `3.12.10` (`>=3.11,<3.13`), SQLite `3.49.1` con `ENABLE_FTS5`.

## Instalación Reproducible
1. Clonar o abrir el directorio del proyecto: `C:\Users\HP\.gemini\antigravity\scratch\jarvis-os`
2. Instalar dependencias verificadas y ejecutar autodiagnóstico:
   ```powershell
   powershell -ExecutionPolicy Bypass -File scripts\setup.ps1
   ```
3. *(Opcional)* Copiar `.env.example` a `.env` o registrar `GEMINI_API_KEY` mediante variables de entorno o `DPAPISecretStore`. **Nunca guardes claves en el repositorio.**

## Modos de Ejecución
- **Centro de Mando Desktop (GUI PySide6 + API Loopback `127.0.0.1:8765`)**:
  ```powershell
  python main.py
  ```
- **Modo Orbe 3D Compacto con Bandeja del Sistema** (compatible también con `jarvis_daemon.py` y el acceso directo del Escritorio):
  ```powershell
  python main.py --compact
  ```
- **Modo CLI Interactivo / Misión Única**:
  ```powershell
  python main.py --cli
  python main.py --prompt "Consulta estado del hardware"
  ```
- **Modo Offline Estricto** (sin llamadas a la nube, 100% local):
  ```powershell
  python main.py --offline --prompt "Consulta estado del hardware"
  ```
- **Autodiagnóstico (`--doctor`) y Pruebas (`scripts\test.ps1`)**:
  ```powershell
  powershell -ExecutionPolicy Bypass -File scripts\doctor.ps1
  powershell -ExecutionPolicy Bypass -File scripts\test.ps1
  ```
- **Inicio Automático con Windows (Desactivado por defecto, reversible)**:
  ```powershell
  python main.py --autostart status
  python main.py --autostart enable
  python main.py --autostart disable
  ```

## Respaldos, Actualización y Desinstalación
- **Respaldo y Versiones**: Los archivos editados dentro del workspace generan copias automáticas previas en `data\versions\`. La base de datos SQLite (`data\jarvis.db`) admite copias atómicas vía `SQLiteMemoryStore.create_backup(data/backups)`.
- **Recuperación tras Reinicio**: Al iniciar, `orchestrator.startup_reconcile()` detecta misiones interrumpidas; los pasos externos no idempotentes pasan a estado `interrupted` sin repetirse automáticamente.
- **Desinstalación Limpia**: Ejecuta `python main.py --autostart disable`, detén cualquier proceso activo y elimina el directorio del proyecto (conservando o respaldando `data\jarvis.db` si deseas mantener tus recuerdos).
