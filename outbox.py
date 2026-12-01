"""Bandeja de salida ÚNICA de todos los mails del asistente (base rápida D1).

Por qué existe (27/nov/2026). Antes había 4 registros distintos de "ya mandé
esto" (reserva en la base rápida, mail_log en git, marca en la cola de git y una
marca en Drive), cada uno con su clave y su ventana. Medido en 30 días:
  - 170 mails reales y 420 intentos frenados: el sistema reintentaba a ciegas
    porque la marca de "enviado" vivía en git y se perdía al pisarse un push.
  - Las correcciones del MISMO video en la misma semana chocaban en la misma
    clave (nombre del archivo, ventana de 7 días) → la segunda no avisaba.
  - Re-subir el mismo video ("3.mp4", "Copia de 3.mp4", "3.mp4") → 3 avisos.
  - Los mails sin ventana no tenían ninguna protección contra duplicados.

Modelo: cada mail es un EVENTO con identidad propia y un estado.

    enviando ──► enviado
        │
        └──────► fallido ──(reintento)──► enviando ... hasta MAX_INTENTOS

- reservar() es ATÓMICA: dos procesos que intentan el mismo evento a la vez →
  uno manda y el otro recibe 'en-curso'. Nunca los dos.
- 'ya-enviado' significa que el mail SALIÓ (confirmado). El que llama puede
  cerrar su tarea tranquilo: no hay que reintentar.
- Un evento que falla MAX_INTENTOS veces queda 'fallido' y se avisa al admin.
  Nada se descarta en silencio.

Ventana: un evento con `ventana_min=None` se manda UNA vez y nunca más (lo
normal para avisos de entrega, corrección, material). Con ventana, se puede
volver a mandar pasado ese tiempo: lo necesitan los mails cuya clave es el
asunto (ej. "Material nuevo de X" una vez por día).
"""
import time

MAX_INTENTOS = 5
LOCK_SEG = 300          # si un proceso murió a mitad de envío, a los 5 min otro lo retoma

SCHEMA = """CREATE TABLE IF NOT EXISTS outbox (
    evento       TEXT PRIMARY KEY,
    tipo         TEXT,
    destinatario TEXT,
    asunto       TEXT,
    estado       TEXT NOT NULL,
    intentos     INTEGER NOT NULL DEFAULT 0,
    lock_hasta   INTEGER,
    msg_id       TEXT,
    error        TEXT,
    creado       INTEGER,
    actualizado  INTEGER
)"""
INDICE = "CREATE INDEX IF NOT EXISTS idx_outbox_estado ON outbox(estado, actualizado)"

# PLAN B DE LA CONFIRMACIÓN (30/nov/2026). En el corte de D1 (tope diario
# agotado, 17 a 21 h) los mails SALÍAN pero la confirmación no se podía
# escribir: el upsert necesita leer la fila y las lecturas estaban cortadas.
# Las filas quedaban 'enviando', y al volver la base el aviso de fallidos le
# dijo al admin "5 mails no salieron" cuando sí habían salido (y una fila así,
# retomada, se podría haber mandado dos veces). Un INSERT simple en una tabla
# de solo-agregar SÍ entra en ese estado (no lee nada), y si ni eso entra queda
# una copia en el tracker.db local (git). Al volver la base se asientan solas.
# OJO: sin AUTOINCREMENT ni índices a propósito. Medido en D1: así el INSERT
# lee 0 filas (con AUTOINCREMENT leía ~5), y con el tope agotado lo que lee
# algo se rechaza. Las filas se BORRAN al asentarse: la tabla vive vacía.
CONF_SCHEMA = """CREATE TABLE IF NOT EXISTS outbox_confirmaciones (
    id           INTEGER PRIMARY KEY,
    evento       TEXT NOT NULL,
    msg_id       TEXT,
    tipo         TEXT,
    destinatario TEXT,
    asunto       TEXT,
    ts           INTEGER
)"""
_LOCAL_SCHEMA = ("CREATE TABLE IF NOT EXISTS outbox_pendiente (evento TEXT, msg_id TEXT, "
                 "tipo TEXT, destinatario TEXT, asunto TEXT, ts INTEGER)")

_LISTA = False


