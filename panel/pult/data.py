# -*- coding: utf-8 -*-
"""Данные пульта: общая база набора (janitor.db) и база beets (library.db).

janitor.db пульт читает и пишет: решения, действия, настройки, исполнители.
library.db — только читает. Файлы фонотеки пульт не трогает никогда: всё,
что меняет фонотеку, уходит действием в очередь, и выполняет его сторож.
"""
import datetime
import json
import os
import re
import sqlite3
import time

import env
import janitordb as jdb


# ---------------------------------------------------------------- соединения
def jcon():
    return jdb.connect()


def lcon():
    con = sqlite3.connect("file:%s?mode=ro" % env.LIBRARY_DB, uri=True, timeout=10)
    con.row_factory = sqlite3.Row
    return con


def loads(v, default=None):
    return jdb.loads(v, default)


def wake():
    """Разбудить сторожа: действие выполнится сразу, а не после паузы."""
    try:
        os.makedirs(env.JANITOR_DIR, exist_ok=True)
        with open(env.WAKE, "w") as f:
            f.write(jdb.now())
    except OSError:
        pass


def enqueue(con, kind, payload, review_id=None):
    aid = jdb.enqueue(con, kind, payload, review_id)
    wake()
    return aid


def notify(text):
    """Сообщение в уведомлялку (Telegram): файл .msg в SPOOL_DIR, если папка
    смонтирована. Пишется под другим именем и переименовывается — уведомлялка
    не подхватит недописанное."""
    d = os.environ.get("SPOOL_DIR", "")
    if not d or not os.path.isdir(d):
        return
    base = os.path.join(d, "beets-panel-%d" % int(time.time() * 1000))
    try:
        with open(base + ".tmp", "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(base + ".tmp", base + ".msg")
    except OSError:
        pass


def abspath(p):
    """Путь из library.db: bytes и относительный к папке фонотеки."""
    if isinstance(p, bytes):
        p = p.decode("utf-8", "replace")
    p = str(p or "")
    return p if os.path.isabs(p) else os.path.join(env.MUSIC_DIR, p)


def short(p):
    """Путь для показа: без корня фонотеки или карантина."""
    p = str(p or "")
    for root in (env.DUPES_DIR, env.BROKEN_DIR, env.MUSIC_DIR, env.RESIDUE_DIR, env.INCOMING_DIR):
        if p.startswith(root + "/"):
            return p[len(root) + 1:]
    return p


def inside(path, *roots):
    real = os.path.realpath(path)
    return any(real == os.path.realpath(r) or real.startswith(os.path.realpath(r) + os.sep) for r in roots)


def parse_ts(ts):
    try:
        return datetime.datetime.fromisoformat(str(ts))
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- счётчики меню
def nav_counts():
    con = jcon()
    try:
        c = {k: 0 for k in ("review", "releases", "artists", "covers", "quarantine")}
        for r in con.execute("SELECT kind, count(*) n FROM reviews WHERE status='open' GROUP BY kind"):
            if r["kind"] == "cover":
                c["covers"] += r["n"]
            else:
                c["review"] += r["n"]
        # «ждёт Spotify» — не повод звать хозяина: вернётся в очередь само
        c["releases"] = con.execute("SELECT count(*) FROM releases r WHERE r.status IN ('new', 'failed') "
                                    "AND NOT %s" % WAIT_SQL).fetchone()[0]
        c["artists"] = con.execute("SELECT count(*) FROM artists WHERE follow=1 AND excluded=0").fetchone()[0]
        c["quarantine"] = con.execute("SELECT count(*) FROM quarantine WHERE status='held'").fetchone()[0]
        return c
    finally:
        con.close()


def heartbeat():
    """Чем занят сторож: из файла, который он обновляет на каждом цикле."""
    try:
        with open(env.HEARTBEAT, encoding="utf-8") as f:
            parts = f.read().strip().split("|")
    except OSError:
        return None
    ts = parse_ts(parts[0])
    if ts is None:
        return None
    age = (datetime.datetime.now() - ts).total_seconds()
    hb = {"ts": ts, "state": parts[1] if len(parts) > 1 else "", "age": age, "next": None}
    if len(parts) > 2 and parts[2].isdigit():
        hb["next"] = max(0, int(parts[2]) - int(age))
    # сторож не отзывался дольше двух циклов — пульт должен об этом сказать
    hb["stale"] = age > 3 * 3600 if "ночн" in hb["state"] else age > 1200
    return hb


# ---------------------------------------------------------------- сводка
STEP_TEXT = {
    "retry": lambda s: "добито <b>%d</b> из %d, в «как есть» %d" % (s.get("matched", 0), s.get("processed", 0), s.get("asked", 0)),
    "albumgroup": lambda s: "собрано альбомов <b>%d</b>, дорожек %d" % (s.get("albums", 0), s.get("fixed", 0)),
    "dedup": lambda s: "копий в карантин <b>%d</b>, разных версий %d" % (s.get("moved", 0), s.get("versions", 0)),
    "consolidate": lambda s: "в карантин <b>%d</b>, слито <b>%d</b>, дисков %d, спорных %d" % (
        s.get("dupes", 0), s.get("merged", 0), s.get("discs", 0) + s.get("discs_multi", 0), s.get("unsure", 0) + s.get("alien", 0)),
    "verify": lambda s: "сверено <b>%d</b>, подмен <b>%d</b>, спорных %d" % (
        sum(v for k, v in s.items() if k not in ("new", "backlog")), s.get("substitution", 0), s.get("unsure", 0)),
    "uncensor": lambda s: "проверено <b>%d</b>, цензура: заменено <b>%d</b>, спрошено %d%s%s" % (
        s.get("checked", 0), s.get("replacing", 0), s.get("censored", 0) + s.get("suspect", 0),
        ", без оригинала %d" % s["no_ref"] if s.get("no_ref") else "",
        ", <b>YouTube остановил</b>" if s.get("blocked") else ""),
    "follow": lambda s: "исполнителей %d, новинок <b>%d</b>, в очередь %d%s%s" % (
        s.get("artists", 0), s.get("new", 0), s.get("queued", 0),
        ", повтор %d" % s["retried"] if s.get("retried") else "",
        ", не скачалось <b>%d</b>" % s["failed"] if s.get("failed") else ""),
    "arrivals": lambda s: "доехало релизов <b>%d</b>%s" % (
        s.get("arrived", 0), ", не скачалось <b>%d</b>" % s["failed"] if s.get("failed") else ""),
    "covers": lambda s: "обложек <b>+%d</b>, не нашлось %d" % (
        s.get("singles_found", 0) + s.get("albums_found", 0), s.get("singles_missing", 0) + s.get("albums_missing", 0)),
    "finish": lambda s: ("свежих дорожек %d, ждёт конца закачек (качается %d)" % (s.get("fresh", 0), s["waited"])
                         if s.get("waited") else "доведено свежих дорожек <b>%d</b>%s" % (
                             s.get("fresh", 0), ", готово релизов <b>%d</b>" % s["announced"] if s.get("announced") else "")),
    "import": lambda s: "дублей в карантин %d, других версий %d" % (s.get("leftovers_parked", 0), s.get("leftovers_versions", 0)),
}


def step_rows(con, run_id):
    rows = []
    longest = 1
    for s in con.execute("SELECT * FROM steps WHERE run_id=? ORDER BY id", (run_id,)):
        a, b = parse_ts(s["started_at"]), parse_ts(s["finished_at"])
        secs = int((b - a).total_seconds()) if a and b else None
        stats = loads(s["stats"], {}) or {}
        fn = STEP_TEXT.get(s["name"])
        try:
            text = fn(stats) if fn and stats else ""
        except Exception:
            text = ""
        rows.append({"name": s["name"], "status": s["status"], "secs": secs, "text": text})
        longest = max(longest, secs or 0)
    for r in rows:
        r["bar"] = round(100.0 * (r["secs"] or 0) / longest, 1)
    return rows


def last_run(con, kind="nightly"):
    r = con.execute("SELECT * FROM runs WHERE kind=? ORDER BY id DESC LIMIT 1", (kind,)).fetchone()
    if r is None:
        return None
    a, b = parse_ts(r["started_at"]), parse_ts(r["finished_at"])
    return {"row": r, "start": a, "end": b, "mins": int((b - a).total_seconds() // 60) if a and b else None,
            "steps": step_rows(con, r["id"]),
            "failed": sum(1 for s in con.execute("SELECT status FROM steps WHERE run_id=?", (r["id"],))
                          if s["status"] != "ok")}


def library_stats():
    out = {"tracks": 0, "albums": 0, "artists": 0, "asis": 0}
    try:
        l = lcon()
    except sqlite3.Error:
        return out
    try:
        out["tracks"] = l.execute("SELECT count(*) FROM items").fetchone()[0]
        out["albums"] = l.execute("SELECT count(*) FROM albums").fetchone()[0]
        out["artists"] = l.execute(
            "SELECT count(DISTINCT lower(CASE WHEN albumartist != '' THEN albumartist ELSE artist END)) FROM items"
        ).fetchone()[0]
        out["asis"] = l.execute("SELECT count(*) FROM items WHERE mb_trackid IS NULL OR mb_trackid = ''").fetchone()[0]
    except sqlite3.Error:
        pass
    finally:
        l.close()
    return out


def read_first(path, default=""):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read().strip()
    except OSError:
        return default


def spotify_state(role="lib"):
    """Бюджет, темп и предохранитель одного ключа (роли, см. env.py)."""
    today = datetime.date.today().isoformat()
    used = 0
    parts = read_first(env.spotify_file("budget", role)).split()
    if len(parts) == 2 and parts[0] == today and parts[1].isdigit():
        used = int(parts[1])
    try:
        pace = float(read_first(env.spotify_file("pace", role), "0.5"))
    except ValueError:
        pace = 0.5
    # «до когда, отказов подряд, почему» — причина есть, если отключились сразу
    breaker = read_first(env.spotify_file("breaker", role), "0").split() or ["0"]
    try:
        until = float(breaker[0])
    except ValueError:
        until = 0.0
    r429 = 0
    try:
        with open(env.NET_LOG, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 300000))
            for line in f.read().decode("utf-8", "replace").splitlines():
                # строки ключа загрузки помечены [dl] (sitecustomize._tag)
                if line.startswith(today) and " 429 " in line and (line.endswith("[dl]") == (role == "dl")):
                    r429 += 1
    except OSError:
        pass
    daily = env.SPOTIFY_DAILY_ROLE.get(role, env.SPOTIFY_DAILY)
    return {"role": role, "name": env.SPOTIFY_ROLES.get(role, role), "used": used, "daily": daily, "pct": round(100.0 * used / daily, 1) if daily else 0,
            "pace": pace, "breaker": until > time.time(),
            "breaker_until": datetime.datetime.fromtimestamp(until) if until > time.time() else None,
            "breaker_why": " ".join(breaker[2:]), "r429": r429}


def recent_imports(con, limit=6):
    rows = con.execute(
        "SELECT e.ts, e.item_id, e.after, c.verdict, c.similarity FROM events e "
        "LEFT JOIN checks c ON c.item_id = e.item_id WHERE e.script='import' ORDER BY e.id DESC LIMIT ?",
        (limit,)).fetchall()
    out = []
    for r in rows:
        a = loads(r["after"], {}) or {}
        out.append({"ts": parse_ts(r["ts"]), "artist": a.get("artist"), "title": a.get("title"),
                    "source": a.get("source") or "", "verdict": r["verdict"], "similarity": r["similarity"]})
    return out


def expiring(con, within_days=2):
    """Сколько файлов карантина удалится в ближайшие дни."""
    dupes = int(jdb.setting(con, "dupes_days"))
    junk = int(jdb.setting(con, "junk_days"))
    now = datetime.datetime.now()
    n = 0
    for r in con.execute("SELECT reason, moved_at FROM quarantine WHERE status='held'"):
        t = parse_ts(r["moved_at"])
        if t is None:
            continue
        keep = junk if r["reason"] == "broken" else dupes
        if (t + datetime.timedelta(days=keep) - now).days < within_days:
            n += 1
    return n


def summary():
    con = jcon()
    try:
        opened = {r["kind"]: r["n"] for r in con.execute(
            "SELECT kind, count(*) n FROM reviews WHERE status='open' GROUP BY kind")}
        subs = con.execute("SELECT count(*) FROM reviews WHERE status='open' AND kind='substitution'").fetchone()[0]
        new_rel = con.execute(
            "SELECT r.title, a.name FROM releases r LEFT JOIN artists a ON a.id=r.artist_id "
            "WHERE r.status='new' ORDER BY r.release_date DESC LIMIT 5").fetchall()
        lib = library_stats()
        missing = jdb.meta_get(con, "art_missing")
        art_pct = None
        if missing is not None and lib["tracks"]:
            art_pct = round(100.0 * (lib["tracks"] - int(missing)) / lib["tracks"], 1)
        music = jdb.meta_get(con, "music_bytes")
        return {
            "run": last_run(con), "incoming": last_run(con, "incoming"),
            "reviews": sum(v for k, v in opened.items() if k != "cover"),
            "subs": subs, "dups": opened.get("duplicate", 0), "asis": opened.get("asis", 0),
            "covers": opened.get("cover", 0),
            "new_releases": con.execute("SELECT count(*) FROM releases WHERE status='new'").fetchone()[0],
            "new_names": ", ".join(sorted({r["name"] or "?" for r in new_rel})),
            "expiring": expiring(con),
            "lib": lib, "art_pct": art_pct, "music_bytes": int(music) if music and str(music).isdigit() else None,
            # ключ загрузки показываем, только когда он свой
            "spotify": [spotify_state(r) for r in ["lib"] + (["dl"] if env.spotify_dl_role() == "dl" else [])], "imports": recent_imports(con),
            "checked": con.execute("SELECT count(*) FROM checks").fetchone()[0],
        }
    finally:
        con.close()


# ---------------------------------------------------------------- решения
def items_by_id(ids):
    ids = [int(i) for i in ids if i]
    if not ids:
        return {}
    l = lcon()
    try:
        q = "SELECT id, path, artist, title, album, length, bitrate, format FROM items WHERE id IN (%s)" % \
            ",".join("?" * len(ids))
        return {r["id"]: dict(r, path=abspath(r["path"])) for r in l.execute(q, ids)}
    finally:
        l.close()


def review_cards(con, kind, limit=60):
    rows = con.execute("SELECT * FROM reviews WHERE status='open' AND kind=? ORDER BY id LIMIT ?",
                       (kind, limit)).fetchall()
    cards = []
    ids = []
    for r in rows:
        p = loads(r["payload"], {}) or {}
        ids.extend([f.get("item_id") for f in p.get("files") or []])
        ids.append(p.get("item_id"))
        cards.append({"row": r, "p": p})
    live = items_by_id(ids)
    for c in cards:
        c["live"] = live
        c["verify"] = c["row"]["key"].startswith("verify:")
        files = c["p"].get("files") or []
        c["files"] = [dict(f, exists=f.get("item_id") in live) for f in files]
        c["exists"] = (c["p"].get("item_id") in live) if c["verify"] or kind in ("asis", "censored") \
            else all(f["exists"] for f in c["files"])
        if kind == "censored":
            f = c["p"].get("file")
            c["has_file"] = bool(f) and inside(f, env.UPLOADS_DIR) and os.path.isfile(f)
    return cards


def review_counts(con):
    return {r["kind"]: r["n"] for r in con.execute(
        "SELECT kind, count(*) n FROM reviews WHERE status='open' GROUP BY kind")}


# ---------------------------------------------------------------- карантин
REASON_TEXT = {"duplicate": "копия", "substitution": "подмена", "broken": "битый",
               "import_failed": "не импортировался", "skipped": "пропущен",
               "censored": "цензура, заменён оригиналом", "replaced": "звук отменённой замены"}


def quarantine(con, reason=None, offset=0, limit=150):
    dupes = int(jdb.setting(con, "dupes_days"))
    junk = int(jdb.setting(con, "junk_days"))
    q = "SELECT * FROM quarantine WHERE status='held'"
    args = []
    if reason:
        q += " AND reason=?"
        args.append(reason)
    q += " ORDER BY moved_at DESC LIMIT ? OFFSET ?"
    args += [limit, offset]
    now = datetime.datetime.now()
    out = []
    for r in con.execute(q, args):
        t = parse_ts(r["moved_at"])
        keep = junk if r["reason"] == "broken" else dupes
        left = (t + datetime.timedelta(days=keep) - now).total_seconds() / 86400 if t else None
        from_incoming = str(r["original_path"]).startswith(env.INCOMING_DIR + "/")
        out.append({"row": r, "moved": t, "left": left, "keep": keep,
                    "used_pct": None if left is None else max(0, min(100, round(100 * (1 - left / keep)))),
                    "reason_text": REASON_TEXT.get(r["reason"], r["reason"]),
                    "from_incoming": from_incoming, "exists": os.path.exists(r["path"])})
    return out


def quarantine_summary(con):
    rows = con.execute("SELECT reason, count(*) n, sum(size) s FROM quarantine WHERE status='held' GROUP BY reason").fetchall()
    return {"by": {r["reason"]: r["n"] for r in rows}, "total": sum(r["n"] for r in rows),
            "bytes": sum(r["s"] or 0 for r in rows), "expiring": expiring(con),
            "dupes_days": int(jdb.setting(con, "dupes_days"))}


# ---------------------------------------------------------------- журнал
FILE_OPS = ("quarantine", "move", "rename", "restore", "replace", "import_version", "import")


def journal(con, f=None, offset=0, limit=100):
    q = "SELECT * FROM events WHERE 1=1"
    args = []
    if f == "tags":
        q += " AND op NOT IN (%s) AND script NOT IN ('import', 'download')" % ",".join("?" * len(FILE_OPS))
        args += FILE_OPS
    elif f == "files":
        q += " AND op IN (%s)" % ",".join("?" * len(FILE_OPS))
        args += FILE_OPS
    elif f == "hand":
        q += " AND script='panel'"
    # по времени, а не по номеру: записи из старых журналов перенесены в базу
    # не в хронологическом порядке
    q += " ORDER BY ts DESC, id DESC LIMIT ? OFFSET ?"
    args += [limit, int(offset or 0)]
    out = []
    for r in con.execute(q, args):
        b, a = loads(r["before"], {}) or {}, loads(r["after"], {}) or {}
        out.append({"row": r, "ts": parse_ts(r["ts"]), "changes": diff(b, a), "title": a.get("title") or b.get("title"),
                    "can_rollback": can_rollback(r, b), "path": short(r["path"] or a.get("path") or b.get("path") or "")})
    return out


SKIP_KEYS = {"why", "distance", "date", "id", "album_id"}
# служебные поля: показываем, только если больше ничего не поменялось
TECH_KEYS = {"mb_trackid", "mb_albumid", "mb_artistid", "mb_albumartistid", "data_source", "label", "comp"}
KEY_ORDER = {"artist": 0, "title": 1, "album": 2, "albumartist": 3, "path": 4}


def _mmss(t):
    try:
        return "%d:%04.1f" % (float(t) // 60, float(t) % 60)
    except (TypeError, ValueError):
        return "?"


def readable(d):
    """Поля замены от цензуры — словами: где вырезано и откуда оригинал."""
    d = dict(d)
    d.pop("quarantined", None)
    spots = d.pop("spots", None)
    if isinstance(spots, list) and spots:
        d["вырезано"] = "; ".join("%s–%s%s" % (_mmss(s.get("t0")), _mmss(s.get("t1")),
                                              " «%s»" % s["line"] if s.get("line") else "")
                                 for s in spots if isinstance(s, dict))
    src = d.pop("source", None)
    if isinstance(src, dict):
        d["оригинал"] = src.get("channel") or src.get("note") or src.get("id")
    return d


def diff(before, after):
    """Изменённые поля: [(поле, было, стало)], сначала содержательные."""
    if not isinstance(before, dict) or not isinstance(after, dict):
        return []
    before, after = readable(before), readable(after)
    out = []
    for k in set(before) | set(after):
        if k in SKIP_KEYS:
            continue
        b, a = before.get(k), after.get(k)
        if b == a or (b in (None, "") and a in (None, "")):
            continue
        if k == "path":
            b, a = short(b), short(a)
        out.append((k, b, a))
    main = [x for x in out if x[0] not in TECH_KEYS]
    out = main or out
    return sorted(out, key=lambda x: (KEY_ORDER.get(x[0], 9), x[0]))


def can_rollback(ev, before):
    if ev["reverted_by"] or ev["script"] in ("import", "download") or ev["op"] in ("rollback", "import_version", "import"):
        return False
    if ev["op"] in ("quarantine", "move", "rename"):
        return True
    if ev["script"] == "autoresolve" and ev["op"] == "decide":
        # вопрос, закрытый авторазбором, можно открыть снова
        return isinstance(before, dict) and bool(before.get("review"))
    if ev["op"] == "replace":
        # прежний звук лежит в карантине: откат вернёт его на место
        return bool(ev["item_id"]) and isinstance(before, dict) and bool(before.get("path"))
    return isinstance(before, dict) and bool(ev["item_id"]) and any(
        k in before for k in ("album", "albumartist", "artist", "title", "year", "disc", "track", "comp", "mb_trackid",
                              "original_year", "artists"))


# ---------------------------------------------------------------- новинки и исполнители
SPOTIFY_WAIT = "Spotify API не отвечает"   # начало пометки: download.SPOTIFY_DOWN


def spotify_until():
    """До скольки ключ загрузки Spotify на паузе (ЧЧ:ММ) или пусто: заявки
    ждут именно его (download.py)."""
    try:
        until = float(open(env.spotify_file("breaker", env.spotify_dl_role())).read().split()[0])
        if until > time.time():
            return time.strftime("%H:%M", time.localtime(until))
    except Exception:
        pass
    return ""


def rel_status(r):
    """Статус релиза для показа. «Не скачалось» из-за паузы Spotify — это не
    сбой, а ожидание: follow.py вернёт его в очередь по капле, как только
    Spotify снова отвечает (2026-11-30: 839 таких разом)."""
    if r["status"] == "failed" and (r["note"] or "").startswith(SPOTIFY_WAIT):
        until = spotify_until()
        return ("ждёт Spotify" + (" до " + until if until else ""), "warn")
    return REL_STATUS.get(r["status"], (r["status"], ""))


WAIT_SQL = "(r.status='failed' AND coalesce(r.note, '') LIKE '%s%%')" % SPOTIFY_WAIT


REL_STATUS = {"new": ("ждёт решения", "acc"), "queued": ("в очереди", "info"), "downloading": ("качается", "info"),
              "in_library": ("в фонотеке", "ok"), "failed": ("не скачалось", "bad"), "skipped": ("пропущен", ""),
              "known": ("известен", "")}
TYPE_TEXT = {"album": "альбом", "single": "сингл", "ep": "EP", "compile": "сборник"}


def releases(con, f=None):
    where = {"wait": "r.status='new'", "work": "(r.status IN ('queued','downloading') OR %s)" % WAIT_SQL,
             "fail": "(r.status='failed' AND NOT %s)" % WAIT_SQL, "done": "r.status='in_library'",
             "skip": "r.status='skipped'"}.get(
        f, "r.status IN ('new','queued','downloading','failed','in_library','skipped')")
    rows = con.execute(
        "SELECT r.*, a.name AS artist FROM releases r LEFT JOIN artists a ON a.id=r.artist_id "
        "WHERE %s ORDER BY r.release_date DESC, r.id DESC LIMIT 120" % where).fetchall()
    out = []
    lib = lcon_or_none()
    for r in rows:
        c = loads(r["counts"], {}) or {}
        owner = None
        if r["feat"]:
            # у фита хозяин — главный исполнитель дорожек, а не тот, за кем следим
            t = con.execute("SELECT info FROM release_tracks WHERE release_id=? LIMIT 1", (r["id"],)).fetchone()
            owner = (loads(t["info"], {}) or {}).get("artist") if t else None
        # в Spotify только версия другой длины: её можно взять кнопкой
        alt = 0
        if r["status"] == "failed":
            alt = con.execute("SELECT count(*) FROM release_tracks WHERE release_id=? "
                              "AND json_extract(info, '$.spotify_alt.id') IS NOT NULL", (r["id"],)).fetchone()[0]
        req = [g for g, in con.execute("SELECT DISTINCT guest FROM requests WHERE release_id=?", (r["id"],))]
        out.append({"row": r, "counts": c, "status": rel_status(r),
                    "type": TYPE_TEXT.get(r["type"], r["type"] or ""), "get": c.get("get", 0),
                    "have": c.get("have", 0) + c.get("dup", 0), "owner": owner, "alt": alt, "req": req,
                    "prog": release_progress(con, r["id"], lib=lib) if r["status"] in ACTIVE + ("in_library",) else None})
    if lib is not None:
        lib.close()
    return out


# ---------------------------------------------------------------- заявки гостей
def guest_limit(con):
    """Исполнителей в день у одного гостя; меняется на странице «Гости»."""
    return int(float(jdb.setting(con, "guest_artists_day")))


def guest_artists_today(con, guest):
    """Чьи дискографии гость уже качал сегодня (с полуночи по времени сервера)."""
    today = datetime.date.today().isoformat()
    return {r[0] for r in con.execute(
        "SELECT DISTINCT r.artist_id FROM requests q JOIN releases r ON r.id=q.release_id "
        "WHERE q.guest=? AND q.created_at >= ?", (guest, today))}


def guest_busy(con, guest):
    """Сколько заявок гостя ещё в работе: в очереди или качается."""
    return con.execute("SELECT count(DISTINCT q.release_id) FROM requests q JOIN releases r ON r.id=q.release_id "
                       "WHERE q.guest=? AND r.status IN ('queued','downloading')", (guest,)).fetchone()[0]


GUEST_NAME = re.compile(r"^[\w.-]{1,32}$")


def new_password():
    import secrets
    return secrets.token_urlsafe(12)


def guests_list(con):
    """Гости для страницы «Гости»: с числом заявок всего и в работе."""
    rows = con.execute(
        "SELECT g.*, (SELECT count(*) FROM requests q WHERE q.guest=g.name) AS total, "
        "(SELECT max(created_at) FROM requests q WHERE q.guest=g.name) AS last_request "
        "FROM guests g ORDER BY g.disabled, g.name COLLATE NOCASE").fetchall()
    return [{"row": g, "busy": guest_busy(con, g["name"]), "today": len(guest_artists_today(con, g["name"]))}
            for g in rows]


def guest_get(con, name):
    g = con.execute("SELECT g.*, (SELECT count(*) FROM requests q WHERE q.guest=g.name) AS total, "
                    "(SELECT max(created_at) FROM requests q WHERE q.guest=g.name) AS last_request "
                    "FROM guests g WHERE name=?", (name,)).fetchone()
    return {"row": g, "busy": guest_busy(con, name)} if g else None


def guest_create(con, name):
    """Завести гостя. Вернуть его пароль (показывается один раз) или текст ошибки
    вторым значением."""
    from django.contrib.auth.hashers import make_password
    name = (name or "").strip()
    if not GUEST_NAME.match(name):
        return None, "Имя — до 32 букв, цифр, точек, дефисов и подчёркиваний, без пробелов"
    if con.execute("SELECT 1 FROM guests WHERE name=? COLLATE NOCASE", (name,)).fetchone():
        return None, "Гость «%s» уже есть" % name
    pw = new_password()
    con.execute("INSERT INTO guests(name, password, created_at) VALUES (?,?,?)", (name, make_password(pw), jdb.now()))
    return pw, None


def guest_reset(con, name):
    """Новый пароль гостю; старый перестаёт подходить сразу."""
    from django.contrib.auth.hashers import make_password
    pw = new_password()
    n = con.execute("UPDATE guests SET password=? WHERE name=?", (make_password(pw), name)).rowcount
    return pw if n else None


def requests_list(con, guest=None, limit=200):
    """Заявки, свежие первыми: гостя или все."""
    where, args = ("WHERE q.guest=?", (guest,)) if guest else ("", ())
    rows = con.execute(
        "SELECT r.*, q.guest, q.created_at, coalesce(a.deezer_name, a.name) AS artist FROM requests q "
        "JOIN releases r ON r.id=q.release_id LEFT JOIN artists a ON a.id=r.artist_id %s "
        "ORDER BY q.id DESC LIMIT %d" % (where, limit), args).fetchall()
    lib = lcon_or_none()
    try:
        return [{"row": r, "status": rel_status(r),
                 "type": TYPE_TEXT.get(r["type"], r["type"] or ""),
                 "prog": release_progress(con, r["id"], lib=lib) if r["status"] in ACTIVE + ("in_library",) else None}
                for r in rows]
    finally:
        if lib is not None:
            lib.close()


def busy(con):
    """Что-то в очереди, качается или доводится — страницам со статусами стоит
    обновляться самим (пилюли и кнопки; прогресс у карточек — свой, чаще)."""
    if loads(jdb.meta_get(con, "finish_pending"), []):
        return True
    return con.execute("SELECT 1 FROM releases WHERE status IN ('queued', 'downloading') LIMIT 1").fetchone() is not None


# ---------------------------------------------------------------- прогресс скачивания
# Сколько дорожек релиза уже в фонотеке и что с остальными. Источники: очередь
# downtify (статус и процент у каждой песни; живёт в его памяти), library.db
# (доехало ли) и finish_pending (идёт доводка, finish.py). Карточки с этим
# блоком опрашивают /requests/progress/<id> раз в 3 с, пока релиз в работе.
STAGES = ("в очереди", "качается", "разбор", "доводка", "в плеере")
_QUEUE = {"at": 0.0, "q": None}
QUEUE_TTL = 2.0       # с: десяток карточек на странице — один запрос к downtify


def downtify_queue():
    """{id песни: (статус, процент, сообщение)}; None — downtify не ответил."""
    now = time.time()
    if now - _QUEUE["at"] < QUEUE_TTL:
        return _QUEUE["q"]
    import urllib.request
    q = None
    try:
        # прокси контейнера для внешних адресов; downtify — сосед по сети
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(env.DOWNTIFY_URL + "/api/queue", timeout=5) as r:
            raw = json.loads(r.read())
        q = {}
        for i in raw if isinstance(raw, list) else []:
            sid = (i.get("song") or {}).get("song_id")
            if sid:   # у повторённой песни записей несколько — последняя главная
                q[sid] = (str(i.get("status") or ""), int(i.get("progress") or 0), str(i.get("message") or ""))
    except Exception:
        q = None
    _QUEUE.update(at=now, q=q)
    return q


def fetch_reason(msg):
    """Сообщение downtify — коротко и по-русски (как follow.fetch_error)."""
    if re.search(r"HTTP Error 403", msg):
        return "YouTube режет закачки (403), повторю"
    if re.search(r"not a bot|sign in to confirm(?! your age)", msg, re.I):
        return "YouTube просит подтвердить, что не бот, повторю"
    if re.search(r"confirm your age|inappropriate for some users", msg, re.I):
        return "на YouTube только после входа (18+)"
    if re.search(r"could not find a youtube match", msg, re.I):
        return "не нашлось на YouTube"
    m = re.sub(r"^(error:\s*)+", "", msg.strip(), flags=re.I)
    return "downtify: %s" % (m[:80] or "ошибка")


def _tkey(s):
    """Название для сверки: без регистра и хвоста « - …» (так Spotify пишет то,
    что у Deezer в скобках), без скобок."""
    s = re.sub(r"\s+-\s+.*$", "", str(s or ""))
    s = re.sub(r"[\(\[].*?[\)\]]", "", s)
    return re.sub(r"\W+", "", s.casefold())


def lcon_or_none():
    try:
        return lcon()
    except sqlite3.Error:
        return None


_LIB = {"at": 0.0, "ix": None}
LIB_TTL = 10.0        # с: фонотека меняется медленно, а опрос прогресса — раз в 3 с


def lib_index():
    """Что есть в фонотеке для сверки прогресса: id Spotify (beets пишет его в
    mb_trackid), ISRC и названия по альбомам. Одна выборка на LIB_TTL секунд
    вместо трёх полных просмотров library.db на каждый релиз: 300 релизов
    так считались 19 с (2026-11-30)."""
    now = time.time()
    if _LIB["ix"] is not None and now - _LIB["at"] < LIB_TTL:
        return _LIB["ix"]
    ix = {"tid": set(), "isrc": set(), "album": {}}
    l = lcon_or_none()
    if l is not None:
        try:
            for tid, isrc, album, title in l.execute("SELECT mb_trackid, isrc, album, title FROM items"):
                if tid:
                    ix["tid"].add(tid)
                if isrc:
                    ix["isrc"].add(isrc)
                ix["album"].setdefault(album or "", set()).add(_tkey(title))
        except sqlite3.Error:
            pass
        finally:
            l.close()
    _LIB.update(at=now, ix=ix)
    return ix


def _arrived(rel, tracks, lib=None):
    """Какие дорожки релиза уже в фонотеке: по id Spotify, по ISRC, иначе по
    названию в альбоме с тем же названием."""
    ix = lib_index()
    names = ix["album"].get(rel["title"] or "", set())
    return {t["id"] for t in tracks
            if (t["sid"] and t["sid"] in ix["tid"]) or (t["isrc"] and t["isrc"] in ix["isrc"])
            or _tkey(t["title"]) in names}


ACTIVE = ("queued", "downloading", "failed")


def release_progress(con, rel_id, final=False, lib=None):
    """Прогресс релиза для пульта или None, если показывать нечего.

    final — релиз уже доведён: вернуть блок «готово» без опроса (так опрос
    карточки сам и заканчивается); на странице такой блок не нужен."""
    rel = con.execute("SELECT * FROM releases WHERE id=?", (rel_id,)).fetchone()
    if rel is None:
        return None
    finishing = rel["status"] == "in_library" and rel_id in (
        loads(jdb.meta_get(con, "finish_pending"), []) or [])
    if rel["status"] not in ACTIVE and not finishing and not (final and rel["status"] == "in_library"):
        return None
    tracks = []
    for t in con.execute("SELECT * FROM release_tracks WHERE release_id=? ORDER BY id", (rel_id,)):
        if not (t["decision"] == "get" if t["decision"] else t["verdict"] == "get"):
            continue   # было в фонотеке ещё до скачивания или решено не качать
        info = loads(t["info"], {}) or {}
        tracks.append({"id": t["id"], "title": t["title"], "isrc": t["isrc"],
                       "sid": info.get("spotify_id") or info.get("youtube_id"), "info": info})
    if not tracks:
        return None
    total = len(tracks)
    have = {t["id"] for t in tracks} if rel["status"] == "in_library" else _arrived(rel, tracks, lib)
    q = downtify_queue() if rel["status"] in ("queued", "downloading", "failed") else {}
    n = {"have": len(have), "got": 0, "now": 0, "wait": 0, "bad": 0}
    part = 0.0
    rows = []
    for t in tracks:
        st = (q or {}).get(t["sid"] or "")
        info = t["info"]
        if t["id"] in have:
            s, cls = "в фонотеке", "ok"
        elif st and st[0] == "downloading":
            s, cls = "качается %d%%" % st[1], "info"
            n["now"] += 1
            part += st[1] / 100.0
        elif st and st[0] == "done":
            s, cls = "скачан, ждёт разбора", "info"
            n["got"] += 1
        elif st and st[0] == "queued":
            s, cls = "в очереди downtify", ""
            n["wait"] += 1
        elif st and st[0] == "error":
            s, cls = fetch_reason(st[2]), "bad"
            n["bad"] += 1
        elif info.get("fetch_note"):
            s, cls = info["fetch_note"], "bad"
            n["bad"] += 1
        elif not t["sid"]:
            s, cls = "нет в Spotify", "bad"
            n["bad"] += 1
        elif rel["status"] == "queued":
            s, cls = "ждёт отправки", ""
            n["wait"] += 1
        elif q is None:
            s, cls = "downtify не отвечает", "warn"
        else:
            s, cls = "ждёт", ""
            n["wait"] += 1
        rows.append({"title": t["title"], "state": s, "cls": cls})

    st = rel["status"]
    if st == "queued":
        stage = 0
    elif st == "downloading":
        # всё скачано (или уже в фонотеке) — дело за разбором incoming и отметкой сторожа
        stage = 2 if not n["now"] and not n["wait"] and (n["got"] or n["have"] == total) else 1
    elif finishing:
        stage = 3
    elif st == "in_library":
        stage = 4
    else:
        stage = None   # не скачалось: этапов нет, причина — в пометке релиза
    steps = [{"name": name, "cls": "done" if stage is not None and i < stage else
              ("now" if i == stage else "")} for i, name in enumerate(STAGES)] if stage is not None else []

    if stage == 4:
        text = "готово, можно слушать"
    elif stage == 3:
        text = "все %d в фонотеке; раскладываю по папке альбома, обложки, имена — пара минут" % total
    else:
        bits = ["в фонотеке %d из %d" % (n["have"], total)]
        if n["got"]:
            bits.append("скачано, ждёт разбора %d" % n["got"])
        if n["now"]:
            bits.append("качается %d" % n["now"])
        if n["wait"]:
            bits.append("в очереди %d" % n["wait"])
        if n["bad"] and st != "failed":
            bits.append("не скачалось %d" % n["bad"])
        text = " · ".join(bits)
    pct = lambda v: round(100.0 * v / total, 1)
    return {"id": rel_id, "steps": steps, "text": text, "total": total, "have": n["have"],
            "have_pct": pct(n["have"]), "got_pct": pct(n["got"] + part),
            "tracks": rows if stage != 4 and total > 1 or any(r["cls"] == "bad" for r in rows) else [],
            "live": st in ("queued", "downloading") or finishing, "failed": st == "failed"}


def release_counts(con):
    c = {r["status"]: r["n"] for r in con.execute("SELECT status, count(*) n FROM releases GROUP BY status")}
    sw = con.execute("SELECT count(*) FROM releases r WHERE %s" % WAIT_SQL).fetchone()[0]
    return {"all": sum(c.get(k, 0) for k in ("new", "queued", "downloading", "failed", "in_library", "skipped")),
            "wait": c.get("new", 0), "work": c.get("queued", 0) + c.get("downloading", 0) + sw,
            "fail": c.get("failed", 0) - sw, "done": c.get("in_library", 0), "skip": c.get("skipped", 0)}


def artists(con, f=None):
    rows = con.execute(
        "SELECT a.*, (SELECT title FROM releases WHERE artist_id=a.id ORDER BY release_date DESC LIMIT 1) AS last_title, "
        "(SELECT release_date FROM releases WHERE artist_id=a.id ORDER BY release_date DESC LIMIT 1) AS last_date, "
        "(SELECT status FROM releases WHERE artist_id=a.id ORDER BY release_date DESC LIMIT 1) AS last_status, "
        "(SELECT count(*) FROM releases WHERE artist_id=a.id AND status='new') AS new_count "
        "FROM artists a ORDER BY a.follow DESC, a.library_tracks DESC, a.name").fetchall()
    out = []
    for r in rows:
        k = "off" if (not r["follow"] or r["excluded"]) else ("fix" if r["attention"] else ("new" if r["new_count"] else "all"))
        out.append({"row": r, "k": k, "cands": loads(r["info"], []) if r["attention"] else []})
    if f in ("new", "fix", "off"):
        out = [a for a in out if a["k"] == f]
    else:
        out = [a for a in out if a["k"] != "off"]
    return out


def artist_counts(con):
    c = {"follow": 0, "fix": 0, "off": 0, "new": 0}
    for r in con.execute("SELECT follow, excluded, attention, deezer_id, "
                         "(SELECT count(*) FROM releases WHERE artist_id=artists.id AND status='new') n FROM artists"):
        if not r["follow"] or r["excluded"]:
            c["off"] += 1
            continue
        c["follow"] += 1
        if r["attention"]:
            c["fix"] += 1
        if r["n"]:
            c["new"] += 1
    return c


# ---------------------------------------------------------------- дискография
def discography(con, artist_id, albums=True, singles=True, versions=False, feats=True):
    a = con.execute("SELECT * FROM artists WHERE id=?", (artist_id,)).fetchone()
    if a is None:
        return None
    rels = con.execute("SELECT * FROM releases WHERE artist_id=? AND tracks_total IS NOT NULL "
                       "ORDER BY release_date, id", (artist_id,)).fetchall()
    import discography as disco
    total = {"have": 0, "dup": 0, "version": 0, "ask": 0, "get": 0}
    to_get, asks, vers, full = [], [], [], []
    feat_list = []
    for r in rels:
        tracks = con.execute("SELECT * FROM release_tracks WHERE release_id=? ORDER BY id", (r["id"],)).fetchall()
        is_single = r["type"] in ("single", "ep")
        is_feat = bool(r["feat"])
        allowed = (singles if is_single else albums) and (feats or not is_feat)
        grp = {"have": 0, "dup": 0, "version": 0, "ask": 0, "get": 0}
        sel = 0
        for t in tracks:
            g = disco.VERDICT_GROUP.get(t["verdict"], t["verdict"])
            grp[g] = grp.get(g, 0) + 1
            if t["verdict"] == "ask" and not t["decision"]:
                info = loads(t["info"], {}) or {}
                asks.append({"t": t, "rel": r, "info": info})
            want = disco.wanted(t) or (versions and t["verdict"] == "version" and t["decision"] != "skip")
            if want and allowed:
                sel += 1
        for k in total:
            total[k] += grp.get(k, 0)
        entry = {"rel": r, "grp": grp, "sel": sel, "tracks": len(tracks), "type": TYPE_TEXT.get(r["type"], r["type"]),
                 "allowed": allowed, "feat": is_feat}
        if is_feat:
            feat_list.append(entry)
        # разделы не исключают друг друга: у Deluxe бывают и бонусы к
        # скачиванию, и инструменталы среди других версий
        if sel:
            to_get.append(entry)
        if grp["version"]:
            vers.append(entry)
        if tracks and grp["have"] + grp["dup"] == len(tracks):
            full.append(entry)
    n = sum(total.values()) or 1
    selected = sum(e["sel"] for e in to_get)
    return {"artist": a, "total": total, "n": sum(total.values()), "selected": selected,
            "pct": {k: round(100.0 * v / n, 1) for k, v in total.items()},
            "to_get": to_get, "asks": asks, "versions": vers, "full": full, "feats": feat_list,
            "flags": {"albums": albums, "singles": singles, "versions": versions, "feats": feats}}


def job(con, job_id):
    r = con.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if r is not None and r["status"] == "running":
        t = parse_ts(r["started_at"])
        # поток, начатый до перезапуска пульта, уже не закончится
        if t and (datetime.datetime.now() - t).total_seconds() > 1800:
            con.execute("UPDATE jobs SET status='failed', result='прерван перезапуском пульта' WHERE id=?", (job_id,))
            r = con.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    return r


# ---------------------------------------------------------------- обложки
def cover_cards(con, limit=80):
    rows = con.execute("SELECT * FROM reviews WHERE status='open' AND kind='cover' "
                       "ORDER BY json_extract(payload, '$.count') DESC, id LIMIT ?", (limit,)).fetchall()
    return [{"row": r, "p": loads(r["payload"], {}) or {}} for r in rows]


def recent_covers(con, limit=12):
    rows = con.execute("SELECT e.ts, e.script, e.path, e.after FROM events e WHERE e.op='cover' "
                       "ORDER BY e.id DESC LIMIT 300").fetchall()
    seen, out = set(), []
    for r in rows:
        folder = os.path.dirname(r["path"] or "")
        if folder in seen:
            continue
        seen.add(folder)
        a = loads(r["after"], {}) or {}
        out.append({"ts": parse_ts(r["ts"]), "folder": short(folder), "src": a.get("cover"),
                    "hand": r["script"] == "panel"})
        if len(out) >= limit:
            break
    return out
