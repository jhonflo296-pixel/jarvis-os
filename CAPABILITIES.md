# CAPABILITIES.md — Catálogo Vivo de Capacidades (JARVIS v2.0)

| Capacidad | Estado | Nivel Riesgo | Dependencia / Requisitos | Evidencia / Degradación Explícita |
| :--- | :--- | :--- | :--- | :--- |
| Orquestación DAG + Replanificación + `STOP` + Reconciliación | **Demostrada** | Núcleo | Python 3.12, Pydantic | Verificada en `tests/integration/test_orchestrator_and_router.py` y `test_acceptance_scenarios.py` |
| Gobernanza Determinista `R0–R3`, DPAPI Secrets, PathSandbox (NTFS Junctions), Anti-Replay | **Demostrada** | Seguridad | `win32crypt` / NTFS Windows | 0 violaciones en `tests/security/test_security_suite.py` |
| Herramientas de Archivos (atómicas + backups), Procesos, Hardware Real (`psutil`) y UIA | **Demostrada** | R0–R2 | Windows 11, `psutil` | Sensores térmicos no expuestos marcados honestamente como `available: false`; verificado en `test_windows_and_files.py` |
| Memoria Multicapa SQLite WAL + RAG Híbrido (`FTS5` + NumPy RRF + borrado total) | **Demostrada** | R0–R1 | SQLite 3.49.1 FTS5, NumPy | `recall@3 = 1.0` sobre corpus de referencia; borrado sin residuos probado en `test_memory_and_rag.py` |
| Asistente de Programación (`run_code_checks`, `patch_file_diff` con respaldo) | **Demostrada** | R0–R1 | `pytest`, entorno aislado | Escenario S1 probado end-to-end en `test_multiagent_scheduler_coding.py` |
| Scheduler Persistente (`PersistentScheduler`, Quiet Hours, Reglas de Salud) | **Demostrada** | R1 | SQLite WAL | Sin duplicados tras reinicio; Escenario S5 aprobado |
| API Local Loopback (`FastAPI` `127.0.0.1` + `X-Jarvis-Token` + Origin Check) | **Demostrada** | Local API | `fastapi`, `uvicorn` | Todos los endpoints y rechazos `401/403` aprobados en `test_api_and_ui.py` |
| Interfaz Desktop PySide6 + Modo Orbe 3D Compacto + Bandeja | **Demostrada** | UI | `PySide6-Essentials==6.12.1` | Probada en modo `QT_QPA_PLATFORM=offscreen` en `test_api_and_ui.py` |
| Proveedor Nube Google Gemini (`gemini-3.1-flash-lite`) y Fallback Offline | **Demostrada** | Red/Local | `GEMINI_API_KEY` | Probe real `ok=true` (2543.95 ms) en `benchmark.py`; fallback local verificado sin red |
| OpenCode CLI (`opencode/seaglass-alpha-free#low`) | **Experimental** | Hybrid CLI | `opencode-cli.exe` local | Detectado como `available: true` en `--doctor`; ejecución acotada por latencia externa |
| Voz Full-Duplex (`AdaptiveVoiceGate` + `faster-whisper` + `edge-tts`) | **Parcial / Experimental** | Audio | Micrófono/Altavoz Windows | Compuerta anti-eco/barge-in/mute probada en `test_voice_and_vision.py`; transcripción viva con micrófono real en sesión interactiva pendiente de captura humana continua en v2 |
| Visión de Pantalla (`mss` DPI 1080p) y Exclusión de Contraseñas | **Parcial** | Visión R0 | Sesión de escritorio activa | Bloqueo por ventana sensible y sanitización de prompt injection verificados en `test_voice_and_vision.py`; captura en sesiones no interactivas se degrada explícitamente |
| Proveedores OpenAI / Anthropic / Ollama Local / CUDA GPU | **No disponible / No configurado** | Opcional | Claves API / Ollama / GPU NVIDIA | Marcados `available: false` en `--doctor` hasta instalar servidor local o configurar claves; `cuda_vram_available: false` en i5-1235U |
| Cámara en vivo y Actuadores Físicos | **Desactivada por defecto** | Privacidad | Permiso explícito / Hardware | `camera_enabled: false` por defecto; sin actuadores conectados |