def _ts():
    import tasks_store
    return tasks_store


def disponible() -> bool:
    try:
        return _ts().available()
    except Exception:
        return False


def _asegurar():
    global _LISTA
    if _LISTA:
        return
    _ts()._pipeline([(SCHEMA, None), (INDICE, None), (CONF_SCHEMA, None)])
    _LISTA = True
    # Lo primero de cada proceso: asentar envíos que quedaron sin confirmar en
    # un corte, ANTES de que alguien pregunte "¿esto ya salió?".
    reasentar_pendientes()


_UPSERT_ENVIADO = (
    "INSERT INTO outbox (evento, tipo, destinatario, asunto, estado, intentos, "
    "msg_id, creado, actualizado) VALUES (?, ?, ?, ?, 'enviado', 1, ?, ?, ?) "
    "ON CONFLICT(evento) DO UPDATE SET estado='enviado', msg_id=excluded.msg_id, "
    "lock_hasta=NULL, error=NULL, actualizado=excluded.actualizado")


def _en_gha() -> bool:
    import os
    return bool(os.environ.get("GITHUB_ACTIONS"))


def reasentar_pendientes() -> int:
    """Asienta en la bandeja los envíos anotados por el plan B (tabla de
    solo-agregar en la base, o copia local en git). Barato si no hay nada:
    una consulta a una tabla vacía (0 lecturas)."""
    hechos = 0
    try:
        filas = _ts().query(
            "SELECT id, evento, msg_id, tipo, destinatario, asunto, ts FROM outbox_confirmaciones "
            "ORDER BY id LIMIT 200")
    except Exception:
        filas = []
    for f in filas:
        ts = int(f.get("ts") or time.time())
        try:
            _ts().execute_many([
                (_UPSERT_ENVIADO, (f["evento"], f.get("tipo") or "", f.get("destinatario") or "",
                                   (f.get("asunto") or "")[:300], f.get("msg_id"), ts, ts)),
                ("DELETE FROM outbox_confirmaciones WHERE id=?", (f["id"],)),
            ])
            hechos += 1
        except Exception:
            break       # la base sigue sin responder: queda para el próximo
    if _en_gha():
        try:
            import tracker
            conn = tracker.get_conn()
            try:
                conn.execute(_LOCAL_SCHEMA)
                locales = conn.execute(
                    "SELECT rowid, evento, msg_id, tipo, destinatario, asunto, ts FROM outbox_pendiente"
                ).fetchall()
                for rid, ev, mid, tipo, dest, asunto, ts in locales:
                    ts = int(ts or time.time())
                    try:
                        _ts().execute(_UPSERT_ENVIADO, (ev, tipo or "", dest or "",
                                                        (asunto or "")[:300], mid, ts, ts))
                    except Exception:
                        break
                    conn.execute("DELETE FROM outbox_pendiente WHERE rowid=?", (rid,))
                    hechos += 1
                conn.commit()
            finally:
                conn.close()
        except Exception:
            pass
    if hechos:
        print(f"   ✅ {hechos} envío(s) que no se habían podido asentar (corte de la base) quedaron asentados")
    return hechos


