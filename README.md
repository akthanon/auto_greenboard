# auto_greenboard

Servidor **MCP (Model Context Protocol)** para automatizar Moodle vía cookie de sesión.
Está diseñado específicamente para que **otra IA lo use como herramienta** sin batallar con
los "gotchas" clásicos de Moodle (paginación, timestamps de concurrencia, sesskey, etc.).

**19 herramientas** · probado end-to-end contra Moodle 4.1 (`greenboard.utculiacan.edu.mx`)
en diciembre de 2026 (suite E2E: **23/23 PASS**). Ver [`docs/BENCHMARK.md`](docs/BENCHMARK.md).

## Características

- **Un solo archivo Python** — sin dependencias externas (solo stdlib de Python 3.8+).
- **Transporte stdio JSON-RPC 2.0** — compatible con cualquier cliente MCP
  (OpenCode, Claude Desktop, Cline, etc.).
- **Mapeo de errores a mensajes accionables**: HTTP 401/403/404 se traducen a
  explicaciones de qué permiso falta o qué hacer (p. ej. 404 al calificar = no eres
  profesor de ese curso, o tu sesión está en rol estudiante).
- **Resuelve automáticamente los gotchas de Moodle:**

| Gotcha | Qué hace el servidor |
|---|---|
| Paginación de la tabla de calificación (~10 usuarios/página) | Itera `page=0,1,2...` hasta que no hay más filas |
| `grademodified_<id>` (timestamp de concurrencia que cambia en cada guardado) | Lo obtiene fresco antes de cada POST y reintenta ante "modified more recently" |
| `selectedusers` (checkbox requerido; sin él: "No users selected") | Siempre lo incluye |
| `sesskey` (tokens que expiran) | Los extrae de cualquier página autenticada y los renueva ante error |
| Comentarios con HTML | Los escapa automáticamente |
| `lastmodified` (token de concurrencia del envío de estudiante) | Se obtiene fresco de cada formulario `editsubmission` |
| `files_filemanager` (itemid del draft area, cambia en cada carga) | Se extrae del formulario y se usa de forma consistente entre subida y envío |
| Subida de archivos (draftfiles_ajax.php NO tiene upload) | Usa el endpoint real: `repository_ajax.php?action=upload` con `repo_id=5` |
| Rol estudiante vs profesor (cambio por curso y sesión) | `moodle_switch_role` lo cambia y verifica el estado real |
| Fechas de tarea multi-idioma ("Due:" / "Cierre:" / "Apertura:") | `_parse_activity_dates` extrae `dates` de `data-region="activity-dates"` en español e inglés |
| Tabla de participantes vacía en cursos con grupos | `moodle_course_participants` detecta el filtro de grupo forzado y lo explica en `note` |
| Borrado de sesión de asistencia (plugin `mod_attendance`, NO es core) | Flujo real en 2 pasos: POST `action=4` → página de confirmación → POST con `sessionsids` + `confirm=1` |
| Bloque "Mis cursos" contaminando la búsqueda de cursos | `moodle_search_courses` usa el marcador limpio `data-courseid` de las cajas de resultado real |

## Herramientas expuestas (19)

**Diagnóstico y lectura:**

| Herramienta | Descripción |
|---|---|
| `moodle_session_status` | Verifica la cookie, muestra el usuario actual y (con `course_id`) un diagnóstico de rol en ese curso |
| `moodle_list_courses` | Lista los cursos del usuario |
| `moodle_search_courses` | Busca cursos por texto (búsqueda global del sitio) |
| `moodle_course_activities` | Lista tareas/asistencias/foros/quizzes de un curso con sus IDs |
| `moodle_get_assignment` | Lee una tarea: título, fechas (`dates.due`/`dates.opened`), descripción limpia y adjuntos (URLs pluginfile) |
| `moodle_ungraded_submissions` | Lista envíos de una tarea (con paginación automática) |
| `moodle_course_participants` | Lista participantes (usuario, email, rol, grupos, último acceso); diagnostica el filtro de grupo cuando sale vacía |
| `moodle_my_grades` | Lista tus calificaciones en un curso (detecta la columna de calificación vía headers `<th>`) |
| `moodle_list_forum_posts` | Lista las discusiones de un foro (incluye `discussion_url`) |
| `moodle_attendance_sessions` | Lista sesiones de asistencia (distingue tabla vacía vs sin permiso) |

