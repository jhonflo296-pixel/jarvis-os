# Architectural Decision Records (ADRs) — JARVIS v2.0

## ADR-001: Memoria Persistente SQLite WAL + FTS5 + Índice Vectorial NumPy vs. Servidor Qdrant Externo
- **Contexto**: El hardware objetivo real verificado es Intel Core i5-1235U con **7.7 GB de RAM utilizables** y sin GPU dedicada. SQLite 3.49.1 compilado con `ENABLE_FTS5` y `NumPy 2.5.5` están disponibles nativamente.
- **Decisión**: Implementar el almacenamiento estructurado, migraciones, historial de preferencias, auditoría, misiones, scheduler y RAG híbrido sobre **SQLite con WAL** (`FTS5` para BM25 + embeddings vectoriales persistidos en BLOB `float32` con búsqueda coseno vectorizada en NumPy y fusión RRF).
- **Consecuencias**: Cero consumo de un demonio vectorial externo en reposo, respaldo atómico de un solo archivo (`data/jarvis.db`), transacciones ACID para borrado completo de documentos y chunks sin huérfanos, y portabilidad total sin Docker ni servicios extra.

## ADR-002: Aislamiento de Datos Externos y Motor de Políticas Fuera del LLM
- **Contexto**: Los textos de pantalla, archivos locales, resultados de herramientas y páginas web pueden contener prompt injection.
- **Decisión**: Todas las observaciones externas se envuelven en `<untrusted_data source="...">...</untrusted_data>` y pasan por `PromptInjectionGuard`. La autorización `R0–R3` y la validación de rutas (`PathSandbox`) viven exclusivamente en código Python determinista.
- **Consecuencias**: Ningún texto externo ni alucinación del modelo puede ampliar permisos ni ejecutar acciones `R2`/`R3` sin aprobación humana criptográficamente ligada por `params_sha256` y `task_id`.

## ADR-003: SecretStore sobre Windows DPAPI (`win32crypt`) y API Local Loopback Autenticada
- **Contexto**: No deben almacenarse API keys ni tokens en repositorio, logs o texto plano en disco.
- **Decisión**: Cifrar secretos en `data/secrets.dpapi` mediante `win32crypt.CryptProtectData` vinculado al usuario actual de Windows, redactar cualquier patrón secreto en logging/auditoría y proteger el servidor FastAPI con bind `127.0.0.1` + token `X-Jarvis-Token` + validación de `Origin`.
- **Consecuencias**: Cumple principio de mínimo privilegio en Windows 11 single-user sin requerir gestores externos.
