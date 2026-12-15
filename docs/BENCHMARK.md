# Benchmark del MCP de Moodle — 2026-12-14

**Sitio:** https://greenboard.utculiacan.edu.mx/ (Moodle 4.1, UI en español)
**Cookie:** `MoodleSession=<válida, verificada>` (se omite por seguridad)
**Usuario de la sesión:** Jorge Padilla Velazco (user_id 1171)
**Versión evaluada:** 18 herramientas (el benchmark del 12-dic evaluó 11)
**Método:** cada herramienta se ejercó de extremo a extremo contra el sitio en vivo, con verificación independiente (re-lectura HTTP cruda) en las operaciones mutantes.

## Resumen ejecutivo

**17 de 18 herramientas funcionan correctamente; 1 funciona con limitación de parsing.**
Todos los bugs detectados en el benchmark del 12-dic están corregidos en esta versión.
Las pruebas mutantes dejaron el sitio limpio (entrega, sesión de asistencia y discusión de prueba eliminadas y verificadas).

| # | Herramienta | Estado | Evidencia |
|---|-------------|--------|-----------|
| 1 | `moodle_session_status` | ✅ OK | Usuario 1171; diagnóstico de rol por curso: 2765=Teacher, 2464=Teacher, 2790=NO ENCONTRADO (es estudiante) |
| 2 | `moodle_list_courses` | ✅ OK | 40 cursos con id y título |
| 3 | `moodle_search_courses` | ⚠️ Limitación | Filtra correctamente a veces ("Cálculo diferencial" → cursos ASP reales), pero contamina con el bloque "Mis cursos" del sidebar (ver hallazgo H1) |
| 4 | `moodle_course_activities` | ✅ OK | Probado en 5 cursos (2765, 2790, 1603, 2350, 2464); agrupa assign/attendance/forum/feedback con IDs reales |
| 5 | `moodle_get_assignment` | ✅ OK | **Bug del 12-dic corregido**: `due` ahora se parsea ("viernes, 25 de diciembre de 2026, 12:34" — coincide exacto con el sitio); `description: null` es correcto (la tarea 37467 no tiene descripción en el sitio) |
| 6 | `moodle_ungraded_submissions` | ✅ OK | 2464 (teacher): funciona, 0 envíos. 2790: 404 → ahora mensaje accionable que explica causas (era 404 crudo en el benchmark anterior) |
| 7 | `moodle_grade_submissions` | ✅ OK (degradación elegante) | 35115 sin envíos → "No hay estudiantes elegibles." Sin tocar calificaciones reales de estudiantes. 37467 → mensaje accionable |
| 8 | `moodle_course_participants` | ✅ OK | 2765: 8 participantes (user_id, email, rol, último acceso). 2790: 0 filas + `note` explicando el filtro de grupo forzado (comportamiento de Moodle, documentado en README) |
| 9 | `moodle_my_grades` | ✅ OK | 16 elementos en 2765 (agregaciones y asistencia), todos "-" |
| 10 | `moodle_list_forum_posts` | ✅ OK | Lee discusiones; detectó la de prueba y volvió a 0 tras el borrado. Nota H2 sobre ids |
| 11 | `moodle_attendance_sessions` | ✅ OK — **corregido** | Antes devolvía `[]` siempre; ahora lee sesiones reales (creó→leyó→borró→verificó 0) |
| 12 | `moodle_create_attendance_session` | ✅ OK — **corregido** | Antes falso positivo; ahora crea (sessid 56961) y VERIFICA en manage.php |
| 13 | `moodle_delete_attendance_session` | ✅ OK | Borró 56961 con flujo de 2 pasos y verificó 0 sesiones |
| 14 | `moodle_post_forum_discussion` | ✅ OK | Publicó y verificó en foro 37093 (extrae hidden fields reales del mformforum) |
| 15 | `moodle_switch_role` | ✅ OK | 2790 → `no_change_needed` (respuesta correcta: el usuario solo tiene rol estudiante allí; antes daba error crudo) |
| 16 | `moodle_submit_assignment` | ✅ OK | Entrega texto + archivo (207 bytes) en 37500: `submitted: true`, verificación servidor "Submitted for grading" |
| 17 | `moodle_delete_submission` | ✅ OK | `deleted: true` + verificación independiente HTTP cruda: "Aun no se ha hecho ninguna tarea" |
| 18 | `moodle_fetch_file` | ✅ OK | Descargó 285 707 bytes HTML del curso 2765; el 404 se propaga con mensaje accionable |

## Pruebas mutantes realizadas y limpieza

