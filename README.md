# Nova Agents

Nova Agents es un asistente de escritorio para Windows. Recibe instrucciones por texto o voz, localiza controles en pantalla y puede guiarte o actuar en aplicaciones autorizadas. Puedes empezar con una consulta local, revisar los permisos y después habilitar las integraciones que necesites.

[Primeros pasos](#primeros-pasos) · [Funciones](#funciones) · [Permisos](#permisos-y-privacidad) · [API y Android](#api-y-android) · [Pruebas](#pruebas-y-diagnóstico) · [Historial de desarrollo](docs/antigravity/nova-agents/README.md)

## Primeros pasos

Usa Windows 10 u 11 y Python 3.12. El [proyecto](pyproject.toml) declara compatibilidad con Python 3.11 y 3.12. Estos comandos de PowerShell parten de la raíz de `jarvis-os` y usan un entorno virtual fuera del repositorio.

```powershell
py -3.12 -m venv ..\nova-agents-venv
..\nova-agents-venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python main.py --offline --doctor
python main.py --offline --prompt "Consulta el estado del hardware"
```

El diagnóstico muestra el modo de trabajo, los proveedores, los dispositivos y las herramientas registradas. La consulta devuelve un objeto JSON con `status`, `response` y `evidence`. Si aparece `awaiting_approval`, la acción sigue pendiente. Para continuar sin activar el entorno en PowerShell, sustituye `python` por `..\nova-agents-venv\Scripts\python.exe`.

**Antes de abrir la interfaz**, revisa [la configuración inicial](configs/defaults.json). Esta copia arranca en modo `operator`, con voz, captura de pantalla y `vision.screen_share_on_startup` habilitadas. La cámara está desactivada.

- La interfaz puede activar el micrófono y autorizar el envío de imágenes al proveedor sin pedir otra confirmación si se cumplen los permisos de sesión. Para desactivar la voz en vivo y el permiso automático de pantalla, cambia `voice.enabled` y `vision.screen_share_on_startup` a `false`.
- Para desactivar también la captura local, cambia `vision.screen_capture_enabled` a `false`.
- Revisa `sandbox.allowed_roots` y limita el acceso a las carpetas necesarias. Esta copia incluye una ruta absoluta del equipo de desarrollo.

Puedes explorar la interfaz con proveedores locales y sin iniciar la API.

```powershell
python main.py --offline --no-api
```

El modo local desactiva la voz en vivo y el envío de pantalla a la nube. La percepción local puede seguir activa. `--offline` filtra proveedores y no sustituye un cortafuegos para herramientas o aplicaciones externas.

## Funciones

| Qué quieres hacer | Cómo hacerlo | Qué comprobar |
|---|---|---|
| Encontrar un control | En modo **Guía**, pide «Señala el botón Guardar». Nova Agents usa controles de Windows, OCR y marcas superpuestas. | La ventana debe estar visible. La escala, los monitores y el tipo de interfaz afectan a la localización. |
| Operar en el escritorio | En modo de acción, pide abrir una aplicación, enfocar una ventana o editar un campo. | La aplicación y el recurso deben estar permitidos. La intervención del usuario puede interrumpir la operación. |
| Dibujar en Paint | Abre un lienzo vacío, selecciona un pincel y pide «Dibuja un reloj en Paint». | `draw_on_canvas` estima los límites del lienzo y comprueba los cambios de imagen. Ver un cambio de píxeles no garantiza que el dibujo sea correcto. |
| Trabajar con el navegador | Consulta la pestaña activa, cambia de pestaña, busca información o analiza una página. | Algunas funciones requieren Chrome y Playwright. Los sitios que exigen inicio de sesión o verificación pueden requerir tu intervención. |
| Consultar archivos y memoria | Busca documentos en las carpetas permitidas, enseña una preferencia o recupera una conversación. | La memoria y el índice de búsqueda se guardan en el equipo. El alcance de archivos depende de la configuración. |
| Analizar datos | Explora tablas, sintetiza fuentes, prueba estrategias históricas o usa la cartera simulada. | Las consultas externas requieren acceso al servicio. La herramienta de órdenes reales informa de que falta un conector de bróker autenticado. |

### Voz y barra flotante

`Ctrl+Espacio` abre la barra con el atajo predeterminado. Desde la bandeja de Windows puedes elegir **Abrir Centro de Mando**. En la entrada de texto de la barra, `Ctrl+D` controla el micrófono, `Ctrl+G` cambia la guía y `Ctrl+R` muestra la última respuesta. Los atajos y algunas preferencias se guardan entre sesiones.

- **Escucha pasiva** limita las respuestas a preguntas y órdenes. Para detener la escucha, silencia el micrófono.
- **Pausa** permite reanudar. **STOP** detiene la tarea. Silenciar la salida de voz es un control independiente.
- **Guía** señala elementos. Para modificar el contenido de una aplicación, cambia al modo de acción y comprueba el destino.

En el Centro de Misión puedes consultar las tareas, las aprobaciones y la telemetría. El orquestador puede dividir una misión en pasos, delegar tareas y ejecutar en paralelo las que sean independientes. La pestaña **Memoria, Aprendizaje y Skills** reúne las funciones de aprendizaje.

Las funciones de reuniones, mensajería y Estudio Flow dependen del navegador, de cuentas autorizadas y de la disponibilidad de cada servicio.

### Anotaciones en pantalla

Abre el menú de la barra flotante, elige **Nueva anotación…**, escribe hasta 220 caracteres y pulsa **Mostrar**. También puedes decir o escribir «Muestra una anotación en pantalla: Revisar el total antes de enviar». Nova Agents muestra el texto sobre la aplicación, sin escribir en ella ni interceptar los clics.

Se requiere permiso de pantalla. Para ubicar cada nota, Nova Agents usa la geometría del monitor, el puntero y los controles conocidos. Si ya dispone de una imagen reciente y autorizada de la ventana, también analiza localmente las zonas con menos contenido. Si una nota tapa algo, pasa el puntero por encima para ocultarla temporalmente.

Puedes mantener hasta 12 anotaciones distintas en la misma ventana. Si falta espacio, Nova Agents retira primero la más antigua para evitar que se superpongan.

Para quitar las marcas de la pantalla, di «Borra las anotaciones», elige **Quitar marcas** en el menú o pulsa `Ctrl+Mayús+C`. También se retiran al cambiar de ventana o activar **STOP**.

## Formas de inicio

| Comando | Uso |
|---|---|
| `python main.py` | Interfaz de escritorio y API local. Según las preferencias guardadas, puede aparecer la barra compacta. |
| `python main.py --compact` | Barra flotante. [Iniciar_NOVA.bat](Iniciar_NOVA.bat) usa este modo con el `pythonw.exe` disponible en el sistema. |
| `python main.py --cli` | Sesión de texto interactiva. Escribe `salir` para finalizar. |
| `python main.py --prompt "Consulta el estado del hardware"` | Una sola misión con salida JSON. |
| `python main.py --no-api` | Interfaz sin servidor HTTP. |
| `python main.py --autostart status` | Consulta el inicio automático. Cambia `status` por `enable` o `disable` para modificarlo. |

La interfaz comprueba si ya hay una instancia de esta copia. `--restart` no cierra otros procesos. Si necesitas cambiar el modo de inicio, sal por completo desde la bandeja y vuelve a abrir la aplicación. Consulta `python main.py --help` para ver las opciones disponibles.

## Permisos y privacidad

En **Permisos y Apps** revisa pantalla, micrófono, archivos, teclado y ratón, navegador y aplicaciones autorizadas. Las preferencias guardadas pueden modificar los valores iniciales. La ejecución de comandos de consola está desactivada de forma predeterminada. Puedes retirar **Compartir pantalla con IA** desde la bandeja durante la sesión.

La [política de ejecución](src/jarvis/security/policy.py) comprueba el alcance y el riesgo de cada herramienta. [permissions.json](configs/permissions.json) define exclusiones, procesos protegidos y la vigencia de las aprobaciones.

| Nivel | Comportamiento |
|---|---|
| `R0` | Lectura dentro del alcance autorizado. |
| `R1` | Acción sujeta al modo y los permisos. En copiloto puede requerir confirmación. |
| `R2` | Requiere aprobación humana para la acción y sus parámetros. Las acciones irreversibles o financieras también pasan por esta comprobación. |
| `R3` | La política bloquea la acción. |

### Proveedores y requisitos opcionales

- [providers.json](configs/providers.json) incluye perfiles para Gemini, servicios compatibles con OpenAI, Anthropic, OpenCode y el planificador local. Anthropic está desactivado por defecto. Los modelos configurados dependen del acceso disponible en cada cuenta.
- Para Gemini Live, Nova Agents consulta `GEMINI_API_KEY` en el [almacén de secretos](src/jarvis/security/secrets.py) o en el entorno del proceso. También necesita un dispositivo de audio disponible y permiso de micrófono. `.env.example` sirve como referencia de nombres. No guardes credenciales en el repositorio.
- La [transcripción local](src/jarvis/voice/stt_worker.py) busca modelos de Faster Whisper ya descargados. Puedes indicar uno mediante `NOVA_WHISPER_MODEL`. Esta función y la conversación en vivo tienen requisitos distintos.
- Para las funciones de navegador que usan Playwright, instala Chrome y ejecuta `python -m pip install playwright` en el entorno virtual. Playwright es opcional y se instala por separado.

## API y Android

La interfaz inicia FastAPI en `127.0.0.1:8765` de forma predeterminada. `JARVIS_API_HOST` y `JARVIS_API_PORT` permiten cambiar la dirección y el puerto. Las [rutas protegidas](src/jarvis/api/routes.py) aceptan `X-Jarvis-Token` o `Authorization: Bearer` con el token local. Puedes consultar `GET /v1/health`, `GET /v1/capabilities` y `GET /v1/permissions`. Trata el token y el historial de conversaciones como datos privados.

El [cliente Android](android/) puede enlazarse manualmente con el escritorio. Para habilitar el puente usa `python main.py --lan-bridge` o [Iniciar_NOVA_Puente_Movil.bat](Iniciar_NOVA_Puente_Movil.bat). El servidor escucha entonces en `0.0.0.0`, en todas las interfaces de red. Úsalo solo en una red de confianza. El botón **Celular** abre el diálogo con la dirección y el token para el teléfono. Para volver al acceso local, cierra la aplicación y reiníciala sin el puente.

El [proyecto móvil](android/app/build.gradle.kts) usa Java 17, `compileSdk 36` y `minSdk 26`. El [script de compilación](scripts/build_android_apk.ps1) requiere Android SDK y genera el paquete de depuración en `dist/`.

## Pruebas y diagnóstico

Instala las dependencias de desarrollo para ejecutar Ruff y pytest. Esta selección comprueba la generación de trazos, la integración con Paint y otras aplicaciones, el enrutamiento de voz y el flujo completo de v115.

```powershell
python -m pip install -r requirements-dev.txt
python -m ruff check src tests main.py
$archivos = (Get-ChildItem -Path .\tests\unit\test_v115_*.py -File).FullName
python -m pytest -q @archivos
```

Las pruebas de v115 simulan ventanas, captura, entradas y dispositivos. Para evaluar un equipo concreto, comprueba el resultado en un lienzo de prueba y revisa el estado en **Telemetría y Auditoría**. El número de herramientas de `--doctor` indica cuántas se registraron al arrancar. Cada integración externa requiere su propia comprobación.

En la [revisión de v115](https://github.com/jhonflo296-pixel/jarvis-os/commit/841b7b40bbe2bbde147dea9219854e0c183cf788), el diagnóstico local con Python 3.12 registró 119 herramientas y 29 especialistas. La selección ampliada de v99 a v115, consentimiento de pantalla, escritorio y transporte de voz pasó 814 pruebas en 61 archivos con Qt en modo `offscreen`.

El [script de pruebas](scripts/test.ps1) ejecuta Ruff y la suite con cobertura. [benchmark_perception.py](scripts/benchmark_perception.py) mide la percepción local. Las mediciones dependen del hardware y de la sesión.

## Datos locales y mantenimiento

Cierra la aplicación antes de hacer una copia de seguridad. Conserva `data/` en un destino privado si necesitas recuperar el historial y las preferencias.

| Ruta | Contenido |
|---|---|
| `data/jarvis.db` | Memoria, conversaciones, misiones y auditoría en SQLite. |
| `data/permissions_state.json` y `data/voice_preferences.json` | Permisos y preferencias de voz. |
| `data/secrets.dpapi` | Secretos protegidos mediante DPAPI de Windows. Una copia puede no ser utilizable desde otra cuenta o equipo. |
| `data/versions/` y `data/paper_trading.json` | Versiones de archivos gestionadas por las herramientas y cartera simulada. |
| `logs/` | Registros locales de ejecución. |

Al reiniciar, el [orquestador](src/jarvis/core/orchestrator.py) revisa las tareas interrumpidas. Comprueba su estado antes de repetir acciones externas. Para retirar la instalación, ejecuta `python main.py --autostart disable`, cierra la aplicación, conserva los datos necesarios y retira la copia local y su entorno virtual.

## Mapa del código

- [Entrada y modos](main.py) · [Inicialización y herramientas registradas](src/jarvis/app.py) · [Planificación](src/jarvis/core/planner.py) · [Ejecución](src/jarvis/execution/)
- [Interfaz](src/jarvis/ui/desktop.py) · [Barra flotante](src/jarvis/ui/skydive_bar.py) · [Voz](src/jarvis/voice/live_session.py) · [Percepción](src/jarvis/perception/) · [Control visual y dibujo](src/jarvis/tools/visual_agent.py)
- [Memoria](src/jarvis/memory/) · [Habilidades y delegación](src/jarvis/agents/hermes.py) · [Investigación, análisis y propuestas de mejora](src/jarvis/intelligence/) · [Pruebas](tests/)

El producto se llama **Nova Agents**. El repositorio conserva el nombre [jarvis-os](https://github.com/jhonflo296-pixel/jarvis-os) y el paquete `jarvis` por compatibilidad. `v115` identifica la serie de pruebas y cambios de escritorio. El [archivo de desarrollo](docs/antigravity/nova-agents/README.md) conserva la conversación histórica y los informes del equipo con los datos sensibles ocultos.
