# -*- coding: utf-8 -*-
"""Единственное место, где живут пути и настройки.

Раньше каждый скрипт носил свои «/music» и «/config» прямо в коде, и перенести
набор на другую машину значило пройтись правкой по девяти файлам. Теперь всё
читается из окружения, а значения по умолчанию совпадают с раскладкой
образа linuxserver/beets — если вы работаете в нём, задавать не нужно ничего.

Переменные (все необязательные):

  MUSIC_DIR       фонотека, куда beets складывает разобранное      /music
  INCOMING_DIR    папка, куда падают новые файлы                   /incoming
  RESIDUE_DIR     карантин: убранные копии и битые файлы           /residue
  CONFIG_DIR      конфиги beets, база, журналы и логи              /config
  JANITOR_DIR     общая база набора и загрузки пульта      CONFIG_DIR/janitor
  LIBRARY_DB      база beets (пульт читает её напрямую)   CONFIG_DIR/library.db
  DOWNTIFY_URL    куда отправлять скачивание           http://downtify:8000
  LOOSE_DIRS      папки-свалки, где лежат одиночные файлы,
                  а не собранные альбомы (через запятую)
  FPCALC          путь к fpcalc из chromaprint                     fpcalc
  SPOTIFY_DAILY   дневной потолок запросов к Spotify (ключ фонотеки) 500
"""
import os


def _dir(name, default):
    return os.environ.get(name, default).rstrip("/") or "/"


MUSIC_DIR = _dir("MUSIC_DIR", "/music")
INCOMING_DIR = _dir("INCOMING_DIR", "/incoming")
RESIDUE_DIR = _dir("RESIDUE_DIR", "/residue")
CONFIG_DIR = _dir("CONFIG_DIR", "/config")

# Карантин делится надвое: копии, которые можно вернуть, и то, что не читается.
DUPES_DIR = os.path.join(RESIDUE_DIR, "_dupes")
BROKEN_DIR = os.path.join(RESIDUE_DIR, "_broken")

# Конфиг beets, которым скрипты открывают библиотеку. Отдельный от основного:
# в нём нет ни плагинов, ни импортных правил — только путь к базе и к файлам,
# чтобы открытие библиотеки не тянуло за собой сеть и плагины.
LIBRARY_CONFIG = os.path.join(CONFIG_DIR, "library.yaml")

# Папка набора: общая база (прогоны, журнал, очередь решений и действий),
# загрузки из пульта, пульс сторожа. Отдельная от конфига beets нарочно:
# пульту она монтируется на запись, а весь остальной CONFIG_DIR — только на
# чтение, так что из пульта не испортить ни базу beets, ни ключи.
JANITOR_DIR = _dir("JANITOR_DIR", os.path.join(CONFIG_DIR, "janitor"))
JANITOR_DB = os.environ.get("JANITOR_DB", os.path.join(JANITOR_DIR, "janitor.db"))
UPLOADS_DIR = os.path.join(JANITOR_DIR, "uploads")
# сторож пишет сюда, чем занят; пульт показывает это в подвале меню
HEARTBEAT = os.path.join(JANITOR_DIR, "heartbeat")
# пульт касается этого файла, положив действие: сторож не ждёт конца
# пятиминутной паузы и выполняет его сразу
WAKE = os.path.join(JANITOR_DIR, "wake")
RUN_FLAG = os.path.join(JANITOR_DIR, "run-now")

# База beets. Скрипты внутри beets-watch открывают её через beets, а пульт и
# разбор дискографии читают напрямую, только на чтение.
LIBRARY_DB = os.environ.get("LIBRARY_DB", os.path.join(CONFIG_DIR, "library.db"))

# downtify: куда отправлять скачивание. Файлы он кладёт в incoming сам.
DOWNTIFY_URL = os.environ.get("DOWNTIFY_URL", "http://downtify:8000").rstrip("/")

# Служебные файлы. Держим рядом с базой: их содержимое бессмысленно без неё.
JOURNAL = os.path.join(CONFIG_DIR, "applied.jsonl")
RETRY_STATE = os.path.join(CONFIG_DIR, ".retried")
CONSOLIDATE_LOG = os.path.join(CONFIG_DIR, "consolidate.log")
CONSOLIDATE_JOURNAL = os.path.join(CONFIG_DIR, "consolidate.journal")
DUPES_LOG = os.path.join(CONFIG_DIR, "dupes.log")
NET_LOG = os.path.join(CONFIG_DIR, "net.log")

# Счётчики обращений к Spotify: бюджет на сутки, темп и предохранитель.
# Их пишет sitecustomize.py, а читает retry.py — поэтому имена общие.
SPOTIFY_BUDGET_FILE = os.path.join(CONFIG_DIR, ".spotify-budget")
SPOTIFY_PACE_FILE = os.path.join(CONFIG_DIR, ".spotify-pace")
SPOTIFY_BREAKER_FILE = os.path.join(CONFIG_DIR, ".spotify-breaker")
SPOTIFY_CACHE_DB = os.path.join(CONFIG_DIR, "spotify-cache.db")
# 2026-11-30/12-01 Spotify банил ключ на часы после 594, 701 и 872 запросов
# за сутки — потолок ниже. Кончился у «Фонотеки» — beets сопоставляет без
# Spotify (MusicBrainz, Deezer), у «Загрузки» — download.py ждёт до завтра
SPOTIFY_DAILY = int(os.environ.get("SPOTIFY_DAILY", "500"))

