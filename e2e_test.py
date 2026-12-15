#!/usr/bin/env python3
"""Suite E2E completa del MCP de Moodle.

Lanza el servidor como subprocess (stdio JSON-RPC) y ejercita TODAS las
herramientas, incluyendo las mutantes con limpieza:
  - attendance 37094: crea sesión de prueba → verifica → borra la creada →
    borra la residual 56953 (probe3) → deja el módulo como estaba.
  - assignment 39203 (curso 2753): switch_role(5) → entrega de texto →
    delete_submission → switch_role(0) restaura.
  - foro 37093 (curso 2765): publica discusión → verifica → la borra con
    moodle_delete_forum_discussion (herramienta H3).

Uso: python3 /tmp/opencode/mcp_e2e_test.py
"""
import json
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

SERVER = "/home/debian/moodle-mcp/moodle_mcp_server.py"
CONFIG = "/home/debian/moodle-mcp/config.json"

EXPECTED_TOOLS = [
    "moodle_session_status", "moodle_list_courses", "moodle_course_activities",
    "moodle_ungraded_submissions", "moodle_grade_submissions",
    "moodle_attendance_sessions", "moodle_create_attendance_session",
    "moodle_switch_role", "moodle_get_assignment", "moodle_submit_assignment",
    "moodle_fetch_file", "moodle_delete_submission", "moodle_course_participants",
    "moodle_search_courses", "moodle_my_grades", "moodle_list_forum_posts",
    "moodle_post_forum_discussion", "moodle_delete_forum_discussion",
    "moodle_delete_attendance_session",
]

PASS, FAIL = "PASS", "FAIL"
summary = []


def record(section, ok, detail=""):
    summary.append((section, ok, detail))
    print("[%s] %s %s" % (PASS if ok else FAIL, section, detail))