**Acciones de profesor:**

| Herramienta | Descripción |
|---|---|
| `moodle_grade_submissions` | Califica en lote (quick grading) con reintentos |
| `moodle_create_attendance_session` | Crea sesión de asistencia y VERIFICA que quedó persistida |
| `moodle_delete_attendance_session` | Borra una sesión de asistencia (flujo real de confirmación en 2 pasos) |
| `moodle_post_forum_discussion` | Publica una discusión en un foro (extrae los hidden fields del `mformforum` real) |
| `moodle_delete_forum_discussion` | Elimina una discusión del foro (flujo real con verificación) |

**Acciones de estudiante (modo estudiante):**

| Herramienta | Descripción |
|---|---|
| `moodle_switch_role` | Cambia el rol en un curso: `role=5` estudiante, `role=0` volver al rol normal. Si ya tienes tu único rol allí, devuelve `no_change_needed` en vez de error |
| `moodle_submit_assignment` | Envía la entrega con archivos locales o texto en línea (flujo completo automatizado) |
| `moodle_delete_submission` | Elimina LA PROPIA entrega (`action=removesubmission`) y verifica el borrado |
| `moodle_fetch_file` | Descarga una URL autenticada (p. ej. un adjunto) a una ruta local |

## Instalación

Requisitos: **Python 3.8+** (sin pip, sin dependencias externas).

```bash
git clone https://github.com/akthanon/auto_greenboard.git
cd auto_greenboard
cp config.example.json config.json
# Edita config.json con tu URL de Moodle y tu cookie de sesión
python3 moodle_mcp_server.py   # prueba rápida (queda escuchando en stdio)
```

### Configuración

Crea `config.json` (o usa variables de entorno, que tienen prioridad):

```json
{
  "base_url": "https://tu-moodle.edu.mx",
  "session_cookie": "MoodleSession=<TU_COOKIE>",
  "upload_repo_id": 5,
  "max_upload_bytes": 20971520
}
```

O exporta:

```bash
export MOODLE_BASE_URL="https://tu-moodle.edu.mx"
export MOODLE_SESSION="MoodleSession=<TU_COOKIE>"
```

¿Cómoobtengo la cookie `MoodleSession`? Entra a tu Moodle en el navegador →
DevTools (F12) → Application/Almacenamiento → Cookies → copia el valor de
`MoodleSession`. Caduca: si el servidor responde "Sesión no válida", actualiza
el valor y reinicia el servidor MCP.

> ⚠️ `config.json` contiene una cookie de sesión válida: **no lo subas a ningún
> repositorio** (el `.gitignore` ya lo excluye). `upload_repo_id` es el ID de la
> base de datos del repositorio "Subir un archivo" (5 en este sitio; descúbrelo
> con `repository/filepicker.php` si tu sitio difiere).

### Uso con un cliente MCP

**OpenCode** (`~/.config/opencode/opencode.jsonc`):

```jsonc
{
  "mcp": {
    "servers": {
      "moodle": {
        "type": "local",
        "command": ["python3", "/ruta/a/auto_greenboard/moodle_mcp_server.py"]
      }
    }
  }
}
```

**Claude Desktop / Cline** (`claude_desktop_config.json` o equivalente):

```json
{
  "mcpServers": {
    "moodle": {
      "command": "python3",
      "args": ["/ruta/a/auto_greenboard/moodle_mcp_server.py"],
      "environment": { "MOODLE_SESSION": "MoodleSession=<tu_cookie>" }
    }
  }
}
```

### Prueba rápida por CLI (sin cliente MCP)

