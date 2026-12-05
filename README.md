# JARVIS v2.2 — Advanced Autonomous Operator (Windows)

Asistente agéntico autónomo, verificable y modular para Windows 11/10 con arquitectura hexagonal, motor de seguridad determinista (`R0–R3`), administrador persistente de permisos, visión continua con OCR local de Windows, automatización Chrome + Playwright, análisis técnico y simulador de Trading (Paper Trading), memoria multicapa SQLite WAL + RAG híbrido (`FTS5` + NumPy), voz en vivo (`gemini-3.8-live`) y Centro de Mando PySide6 de 8 pestañas con Orbe 3D e indicador de escritorio.

## Capacidades Principales (v2.2 — `34` Herramientas Verificadas)
- **Visión de Pantalla en Tiempo Real (`mss` + `Windows.Media.Ocr` + UIA)**: Captura multi-monitor, detección de cambios entre fotogramas, lectura OCR local sin envío innecesario de datos y flujo en vivo hacia Gemini Live cuando el usuario lo autoriza, manteniendo bloqueadas únicamente ventanas sensibles del sistema o gestores de contraseñas.
- **Control Avanzado de Windows y Archivos**: Teclado y ratón vía Win32 `SendInput`, gestión de ventanas (`listar`, `enfocar`, `minimizar`, `maximizar`, `restaurar`), búsqueda recursiva y organización automática de directorios por tipo, comandos PowerShell/CMD autorizados (`R2` con bloqueo `R3` de comandos destructivos) y diagnóstico de errores críticos del Visor de Eventos.
- **Google Chrome Inteligente + Playwright**: Detección automática de perfiles Chrome con coincidencia por alias (`"chanchito"` -> `Profile 1`) y correo aproximado, apertura directa de plataformas, búsqueda web (`web_search`), lectura DOM verificada (`analyze_web_page`) y flujos multipaso (`playwright_multi_step`) con detección de CAPTCHAs sin evadir autenticación.
- **Permisos Persistentes y Temporales**: Configuración de recursos (`Pantalla`, `Micrófono`, `Archivos`, `Teclado/Ratón`, `Shell`, `Chrome/Web`, `Trading Paper`), permisos permanentes o temporales (TTL), aplicaciones dinámicas permitidas y revocación inmediata desde la UI o la API `/v1/permissions*`, conservando confirmación humana obligatoria en acciones irreversibles o financieras (`R2`).
- **Experto Cuantitativo en Inversiones y Finanzas Integrales**: Indicadores técnicos reales sobre OHLCV (`EMA 9/21/50`, `SMA 200`, `RSI 14`, `MACD`, `Bollinger`, `ATR`), evaluación cuantitativa de decisiones (`evaluate_investment_decision` con puntuación `-100..+100`, entrada, Stop Loss, Take Profit, Sharpe y Sortino), escáner multi-activo con asignación de portafolio (`scan_market_opportunities`), evaluador financiero integral (`evaluate_financial_scenario` para VAN, TIR, Payback, deudas y colchón de liquidez), backtesting determinista (`backtest_strategy`) y cartera virtual persistente (`PaperTradingEngine`).
- **Voz Full-Duplex Sin Entrecortes**: Audio continuo por *jitter pre-buffer* de `160 ms`, callback PortAudio `RawOutputStream`, supresión de eco y *barge-in* sostenido, reanudación de sesión (`SessionResumptionConfig`), modos `continuous`, `wakeword` (`"JARVIS"`) y `push_to_talk`, y franja indicadora inferior en escritorio.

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
