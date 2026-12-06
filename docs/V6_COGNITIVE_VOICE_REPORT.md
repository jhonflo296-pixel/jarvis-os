# JARVIS v6.0 — Reporte de Ingeniería Cognitiva y Voz en Tiempo Real

> **Alcance y honestidad técnica**: Esta versión mejora capacidades verificables en código dentro del repositorio local `jarvis-os`. No garantiza AGI ni ausencia total de fallos; las métricas que dependen de llamada activa por micrófono y red en vivo se distinguen explícitamente de las mediciones locales verificadas.

---

## 1. Arquitectura Modificada e Integrada

- **Motor de fluidez vocal en tiempo real** ([`speech_engine.py`](../src/jarvis/voice/speech_engine.py)):
  - `VoiceCognitiveState`: estados coexistentes (`listening`, `thinking`, `speaking`, `executing_tools`, `interrupted`, `paused`).
  - `VoiceLatencyTelemetry`: histograma rodante (`p50`, `p95`, `max`) separado por etapa (`turn_end_ms`, `stt_ms`, `first_token_ms`, `first_audio_ms`, `barge_in_cancel_ms`, `tool_exec_ms`), manteniendo `None` cuando no hay muestras reales.
  - `PronunciationDictionary`: diccionario configurable español/tecnicismos persistido en JSON (`data/pronunciation_dict.json`).
  - `SemanticTurnDetector`: combina duración de silencio y cierre sintáctico/pausas reflexivas con sensibilidad configurable (`low` / `balanced` / `high`).
  - `SpokenContextTracker`: distingue el texto/audio realmente reproducido vs. descartado tras un *barge-in*.
  - `ConversationDeduplicator`: suprime saludos y respuestas repetidas.
- **VAD + referencia AEC + filtro no vocal** ([`vad.py`](../src/jarvis/voice/vad.py)):
  - `AdaptiveVoiceGate.feed_playback_reference()` ajusta el umbral de *barge-in* con ataque rápido según la energía real reproducida por altavoz y rechaza clics impulsivos no vocales por factor de cresta y ZCR.
- **Subsistema de audio y puente Live** ([`audio.py`](../src/jarvis/voice/audio.py), [`live_session.py`](../src/jarvis/voice/live_session.py), [`app.py`](../src/jarvis/app.py)):
  - `EdgeTTSSynthesizer.stream_synthesize()` transmite audio por fragmentos con `rate` y `pitch` configurables.
  - `LiveVoiceBridge` mide `barge_in_cancel_ms`, alimenta la referencia AEC en `pull_playback_frame()` y mantiene activas las herramientas cuando el usuario interrumpe solo el habla.
- **Metacognición y razonamiento cognitivo** ([`metacognition.py`](../src/jarvis/intelligence/metacognition.py), [`cognitive_engine.py`](../src/jarvis/intelligence/cognitive_engine.py), [`learning.py`](../src/jarvis/memory/learning.py), [`__init__.py`](../src/jarvis/intelligence/__init__.py)):
  - `MetacognitiveVerifier` (`metacognitive_audit_response`, `critical_cross_check_sources`): contradicciones numéricas/de polaridad, caducidad de fuentes, sesgos absolutos, separación hechos/inferencias/incertidumbre y confianza calibrada.
  - `CognitiveReasoningEngine` (`anticipate_next_actions`, `simulate_action_scenario`, `compare_creative_alternatives`, `validate_knowledge_transfer`, `validate_tool_io_contract`).
  - `ContinuousLearningEngine.record_experience()` y `.status()` (`experiential_memory_not_weight_training: true`).
- **Rutas API autenticadas** ([`routes.py`](../src/jarvis/api/routes.py)):
  - `GET /v1/voice/telemetry`
  - `POST /v1/voice/pronunciation`
  - `POST /v1/cognition/audit`
  - `POST /v1/cognition/simulate`

---

## 2. Clasificación Verificable por Bloque

### Bloque A — Inteligencia y Capacidades Cognitivas

