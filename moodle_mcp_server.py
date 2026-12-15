#!/usr/bin/env python3
"""
Moodle MCP Server (stdio JSON-RPC 2.0)
=======================================
Servidor MCP de propósito general para Moodle basado en cookie de sesión.
Diseñado para que OTRA IA lo use como herramienta sin batallar.

Gotchas de Moodle que este servidor resuelve automáticamente:
1. PAGINACIÓN: la tabla de calificación muestra ~10 usuarios por página
   (page=0,1,2...). Siempre se iteran TODAS las páginas.
2. grademodified_<id>: timestamp de concurrencia. CAMBIA en cada guardado.
   Se obtiene fresco inmediatamente antes de cada POST. Si Moodle responde
   "someone has modified one or more records more recently", se reintenta.
3. selectedusers: el quickgrade falla con "No users selected" si no se
   envía el checkbox de cada usuario. Se envía siempre.
4. sesskey: se extrae automáticamente de cualquier página autenticada y
   se invalida/renueva ante errores de sesión.
5. Comentarios HTML-escapeados para evitar romper el formulario.
6. IDIOMA: las páginas pueden venir en es_mx o en inglés. El parsing de
   fechas de tarea maneja ambas ("Due:"/"Cierre:", "Opened:"/"Apertura:").
7. ERRORES HTTP: 401/403/404 se mapean a mensajes accionables (permisos
   de rol) en vez de propagar el error crudo.

MODO ESTUDIANTE (envío de tareas):
- Cambiar a rol estudiante: GET /course/switchrole.php?id=<curso>&switchrole=5&sesskey=...
  (5 = rol estudiante; 0 = volver al rol normal). El cambio es POR CURSO y
  afecta la sesión del usuario: mientras estés en rol estudiante de un curso,
  la tabla de calificación de ese curso dará nopermission.
- Flujo de entrega (todo automatizado en moodle_submit_assignment):
  a) POST /mod/assign/view.php id=<tarea>&action=editsubmission → formulario
     con lastmodified (token de concurrencia) y files_filemanager (itemid del
     draft area; CAMBIA en cada carga del formulario).
  b) Subir archivos: multipart POST /repository/repository_ajax.php?action=upload
     con repo_id=5 ("Subir un archivo"), itemid, ctx_id, sesskey, savepath=/.
     (draftfiles_ajax.php NO tiene caso upload; el upload real es repository_ajax.)
  c) POST final /mod/assign/view.php con action=savesubmission + todos los
     campos hidden del formulario + files_filemanager=<mismo itemid>.
  d) Verificar re-leyendo la vista de la tarea ("Submitted for grading").
- Borrar la propia entrega: moodle_delete_submission (action=removesubmission,
  dos pasos: removesubmissionconfirm → removesubmission).

ASISTENCIA (attendance):
- manage.php?id=X lista las sesiones (tabla sessions_manage_table); cada fila
  trae su checkbox sessid[] (ID real). Las fechas se muestran como
  "Sun 20 Dec 2026" / "10AM - 11:30AM" (NO dd/mm/yyyy).
- Crear sesión: POST /mod/attendance/sessions.php {id, action=1, sesskey} →
  MForm "Add session" → enviar como navegador (hidden + checked + selects)
  con submitbutton="Add". create_attendance_session VERIFICA que la sesión
  quedó re-leyendo manage.php (nunca más falsos positivos).
- Borrar sesión: POST sessions.php {id, sessid[], action=4, sesskey}.

Uso:
    python3 moodle_mcp_server.py
Config (en orden de prioridad):
    - env MOODLE_SESSION / MOODLE_BASE_URL
    - ./config.json  {"base_url": "...", "session_cookie": "..."}
    - ~/.moodle_mcp/config.json
"""

import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

# ---------------------------------------------------------------- config ----

def load_config():
    cfg = {"base_url": "", "session_cookie": ""}
    for path in (
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json"),
        os.path.expanduser("~/.moodle_mcp/config.json"),
    ):
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            cfg.update({k: v for k, v in data.items() if v})
            break
        except (OSError, ValueError):
            continue
    cfg["session_cookie"] = os.environ.get("MOODLE_SESSION", cfg["session_cookie"])
    cfg["base_url"] = os.environ.get("MOODLE_BASE_URL", cfg["base_url"]).rstrip("/")
    return cfg

CONFIG = load_config()

UA = "Mozilla/5.0 (X11; Linux x86_64) moodle-mcp/1.0"


class MoodleError(Exception):
    pass


# --------------------------------------------------------------- client ----