def reservar(evento, tipo, destinatario, asunto, ventana_min=None) -> str:
    """Pide el derecho a mandar `evento`. Devuelve:
        'mandar'      → te toca a vos: mandalo y después confirmá o marcá falla
        'ya-enviado'  → ya salió (dentro de la ventana, si la hay): no mandes
        'en-curso'    → otro proceso lo está mandando ahora mismo: no mandes
        'abandonado'  → falló MAX_INTENTOS veces: no se reintenta más
    """
    ts = _ts()
    _asegurar()
    ahora = int(time.time())
    r = ts.execute(
        "INSERT OR IGNORE INTO outbox (evento, tipo, destinatario, asunto, estado, intentos, "
        "lock_hasta, creado, actualizado) VALUES (?, ?, ?, ?, 'enviando', 1, ?, ?, ?)",
        (evento, tipo, destinatario, (asunto or "")[:300], ahora + LOCK_SEG, ahora, ahora))
    if r.get("affected") == 1:
        return "mandar"

    filas = ts.query("SELECT estado, intentos, lock_hasta, actualizado FROM outbox WHERE evento=?",
                     (evento,))
    if not filas:
        return "mandar"     # se borró entre medio: raro, mandamos
    f = filas[0]
    estado = f.get("estado")
    intentos = int(f.get("intentos") or 0)
    lock = int(f.get("lock_hasta") or 0)
    actualizado = int(f.get("actualizado") or 0)

    if estado == "enviado":
        if not ventana_min or ahora - actualizado < int(ventana_min) * 60:
            return "ya-enviado"
        # pasó la ventana: se puede volver a mandar (reiniciando los intentos)
        r = ts.execute(
            "UPDATE outbox SET estado='enviando', intentos=1, lock_hasta=?, actualizado=?, "
            "asunto=?, error=NULL WHERE evento=? AND estado='enviado' AND actualizado=?",
            (ahora + LOCK_SEG, ahora, (asunto or "")[:300], evento, actualizado))
        return "mandar" if r.get("affected") == 1 else "en-curso"

    if estado == "enviando" and lock > ahora:
        return "en-curso"
    if intentos >= MAX_INTENTOS:
        return "abandonado"

    # 'fallido', o 'enviando' cuyo proceso murió (lock vencido): lo retomamos,
    # atómico: si dos llegan juntos, solo uno cambia la fila.
    r = ts.execute(
        "UPDATE outbox SET estado='enviando', intentos=intentos+1, lock_hasta=?, actualizado=? "
        "WHERE evento=? AND intentos<? AND (estado='fallido' OR "
        "(estado='enviando' AND COALESCE(lock_hasta,0)<=?))",
        (ahora + LOCK_SEG, ahora, evento, MAX_INTENTOS, ahora))
    return "mandar" if r.get("affected") == 1 else "en-curso"


