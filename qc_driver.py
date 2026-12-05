#!/usr/bin/env python3
"""Драйвер смысловой приёмки: агент proofreader на главу.

Берёт все qc_batches/qc_NNNN.md без годного вердикта. Годный — JSON-объект
с verdict из списка qc_report (ok/fix/retranslate); только он и значит «глава
сделана». Претензия (.claim, атомарная, как у drift_judge_driver) лишь
охраняет идущий прогон и снимается после него, поэтому слотов можно
запустить сколько угодно — они не возьмут одну главу дважды. Устаревшее
задание (источник или перевод изменились после сборки) агенту не выдаётся:
его надо пересобрать build_qc.py. Битый вердикт откладывается в
qc_NNNN.json.bad, и глава судится заново.

    python qc_driver.py --slot 1
    python qc_driver.py --slot 1 --model sonnet   # дешевле, грубее
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time

import claims
import llm
from common import ROOT, chapter_path, load_task_provenance, ru_path, text_fingerprint

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

QC_DIR = os.path.join(ROOT, "qc_batches")
VERDICT_DIR = os.path.join(ROOT, "qc_verdicts")
AUTH_RE = re.compile(r"not logged in|please run /login|invalid api key|authentication_error"
                     r"|oauth token has expired|credit balance is too low", re.I)
# Те же вердикты, что принимает qc_report.load_verdicts(): драйвер считает
# сделанным ровно то, что отчёт потом засчитает.
VERDICTS = ("ok", "fix", "retranslate")
# Возраст, после которого claim считается протухшим, если владельца нельзя
# проверить по /proc (другой хост, Windows): таймаут агента + запас.
TTL = 1500 + claims.MARGIN


def log(slot, msg):
    line = "%s [qc%s] %s" % (time.strftime("%H:%M:%S"), slot, msg)
    print(line, flush=True)
    with open(os.path.join(ROOT, "qc_driver.log"), "a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def claim_path(idx):
    return os.path.join(QC_DIR, "qc_%04d.claim" % idx)


def claim(idx, say=None):
    # Claim мёртвого процесса или оставшийся после перезагрузки снимается сам.
    return claims.claim(claim_path(idx), TTL, say)


def unclaim(idx):
    claims.release(claim_path(idx))


def verdict_path(idx):
    return os.path.join(VERDICT_DIR, "qc_%04d.json" % idx)


def bad_path(idx):
    # Не на .json: иначе qc_report и build_qc прочли бы его как вердикт.
    return os.path.join(VERDICT_DIR, "qc_%04d.json.bad" % idx)


def read_verdict(idx):
    """Годный вердикт главы (dict) или None: файла нет, он битый или verdict не
    из списка. Нормализация — как в qc_report.load_verdicts() («OK » годен)."""
    try:
        # with: незакрытый дескриптор на Windows не дал бы os.replace.
        with open(verdict_path(idx), encoding="utf-8") as fh:
            d = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(d, dict):
        return None
    if str(d.get("verdict", "")).strip().lower() not in VERDICTS:
        return None
    return d


def task_is_stale(idx, rec):
    """Какие входы задания изменились после сборки: ['источник', 'перевод'] или [].

    Задание без отпечатков (собрано до них) считается годным, как и раньше.
    Пропавший или нечитаемый файл — изменился (глава в карантине). Канон не
    сверяется: правка глоссария не делает текст задания фантомом, а
    расхождение канона ловит сам build_qc.
    """
    fp = (rec or {}).get("fp")
    if not isinstance(fp, dict):
        return []
    moved = []
    for key, path, name in (("src", chapter_path(idx), "источник"),
                            ("ru", ru_path(idx), "перевод")):
        if key not in fp:
            continue
        try:
            cur = text_fingerprint(path)
        except (OSError, ValueError):
            cur = None
        if cur is None or cur != fp[key]:
            moved.append(name)
    return moved


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--slot", default="0")
    ap.add_argument("--model", default=None,
                    help="модель агента; по умолчанию — из строки model: "
                         ".claude/agents/proofreader.md")
    args = ap.parse_args()
    # Нет claude у профиля, которому он нужен, — llm остановит запуск здесь,
    # до захвата заданий (иначе остался бы залипший .claim).
    llm.agent_cmd("проверка")
    os.makedirs(VERDICT_DIR, exist_ok=True)

    tasks = sorted(int(m.group(1)) for m in
                   (re.match(r"qc_(\d{4})\.md$", f) for f in os.listdir(QC_DIR)) if m)
    prov = load_task_provenance(QC_DIR)
    # Модель — явно: agent_cmd без неё поставил бы sonnet поверх frontmatter.
    model = args.model or llm.agent_model("proofreader", "opus")
    failures = 0
    for idx in tasks:
        verdict = verdict_path(idx)
        if read_verdict(idx) is not None:
            continue
        # Проверка до захвата: пропущенный фантом не оставляет .claim.
        moved = task_is_stale(idx, prov.get(idx))
        if moved:
            log(args.slot, "глава %04d: задание устарело (изменилось: %s) — пересобрать: "
                "python build_qc.py; агент не запущен" % (idx, ", ".join(moved)))
            continue
        if not claim(idx, lambda msg: log(args.slot, "глава %04d: %s" % (idx, msg))):
            continue
        # Между проверкой и захватом другой слот (или прежний владелец
        # перехваченного claim) мог закончить эту главу.
        if read_verdict(idx) is not None:
            unclaim(idx)
            continue
        if os.path.exists(verdict):
            # Битый ответ прошлой попытки иначе блокировал главу навсегда, а
            # Write агента не перезапишет файл, который тот не читал.
            os.replace(verdict, bad_path(idx))
            log(args.slot, "глава %04d: битый вердикт отложен в %s"
                % (idx, os.path.basename(bad_path(idx))))
        try:
            proc = subprocess.run(
                llm.agent_cmd("Файл задания: qc_batches/qc_%04d.md" % idx, "proofreader", model),
                env=llm.agent_env(), cwd=ROOT, capture_output=True, timeout=1500,
                encoding="utf-8", errors="replace")
        except subprocess.TimeoutExpired:
            log(args.slot, "глава %04d: таймаут, будет повтор" % idx)
            unclaim(idx)
            continue
        llm.log_usage(proc.stdout, "%04d" % idx, os.path.join(ROOT, "qc_usage.jsonl"),
                      "proofreader")
        if AUTH_RE.search((proc.stdout or "") + (proc.stderr or "")):
            unclaim(idx)
            log(args.slot, "нет авторизации claude — выполни /login и перезапусти")
            raise SystemExit(2)
        v = read_verdict(idx)
        if v is None:
            log(args.slot, "глава %04d: вердикт не записан или битый" % idx)
            if os.path.exists(verdict):
                os.replace(verdict, bad_path(idx))
            unclaim(idx)
            failures += 1
            if failures >= 5:
                log(args.slot, "пять провалов подряд — слот остановлен")
                raise SystemExit(1)
            continue
        issues = v.get("issues")
        log(args.slot, "глава %04d: %s, дефектов %d"
            % (idx, v["verdict"], len(issues) if isinstance(issues, list) else 0))
        failures = 0
        # Сделано = годный вердикт; claim охранял только идущий прогон.
        unclaim(idx)
    log(args.slot, "конец")
    if claims.busy:
        log(args.slot, "пропущено из-за чужих живых .claim: %d" % claims.busy)


if __name__ == "__main__":
    main()