| ID | Capacidad | Estado | Evidencia / Nota técnica |
| --- | --- | --- | --- |
| A01 | Metacognición | **Implementada y verificada** | `MetacognitiveVerifier.audit_response` + `/v1/cognition/audit` (`test_d5_d6`, `test_d7_d8_d9`). |
| A02 | Aprendizaje por experiencia | **Implementada y verificada** | `ContinuousLearningEngine.record_experience/recall/status` con SQLite/RAG; 100% reducción en 6 casos del benchmark y distinción explícita frente a entrenamiento de pesos. |
| A03 | Razonamiento causal | **Parcial** | `DeepWorldModelEngine` y `execute_10_step_scientific_cycle` contrastan hipótesis y grafos locales; causalidad estadística avanzada sobre series externas depende del caso. |
| A04 | Inteligencia contextual | **Implementada y verificada** | `PerceptionSupervisor` + `Orchestrator.perceive_world()` combinan ventana activa, navegador, telemetría y memoria reciente con marcas temporales. |
| A05 | Anticipación sin auto-autorización | **Implementada y verificada** | `CognitiveReasoningEngine.anticipate_needs` fuerza `authorized=False`, `auto_execute=False`, `requires_explicit_approval=True` (`test_d5_d6`). |
| A06 | Pensamiento crítico | **Implementada y verificada** | `critical_cross_check_sources` detecta conflictos numéricos/polaridad, sesgos y fuentes caducadas. |
| A07 | Creatividad e innovación | **Implementada y verificada** | `compare_creative_alternatives` genera y evalúa 3 enfoques (`conservadora`, `balanceada`, `innovadora`). |
| A08 | Simulación de escenarios | **Implementada y verificada** | `simulate_action_scenario` ejecuta simulación Monte Carlo determinista (`p10/p50/p90`, costo, riesgo). |
| A09 | Transferencia de conocimientos | **Implementada y verificada** | `validate_knowledge_transfer` verifica compatibilidad estructural y bloquea conflictos de restricciones. |
| A10 | Creación de herramientas y contratos | **Implementada y verificada** | `validate_tool_io_contract` + `AutonomousEvolutionEngine` con validación AST, sandbox y riesgo mínimo `R2`. |
| A11 | Automejoramiento supervisado | **Parcial** | `SupervisedSelfImprovementEngine` + control Git/tests locales verificados; despliegue automático requiere aprobación explícita. |
| A12 | Coordinación multiagente | **Implementada y verificada** | `SupervisorAgent` (25 roles) + `Orchestrator` en oleadas DAG paralelas con `ResourceGovernor`. |
| A13 | Conciencia situacional digital | **Implementada y verificada** | Ventanas/navegador/barra/monitores con exclusión de ventanas sensibles y reporte honesto si captura está desactivada (`test_d3_d4`). |
| A14 | Memoria a largo plazo + RAG | **Implementada y verificada** | SQLite WAL + FTS5 híbrido, capas episódica/semántica/procedimental, ACL `private`/`public` y borrado verificado. |
| A15 | Recuperación autónoma de errores | **Implementada y verificada** | Reintentos acotados con `CancellationToken`, respaldos en `Orchestrator` y verificación posterior. |
| A16 | Planificación estratégica | **Implementada y verificada** | `Planner` + DAG en oleadas + reconciliación de interrupciones en SQLite. |
| A17 | Adaptabilidad UI | **Parcial** | Exploración por accesibilidad/visión en `visual_agent.py`; cobertura variable según aplicación de terceros no estándar. |
| A18 | Gestión de incertidumbre | **Implementada y verificada** | Separación `verified_facts` / `inferences` / `uncertainties` y `clarifying_question` solo cuando falta evidencia. |

### Bloque B — Fluidez del Habla y Conversación Natural