class MoodleClient:
    def __init__(self, cfg):
        self.cfg = cfg
        self.base = cfg["base_url"]
        self.cookie = cfg["session_cookie"]
        self.sesskey = None
        self._sesskey_cache_ts = 0

    # -- low level -----------------------------------------------------
    def _headers(self, extra=None):
        h = {
            "Cookie": self.cookie,
            "User-Agent": UA,
            "Accept-Language": "es",
        }
        if extra:
            h.update(extra)
        return h

    @staticmethod
    def _http_hint(status, url):
        """Mensaje accionable para errores HTTP (benchmark: mapear 403/404 a
        'falta permiso X' en vez de error crudo)."""
        if status in (401,):
            return ("HTTP 401: sesión no válida/expirada. Actualiza la cookie "
                    "MoodleSession en config.json.")
        if status in (403, 404):
            return ("HTTP %d: el recurso no existe O tu rol actual no tiene permiso "
                    "para verlo. Causas típicas: (a) la sesión está en rol "
                    "estudiante de ese curso (restaura con moodle_switch_role "
                    "role=0), (b) no eres docente/manager en ese curso "
                    "(verifica con moodle_course_participants), (c) el ID es "
                    "incorrecto. URL: %s" % (status, url))
        return "HTTP %d: %s" % (status, url)

    def get(self, path, params=None, timeout=45):
        url = self.base + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers=self._headers())
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            raise MoodleError(self._http_hint(e.code, url)) from None

    def post(self, path, fields, timeout=45):
        url = self.base + path
        body = urllib.parse.urlencode(fields, doseq=True).encode()
        req = urllib.request.Request(url, data=body, headers=self._headers({
            "Content-Type": "application/x-www-form-urlencoded",
            "X-Requested-With": "XMLHttpRequest",
            "Referer": self.base + "/",
        }))
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            raise MoodleError(self._http_hint(e.code, url)) from None

    # -- session -------------------------------------------------------
    def ensure_sesskey(self, force=False):
        """Extrae el sesskey de una página autenticada cualquiera."""
        if self.sesskey and not force and time.time() - self._sesskey_cache_ts < 600:
            return self.sesskey
        page = self.get("/my/")
        m = re.search(r'"sesskey"\s*:\s*"([A-Za-z0-9]+)"', page)
        if not m:
            raise MoodleError(
                "Sesión inválida o expirada: no se encontró sesskey. "
                "Actualiza MOODLE_SESSION con una cookie MoodleSession vigente."
            )
        self.sesskey = m.group(1)
        self._sesskey_cache_ts = time.time()
        return self.sesskey

    def whoami(self, course_id=None):
        page = self.get("/user/profile.php")
        m = re.search(r'"sesskey"\s*:\s*"([A-Za-z0-9]+)"', page)
        name = re.search(r"<title>([^<]*)</title>", page)
        userid = re.search(r'data-userid="(\d+)"', page)
        result = {
            "ok": True,
            "base_url": self.base,
            "user_id": userid.group(1) if userid else None,
            "page_title": name.group(1).strip() if name else None,
        }
        if course_id:
            # Diagnóstico de rol en un curso (benchmark D.16): evita los 404
            # crudos al calificar — aquí se ve ANTEMANO si el usuario puede.
            info = {"course_id": course_id}
            try:
                cpage = self.get("/course/view.php", {"id": course_id})
                bm = re.search(r'<body[^>]*class="([^"]*)"', cpage)
                info["switched_role_active"] = bool(
                    bm and "userswitchedrole" in bm.group(1))
                parts = self.course_participants(course_id)
                mine = [p for p in parts.get("participants", [])
                        if str(p.get("user_id")) == str(result.get("user_id"))]
                info["your_role_in_course"] = mine[0].get("role") if mine else "NO ENCONTRADO"
            except MoodleError as e:
                info["error"] = str(e)
            result["course_diagnostic"] = info
        return result

    # -- courses ---------------------------------------------------------
    def list_courses(self):
        page = self.get("/my/")
        courses = {}
        for m in re.finditer(
            r'href="[^"]*course/view\.php\?id=(\d+)[^"]*"[^>]*>([^<]{3,120})</a>',
            page,
        ):
            cid, title = m.group(1), html.unescape(m.group(2)).strip()
            if title and cid not in courses:
                courses[cid] = title
        # some courses link with nested markup; also grab from aria/labels
        for m in re.finditer(
            r'course/view\.php\?id=(\d+)"[^>]*aria-label="([^"]+)"', page
        ):
            cid = m.group(1)
            if cid not in courses:
                courses[cid] = html.unescape(m.group(2)).strip()
        return [
            {"id": cid, "title": title}
            for cid, title in sorted(courses.items(), key=lambda kv: kv[1].lower())
        ]

    def course_activities(self, course_id):
        page = self.get("/course/view.php", {"id": course_id})
        acts = {}
        patterns = {
            "assignment": r'mod/assign/view\.php\?id=(\d+)',
            "attendance": r'mod/attendance/view\.php\?id=(\d+)',
            "forum": r'mod/forum/view\.php\?id=(\d+)',
            "quiz": r'mod/quiz/view\.php\?id=(\d+)',
            "feedback": r'mod/feedback/view\.php\?id=(\d+)',
        }
        title_m = re.search(r"<title>([^<]*)</title>", page)
        course_title = (
            title_m.group(1).replace("Course: ", "").replace("Curso: ", "").strip()
            if title_m else None
        )
        for kind, pat in patterns.items():
            ids = sorted({m.group(1) for m in re.finditer(pat, page)})
            if ids:
                acts[kind] = ids
        return {"course_id": course_id, "course_title": course_title, "activities": acts}

    # -- grading table (con paginación) -----------------------------------
    def grading_rows(self, assign_id):
        """Devuelve TODAS las filas de la tabla de calificación (todas las páginas)."""
        rows = {}
        page = 0
        while page < 200:  # límite de seguridad
            params = {"id": assign_id, "action": "grading", "page": page}
            html_text = self.get("/mod/assign/view.php", params)
            if "Log in to the site" in html_text[:3000] or "login-form" in html_text[:5000]:
                raise MoodleError("Sesión expirada (redirigido a login).")
            if re.search(r"<title>\s*Error\s*</title>", html_text):
                raise MoodleError(
                    "Moodle respondió 'Error' (nopermission) al abrir la tabla de "
                    "calificación. ¿La sesión está en rol estudiante para este curso? "
                    "Restaura el rol con moodle_switch_role(course_id, role=0).")
            found = re.findall(
                r'<tr class="user(\d+)"[^>]*>(.*?)</tr>', html_text, re.S
            )
            if not found:
                break
            for uid, row in found:
                name_m = re.search(
                    r'<a href="[^"]*user/view\.php[^"]*"[^>]*>([^<]+)</a>', row
                )
                email_m = re.search(r"([\w.+-]+@[\w.-]+)", row)
                grademod_m = re.search(
                    r'name="grademodified_%s"[^>]*value="([^"]*)"' % uid, row
                )
                attempt_m = re.search(
                    r'name="gradeattempt_%s"[^>]*value="([^"]*)"' % uid, row
                )
                grade_m = re.search(
                    r'name="quickgrade_%s"[^>]*value="([^"]*)"' % uid, row
                )
                status = "no_submission"
                if "submissionstatussubmitted" in row:
                    status = "submitted"
                graded = "submissiongraded" in row
                late = "latesubmission" in row
                rows[uid] = {
                    "user_id": uid,
                    "name": html.unescape(name_m.group(1)).strip() if name_m else None,
                    "email": email_m.group(1) if email_m else None,
                    "status": status,
                    "graded": graded,
                    "late": late,
                    "grade": grade_m.group(1) if grade_m else None,
                    "grademodified": grademod_m.group(1) if grademod_m else "",
                    "gradeattempt": attempt_m.group(1) if attempt_m else "0",
                    "page": page,
                }
            page += 1
        return list(rows.values())

    def grade_submissions(self, assign_id, grade, comment, user_ids=None,
                          only_ungraded=True, max_retries=3):
        """
        Califica usando quick grading. Obtiene grademodified FRESCO y
        reintenta ante errores de concurrencia. user_ids=None + only_ungraded
        califica a todos los que enviaron y no están calificados.
        """
        rows = self.grading_rows(assign_id)
        wanted = [r for r in rows if str(r["user_id"]) in set(map(str, user_ids))] \
            if user_ids else rows
        if only_ungraded and not user_ids:
            wanted = [r for r in wanted
                      if r["status"] == "submitted" and not r["graded"]]
        elif user_ids:
            wanted = [r for r in wanted if r["status"] == "submitted"]

        if not wanted:
            return {"graded": [], "message": "No hay estudiantes elegibles."}

        safe_comment = html.escape(comment or "")
        last_err = None
        for attempt in range(max_retries):
            params = {
                "id": assign_id,
                "action": "quickgrade",
                "lastpage": "",
                "sesskey": self.ensure_sesskey(),
                "_qf__mod_assign_quick_grading_form": "1",
                "quickgrading": "1",
            }
            # NOTE: repeatable field name "selectedusers" — sin él Moodle
            # responde "No users selected".
            for r in wanted:
                uid = r["user_id"]
                params_list = None  # urlencode con lista manual abajo
            # construir body manualmente para permitir selectedusers repetido
            from urllib.parse import quote
            parts = [
                ("id", assign_id), ("action", "quickgrade"), ("lastpage", ""),
                ("sesskey", params["sesskey"]),
                ("_qf__mod_assign_quick_grading_form", "1"),
                ("quickgrading", "1"),
            ]
            for r in wanted:
                uid = r["user_id"]
                parts.append(("selectedusers", uid))
                parts.append(("grademodified_%s" % uid, r["grademodified"]))
                parts.append(("gradeattempt_%s" % uid, r["gradeattempt"] or "0"))
                parts.append(("quickgrade_%s" % uid, str(grade)))
                parts.append(("quickgrade_comments_%s" % uid, safe_comment))
            body = "&".join("%s=%s" % (k, quote(str(v))) for k, v in parts)
            try:
                resp = self.post("/mod/assign/view.php", None) if False else self._raw_post(body)
            except MoodleError as e:
                last_err = str(e)
                self.ensure_sesskey(force=True)
                time.sleep(1.0 * (attempt + 1))
                continue
            if "No users selected" in resp:
                last_err = "No users selected"
                time.sleep(0.5)
                continue
            if "were not saved" in resp and "more recently" in resp:
                last_err = "conflicto de concurrencia (grademodified)"
                time.sleep(1.0 * (attempt + 1))
                continue
            # éxito: verificar estado real re-leyendo la tabla
            time.sleep(0.5)
            fresh = {r["user_id"]: r for r in self.grading_rows(assign_id)}
            graded_ok, failed = [], []
            for r in wanted:
                f = fresh.get(r["user_id"])
                if f and f["graded"] and f["grade"] is not None:
                    graded_ok.append({
                        "user_id": r["user_id"], "name": r["name"],
                        "grade": f["grade"],
                    })
                else:
                    failed.append({"user_id": r["user_id"], "name": r["name"]})
            return {
                "requested": len(wanted),
                "graded": graded_ok,
                "failed": failed,
                "message": "OK" if not failed else "algunos fallaron",
            }
        raise MoodleError("No se pudo guardar después de %d intentos: %s"
                         % (max_retries, last_err))

    def _raw_post(self, body):
        url = self.base + "/mod/assign/view.php"
        req = urllib.request.Request(url, data=body.encode(), headers=self._headers({
            "Content-Type": "application/x-www-form-urlencoded",
            "X-Requested-With": "XMLHttpRequest",
        }))
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.read().decode("utf-8", errors="replace")

    # -- attendance -------------------------------------------------------
    def _parse_manage_sessions(self, page):
        """Parsea las filas de la tabla de gestión (sessions_manage_table).

        FIX (benchmark): el parser anterior buscaba fechas dd/mm/yyyy que nunca
        aparecen; la tabla real muestra p.ej. "Sun 20 Dec 2026" + "10AM -
        11:30AM" y cada fila trae su checkbox sessid[] (el ID real de sesión).
        Devuelve None si no hay tabla (sin permiso de gestión).
        """
        i = page.find("sessions_manage_table")
        if i == -1:
            return None
        sess = []
        for row in re.findall(r"<tr[^>]*>(.*?)</tr>", page[i:], re.S):
            sm = (re.search(r'class="attendancesesscheckbox"[^>]*value="(\d+)"', row)
                  or re.search(r'value="(\d+)"[^>]*name="sessid\[\]"', row))
            if not sm:
                continue
            cells = {}
            for cm in re.finditer(r'<td class="cell c(\d+)[^"]*"[^>]*>(.*?)</td>',
                                  row, re.S):
                cells[int(cm.group(1))] = self._strip_tags(cm.group(2))
            sess.append({
                "sessid": sm.group(1),
                "date": cells.get(1),
                "time": cells.get(2),
                "type": cells.get(3),
                "description": cells.get(4),
            })
        return sess

    def attendance_sessions(self, attendance_id):
        page = self.get("/mod/attendance/manage.php", {"id": attendance_id})
        sess = self._parse_manage_sessions(page)
        if sess is None:
            raise MoodleError(
                "manage.php?id=%s no mostró la tabla de gestión: el usuario no "
                "tiene permiso de gestión en ese módulo (o fue redirigido a la "
                "vista de reporte). Verifica tu rol en el curso del módulo."
                % attendance_id)
        return {"attendance_id": attendance_id, "total": len(sess),
                "sessions": sess,
                "note": ("El módulo no tiene sesiones aún (tabla vacía). Crea una "
                         "con moodle_create_attendance_session." if not sess else None)}

    def _browser_form_fields(self, frag):
        """Simula el envío de un MForm como lo haría un navegador: hidden siempre,
        checkbox/radio solo si están checked y NO disabled, select con la option
        selected (o la primera), text con su value actual."""
        fields = {}
        for im in re.finditer(r'<input\b[^>]*>', frag):
            tag = im.group(0)
            nm = re.search(r'name="([^"]+)"', tag)
            if not nm:
                continue
            name = nm.group(1)
            if name == "scrollpos":
                continue
            ty_m = re.search(r'type="([^"]+)"', tag)
            ty = ty_m.group(1) if ty_m else "text"
            val_m = re.search(r'value="([^"]*)"', tag)
            val = html.unescape(val_m.group(1)) if val_m else ""
            if ty == "hidden":
                fields[name] = val
            elif ty in ("checkbox", "radio"):
                if "checked" in tag and "disabled" not in tag:
                    fields[name] = val or "1"
        for sm in re.finditer(r'<select[^>]*name="([^"]+)"[^>]*>(.*?)</select>',
                              frag, re.S):
            name, body = sm.group(1), sm.group(2)
            sel = (re.search(r'<option[^>]*value="([^"]*)"[^>]*\bselected', body)
                   or re.search(r'<option[^>]*\bselected[^>]*value="([^"]*)"', body)
                   or re.search(r'<option[^>]*value="([^"]*)"', body))
            if sel:
                fields[name] = sel.group(1)
        return fields

    def create_attendance_session(self, attendance_id, date, start_time,
                                   end_time, description="", days=None):
        """Crea una sesión de asistencia y VERIFICA que quedó persistida.

        FIX (benchmark): la versión anterior devolvía ok:true siempre (heurística
        rota) y no persistía nada. Flujo real mapeado empíricamente (attendance
        37094): POST sessions.php {id, action=1, sesskey} → MForm "Add session"
        → rellenar como navegador + sobrescribir fecha/hora/descripción →
        submitbutton="Add" → verificar re-leyendo manage.php (debe crecer el
        nº de sesiones).
        """
        sesskey = self.ensure_sesskey()
        # 0) estado ANTES (para verificación honesta)
        before = self._parse_manage_sessions(
            self.get("/mod/attendance/manage.php", {"id": attendance_id}))
        if before is None:
            raise MoodleError(
                "Sin permiso de gestión en el módulo %s (manage.php no muestra la "
                "tabla). No se puede crear la sesión." % attendance_id)
        before_ids = {s["sessid"] for s in before}
        # 1) formulario de agregar sesión
        form_page = self.post("/mod/attendance/sessions.php",
                              {"id": attendance_id, "action": "1",
                               "sesskey": sesskey})
        m = re.search(r'<form[^>]*id="mform[^"]*"[^>]*>', form_page)
        if not m:
            raise MoodleError(
                "No se encontró el formulario 'Add session' del módulo %s "
                "(¿permisos?). Fragmento: %s"
                % (attendance_id, self._strip_tags(form_page)[:200]))
        end = form_page.find("</form>", m.start())
        frag = form_page[m.start():end if end != -1 else len(form_page)]
        fields = self._browser_form_fields(frag)
        # 2) sobrescribir fecha / hora / descripción
        try:
            y, mo, d = date.split("-")
        except ValueError:
            raise MoodleError("date debe ser YYYY-MM-DD (recibido: %r)" % date)
        fields["sessiondate[year]"] = y
        fields["sessiondate[month]"] = mo
        fields["sessiondate[day]"] = d
        sh, smi = start_time.split(":")
        eh, emi = end_time.split(":")
        fields["sestime[starthour]"] = sh
        fields["sestime[startminute]"] = smi
        fields["sestime[endhour]"] = eh
        fields["sestime[endminute]"] = emi
        if description:
            fields["sdescription[text]"] = description
        if days:
            for day in days:
                if ('name="sdays[%s]"' % day) in frag:
                    fields["sdays[%s]" % day] = "1"
        # submitbutton real del formulario (p.ej. "Add")
        sb = re.search(r'name="submitbutton"[^>]*value="([^"]*)"', frag)
        fields["submitbutton"] = html.unescape(sb.group(1)) if sb else "Add"
        # 3) envío
        self.post("/mod/attendance/sessions.php", fields)
        # 4) verificación honesta: ¿creció la tabla?
        time.sleep(0.5)
        after = self._parse_manage_sessions(
            self.get("/mod/attendance/manage.php", {"id": attendance_id}))
        if after is None:
            return {"ok": False, "error": "manage.php dejó de mostrar la tabla tras el envío."}
        new = [s for s in after if s["sessid"] not in before_ids]
        if new:
            return {"ok": True, "created": new, "total_sessions": len(after),
                    "message": ("Sesión creada y VERIFICADA en manage.php "
                                "(sessid=%s)." % new[0]["sessid"])}
        return {"ok": False,
                "error": ("El POST respondió pero la sesión NO apareció en "
                          "manage.php (formulario rechazado por validación). "
                          "total_sessions=%d" % len(after))}

    def delete_attendance_session(self, attendance_id, sessid):
        """Elimina una sesión de asistencia (flujo real del plugin mod_attendance).

        FIX (benchmark): el contrato real (verificado leyendo el fuente del
        plugin danmarsden/moodle-mod_attendance sessions.php) es en DOS pasos:
        1) POST {id, action=4, sessid[], sesskey} → página de CONFIRMACIÓN
           (no borra nada todavía);
        2) POST {id, action=4, sessionsids=<ids _ unidos>, confirm=1,
           sesskey} → borrado real + redirect a manage.php.
        La versión anterior solo hacía el paso 1 y reportaba "no elimina".
        Obtiene los sessid con moodle_attendance_sessions.
        """
        sesskey = self.ensure_sesskey()
        # Paso 1: solicitud de borrado → página de confirmación
        confirm_page = self.post("/mod/attendance/sessions.php",
                                 {"id": attendance_id, "action": "4",
                                  "sessid[]": str(sessid),
                                  "sesskey": sesskey})
        # Paso 2: extraer los hidden fields del botón "Continue" y enviarlos
        i = confirm_page.find(">Continue</button>")
        if i == -1:
            i = confirm_page.find(">Continuar</button>")
        if i == -1:
            raise MoodleError(
                "El borrado de la sesión %s no mostró la página de "
                "confirmación esperada (¿permisos?)." % sessid)
        fs = confirm_page.rfind("<form", 0, i)
        fe = confirm_page.find("</form>", i)
        if fs == -1 or fe == -1:
            raise MoodleError("No se encontró el formulario de confirmación "
                             "para la sesión %s." % sessid)
        data = self._hidden_fields(confirm_page[fs:fe])
        data.setdefault("sesskey", sesskey)
        self.post("/mod/attendance/sessions.php", data)
        time.sleep(0.5)
        after = self._parse_manage_sessions(
            self.get("/mod/attendance/manage.php", {"id": attendance_id}))
        gone = after is not None and all(s["sessid"] != str(sessid) for s in after)
        return {"ok": gone, "sessid": str(sessid),
                "total_sessions": len(after) if after is not None else None,
                "message": "Sesión eliminada y verificada." if gone else
                           "La sesión SIGUE en la tabla; revisa permisos/ID."}

    # -- modo estudiante: cambio de rol -----------------------------------
    def switch_role(self, course_id, role):
        """role=5 → vista de estudiante; role=0 → volver al rol real (profesor).

        El cambio es por curso y por sesión. Requiere el permiso
        moodle/role:switchroles en ese curso.

        FIX (benchmark): si el usuario YA es estudiante en el curso (p. ej.
        2790), switchrole no tiene efecto y el body no lleva
        'userswitchedrole' — eso NO es un error: se devuelve ok con
        explicación en vez de un HTTPError crudo.
        """
        sesskey = self.ensure_sesskey()
        self.get("/course/switchrole.php",
                 {"id": course_id, "switchrole": role, "sesskey": sesskey})
        # verificar el estado real leyendo la página del curso
        page = self.get("/course/view.php", {"id": course_id})
        m = re.search(r'<body[^>]*class="([^"]*)"', page)
        switched = bool(m and "userswitchedrole" in m.group(1))
        if role == 0:
            if switched:
                raise MoodleError(
                    "No se pudo restaurar el rol normal en el curso %s "
                    "(la sesión sigue en rol cambiado)." % course_id)
            return {"course_id": course_id, "role": 0, "switched": False,
                    "message": "Rol normal restaurado en el curso %s" % course_id}
        if switched:
            return {"course_id": course_id, "role": role, "switched": True,
                    "message": "Ahora ves el curso %s como rol %d" % (course_id, role)}
        # No cambió: ¿es porque el usuario ya está en su único rol allí
        # (p. ej. ya es ESTUDIANTE en 2790)? La página switchrole=-1
        # ("Cambiar rol a...") renderiza UN formulario POST por cada rol
        # conmutable; si no hay ninguno, no hay a qué cambiarse y la vista
        # actual ya es la del rol real del usuario. (El fallback anterior vía
        # course_participants falla en cursos con groupmode != NOGROUPS porque
        # Moodle filtra la tabla por grupo y devuelve 0 filas.)
        try:
            picker = self.get("/course/switchrole.php",
                              {"id": course_id, "switchrole": -1})
            n_switchable = len(re.findall(
                r'<form method="post" action="[^"]*switchrole\.php"', picker))
        except MoodleError:
            n_switchable = 0
        if n_switchable == 0:
            return {"course_id": course_id, "role": role, "switched": False,
                    "no_change_needed": True,
                    "message": ("El usuario ya tiene su único rol en el curso "
                                "%s (no hay roles conmutables: falta el permiso "
                                "moodle/role:switchroles o ya ves el curso con el "
                                "rol correcto). No hace falta ningún cambio."
                                % course_id)}
        raise MoodleError(
            "No se pudo cambiar el rol en el curso %s (falta el permiso "
            "moodle/role:switchroles, la cookie expiró, o el rol %d no está "
            "permitido en ese curso)." % (course_id, role))

    def _hidden_fields(self, form_html):
        """Extrae TODOS los <input type=hidden> de un formulario Moodle."""
        hidden = {}
        for m in re.finditer(r'<input[^>]*type="hidden"[^>]*>', form_html):
            tag = m.group(0)
            nm = re.search(r'name="([^"]+)"', tag)
            vl = re.search(r'value="([^"]*)"', tag)
            if nm and nm.group(1) != "scrollpos":
                hidden[html.unescape(nm.group(1))] = \
                    html.unescape(vl.group(1) if vl else "")
        return hidden

    def _strip_tags(self, fragment):
        text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", fragment,
                      flags=re.S | re.I)
        text = re.sub(r"<[^>]+>", " ", text)
        return re.sub(r"\s+", " ", html.unescape(text)).strip()

    def _extract_div(self, html_text, css_class):
        """Devuelve el texto interno del primer div con esa clase (balancea anidación).

        FIX (benchmark): el regex debe capturar la etiqueta COMPLETA
        (<(/?)div\\b[^>]*>) para que m.end() incluya el '>' de cierre; con
        r"<(/?)div\\b" el fragmento terminaba en '</div' sin '>' y ese resto
        sobrevivia al strip (descripción corrupta = "</div").
        """
        i = html_text.find('class="%s"' % css_class)
        if i == -1:
            return None
        start = html_text.rfind("<div", 0, i)
        if start == -1:
            return None
        depth = 0
        for m in re.finditer(r"<(/?)div\b[^>]*>", html_text[start:], re.I):
            if m.group(1) == "":
                depth += 1
            else:
                depth -= 1
                if depth == 0:
                    inner = html_text[start:start + m.end()]
                    text = self._strip_tags(inner)
                    return text if text else None
        return None

    # etiquetas de fecha reconocidas (es/en) → clave canónica
    _DATE_LABELS = {
        "due": "due", "cierre": "due", "deadline": "due",
        "fecha límite": "due", "fecha limite": "due",
        "fecha de entrega": "due", "entrega": "due",
        "opened": "opened", "apertura": "opened", "inicio": "opened",
        "open": "opened", "disponible desde": "opened",
        "cut-off date": "cutoff", "cut off": "cutoff", "cutoff": "cutoff",
        "fecha de corte": "cutoff", "corte": "cutoff",
    }

    def _parse_activity_dates(self, page):
        """Extrae el bloque data-region='activity-dates' → {clave: valor}.

        FIX (benchmark): la fecha límite NO siempre viene como <strong>Due:</strong>;
        en sitios en español viene como <strong>Cierre:</strong> dentro de
        data-region="activity-dates". Se mapean ambas.
        """
        out = {}
        m = re.search(r'data-region="activity-dates"(.*?)(?=<div class="activity-description"|<div id="region-main"|$)',
                      page, re.S)
        frag = m.group(1) if m else page[:0]
        for sm in re.finditer(r"<strong>([^<:]{1,40}):</strong>\s*([^<]+)", frag):
            label = sm.group(1).strip().lower().rstrip(":").strip()
            value = sm.group(2).strip()
            key = self._DATE_LABELS.get(label)
            if key is None:
                for canon, pat in self._DATE_LABELS.items():
                    if canon in label:
                        key = pat
                        break
            key = key or label or "unknown"
            if key not in out:
                out[key] = value
        return out

    def assignment_info(self, assignment_id):
        """Describe una tarea desde la perspectiva actual de la sesión."""
        page = self.get("/mod/assign/view.php", {"id": assignment_id})
        if "Log in to the site" in page[:3000]:
            raise MoodleError("Sesión expirada (redirigido a login).")
        title_m = re.search(r"<title>([^<]*)</title>", page)
        title = html.unescape(title_m.group(1)).strip() if title_m else None
        body_m = re.search(r'<body[^>]*class="([^"]*)"', page)
        switched = bool(body_m and "userswitchedrole" in body_m.group(1))
        course_id = None
        if body_m:
            cm = re.search(r"\bcourse-(\d+)\b", body_m.group(1))
            if cm:
                course_id = cm.group(1)
        if course_id is None:
            cm = re.search(r'course/view\.php\?id=(\d+)', page)
            course_id = cm.group(1) if cm else None
        dates = self._parse_activity_dates(page)
        due = dates.get("due")
        desc = self._extract_div(page, "activity-description")
        attachments = []
        seen = set()
        for m in re.finditer(
                r'<a[^>]*href="([^"]*pluginfile[^"]*introattachment[^"]*)"[^>]*>(.*?)</a>',
                page, re.S):
            url, label = m.group(1), self._strip_tags(m.group(2))
            name = label or url.rsplit("/", 1)[-1]
            if url not in seen:
                seen.add(url)
                attachments.append({"name": name, "url": url})
        hints = {
            "add_submission_button": "Add submission" in page or
                                      "editsubmission" in page,
            "submission_status_block": "Submission status" in page,
            "viewing_as_switched_role": switched,
        }
        return {
            "assignment_id": assignment_id,
            "title": title,
            "course_id": course_id,
            "due": due,
            "dates": dates,
            "description": desc,
            "attachments": attachments,
            "hints": hints,
            "view_url": self.base + "/mod/assign/view.php?id=" + str(assignment_id),
        }

    # -- modo estudiante: subida multipart de archivos -----------------------
    def _multipart(self, path, fields, file_field, filename, data, timeout=120):
        boundary = "--------moodleMcpBoundary9f3a7c1d5e"
        parts = []
        for k, v in fields.items():
            parts.append(("--" + boundary).encode())
            parts.append(('Content-Disposition: form-data; name="%s"' % k).encode())
            parts.append(b"")
            parts.append(str(v).encode("utf-8"))
        parts.append(("--" + boundary).encode())
        parts.append(('Content-Disposition: form-data; name="%s"; filename="%s"'
                      % (file_field, filename)).encode("utf-8"))
        parts.append(b"Content-Type: application/octet-stream")
        parts.append(b"")
        parts.append(data)
        parts.append(("--" + boundary + "--").encode())
        body = b"\r\n".join(parts)
        req = urllib.request.Request(self.base + path, data=body, headers=self._headers({
            "Content-Type": "multipart/form-data; boundary=" + boundary,
        }))
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", errors="replace")

    def upload_draft_file(self, filepath, itemid, ctx_id, title=None,
                          maxbytes=None, repo_id=None):
        """Sube un archivo local al draft area del usuario (repositorio 'upload').

        repo_id por defecto 5 en este sitio ("Subir un archivo");ajústalo con
        la clave upload_repo_id en config.json si cambia.
        """
        if maxbytes is None:
            maxbytes = self.cfg.get("max_upload_bytes", 20971520)
        if repo_id is None:
            repo_id = self.cfg.get("upload_repo_id", 5)
        with open(filepath, "rb") as fh:
            data = fh.read()
        title = title or os.path.basename(filepath)
        fields = {
            "repo_id": repo_id,
            "sesskey": self.ensure_sesskey(),
            "itemid": itemid,
            "ctx_id": ctx_id,
            "savepath": "/",
            "env": "filemanager",
            "maxbytes": maxbytes,
            "areamaxbytes": -1,
            "title": title,
        }
        resp = self._multipart("/repository/repository_ajax.php?action=upload",
                               fields, "repo_upload_file", title, data)
        try:
            j = json.loads(resp)
        except ValueError:
            raise MoodleError("Respuesta inesperada del upload: %s" % resp[:300])
        if isinstance(j, dict) and j.get("error"):
            raise MoodleError("Upload falló: %s (errorcode=%s)"
                             % (j.get("error"), j.get("errorcode")))
        return {"name": title, "bytes": len(data),
                "url": j.get("url") if isinstance(j, dict) else None}

    def submit_assignment(self, assignment_id, files=None, text=None):
        """Envía (o reenvía) la entrega de una tarea como estudiante.

        Flujo completo: formulario fresco (lastmodified + itemid del draft
        area) → subir archivos → POST action=savesubmission → verificación.
        """
        sesskey = self.ensure_sesskey()
        last_err = None
        for _attempt in range(2):
            # 1) formulario de edición fresco: lastmodified + itemid
            form_html = self.post("/mod/assign/view.php",
                                  {"id": assignment_id,
                                   "action": "editsubmission",
                                   "sesskey": sesskey})
            if "_qf__mod_assign_submission_form" not in form_html:
                snippet = self._strip_tags(form_html)[:400]
                raise MoodleError(
                    "La tarea %s no mostró el formulario de entrega "
                    "(¿cerrada o vencida?). Página: %s" % (assignment_id, snippet))
            hidden = self._hidden_fields(form_html)
            itemid = hidden.get("files_filemanager")
            ctx_id = hidden.get("context")
            if not itemid:
                raise MoodleError("El formulario no expuso files_filemanager (itemid).")
            # 2) subir archivos al draft area (mismo itemid que usaremos al enviar)
            uploaded = []
            for fpath in files or []:
                uploaded.append(self.upload_draft_file(fpath, itemid, ctx_id))
            # 3) texto en línea (si el formulario tiene textarea)
            fields = dict(hidden)
            fields["sesskey"] = sesskey
            fields["submitbutton"] = "Save changes"
            if text is not None:
                ta = re.search(r'<textarea[^>]*name="([^"]+)"', form_html)
                if ta:
                    fields[ta.group(1)] = text
                elif not uploaded:
                    raise MoodleError(
                        "La tarea %s no acepta texto en línea (su formulario no "
                        "tiene textarea): envía con files=[...] en su lugar."
                        % assignment_id)
            # 4) envío final
            resp = self.post("/mod/assign/view.php", fields)
            if "existing submission data" in resp:
                last_err = "conflicto de concurrencia (lastmodified)"
                time.sleep(1.0)
                continue
            # 5) verificación: re-leer la vista de la tarea
            time.sleep(0.5)
            view = self.get("/mod/assign/view.php", {"id": assignment_id})
            submitted = ("Submitted for grading" in view or
                         "submissionstatussubmitted" in view)
            err_box = re.search(
                r'class="[^"]*(?:alert-danger|errormessage)[^"]*"[^>]*>(.*?)</div>',
                view, re.S)
            return {
                "assignment_id": assignment_id,
                "submitted": submitted,
                "files_uploaded": uploaded,
                "itemid_used": itemid,
                "ctx_id": ctx_id,
                "verification": self._strip_tags(view)[:300] if not submitted else
                                "Submitted for grading",
                "error_box": self._strip_tags(err_box.group(1))[:200] if err_box else None,
            }
        raise MoodleError("No se pudo enviar después de 2 intentos: %s" % last_err)

    def fetch_file(self, url, save_path):
        """Descarga una URL autenticada (p. ej. pluginfile.php) a una ruta local."""
        if url.startswith("/"):
            url = self.base + url
        elif not url.startswith("http"):
            url = self.base + "/" + url
        req = urllib.request.Request(url, headers=self._headers())
        try:
            with urllib.request.urlopen(req, timeout=180) as resp:
                data = resp.read()
        except urllib.error.HTTPError as e:
            raise MoodleError(self._http_hint(e.code, url)) from None
        save_path = os.path.abspath(save_path)
        os.makedirs(os.path.dirname(save_path), exist_ok=True)
        with open(save_path, "wb") as fh:
            fh.write(data)
        return {"saved": save_path, "bytes": len(data)}

    # -- borrado de entrega propia (modo estudiante) --------------------------
    def delete_submission(self, assignment_id):
        """Elimina LA PROPIA entrega de una tarea (action=removesubmission).

        FIX (benchmark C.11): el benchmark dejó una entrega de prueba que solo
        se podía borrar por UI. Flujo mapeado empíricamente:
        1. Vista de la tarea (como estudiante) → form con
           action=removesubmissionconfirm ("Quitar envío"/"Remove submission").
        2. POST action=removesubmissionconfirm → página de confirmación.
        3. POST action=removesubmission (+userid, sesskey) → 303.
        4. Verificación: re-leer la vista; ya no debe existir
           removesubmissionconfirm y debe aparecer "Add submission".

        Requiere estar en rol estudiante del curso (moodle_switch_role role=5).
        """
        sesskey = self.ensure_sesskey()
        page = self.get("/mod/assign/view.php", {"id": assignment_id})
        if "removesubmissionconfirm" not in page:
            raise MoodleError(
                "La tarea %s no muestra 'Quitar envío/Remove submission': no hay "
                "entrega propia que eliminar, o la sesión NO está en rol estudiante "
                "de ese curso (usa moodle_switch_role role=5 primero)."
                % assignment_id)
        # paso 1: abrir confirmación
        confirm = self.post("/mod/assign/view.php",
                            {"id": assignment_id,
                             "action": "removesubmissionconfirm",
                             "sesskey": sesskey})
        # paso 2: extraer los campos del form action=removesubmission (valor
        # EXACTO, sin confundir con removesubmissionconfirm) y enviarlos
        m = re.search(r'value="removesubmission"', confirm)
        if not m:
            raise MoodleError(
                "La página de confirmación no expuso action=removesubmission: %s"
                % self._strip_tags(confirm)[:200])
        # buscar el <form> que contiene ese input
        fstart = confirm.rfind("<form", 0, m.start())
        fend = confirm.find("</form>", m.start())
        frag = confirm[fstart:fend] if fstart != -1 and fend != -1 else confirm
        hidden = self._hidden_fields(frag)
        hidden["sesskey"] = sesskey
        hidden.setdefault("id", str(assignment_id))
        hidden["action"] = "removesubmission"
        self.post("/mod/assign/view.php", hidden)
        # paso 3: verificación
        time.sleep(0.5)
        view = self.get("/mod/assign/view.php", {"id": assignment_id})
        removed = ("removesubmissionconfirm" not in view)
        can_add = ("Add submission" in view or "editsubmission" in view or
                   "Agregar envío" in view or "No submissions" in view or
                   "No hay envíos" in view or "Adding a new submission" in view)
        return {"assignment_id": assignment_id, "deleted": removed,
                "add_submission_available": can_add,
                "message": ("Entrega eliminada y verificada." if removed else
                            "NO se pudo verificar el borrado; revisa la UI.")}

    # -- participantes / búsqueda / calificaciones / foros --------------------
    def course_participants(self, course_id, role_filter=None, max_pages=40):
        """Lista los participantes de un curso (usuario, email, rol, grupos,
        último acceso). Útil para diagnosticar permisos (benchmark B.9).

        DIAGNÓSTICO (cursos DAC y similares): cuando el curso usa un modo de
        grupo distinto de "sin grupos", Moodle fuerza un filtro de grupo para
        quien no tiene moodle/site:accessallgroups (los estudiantes no lo
        tienen). Si el usuario no pertenece a ningún grupo, el filtro queda en
        el grupo inexistente [0] y la tabla sale vacía — comportamiento del
        servidor Moodle, no del MCP. Se detecta y se explica en "note".
        """
        out = {}
        page = 0
        filters_json = None
        while page < max_pages:
            html_text = self.get("/user/index.php",
                                 {"id": course_id, "page": page, "perpage": "500"})
            if filters_json is None:
                fm = re.search(r'data-table-filters="([^"]*)"', html_text)
                if fm:
                    try:
                        filters_json = json.loads(html.unescape(fm.group(1)))
                    except ValueError:
                        filters_json = None
            rows = re.findall(r"<tr[^>]*>(.*?)</tr>", html_text, re.S)
            found = 0
            for row in rows:
                um = re.search(r'user/(?:view|profile)\.php\?[^"]*id=(\d+)', row)
                if not um:
                    continue
                uid = um.group(1)
                nm = re.search(
                    r'user/(?:view|profile)\.php[^"]*"[^>]*>(?:<img[^>]*>)?\s*([^<]+)<',
                    row)
                cells = {}
                for cm in re.finditer(r'<td class="cell c(\d+)[^"]*"[^>]*>(.*?)</td>',
                                      row, re.S):
                    cells[int(cm.group(1))] = self._strip_tags(cm.group(2))
                found += 1
                if uid not in out:
                    out[uid] = {
                        "user_id": uid,
                        "name": html.unescape(nm.group(1)).strip() if nm else None,
                        "email": cells.get(2),
                        "role": cells.get(3),
                        "groups": cells.get(4),
                        "last_access": cells.get(5),
                    }
            if not found:
                break
            page += 1
        parts = list(out.values())
        if role_filter:
            rf = str(role_filter).lower()
            parts = [p for p in parts if rf in (p.get("role") or "").lower()]
        result = {"course_id": course_id, "total": len(parts),
                  "participants": parts}
        if not out:
            gfilt = ((filters_json or {}).get("filters") or {}).get("groups")
            if gfilt and [str(v) for v in (gfilt.get("values") or [])] == ["0"]:
                result["note"] = (
                    "Moodle filtró la tabla por grupo (groups:[0]): el curso usa "
                    "un modo de grupo y tu rol aquí no tiene "
                    "moodle/site:accessallgroups ni perteneces a un grupo, así "
                    "que el servidor devuelve 0 filas. Es comportamiento esperado "
                    "de Moodle (no un error del MCP). Para ver participantes usa "
                    "un curso donde seas profesor/editor, o pide a un admin que "
                    "asigne un grupo.")
            else:
                result["note"] = (
                    "No se encontró ningún participante visible. Verifica estar "
                    "inscrito en el curso con un rol que permita ver "
                    "participantes; en cursos donde eres profesor la tabla "
                    "server-rendered funciona (p. ej. 2753).")
        elif not parts and role_filter:
            result["note"] = ("El filtro de rol %r descartó los %d participante(s) "
                              "encontrados; consulta sin role_filter." %
                              (role_filter, len(out)))
        return result

    def search_courses(self, query, limit=40):
        """Búsqueda global de cursos (/course/search.php?q=).

        H1: la página del buscador incluye además el bloque de navegación
        "Mis cursos" (drawer + blocks), cuyos enlaces course/view.php
        contaminaban el parseo ingenuo. El marcador limpio de los resultados
        reales es el atributo ``data-courseid`` de cada coursebox de
        resultado. Si el sitio cambia y ese marcador desaparece, se hace
        fallback al parseo de enlaces con una note aclaratoria.
        """
        html_text = self.get("/course/search.php", {"q": query})
        courses = {}
        # 1) Marcador limpio: data-courseid de las cajas de resultado real.
        for m in re.finditer(r'data-courseid="(\d+)"', html_text):
            cid = m.group(1)
            if cid in courses:
                continue
            tm = re.search(r'view\.php\?id=' + re.escape(cid) +
                          r'"[^>]*>([\s\S]*?)</a>', html_text)
            title = self._strip_tags(tm.group(1)) if tm else None
            if not title:
                am = re.search(r'view\.php\?id=' + re.escape(cid) +
                               r'"[^>]*aria-label="([^"]+)"', html_text)
                title = html.unescape(am.group(1)) if am else None
            courses[cid] = title or "(sin título)"
        marker_used = bool(courses)
        # 2) Fallback: parseo de enlaces (comportamiento antiguo)
        if not courses:
            for m in re.finditer(
                    r'course/view\.php\?id=(\d+)[^"]*"[^>]*>(.*?)</a>',
                    html_text, re.S):
                cid, text = m.group(1), self._strip_tags(m.group(2))
                if text and cid not in courses:
                    courses[cid] = text
        # fallback: títulos en aria-label o texto de tarjetas
        for m in re.finditer(r'course/view\.php\?id=(\d+)"[^>]*aria-label="([^"]+)"',
                             html_text):
            if m.group(1) not in courses:
                courses[m.group(1)] = html.unescape(m.group(2))
        result = [{"id": cid, "title": title}
                  for cid, title in sorted(courses.items(), key=lambda kv: kv[1].lower())]
        out = {"query": query, "total": len(result), "courses": result[:limit]}
        if not marker_used:
            out["note"] = ("El sitio no expuso el marcador data-courseid; se usó "
                           "parseo de enlaces (puede incluir el bloque 'Mis cursos').")
        return out

    def my_grades(self, course_id, userid=None):
        """Calificaciones del usuario autenticado en un curso (reporte de
        usuario). Benchmark B.6."""
        if userid is None:
            userid = self.whoami().get("user_id")
        html_text = self.get("/grade/report/user/index.php",
                             {"id": course_id, "userid": userid})
        rows = re.findall(r"<tr[^>]*>(.*?)</tr>", html_text, re.S)
        items = []
        headers = None
        grade_col = None
        for row in rows:
            cells = [self._strip_tags(c)
                     for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, re.S)]
            if not cells:
                continue
            low = [c.lower() for c in cells]
            if headers is None and any("calific" in c or "grade" in c for c in low):
                headers = low
                for idx, h in enumerate(low):
                    if h.strip() in ("calificación", "grade", "calificacion"):
                        grade_col = idx
                continue
            if headers and len(cells) >= 2 and cells[0]:
                if cells[0].lower().startswith(("elemento", "item", "total", "final")):
                    continue
                entry = {"item": cells[0], "cells": cells}
                if grade_col is not None and len(cells) > grade_col:
                    entry["grade"] = cells[grade_col]
                items.append(entry)
        return {"course_id": course_id, "userid": userid,
                "total": len(items), "grades": items,
                "note": ("Sin elementos de calificación visibles (¿el usuario es "
                         "docente en este curso?)." if not items else None)}

    def list_forum_posts(self, forum_id, limit=60):
        """Lista las discusiones de un foro (best-effort: el markup varía por
        tema/configuración). Benchmark B.5."""
        html_text = self.get("/mod/forum/view.php", {"id": forum_id})
        t = re.search(r"<title>([^<]*)</title>", html_text)
        title = html.unescape(t.group(1)).strip() if t else None
        discussions = {}
        for m in re.finditer(
                r'href="([^"]*discuss\.php\?d=(\d+)(?:&amp;parent=(\d+))?[^\"]*)"[^>]*>(.*?)</a>',
                html_text, re.S):
            url, did = m.group(1), m.group(2)
            text = self._strip_tags(m.group(4))
            if did not in discussions:
                discussions[did] = {"discussion_id": did, "subject": text or None,
                                   "discussion_url": url.replace("&amp;", "&")}
        result = list(discussions.values())[:limit]
        return {"forum_id": forum_id, "forum_title": title,
                "total": len(result), "discussions": result,
                "note": ("Foro sin discusiones (o no renderizadas en el HTML; "
                         "algunas instancias cargan discusiones vía AJAX)."
                         if not result else None)}

    def post_forum_discussion(self, forum_id, subject, message,
                              reply_to_discussion=None):
        """Crea una discusión (o respuesta) en un foro. Benchmark C.12.

        Extrae los campos hidden reales del formulario mformforum de la vista
        del foro (course, forum, discussion, parent, sesskey, message[format],
        message[itemid]) y hace POST a /mod/forum/post.php. Verifica re-leyendo
        el foro y buscando el subject.
        """
        sesskey = self.ensure_sesskey()
        if reply_to_discussion:
            page = self.get("/mod/forum/discuss.php",
                            {"d": reply_to_discussion, "f": forum_id})
        else:
            page = self.get("/mod/forum/view.php", {"id": forum_id})
        m = re.search(r'<form id="mformforum".*?</form>', page, re.S)
        if not m:
            raise MoodleError(
                "No se encontró el formulario mformforum del foro %s (¿permisos "
                "de participación?)." % forum_id)
        frag = m.group(0)
        hidden = self._hidden_fields(frag)
        hidden["sesskey"] = sesskey
        hidden["subject"] = subject
        hidden["message[text]"] = message
        hidden.setdefault("message[format]", "1")
        sb = re.search(r'name="submitbutton"[^>]*value="([^"]*)"', frag)
        hidden["submitbutton"] = html.unescape(sb.group(1)) if sb else "Post to forum"
        self.post("/mod/forum/post.php", hidden)
        # verificación
        time.sleep(0.5)
        try:
            view = self.get("/mod/forum/view.php", {"id": forum_id})
        except MoodleError:
            view = ""
        found = subject.lower() in self._strip_tags(view).lower() if view else False
        return {"forum_id": forum_id, "subject": subject,
                "posted": found,
                "message": ("Discusión publicada y verificada." if found else
                            "El POST se envió pero el subject no aparece en la "
                            "vista del foro; verifica manualmente.")}

    def delete_forum_discussion(self, discussion_id, forum_id=None,
                                subject=None):
        """Elimina UNA discusión completa del foro (H3).

        Recibe el ``discussion_id`` que devuelve moodle_list_forum_posts (el
        parámetro ``d`` de discuss.php, NO el id del post). El flujo real de
        Moodle es:

        1. GET /mod/forum/discuss.php?d=<id> → extrae el enlace de borrado
           del primer post (``post.php?delete=<post_id>``).
        2. GET /mod/forum/post.php?delete=<post_id> → página de confirmación
           con el formulario real (campos ``delete``, ``confirm``, ``sesskey``).
        3. POST de esos campos a /mod/forum/post.php.
        4. Verificación re-leyendo la vista del foro (y/o discuss.php).

        Borrar el primer post de una discusión elimina la discusión entera
        (comportamiento estándar de Moodle). Requiere permiso para borrar
        (ser autor o tener capacidad de borrado en el foro).
        """
        discussion_id = str(discussion_id)
        # Paso 1: página de la discusión -> id del primer post
        page = self.get("/mod/forum/discuss.php", {"d": discussion_id})
        m = re.search(r'post\.php\?delete=(\d+)', page)
        if not m:
            raise MoodleError(
                "La discusión %s no expone enlace de borrado (post.php?delete=...): "
                "no tienes permiso para borrarla (¿no eres autor/a ni tienes "
                "moodle/forum:deleteownposts o capacidad equivalente en este foro?)."
                % discussion_id)
        post_id = m.group(1)
        sesskey = self.ensure_sesskey()
        # Paso 2: página de confirmación -> campos hidden reales
        conf = self.get("/mod/forum/post.php", {"delete": post_id})
        hidden = self._hidden_fields(conf)
        hidden.setdefault("delete", post_id)
        hidden.setdefault("confirm", post_id)
        hidden["sesskey"] = sesskey
        # Paso 3: POST de confirmación
        self.post("/mod/forum/post.php", hidden)
        # Paso 4: verificación
        time.sleep(0.5)
        verified = False
        detail = None
        if forum_id:
            try:
                view = self.get("/mod/forum/view.php", {"id": forum_id})
                still = (subject.lower() in self._strip_tags(view).lower()
                         if subject else
                         ("discuss.php?d=" + discussion_id) in view)
                verified = not still
                detail = "verificado en la vista del foro %s" % forum_id
            except MoodleError as e:
                detail = "no se pudo re-leer el foro: %s" % e
        else:
            try:
                self.get("/mod/forum/discuss.php", {"d": discussion_id})
                verified = False
                detail = ("discuss.php?d=%s sigue respondiendo 200; pasa forum_id "
                          "para una verificación fiable" % discussion_id)
            except MoodleError:
                verified = True
                detail = "discuss.php?d=%s ya no existe" % discussion_id
        return {"discussion_id": discussion_id, "first_post_id": post_id,
                "deleted": verified,
                "message": ("Discusión eliminada y verificada (%s)." % detail
                            if verified else
                            "El POST se envió pero la verificación falló (%s); "
                            "revisa manualmente." % detail)}


