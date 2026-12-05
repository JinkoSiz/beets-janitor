#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Доводка свежего сразу после закачки, а не ночью.

Заказал человек альбом — хочет слушать сейчас. А сразу после разбора
incoming шли только импорт, postimport, verify --new и копии fill.py, всё
остальное ждало ночи: до consolidate дорожки лежат в «Non-Album/…», альбом
бывает разбит на куски, имена не приведены, нет обложек, цензура на месте
(пожелание хозяина 2026-11-29).

Здесь — та же ночная цепочка, как только в фонотеке появилось свежее:

  fixnames → normalize → albumgroup → dedup → consolidate   вся фонотека
  covers --since                                            только свежее
  uncensor --since                                          только свежее, свой лимит

Первые пять идут по всей фонотеке: им нужен её общий вид (самое частое
написание имени, обложка, общая у дорожек одного релиза, пары «исполнитель
альбома + название»), а на 12 тыс. дорожек это минут шесть. Обложки и
цензура ходят в сеть, поэтому только по свежему. Цензура ещё и делит YouTube
с закачками downtify: пока что-то качается или стоит пауза YouTube, она
ждёт — дойдёт на следующем круге или ночью (у неё своя отметка).

Когда запускать, решает сам скрипт, сторож зовёт его на каждом круге:
- свежего нет — выходит молча;
- что-то ещё качается — ждёт, чтобы не гонять цепочку на каждую пачку
  файлов. Не ждёт, если какой-то релиз уже доехал (follow.py кладёт его в
  finish_pending) или свежее лежит дольше WAIT_MIN минут.

В конце — строка в Telegram по доехавшим новинкам (вышли не раньше
notify_new_days дней назад): «новинки, можно слушать», с именем гостя, если
заявка его. Остальное доехавшее в Telegram не пишется. Navidrome подхватывает перемены сам
(watcher), отдельное сканирование не нужно.

Ночной прогон остаётся страховкой по всей фонотеке.

  finish.py [--dry] [--force]     --force — не ждать конца закачек
  finish.py --mark                всё, что сейчас в фонотеке, считать доведённым
                                  (зовёт ночной прогон в конце: он сделал то же самое)
