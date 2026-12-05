# Arquitectura de JARVIS v2.0 (Advanced Autonomous Operator)

## 1. Visión General Hexagonal
JARVIS v2.0 separa estrictamente **Interfaz / API**, **Núcleo de Aplicación**, **Contratos de Dominio**, **Seguridad Determinista** y **Adaptadores de Infraestructura**:

```
  [PySide6 Desktop / Orbe 3D]   [CLI / --doctor]   [FastAPI Loopback + Bearer Token]
               \                      |                      /
                +---------------------+---------------------+
                                      |
                         [Orchestrator & Supervisor]
             (percibir -> comprender -> planificar DAG -> evaluar permisos
                   -> ejecutar -> observar -> verificar -> corregir -> informar)
            /           |               |                 |              \
     [PolicyEngine] [ModelRouter] [ResourceLocks] [Scheduler/Rules] [EventBus]
        R0 - R3      CircuitBreaker   Por ruta/app     SQLite WAL       Acotado
            \           |               |                 |              /
  [Security Sandbox] [Providers]   [Windows/Files]  [Memory + RAG]  [Voice / Vision]
   DPAPI / Redact     Gemini/Local  UIA/psutil/Chrome  FTS5 + NumPy   STT/TTS + mss
```

## 2. Flujo Cognitivo Verificable
1. **Percibir**: Refresca `WorldFact`s críticos con timestamp, fuente y TTL (ventana activa, hardware real, memoria relevante, estado de red/proveedores).
2. **Comprender**: Clasifica intención, sensibilidad (`public` / `workspace` / `private`) y modo operativo (`conversation`, `copilot`, `operator`, `routine`).
3. **Planificar**: Genera un `Plan` DAG acíclico con precondiciones, postcondiciones y presupuestos (`max_steps`, `max_retries`, `deadline_s`).
4. **Evaluar Permisos (Determinista)**: `DeterministicPolicyEngine` evalúa cada `ToolRequest` fuera del LLM (`R0..R3`). Si es `R2` (o `R1` en modo `copilot`), emite `ApprovalRequest` ligada a `task_id`, `tool_name`, `params_sha256` y expiración.
5. **Ejecutar**: `Executor` adquiere lock sobre recurso compartido (`ResourceLockManager`), comprueba `CancellationToken` y ejecuta mediante herramienta tipada con timeout.
6. **Observar y Verificar**: Todo contenido externo (archivos, páginas, OCR) se encapsula en `<untrusted_data>`. Un verificador independiente comprueba el resultado real (`verified=True/False`); nunca se confunde la respuesta del modelo con evidencia de ejecución.
7. **Corregir e Informar**: Si falla un paso recuperable, replanifica de forma acotada (máx. 2 intentos); si el usuario pulsa `STOP`, cancela pendientes y procesos hijos propios y reporta estado exacto.
