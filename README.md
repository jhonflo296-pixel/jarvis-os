# JARVIS v3.0 — Inteligencia Causal Profunda, Quant Predictivo, Big-Data, Ciencia y Operador Autónomo (Windows)

Asistente agéntico autónomo, verificable y modular para Windows 11/10 con arquitectura hexagonal, motor de seguridad determinista (`R0–R3`), administrador persistente de permisos, visión continua + rastreo instantáneo de pestañas (`120 ms`) + cursor propio holográfico (`JarvisAgentCursorWidget`), automatización Chrome + Playwright, análisis técnico + predicción Monte Carlo + Paper Trading, memoria multicapa SQLite WAL + RAG híbrido (`FTS5` + NumPy), aprendizaje continuo, núcleo auto-mejorable estilo Hermes Agent (`SKILL.md` + perfil evolutivo + recall cross-session + delegación acotada), **Fast-Path reflexivo compuesto + ejecución DAG paralela por oleadas (`execute_parallel_batch`)**, voz en vivo de baja latencia (`gemini-3.8-live`) y Centro de Mando PySide6 de 8 pestañas.

## Capacidades Principales (v3.0 — `59` Herramientas Verificadas)
- **Visión de Pantalla en Tiempo Real (`mss` + `Windows.Media.Ocr` + UIA)**: Captura multi-monitor, detección de cambios entre fotogramas, lectura OCR local sin envío innecesario de datos y flujo en vivo hacia Gemini Live cuando el usuario lo autoriza, manteniendo bloqueadas únicamente ventanas sensibles del sistema o gestores de contraseñas.
- **Control Avanzado de Windows y Archivos**: Teclado y ratón vía Win32 `SendInput`, gestión de ventanas (`listar`, `enfocar`, `minimizar`, `maximizar`, `restaurar`), búsqueda recursiva y organización automática de directorios por tipo, comandos PowerShell/CMD autorizados (`R2` con bloqueo `R3` de comandos destructivos) y diagnóstico de errores críticos del Visor de Eventos.
- **Google Chrome Inteligente + Playwright**: Detección automática de perfiles Chrome con coincidencia por alias (`"chanchito"` -> `Profile 1`) y correo aproximado, apertura directa de plataformas, búsqueda web (`web_search`), lectura DOM verificada (`analyze_web_page`) y flujos multipaso (`playwright_multi_step`) con detección de CAPTCHAs sin evadir autenticación.
- **Permisos Persistentes y Temporales**: Configuración de recursos (`Pantalla`, `Micrófono`, `Archivos`, `Teclado/Ratón`, `Shell`, `Chrome/Web`, `Trading Paper`), permisos permanentes o temporales (TTL), aplicaciones dinámicas permitidas y revocación inmediata desde la UI o la API `/v1/permissions*`, conservando confirmación humana obligatoria en acciones irreversibles o financieras (`R2`).
- **Mouse Visual Propio e Interacción Directa en Pantalla/Gráficos/Pestañas (`agent_cursor.py` + `visual_agent.py`)**: Cursor holográfico click-through con animación y etiqueta en vivo; localiza botones, menús, pestañas de Chrome (`control_chrome_tabs`) o buscadores de gráficos financieros (`switch_trading_chart`) mediante grounding visual, consulta al instante la pestaña activa (`get_instant_active_tab`, `<1 ms` local Win32) y escribe mensajes al instante en WhatsApp, Messenger, Facebook u otros chats (`type_instant_message`, UTF-16LE `<15 ms`).
- **Experto Cuantitativo y Predicción de Escenarios**: Indicadores técnicos reales sobre OHLCV (`EMA 9/21/50`, `SMA 200`, `RSI 14`, `MACD`, `Bollinger`, `ATR`), decisiones cuantitativas (`evaluate_investment_decision`), escáner de portafolio (`scan_market_opportunities`), simulación predictiva Monte Carlo (`simulate_future_scenarios` con escenarios Alcista/Base/Bajista, VaR 95% y plan si-entonces), evaluador financiero VAN/TIR (`evaluate_financial_scenario`), backtesting (`backtest_strategy`) y Paper Trading (`PaperTradingEngine`).
- **Voz Full-Duplex de Baja Latencia y Rastreo Instantáneo**: Modelo `gemini-3.8-live`, audio continuo por *jitter pre-buffer* de `100 ms` (`4800` bytes), captura de micrófono de `40 ms`, VAD rápido (`140 ms` / `340 ms`), rastreo instantáneo de pestaña activa cada `120 ms` vía `send_client_content(..., turn_complete=False)`, saludos naturales variados según la hora local, supresión de eco y *barge-in* sostenido, reanudación de sesión (`SessionResumptionConfig`), modos `continuous`, `wakeword` y `push_to_talk`, e indicador en la rayita de escritorio.
- **Aprendizaje Continuo y Captura de Conocimiento (`memory/learning.py`)**: Permite enseñar o captar al vuelo reglas, conceptos, fórmulas, preferencias y procedimientos (`learn_knowledge` + `recall_learned_knowledge`), captura automática de lecciones tras misiones, almacenamiento deduplicado en SQLite + cuadernos Markdown indexados en Hybrid RAG (`FTS5` + vectores) e inyección en futuras sesiones de voz y misiones.
- **Arquitectura Hermes Agent Auto-Mejorable (`agents/hermes.py`)**: Skills modulares `SKILL.md` (`agentskills.io`) con Progressive Disclosure (`skill_view`), auto-parchado (`skill_manage`), cristalización automática tras misiones exitosas, búsqueda cross-session sin amnesia (`session_search`), perfil evolutivo del usuario (`user_profile_model` + `data/user_profile.json`), endpoints `/v1/hermes/*` y delegación acotada (`delegate_subagent_task`) vía `SupervisorAgent`.
- **Ultra-Baja Latencia y Ejecución Paralela de Comandos Complejos (`hardware.py`, `llm.py`, `planner.py`, `orchestrator.py`, `batch.py`)**: Percepción sub-ms (`collect_fast_world_facts`), caché WMI (`p50 = 38.06 ms` en misión local), keep-alive HTTP persistente + caché de mercado `20 s`, descomposición de órdenes compuestas en `<1 ms` sin viaje de red, ejecución topológica en oleadas paralelas + aprendizaje post-misión asíncrono y herramienta `execute_parallel_batch`.
- **Participante Autónomo en Google Meet (`tools/meet_participant.py`, `tools/meetings.py`, `voice/live_session.py`)**: Sesión Chrome aislada en `data/agent_meet_profile` para cuenta aparte de JARVIS (login único respetado sin evasión), puente WebRTC CDP full-duplex (habla dentro de Meet sin sonar en altavoz local y escucha a todos los participantes), cámara avatar holográfica y registro de integrantes/experiencia en memoria continua (`setup_agent_meeting_account`, `interact_with_meeting_participants`, `join_video_meeting`, `control_video_meeting`, `summarize_live_meeting`).
- **Razonamiento General, Aprendizaje Continuo, Autoaprendizaje Profundo y Comprensión Humana (`intelligence/world_cognition.py`)**: Grafo causal persistente multi-orden (`deep_self_learn`, `deep_reason_world_model`), contrafactuales, analogías multidominio, comprensión pragmática y humana del contexto y autorreflexión automática tras cada misión.
- **Quant Predictivo Institucional, Analítica Big-Data, Investigación Científica y Flujos Complejos (`intelligence/`)**: Pronóstico de régimen y riesgo de cola (`forecast_market_regime_and_risk`: Hurst, EWMA, CVaR 95/99%, Half-Kelly), análisis tabular vectorizado (`analyze_complex_dataset`: anomalías MAD/IQR, correlaciones y regresión Ridge), síntesis académica (`synthesize_scientific_research`: LaTeX/PDF local + arXiv/Crossref con citas `[n]`) y automatización de sistemas complejos (`solve_and_automate_complex_workflow`).
- **Continuidad Conversacional entre Reinicios (`SCHEMA_V2`)**: Historial unificado de voz y texto en SQLite (`conversation_turns` + FTS5) con redacción automática de secretos, reinyección transparente en Gemini 3.8 Live y `MissionOrchestrator` tras reiniciar la aplicación, restauración visual en `JarvisMainWindow` y API `GET /v1/conversations`.

