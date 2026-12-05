#!/usr/bin/env python3
"""Драйвер точечных починок: агент qcfix на главу по fixes/qcfix_index.json.

Претензии через атомарный .claim, как у qc_driver: слотов сколько угодно.
Приёмка жёстче, чем у агента в промпте, потому что промпт — просьба, а не
гарантия:
  * validate_translation проходит;
  * число абзацев то же;
  * каждый абзац НЕ из списка разрешённых побайтно тот же, что до агента.
Не прошло — глава откатывается побайтно из снимка, снятого перед запуском
агента (ru/ в .gitignore, git checkout тут нечем делать).

Маркеры задания: fixes/qcfix_NNNN.done — правка принята, .fail — откат по
приёмке. В маркере лежит ключ задания (spec из build_qcfix): задание считается
сделанным, только пока ключ совпадает, так что пересборка с тем же решением
его пропустит, а с изменённым — запустит заново. Упавший вызов агента (код
возврата, is_error, таймаут) маркера не ставит: глава восстанавливается,
задание вернётся в очередь; MAX_AGENT_ERRORS таких подряд — драйвер встаёт.
Если абзацы к правке изменились после сборки задания (paras_fp в индексе),
задание не запускается: пересобрать build_qcfix.

    python qcfix_driver.py --slot 1
    python qcfix_driver.py --retry-failed   # снять .fail и залипшие .claim
"""

import argparse
import glob
import os
import re
import subprocess
import sys
import tempfile
import time

import llm
from common import (ROOT, blob_fingerprint, chapter_path, load_json, read_text,
                    ru_path, save_json, split_paragraphs, validate_translation,
                    write_text)

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

FIX_DIR = os.path.join(ROOT, "fixes")
DONE_FILE = os.path.join(FIX_DIR, "qcfix_done_%s.json")
AUTH_RE = re.compile(r"not logged in|please run /login|invalid api key|authentication_error"
                     r"|oauth token has expired|credit balance is too low", re.I)
MARKERS = ("done", "fail")
# Столько упавших подряд вызовов агента — и драйвер встаёт: это лимит или
# авторизация, а не глава, и гнать по ним всю очередь бессмысленно.
MAX_AGENT_ERRORS = 3