def confirmar(evento, msg_id, tipo="", destinatario="", asunto=""):
    """Asienta que `evento` SALIÓ. Es lo que impide que se repita, así que se
    reintenta: si esto se perdiera, al vencer la reserva otro proceso lo
    volvería a mandar. Upsert: sirve también si la reserva nunca se pudo
    escribir (bandeja caída al momento de reservar)."""
    ahora = int(time.time())
    ultimo = None
    for intento in range(4):
        try:
            _ts().execute(_UPSERT_ENVIADO,
                          (evento, tipo, destinatario, (asunto or "")[:300], msg_id, ahora, ahora))
            return True
        except Exception as e:
            ultimo = e
            try:
                if _ts().is_blocked():      # tope/bloqueo: reintentar no sirve
                    break
            except Exception:
                pass
            time.sleep(1.5 * (intento + 1))
    # Plan B: tabla de solo-agregar (entra aunque las lecturas estén cortadas).
    try:
        _ts().execute(
            "INSERT INTO outbox_confirmaciones (evento, msg_id, tipo, destinatario, asunto, ts) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (evento, msg_id, tipo, destinatario, (asunto or "")[:300], ahora))
        print(f"   ↳ envío de {evento[:50]} anotado aparte: se asienta solo cuando la base vuelva")
        return True
    except Exception:
        pass
    # Plan C: copia local (viaja con el tracker.db a git).
    if _en_gha():
        try:
            import tracker
            conn = tracker.get_conn()
            try:
                conn.execute(_LOCAL_SCHEMA)
                conn.execute("INSERT INTO outbox_pendiente VALUES (?, ?, ?, ?, ?, ?)",
                             (evento, msg_id, tipo, destinatario, (asunto or "")[:300], ahora))
                conn.commit()
            finally:
                conn.close()
            print(f"   ↳ envío de {evento[:50]} anotado en la copia local (git)")
            return True
        except Exception:
            pass
    print(f"   ⚠️ no pude asentar el envío de {evento[:60]}: {str(ultimo)[:80]}")
    return False


def fallo(evento, error):
    ahora = int(time.time())
    _ts().execute(
        "UPDATE outbox SET estado='fallido', error=?, lock_hasta=NULL, actualizado=? "
        "WHERE evento=?", (str(error)[:300], ahora, evento))


def registrar_libre(tipo, destinatario, asunto, msg_id):
    """Mails que no tienen identidad de evento (sin protección de duplicado
    pedida): igual quedan registrados, para poder auditar qué salió."""
    import uuid
    ahora = int(time.time())
    try:
        _asegurar()
        _ts().execute(
            "INSERT OR IGNORE INTO outbox (evento, tipo, destinatario, asunto, estado, intentos, "
            "msg_id, creado, actualizado) VALUES (?, ?, ?, ?, 'enviado', 1, ?, ?, ?)",
            (f"libre|{uuid.uuid4().hex}", tipo, destinatario, (asunto or "")[:300],
             msg_id, ahora, ahora))
    except Exception:
        pass


def abandonados_sin_avisar(desde_seg=7 * 86400, quieto_seg=1800):
    """Mails que NO salieron y nadie va a reintentar, sin aviso al admin todavía:
      - fallaron todos sus intentos, o
      - fallaron y quedaron quietos más de 30 min (p. ej. un aviso a 2
        personas donde a una le salió y la tarea se dio por cumplida), o
      - quedaron 'enviando' de un proceso que murió y nadie los retomó.
    """
    ahora = int(time.time())
    try:
        _asegurar()
        return _ts().query(
            "SELECT evento, tipo, destinatario, asunto, estado, intentos, error, creado, actualizado FROM outbox "
            "WHERE actualizado>=? AND COALESCE(error,'') NOT LIKE '%[avisado]%' AND ("
            "  (estado='fallido' AND (intentos>=? OR actualizado<?)) OR "
            "  (estado='enviando' AND COALESCE(lock_hasta,0)<?))",
            (ahora - desde_seg, MAX_INTENTOS, ahora - quieto_seg, ahora - quieto_seg))
    except Exception:
        return []


def asentar_como_enviado(evento, msg_id=None):
    """Para filas 'enviando' que en realidad salieron (probado por otro
    registro): pasan a 'enviado' sin tocar asunto/destinatario."""
    try:
        _ts().execute("UPDATE outbox SET estado='enviado', lock_hasta=NULL, error=NULL, "
                      "msg_id=COALESCE(?, msg_id) WHERE evento=?", (msg_id, evento))
        return True
    except Exception:
        return False


def marcar_avisado(evento):
    """El admin ya fue avisado: no se lista más ni se reintenta solo."""
    try:
        _ts().execute("UPDATE outbox SET estado='fallido', lock_hasta=NULL, "
                      "intentos=MAX(intentos, ?), "
                      "error=COALESCE(error,'sin respuesta') || ' [avisado]' WHERE evento=?",
                      (MAX_INTENTOS, evento))
    except Exception:
        pass


def estado_aviso_entrega(cliente, file_name, base, dias=14):
    """¿Qué pasó con el aviso de entrega de este video? La bandeja es la verdad.
    Devuelve 'enviado', 'abandonado' o None (no hay rastro).

    OJO CONSUMO (30/nov/2026): la primera versión filtraba con instr(asunto) y
    substr(evento) → Cloudflare recorría TODA la bandeja (~1.700 filas) por
    cada video, 12 veces por scan, ~700 scans por día: ~14 millones de
    lecturas diarias, casi el triple del tope gratis. Ahora busca por RANGO de
    la clave primaria (evento), que usa el índice: lee solo las filas de ese
    video (0-3). La búsqueda por asunto (avisos previos al 27/nov) se sacó: la
    red de huérfanos mira 48 h y esos avisos ya quedaron fuera de la ventana.
    """
    try:
        cli = (cliente or "").strip().lower()
        desde = int(time.time()) - dias * 86400
        mejor = None
        for pref in (f"entrega|{cli}|{base}|", f"correccion|{cli}|{base}|"):
            # [pref, pref sin el último '|' + '}') = todo lo que empieza con pref
            filas = _ts().query(
                "SELECT estado, intentos, actualizado FROM outbox "
                "WHERE evento >= ? AND evento < ? LIMIT 20",
                (pref, pref[:-1] + "}"))
            for f in filas:
                if int(f.get("actualizado") or 0) < desde:
                    continue
                if f.get("estado") == "enviado":
                    return "enviado"
                if f.get("estado") == "fallido" and int(f.get("intentos") or 0) >= MAX_INTENTOS:
                    mejor = "abandonado"
        return mejor
    except Exception:
        return None