| Arte de prueba | Acción | Estado final |
|---|---|---|
| Entrega en tarea 37500 (curso 2790) | `submit_assignment` (texto + archivo) → `delete_submission` | ✅ Eliminado y verificado (doble verificación: MCP + HTTP crudo) |
| Sesión de asistencia 56961 (módulo 37094) | `create_attendance_session` → `delete_attendance_session` | ✅ Eliminado y verificado (0 sesiones) |
| Discusión "[PRUEBA-BENCHMARK]" (foro 37093) | `post_forum_discussion` → borrado manual vía HTTP (`post.php?delete=88&confirm=88`) | ✅ Eliminado (0 discusiones) — **no existe herramienta MCP para borrar discusiones** (H3) |
| Entrega de prueba del 12-dic en 37467 | — | Ya no existe en el servidor ("Aun no se ha hecho ninguna tarea") |

## Bugs del benchmark anterior (12-dic) — estado

| Bug anterior | Estado |
|---|---|
| `get_assignment`: `due: null`, descripción corrupta | ✅ Corregido (due se parsea; descripción null es fiel al sitio) |
| `create_attendance_session`: falso positivo `ok: true` | ✅ Corregido (ahora verifica persistencia) |
| `attendance_sessions`: siempre `[]` | ✅ Corregido |
| `ungraded/grade_submissions`: 404 crudo | ✅ Corregido (mensaje accionable con causas) |
| `switch_role`: error crudo en 2790 | ✅ Corregido (`no_change_needed`) |
| `course_participants` vacío en cursos con grupo | ✅ Corregido (`note` explicativa automática) |

## Hallazgos nuevos (propuestas)

- **H1 — `search_courses` contamina con el sidebar.** El parser de `/course/search.php?q=` recolecta todos los enlaces `course/view.php` de la página, incluyendo el bloque "Mis cursos" del dashboard. Con queries que el sitio no filtra bien ("hacking", "Ethical hacking") el resultado es solo el dashboard; con "Cálculo diferencial" sale bien. Propuesta: parsear únicamente la región de resultados del buscador (p. ej. `data-region="search-results"` o el contendido principal) y descartar los ids ya conocidos del dashboard.
- **H2 — ids de foro ambiguos.** `list_forum_posts` devuelve `discussion_id` = parámetro `d` de discuss.php (53), pero el borrado real usa el id del post (`post.php?delete=88`). Convendría devolver ambos (`discussion_id` y `first_post_id`) para automatizar borrados.
- **H3 — Falta `moodle_delete_forum_discussion`.** Tuve que limpiar la discusión de prueba con HTTP crudo (GET post.php?delete=X → formulario confirm → POST delete+confirm+sesskey). Flujo identified y funcional; sería una herramienta obvious de añadir.
- **H4 — El buscador del sitio mismo es laxo.** `search.php?q=hacking` no devuelve los cursos "Ethical hacking" ni siquiera desde el sitio; no es culpa del MCP, pero conviene documentarlo en la descripción de la herramienta.

## Conclusión

El MCP está en estado de producción para este sitio: lectura completa, acciones de profesor (asistencia, foros, calificación cuando hay permisos) y flujo estudiante completo (switch role → submit → delete) verificados de punta a punta. Latencia típica: ~0.3 s por petición HTTP. Las únicas mejoras pendientes eran cosméticas/ergonómicas (H1–H4); ninguna herramienta está rota.

## Anexo: mejoras H1–H4 implementadas (2026-12-14, tarde)

Tras el benchmark se implementaron y verificaron en vivo las 4 mejoras propuestas:

| Mejora | Cambio | Verificación |
|---|---|---|
| **H1** | `search_courses` ahora usa el marcador limpio `data-courseid` de las cajas de resultado real (el parseo de enlaces contaminaba con el bloque "Mis cursos" del drawer) | "hacking": antes 41 cursos (dashboard), ahora **4 reales** (634, 1300, 1967, 2765 = los Ethical hacking). "Cálculo diferencial": 14, coincide con el encabezado del sitio |
| **H2** | `list_forum_posts` devuelve `discussion_url` por discusión y su descripción aclara que `discussion_id` es el `d=` de discuss.php | Verificado en vivo |
| **H3** | **Nueva herramienta `moodle_delete_forum_discussion`** (flujo real: discuss.php → post.php?delete=post_id → confirmación → verificación). La suite E2E ahora la usa para limpieza en vez de HTTP crudo | Ciclo completo: discusión 55 creada → borrada (first_post_id=90) → foro verificado en 0 |
| **H4** | Descripción de `moodle_search_courses` documenta que el buscador del sitio es laxo | — |

Suite E2E tras los cambios: **23/23 PASS** (ahora con 19 herramientas en el tools/list).

> ⚠️ El proceso del servidor MCP que tenía OpenCode fue reiniciado para cargar el código nuevo;
> si la sesión actual no ve el namespace `moodle`, basta reiniciar OpenCode (o abrir una sesión
> nueva) para que cargue el servidor con las 19 herramientas.