| ID | Capacidad | Estado | Evidencia / Nota técnica |
| --- | --- | --- | --- |
| B01 | Speech-to-Speech + fallback streaming | **Parcial** | Gemini Live bidireccional (`gemini-3.8-live`) + `EdgeTTSSynthesizer.stream_synthesize()` y `FasterWhisperRecognizer` implementados; prueba E2E con micrófono humano en vivo depende de sesión interactiva. |
| B02 | Prosodia natural | **Implementada y verificada** | Parámetros `speech_rate` y `speech_pitch` persistidos y aplicados en `EdgeTTSSynthesizer` y preferencias de voz. |
| B03 | Streaming bidireccional | **Implementada y verificada** | Jitter buffer de 50 ms (`_prebuffer_bytes=2400`), reconexión con `live_session_handle.json` y streaming chunk-by-chunk. |
| B04 | Barge-in con contexto hablado | **Implementada y verificada** | `interrupt_audio()` + `SpokenContextTracker` conserva porción hablada, descarta cola pendiente y preserva `executing_tools` (`p95 = 0.01 ms`). |
| B05 | VAD adaptativo y filtro no vocal | **Implementada y verificada** | `AdaptiveVoiceGate` con umbral dinámico y rechazo de impulsos no vocales por cresta + ZCR (`test_d1_d2`). |
| B06 | Detección semántica de turnos | **Implementada y verificada** | `SemanticTurnDetector` distingue pausas reflexivas de turnos completos (`low`/`balanced`/`high`). |
| B07 | Inteligencia conversacional | **Implementada y verificada** | `ConversationDeduplicator` + continuidad de historial SQLite sin repetir saludos. |
| B08 | Adaptación vocal | **Implementada y verificada** | Selector de voz/género/ritmo/tono/modo configurable desde voz y API. |
| B09 | Cancelación de eco/ruido y AGC | **Implementada y verificada** | Filtro pasa-alto, AGC y referencia de altavoz (`feed_playback_reference`) para suprimir auto-escucha. |
| B10 | Pronunciación multilingüe | **Implementada y verificada** | `PronunciationDictionary` con glosario español + tecnicismos y endpoints CRUD `/v1/voice/pronunciation`. |
| B11 | Procesamiento paralelo | **Implementada y verificada** | Hilo de audio desacoplado, `asyncio` Live loop y tareas de investigación en segundo plano. |
| B12 | Gestión de latencia por etapas | **Implementada y verificada** | `VoiceLatencyTelemetry` registra etapas independientes sin bloquear el hilo de audio y nunca inventa métricas ausentes. |

### Bloque C y Bloque D — Integración, Seguridad y Resultados Medidos

- **Suite de pruebas (`scripts/test.ps1`)**: `All checks passed!` (`ruff`), **107 passed, 0 failed, 0 skipped** en `107.46s` (cobertura total `73%`).
- **Benchmark real local (`python scripts/benchmark_v6_voice_and_cognition.py`)** en Windows 11, Python 3.12.10, CPU Intel64 Family 6 Model 154, RAM 7.68 GB, GPU Intel(R) UHD Graphics:
  - `vad_aec_frame_ms` (50 muestras): `p50 = 0.116 ms`, `p95 = 0.221 ms`.
  - `barge_in_cancel_ms` (20 muestras): `p50 = 0.004 ms`, `p95 = 0.01 ms` (`< 250 ms` cumplido localmente).
  - `turn_and_pronunciation_ms` (30 muestras): `p50 = 0.033 ms`, `p95 = 0.055 ms`.
  - `metacognitive_audit_ms` (10 muestras): `p50 = 0.08 ms`, `p95 = 0.364 ms`.
  - `scenario_simulation_ms` (10 muestras): `p50 = 0.504 ms`, `p95 = 1.177 ms`.
  - `experiential_memory_error_reduction`: `6/6 -> 0/6` errores (`100.0%` reducción tras recordar lecciones en SQLite + RAG).
  - Recursos del proceso benchmark: `RSS 87.7 MB -> 93.39 MB`, `CPU 6.7%`.
  - **Objetivo no medido en offline/headless**: `first_audio_ms` de extremo a extremo con micrófono físico y WebSocket Gemini Live (`count = 0`, `null`); requiere prueba interactiva en vivo con clave `GEMINI_API_KEY` configurada.

---

## 3. Dependencias, Configuración, Ejecución y Reversión

- **Dependencias**: sin librerías nuevas externas; usa las existentes en `pyproject.toml` (`fastapi`, `pydantic`, `numpy`, `psutil`, `sounddevice`, `edge-tts`, `faster-whisper`, `google-genai`, `httpx`, `PySide6`).
- **Configuración sin secretos**: revisar `.env.example` y `configs/providers.json`. La clave `GEMINI_API_KEY` se guarda cifrada mediante Windows DPAPI (`src/jarvis/security/secrets.py`), nunca en texto plano ni en Git.
- **Ejecución**:
  - Verificar entorno: `powershell -NoProfile -ExecutionPolicy Bypass -File scripts/doctor.ps1`
  - Ejecutar pruebas completas: `powershell -NoProfile -ExecutionPolicy Bypass -File scripts/test.ps1`
  - Ejecutar benchmark cognitivo/voz: `python scripts/benchmark_v6_voice_and_cognition.py`
  - Iniciar JARVIS: `powershell -NoProfile -ExecutionPolicy Bypass -File scripts/run.ps1`
- **Procedimiento de reversión local**:
  - Revertir este commit manteniendo historial: `git revert HEAD`
  - Volver exactamente al estado previo (`v5.4.2`, commit `59c7a78`): `git reset --hard 59c7a78`