```bash
printf '%s\n' \
  '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}' \
  '{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}' \
  '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"moodle_list_courses","arguments":{}}}' \
  | python3 moodle_mcp_server.py
```

### Suite E2E

`e2e_test.py` lanza el servidor como subprocess y ejercita las 19 herramientas,
incluidas las mutantes con limpieza (crea y borra sesión de asistencia, entrega
y borra entrega, publica y borra discusión de foro). Edita las constantes del
cabecera (IDs de curso/tarea/foro de TU sitio) antes de correrla:

```bash
python3 e2e_test.py   # esperado: 23/23 PASS en el sitio de referencia
```

## Uso típico: flujo estudiante (bajar tarea → resolver → subir)

1. `moodle_get_assignment` con el `assignment_id` → título, fechas límite
   (`dates.due`), descripción completa y URL de adjuntos (`pluginfile.php/...`).
2. Si hay adjuntos con instrucciones, `moodle_fetch_file` para bajarlos a disco y leerlos.
3. `moodle_switch_role` con `course_id` y `role=5` → la sesión pasa a verse como
   estudiante en ESE curso (necesario para que la tarea muestre "Add submission").
   Si devuelve `no_change_needed`, ya eras estudiante allí: continúa.
4. Genera/resuelve los archivos localmente (esto lo hace la IA que use el servidor).
5. `moodle_submit_assignment` con `assignment_id` y `files=[rutas locales]` → el
   servidor hace todo internamente: formulario fresco (`lastmodified`), subida al
   draft area (`repository_ajax.php?action=upload`) y envío final
   (`action=savesubmission`). Devuelve `submitted: true/false` verificado.
   Nota: si la tarea es de envío SOLO DE ARCHIVOS (sin textarea en línea),
   `text=` dará un error accionable; usa `files=`.
6. `moodle_delete_submission` si necesitas retirar tu entrega (verificado).
7. `moodle_switch_role` con `role=0` → **siempre restaurar el rol normal al terminar.**

### Advertencias del modo estudiante

- El cambio de rol es **por curso y por sesión**: mientras estés en rol estudiante
  de un curso, el usuario real (desde su navegador) también lo verá así, y la
  tabla de calificación de ese curso dará `nopermission` hasta que restaures con `role=0`.
- Solo funcionan en tareas **abiertas** (no vencidas), salvo que el curso permita
  entrega tardía. Una tarea vencida no muestra el formulario de entrega y la
  herramienta lo indica claramente.
- Reenviar una entrega **reemplaza** la anterior (comportamiento estándar de Moodle).

## Notas y limitaciones conocidas

- **Participantes = 0 filas en cursos con modo de grupo:** no es un bug; Moodle
  fuerza el filtro de grupo (`groups:[0]`) a quien no tiene
  `moodle/site:accessallgroups` y no pertenece a ningún grupo.
  `moodle_course_participants` lo detecta y lo explica en `note`.
- **Buscador del sitio laxo:** `/course/search.php` de este Moodle devuelve muy
  pocos resultados para algunas consultas ("hacking" → 4). El servidor ya no
  contamina con el bloque "Mis cursos", pero los resultados reales dependen del
  buscador del sitio; prueba el código del curso (p. ej. "TI9").
- La calificación usa el formulario **quick grading** (`action=quickgrade`). Si una
  tarea tiene rúbrica compleja, el comentario puede requerir otro endpoint.
- `moodle_create_attendance_session` envía los campos reales del formulario
  scrapeado y **verifica** la persistencia re-leyendo `manage.php`. El plugin
  `mod_attendance` NO es core: si el sitio cambia de plugin, el flujo debe remapearse.
- No hay login por usuario/contraseña: se asume cookie de sesión válida (la obtiene
  un humano desde el navegador; si el sitio usa SSO, no es automatizable sin
  credenciales OAuth).

## Documentación adicional

- [`docs/BENCHMARK.md`](docs/BENCHMARK.md) — benchmark completo de funcionalidades
  contra el sitio de referencia (17/18 OK + mejoras H1–H4 implementadas).