## Modos de Ejecución
- **Centro de Mando Desktop (GUI PySide6 8 pestañas + API Loopback `127.0.0.1:8765`)**:
  ```powershell
  python main.py
  ```
- **Modo Orbe 3D Compacto con Bandeja del Sistema** (también vía `Iniciar_JARVIS.bat` o `jarvis_daemon.py`):
  ```powershell
  python main.py --compact
  ```
- **Modo CLI Interactivo / Misión Única / Offline**:
  ```powershell
  python main.py --cli
  python main.py --prompt "Consulta estado del hardware"
  python main.py --offline --prompt "Organiza mis archivos"
  ```
- **Autodiagnóstico (`--doctor`) y Pruebas Completas (`scripts\test.ps1`)**:
  ```powershell
  powershell -ExecutionPolicy Bypass -File scripts\doctor.ps1
  powershell -ExecutionPolicy Bypass -File scripts\test.ps1
  ```

## Respaldos, Seguridad y Desinstalación
- **Respaldo y Versiones**: Las modificaciones de archivos en workspace generan copias previas `.bak` en `data\versions\`. Los permisos persistentes residen en `data\permissions_state.json` y la cartera virtual en `data\paper_trading.json`.
- **Reconciliación tras Reinicio**: Al arrancar, `orchestrator.startup_reconcile()` marca pasos externos interrumpidos sin repetir efectos secundarios.
- **Desinstalación Limpia**: Ejecuta `python main.py --autostart disable`, detén procesos activos de JARVIS y elimina la carpeta del proyecto (conservando `data\jarvis.db` si deseas mantener memoria histórica).