# ---------------------------------------------------------------- tools ----

CLIENT = MoodleClient(CONFIG)

TOOLS = [
    {
        "name": "moodle_session_status",
        "description": ("Verifica que la cookie de sesión Moodle sea válida y muestra el usuario actual. "
                        "Opcionalmente course_id: diagnostica tu rol real en ese curso (teacher/student) "
                        "y si hay un rol cambiado activo — útil ANTES de intentar calificar."),
        "inputSchema": {
            "type": "object",
            "properties": {"course_id": {"type": "string",
                                          "description": "Opcional: ID del curso para diagnosticar tu rol"}},
        },
    },
    {
        "name": "moodle_list_courses",
        "description": "Lista los cursos del usuario (desde el tablero /my/).",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "moodle_course_activities",
        "description": ("Lista las actividades de un curso (tareas/assign, asistencias/attendance, "
                        "foros, quizzes, feedback) con sus IDs."),
        "inputSchema": {
            "type": "object",
            "properties": {"course_id": {"type": "string", "description": "ID del curso"}},
            "required": ["course_id"],
        },
    },
    {
        "name": "moodle_ungraded_submissions",
        "description": ("Lista los estudiantes de una tarea (assign). Itera automáticamente TODAS las "
                        "páginas de paginación (gotcha de Moodle). Indica estado, calificación actual y "
                        "si está calificado."),
        "inputSchema": {
            "type": "object",
            "properties": {"assignment_id": {"type": "string", "description": "ID de la tarea (mod/assign id=...)"},
                           "only_ungraded": {"type": "boolean", "description": "Por defecto true"}},
            "required": ["assignment_id"],
        },
    },
    {
        "name": "moodle_grade_submissions",
        "description": ("Califica en lote vía quick grading. Si user_ids se omite y only_ungraded=true, "
                        "califica a TODOS los que enviaron y no tienen calificación. Maneja grademodified "
                        "(timestamps de concurrencia) automáticamente con reintentos."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "assignment_id": {"type": "string"},
                "grade": {"type": "string", "description": "Calificación (0-100 según la tarea)"},
                "comment": {"type": "string", "description": "Comentario/retroalimentación para todos"},
                "user_ids": {"type": "array", "items": {"type": "string"},
                             "description": "Opcional: limitar a estos usuarios"},
                "only_ungraded": {"type": "boolean", "description": "Por defecto true (ignora ya calificados)"},
            },
            "required": ["assignment_id", "grade"],
        },
    },
    {
        "name": "moodle_attendance_sessions",
        "description": "Lista las sesiones de un módulo de asistencia.",
        "inputSchema": {
            "type": "object",
            "properties": {"attendance_id": {"type": "string"}},
            "required": ["attendance_id"],
        },
    },
    {
        "name": "moodle_create_attendance_session",
        "description": ("Crea una sesión de asistencia (experimental: el formulario de Moodle varía "
                        "según configuración; verifica en la UI)."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "attendance_id": {"type": "string"},
                "date": {"type": "string", "description": "YYYY-MM-DD"},
                "start_time": {"type": "string", "description": "HH:MM"},
                "end_time": {"type": "string", "description": "HH:MM"},
                "description": {"type": "string"},
                "days": {"type": "array", "items": {"type": "string"},
                         "description": "Días de la semana: Mon..Sun (opcional)"},
            },
            "required": ["attendance_id", "date", "start_time", "end_time"],
        },
    },
    {
        "name": "moodle_switch_role",
        "description": ("MODO ESTUDIANTE: cambia el rol del usuario en UN curso. role=5 → vista de "
                        "estudiante (para ver la tarea y enviarla); role=0 → volver al rol real "
                        "(profesor). OJO: el cambio afecta la sesión del usuario y es por curso; "
                        "mientras estés en rol estudiante, la tabla de calificación de ese curso no "
                        "estará disponible. Recuerda restaurar con role=0 al terminar."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "course_id": {"type": "string", "description": "ID del curso"},
                "role": {"type": "integer", "description": "5=estudiante, 0=volver al rol normal"},
            },
            "required": ["course_id", "role"],
        },
    },
    {
        "name": "moodle_get_assignment",
        "description": ("Lee una tarea (assign): título, fecha límite, descripción completa y "
                        "archivos adjuntos (con URLs pluginfile descargables vía moodle_fetch_file). "
                        "Úsala antes de resolver una tarea en modo estudiante."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "assignment_id": {"type": "string", "description": "ID de la tarea (mod/assign)"},
            },
            "required": ["assignment_id"],
        },
    },
    {
        "name": "moodle_submit_assignment",
        "description": ("MODO ESTUDIANTE: envía (o reenvía) la entrega de una tarea con archivos "
                        "generados localmente. Automatiza todo: formulario fresco (lastmodified), "
                        "subida al draft area y envío final. Requiere que la tarea esté ABIERTA y que "
                        "la sesión pueda verse como estudiante en ese curso (usa moodle_switch_role "
                        "si hace falta). Devuelve el resultado de la verificación."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "assignment_id": {"type": "string"},
                "files": {"type": "array", "items": {"type": "string"},
                          "description": "Rutas locales de los archivos a entregar"},
                "text": {"type": "string",
                         "description": "Opcional: texto para tareas de envío en línea"},
            },
            "required": ["assignment_id"],
        },
    },
    {
        "name": "moodle_fetch_file",
        "description": ("Descarga una URL del sitio autenticado (p. ej. un adjunto pluginfile.php de "
                        "una tarea) y la guarda en una ruta local."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "URL absoluta o ruta (/pluginfile.php/...)"},
                "save_path": {"type": "string", "description": "Ruta local donde guardar"},
            },
            "required": ["url", "save_path"],
        },
    },
    {
        "name": "moodle_delete_submission",
        "description": ("MODO ESTUDIANTE: elimina LA PROPIA entrega de una tarea (action=removesubmission). "
                        "Requiere estar en rol estudiante del curso (moodle_switch_role role=5). Verifica "
                        "el borrado re-leyendo la vista."),
        "inputSchema": {
            "type": "object",
            "properties": {"assignment_id": {"type": "string"}},
            "required": ["assignment_id"],
        },
    },
    {
        "name": "moodle_course_participants",
        "description": ("Lista los participantes de un curso (user_id, nombre, email, rol, grupos, último "
                        "acceso). Útil para diagnosticar permisos: explica por qué una acción da 404."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "course_id": {"type": "string"},
                "role_filter": {"type": "string",
                                 "description": "Opcional: filtrar por texto de rol (p.ej. 'student')"},
            },
            "required": ["course_id"],
        },
    },
    {
        "name": "moodle_search_courses",
        "description": ("Búsqueda global de cursos (/course/search.php?q=). Útil con 40+ cursos "
                        "activos. Ojo: el buscador del sitio es laxo — algunas consultas devuelven "
                        "pocos o ningún resultado real ('total' bajo) aunque existan cursos con ese "
                        "texto; prueba sinónimos o el código del curso (p.ej. 'TI9')."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "limit": {"type": "integer"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "moodle_my_grades",
        "description": "Calificaciones del usuario autenticado en un curso (reporte de usuario). "
                       "Si el usuario es docente en ese curso, normalmente no hay elementos.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "course_id": {"type": "string"},
                "userid": {"type": "string", "description": "Opcional: otro usuario (requiere permisos)"},
            },
            "required": ["course_id"],
        },
    },
    {
        "name": "moodle_list_forum_posts",
        "description": ("Lista las discusiones de un foro. 'discussion_id' es el parámetro d de "
                        "discuss.php; para borrarlas usa moodle_delete_forum_discussion."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "forum_id": {"type": "string"},
                "limit": {"type": "integer"},
            },
            "required": ["forum_id"],
        },
    },
    {
        "name": "moodle_delete_forum_discussion",
        "description": ("ELIMINA una discusión completa del foro (flujo real de Moodle: página de "
                        "discusión → post.php?delete=<post_id> → confirmación → verificación). "
                        "Recibe el discussion_id que devuelve moodle_list_forum_posts. Requiere "
                        "permiso de borrado (ser autor o capacidad equivalente en el foro)."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "discussion_id": {"type": "string",
                                   "description": "El d= de discuss.php (lo da moodle_list_forum_posts)"},
                "forum_id": {"type": "string",
                              "description": "Opcional pero recomendado: id del foro para verificar el borrado"},
                "subject": {"type": "string",
                             "description": "Opcional: subject esperado, para verificar el borrado"},
            },
            "required": ["discussion_id"],
        },
    },
    {
        "name": "moodle_post_forum_discussion",
        "description": ("CREA una discusión (o respuesta) en un foro. Extrae los campos hidden reales del "
                        "formulario del sitio y verifica re-leyendo el foro. Requiere permiso de participación."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "forum_id": {"type": "string"},
                "subject": {"type": "string"},
                "message": {"type": "string"},
                "reply_to_discussion": {"type": "string",
                                         "description": "Opcional: id de discusión para responder"},
            },
            "required": ["forum_id", "subject", "message"],
        },
    },
    {
        "name": "moodle_delete_attendance_session",
        "description": ("Elimina una sesión de asistencia (acción masiva action=4). Obtiene los sessid con "
                        "moodle_attendance_sessions. Verifica el borrado re-leyendo manage.php."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "attendance_id": {"type": "string"},
                "sessid": {"type": "string"},
            },
            "required": ["attendance_id", "sessid"],
        },
    },
]


