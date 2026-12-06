# CAPABILITIES.md — Registro Real de Herramientas y Modos (JARVIS v2.9)

Todas las capacidades están gobernadas por `DeterministicPolicyEngine` (`R0`–`R3`), `PersistentPermissionManager` (`data/permissions_state.json`), `PathSandbox` (`C:\Users\HP\.gemini\antigravity\scratch\jarvis-os\data\workspace` y rutas autorizadas) y verificación posterior en `SafeToolExecutor`.

## 1. Catálogo Verificado de Herramientas Registradas (`53`)

| Herramienta (`name`) | Nivel | Estrategia de Verificación | Descripción Operativa Real |
| :--- | :--- | :--- | :--- |
| `analyze_market_ticker` | `R0` | `real_market_ohlcv_indicators` | Obtiene precios OHLCV reales (Yahoo Finance) e indicadores técnicos (`EMA 9/21/50`, `SMA 200`, `RSI`, `MACD`, `Bollinger`, `ATR`, soportes/resistencias). |
| `analyze_screen_and_uia` | `R0` | `uia_or_capture_ocr` | Captura monitor real (`mss`), ejecuta OCR local (`Windows.Media.Ocr`), detecta cambios entre fotogramas y extrae controles UIA. |
| `analyze_web_page` | `R0` | `playwright_dom_readback` | Carga e interpreta DOM real con Playwright + Google Chrome (`channel="chrome"`), detecta marcadores CAPTCHA/auth y aísla texto en `<untrusted_data>`. |
| `backtest_strategy` | `R0` | `deterministic_backtest` | Ejecuta backtesting histórico de estrategia `EMA 9/21 + RSI` con comisiones, drawdown máximo, win-rate y profit factor. |
| `calculate_trading_risk` | `R0` | `deterministic_risk_math` | Calcula tamaño exacto de posición, riesgo monetario, ratio R:R y tasa de acierto de equilibrio. |
| `control_chrome_tabs` | `R1` | `chrome_tab_action` | Cambia, abre, cierra, refresca o selecciona visualmente una pestaña específica de Google Chrome usando atajos Win32 o grounding visual. |
| `control_video_meeting` | `R1` | `meeting_control` | Controla videollamadas activas (Meet, Zoom, Teams, Jitsi, Webex, Whereby, Discord): silenciar/activar micro (`toggle_mic`), cámara (`toggle_cam`), mano (`raise_hand`), subtítulos (`toggle_captions`), chat (`send_chat`), colgar (`leave`) y diagnóstico (`status`). |
| `delegate_subagent_task` | `R1` | `bounded_supervisor_delegation` | Delega una subtarea acotada a un especialista (`coding`, `system`, `memory`, `vision`, `trading`, `browser`) vía `SupervisorAgent` sin escalada de privilegios. |
| `delete_file` | `R2` | `file_absent` | Elimina un archivo autorizado (siempre exige aprobación humana vinculada por hash). |
| `diagnose_system_errors` | `R0` | `windows_event_log` | Inspecciona errores críticos recientes (Nivel 2) en los registros `System` y `Application` de Windows y propone acciones. |
| `evaluate_financial_scenario` | `R0` | `financial_npv_irr_decision` | Evalúa escenarios financieros integrales (VAN, TIR, Payback, amortización de deuda vs inversión compuesta y colchón de liquidez). |
| `evaluate_investment_decision` | `R1` | `quantitative_investment_decision` | Emite veredicto cuantitativo multi-timeframe (`COMPRAR/MANTENER/VENDER`), puntuación `-100..100`, entrada, SL, TP1/TP2, Sharpe y ejecución opcional en Paper. |
| `execute_parallel_batch` | `R1` | `parallel_batch_verified` | Ejecuta en paralelo de 1 a 8 acciones/consultas independientes en un único turno pasando por políticas R0–R3 y reportando aceleración (`speedup_factor`). |
| `get_active_window` | `R0` | `none` | Obtiene el HWND y título de la ventana activa en Windows. |
| `get_chrome_profiles` | `R0` | `chrome_local_state` | Lista los perfiles reales de Google Chrome descubiertos en `Local State`. |
| `get_hardware_telemetry` | `R0` | `psutil_real_sensors` | Consulta métricas reales de CPU, RAM, disco `C:`, red, batería, GPU y sensores térmicos (sin inventar valores ausentes). |
| `get_instant_active_tab` | `R0` | `instant_window_tab_read` | Lectura instantánea local (<1 ms vía Win32 `GetForegroundWindow`) del navegador, pestaña y ventana activa sin espera de red. |
| `inspect_window_uia` | `R0` | `uia_controls_found` | Obtiene controles semánticos reales mediante Windows UI Automation. |
| `interact_with_meeting_participants` | `R1` | `meet_participant_interaction` | Consulta e interactúa por voz/chat con los integrantes presentes en Google Meet y guarda nombres y experiencia social en memoria continua (`ContinuousLearningEngine` + `conversation_turns`). |
| `interact_with_screen` | `R1` | `visual_action_post_check` | Ubica controles en pantalla con Gemini Vision grounding (`0..1000`), desliza el cursor holográfico propio de JARVIS (`JarvisAgentCursorWidget`) y ejecuta clic/teclado verificados. |
| `join_video_meeting` | `R1` | `meeting_join` | Por defecto (`as_participant=True`) une a JARVIS desde su sesión aislada Chrome (`data/agent_meet_profile`) como participante autónomo con micrófono/cámara virtuales WebRTC y respeto estricto de login/CAPTCHA; también soporta navegador en pantalla multiplataforma (`meet`, `zoom`, `teams`, `jitsi`, `webex`, `whereby`, `discord`). |
| `keyboard_mouse_action` | `R1` | `win32_cursor_readback` | Control real de teclado y ratón (`move`, `click`, `double_click`, `right_click`, `scroll`, `type_text`, `hotkey`) vía Win32 `SendInput`. |
| `learn_knowledge` | `R1` | `sqlite_and_rag_knowledge_persisted` | Aprende y capta permanentemente cualquier regla, concepto, procedimiento, preferencia o estrategia en SQLite y cuadernos RAG (`FTS5` + vectores). |
| `list_directory` | `R0` | `dir_exists` | Lista archivos y subdirectorios dentro de una raíz autorizada por el sandbox. |
| `list_processes` | `R0` | `process_count` | Lista procesos activos ordenados por consumo real de RAM. |
| `manage_window` | `R1` | `win32_hwnd_action` | Lista, enfoca, minimiza, maximiza o restaura ventanas de Windows por título. |
| `open_application` | `R1` | `psutil_pid_or_process_table` | Abre una aplicación permitida dinámicamente (`PersistentPermissionManager`) con `shell=False` y confirma su PID. |
| `open_browser_url` | `R1` | `chrome_process_active` | Abre URL, búsqueda o plataforma en perfil exacto de Chrome (directorio, correo o alias visual como `"chanchito"` -> `Profile 1`). |
| `organize_directory` | `R1` | `files_relocated` | Organiza archivos sueltos en subcarpetas por tipo (`Documentos`, `Datos`, `Imagenes`, `Codigo`, `Multimedia`, `Comprimidos`, `Otros`) con modo `dry_run` o real. |
| `paper_trade_simulator` | `R1` | `paper_portfolio_state` | Simulador persistente de Paper Trading (`data/paper_trading.json`): compras, ventas, cálculo de PnL, reporte o reinicio de saldo virtual. |
| `patch_file_diff` | `R1` | `diff_applied_readback` | Edita código mediante diff verificando que no haya cambios externos incompatibles y guardando respaldo `.bak`. |
| `place_real_trade_order` | `R2` | `none` | Orden con dinero real (siempre exige confirmación humana explícita, límite de capital positivo y `stop_loss`; informa honestamente si falta conector de broker autenticado). |
| `playwright_multi_step` | `R1` | `playwright_post_action_dom` | Ejecuta interacciones web multipaso (`click`, `fill`, `press`, `upload` validado por sandbox, `wait`) en Playwright Chrome verificando DOM. |
| `read_text_file` | `R0` | `file_sha256` | Lee texto de un archivo autorizado marcado como observación no confiable (`PromptInjectionGuard`). |
| `recall_learned_knowledge` | `R0` | `learned_knowledge_recalled` | Recupera conocimientos, reglas, preferencias y lecciones previamente aprendidas por JARVIS en SQLite y RAG híbrido. |
| `run_approved_shell` | `R2` | `subprocess_exit_code` | Ejecuta comandos autorizados de PowerShell o CMD (`shell=False`) dentro del workspace; comandos destructivos escalan a `R3`. |
| `run_code_checks` | `R0` | `pytest_exit_code` | Ejecuta `pytest` dentro de un proyecto autorizado devolviendo comando, código de salida real y fecha. |
| `scan_market_opportunities` | `R0` | `multi_asset_portfolio_ranking` | Escanea activos globales (cripto, acciones, S&P 500, oro, divisas), detecta régimen de mercado y construye asignación óptima de portafolio. |
| `search_files` | `R0` | `filesystem_glob` | Busca archivos y carpetas recursivamente dentro de una raíz autorizada. |
| `search_rag_memory` | `R0` | `sqlite_fts5_vector_provenance` | Busca conocimiento con citas exactas en RAG híbrido (`FTS5` + vectores 384d) y memoria SQLite multicapa. |
| `send_external_message` | `R2` | `none` | Prepara/envía un mensaje externo (siempre exige aprobación humana explícita `R2`). |
| `session_search` | `R0` | `sqlite_cross_session_recall` | Recuerdo cross-session estilo Hermes Agent: busca en misiones pasadas, recuerdos, perfil y skills sin amnesia entre sesiones. |
| `setup_agent_meeting_account` | `R1` | `agent_meet_profile_ready` | Abre el perfil aislado de Chrome propio de JARVIS (`data/agent_meet_profile`) para iniciar sesión una sola vez con su cuenta independiente de Google sin usar la cuenta personal del usuario. |
| `simulate_future_scenarios` | `R1` | `monte_carlo_scenario_prediction` | Simula escenarios futuros Monte Carlo (`Alcista P80`, `Base P50`, `Bajista P20/VaR95`), probabilidad de éxito, plan si-entonces y decisión autónoma propia. |
| `skill_manage` | `R1` | `hermes_skill_persisted` | Crea, auto-parcha (`patch`), lista o elimina habilidades reutilizables `SKILL.md` (`agentskills.io`) e indexa en RAG. |
| `skill_view` | `R0` | `hermes_skill_read` | Carga bajo demanda (Progressive Disclosure) las instrucciones completas `SKILL.md` de una habilidad aprendida. |
| `summarize_live_meeting` | `R1` | `meeting_summary` | Captura la pantalla de una videollamada activa, extrae participantes/temas/acuerdos con visión y guarda las conclusiones en memoria persistente (`learn_new_knowledge`). |
| `switch_trading_chart` | `R1` | `chart_switch_verified` | Cambia el gráfico activo de TradingView, Binance u otra plataforma financiera a otra empresa/ticker mediante cursor propio y verificación posterior. |
| `terminate_process` | `R2` | `pid_absent` | Finaliza un proceso no crítico aprobado explícitamente por PID (bloquea procesos críticos de Windows como `R3`). |
| `type_instant_message` | `R1` | `instant_text_typed` | Escribe al instante en el chat o campo activo (WhatsApp, Messenger, Facebook, etc.) vía Unicode UTF-16LE directo (<15 ms), con foco visual opcional. |
| `user_profile_model` | `R1` | `hermes_user_profile_state` | Consulta o actualiza el perfil evolutivo del usuario estilo Hermes/Honcho (`identity`, `preferences`, `trading_style`, `active_projects`, `workflows`). |
| `web_search` | `R0` | `playwright_search_results` | Realiza búsqueda real en Internet mediante Playwright + Chrome devolviendo resultados estructurados. |
| `write_text_file` | `R1` | `atomic_sha256_readback` | Crea o sobrescribe atómicamente en bytes UTF-8 dentro del sandbox conservando respaldo `.bak` y verificando hash SHA-256 exacto. |

