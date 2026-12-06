# ARCHITECTURE_PERCEPTION.md — Percepción Continua y Control del Entorno Digital (JARVIS v5.0)

## 1. Auditoría de Causa Raíz y Ruta de Reversión
Durante la auditoría previa sobre [capture.py](file:///C:/Users/HP/.gemini/antigravity/scratch/jarvis-os/src/jarvis/vision/capture.py), [visual_agent.py](file:///C:/Users/HP/.gemini/antigravity/scratch/jarvis-os/src/jarvis/tools/visual_agent.py), [live_session.py](file:///C:/Users/HP/.gemini/antigravity/scratch/jarvis-os/src/jarvis/voice/live_session.py), [desktop.py](file:///C:/Users/HP/.gemini/antigravity/scratch/jarvis-os/src/jarvis/ui/desktop.py) y [main.py](file:///C:/Users/HP/.gemini/antigravity/scratch/jarvis-os/main.py) se identificaron las fallas reales que provocaban pérdida de contexto o falsa ceguera:
1. **`excluded_titles or [...]` en `ScreenCaptureService`**: pasar `excluded_titles=[]` reactivaba por evaluación booleana la lista por defecto. Corregido comprobando `if excluded_titles is None`.
2. **Descarte de cambios rápidos de pestaña en `_stream_screen`**: `last_title = cur_title` se actualizaba antes de superar la ventana de *debounce* (`2.5 s`) seguido de `continue`, omitiendo pestañas cambiadas en sucesión rápida. Corregido manteniendo `last_sent_title` separado y reduciendo el rebote a `0.35 s`.
3. **Bloqueo mutuo entre voz y video + ausencia de frame inicial**: el stream periódico esperaba `2.0 s` y bloqueaba envíos cuando `speaking` o `last_user_ts < 0.7 s`. Corregido con envío inicial inmediato al conectar y transmisión adaptativa continua (`1.0 s`) independiente del turno hablado.
4. **Doble instancia y pérdida de visibilidad en bandeja**: una segunda ejecución de `main.py` terminaba el proceso activo provocando `[WinError 10048]`, y `QMenu()` local en `_setup_tray()` carecía de referencia retenida y controlador de clic directo. Corregido con mutex `Local\JARVIS_v4_SingleInstance`, `_bring_existing_jarvis_to_front`, menú retenido (`self._tray_menu`), minimización visible en barra y bandera explícita `--restart`.
5. **Desacoplamiento del modelo conversacional**: antes la percepción vivía solo dentro de `LiveVoiceBridge`; ahora corre de forma autónoma en `src/jarvis/perception/` y alimenta tanto a voz como a la API y UI.

**Ruta de reversión (Git Tag):**
```powershell
git tag --list backup-pre-perception-v5
git checkout backup-pre-perception-v5
```

## 2. Componentes Implementados (`src/jarvis/perception/`)

| Módulo | Responsabilidad | Detalles Técnicos |
| :--- | :--- | :--- |
| `ContextStore` (`context_store.py`) | Almacén unificado de contexto vivo (`RLock`) | Separa explícitamente `direct_observations`, `inferences` y `unknown_or_unavailable`; cola acotada de `250` eventos con timestamp; redacción `redact_secrets`; cero persistencia de contraseñas ni binarios históricos. |
| `WindowTracker` (`window_tracker.py`) | Seguimiento por eventos y reconciliación Win32 | `SetWinEventHook` (`EVENT_SYSTEM_FOREGROUND`, `MINIMIZESTART/END`, `OBJECT_NAMECHANGE`) en hilo con bomba Win32 limpia (`WM_QUIT`), reconciliación cada `1.5 s`, detección de barra de tareas/Explorador/Inicio y modo de pantalla (`windowed`, `maximized`, `minimized`, `borderless_fullscreen`, `exclusive_fullscreen`) sin inyectar código ni evadir anticheat. |
| `ContinuousVisionService` (`vision_service.py`) | Servicio independiente de visión multi-monitor | Sonda de backends (`mss_gdi` activo; `dxgi_dxcam` y `windows_graphics_capture` detectados honestamente si faltan), captura adaptativa (`0.85 s` activo / `2.4 s` inactivo), marcas `timestamp`/`age_seconds`/`is_stale`, OCR local `Windows.Media.Ocr` bajo demanda y respeto estricto de `paused`, ventanas excluidas y DRM. |
| `BrowserAdapter` (`browser_adapter.py`) | Navegadores Chrome y Edge + perfiles locales | Enumera perfiles desde `Local State` sin leer cookies ni contraseñas; inspecciona ventanas abiertas (`EnumWindows`) y tira de pestañas UIA sin asumir CDP; envuelve texto web en `<untrusted_data>` y detecta inyección (`PromptInjectionGuard`). |
| `SystemTelemetryService` (`system_inventory.py`) | Inventario completo y telemetría cada `1.5 s` | Windows (`winreg` `CurrentVersion`), CPU (`psutil`), GPU/VRAM (`Win32_VideoController`), discos y E/S, adaptadores de red, monitores, batería, software instalado (`winreg` Uninstall) y temperaturas declaradas honestamente `available: false` si el hardware/ACPI no las expone. |
| `AndroidAdapter` (`android_adapter.py`) | Dispositivos y emuladores Android vía ADB | Localiza `adb`, lista `adb devices -l`, consulta `dumpsys window`, `wm size` y Play Store (`pm path com.android.vending`) sin presuponerlo en Windows; `install_apk` / compras escalan a `RiskLevel.R2`. |
| `DesktopController` (`desktop_controller.py` + `windows_control.py`) | Control verificado y prioridad humana | `GetLastInputInfo` (`human_idle_ms`), portapapeles `win32clipboard` (`manage_clipboard` con redacción), `manage_window` ampliado con `move`/`resize`/`close` (`WM_CLOSE` y estado previo/posterior) y protección de ventanas críticas. |
| `PerceptionSupervisor` + `HealthMonitor` (`supervisor.py`) | Supervisión, recuperación y herramientas | Supervisa hilos, detecta saltos de reloj > `15 s` (recuperación tras suspensión), pausa/reanudación/parada de emergencia, reportes p50/p95 y registra `6` herramientas (`72` totales). |

## 3. Esquema de Eventos y Endpoints Loopback (`127.0.0.1:8765`)
- **Bus de eventos (`BoundedEventBus`)**: `perception.focus_changed`, `perception.window_state_changed`, `perception.screen_changed`, `perception.browser_windows_changed`, `perception.state`.
- **Rutas HTTP protegidas (`X-Jarvis-Token`)**:
  - `GET /v1/perception/context` (`refresh_vision`, `with_ocr`, `include_tabs`)
  - `GET /v1/perception/health`
  - `POST /v1/perception/pause` | `POST /v1/perception/resume`
  - `GET /v1/system/inventory` (`include_software`)
  - `GET /v1/android/status`

## 4. Limitaciones Reales Comprobadas en el Entorno
1. **Backends DXGI / WinRT WGC**: `dxcam` y `winsdk` no están instalados en este entorno Python, por lo que `ContinuousVisionService` opera sobre `mss_gdi` (`mss` multi-monitor DPI-aware) y lo declara explícitamente en `vision_backends`.
2. **Sesiones interactivas vs subshells headless**: en subprocesos no interactivos sin estación de escritorio (`Session 0`), Win32 `mss.grab()` y `EnumWindows` no reciben el escritorio físico del usuario (`ScreenShotError` / `0` ventanas); en la sesión de escritorio activa (`jarvis_daemon.py`), ambos operan sobre el escritorio real del usuario.
3. **Sensores térmicos y VRAM integrada**: Windows sin controlador ACPI expuesto devuelve `temperatures.available = false`; Intel UHD Graphics compartida no expone VRAM dedicada CUDA.
4. **Dispositivos Android**: `adb` está disponible en el sistema, pero requiere dispositivo físico con depuración USB o emulador encendido (`adb devices` en estado `device`); nunca se simulan dispositivos ausentes.