# Два ключа Spotify — две роли (2026-11-30, после бана на 4 часа: тысяча
# заявок разом выжгла единственный ключ, и встал импорт всей фонотеки).
#   lib — «Фонотека»: плагин spotify в beets при импорте, retry.py;
#         ключ в конфиге beets, файлы выше;
#   dl  — «Загрузка»: download.py, поиск треков заявок перед отправкой в
#         downtify; ключ в SPOTIFY_DL_KEY_FILE (строки KEY=VALUE, как .env)
#         или в окружении, файлы .spotify-dl-*.
# У каждой роли свой бюджет, темп и предохранитель: бан одной не трогает
# другую. Кэш ответов общий — ответ не зависит от ключа. Нет ключа загрузки —
# download.py работает на ключе фонотеки и делит с ней всё, как раньше.
SPOTIFY_DL_KEY_FILE = os.path.join(CONFIG_DIR, ".spotify-download-key")
SPOTIFY_ROLE_HEADER = "X-Janitor-Spotify"   # download.py метит им запросы, sitecustomize снимает
SPOTIFY_ROLES = {"lib": "Фонотека", "dl": "Загрузка"}


# Суточный потолок и наименьшая пауза между запросами — у каждой роли свои.
# Ключ загрузки 2026-12-01 ушёл в бан на 11,5 ч после 701 запроса за утро,
# отправленных пачками раз в 0,5 с (капля повторяла сотни релизов): у
# загрузки потолок ниже бана и пауза больше. Кончился потолок — download.py
# ждёт до завтра, как при паузе (spotify_paused).
SPOTIFY_DAILY_ROLE = {"lib": SPOTIFY_DAILY, "dl": int(os.environ.get("SPOTIFY_DL_DAILY", "500"))}
SPOTIFY_PACE_MIN = {"lib": float(os.environ.get("SPOTIFY_LIB_PACE", "1.0")),
                    "dl": float(os.environ.get("SPOTIFY_DL_PACE", "1.5"))}
SPOTIFY_REQ_LOG = os.path.join(CONFIG_DIR, "spotify-requests.log")   # время, роль, вид запроса


def spotify_used(role="lib"):
    """Сколько запросов роль потратила сегодня."""
    import datetime
    try:
        day, used = open(spotify_file("budget", role)).read().split()
        return int(used) if day == datetime.date.today().isoformat() else 0
    except Exception:
        return 0


def spotify_file(kind, role="lib"):
    """Файл состояния роли: kind — budget, pace или breaker."""
    return os.path.join(CONFIG_DIR, ".spotify-%s%s" % ("dl-" if role == "dl" else "", kind))


def spotify_dl_key():
    """(client_id, secret) роли «Загрузка» или (None, None)."""
    cid, secret = os.environ.get("SPOTIFY_DL_CLIENT_ID"), os.environ.get("SPOTIFY_DL_CLIENT_SECRET")
    if cid and secret:
        return cid, secret
    kv = {}
    try:
        with open(SPOTIFY_DL_KEY_FILE, encoding="utf-8") as f:
            for line in f:
                k, _, v = line.strip().partition("=")
                kv[k.strip()] = v.strip().strip("\"'")
    except OSError:
        return None, None
    cid, secret = kv.get("SPOTIFY_DL_CLIENT_ID"), kv.get("SPOTIFY_DL_CLIENT_SECRET")
    return (cid, secret) if cid and secret else (None, None)


def spotify_dl_role():
    """Роль, под которой ходит загрузка: dl, если у неё свой ключ, иначе lib.
    Пульту хватает, что файл есть: читать ключ ему незачем (и права 600)."""
    if os.environ.get("SPOTIFY_DL_CLIENT_ID") or os.path.exists(SPOTIFY_DL_KEY_FILE):
        return "dl"
    return "lib"

# Пауза закачек YouTube: follow.py включает её, когда downtify ловит пачку
# 403 или «подтвердите, что не бот», а download.py и follow.py на время
# паузы ничего в downtify не шлют. Формат — JSON, см. download.youtube_paused.
YOUTUBE_BREAKER_FILE = os.path.join(CONFIG_DIR, ".youtube-breaker")

# Свалки одиночных файлов. Дедуп обращается с ними иначе, чем с альбомами:
# лишнюю копию из свалки убрать можно, а выдернуть дорожку из собранного
# альбома нельзя — останется покалеченный релиз.
LOOSE_DIRS = tuple(
    "/%s/" % p.strip("/ ")
    for p in os.environ.get(
        "LOOSE_DIRS", "Non-Album,TelegramMusic,_Unofficial,_Unmatched"
    ).split(",")
    if p.strip("/ ")
)

# fpcalc из chromaprint: по умолчанию ищем в PATH, а не по жёсткому пути —
# в разных образах он лежит то в /usr/bin, то в /usr/local/bin.
FPCALC = os.environ.get("FPCALC", "fpcalc")

AUDIO_EXT = (".mp3", ".flac", ".opus", ".m4a", ".ogg", ".wav", ".aac", ".wma")


def in_music(path):
    """Путь относительно фонотеки — для читаемых сообщений в логах."""
    prefix = MUSIC_DIR + "/"
    return path[len(prefix):] if path.startswith(prefix) else path