def log(slot, msg):
    line = "%s [qf%s] %s" % (time.strftime("%H:%M:%S"), slot, msg)
    print(line, flush=True)
    with open(os.path.join(ROOT, "qcfix_driver.log"), "a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def marker_path(idx, kind):
    return os.path.join(FIX_DIR, "qcfix_%04d.%s" % (idx, kind))


def claim(idx):
    try:
        os.close(os.open(marker_path(idx, "claim"),
                         os.O_CREAT | os.O_EXCL | os.O_WRONLY))
        return True
    except FileExistsError:
        return False


def release(idx):
    try:
        os.remove(marker_path(idx, "claim"))
    except OSError:
        pass


def task_key(job):
    """Ключ решения: spec из build_qcfix; у индекса старой сборки — отпечаток
    файла задания."""
    if job.get("spec"):
        return job["spec"]
    return blob_fingerprint(read_text(os.path.join(ROOT, job["fix_file"])))


def finished(idx, key):
    """Сделано именно это решение: есть маркер, и в нём текущий ключ."""
    for kind in MARKERS:
        try:
            if read_text(marker_path(idx, kind)).strip() == key:
                return True
        except OSError:
            pass
    return False


def put_marker(idx, kind, key):
    write_text(marker_path(idx, kind), key)
    for other in MARKERS:
        if other != kind:
            try:
                os.remove(marker_path(idx, other))
            except OSError:
                pass


def snapshot(path):
    """Байты главы до агента. ru/ в .gitignore — git checkout её не вернёт."""
    with open(path, "rb") as fh:
        return fh.read()


def restore(path, blob):
    """Вернуть главу побайтно (переводы строк тоже), атомарно."""
    fd, tmp = tempfile.mkstemp(prefix=".%s." % os.path.basename(path),
                               suffix=".tmp", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(blob)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def run_agent(job, model):
    """(ok, вывод). ok=False — вызов упал: код возврата или is_error.
    TimeoutExpired пробрасывается."""
    proc = subprocess.run(
        llm.agent_cmd("Файл задания: %s" % job["fix_file"], "qcfix", model),
        env=llm.agent_env(), cwd=ROOT, capture_output=True, timeout=1500,
        encoding="utf-8", errors="replace")
    # Конверт вызова — и в журнал учёта, и для проверки is_error ({} — не JSON).
    data = llm.log_usage(proc.stdout, "%04d" % job["index"],
                         os.path.join(ROOT, "qcfix_usage.jsonl"), "qcfix")
    ok = proc.returncode == 0 and bool(data) and not data.get("is_error")
    return ok, (proc.stdout or "") + (proc.stderr or "")


def legacy_ok():
    """Главы, принятые старым драйвером (запись 'ok ...' в qcfix_done_*.json)."""
    out = set()
    for path in glob.glob(os.path.join(FIX_DIR, "qcfix_done_*.json")):
        data = load_json(path, {})
        if isinstance(data, dict):
            out.update(str(k) for k, v in data.items()
                       if isinstance(v, str) and v.startswith("ok"))
    return out


def accept(idx, before, allowed):
    """Пусто — принято; иначе причина отказа."""
    after = read_text(ru_path(idx))
    problems = validate_translation(read_text(chapter_path(idx)), after)
    if problems:
        return "приёмка: %s" % "; ".join(problems)[:200]
    a, b = split_paragraphs(before), split_paragraphs(after)
    if len(a) != len(b):
        return "абзацев было %d, стало %d" % (len(a), len(b))
    touched = [n for n in range(1, len(a) + 1) if a[n - 1] != b[n - 1]]
    stray = [n for n in touched if n not in allowed]
    if stray:
        return "тронуты чужие абзацы %s" % stray
    if not touched:
        return "ничего не правлено"
    return ""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--slot", default="0")
    ap.add_argument("--retry-failed", action="store_true",
                    help="снять .fail и .claim (только когда других экземпляров нет)")
    ap.add_argument("--model", default=None,
                    help="модель агента; по умолчанию — из строки model: "
                         ".claude/agents/qcfix.md")
    args = ap.parse_args()
    # Нет claude у профиля, которому он нужен, — llm остановит запуск здесь,
    # до захвата заданий (иначе остался бы залипший .claim).
    llm.agent_cmd("проверка")
    # Модель — явно: agent_cmd без неё поставил бы sonnet поверх frontmatter.
    model = args.model or llm.agent_model("qcfix", "opus")

    jobs = load_json(os.path.join(FIX_DIR, "qcfix_index.json"), [])
    if args.retry_failed:
        legacy = legacy_ok()
        for job in jobs:
            idx = job["index"]
            # Смотреть маркеры до снятия .fail: .fail тоже след нового драйвера.
            marked = any(os.path.exists(marker_path(idx, k)) for k in MARKERS)
            try:
                os.remove(marker_path(idx, "fail"))
            except OSError:
                pass
            if os.path.exists(marker_path(idx, "claim")):
                # Старый драйвер claim не снимал и маркеров не писал: claim с
                # записью 'ok' и без .done/.fail значит «сделано старым» —
                # переделывать такую главу нельзя. Есть маркер — главу уже вёл
                # новый драйвер, и его 'ok' относится к прошлому решению (claim
                # остался от слота, убитого посреди нового): только снять claim.
                if str(idx) in legacy and not marked:
                    put_marker(idx, "done", task_key(job))
                release(idx)

    # Ключи — всегда str(idx): JSON превращает int-ключи в строки, а смесь
    # дала бы дубли.
    done = load_json(DONE_FILE % args.slot, {}) or {}
    if not isinstance(done, dict):
        done = {}
    n_ok = n_fail = n_err = n_stale = busy = agent_errors = 0
    for job in jobs:
        idx, allowed = job["index"], set(job["paras"])
        key = task_key(job)
        if finished(idx, key):
            continue
        if not claim(idx):
            busy += 1
            continue
        if finished(idx, key):          # чужой экземпляр закончил, пока брали claim
            release(idx)
            continue
        path = ru_path(idx)
        if not os.path.exists(path):
            log(args.slot, "глава %04d: нет %s — пропуск" % (idx, path))
            release(idx)
            continue
        orig = snapshot(path)
        before = read_text(path)
        # Абзацы к правке уже не те, что при сборке: глава исправлена или
        # переписана, и задание описывает текст, которого больше нет.
        fps = job.get("paras_fp")
        if fps:
            cur = split_paragraphs(before)
            if any(not (1 <= int(n) <= len(cur))
                   or blob_fingerprint(cur[int(n) - 1]) != fp
                   for n, fp in fps.items()):
                log(args.slot, "глава %04d изменилась после сборки задания — "
                    "пересобери build_qcfix" % idx)
                n_stale += 1
                release(idx)
                continue
        marker = msg = None
        try:
            timed_out = False
            try:
                ok, out = run_agent(job, model)
            except subprocess.TimeoutExpired:
                # Правки убитого агента не принимаются: откат ниже.
                ok, out, timed_out = False, "таймаут", True
            if AUTH_RE.search(out):
                restore(path, orig)
                log(args.slot, "нет авторизации claude — выполни /login и перезапусти")
                release(idx)
                raise SystemExit(2)
            if not ok:
                restore(path, orig)
                agent_errors += 1
                n_err += 1
                msg = ("глава %04d: вызов агента упал%s — восстановлено, "
                       "задание вернётся в очередь"
                       % (idx, " (таймаут)" if timed_out else ""))
                done[str(idx)] = "agent_error"
            else:
                agent_errors = 0
                why = accept(idx, before, allowed)
                if why:
                    restore(path, orig)
                    marker = "fail"
                    n_fail += 1
                    msg = "глава %04d: ОТКАТ — %s" % (idx, why)
                    done[str(idx)] = "rollback: " + why
                else:
                    changed = sum(1 for x, y in zip(split_paragraphs(before),
                                                    split_paragraphs(read_text(path)))
                                  if x != y)
                    marker = "done"
                    n_ok += 1
                    msg = ("глава %04d: ok, абзацев правлено %d из %d"
                           % (idx, changed, len(allowed)))
                    done[str(idx)] = "ok %d/%d" % (changed, len(allowed))
        except BaseException:
            # Ctrl+C или сбой посреди правки: глава — к снимку, claim снять,
            # чтобы следующий запуск взял задание заново.
            restore(path, orig)
            release(idx)
            raise
        # Маркер — только здесь, после except: иначе исключение после записи
        # .done (Ctrl+C, BrokenPipe из print в log) откатило бы главу, а .done
        # остался бы, и правка пропала бы молча. Маркер пишется до снятия
        # claim: чужой слот после своего claim его увидит. Лог — последним.
        if marker:
            put_marker(idx, marker, key)
        release(idx)
        save_json(DONE_FILE % args.slot, done)
        log(args.slot, msg)
        if agent_errors >= MAX_AGENT_ERRORS:
            log(args.slot, "агент падает %d раз подряд — стоп (лимит или авторизация?)"
                % agent_errors)
            break
    log(args.slot, "конец: принято %d, откатов %d, упавших вызовов %d, устаревших "
        "заданий %d" % (n_ok, n_fail, n_err, n_stale))
    if busy:
        log(args.slot, "пропущено из-за чужих .claim: %d. Залипшие/старые .claim: "
            "python qcfix_driver.py --retry-failed, когда других экземпляров нет" % busy)

if __name__ == "__main__":
    main()
