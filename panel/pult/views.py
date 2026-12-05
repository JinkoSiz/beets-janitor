# -*- coding: utf-8 -*-
"""Страницы пульта и ответы на нажатия (htmx).

Правило, которое держит весь набор: пульт файлы фонотеки не трогает.
Решение пользователя записывается в janitor.db, а если оно что-то меняет в
фонотеке — кладётся действием в очередь, и выполняет его сторож
(apply_actions.py) на ближайшем цикле. Пульт будит его файлом wake, так что
«ближайший цикл» — это секунды, а не пять минут.
"""
import json
import mimetypes
import os
import re
import threading
import time
import traceback

import requests
from django.conf import settings
from django.http import (FileResponse, Http404, HttpResponse, HttpResponseBadRequest,
                         HttpResponseRedirect, StreamingHttpResponse)
from django.shortcuts import render
from django.views.decorators.http import require_POST

import env
import janitordb as jdb

from . import auth, data

mimetypes.add_type("audio/ogg", ".opus")
mimetypes.add_type("audio/mp4", ".m4a")
mimetypes.add_type("audio/flac", ".flac")


def toast(resp, text):
    # только ASCII: заголовок с кириллицей Django кодирует в MIME, и htmx его
    # уже не разбирает; \uXXXX внутри JSON он раскодирует сам
    resp["HX-Trigger"] = json.dumps({"toast": text})
    return resp


def nav(request):
    """Счётчики меню и состояние сторожа — для всех полных страниц. Гостю —
    только его имя: счётчики и сторож его не касаются."""
    guest = auth.guest_of(request)
    if guest is not None:
        return {"guest": guest, "page": request.resolver_match.url_name if request.resolver_match else ""}
    if request.headers.get("HX-Request") or not request.session.get("ok"):
        return {}
    try:
        return {"navc": data.nav_counts(), "hb": data.heartbeat(), "page": request.resolver_match.url_name
                if request.resolver_match else ""}
    except Exception:
        return {"navc": {}, "hb": None}


# ---------------------------------------------------------------- сводка
def summary(request):
    return render(request, "pult/summary.html", {"s": data.summary()})


@require_POST
def run_now(request):
    what = request.POST.get("what", "nightly")
    if what not in ("nightly", "verify"):
        return HttpResponseBadRequest()
    con = data.jcon()
    data.enqueue(con, "run", {"what": what})
    text = "Ночная работа начнётся на ближайшем цикле сторожа" if what == "nightly" else "Сверка новых импортов запущена"
    return toast(HttpResponse(""), text)


# ---------------------------------------------------------------- решения
DECISION_TEXT = {
    "quarantine": "файл уйдёт в карантин", "keep": "отмечено как правильный трек",
    "keep_a": "оставлен A, B уйдёт в карантин", "keep_b": "оставлен B, A уйдёт в карантин",
    "keep_both": "оставлены обе копии", "different": "оставлены обе: разные песни или версии",
    "accept": "кандидат будет принят, теги перепишутся", "never": "больше не искать",
    "asis": "оставлено как есть", "replace": "звук заменится загруженным файлом", "dismiss": "вопрос снят",
    "uncensor": "звук заменится оригиналом без цензуры", "keep_censored": "оставлено как есть",
}

CARD_TPL = {"asis": "pult/_asis_row.html", "censored": "pult/_censor_card.html"}


def _card(request, con, rid):
    r = con.execute("SELECT * FROM reviews WHERE id=?", (rid,)).fetchone()
    if r is None:
        raise Http404
    cards = [c for c in data.review_cards(con, r["kind"], limit=100000) if c["row"]["id"] == rid]
    if not cards:
        p = data.loads(r["payload"], {}) or {}
        cards = [{"row": r, "p": p, "verify": r["key"].startswith("verify:"), "files": p.get("files") or [],
                  "exists": True, "live": {}}]
    return cards[0]


def review(request):
    tab = request.GET.get("tab", "subs")
    kind = {"subs": "substitution", "dups": "duplicate", "asis": "asis", "cens": "censored"}.get(tab, "substitution")
    con = data.jcon()
    return render(request, "pult/review.html", {
        "tab": tab, "cards": data.review_cards(con, kind), "counts": data.review_counts(con),
        "ref_ok": float(jdb.setting(con, "ref_ok")), "ref_bad": float(jdb.setting(con, "ref_bad"))})