def call_tool(name, args):
    args = args or {}
    if name == "moodle_session_status":
        return CLIENT.whoami(args.get("course_id"))
    if name == "moodle_list_courses":
        return CLIENT.list_courses()
    if name == "moodle_course_activities":
        return CLIENT.course_activities(args["course_id"])
    if name == "moodle_ungraded_submissions":
        rows = CLIENT.grading_rows(args["assignment_id"])
        only = args.get("only_ungraded", True)
        if only:
            rows = [r for r in rows if r["status"] == "submitted" and not r["graded"]]
        return {"total_users": len(rows), "submissions": rows}
    if name == "moodle_grade_submissions":
        return CLIENT.grade_submissions(
            args["assignment_id"], args["grade"], args.get("comment", ""),
            user_ids=args.get("user_ids"), only_ungraded=args.get("only_ungraded", True),
        )
    if name == "moodle_attendance_sessions":
        return CLIENT.attendance_sessions(args["attendance_id"])
    if name == "moodle_create_attendance_session":
        return CLIENT.create_attendance_session(
            args["attendance_id"], args["date"], args["start_time"],
            args["end_time"], args.get("description", ""), args.get("days"))
    if name == "moodle_switch_role":
        return CLIENT.switch_role(args["course_id"], int(args["role"]))
    if name == "moodle_get_assignment":
        return CLIENT.assignment_info(args["assignment_id"])
    if name == "moodle_submit_assignment":
        files = args.get("files") or []
        return CLIENT.submit_assignment(args["assignment_id"], files,
                                        text=args.get("text"))
    if name == "moodle_fetch_file":
        return CLIENT.fetch_file(args["url"], args["save_path"])
    if name == "moodle_delete_submission":
        return CLIENT.delete_submission(args["assignment_id"])
    if name == "moodle_course_participants":
        return CLIENT.course_participants(args["course_id"],
                                           role_filter=args.get("role_filter"))
    if name == "moodle_search_courses":
        return CLIENT.search_courses(args["query"],
                                      limit=int(args.get("limit", 40)))
    if name == "moodle_my_grades":
        return CLIENT.my_grades(args["course_id"], userid=args.get("userid"))
    if name == "moodle_list_forum_posts":
        return CLIENT.list_forum_posts(args["forum_id"],
                                        limit=int(args.get("limit", 60)))
    if name == "moodle_post_forum_discussion":
        return CLIENT.post_forum_discussion(
            args["forum_id"], args["subject"], args["message"],
            reply_to_discussion=args.get("reply_to_discussion"))
    if name == "moodle_delete_forum_discussion":
        return CLIENT.delete_forum_discussion(
            args["discussion_id"], forum_id=args.get("forum_id"),
            subject=args.get("subject"))
    if name == "moodle_delete_attendance_session":
        return CLIENT.delete_attendance_session(args["attendance_id"], args["sessid"])
    raise MoodleError("Herramienta desconocida: %s" % name)