"""
import json
import os
import sqlite3
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import env  # noqa: E402
import janitordb as jdb  # noqa: E402

DRY = "--dry" in sys.argv
FORCE = "--force" in sys.argv
FLAGS = {"--dry", "--force", "--mark"}
HERE = os.path.dirname(os.path.abspath(__file__))
WAIT_MIN = 30          # свежее лежит дольше — доводим, даже если ещё что-то качается
FIRST_HOURS = 12       # первый запуск: насколько назад считать свежим

# шаг, потолок времени, ключи. Порядок — как ночью
CHAIN = [
    ("fixnames", 600, []),
    ("normalize", 900, []),
    ("albumgroup", 900, []),
    ("dedup", 900, []),
    ("consolidate", 1800, []),
]


def fresh(since):
    """Дорожки, добавленные в фонотеку после since: (сколько, самая ранняя, самая поздняя)."""
    con = sqlite3.connect("file:%s?mode=ro" % env.LIBRARY_DB, uri=True, timeout=30)
    try:
        n, lo, hi = con.execute("SELECT COUNT(*), MIN(added), MAX(added) FROM items WHERE added > ?",
                                (since,)).fetchone()
    finally:
        con.close()
    return n, float(lo or 0), float(hi or 0)


def busy(con):
    return con.execute("SELECT COUNT(*) FROM releases WHERE status IN ('queued', 'downloading')").fetchone()[0]


def youtube_paused():
    try:
        import download
        return download.youtube_paused()
    except Exception:
        return ""


def pending(con):
    return [int(x) for x in jdb.loads(jdb.meta_get(con, "finish_pending"), []) or []]


def run(name, tmo, args):
    """Шаг цепочки. Статистику шага в файл сторожа не пишем: там статистика
    самой доводки, а не её шагов."""
    cmd = [sys.executable, os.path.join(HERE, name + ".py")] + args + (["--dry"] if DRY else [])
    child = dict(os.environ)
    child.pop("JANITOR_STATS_OUT", None)
    print("-- доводка: %s" % " ".join([name] + args))
    sys.stdout.flush()
    t = time.time()
    try:
        rc = subprocess.run(cmd, env=child, timeout=tmo).returncode
    except subprocess.TimeoutExpired:
        print("!! доводка: %s не уложился в %d с" % (name, tmo))
        return "timeout"
    if rc:
        print("!! доводка: %s упал (код %d)" % (name, rc))
        return "failed"
    print("   %s: %d с" % (name, time.time() - t))
    return "ok"


def notify(text):
    """Как data.notify в пульте: .msg в SPOOL_DIR, через переименование."""
    d = os.environ.get("SPOOL_DIR", "")
    if DRY or not d or not os.path.isdir(d):
        print(text)
        return
    base = os.path.join(d, "beets-finish-%d" % int(time.time() * 1000))
    try:
        with open(base + ".tmp", "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(base + ".tmp", base + ".msg")
    except OSError as e:
        print("!! уведомление не записалось: %s" % e)


DIGEST_LINES = 20     # релизов в одном сообщении, остальное — «…и ещё N»


def plural(n, one, few, many):
    n = abs(n) % 100
    if 11 <= n <= 19:
        return many
    return one if n % 10 == 1 else few if 2 <= n % 10 <= 4 else many


def flush_digest(con, force=False):
    """Отправить накопленное «готово» одним сообщением — не чаще раза в
    finish_digest_min минут, а когда закачек в работе нет — сразу.
    2026-11-30 сообщение уходило на каждую доводку, а при сотнях заявок
    релизы доезжают каждые несколько минут — Telegram заваливало."""
    digest = jdb.loads(jdb.meta_get(con, "finish_digest"), []) or []
    if not digest:
        return 0
    last = float(jdb.meta_get(con, "finish_digest_at") or 0)
    every = float(jdb.setting(con, "finish_digest_min") or 60) * 60
    idle = not busy(con)
    if not (force or idle or time.time() - last >= every):
        return 0
    n = len(digest)
    head = "beets: новинки, можно слушать — %d %s" % (n, plural(n, "релиз", "релиза", "релизов"))
    if idle:
        head += " (в работе больше ничего нет)"
    body = digest[:DIGEST_LINES] + (["…и ещё %d" % (n - DIGEST_LINES)] if n > DIGEST_LINES else [])
    notify(head + "\n" + "\n".join(body))
    if not DRY:
        jdb.meta_set(con, "finish_digest", "[]")
        jdb.meta_set(con, "finish_digest_at", time.time())
    return n


def announce(con, ids):
    """«Готово, можно слушать» по релизам, ставшим «в фонотеке»: в сводку,
    уходит она через flush_digest. Только новинки — релизы, вышедшие не раньше
    notify_new_days дней назад: о докачанном старом, дополненных альбомах и
    заявках на дискографию владелец знать не хочет (2026-12-05)."""
    days = int(jdb.setting(con, "notify_new_days") or 14)
    cutoff = time.strftime("%Y-%m-%d", time.localtime(time.time() - days * 86400))
    lines = []
    for rid in ids:
        r = con.execute("SELECT r.title, r.status, r.release_date, r.type, a.name AS artist FROM releases r "
                        "LEFT JOIN artists a ON a.id=r.artist_id WHERE r.id=?", (rid,)).fetchone()
        if r is None or r["status"] != "in_library":
            continue
        if (r["release_date"] or "") < cutoff:
            continue
        who = [g[0] for g in con.execute("SELECT DISTINCT guest FROM requests WHERE release_id=? ORDER BY guest",
                                         (rid,))]
        lines.append("• %s — %s%s, %s%s" % (r["artist"] or "?", r["title"],
                                         " (%s)" % r["type"] if r["type"] and r["type"] != "album" else "",
                                         r["release_date"], " (заявка: %s)" % ", ".join(who) if who else ""))
    if lines and not DRY:
        digest = jdb.loads(jdb.meta_get(con, "finish_digest"), []) or []
        jdb.meta_set(con, "finish_digest", json.dumps(digest + lines, ensure_ascii=False))
    return len(lines)


def write_stats(stats):
    out = os.environ.get("JANITOR_STATS_OUT")
    if out and not DRY:
        with open(out, "w", encoding="utf-8") as f:
            json.dump(stats, f, ensure_ascii=False)


def main():
    if any(a not in FLAGS for a in sys.argv[1:]):
        sys.exit(__doc__)
    con = jdb.connect()
    now = time.time()
    if "--mark" in sys.argv:
        # цензуру не отмечаем: ночью её мог не пустить YouTube
        n, _, last = fresh(float(jdb.meta_get(con, "finish_since") or 0))
        if n and not DRY:
            jdb.meta_set(con, "finish_since", last)
        return
    if jdb.setting(con, "finish_enabled") != "1":
        return
    raw = jdb.meta_get(con, "finish_since")
    if raw is None:
        since = now - FIRST_HOURS * 3600
        if not DRY:
            jdb.meta_set(con, "finish_since", since)
            con.commit()
    else:
        since = float(raw)
    censor_since = float(jdb.meta_get(con, "finish_censor_since") or since)

    n, first, last = fresh(min(since, censor_since))
    n_main = fresh(since)[0] if censor_since < since else n
    rels = pending(con)
    if not n and not rels:
        flush_digest(con)   # накопленное «готово» уходит по сроку, даже когда нового нет
        return

    stats = {"fresh": n_main}
    if n_main:
        downloading = busy(con)
        if downloading and not rels and not FORCE and now - first < WAIT_MIN * 60:
            print("-- доводка: свежих дорожек %d, ещё качается релизов: %d — жду" % (n_main, downloading))
            write_stats({"fresh": n_main, "waited": downloading})
            return
        print("=== %s доводка свежего: дорожек %d, доехавших релизов %d"
              % (time.strftime("%F %T"), n_main, len(rels)))
        for name, tmo, args in CHAIN:
            stats[name] = run(name, tmo, args)
        stats["covers"] = run("covers", 1800, ["--since", "%.3f" % since])
        if not DRY:
            jdb.meta_set(con, "finish_since", last)
            con.commit()

    # цензура — свой шаг и своя отметка: ждёт, пока YouTube свободен
    # (отложенная цензура проверяется на каждом круге — пишем об этом только
    # вместе с остальной доводкой, иначе лог раз в 5 минут твердил бы одно)
    if n and jdb.setting(con, "censor_enabled") == "1":
        why = youtube_paused()
        downloading = busy(con)
        if why:
            if n_main:
                print("-- доводка: цензура позже, пауза YouTube %s" % why)
        elif downloading:
            if n_main:
                print("-- доводка: цензура позже, качается релизов: %d (YouTube один на всех)" % downloading)
        else:
            stats["uncensor"] = run("uncensor", 1800, ["--since", "%.3f" % censor_since])
            if not DRY:
                jdb.meta_set(con, "finish_censor_since", last)
                con.commit()

    if rels:
        stats["announced"] = announce(con, rels)
        if not DRY:
            left = [r for r in pending(con) if r not in rels]   # follow мог дописать за это время
            jdb.meta_set(con, "finish_pending", json.dumps(left))
            con.commit()
    flush_digest(con)
    print("=== %s доводка готова" % time.strftime("%F %T"))
    write_stats(stats)


if __name__ == "__main__":
    main()