@require_POST
def review_decide(request, rid):
    decision = request.POST.get("decision", "")
    con = data.jcon()
    r = con.execute("SELECT * FROM reviews WHERE id=?", (rid,)).fetchone()
    if r is None or r["status"] != "open":
        return toast(HttpResponse(""), "Этот вопрос уже решён")
    p = data.loads(r["payload"], {}) or {}
    kind = r["kind"]
    files = p.get("files") or []

    if kind == "substitution" and r["key"].startswith("verify:"):
        if decision == "quarantine":
            data.enqueue(con, "quarantine", {"item_id": p.get("item_id"), "reason": "substitution",
                                             "similarity": p.get("similarity")}, rid)
        elif decision not in ("keep", "dismiss"):
            return HttpResponseBadRequest()
    elif kind in ("substitution", "duplicate"):
        if decision in ("keep_a", "keep_b") and len(files) == 2:
            keep, drop = (files[0], files[1]) if decision == "keep_a" else (files[1], files[0])
            data.enqueue(con, "quarantine", {"item_id": drop.get("item_id"), "similarity": p.get("similarity"),
                                             "reason": "substitution" if kind == "substitution" else "duplicate",
                                             "kept": keep.get("path")}, rid)
        elif decision not in ("keep_both", "different", "dismiss"):
            return HttpResponseBadRequest()
    elif kind == "asis":
        if decision == "accept":
            cand = p.get("candidate") or {}
            if not cand.get("track_id"):
                return toast(HttpResponse(""), "У кандидата нет идентификатора — принять нечего")
            data.enqueue(con, "accept", {"item_id": p.get("item_id"), "track_id": cand["track_id"]}, rid)
        elif decision not in ("never", "asis", "dismiss"):
            return HttpResponseBadRequest()
    elif kind == "censored":
        if decision == "uncensor":
            f = p.get("file")
            if not f or not data.inside(f, env.UPLOADS_DIR) or not os.path.isfile(f):
                return toast(HttpResponse(""), "Звука оригинала уже нет — замените вручную загрузкой файла")
            data.enqueue(con, "replace", {"item_id": p.get("item_id"), "file": f, "by": "panel",
                                          "censor": {"spots": p.get("spots"), "source": p.get("source")}}, rid)
        elif decision == "keep_censored":
            # оставлено как есть: uncensor.py больше не спрашивает про этот файл
            con.execute("UPDATE censor SET verdict='kept', checked_at=? WHERE item_id=?", (jdb.now(), p.get("item_id")))
        elif decision != "dismiss":
            return HttpResponseBadRequest()
    else:
        return HttpResponseBadRequest()

    con.execute("UPDATE reviews SET status='resolved', decision=?, decided_at=? WHERE id=?",
                (decision, jdb.now(), rid))
    c = _card(request, con, rid)
    return toast(render(request, CARD_TPL.get(kind, "pult/_card.html"),
                        {"c": c, "resolved_text": DECISION_TEXT.get(decision, decision)}),
                 "Решено: " + DECISION_TEXT.get(decision, decision))


@require_POST
def review_undo(request, rid):
    con = data.jcon()
    started = con.execute("SELECT id FROM actions WHERE review_id=? AND status IN ('running','done')", (rid,)).fetchone()
    if started is not None:
        return toast(HttpResponse(status=204), "Уже выполнено — вернуть можно в журнале или карантине")
    con.execute("UPDATE actions SET status='cancelled', finished_at=? WHERE review_id=? AND status='pending'",
                (jdb.now(), rid))
    con.execute("UPDATE reviews SET status='open', decision=NULL, decided_at=NULL WHERE id=?", (rid,))
    c = _card(request, con, rid)
    if c["row"]["kind"] == "censored":
        # «оставить» отменено — вопрос снова открыт, uncensor.py его не трогает
        con.execute("UPDATE censor SET verdict='censored' WHERE item_id=? AND verdict='kept'", (c["p"].get("item_id"),))
    return toast(render(request, CARD_TPL.get(c["row"]["kind"], "pult/_card.html"),
                        {"c": c, "ref_ok": float(jdb.setting(con, "ref_ok")), "ref_bad": float(jdb.setting(con, "ref_bad"))}),
                 "Решение отменено")


