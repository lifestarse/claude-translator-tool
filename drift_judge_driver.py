#!/usr/bin/env python3
"""Драйвер судейства глоссарных расхождений: агент glossjudge на пакет.

Претензии через атомарный .claim, как у termfix_batch_driver. Приёмка —
вердикт-файл существует и парсится как JSON с непустым verdicts.

    python drift_judge_driver.py --slot 1
"""

import argparse
import json
import os
import subprocess
import sys
import time

import claims
import llm
from common import ROOT, load_json

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

DRIFT_DIR = os.path.join(ROOT, "drift")
# Возраст, после которого claim считается протухшим, если владельца нельзя
# проверить по /proc (другой хост, Windows): таймаут агента + запас.
TTL = 1200 + claims.MARGIN


def log(slot, msg):
    line = "%s [gj%s] %s" % (time.strftime("%H:%M:%S"), slot, msg)
    print(line, flush=True)
    with open(os.path.join(ROOT, "drift_judge.log"), "a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def claim(tag, say=None):
    # Claim мёртвого процесса или оставшийся после перезагрузки снимается сам.
    return claims.claim(os.path.join(DRIFT_DIR, "judge_%03d.claim" % tag), TTL, say)


def unclaim(tag):
    claims.release(os.path.join(DRIFT_DIR, "judge_%03d.claim" % tag))


def verdicts_in(path):
    """Число вердиктов в ответе, или None, если ответа нет, он битый или пустой."""
    try:
        with open(path, encoding="utf-8") as fh:
            v = json.load(fh)["verdicts"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return len(v) if isinstance(v, list) and v else None


def bad_path(tag):
    # Не на .json: build_glossfix читает verdict_*.json. Новый раунд
    # build_drift_judge удаляет и его (чистит всё на verdict_).
    return os.path.join(DRIFT_DIR, "verdict_%03d.json.bad" % tag)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--slot", default="0")
    args = ap.parse_args()
    # Нет claude у профиля, которому он нужен, — llm остановит запуск здесь,
    # до захвата заданий (иначе остался бы залипший .claim).
    llm.agent_cmd("проверка")

    for b in load_json(os.path.join(DRIFT_DIR, "judge_index.json"), []):
        tag = b["judge"]
        verdict = os.path.join(DRIFT_DIR, "verdict_%03d.json" % tag)
        if verdicts_in(verdict) is not None:   # годный, в том числе дописанный осиротевшим агентом после таймаута
            continue
        if not claim(tag, lambda msg: log(args.slot, "пакет %03d: %s" % (tag, msg))):
            continue
        # Между проверкой и захватом другой слот (или прежний владелец
        # перехваченного claim) мог дописать годный вердикт: его не трогаем.
        if verdicts_in(verdict) is not None:
            unclaim(tag)
            continue
        if os.path.exists(verdict):
            # Битый ответ прошлой попытки иначе блокировал пакет навсегда.
            os.replace(verdict, bad_path(tag))
        try:
            proc = subprocess.run(
                llm.agent_cmd("Файл задания: drift/judge_%03d.md" % tag, "glossjudge", "sonnet"),
        env=llm.agent_env(), cwd=ROOT, capture_output=True, timeout=1200,
                encoding="utf-8", errors="replace")
        except subprocess.TimeoutExpired:
            # Claim снимается, как и при битом вердикте ниже: иначе пакет
            # навсегда числился бы занятым и не повторялся.
            log(args.slot, "пакет %03d: таймаут, будет повтор" % tag)
            unclaim(tag)
            continue
        got = verdicts_in(verdict)
        if got is None:
            log(args.slot, "пакет %03d: вердикт не записан или битый (код агента %s: %s)"
                % (tag, proc.returncode, (proc.stderr or proc.stdout or "").strip()[-160:]))
            if os.path.exists(verdict):
                os.replace(verdict, bad_path(tag))
            unclaim(tag)
        else:
            log(args.slot, "пакет %03d: вердиктов %d" % (tag, got))
    log(args.slot, "конец")
    if claims.busy:
        log(args.slot, "пропущено из-за чужих живых .claim: %d" % claims.busy)


if __name__ == "__main__":
    main()
