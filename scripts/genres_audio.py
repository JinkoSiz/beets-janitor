#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Жанры, шаг 2: слушаем дорожки, о которых ни API, ни старый тег ничего не сказали.

Запускается не в beets-watch, а в образе genre-lab:local (Essentia + TensorFlow,
собран для лаборатории 2026-11-30, /opt/beets/genre-lab) — см. genres-audio.sh.
Модель discogs-effnet + голова genre_discogs400: на выходе 400 стилей Discogs
(«Hip Hop---Cloud Rap»), в лаборатории крупный жанр совпал с Discogs в 87%.

Здесь только «послушать и записать стили»: что из этого выйдет в жанр, решает
genres.py --report (тот же перевод стилей, что для Discogs, плюс жанры других
релизов того же исполнителя).

  вход   /out/genres-audio-todo.json  [{id, path}] — пишет genres.py --report
  выход  /out/genres-audio.json       {id: {"top": [[стиль, оценка], ...]}} или {"err": ...}

Прогон можно прервать: посчитанное сохраняется каждые 20 дорожек.
"""
import json
import os
import subprocess
import sys
import time

import numpy as np
from essentia.standard import TensorflowPredict2D, TensorflowPredictEffnetDiscogs

M = os.environ.get("MODELS", "/lab/models/")
OUT = os.environ.get("OUT", "/out/")
TODO = OUT + "genres-audio-todo.json"
RES = OUT + "genres-audio.json"
SR = 16000
MAX_SEC = 120     # середина трека: две минуты хватает, дольше — только медленнее
TOP = 15


def load(path):
    """16 кГц моно через ffmpeg: свой загрузчик Essentia не знает opus и падает."""
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-ac", "1", "-ar", str(SR), "-f", "f32le", "-"],
                         capture_output=True, timeout=300).stdout
    return np.frombuffer(raw, dtype=np.float32)


def save(res):
    json.dump(res, open(RES + ".tmp", "w", encoding="utf-8"), ensure_ascii=False)
    os.replace(RES + ".tmp", RES)


def main():
    todo = json.load(open(TODO, encoding="utf-8")) if os.path.exists(TODO) else []
    res = json.load(open(RES, encoding="utf-8")) if os.path.exists(RES) else {}
    todo = [x for x in todo if str(x["id"]) not in res]
    print("%s дорожек к прослушиванию: %d" % (time.strftime("%F %T"), len(todo)), flush=True)
    if not todo:
        return
    labels = json.load(open(M + "genre_discogs400-discogs-effnet-1.json"))["classes"]
    emb_model = TensorflowPredictEffnetDiscogs(graphFilename=M + "discogs-effnet-bs64-1.pb", output="PartitionedCall:1")
    head = TensorflowPredict2D(graphFilename=M + "genre_discogs400-discogs-effnet-1.pb",
                               input="serving_default_model_Placeholder", output="PartitionedCall:0")
    t0 = time.time()
    for n, x in enumerate(todo, 1):
        key = str(x["id"])
        try:
            audio = load(x["path"])
            if len(audio) < SR * 5:
                res[key] = {"err": "звука нет или меньше 5 с"}
            else:
                if len(audio) > MAX_SEC * SR:
                    mid = len(audio) // 2
                    audio = audio[mid - MAX_SEC * SR // 2: mid + MAX_SEC * SR // 2]
                act = head(emb_model(audio)).mean(axis=0)
                res[key] = {"top": [[labels[j], round(float(act[j]), 4)] for j in np.argsort(-act)[:TOP]]}
        except Exception as e:     # битый файл не должен останавливать прогон
            res[key] = {"err": str(e)[:200]}
        if n % 20 == 0 or n == len(todo):
            save(res)
            el = time.time() - t0
            print("%s %d/%d, %.1f с на дорожку, осталось ~%d мин" % (
                time.strftime("%H:%M"), n, len(todo), el / n, el / n * (len(todo) - n) / 60), flush=True)
    print("готово: %d дорожек за %d мин, ошибок %d" % (
        len(todo), (time.time() - t0) / 60, sum(1 for x in todo if "err" in res[str(x["id"])])), flush=True)


if __name__ == "__main__":
    sys.exit(main())