def _save_upload(f, prefix):
    if f.size > settings.UPLOAD_LIMIT:
        raise ValueError("файл больше %d МБ" % (settings.UPLOAD_LIMIT // 1048576))
    os.makedirs(env.UPLOADS_DIR, exist_ok=True)
    ext = os.path.splitext(f.name)[1].lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,5}", ext or ""):
        ext = ""
    path = os.path.join(env.UPLOADS_DIR, "%s-%d%s" % (prefix, int(time.time() * 1000), ext))
    with open(path, "wb") as out:
        for chunk in f.chunks():
            out.write(chunk)
    return path


AUDIO_EXT = (".mp3", ".flac", ".m4a", ".opus", ".ogg", ".wav", ".aac")


@require_POST
def review_replace(request, rid):
    con = data.jcon()
    r = con.execute("SELECT * FROM reviews WHERE id=?", (rid,)).fetchone()
    f = request.FILES.get("file")
    if r is None or f is None:
        return HttpResponseBadRequest()
    if os.path.splitext(f.name)[1].lower() not in AUDIO_EXT:
        return toast(HttpResponse(status=204), "Нужен звуковой файл: mp3, flac, m4a, opus, ogg, wav")
    p = data.loads(r["payload"], {}) or {}
    item_id = p.get("item_id") or ((p.get("files") or [{}])[0].get("item_id"))
    try:
        path = _save_upload(f, "replace-%d" % rid)
    except ValueError as e:
        return toast(HttpResponse(status=204), str(e))
    data.enqueue(con, "replace", {"item_id": item_id, "file": path}, rid)
    con.execute("UPDATE reviews SET status='resolved', decision='replace', decided_at=? WHERE id=?", (jdb.now(), rid))
    c = _card(request, con, rid)
    return toast(render(request, "pult/_card.html", {"c": c, "resolved_text": DECISION_TEXT["replace"]}),
                 "Файл принят: сторож заменит звук и перенесёт теги")


# ---------------------------------------------------------------- новинки
def releases(request):
    f = request.GET.get("f", "all")
    con = data.jcon()
    counts = data.release_counts(con)
    return render(request, "pult/releases.html", {
        "f": f, "rels": data.releases(con, f), "counts": counts, "live": data.busy(con),
        "auto": jdb.setting(con, "auto_download") == "1",
        "artists_n": con.execute("SELECT count(*) FROM artists WHERE follow=1 AND excluded=0 AND deezer_id IS NOT NULL").fetchone()[0]})


def _rel_card(request, con, rel_id, text):
    rels = [x for x in data.releases(con, None) if x["row"]["id"] == rel_id]
    if not rels:
        return toast(HttpResponse(""), text)
    return toast(render(request, "pult/_release.html", {"x": rels[0]}), text)


@require_POST
def release_get(request, rel_id):
    con = data.jcon()
    r = con.execute("SELECT status FROM releases WHERE id=?", (rel_id,)).fetchone()
    retry = r is not None and r["status"] == "failed"
    # повтор после «не скачалось» докачивает только то, чего нет в фонотеке
    data.enqueue(con, "download", {"release_id": rel_id, "retry": 1} if retry else {"release_id": rel_id})
    con.execute("UPDATE releases SET status='queued', decided_at=?, note=NULL WHERE id=?", (jdb.now(), rel_id))
    return _rel_card(request, con, rel_id, "Повторю: докачаю то, чего нет в фонотеке" if retry
                     else "В очереди на скачивание: downtify, потом сверка по превью")


@require_POST
def release_get_alt(request, rel_id):
    """«Не скачалось», потому что в Spotify только версия другой длины, — взять её."""
    con = data.jcon()
    data.enqueue(con, "download", {"release_id": rel_id, "retry": 1, "alt": 1})
    con.execute("UPDATE releases SET status='queued', decided_at=?, note=NULL WHERE id=?", (jdb.now(), rel_id))
    return _rel_card(request, con, rel_id, "Скачаю версию из Spotify, хоть длина и другая")


@require_POST
def release_get_all(request):
    """Все ждущие решения — в очередь разом (когда «качать сразу» выключено)."""
    con = data.jcon()
    n = 0
    for r in con.execute("SELECT id, counts FROM releases WHERE status='new'").fetchall():
        c = data.loads(r["counts"], {}) or {}
        if not c.get("get"):
            continue
        data.enqueue(con, "download", {"release_id": r["id"]})
        con.execute("UPDATE releases SET status='queued', decided_at=? WHERE id=?", (jdb.now(), r["id"]))
        n += 1
    resp = toast(HttpResponse(""), "В очередь на скачивание: %d" % n)
    resp["HX-Redirect"] = "/releases/?f=work"
    return resp


@require_POST
def release_retry_all(request):
    """Все «не скачалось» — ещё раз, докачивая только недостающее."""
    con = data.jcon()
    n = 0
    for r in con.execute("SELECT id FROM releases WHERE status='failed'").fetchall():
        data.enqueue(con, "download", {"release_id": r["id"], "retry": 1})
        con.execute("UPDATE releases SET status='queued', decided_at=?, note=NULL WHERE id=?", (jdb.now(), r["id"]))
        n += 1
    resp = toast(HttpResponse(""), "Повторю скачивание: %d" % n)
    resp["HX-Redirect"] = "/releases/?f=work"
    return resp


@require_POST
def release_skip(request, rel_id):
    con = data.jcon()
    con.execute("UPDATE releases SET status='skipped', decided_at=? WHERE id=?", (jdb.now(), rel_id))
    return _rel_card(request, con, rel_id, "Релиз пропущен, больше не предложу")


@require_POST
def set_flag(request):
    key = request.POST.get("key")
    if key not in ("auto_download", "follow_enabled", "censor_enabled", "censor_auto"):
        return HttpResponseBadRequest()
    on = request.POST.get("value") in ("1", "on", "true")
    con = data.jcon()
    jdb.set_setting(con, key, "1" if on else "0")
    text = {"auto_download": ("Новинки будут качаться сразу", "Новинки ждут подтверждения"),
            "follow_enabled": ("Слежение за новинками включено", "Слежение за новинками выключено"),
            "censor_enabled": ("Проверка цензуры включена", "Проверка цензуры выключена"),
            "censor_auto": ("Подтверждённая цензура заменяется сразу", "Цензура только вопросом в пульте")}[key]
    return toast(HttpResponse(status=204), text[0] if on else text[1])


# ---------------------------------------------------------------- исполнители
def artists(request):
    f = request.GET.get("f", "all")
    con = data.jcon()
    return render(request, "pult/artists.html", {
        "f": f, "rows": data.artists(con, f), "counts": data.artist_counts(con),
        "min_tracks": jdb.setting(con, "follow_min_tracks")})


def _library():
    import discography as disco
    return disco.Library()


def _search(q):
    import discography as disco
    return disco.search_artists(q, _library())


def artists_search(request):
    q = request.GET.get("q", "").strip()
    if not q:
        return HttpResponse("")
    try:
        cands = _search(q)
    except Exception as e:
        return HttpResponse('<p class="muted">Deezer не ответил: %s</p>' % str(e)[:80])
    # гость исполнителей не заводит в слежку — только разбирает дискографию
    mode = "disco" if auth.guest_of(request) is not None else request.GET.get("mode", "follow")
    return render(request, "pult/_cands.html", {"cands": cands, "q": q, "mode": mode})


def _ensure_artist(con, deezer_id, name, picture, follow):
    """Строка исполнителя под этот Deezer-ID: найти или завести."""
    row = con.execute("SELECT * FROM artists WHERE deezer_id=?", (str(deezer_id),)).fetchone()
    if row is None:
        import discography as disco
        for r in con.execute("SELECT * FROM artists WHERE deezer_id IS NULL"):
            if disco.name_keys(r["name"]) & disco.name_keys(name):
                row = r
                break
    if row is None:
        aid = con.execute("INSERT INTO artists(name, source, follow, deezer_id, deezer_name, picture, created_at) "
                          "VALUES (?, 'manual', ?, ?, ?, ?, ?)",
                          (name, 1 if follow else 0, str(deezer_id), name, picture, jdb.now())).lastrowid
        return aid
    con.execute("UPDATE artists SET deezer_id=?, deezer_name=?, picture=COALESCE(?, picture), attention=NULL, info=NULL"
                "%s WHERE id=?" % (", follow=1, excluded=0" if follow else ""),
                (str(deezer_id), name, picture, row["id"]))
    return row["id"]


@require_POST
def artists_add(request):
    con = data.jcon()
    did, name = request.POST.get("deezer_id"), request.POST.get("name", "").strip()
    if not did or not name:
        return HttpResponseBadRequest()
    _ensure_artist(con, did, name, request.POST.get("picture") or None, follow=True)
    resp = toast(HttpResponse(""), "%s — в списке, новинки проверятся ночью" % name)
    resp["HX-Refresh"] = "true"
    return resp


@require_POST
def artist_follow(request, aid):
    con = data.jcon()
    on = request.POST.get("value") in ("1", "on", "true")
    con.execute("UPDATE artists SET follow=?, excluded=? WHERE id=?", (1 if on else 0, 0 if on else 1, aid))
    name = con.execute("SELECT name FROM artists WHERE id=?", (aid,)).fetchone()
    return toast(HttpResponse(status=204), "%s: %s" % (name["name"] if name else "", "слежу" if on else "не слежу"))


@require_POST
def artist_pick(request, aid):
    con = data.jcon()
    did, name = request.POST.get("deezer_id"), request.POST.get("name", "")
    other = con.execute("SELECT name FROM artists WHERE deezer_id=? AND id!=?", (did, aid)).fetchone()
    if other is not None:
        return toast(HttpResponse(status=204), "Этот исполнитель уже в списке как «%s»" % other["name"])
    con.execute("UPDATE artists SET deezer_id=?, deezer_name=?, picture=?, attention=NULL, info=NULL WHERE id=?",
                (did, name, request.POST.get("picture") or None, aid))
    resp = toast(HttpResponse(""), "Выбран %s" % name)
    resp["HX-Refresh"] = "true"
    return resp


# ---------------------------------------------------------------- дискография
def discography(request):
    con = data.jcon()
    aid = request.GET.get("artist")
    ctx = {"q": request.GET.get("q", "")}
    if aid and aid.isdigit():
        # по умолчанию всё, кроме инструменталов и прочих версий; фиты включены
        flags = {k: request.GET.get(k, "1" if k != "versions" else "0") == "1"
                 for k in ("albums", "singles", "versions", "feats")}
        ctx["d"] = data.discography(con, int(aid), **flags)
        ctx["jobs_running"] = con.execute("SELECT id FROM jobs WHERE status='running' AND json_extract(params, '$.artist_id')=?",
                                          (int(aid),)).fetchone()
    ctx["recent"] = con.execute(
        "SELECT a.id, a.name, count(r.id) n FROM artists a JOIN releases r ON r.artist_id=a.id "
        "WHERE r.tracks_total IS NOT NULL GROUP BY a.id ORDER BY max(r.id) DESC LIMIT 8").fetchall()
    guest = auth.guest_of(request)
    if guest is not None:
        today = data.guest_artists_today(con, guest)
        ctx["quota"] = {"used": len(today), "limit": data.guest_limit(con),
                        "this": bool(aid and aid.isdigit() and int(aid) in today)}
    return render(request, "pult/discography.html", ctx)


def _run_job(job_id, artist_id, deezer_id, name):
    con = data.jcon()
    try:
        import discography as disco
        lib = disco.Library()
        ok_t = float(jdb.setting(con, "ref_ok"))

        def progress(n, total, title):
            con.execute("UPDATE jobs SET progress=? WHERE id=?", ("релиз %d из %d · %s" % (n, total, title), job_id))

        rels = disco.resolve(deezer_id, name, lib, ok_t=ok_t, progress=progress)
        disco.store(con, artist_id, rels, "known")
        con.execute("UPDATE jobs SET status='done', finished_at=?, result=? WHERE id=?",
                    (jdb.now(), json.dumps({"releases": len(rels)}), job_id))
    except Exception as e:
        traceback.print_exc()
        con.execute("UPDATE jobs SET status='failed', finished_at=?, result=? WHERE id=?",
                    (jdb.now(), str(e)[:400], job_id))


@require_POST
def disco_start(request):
    con = data.jcon()
    did, name = request.POST.get("deezer_id"), request.POST.get("name", "").strip()
    if not did or not name:
        return HttpResponseBadRequest()
    aid = _ensure_artist(con, did, name, request.POST.get("picture") or None, follow=False)
    job_id = con.execute("INSERT INTO jobs(kind, params, status, progress, started_at) VALUES "
                         "('discography', ?, 'running', 'получаю список релизов', ?)",
                         (json.dumps({"artist_id": aid, "deezer_id": did, "name": name}, ensure_ascii=False),
                          jdb.now())).lastrowid
    threading.Thread(target=_run_job, args=(job_id, aid, did, name), daemon=True).start()
    return render(request, "pult/_job.html", {"job": data.job(con, job_id), "name": name})


def disco_job(request, job_id):
    con = data.jcon()
    j = data.job(con, job_id)
    if j is None:
        raise Http404
    if j["status"] == "done":
        resp = HttpResponse("")
        resp["HX-Redirect"] = "/discography/?artist=%d" % data.loads(j["params"], {}).get("artist_id", 0)
        return resp
    p = data.loads(j["params"], {}) or {}
    return render(request, "pult/_job.html", {"job": j, "name": p.get("name", "")})


@require_POST
def disco_download(request, aid):
    con = data.jcon()
    guest = auth.guest_of(request)
    versions = request.POST.get("versions") == "1"
    ids = [int(x) for x in request.POST.getlist("rel") if x.isdigit()]
    if not ids:
        return toast(HttpResponse(status=204), "Не выбрано ни одного релиза")
    # гостю — не больше guest_artists_day исполнителей в день; релизов у
    # каждого — сколько угодно, повторно тот же исполнитель не засчитывается
    if guest is not None:
        limit = data.guest_limit(con)
        today = data.guest_artists_today(con, guest)
        if aid not in today and len(today) >= limit:
            return toast(HttpResponse(status=204), "Сегодня уже %d %s из %d — новых можно будет завтра"
                         % (len(today), _artist_word(len(today)), limit))
    n, titles = 0, []
    for rid in ids:
        rel = con.execute("SELECT id, status, title FROM releases WHERE id=? AND artist_id=?", (rid, aid)).fetchone()
        if rel is None:
            continue
        if guest is not None and rel["status"] in ("queued", "downloading", "in_library"):
            continue
        if versions:
            con.execute("UPDATE release_tracks SET decision='get' WHERE release_id=? AND verdict='version' "
                        "AND decision IS NULL", (rid,))
        data.enqueue(con, "download", {"release_id": rid, "retry": 1} if rel["status"] == "failed" else {"release_id": rid})
        con.execute("UPDATE releases SET status='queued', decided_at=?, note=NULL WHERE id=?", (jdb.now(), rid))
        if guest is not None:
            con.execute("INSERT INTO requests(release_id, guest, created_at) VALUES (?,?,?)", (rid, guest, jdb.now()))
        titles.append(rel["title"])
        n += 1
    if guest is not None and not titles:
        return toast(HttpResponse(status=204), "Это уже качается или лежит в фонотеке")
    if guest is not None and jdb.setting(con, "notify_requests") == "1":
        a = con.execute("SELECT coalesce(deezer_name, name) FROM artists WHERE id=?", (aid,)).fetchone()
        data.notify("beets: %s скачивает %s — %s%s" % (
            guest, a[0] if a else "?", ", ".join(titles[:5]), " и ещё %d" % (len(titles) - 5) if len(titles) > 5 else ""))
    resp = toast(HttpResponse(""), "В очередь на скачивание: %d %s" % (n, _plural(n, "релиз", "релиза", "релизов")))
    resp["HX-Redirect"] = "/requests/" if guest is not None else "/releases/?f=work"
    return resp


def _plural(n, one, few, many):
    n = abs(n) % 100
    if 11 <= n <= 14:
        return many
    return one if n % 10 == 1 else few if 2 <= n % 10 <= 4 else many


def _artist_word(n):
    return _plural(n, "исполнитель", "исполнителя", "исполнителей")


# ---------------------------------------------------------------- гости
def _login_url(request):
    origin = (os.environ.get("PANEL_ORIGINS", "").split(",")[0] or "").strip()
    return (origin.rstrip("/") + "/login") if origin else request.build_absolute_uri("/login")


def _guests(request, con, text=None, reveal=None):
    resp = render(request, "pult/_guests.html", {"guests": data.guests_list(con), "reveal": reveal,
                                                 "login_url": _login_url(request)})
    return toast(resp, text) if text else resp


def guests_view(request):
    con = data.jcon()
    return render(request, "pult/guests.html", {"guests": data.guests_list(con), "limit": data.guest_limit(con),
                                                "login_url": _login_url(request)})


@require_POST
def guest_add(request):
    con = data.jcon()
    name = request.POST.get("name", "").strip()
    pw, err = data.guest_create(con, name)
    if err:
        return toast(HttpResponse(status=204), err)
    return _guests(request, con, "Гость %s заведён" % name, {"name": name, "password": pw, "new": True})


@require_POST
def guest_reset(request):
    con = data.jcon()
    name = request.POST.get("name", "")
    pw = data.guest_reset(con, name)
    if pw is None:
        return toast(HttpResponse(status=204), "Такого гостя нет")
    return _guests(request, con, "Новый пароль для %s; старый больше не подходит" % name,
                   {"name": name, "password": pw, "new": False})


@require_POST
def guest_toggle(request):
    con = data.jcon()
    name = request.POST.get("name", "")
    on = request.POST.get("on") == "1"
    con.execute("UPDATE guests SET disabled=? WHERE name=?", (0 if on else 1, name))
    return _guests(request, con, ("%s снова может входить" if on else "%s отключён: вход и открытые страницы закрыты") % name)


@require_POST
def guest_delete(request):
    con = data.jcon()
    name = request.POST.get("name", "")
    con.execute("DELETE FROM guests WHERE name=?", (name,))
    return _guests(request, con, "Гость %s удалён; его заявки остаются в истории" % name)


def release_progress(request):
    """Блоки прогресса живых релизов страницы одним ответом (hx-swap-oob).
    Страница опрашивает раз в 3 с одним запросом, а не каждый блок сам: при
    400 релизах в работе поблочный опрос съедал процессор пульта (2026-11-30).
    Адрес под /requests/, чтобы его видели и гости, — но только по своим заявкам."""
    con = data.jcon()
    ids = [int(x) for x in request.GET.get("ids", "").split(",") if x.isdigit()][:300]
    guest = auth.guest_of(request)
    if guest is not None and ids:
        mine = {r[0] for r in con.execute("SELECT release_id FROM requests WHERE guest=? AND release_id IN (%s)"
                                          % ",".join("?" * len(ids)), [guest] + ids)}
        ids = [i for i in ids if i in mine]
    lib = data.lcon_or_none()
    try:
        parts = []
        for i in ids:
            p = data.release_progress(con, i, final=True, lib=lib)
            # показывать больше нечего (релиз снова «ждёт решения» и т. п.) — блок убрать, иначе он опрашивался бы вечно
            parts.append(render(request, "pult/_progress.html", {"p": p, "oob": True}).content.decode() if p
                         else '<div id="prog-%d" hx-swap-oob="delete"></div>' % i)
    finally:
        if lib is not None:
            lib.close()
    return HttpResponse("".join(parts))


def requests_view(request):
    """Заявки гостей: гостю — свои, хозяину — все или одного гостя (?guest=)."""
    con = data.jcon()
    guest = auth.guest_of(request)
    only = guest or request.GET.get("guest") or None
    return render(request, "pult/requests.html", {"reqs": data.requests_list(con, only), "limit": data.guest_limit(con),
                                                  "live": data.busy(con),
                                                  "today": len(data.guest_artists_today(con, guest)) if guest else None,
                                                  "only": None if guest else only})


@require_POST
def disco_track(request, tid):
    decision = request.POST.get("decision")
    if decision not in ("get", "skip"):
        return HttpResponseBadRequest()
    con = data.jcon()
    con.execute("UPDATE release_tracks SET decision=? WHERE id=?", (decision, tid))
    return toast(HttpResponse(""), "Будет скачан отдельно" if decision == "get" else "Отмечено: уже есть")


# ---------------------------------------------------------------- обложки
def covers(request):
    con = data.jcon()
    lib = data.library_stats()
    missing = jdb.meta_get(con, "art_missing")
    return render(request, "pult/covers.html", {
        "cards": data.cover_cards(con), "recent": data.recent_covers(con),
        "art_pct": round(100.0 * (lib["tracks"] - int(missing)) / lib["tracks"], 1) if missing and lib["tracks"] else None,
        "missing": missing})


@require_POST
def cover_upload(request, rid):
    from PIL import Image, UnidentifiedImageError
    con = data.jcon()
    r = con.execute("SELECT * FROM reviews WHERE id=? AND kind='cover'", (rid,)).fetchone()
    f = request.FILES.get("image")
    if r is None or f is None:
        return HttpResponseBadRequest()
    try:
        img = Image.open(f)
        img.load()
    except (UnidentifiedImageError, OSError):
        return toast(HttpResponse(status=204), "Это не картинка: нужен JPG, PNG или WebP")
    img = img.convert("RGB")
    img.thumbnail((1500, 1500))
    os.makedirs(env.UPLOADS_DIR, exist_ok=True)
    path = os.path.join(env.UPLOADS_DIR, "cover-%d-%d.jpg" % (rid, int(time.time())))
    img.save(path, "JPEG", quality=92)
    p = data.loads(r["payload"], {}) or {}
    data.enqueue(con, "set_cover", {"item_ids": p.get("item_ids") or [], "image": path}, rid)
    con.execute("UPDATE reviews SET status='resolved', decision='uploaded', decided_at=? WHERE id=?", (jdb.now(), rid))
    return toast(render(request, "pult/_cover_done.html", {"p": p, "w": img.width, "h": img.height}),
                 "Обложка ляжет в %d %s" % (len(p.get("item_ids") or []), "файл" if len(p.get("item_ids") or []) == 1 else "файлов"))


# ---------------------------------------------------------------- карантин
def quarantine(request):
    f = request.GET.get("f", "all")
    reason = {"dup": "duplicate", "sub": "substitution", "broken": "broken", "failed": "import_failed"}.get(f)
    offset = int(request.GET.get("offset", 0) or 0)
    con = data.jcon()
    rows = data.quarantine(con, reason, offset)
    ctx = {"f": f, "rows": rows, "sum": data.quarantine_summary(con), "next": offset + len(rows) if len(rows) >= 150 else None}
    if request.headers.get("HX-Request") and offset:
        return render(request, "pult/_q_rows.html", ctx)
    return render(request, "pult/quarantine.html", ctx)


@require_POST
def q_restore(request, qid):
    con = data.jcon()
    r = con.execute("SELECT * FROM quarantine WHERE id=?", (qid,)).fetchone()
    if r is None or r["status"] != "held":
        return toast(HttpResponse(status=204), "Этого файла в карантине уже нет")
    if r["reason"] == "broken":
        return toast(HttpResponse(status=204), "Битый файл возвращать бессмысленно — его надо перекачать")
    from_incoming = str(r["original_path"]).startswith(env.INCOMING_DIR + "/")
    data.enqueue(con, "import" if from_incoming else "restore", {"quarantine_id": qid})
    return toast(HttpResponse('<span class="pill info">возвращается</span>'),
                 "Импортируется рядом с имеющейся копией" if from_incoming else "Файл вернётся на прежнее место")


# ---------------------------------------------------------------- журнал
def journal(request):
    f = request.GET.get("f", "all")
    offset = int(request.GET.get("offset", 0) or 0)
    con = data.jcon()
    rows = data.journal(con, f, offset)
    ctx = {"f": f, "rows": rows, "next": offset + len(rows) if len(rows) >= 100 else None}
    if request.headers.get("HX-Request") and offset:
        return render(request, "pult/_j_rows.html", ctx)
    return render(request, "pult/journal.html", ctx)


@require_POST
def j_rollback(request, eid):
    con = data.jcon()
    data.enqueue(con, "rollback", {"event_id": eid})
    return toast(HttpResponse('<span class="pill info">откатывается</span>'), "Откат поставлен в очередь сторожа")


# ---------------------------------------------------------------- настройки
PCT = "pct"
SETTINGS = {
    "nightly_hour": (int, 0, 23), "interval": (int, 30, 3600),
    "fp_same": (PCT, 50, 99), "fp_same_short": (PCT, 50, 99), "fp_ask": (PCT, 40, 95),
    "ref_ok": (PCT, 60, 99), "ref_bad": (PCT, 30, 90),
    "dupes_days": (int, 1, 90), "junk_days": (int, 1, 30), "verify_limit": (int, 0, 5000),
    "follow_min_tracks": (int, 1, 200), "follow_new_days": (int, 7, 365), "censor_limit": (int, 0, 2000),
    "guest_artists_day": (int, 1, 100),
}


def _censor_counts(con):
    c = {r["verdict"]: r["n"] for r in con.execute("SELECT verdict, count(*) n FROM censor GROUP BY verdict")}
    if c:
        c["wait"] = c.get("censored", 0) + c.get("suspect", 0)
    return c


def settings_view(request):
    con = data.jcon()
    vals = {}
    for k, (kind, lo, hi) in SETTINGS.items():
        v = jdb.setting(con, k)
        vals[k] = round(float(v) * 100) if kind == PCT else v
    return render(request, "pult/settings.html", {
        "v": vals, "follow_enabled": jdb.setting(con, "follow_enabled") == "1",
        "auto_download": jdb.setting(con, "auto_download") == "1",
        "censor_enabled": jdb.setting(con, "censor_enabled") == "1",
        "censor_auto": jdb.setting(con, "censor_auto") == "1",
        "censor": _censor_counts(con),
        "env": [("MUSIC_DIR", env.MUSIC_DIR), ("INCOMING_DIR", env.INCOMING_DIR), ("RESIDUE_DIR", env.RESIDUE_DIR),
                ("CONFIG_DIR", env.CONFIG_DIR), ("JANITOR_DIR", env.JANITOR_DIR),
                ("LOOSE_DIRS", ", ".join(p.strip("/") for p in env.LOOSE_DIRS)),
                ("SPOTIFY_DAILY", env.SPOTIFY_DAILY), ("DOWNTIFY_URL", env.DOWNTIFY_URL)]})


@require_POST
def settings_set(request):
    key = request.POST.get("key")
    if key not in SETTINGS:
        return HttpResponseBadRequest()
    kind, lo, hi = SETTINGS[key]
    try:
        v = int(float(request.POST.get("value", "")))
    except ValueError:
        return toast(HttpResponse(status=204), "Нужно число")
    if not lo <= v <= hi:
        return toast(HttpResponse(status=204), "Допустимо от %d до %d" % (lo, hi))
    con = data.jcon()
    jdb.set_setting(con, key, "%.2f" % (v / 100.0) if kind == PCT else str(v))
    return toast(HttpResponse(status=204), "Сохранено")


# ---------------------------------------------------------------- звук
def _stream(request, path):
    size = os.path.getsize(path)
    ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
    m = re.match(r"bytes=(\d*)-(\d*)", request.META.get("HTTP_RANGE", ""))
    if m and (m.group(1) or m.group(2)):
        if m.group(1):
            start = int(m.group(1))
            end = int(m.group(2)) if m.group(2) else size - 1
        else:
            start, end = max(0, size - int(m.group(2))), size - 1
        end = min(end, size - 1)
        if start > end:
            resp = HttpResponse(status=416)
            resp["Content-Range"] = "bytes */%d" % size
            return resp
        fh = open(path, "rb")
        fh.seek(start)

        def body(left=end - start + 1):
            try:
                while left > 0:
                    chunk = fh.read(min(262144, left))
                    if not chunk:
                        break
                    left -= len(chunk)
                    yield chunk
            finally:
                fh.close()

        resp = StreamingHttpResponse(body(), status=206, content_type=ctype)
        resp["Content-Range"] = "bytes %d-%d/%d" % (start, end, size)
        resp["Content-Length"] = str(end - start + 1)
    else:
        resp = FileResponse(open(path, "rb"), content_type=ctype)
        resp["Content-Length"] = str(size)
    resp["Accept-Ranges"] = "bytes"
    resp["Cache-Control"] = "private, max-age=600"
    return resp


def audio_item(request, iid):
    l = data.lcon()
    try:
        r = l.execute("SELECT path FROM items WHERE id=?", (iid,)).fetchone()
    finally:
        l.close()
    if r is None:
        raise Http404
    path = data.abspath(r["path"])
    if not data.inside(path, env.MUSIC_DIR) or not os.path.isfile(path):
        raise Http404
    return _stream(request, path)


def audio_upload(request, rid):
    """Звук оригинала для карточки цензуры: лежит в папке загрузок пульта."""
    con = data.jcon()
    r = con.execute("SELECT payload FROM reviews WHERE id=? AND kind='censored'", (rid,)).fetchone()
    f = (data.loads(r["payload"], {}) or {}).get("file") if r else None
    if not f or not data.inside(f, env.UPLOADS_DIR) or not os.path.isfile(f):
        raise Http404
    return _stream(request, f)


def audio_quarantine(request, qid):
    con = data.jcon()
    r = con.execute("SELECT path FROM quarantine WHERE id=?", (qid,)).fetchone()
    if r is None or not data.inside(r["path"], env.RESIDUE_DIR) or not os.path.isfile(r["path"]):
        raise Http404
    return _stream(request, r["path"])


def _deezer_preview(track_id):
    try:
        j = requests.get("https://api.deezer.com/track/%s" % int(track_id), timeout=20).json()
        return j.get("preview")
    except Exception:
        return None


def audio_ref(request, rid):
    """Эталон для карточки подмены: превью Spotify или свежая ссылка Deezer
    (у Deezer ссылки на превью живут недолго, хранить их бессмысленно)."""
    con = data.jcon()
    r = con.execute("SELECT payload FROM reviews WHERE id=?", (rid,)).fetchone()
    ref = (data.loads(r["payload"], {}) or {}).get("ref") if r else None
    if not ref:
        raise Http404
    url = _deezer_preview(ref.get("id")) if ref.get("provider") == "deezer" else ref.get("url")
    if not url or not url.startswith("https://"):
        raise Http404
    return HttpResponseRedirect(url)


def audio_deezer(request, track_id):
    url = _deezer_preview(track_id)
    if not url or not url.startswith("https://"):
        raise Http404
    return HttpResponseRedirect(url)