## 2. Subsistema de Voz, Visión, Persistencia (`SCHEMA_V2`) y Participante Autónomo en Meet
- **Participante Autónomo y Puente Audio WebRTC (`tools/meet_participant.py`, `voice/live_session.py`)**: Cuando JARVIS entra como participante (`as_participant=True`), `MeetParticipantBridge` inicia una sesión Chrome dedicada (`data/agent_meet_profile`, puerto CDP local `9229..9239`), inyecta un micrófono virtual (24 kHz PCM desde `Gemini 3.8 Live`), cámara avatar en canvas y captura digital WebRTC de los demás participantes (16 kHz PCM, cero eco local por altavoces de la PC), aprendiendo quién participa y guardando su experiencia en `ContinuousLearningEngine`.
- **Persistencia Conversacional entre Reinicios (`memory/migrations.py`, `memory/store.py`, `voice/live_session.py`, `core/orchestrator.py`, `ui/desktop.py`, `api/routes.py`)**: Cada turno de voz y chat se redacta (`redact_secrets`) y persiste en SQLite (`conversation_turns` + índice FTS5 `conversation_turns_fts`, `SCHEMA_V2`), se reinyecta automáticamente en el arranque de Gemini 3.8 Live y del orquestador de misiones, se restaura visualmente al abrir `JarvisMainWindow` y se expone en `GET /v1/conversations` y `HermesCoreEngine.search_sessions`.
- **Voz en Vivo de Baja Latencia y Rastreo Instantáneo (`LiveVoiceBridge` + `VoiceSubsystem`)**: Sesión bidireccional `gemini-3.8-live` (voz `Orus`, 16 kHz / 24 kHz) con herramientas `NON_BLOCKING`, saludo natural variado según la hora local, rastreo de cambio de pestaña/ventana cada `120 ms` vía `send_client_content(..., turn_complete=False)`, indicador visual (`DesktopIndicatorWidget`), cursor propio (`JarvisAgentCursorWidget`), *jitter pre-buffer* de `100 ms` (`4800` bytes), captura de micrófono de `40 ms`, VAD rápido (`140 ms` / `340 ms`), reanudación de sesión (`SessionResumptionConfig`), supresión de eco y *barge-in* sostenido (`2` fotogramas, `2600` RMS).
- **Visión Continua Segura**: Transmisión en vivo `1280x720` cuando está autorizada y captura Full-HD bajo demanda con detección de cambios y OCR local (`Windows.Media.Ocr`), bloqueando únicamente gestores de secretos nativos (`KeePass`, `1Password`, `Bitwarden`, `LastPass`, `Windows Security`, `CredentialUIBroker`, `User Account Control`) o cuando el usuario apaga `PANTALLA OFF`.
- **Permisos Persistentes y Temporales (`PersistentPermissionManager`)**: Controles por recurso (`screen`, `microphone`, `files`, `keyboard_mouse`, `shell_commands`, `browser`, `trading_paper`), concesiones permanentes o con expiración TTL en minutos por herramienta o aplicación, revocación inmediata desde UI o API (`/v1/permissions/*`) y bloqueo estricto de concesión persistente ciega sobre acciones irreversibles o financieras (`IRREVERSIBLE_OR_FINANCIAL_TOOLS`).
