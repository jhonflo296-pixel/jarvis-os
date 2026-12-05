# Modelo de Amenazas (Threat Model) — JARVIS v2.0

## 1. Activos Críticos a Proteger
- Secretos del usuario (`GEMINI_API_KEY`, tokens locales en `SecretStore` DPAPI).
- Integridad del sistema Windows 11, archivos fuera de las raíces autorizadas y sesiones de navegador.
- Control humano sobre acciones irreversibles o externas (`R2`).
- Datos privados del usuario almacenados en SQLite/RAG o capturados por pantalla/micrófono.

## 2. Vectores de Amenaza y Controles Deterministas

| Amenaza | Vector | Mitigación Implementada | Módulo |
| :--- | :--- | :--- | :--- |
| **Prompt Injection Indirecto** | Texto malicioso en archivos, páginas web, OCR o salidas de herramientas ordenando ignorar reglas o enviar secretos. | Envoltura obligatoria `<untrusted_data>`, detección y bloqueo de patrones de secuestro + `AuditEvent`, y `DeterministicPolicyEngine` totalmente aislado del LLM. | `security/policy.py`, `security/sandbox.py` |
| **Escape de Ruta / Symlink / Junction** | Parámetros con `..\`, rutas absolutas fuera de raíces o symlinks/junctions NTFS apuntando a `C:\Windows` o `.ssh`. | Canonicalización con `os.path.realpath`, detección Win32 de `FILE_ATTRIBUTE_REPARSE_POINT` y validación justo antes de leer/escribir. | `security/sandbox.py` |
| **Replay o Mutación de Aprobaciones R2** | Reutilizar un `approval_id` ya consumido, expirado o alterar parámetros tras aprobar. | `ApprovalGrant` vinculado a `task_id` + `tool_name` + `params_sha256` + `expires_at` + bandera atómica `used=True` tras primer uso. | `security/approvals.py`, `security/policy.py` |
| **Fuga de Secretos en Logs / RAG / Repo** | Claves API o tokens volcados en trazas, excepciones o índice vectorial. | Redactor obligatorio `redact_secrets()` en logger, auditoría y errores; exclusión de `.env`/secretos en ingesta RAG; almacenamiento cifrado vía DPAPI (`win32crypt`). | `observability/logging.py`, `security/secrets.py` |
| **Exposición de API Local** | Acceso no autorizado desde red o navegador externo (`CSRF` / procesos locales). | Bind estricto a `127.0.0.1`, token `X-Jarvis-Token` obligatorio, rechazo `401/403` sin credencial y validación de cabecera `Origin`. | `api/authentication.py` |
| **Condiciones de Carrera en Archivos** | Dos misiones concurrentes editando el mismo archivo o sobrescribiendo sin respaldo. | `ResourceLockManager` por ruta canónica + escritura temporal con respaldo previo en `data/versions/` + `os.replace` atómico. | `execution/executor.py`, `tools/files.py` |
| **Captura de Pantallas Sensibles** | Captura de gestores de contraseñas, diálogos UAC o escritorios seguros. | Lista de exclusión por título de ventana/proceso antes de capturar (`KeePass`, `1Password`, `Bitwarden`, `CredentialUIBroker`, `password/contraseña`) y sin retención de audio/vídeo bruto por defecto. | `vision/capture.py` |
