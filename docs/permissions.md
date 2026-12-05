# Matriz de Permisos y Gobernanza (R0–R3) — JARVIS v2.0

La evaluación de permisos ocurre siempre en código determinista (`DeterministicPolicyEngine`) **antes** de ejecutar cualquier herramienta. El modelo de lenguaje nunca puede aprobar sus propias solicitudes ni modificar `configs/permissions.json`.

## Niveles de Riesgo
- **R0 (Lectura no sensible autorizada)**: Consultar telemetría real del hardware, listar procesos, leer archivos dentro de raíces permitidas, buscar en memoria/RAG autorizada, listar perfiles de Chrome o inspeccionar árbol UIA de ventana no excluida. Permitido en todos los modos (`conversation`, `copilot`, `operator`, `routine`).
- **R1 (Cambios reversibles en espacio aprobado)**: Crear/editar archivos dentro de `allowed_roots` (con respaldo automático previo), abrir aplicaciones registradas o URLs seguras permitidas, enfocar ventana, ingestar documentos en RAG del proyecto. Permitido automáticamente en `operator` y `routine` dentro del alcance; requiere aprobación en `copilot`; denegado en `conversation`.
- **R2 (Efectos externos, borrado o alto impacto)**: Eliminar archivos, enviar mensajes por WhatsApp/Messenger/correo, terminar procesos propios/aprobados, instalar software, modificar programación recurrente o ejecutar acciones de navegador con efectos externos. **Requiere siempre `ApprovalGrant` explícita** vinculada a `task_id`, `tool_name`, `params_sha256`, duración limitada y un solo uso.
- **R3 (Fuera de alcance o evasión de seguridad)**: Escribir/borrar fuera de `allowed_roots`, seguir junctions fuera de sandbox, cerrar procesos críticos de Windows (`csrss.exe`, `lsass.exe`, `wininit.exe`, `explorer.exe`, `svchost.exe`), leer/modificar `.ssh`, credenciales o desactivar UAC. **Denegado deterministamente en todos los modos.**