# ------------------------------------------------------------ MCP stdio ----

def read_message():
    line = sys.stdin.readline()
    if not line:
        return None
    line = line.strip()
    if not line:
        return None
    return json.loads(line)


def send_message(msg):
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main():
    server_info = {"name": "moodle-mcp", "version": "1.0.0"}
    protocol_version = "2024-11-05"

    while True:
        try:
            msg = read_message()
        except (json.JSONDecodeError, KeyboardInterrupt):
            continue
        if msg is None:
            break

        method = msg.get("method")
        msg_id = msg.get("id")
        is_request = "id" in msg

        try:
            if method == "initialize":
                send_message({
                    "jsonrpc": "2.0", "id": msg_id,
                    "result": {
                        "protocolVersion": protocol_version,
                        "capabilities": {"tools": {}},
                        "serverInfo": server_info,
                    },
                })
            elif method == "notifications/initialized":
                pass  # notification, no response
            elif method == "ping":
                send_message({"jsonrpc": "2.0", "id": msg_id, "result": {}})
            elif method == "tools/list":
                send_message({"jsonrpc": "2.0", "id": msg_id,
                              "result": {"tools": TOOLS}})
            elif method == "tools/call":
                params = msg.get("params", {})
                tool_name = params.get("name")
                arguments = params.get("arguments", {})
                try:
                    result = call_tool(tool_name, arguments)
                    send_message({"jsonrpc": "2.0", "id": msg_id,
                                  "result": {"content": [
                                      {"type": "text",
                                       "text": json.dumps(result, ensure_ascii=False, indent=2)}
                                  ]}})
                except MoodleError as e:
                    send_message({"jsonrpc": "2.0", "id": msg_id,
                                  "result": {"content": [
                                      {"type": "text", "text": "ERROR: %s" % e}
                                  ], "isError": True}})
                except Exception as e:  # noqa: BLE001
                    send_message({"jsonrpc": "2.0", "id": msg_id,
                                  "result": {"content": [
                                      {"type": "text", "text": "ERROR inesperado: %r" % e}
                                  ], "isError": True}})
            elif is_request:
                send_message({"jsonrpc": "2.0", "id": msg_id,
                              "error": {"code": -32601,
                                        "message": "Método no encontrado: %s" % method}})
        except BrokenPipeError:
            break
        except Exception as e:  # noqa: BLE001
            if is_request:
                send_message({"jsonrpc": "2.0", "id": msg_id,
                              "error": {"code": -32603, "message": str(e)}})


if __name__ == "__main__":
    main()