def main():
    proc = subprocess.Popen(
        [sys.executable, SERVER],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, bufsize=1)
    rid = 0

    def send(method, params=None, notify=False):
        nonlocal rid
        msg = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        if not notify:
            rid += 1
            msg["id"] = rid
            msg_id = rid
        proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()
        if notify:
            return None
        line = proc.stdout.readline()
        if not line:
            raise RuntimeError("servidor murió; stderr: " + proc.stderr.read())
        return json.loads(line)

    def call(name, args=None):
        resp = send("tools/call", {"name": name, "arguments": args or {}})
        if "error" in resp:
            return {"__rpc_error__": resp["error"]}
        content = resp.get("result", {}).get("content", [])
        if content and content[0].get("type") == "text":
            try:
                return json.loads(content[0]["text"])
            except json.JSONDecodeError:
                return {"__text__": content[0]["text"]}
        return resp.get("result")

    # initialize
    send("initialize", {"protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "e2e-test", "version": "1.0"}})
    send("notifications/initialized", {}, notify=True)

    tools = send("tools/list")
    names = sorted(t["name"] for t in tools["result"]["tools"])
    missing = [t for t in EXPECTED_TOOLS if t not in names]
    record("tools/list: 19 herramientas", not missing,
           "faltan: %s" % missing if missing else "%d OK" % len(names))
    print()

    # ---------------------------------------------------------- 1. read-only
    print("--- 1. Lectura ---")
    res = call("moodle_session_status", {"course_id": "2790"})
    ok = isinstance(res, dict) and "__rpc_error__" not in res and res.get("user_id")
    diag = res.get("course_diagnostic") if isinstance(res, dict) else None
    record("session_status(2790)", bool(ok),
           "user_id=%s diag=%s" % (res.get("user_id") if isinstance(res, dict) else "?",
                                    json.dumps(diag, ensure_ascii=False)[:200] if diag else None))

    res = call("moodle_search_courses", {"query": "etica", "limit": 10})
    ok = isinstance(res, dict) and res.get("total", 0) >= 1
    record("search_courses('etica')", ok, "total=%s" % (res.get("total") if isinstance(res, dict) else res))

    res = call("moodle_attendance_sessions", {"attendance_id": "37094"})
    before_att = res.get("sessions") if isinstance(res, dict) else None
    record("attendance_sessions(37094)", isinstance(res, dict),
           "sesiones iniciales=%s" % (len(before_att) if isinstance(before_att, list) else res))

    res = call("moodle_list_forum_posts", {"forum_id": "96"})
    ok = isinstance(res, dict) and res.get("total", 0) >= 1
    record("list_forum_posts(96)", ok, "total=%s" % (res.get("total") if isinstance(res, dict) else res))

    res = call("moodle_course_participants", {"course_id": "2753", "role_filter": "student"})
    ok = isinstance(res, dict) and res.get("total", 0) >= 1
    record("course_participants(2753, students)", ok,
           "total=%s %s" % (res.get("total") if isinstance(res, dict) else "?",
                            [p.get("name") for p in res.get("participants", [])] if isinstance(res, dict) else ""))

    res = call("moodle_course_participants", {"course_id": "2790"})
    ok = isinstance(res, dict) and res.get("total") == 0 and res.get("note")
    record("course_participants(2790) → note diagnóstico", bool(ok),
           "total=%s note=%s" % (res.get("total") if isinstance(res, dict) else "?",
                                  (res.get("note") or "")[:120] if isinstance(res, dict) else res))

    res = call("moodle_my_grades", {"course_id": "2790"})
    ok = isinstance(res, dict) and res.get("total", 0) > 0
    record("my_grades(2790)", ok, "total=%s" % (res.get("total") if isinstance(res, dict) else res))
    print()

    # ------------------------------------------------- 2. get_assignment (es/en)
    print("--- 2. get_assignment multi-idioma ---")
    for aid, lang, due_label in [("37467", "es_mx", "Cierre"), ("39203", "en", "Due")]:
        res = call("moodle_get_assignment", {"assignment_id": aid})
        if not isinstance(res, dict) or res.get("__rpc_error__"):
            record("get_assignment(%s)" % aid, False, str(res)[:200])
            continue
        dates = res.get("dates") or {}
        desc = res.get("description") or ""
        clean = "</div" not in desc and "<" not in desc
        has_due = bool(dates.get("due"))
        record("get_assignment(%s) %s" % (aid, lang), clean and has_due,
               "dates=%s desc_clean=%s desc=%r" % (json.dumps(dates, ensure_ascii=False),
                                                    clean, desc[:80]))
    print()

    # ------------------------------------------------- 3. switch_role 2790
    print("--- 3. switch_role(2790, 5) ---")
    res = call("moodle_switch_role", {"course_id": "2790", "role": 5})
    if isinstance(res, dict) and res.get("no_change_needed"):
        record("switch_role(2790,5) → no_change_needed", True,
               (res.get("message") or "")[:160])
    elif isinstance(res, dict) and res.get("__rpc_error__"):
        record("switch_role(2790,5) → no_change_needed", False,
               "RPC error: %s" % json.dumps(res["__rpc_error__"], ensure_ascii=False)[:200])
    else:
        record("switch_role(2790,5)", False, "inesperado: %s" % json.dumps(res, ensure_ascii=False)[:200])
    print()

    # ------------------------------------------------- 4. attendance round-trip
    print("--- 4. Attendance 37094: crear → verificar → borrar ---")
    created_sessids = []
    res = call("moodle_create_attendance_session", {
        "attendance_id": "37094", "date": "2026-12-20",
        "start_time": "10:00", "end_time": "11:30",
        "description": "Prueba E2E MCP (será eliminada)"})
    if isinstance(res, dict) and res.get("ok"):
        created_sessids = [s["sessid"] for s in res.get("created", [])]
        record("create_attendance_session", True,
               "sessid=%s total=%s" % (created_sessids, res.get("total_sessions")))
    else:
        record("create_attendance_session", False, str(res)[:200])

    res = call("moodle_attendance_sessions", {"attendance_id": "37094"})
    lst = res.get("sessions") if isinstance(res, dict) else None
    n_after_create = len(lst) if isinstance(lst, list) else -1
    has_created = bool(created_sessids) and isinstance(lst, list) and \
        any(str(s.get("sessid")) in created_sessids for s in lst)
    record("attendance_sessions reflejará la creada", has_created,
           "total=%s" % n_after_create)

    # borrar las creadas
    for sid in created_sessids:
        res = call("moodle_delete_attendance_session",
                   {"attendance_id": "37094", "sessid": sid})
        ok = isinstance(res, dict) and res.get("ok")
        record("delete_attendance_session(%s)" % sid, ok,
               "total=%s" % (res.get("total_sessions") if isinstance(res, dict) else "?"))

    # borrar la residual de probe3 (56953) si sigue ahí
    res = call("moodle_attendance_sessions", {"attendance_id": "37094"})
    lst = res.get("sessions") if isinstance(res, dict) else []
    residual = [str(s.get("sessid")) for s in (lst or []) if str(s.get("sessid")) == "56953"]
    if residual:
        res = call("moodle_delete_attendance_session",
                   {"attendance_id": "37094", "sessid": "56953"})
        record("delete residual 56953 (probe3)", isinstance(res, dict) and res.get("ok"),
               "total=%s" % (res.get("total_sessions") if isinstance(res, dict) else "?"))
    else:
        record("delete residual 56953 (probe3)", True, "ya no existía")

    res = call("moodle_attendance_sessions", {"attendance_id": "37094"})
    lst = res.get("sessions") if isinstance(res, dict) else []
    record("attendance 37094 queda como estaba", isinstance(lst, list) and len(lst) == 0,
           "sesiones finales=%s" % (len(lst) if isinstance(lst, list) else "?"))
    print()

    # ------------------------------------------------- 5. delete_submission 39203
    print("--- 5. delete_submission round-trip (39203, curso 2753) ---")
    res = call("moodle_switch_role", {"course_id": "2753", "role": 5})
    switched_to_student = isinstance(res, dict) and (res.get("switched") or res.get("no_change_needed"))
    record("switch_role(2753,5)", switched_to_student,
           json.dumps(res, ensure_ascii=False)[:160] if isinstance(res, dict) else str(res))

    if switched_to_student:
        # 39203 es de envío SOLO DE ARCHIVOS (no tiene textarea en línea):
        # crear un archivo de prueba y entregarlo.
        test_file = "/tmp/opencode/e2e_entrega.txt"
        with open(test_file, "w") as fh:
            fh.write("Prueba E2E del MCP de Moodle (será eliminada).\n")
        res = call("moodle_submit_assignment",
                   {"assignment_id": "39203", "files": [test_file]})
        submitted = isinstance(res, dict) and res.get("submitted") is True
        record("submit_assignment(39203, archivo)", bool(submitted),
               json.dumps(res, ensure_ascii=False)[:200] if isinstance(res, dict) else str(res))

        res = call("moodle_delete_submission", {"assignment_id": "39203"})
        deleted = isinstance(res, dict) and res.get("deleted") is True
        record("delete_submission(39203)", bool(deleted),
               json.dumps(res, ensure_ascii=False)[:200] if isinstance(res, dict) else str(res))
    else:
        record("submit/delete round-trip", False,
               "no se pudo cambiar a rol estudiante en 2753; round-trip omitido")

    res = call("moodle_switch_role", {"course_id": "2753", "role": 0})
    restored = isinstance(res, dict) and "__rpc_error__" not in res and res.get("switched") is False
    record("switch_role(2753,0) restaura", restored,
           json.dumps(res, ensure_ascii=False)[:160] if isinstance(res, dict) else str(res))
    print()

    # ------------------------------------------------- 6. foro 37093
    print("--- 6. post_forum_discussion (foro 37093, curso 2765) ---")
    subject = "Prueba E2E MCP (será eliminada)"
    res = call("moodle_post_forum_discussion",
               {"forum_id": "37093", "subject": subject,
                "message": "Mensaje de prueba publicado por la suite E2E del MCP."})
    posted = isinstance(res, dict) and res.get("posted")
    record("post_forum_discussion(37093)", bool(posted),
           json.dumps(res, ensure_ascii=False)[:200] if isinstance(res, dict) else str(res))

    res = call("moodle_list_forum_posts", {"forum_id": "37093"})
    did = None
    if isinstance(res, dict):
        for d in res.get("discussions", []):
            if d.get("subject") == subject:
                did = d.get("discussion_id")
                break
    record("list_forum_posts(37093) refleja la nueva", did is not None,
           "discussion_id=%s total=%s" % (did, res.get("total") if isinstance(res, dict) else "?"))

    # limpieza: borrar la discusión vía la herramienta MCP moodle_delete_forum_discussion
    if did:
        res = call("moodle_delete_forum_discussion",
                   {"discussion_id": did, "forum_id": "37093", "subject": subject})
        ok = isinstance(res, dict) and res.get("deleted") is True
        record("delete_forum_discussion(%s)" % did, ok,
               json.dumps(res, ensure_ascii=False)[:200] if isinstance(res, dict) else str(res))
    print()

    # ------------------------------------------------- resumen
    print("=" * 60)
    npass = sum(1 for _, ok, _ in summary if ok)
    print("RESUMEN: %d/%d PASS" % (npass, len(summary)))
    for section, ok, detail in summary:
        if not ok:
            print("  FAIL: %s → %s" % (section, detail[:200]))

    proc.stdin.close()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()


def delete_discussion(discussion_id):
    """Borra una discusión del foro vía HTTP directo (flujo delete de Moodle)."""
    with open(CONFIG) as f:
        cfg = json.load(f)
    base = cfg["base_url"].rstrip("/")
    cookie = cfg.get("cookie") or cfg.get("session_cookie") or ""
    if isinstance(cookie, dict):
        cookie = cookie.get("MoodleSession", "")
    if not cookie.startswith("MoodleSession="):
        cookie = "MoodleSession=" + str(cookie)

    def req(url, data=None):
        headers = {"Cookie": cookie, "User-Agent": "moodle-mcp-e2e",
                   "Accept-Language": "es"}
        if data is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            data = urllib.parse.urlencode(data).encode()
        r = urllib.request.Request(url, data=data, headers=headers)
        try:
            with urllib.request.urlopen(r, timeout=45) as resp:
                return resp.status, resp.read().decode("utf-8", errors="replace"), \
                    resp.geturl()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", errors="replace"), url

    # 1) sesión → sesskey
    _, page, _ = req(base + "/mod/forum/view.php?id=37093")
    m = re.search(r'"sesskey"\s*:\s*"([A-Za-z0-9]+)"', page) or \
        re.search(r'name="sesskey"\s+value="([A-Za-z0-9]+)"', page)
    sesskey = m.group(1) if m else None
    if not sesskey:
        return False
    # 2) página de la discusión → formulario/ enlace de borrado
    _, page, _ = req(base + "/mod/forum/discuss.php?d=%s" % discussion_id)
    m = re.search(r'href="([^"]*delete[^"]*)"', page, re.I)
    if m:
        url = m.group(1).replace("&amp;", "&")
        if url.startswith("/"):
            url = base + url
        _, page2, _ = req(url)
        m = re.search(r'name="sesskey"\s+value="([A-Za-z0-9]+)"', page2)
        if m:
            # confirmar borrado (POST de confirmación)
            form = re.search(r"<form[^>]*>(.*?)</form>", page2, re.S)
            data = {"sesskey": sesskey, "confirm": "1", "d": discussion_id}
            req(url, data)
    # 3) verificar
    time.sleep(0.5)
    _, page, _ = req(base + "/mod/forum/view.php?id=37093")
    return "Prueba E2E MCP" not in page


if __name__ == "__main__":
    import time
    main()
