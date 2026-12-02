# Seguridad y Privacidad — Asistente de Reunión Local

`AsistenteDeReunion` está diseñado bajo el principio de **Privacidad por Diseño (100% local / offline)**: tus grabaciones de audio, transcripciones, glosario personal y minutas ejecutivas permanecen exclusivamente en tu equipo.

---

## 1. Garantía 100% Local y Política de Red

- **Cero telemetría y cero APIs externas:** la aplicación no envía métricas, reportes de uso, audio ni texto a servidores de terceros.
- **Transcripción local:** el reconocimiento de voz (`faster-whisper`) y la detección de voz (`Silero VAD`) se ejecutan íntegramente en CPU/GPU local.
- **LLM local restringido a loopback (`Ollama`):**
  - El agente de análisis (`meeting_agent.py`) valida por defecto que `ollama_url` apunte únicamente a direcciones de loopback (`localhost`, `127.0.0.1` o `::1`).
  - Si `ollama_url` apunta a un host remoto y `allow_remote_ollama` es `false` (valor por defecto), el módulo bloquea cualquier petición saliente y recurre automáticamente al motor heurístico 100% offline.
  - Solo si un usuario avanzado habilita explícitamente `"allow_remote_ollama": true` en su `config.json` local se permitirá conectar a un servidor Ollama externo bajo su propia responsabilidad.

---

## 2. Archivos Locales Sensibles y Borrado Seguro

La aplicación genera o actualiza los siguientes archivos locales que pueden contener información confidencial. **Ninguno de ellos se rastrea en Git:**

| Ruta local | Qué contiene | Cómo eliminarlo |
|---|---|---|
| `reuniones/` | Grabaciones de audio (`.wav`), transcripciones (`.md`, `.txt`) y metadatos sincronizados (`.json`) de cada sesión. | Borra sesiones individuales o la carpeta completa desde el Explorador de Windows o PowerShell (`Remove-Item -Recurse -Force .\reuniones\*`). |
| `config.json` | Preferencias locales, posiciones de ventana y tu **glosario técnico personalizado** (`custom_glossary`). | Elimina `config.json` (la app regenerará valores por defecto seguros al abrirse; consulta `config.example.json` como plantilla). |
| `asistente_reunion.log` (y `.log.1`, `.log.2`) | Eventos técnicos de diagnóstico (rotación automática: máx. 2 MB × 2 respaldos). **Nunca** registra texto transcrito, glosarios ni minutas. | Elimina los archivos `asistente_reunion.log*` con la app cerrada. |

> **Recomendación para sesiones confidenciales:** una vez revisada y archivada tu minuta en un repositorio seguro o gestor documental interno, elimina el archivo `.wav` y la carpeta de la sesión de `reuniones/`, y vacía la Papelera de Reciclaje.

---

## 3. Higiene de Commits y Guardián `pre-commit` (Colaboradores)

Para evitar filtraciones accidentales en el historial de Git:

1. **Nunca subas `config.json`**: usa siempre `config.example.json` para documentar nuevas claves de configuración con valores genéricos y vacíos.
2. **Nunca incluyas rutas personales hardcodeadas** (como nombres de usuario de Windows) en scripts, pruebas o documentación; usa `%USERNAME%` o `os.path.expanduser("~")`.
3. **Validador automático `pre-commit`**:
   - El repositorio incluye `scripts/security_precommit_check.py` y un hook local en `.git/hooks/pre-commit`.
   - Antes de cada commit, el validador bloquea automáticamente:
     - Audios, logs, respaldos y temporales (`*.wav`, `*.mp3`, `*.m4a`, `*.ogg`, `*.flac`, `*.log`, `*.log.*`, `*.bak`, `*.tmp`).
     - Directorios de datos privados (`reuniones/*`, `grabaciones/*`, `transcripciones/*`, `traducciones/*`).
     - Archivos de configuración personal y secretos (`config.json`, `.env`, `.env.*`, `*.pem`, `*.key`).
     - Claves privadas o API keys detectadas dentro del contenido de archivos de texto.
   - Puedes ejecutar el validador manualmente en cualquier momento:
     ```bash
     python scripts/security_precommit_check.py
     ```

---

## 4. Reporte de Vulnerabilidades

Si detectas cualquier fuga potencial de privacidad, exposición de datos en logs o problema de seguridad en este proyecto, evita publicar datos sensibles en issues públicos y repórtalo directamente al mantenedor del repositorio.
