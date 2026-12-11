#!/usr/bin/env python3
"""Sequential, unattended translation driver.

One chapter at a time: an agent finishes, its terms go into the glossary, and
only then does the next chapter start. That ordering is the point. Running 30
translators at once meant none of them could see what the others had named, so
the same coinage came back as five different Russian words -- 白膏 got five,
軍團球 got two from neighbouring chapters. Sequential execution removes the race
by construction: there is never more than one namer, so `conflicts` cannot even
arise, and chapter N+1 is dispatched with everything chapter N discovered.

The cost is wall-clock, which is why this runs unattended and survives being
throttled. A session limit is not an error here, it is an expected pause: the
driver parses the reset time out of the message, sleeps past it, and picks up
exactly where it stopped. Nothing is held in memory that disk does not already
have, so a kill at any moment loses at most one chapter.

    python autorun.py --count 70
    python autorun.py --count 70 --prewave     # judge the range's coinages first
    python autorun.py --status

Параллельный режим: --range LO HI --slot NN. Несколько экземпляров работают
по непересекающимся диапазонам глав; у каждого свои state/log/usage файлы,
а записи в общие файлы глоссария сериализуются файловым замком. Гонка
именований, ради которой прогон сделан последовательным, остаётся возможной
на границах диапазонов, но она смягчена: параллелить стоит только на зрелом
глоссарии (первые сотни глав — последовательно), prewave судит коинажи каждого окна до перевода, а спорный термин при слиянии
не выбирается автоматически, а остаётся вне глоссария (pending_conflicts.log).

Progress and failures: autorun.log, autorun_state.json.
"""

import argparse
import datetime as dt
import json
import os
import random
import re
import shutil
import socket
import subprocess
import sys
import time

import finalize
import glossary_audit
import llm
from lang import IS_MANGA, language_file, language_codes, language_warning, sync_language_block
from tools import merge_broken_paragraphs as merger
from common import (
    RU_DIR,
    ROOT,
    chapter_path,
    load_excluded,
    read_text,
    ru_path,
    save_json,
    split_paragraphs,
    validate_translation,
    write_text,
)

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

STATE_FILE = os.path.join(ROOT, "autorun_state.json")
LOG_FILE = os.path.join(ROOT, "autorun.log")
REPORTS_FILE = os.path.join(ROOT, "new_terms_raw.txt")
COLLISION_LOG = os.path.join(ROOT, "pending_conflicts.log")
USAGE_FILE = os.path.join(ROOT, "autorun_usage.jsonl")
GLOSSARY_LOCK = os.path.join(ROOT, ".glossary.lock")
LOCK_STALE = 900               # держатель замка живёт секунды; 15 минут — это труп
REJECT_DIR = os.path.join(ROOT, "ru_rejected")
MANIFEST = os.path.join(ROOT, "manifest.json")
FIXES_DIR = os.path.join(ROOT, "fixes")
# Публичная читалка собирается в фоне, не на пути перевода. Полная пересборка
# растёт с книгой (12-26 с на 2000-4000 глав), а читателю чаще и не нужно.
SITE_EVERY_SEC = 300
# Должен совпадать с build_site.BUSY_EXIT. build_site не импортируем: импорт
# читает BOOK.md, с побочными эффектами, и его состояние модуля устарело бы.
SITE_BUSY = 75
SITE_LOG = os.path.join(ROOT, ".site_cache", "build_site.log")
_site = {"proc": None, "dirty": False, "last": 0.0, "rc": 0, "cap": None}

CHAPTER_TIMEOUT = 900          # a chapter takes 1-4 min; 15 is a hang, not slowness
# Судья окна в 100 глав — не глава: на пустом глоссарии новой книги первое окно
# несёт больше всего кандидатов, и под главным лимитом в 15 минут его убивали
# и запускали с нуля по кругу. Свой лимит, с запасом.
JUDGE_TIMEOUT = 3600
# Таймаут — не обрыв сети. Сеть повторяется бесконечно, а вызов, который
# упирается в лимит времени раз за разом, сам не вылечится: после стольких
# таймаутов подряд он считается отказом и идёт по обычной лестнице отказов.
MAX_TIMEOUTS = 3

# When a chapter fails acceptance three times, the loop below would otherwise
# retry it forever at ~27k tokens a go -- chapter 629 burned an hour of the run
# that way. Three identical rejections mean three independent translations
# agreed, so the fault is in the data or the rules, and no fourth translation
# will find it. Escalate to an engineer instead of spending another attempt.
FIXER_AFTER = 3                # rejections before the engineer is called in
FIXER_TIMEOUT = 1800           # it reads the corpus and reruns cleaners
MAX_FIXER_RUNS = 2             # two failed diagnoses mean the run needs a human
STUCK_SLEEP = 1800             # backoff once the engineer is out of ideas
# Застрявшая глава не переводится заново каждые полчаса, а ждёт правки от
# человека: раз в STUCK_POLL секунд сверяются только времена файлов. Без
# всяких перемен повтор всё же будет раз в STUCK_RETRY — главе, которой нужна
# лишь удачная попытка, это оставляет шанс (~4 перевода в сутки вместо ~48).
STUCK_POLL = 60
STUCK_RETRY = STUCK_SLEEP * 12   # 6 часов
# Готовый ru/chapter_NNNN.txt судится, только если не менялся столько секунд:
# файл, который ещё копируют, не бракуется на полуслове.
HUMAN_FILE_SETTLE = 10
MAX_SLEEP = 6 * 3600           # never trust a parsed reset time beyond this

# Throttling and transport failures are told apart because they deserve very
# different waits. A session limit is measured in hours; a dropped socket is
# measured in seconds, and sleeping an hour over one would waste the night.
RATE_PATTERNS = (
    "usage limit", "session limit", "rate limit", "rate_limit", "ratelimit",
    "429", "too many requests", "quota", "insufficient_quota",
    "overloaded", "capacity", "server_overloaded",
)
# Незалогиненный CLI отвечает за 0 токенов, и spent_nothing принимал это за
# обрыв сети: прогон молча крутился бесконечно. Ждать тут нечего — нужен человек.
AUTH_PATTERNS = (
    "not logged in", "please run /login", "invalid api key", "authentication_error",
    "oauth token has expired", "credit balance is too low",
)
NETWORK_PATTERNS = (
    "econnreset", "etimedout", "enotfound", "eai_again", "econnrefused",
    "socket hang up", "fetch failed", "network error", "timed out",
    "502", "503", "504", "bad gateway", "service unavailable",
    "connection error", "tls", "handshake",
    # Spelled without the errno prefix by the CLI. Matching "econnrefused"
    # against "ConnectionRefused" fails, and three such misses in a row set a
    # perfectly good chapter aside -- which is why the zero-spend rule below
    # exists and this list is only a fast path.
    "connectionrefused", "connection refused",
    "failedtoopensocket", "failed to open socket", "socket",
)

API_HOST = "api.anthropic.com"

# Минуты необязательны: CLI пишет и «resets 5:20am», и «resets 3am».
RESET_CLOCK_RE = re.compile(r"resets?\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", re.I)
RESET_EPOCH_RE = re.compile(r"limit reached\|(\d{9,13})")


class GlossaryLock:
    """Межпроцессный замок на общие файлы глоссария.

    Параллельные прогоны (--range/--slot) обновляют new_terms_raw.txt,
    glossary_accumulated.json и glossary_v2.json циклом прочитал-изменил-
    записал. Атомарной записи write_text() хватает, чтобы читатель не увидел
    полфайла, но не хватает, чтобы два писателя не затёрли работу друг друга.
    Замок сериализует писателей; читатели ходят без него.
    """

    def __enter__(self):
        while True:
            try:
                self.fd = os.open(GLOSSARY_LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(self.fd, str(os.getpid()).encode())
                return self
            except FileExistsError:
                # Держатель работает секунды. Пятнадцатиминутный замок оставил
                # убитый процесс — снять его безопаснее, чем встать навсегда.
                try:
                    if time.time() - os.path.getmtime(GLOSSARY_LOCK) > LOCK_STALE:
                        os.remove(GLOSSARY_LOCK)
                        continue
                except OSError:
                    pass
                # Джиттер обязателен. Ровный опрос раз в секунду фазово
                # синхронизируется с чужими захватами, и невезучий процесс
                # проигрывает гонку бесконечно: слот 15 простоял так 12 минут,
                # пока 15 соседей передавали замок друг другу мимо него.
                time.sleep(0.3 + random.random())

    def __exit__(self, *exc):
        try:
            os.close(self.fd)
        except OSError:
            pass
        try:
            os.remove(GLOSSARY_LOCK)
        except OSError:
            pass
        return False


def short(text, limit=170):
    """One-line form for the log, truncated visibly rather than silently.

    The log is the only window into an unattended run, so a report cut mid
    term -- 大顎= with nothing after it -- reads as data loss when the full
    line did reach the glossary intact.
    """
    one = " ".join((text or "").split())
    return one if len(one) <= limit else one[:limit] + " …обрезано"


def log(msg):
    line = "%s  %s" % (dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    print(line, flush=True)
    with open(LOG_FILE, "a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def set_aside_chapters(state):
    """Главы, на которых инженер выбрал все попытки, а перевода так и нет.

    Выводится из state["fixer"] при каждом чтении, а не копится отдельным
    списком: раньше set_aside только читался и никогда не писался, и --status
    с пультом всегда показывали «нет», пока глава часами висела в STUCK_SLEEP.
    Производный список не может разойтись с фактом и не требует чистки.
    """
    out = []
    for key, rec in (state.get("fixer") or {}).items():
        try:
            idx = int(key)
        except ValueError:
            continue
        runs = rec.get("runs", 0) if isinstance(rec, dict) else 0
        if runs >= MAX_FIXER_RUNS and not os.path.exists(ru_path(idx)):
            out.append(idx)
    return sorted(out)


def load_state():
    state = None
    if os.path.exists(STATE_FILE):
        try:
            state = json.loads(read_text(STATE_FILE))
        except ValueError:
            log("[!] autorun_state.json не разобрался, начинаю с чистого состояния")
    if not isinstance(state, dict):
        state = {"attempts": {}, "done": [], "started": None}
    # Пульт (config_ui) читает state["set_aside"] напрямую — поэтому список
    # пересчитывается здесь, на чтении, а не в одном только --status.
    state["set_aside"] = set_aside_chapters(state)
    return state


def save_state(state):
    write_text(STATE_FILE, json.dumps(state, ensure_ascii=False, indent=2))


def find_claude():
    for name in ("claude", "claude.cmd", "claude.exe"):
        path = shutil.which(name)
        if path:
            return path
    raise SystemExit("Не найден исполняемый файл claude в PATH.")


CLAUDE = None


def parse_result(stdout, tag):
    """Take the report line out of the JSON envelope, recording what it cost.

    Falls back to raw text if the payload is not JSON, so a CLI that changes
    its output format degrades to the old behaviour instead of killing the run.
    """
    data = envelope(stdout)
    if data is None:
        return (stdout or "").strip()

    u = data.get("usage") or {}
    rec = {
        "tag": tag,
        "at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "turns": data.get("num_turns"),
        "in": u.get("input_tokens", 0),
        "cache_write": u.get("cache_creation_input_tokens", 0),
        "cache_read": u.get("cache_read_input_tokens", 0),
        "out": u.get("output_tokens", 0),
        "usd": data.get("total_cost_usd"),
    }
    with open(USAGE_FILE, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return str(data.get("result") or "").strip()


def usage_summary():
    """Measured cost so far -- the basis for any projection onto the remainder."""
    if not os.path.exists(USAGE_FILE):
        return None
    rows = []
    for line in read_text(USAGE_FILE).splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    chapters = [r for r in rows if (r.get("tag") or "").isdigit()]
    if not chapters:
        return None
    tokens = sum(r["in"] + r["cache_write"] + r["cache_read"] + r["out"] for r in chapters)
    usd = sum(r["usd"] or 0 for r in chapters)
    return {
        "chapters": len(chapters),
        "tokens_per_chapter": tokens / len(chapters),
        "usd_per_chapter": usd / len(chapters),
    }


def envelope(stdout):
    """The --output-format json payload, or None if this is not JSON."""
    raw = (stdout or "").strip()
    if not raw.startswith("{"):
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def error_text(stdout, fallback):
    """The human-readable half of a failure, not the raw JSON tail.

    Logging out[-600:] spilled the middle of the envelope into the log --
    a truncated error glued to session_id and a usage block -- which reads as
    corruption rather than as "the socket would not open".
    """
    data = envelope(stdout)
    if data is not None:
        msg = str(data.get("result") or data.get("error") or data.get("subtype") or "")
        if msg:
            return msg
    return (fallback or "")[-300:]


def internet_up(host=None, port=None, timeout=3):
    """Can we open a socket to the API at all."""
    host = host or llm.api_host()
    port = port or llm.api_port()
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def wait_for_internet():
    """Poll once a second until the API is reachable again.

    A dropped link is not a reason to give up on a chapter, and it is not a
    reason to sleep a fixed ten minutes either -- the connection usually comes
    back in seconds. Polling costs nothing and resumes the moment it does.
    """
    waited = 0
    while not internet_up():
        if waited % 30 == 0:
            log("    сети нет, жду восстановления… (%d с)" % waited)
        time.sleep(1)
        waited += 1
    if waited:
        log("    сеть вернулась через %d с" % waited)
    return waited


def spent_nothing(data):
    """True when the run burned no tokens at all.

    A request that cost zero never reached the model, so whatever the message
    says, the failure is transport. This is the load-bearing test: the wording
    list will always be incomplete -- it already missed ConnectionRefused and
    FailedToOpenSocket -- but "no tokens were charged" cannot be missed.
    """
    u = data.get("usage") or {}
    spent = sum(u.get(k, 0) or 0 for k in (
        "input_tokens", "output_tokens",
        "cache_creation_input_tokens", "cache_read_input_tokens",
    ))
    return spent == 0 and not (data.get("total_cost_usd") or 0)


def has_pattern(blob, patterns):
    """Есть ли в тексте хоть один шаблон.

    Числовые коды (429, 502…) ищутся только как отдельное число, остальное —
    подстрокой. Та же ловушка, что с конвертом ниже, только в stderr: «request
    timed out after 74293 ms» содержит «429», и обрыв сети читался как лимит —
    с паузой 10-30 минут вместо нескольких секунд.
    """
    for p in patterns:
        if p.isdigit():
            if re.search(r"(?<!\d)%s(?!\d)" % p, blob):
                return True
        elif p in blob:
            return True
    return False


# --- Перевод одним запросом (--inline) --------------------------------------
# Обычный переводчик делает три запроса на главу: Read задания, Write перевода,
# строка отчёта. Третий заново оплачивает весь перевод как входной текст. В
# режиме --inline задание уходит прямо в сообщении, а ответ модели и есть
# перевод с отчётом в последней строке: запрос один, инструментов нет.
INLINE_AGENT = "translator-inline"
INLINE_BEGIN = "\n## Порядок работы\n"
INLINE_END = "\n## Железные правила\n"
INLINE_ORDER = """
## Порядок работы

Задание приходит прямо в сообщении: глоссарий для этой главы, ожидаемое число абзацев и исходный текст. Инструментов у тебя нет, читать и записывать файлы не нужно: твой ответ целиком станет файлом перевода.

Ответ — ровно в таком виде:

1. Перевод. Первый абзац — заголовок со своим маркером, дальше все абзацы по порядку, каждый начинается со своего маркера `[N]`. Между абзацами — пустая строка.
2. Пустая строка.
3. Последней строкой — ОДНА строка отчёта:
   `NNNN ok | абзацев N | новые термины: <термин оригинала>=Русский, <термин оригинала>=Русский`
   В «новых терминах» перечисли имена собственные, которых не было в глоссарии задания и которые ты перевёл сам. Если таких нет — «новые термины: нет».

Больше в ответе нет ничего: ни предисловия, ни пояснений, ни ограждений кода, ни слов после строки отчёта. Не проси подтверждений.
"""
INLINE_REPORT_RE = re.compile(r"^(\d{4}) ok \| абзацев \d+ \| новые термины: \S.*$")
INLINE_MARK_RE = re.compile(r"^\[\d+\]")


def refresh_translator_prompt(inline, announce=False):
    """Вклеить language/<код>.md в translator.md (и пересобрать inline-промпт).

    Зовётся при старте и перед каждой главой: правка файла языка доходит до
    переводчика без перезапуска прогона. Файл пишется, только если блок
    изменился. announce — напечатать предупреждение о языке без таблицы калек."""
    changed, missing = sync_language_block()
    if changed:
        log("    промпт переводчика: правила языка оригинала обновлены из language/")
    if announce:
        for code in missing:
            log("!" * 62)
            log(language_warning(code))
            log("!" * 62)
    if inline:
        ensure_inline_agent()


def ensure_inline_agent():
    """Собрать .claude/agents/translator-inline.md из translator.md.

    Отдельной копии промпта нет: правила перевода берутся из translator.md как
    есть, заменяется только раздел «Порядок работы» и шапка. Правка правил
    переводчика доходит до обоих режимов сама."""
    agents = os.path.join(ROOT, ".claude", "agents")
    src = read_text(os.path.join(agents, "translator.md"))
    m = re.match(r"^---\n(.*?)\n---\n", src, re.S)
    a, b = src.find(INLINE_BEGIN), src.find(INLINE_END)
    if not m or a < m.end() - 1 or b < a:
        raise SystemExit(
            "--inline: в .claude/agents/translator.md не найдены шапка и разделы "
            "«## Порядок работы» / «## Железные правила» — промпт для режима "
            "одного запроса собрать не из чего.")
    head = []
    for line in m.group(1).splitlines():
        if line.startswith("name:"):
            line = "name: " + INLINE_AGENT
        elif line.startswith("tools:"):
            continue
        head.append(line)
    head.append("tools: none")
    text = "---\n%s\n---\n%s%s%s" % ("\n".join(head), src[m.end():a], INLINE_ORDER, src[b:])
    path = os.path.join(agents, INLINE_AGENT + ".md")
    if not os.path.exists(path) or read_text(path) != text:
        write_text(path, text)


def split_inline_reply(reply, idx):
    """(перевод, строка отчёта, проблема). Любое отклонение от формы — проблема:
    finalize приклеивает абзац без маркера к предыдущему, так что лишняя строка
    модели молча попала бы в текст главы."""
    lines = (reply or "").strip().splitlines()
    if not lines:
        return None, None, "пустой ответ"
    report = lines[-1].strip()
    m = INLINE_REPORT_RE.match(report)
    if not m or int(m.group(1)) != idx:
        return None, None, "последняя строка ответа — не отчёт: %s" % short(report, 80)
    body = "\n".join(lines[:-1]).strip()
    paras = [p.strip() for p in re.split(r"\n[ \t]*\n", body) if p.strip()]
    if len(paras) < 2:
        return None, None, "в ответе нет перевода или абзацы не разделены пустой строкой"
    # Без маркера может быть только заголовок (finalize примет его за [1]).
    bare = [i for i, p in enumerate(paras) if i and not INLINE_MARK_RE.match(p)]
    if bare:
        return None, None, "в ответе текст без маркера [N] (абзац %d): %s" % (
            bare[-1] + 1, short(paras[bare[-1]], 60))
    return body, report, None


def run_inline(idx, model, effort):
    """Глава одним запросом. Возвращает (ok, отчёт) как run_claude; перевод при
    успехе уже лежит в ru/ и ждёт обычной приёмки."""
    task_file = os.path.join(ROOT, "batches", "task_%04d.md" % idx)
    if not os.path.exists(task_file):
        return False, "нет файла задания batches/task_%04d.md" % idx
    # Строка «Записать перевод в: …» — для режима с инструментами.
    task = re.sub(r"(?m)^Записать перевод в: .*\n\n?", "", read_text(task_file), count=1)
    ok, reply = run_claude(task, agent=INLINE_AGENT, tag="%04d" % idx, model=model,
                           effort=effort, stdin=True)
    if not ok:
        return False, reply
    body, report, problem = split_inline_reply(reply, idx)
    if problem:
        # Сырой ответ — в ru_rejected, чтобы было что разбирать.
        os.makedirs(REJECT_DIR, exist_ok=True)
        write_text(os.path.join(REJECT_DIR, "chapter_%04d.inline.txt" % idx), reply or "")
        return False, "ответ не по форме: " + problem
    write_text(ru_path(idx), body + "\n")
    return True, report


def classify(stdout, stderr, rc):
    """ok / ratelimit / network / auth / final / fail.

    final — повтор этого же вызова не поможет (встроенный агент сам пометил
    сбой как fatal); auth — нужен человек, прогон останавливается.

    The JSON envelope is authoritative whenever it parses, and its numbers must
    never be pattern-matched. Scanning the whole payload for "429" was wrong in
    a way that cost real work: the envelope carries duration_ms and token
    counts, and a duration of 74293 ms contains "429". A finished chapter was
    read as throttled, thrown away, and re-translated ten minutes later. Only
    human-readable fields are searched now.
    """
    data = envelope(stdout)
    if data is not None and rc == 0 and not data.get("is_error"):
        return "ok"
    if data is not None and data.get("auth"):
        return "auth"
    if data is not None and data.get("fatal"):
        # Встроенный агент (llm_agent.py) сам знает, что повтор не поможет:
        # ключ, имя модели, запрос, лимит шагов, обрезанный вывод, отказ.
        # Ждать сеть тут — ждать вечно, а перезапуск того же вызова сожжёт
        # токены впустую. Повторить попытку — дело внешнего цикла.
        return "final"

    parts = [stderr or ""]
    if data is not None:
        parts += [str(data.get(k, "")) for k in ("result", "subtype", "error")]
    else:
        parts.append(stdout or "")
    blob = " ".join(parts).lower()

    if has_pattern(blob, AUTH_PATTERNS):
        return "auth"
    if has_pattern(blob, RATE_PATTERNS):
        return "ratelimit"
    if has_pattern(blob, NETWORK_PATTERNS):
        return "network"
    if data is not None and spent_nothing(data):
        return "network"
    return "ok" if rc == 0 else "fail"


def seconds_until_reset(text):
    """How long to wait when throttled, taken from the message when it says.

    Claude Code reports either an epoch ("limit reached|1730000000") or a wall
    clock ("resets 5:20am"). The clock form has no date, so it means the next
    time that clock comes round.
    """
    m = RESET_EPOCH_RE.search(text or "")
    if m:
        stamp = int(m.group(1))
        if stamp > 1e11:            # milliseconds
            stamp //= 1000
        delay = stamp - time.time()
        if 0 < delay < MAX_SLEEP:
            return delay + 120

    m = RESET_CLOCK_RE.search(text or "")
    # Голое «resets 5» без минут и без am/pm — не время на часах, а что угодно.
    if m and (m.group(2) or m.group(3)):
        hour, minute, ampm = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").lower()
        if ampm == "pm" and hour != 12:
            hour += 12
        elif ampm == "am" and hour == 12:
            hour = 0
        now = dt.datetime.now()
        target = now.replace(hour=hour % 24, minute=minute, second=0, microsecond=0)
        if target <= now:
            target += dt.timedelta(days=1)
        delay = (target - now).total_seconds()
        if 0 < delay < MAX_SLEEP:
            return delay + 120
    return None


def sleep_noisily(seconds, why):
    """Sleep in visible chunks so a tailed log never looks hung."""
    seconds = int(max(seconds, 1))
    finish = dt.datetime.now() + dt.timedelta(seconds=seconds)
    log("    пауза %d мин (%s), продолжу в %s"
        % (round(seconds / 60), why, finish.strftime("%H:%M:%S")))
    step = 300
    left = seconds
    while left > 0:
        time.sleep(min(step, left))
        left -= step
        # Отложенная по SITE_EVERY_SEC сборка сайта не ждёт конца многочасовой
        # паузы на лимите: уже принятая глава уходит читателю сейчас.
        site_tick()
        if left > 0:
            log("    ... ещё %d мин" % round(left / 60))


# Причины брака, за которыми может стоять сбой провайдера, а не ошибка
# перевода: classify() считает успехом rc 0 без JSON-конверта, и тогда
# пустой/оборванный вывод приходит сюда как обычный брак. Такие попытки
# идут с прежней нарастающей паузой; брак по содержанию (маркеры, теги,
# лишние абзацы, недоперевод) от ожидания не меняется и повторяется сразу.
# Строки — из accept_chapter и common.validate_translation.
TRANSIENT_REJECT_MARKS = (
    'агент не создал файл перевода',
    'пустой перевод',
    'перевод слишком короткий',
)


def reject_needs_backoff(agent_ok, why):
    """True, если перед следующей попыткой нужна прежняя пауза."""
    if not agent_ok:
        return True
    text = why or ''
    return any(mark in text for mark in TRANSIENT_REJECT_MARKS)


def run_claude(prompt, agent, timeout=CHAPTER_TIMEOUT, tag="", model="claude-opus-5-5", effort=None,
               stdin=False):
    """Run one headless agent, waiting out throttling for as long as it takes.

    Rate limits retry forever by design -- the whole point of the driver is that
    hitting a limit at 3am costs the run nothing. Only genuine task failures are
    counted and given up on.
    """
    # Кто отвечает — подписка Claude или API-ключ другого провайдера —
    # решает активный профиль llm.py; форма вывода у всех одна.
    provider = llm.provider()
    # stdin=True — промпт уходит на стандартный ввод, а не аргументом (--inline).
    cmd = llm.agent_cmd(None if stdin else prompt, agent, model, provider, effort)
    env = llm.agent_env(provider)
    # llm_agent не должен спать дольше момента, когда мы убьём процесс по
    # timeout; claude CLI эту переменную не читает.
    env = dict(env, LLM_AGENT_TIMEOUT=str(int(timeout)))
    rate_waits, net_waits, hard_fails, timeouts = 0, 0, 0, 0
    while True:
        try:
            proc = subprocess.run(
                cmd, cwd=ROOT, env=env, capture_output=True, timeout=timeout,
                encoding="utf-8", errors="replace",
                **({"input": prompt} if stdin else {})
            )
            out = (proc.stdout or "") + "\n" + (proc.stderr or "")
            kind = classify(proc.stdout, proc.stderr, proc.returncode)
        except subprocess.TimeoutExpired:
            out, kind = "", "timeout"
        except OSError as exc:
            out, kind = str(exc), "network"

        if kind == "timeout":
            # Раньше это была ветка network — бесконечный повтор без счётчика.
            # Вызов, который стабильно не укладывается в лимит, крутился так
            # всю ночь и не доходил ни до отказа, ни до инженера.
            timeouts += 1
            log("    [!] %s: таймаут %d с (%d из %d)"
                % (tag or agent, timeout, timeouts, MAX_TIMEOUTS))
            if timeouts >= MAX_TIMEOUTS:
                return False, "таймаут %d раз подряд по %d с" % (timeouts, timeout)
            wait_for_internet()
            continue

        if kind == "ok":
            return True, parse_result(proc.stdout, tag)

        if kind == "auth":
            msg = error_text(proc.stdout, out).strip()[:200]
            if provider["kind"] == "openai":
                log("[!] провайдер отверг ключ: %s" % msg)
                raise SystemExit(
                    "Прогон остановлен: %s\nПроверь ключ и доступ профиля «%s» "
                    "(python llm.py key %s) и перезапусти autorun.py — работа не потеряна."
                    % (msg, provider["name"], provider["name"]))
            log("[!] CLI claude не авторизован: %s" % msg)
            raise SystemExit(
                "Прогон остановлен: %s\nЗалогинься в консольном claude (запусти `claude`, "
                "затем /login) и перезапусти autorun.py — работа не потеряна." % msg)

        if kind == "final":
            # Без ожидания сети и без паузы: повтор не поможет, попытку
            # засчитывает внешний цикл.
            msg = error_text(proc.stdout, out)
            log("    [!] %s: повтор не поможет: %s" % (tag or agent, short(msg, 200)))
            return False, msg

        if kind == "ratelimit":
            rate_waits += 1
            delay = seconds_until_reset(out)
            if delay is None:
                # Without a stated reset time, probe rather than commit. Doubling
                # up to MAX_SLEEP would idle five hours over a limit that cleared
                # in one; a probe costs a few hundred tokens, so cap the step at
                # half an hour and let it retry.
                delay = min(600 * (2 ** (rate_waits - 1)), 1800)
            sleep_noisily(delay, "лимит исчерпан")
            continue

        if kind == "network":
            # Unbounded on purpose. A chapter must never be abandoned because
            # the link went down; the driver simply waits for it to come back.
            net_waits += 1
            if net_waits == 1 or net_waits % 10 == 0:
                log("    [!] %s: сбой связи с API (%d подряд): %s"
                    % (tag or agent, net_waits, " ".join(out.split())[:150]))
            wait_for_internet()
            time.sleep(min(5 * net_waits, 60))   # let the endpoint settle
            continue

        hard_fails += 1
        if hard_fails >= 3:
            return False, error_text(proc.stdout, out)
        wait_for_internet()
        sleep_noisily(30, "сбой агента, пробую ещё раз")


def run_py(script, *args, allow_fail=False):
    proc = subprocess.run(
        [sys.executable, script] + list(args), cwd=ROOT,
        capture_output=True, encoding="utf-8", errors="replace",
    )
    if proc.returncode != 0 and not allow_fail:
        log("[!] %s вернул %d: %s" % (script, proc.returncode, (proc.stderr or "")[-300:]))
    return proc.returncode, (proc.stdout or "")


def site_configured():
    """Есть build_site.py и в BOOK.md заполнена «Папка сайта» (правило build_site.book_field)."""
    if not os.path.exists(os.path.join(ROOT, "build_site.py")):
        return False
    try:
        # Читается при каждом вызове: правка BOOK.md посреди прогона действует сразу.
        text = read_text(os.path.join(ROOT, "BOOK.md"))
    except (OSError, ValueError):
        return False
    m = re.search(r"- Папка сайта[^:\n]*:\s*(.+)", text)
    value = m.group(1).strip() if m else ""
    return bool(value) and not value.startswith(("SET-ME", "<!--"))


def site_cap(queue, pos):
    """Последняя глава, которую фоновой сборке можно брать: следующая непереведённая
    сейчас пойдёт в перевод, финализацию и склейку, и сборка не должна застать её
    наполовину готовой."""
    nxt = next((q for q in queue[pos:] if not os.path.exists(ru_path(q))), None)
    return None if nxt is None else nxt - 1


def _site_reap():
    """Забрать код завершившейся фоновой сборки (без ожидания)."""
    proc = _site["proc"]
    if proc is None or proc.poll() is None:
        return
    rc = proc.returncode
    if rc == SITE_BUSY:
        # Замок держал другой процесс, и его снимок мог не включать нашу главу.
        _site["dirty"] = True
    else:
        if rc != 0 and rc != _site["rc"]:
            # Только при смене кода: где сборка падает всегда (на Windows нет
            # fcntl), строка не повторяется после каждой главы.
            log("    [!] сборка сайта вернула %d, см. %s" % (rc, os.path.relpath(SITE_LOG, ROOT)))
        _site["rc"] = rc
    _site["proc"] = None


def site_build(upto=None):
    """Фоновая сборка читалки: никогда не ждёт и не бросает исключений.

    Не чаще раза в SITE_EVERY_SEC, с --if-idle (занятый замок — код 75, запрос
    остаётся) и --upto (глава в работе не попадает на сайт). Вывод — в
    .site_cache/build_site.log, общий для слотов.
    """
    _site["cap"] = upto
    _site_reap()
    if (_site["proc"] is not None or not _site["dirty"]
            or time.time() - _site["last"] < SITE_EVERY_SEC or not site_configured()):
        return
    try:
        os.makedirs(os.path.dirname(SITE_LOG), exist_ok=True)
        try:
            if os.path.getsize(SITE_LOG) > 2000000:
                os.replace(SITE_LOG, SITE_LOG + ".1")
        except OSError:
            pass
        fh = open(SITE_LOG, "a", encoding="utf-8")
        try:
            # Заголовок различает перемешанные записи параллельных слотов.
            fh.write("=== %s autorun pid %d, upto %s ===\n"
                     % (dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), os.getpid(), upto))
            fh.flush()
            # Без start_new_session: сборка остаётся в группе процессов autorun,
            # и killpg из launcher_console и Ctrl+C гасят её вместе с ним. Это
            # безопасно: все записи атомарны, а штамп .build пишется последним.
            # stdout не наследуется: вывод autorun читает лаунчер.
            proc = subprocess.Popen(
                [sys.executable, "build_site.py", "--if-idle"]
                + (["--upto=%d" % upto] if upto is not None else []),
                cwd=ROOT, stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT)
        finally:
            fh.close()               # у потомка своя копия дескриптора
    except OSError as e:
        if _site["rc"] != -1:
            log("    [!] сборку сайта не запустить: %s" % e)
        _site["rc"] = -1             # dirty остаётся: попробуем на следующем тике
        return
    _site["proc"], _site["dirty"], _site["last"] = proc, False, time.time()


def site_tick():
    # Кап, сохранённый при последнем вызове, верен всё время, пока глава в работе.
    site_build(_site["cap"])


def site_build_final(*extra):
    """Одна блокирующая сборка в конце прогона, без --if-idle и --upto."""
    # Сначала дождаться своей фоновой: капнутая сборка, закончившись после
    # финальной, выложила бы на одну главу меньше.
    if _site["proc"] is not None:
        _site["proc"].wait()
        _site_reap()
    # Ждёт сборки других слотов; если ничего не изменилось — «Без изменений».
    rc, _ = run_py("build_site.py", *extra, allow_fail=True)
    if rc != 0:
        log("    [!] финальная сборка сайта вернула %d" % rc)


def pending_chapters():
    """Untranslated chapters in reading order, minus the ones set aside."""
    # По факту файлов в chapters/, а не по снимку manifest.json: снимок пишется
    # в конце скачивания и во время докачки видит лишь то, что было до неё.
    order = sorted(
        int(f[8:12]) for f in os.listdir(os.path.join(ROOT, "chapters"))
        if re.match(r"chapter_\d{4}\.txt$", f)
    )
    excluded = load_excluded()
    return [i for i in order if i not in excluded and not os.path.exists(ru_path(i))]


def accept_chapter(idx):
    """Strip markers and validate. Returns (ok, problem)."""
    status, detail, text = finalize.finalize_one(idx)
    if status == "fail":
        return False, detail
    if status == "ok":
        write_text(ru_path(idx), text + "\n")

    # Агент отчитался об успехе, но файла нет. Это рядовой отказ, а не аварийная
    # ситуация: цикл выше умеет повторять главу и умеет звать разбирающего.
    # Пока проверка читала файл вслепую, такой случай ронял ВЕСЬ прогон
    # FileNotFoundError'ом — на главе 1411 прогон встал ровно так, потеряв
    # оставшиеся 3464 главы очереди из-за одного неудачного вызова агента.
    if not os.path.exists(ru_path(idx)):
        return False, "агент не создал файл перевода"

    problems = validate_translation(read_text(chapter_path(idx)), read_text(ru_path(idx)))
    if problems:
        return False, "; ".join(problems[:3])
    return True, None


def build_fix_dossier(idx, reasons, prior_verdict=None):
    """Write the evidence file the engineer works from.

    Pointers rather than transcripts: the agent reads the files itself, and a
    dossier that inlined both texts would cost more than the diagnosis. What is
    inlined is the one thing it cannot reconstruct -- the rejection reason from
    each attempt, since the rejected outputs overwrite each other in ru_rejected.
    """
    os.makedirs(FIXES_DIR, exist_ok=True)
    src = chapter_path(idx)
    n_src = len(split_paragraphs(read_text(src))) if os.path.exists(src) else 0
    bad = os.path.join(REJECT_DIR, "chapter_%04d.txt" % idx)
    n_bad = len(split_paragraphs(read_text(bad))) if os.path.exists(bad) else 0

    lines = [
        "# Застряла глава %04d" % idx,
        "",
        "Глава не прошла приёмку %d раз подряд. Причины по попыткам:" % len(reasons),
        "",
    ]
    for n, why in enumerate(reasons, 1):
        lines.append("%d. %s" % (n, why))
    if n_bad:
        bad_line = ("- забракованный перевод: `ru_rejected/chapter_%04d.txt`"
                    " — абзацев %d" % (idx, n_bad))
    else:
        bad_line = "- забракованный перевод: не сохранился"
    lines += [
        "",
        "## Файлы",
        "",
        "- исходник: `chapters/chapter_%04d.txt` — абзацев %d" % (idx, n_src),
        bad_line,
        "- задание переводчику: `batches/task_%04d.md`" % idx,
        "- приёмка: `common.validate_translation`",
        "",
    ]
    if len(set(reasons)) == 1 and len(reasons) > 1:
        lines += [
            "Причина отказа **одна и та же во всех попытках**. Разные прогоны",
            "модели сошлись на одном решении — это довод в пользу того, что",
            "правы они, а не приёмка.",
            "",
        ]
    if prior_verdict:
        lines += [
            "## Прошлый твой вердикт по этой главе не помог",
            "",
            "```json",
            json.dumps(prior_verdict, ensure_ascii=False, indent=2),
            "```",
            "",
            "Он не снял затык. Не повторяй ту же правку — ищи причину глубже.",
            "",
        ]
    lines += ["Вердикт пиши в `fixes/stuck_%04d.json`." % idx, ""]
    path = os.path.join(FIXES_DIR, "stuck_%04d.md" % idx)
    write_text(path, "\n".join(lines))
    return path


def call_fixer(idx, reasons, prior_verdict=None, model="opus"):
    """Escalate a jammed chapter to the engineer. Returns its verdict or None.

    Runs on opus deliberately: this is the one step in the pipeline that reasons
    about the pipeline itself, and it edits shared rules that touch all the
    chapters. The two jams seen so far both needed a corpus-wide regex written
    without breaking real prose -- not a job for the cheap tier.
    """
    build_fix_dossier(idx, reasons, prior_verdict)
    log("    >>> вызываю инженера (%s) на гл.%04d после %d отказов"
        % (model, idx, len(reasons)))

    ok, report = run_claude(
        "Файл задания: fixes/stuck_%04d.md" % idx,
        agent="fixer", timeout=FIXER_TIMEOUT, tag="fixer_%04d" % idx,
        model=model)
    if not ok:
        log("    <<< инженер не справился: %s" % short(report, 200))
        return None

    verdict_path = os.path.join(FIXES_DIR, "stuck_%04d.json" % idx)
    if not os.path.exists(verdict_path):
        log("    <<< инженер не оставил вердикта: %s" % short(report, 200))
        return None
    try:
        verdict = json.loads(read_text(verdict_path))
    except ValueError:
        log("    <<< вердикт инженера не разобрался как JSON")
        return None

    log("    <<< причина: %s | %s"
        % (verdict.get("root_cause", "?"), short(verdict.get("diagnosis", ""), 200)))
    if verdict.get("action"):
        log("        сделано: %s" % short(verdict["action"], 200))
    if verdict.get("needs_human"):
        log("        [!] инженер просит человека — см. %s" % verdict_path)
    return verdict


def reject_chapter(idx, why):
    os.makedirs(REJECT_DIR, exist_ok=True)
    src = ru_path(idx)
    if os.path.exists(src):
        # Keep the evidence, but get it out of ru/ -- a file left there would be
        # counted as a finished chapter by every other script in the project.
        os.replace(src, os.path.join(REJECT_DIR, "chapter_%04d.txt" % idx))
    log("    [брак] гл.%04d: %s" % (idx, why))


def stuck_fingerprint(idx):
    """Времена правки файлов, от которых зависит застрявшая глава.

    Исходник, промпт переводчика, правила приёмки и сборки задания, вердикт
    инженера и fixes/retry_NNNN (touch-файл: человек просит повторить). Общие
    файлы, которые соседние слоты пишут после каждой главы (glossary_v2.json,
    new_terms_raw.txt), сюда не входят — иначе ожидание будило бы каждый чих.
    Исключение (excluded_chapters.json) проверяется напрямую.
    """
    paths = [
        chapter_path(idx),
        os.path.join(ROOT, ".claude", "agents", "translator.md"),
        os.path.join(ROOT, "common.py"),
        os.path.join(ROOT, "finalize.py"),
        os.path.join(ROOT, "build_batches.py"),
        os.path.join(ROOT, "lang.py"),
    ] + [language_file(c) for c in language_codes()] + [
        os.path.join(FIXES_DIR, "stuck_%04d.json" % idx),
        os.path.join(FIXES_DIR, "retry_%04d" % idx),
    ]
    out = []
    for p in paths:
        try:
            out.append((p, os.path.getmtime(p)))
        except OSError:
            out.append((p, None))
    return tuple(out)


def human_resolution(idx):
    """Решил ли человек главу сам: 'excluded', 'done' или None.

    Переводчика не зовёт. Готовый файл в ru/ судится той же приёмкой, что и
    перевод агента (файл без маркеров finalize_one пропускает, и чистый текст
    проверяется как есть). Не прошёл — уходит в ru_rejected с причиной в логе,
    а не затирается следующим переводом. Файл моложе HUMAN_FILE_SETTLE секунд
    не трогается. Повторный вызов на уже принятом файле снова даёт 'done'.
    """
    if idx in load_excluded():
        return "excluded"
    p = ru_path(idx)
    try:
        age = time.time() - os.path.getmtime(p)
    except OSError:
        return None
    if age < HUMAN_FILE_SETTLE:
        return None
    log("    в ru/ найден готовый файл гл.%04d, проверяю приёмкой" % idx)
    try:
        good, why = accept_chapter(idx)
    except (OSError, ValueError) as e:
        # Файл не в UTF-8 (cp1251, UTF-16 из Блокнота) или не читается: исключение
        # уронило бы слот, а после перезапуска непроверенный файл в ru/ сошёл бы
        # за готовую главу. Пусть уходит в ru_rejected, как любой брак.
        good, why = False, "файл не читается (%s: %s)" % (type(e).__name__, e)
    if good:
        log("    гл.%04d: готовый файл принят без перевода" % idx)
        return "done"
    reject_chapter(idx, "файл в ru/ не прошёл приёмку: %s" % why)
    return None


def wait_while_stuck(idx, fp0=None):
    """Ждать, пока человек что-то поменяет, вместо перевода каждые полчаса.

    Возвращается, когда глава решена человеком (исключена или принят готовый
    файл — это разбирает верх цикла в main), когда изменился один из файлов
    stuck_fingerprint или когда прошло STUCK_RETRY. В state ничего не пишет.

    fp0 — отпечаток, снятый до последней попытки (main берёт его перед
    build_batches и обновляет после инженера): правка, сделанная человеком,
    пока шла попытка, этой попыткой не использована и будит ожидание на
    первом же опросе, а не через STUCK_RETRY.
    """
    if fp0 is None:
        fp0 = stuck_fingerprint(idx)
    since = last_beat = time.time()
    log("    [!] гл.%04d ждёт человека: правка правил/исходника, touch fixes/retry_%04d, "
        "готовый ru/chapter_%04d.txt или запись в excluded_chapters.json. "
        "Пока ничего не изменилось — не перевожу" % (idx, idx, idx))
    while True:
        time.sleep(STUCK_POLL)
        # Отложенная сборка сайта не должна ждать часами вместе с главой.
        site_tick()
        if human_resolution(idx):
            return
        fp = stuck_fingerprint(idx)
        if fp != fp0:
            changed = [p for (p, m0), (_, m1) in zip(fp0, fp) if m0 != m1]
            log("    гл.%04d: изменилось %s — пробую ещё раз"
                % (idx, ", ".join(os.path.relpath(p, ROOT) for p in changed)))
            names = {os.path.basename(p) for p in changed}
            if names & {"common.py", "finalize.py", "lang.py"}:
                # build_batches идёт отдельным процессом и правку видит, а
                # проверка приёмки импортирована в этот процесс при старте.
                log("    [!] правила приёмки загружены при старте слота: "
                    "если менялась проверка, перезапустите слот")
            return
        now = time.time()
        if now - since >= STUCK_RETRY:
            log("    гл.%04d: %d ч без перемен, пробую ещё раз на удачу"
                % (idx, round((now - since) / 3600)))
            return
        if now - last_beat >= 1800:
            last_beat = now
            log("    ... гл.%04d всё ещё ждёт, %d мин" % (idx, round((now - since) / 60)))


def update_glossary(report_line, idx):
    """Fold this chapter's terms in before the next chapter is dispatched."""
    with GlossaryLock():
        if report_line:
            with open(REPORTS_FILE, "a", encoding="utf-8") as fh:
                fh.write(report_line.strip() + "\n")

        # Both of these exit 1 on unresolved conflicts, and that is not fatal
        # here: the disputed term simply stays out of the glossary, which is the
        # safe default. Auto-picking a winner is exactly the drift this design
        # prevents.
        run_py("glossary_accumulate.py", allow_fail=True)
        rc, out = run_py("glossary_merge.py", allow_fail=True)
        if rc != 0:
            with open(COLLISION_LOG, "a", encoding="utf-8") as fh:
                fh.write("--- после гл.%04d\n%s\n" % (idx, out[-1500:]))


def do_prewave(lo, hi, model="claude-opus-5-5", effort=None):
    log("[этап] термины диапазона %d-%d до перевода" % (lo, hi))
    rc, out = run_py("prewave_terms.py", "--range", str(lo), str(hi), allow_fail=True)
    tag = "wave_%04d_%04d" % (lo, hi)
    task = os.path.join(ROOT, "glossary_batches", "judge_" + tag + ".md")
    if not os.path.exists(task):
        log("    новых кандидатов нет, суд не нужен")
        return
    ok, report = run_claude(
        "Файл задания: glossary_batches/judge_%s.md" % tag,
        agent="judge", timeout=JUDGE_TIMEOUT, tag="judge", model=model, effort=effort)
    log("    судья: %s" % (report.replace("\n", " ")[:160] if ok else "НЕ СПРАВИЛСЯ"))
    with GlossaryLock():
        run_py("glossary_merge.py", allow_fail=True)


def audit_glossary(model, effort, lo, hi):
    """Судья проверяет термины, которые переводчики добавили сами (glossary_audit.py).

    Имя из отчёта переводчика сразу становится каноном для следующих глав. Без
    проверки так на «Охотнике из другого мира» за 324 главы набралось 526
    терминов: одни и те же сущности получили разные имена, персонаж сменил пол.
    Аудит каждые --audit-every глав ловит это, пока имя не разошлось по книге.
    """
    if glossary_audit.pending_verdicts():
        # Прошлый аудит оборвался между судом и применением — сначала применить.
        with GlossaryLock():
            glossary_audit.apply()
    n = glossary_audit.build()
    if not n:
        log("    аудит глоссария: новых терминов нет")
        return
    log("[этап] аудит глоссария после гл.%04d: %d терминов, судья %s" % (hi, n, model))
    for nn, ok, report in glossary_audit.run(
            lambda prompt, agent, tag: run_claude(prompt, agent, tag=tag, model=model, effort=effort)):
        log("    пакет %s: %s" % (nn, report if ok else "НЕ СПРАВИЛСЯ — " + report))
    with GlossaryLock():
        summary = glossary_audit.apply()
    log("    аудит: " + glossary_audit.describe(summary))
    hint = glossary_audit.align_hint(summary, hi)
    if hint:
        log("    имена поменялись, а главы с ними уже переведены — выровнять: " + hint)


def main():
    global CLAUDE
    ap = argparse.ArgumentParser(description="Последовательный автономный перевод")
    ap.add_argument("--count", type=int, default=70, help="сколько глав перевести за прогон")
    ap.add_argument("--until", type=int, metavar="N",
                    help="переводить до главы N включительно (вместо --count)")
    ap.add_argument("--range", type=int, nargs=2, metavar=("LO", "HI"),
                    help="только главы LO..HI — участок параллельного прогона")
    ap.add_argument("--slot", default="",
                    help="имя параллельного прогона: свои файлы состояния и логов")
    # Суд идёт по умолчанию. Раньше он включался флагом --prewave, и прогон
    # 119-500 ушёл без него просто потому, что флаг забыли дописать. Цена
    # забывчивости: 13 терминов разъехались по смыслу, 56 лишних написаний,
    # народ 亞特族群 получил пятнадцать разных имён. Отключать теперь надо
    # осознанно, а не помнить о включении.
    ap.add_argument("--no-prewave", dest="prewave", action="store_false",
                    default=True, help="не судить коинажи диапазона перед переводом")
    ap.add_argument("--terms-only", action="store_true",
                    help="только суд терминов окнами --wave по оригиналу (весь тайтл "
                         "или --range), без перевода")
    ap.add_argument("--wave", type=int, default=100, metavar="N",
                    help="судить термины окнами по N глав (по умолчанию 100)")
    ap.add_argument("--model", default="claude-opus-5-5",
                    help="модель для переводчика и судьи терминов (по умолчанию claude-opus-5-5: в слепом сравнении гл.1 обошёл sonnet по точности и стилю, ~$0.36 за главу против ~$0.12)")
    ap.add_argument("--judge-model",
                    help="модель судьи терминов (по умолчанию — как --model)")
    ap.add_argument("--audit-every", type=int, default=25, metavar="N",
                    help="каждые N принятых глав судья (--judge-model) проверяет термины, "
                         "которые переводчики добавили сами; 0 — выключить (по умолчанию 25)")
    ap.add_argument("--effort", choices=("low", "medium", "high", "xhigh", "max"),
                    help="уровень effort переводчика и судьи терминов "
                         "(по умолчанию — как настроен claude CLI)")
    ap.add_argument("--fixer-model", default="opus",
                    help="модель для инженера при застрявшей главе (по умолчанию opus)")
    ap.add_argument("--inline", action="store_true",
                    help="перевод одним запросом: задание уходит в сообщении, ответ модели "
                         "и есть перевод (без Read/Write; по умолчанию — три запроса на главу)")
    ap.add_argument("--status", action="store_true", help="показать состояние и выйти")
    args = ap.parse_args()

    # Свои файлы у каждого параллельного прогона, и переименование ДО первого
    # обращения к ним. Общий state с шестнадцатью писателями терял бы "done"
    # пятнадцати из них при каждом save_state, а общий лог перемешивал бы
    # строки до нечитаемости.
    global STATE_FILE, LOG_FILE, USAGE_FILE
    if args.slot:
        STATE_FILE = os.path.join(ROOT, "autorun_state_%s.json" % args.slot)
        LOG_FILE = os.path.join(ROOT, "autorun_%s.log" % args.slot)
        USAGE_FILE = os.path.join(ROOT, "autorun_usage_%s.jsonl" % args.slot)
        if args.range:
            # Участок слота — для сводки parallel_status.py. Свой файл на слот:
            # общий журнал при одновременном старте шестнадцати слотов
            # затирал бы записи друг друга.
            save_json(os.path.join(ROOT, "parallel_range_%s.json" % args.slot),
                      {"slot": args.slot, "lo": args.range[0], "hi": args.range[1]})

    state = load_state()
    todo = pending_chapters()
    # Nothing is ever excluded from the queue. A chapter that failed before
    # is simply a chapter without a file, and it comes first in reading order.
    aside = set(state.get("set_aside", []))
    # --until names a place in the book, --count a quantity of work. The former
    # survives restarts unchanged: after a crash at chapter 300 the same
    # --until 500 still means "up to 500", where --count would silently extend
    # the target by everything already finished.
    if args.range:
        lo, hi = args.range
        queue = [i for i in todo if lo <= i <= hi]
    elif args.until:
        queue = [i for i in todo if i <= args.until]
    else:
        queue = todo[:args.count]

    if args.status:
        done = len([f for f in os.listdir(RU_DIR) if f.startswith("chapter_")])
        print("Переведено файлов : %d" % done)
        print("Осталось          : %d" % len(todo))
        print("Не дались ранее   : %s" % (sorted(aside) or "нет"))
        print("Очередь этого прогона: %s" % (queue[:10] or "пусто"))
        u = usage_summary()
        if u:
            print("")
            print("Замерено на %d главах:" % u["chapters"])
            print("  токенов на главу : %.1fk" % (u["tokens_per_chapter"] / 1000))
            print("  долларов на главу: $%.4f" % u["usd_per_chapter"])
            print("  прогноз на остаток (%d глав): %.1fM токенов, $%.0f"
                  % (len(todo),
                     u["tokens_per_chapter"] * len(todo) / 1e6,
                     u["usd_per_chapter"] * len(todo)))
        return

    if args.terms_only:
        # Суд по оригиналу: кандидатов prewave_terms собирает из chapters/, так
        # что глоссарий всей книги можно вынести до первой переведённой главы.
        # Окна идут строго подряд — вердикты окна вливаются в глоссарий до суда
        # следующего, и судья видит уже принятые написания.
        CLAUDE = find_claude()
        lo, hi = args.range or (1, max(
            int(f[8:12]) for f in os.listdir(os.path.join(ROOT, "chapters"))
            if re.match(r"chapter_\d{4}\.txt$", f)))
        log("=" * 62)
        log("Суд терминов без перевода: главы %d-%d окнами по %d (%s)"
            % (lo, hi, args.wave, args.model))
        log("=" * 62)
        for w in range(lo, hi + 1, args.wave):
            do_prewave(w, min(w + args.wave - 1, hi), args.model)
        log("Суд терминов закончен. Дальше: python autorun.py")
        return

    if not queue:
        log("Непереведённых глав не осталось.")
        return

    CLAUDE = find_claude() if llm.provider()["kind"] == "cli" else None
    blockers = llm.problems()
    if blockers:
        raise SystemExit("Провайдер модели не готов:\n  " + "\n  ".join(blockers))
    state["started"] = dt.datetime.now().isoformat(timespec="seconds")
    # Границы участка — в собственный state слота: по ним parallel_status
    # находит прогоны сам. Общий файл с границами писали бы 16 процессов разом.
    if args.range:
        state["range"] = list(args.range)
    save_state(state)

    log("=" * 62)
    log("Последовательный прогон: %d глав, с %d по %d" % (len(queue), queue[0], queue[-1]))
    refresh_translator_prompt(args.inline, announce=True)
    log("Агент: %s (%s%s). Лимиты пережидаются, работа не теряется."
        % (INLINE_AGENT + ", один запрос на главу" if args.inline else "translator",
           args.model, ", effort %s" % args.effort if args.effort else ""))
    log("=" * 62)

    # Суд идёт окнами, а не одним куском на всю очередь. Раньше здесь стоял один
    # вызов на queue[0]..queue[-1], и на прогоне «до конца книги» это означало
    # диапазон в 3476 глав: судье уходит список кандидатов, собранный со всего
    # остатка, а перевод не начинается, пока он не вынесет вердикт по всему.
    # Окно возвращает механизм в тот размер, на котором он обкатан.
    judged_until = -1

    started = time.time()
    ok_count = 0
    since_audit, audit_from, last_ok = 0, None, None
    for n, idx in enumerate(queue, 1):
        if os.path.exists(ru_path(idx)):
            continue                      # finished by an earlier run

        # Окно судится ровно перед тем, как в него войти. Считается от текущей
        # главы, а не от начала очереди, поэтому перезапуск после обрыва берёт
        # окно с места остановки и не пересуживает уже пройденное.
        if args.prewave and idx > judged_until:
            hi = min(idx + args.wave - 1, queue[-1])
            do_prewave(idx, hi, args.judge_model or args.model, args.effort)
            judged_until = hi
        attempts = 0
        reasons = []            # one rejection reason per failed acceptance
        fixer_runs = 0
        verdict = None

        # Strictly blocking: chapter N+1 is never started until N is on disk
        # and validated. Skipping is not a lesser failure here, it is the worst
        # one -- the chapters after a gap get translated without the terms the
        # missing chapter introduced, so one skip silently corrupts everything
        # downstream of it. Better to sit on a chapter for an hour.
        while True:
            # Человек мог решить главу сам, пока она стояла: исключил её, положил
            # готовый файл в ru/. Наш собственный ход файла в ru/ здесь не
            # оставляет (готовые главы пропускает внешний continue, брак
            # reject_chapter уносит в ru_rejected), так что найденный файл —
            # от человека или другого инструмента. Переводчик тут не зовётся.
            res = human_resolution(idx)
            # Файл ещё копируется: не судить его и не давать переводчику его
            # затереть — дождаться, пока он постоит HUMAN_FILE_SETTLE секунд.
            while res is None and os.path.exists(ru_path(idx)):
                try:
                    left = HUMAN_FILE_SETTLE - (time.time() - os.path.getmtime(ru_path(idx)))
                except OSError:
                    break
                if left <= 0:
                    break
                time.sleep(left + 0.1)
                res = human_resolution(idx)
            if res == "excluded":
                log("    гл.%04d исключена человеком (%s), иду дальше"
                    % (idx, load_excluded().get(idx) or "причина не указана"))
                # Иначе set_aside продолжал бы числить её застрявшей.
                state.get("fixer", {}).pop(str(idx), None)
                save_state(state)
                break
            if res == "done":
                # Готовый файл человека принят: дальше общий путь успеха.
                good, why, report = True, None, ""
            else:
                attempts += 1
                site_build(idx - 1)     # отложенная сборка — до следующей попытки
                state["attempts"][str(idx)] = attempts
                save_state(state)

                log("[%d/%d] гл.%04d, попытка %d" % (n, len(queue), idx, attempts))
                # Отпечаток — до сборки задания: всё, что человек поменяет после
                # этой точки, попытка уже не увидит, и ожидание должно на это
                # проснуться.
                fp_attempt = stuck_fingerprint(idx)
                refresh_translator_prompt(args.inline)
                run_py("build_batches.py", "--only", str(idx), allow_fail=True)

                if args.inline:
                    ok, report = run_inline(idx, args.model, args.effort)
                else:
                    ok, report = run_claude(
                        "Файл задания: batches/task_%04d.md" % idx,
                        agent="translator", tag="%04d" % idx, model=args.model,
                        effort=args.effort)
                if not ok:
                    # Отказ агента (сбой CLI, таймауты) — такая же неудачная
                    # попытка, как брак на приёмке, и считается в reasons. Раньше
                    # здесь был голый continue: глава, на которой агент падает
                    # каждый раз, крутилась вечно и не доходила до инженера.
                    log("    агент не справился: %s" % short(report, 200))
                    wait_for_internet()
                    good, why = False, "агент не справился: %s" % short(report, 150)
                else:
                    good, why = accept_chapter(idx)
                if not good:
                    reject_chapter(idx, why)
                    reasons.append(why)

                    # Three rejections is the signal, not the count of a countdown:
                    # the engineer is called once per FIXER_AFTER failures, and its
                    # verdict is fed back in if a second call is needed.
                    if len(reasons) % FIXER_AFTER == 0 and fixer_runs < MAX_FIXER_RUNS:
                        fixer_runs += 1
                        fp_pre = stuck_fingerprint(idx)
                        verdict = call_fixer(idx, reasons, verdict, args.fixer_model)
                        # Вердикт и правки инженера — не повод будить ожидание:
                        # он сам решил, повторять ли. Поэтому то, что поменялось за
                        # время его работы, входит в отпечаток, а правки человека,
                        # сделанные во время самой попытки (до инженера), — нет:
                        # шестая попытка всегда кончается инженером, и без этого
                        # они тонули бы на STUCK_RETRY. retry_NNNN инженер не
                        # трогает: его касание всегда от человека и всегда будит.
                        retry_touch = os.path.join(FIXES_DIR, "retry_%04d" % idx)
                        fp_attempt = tuple(
                            post if pre != post and post[0] != retry_touch else att
                            for att, pre, post in zip(fp_attempt, fp_pre,
                                                      stuck_fingerprint(idx)))
                        state["fixer"] = state.get("fixer", {})
                        state["fixer"][str(idx)] = {
                            "runs": fixer_runs,
                            "verdict": verdict,
                        }
                        save_state(state)
                        if verdict and verdict.get("retry"):
                            # The cause is reportedly gone, so the next attempt is a
                            # fresh start rather than a fourth identical failure.
                            reasons = []
                            continue

                    if fixer_runs >= MAX_FIXER_RUNS:
                        # Still blocking on purpose -- skipping corrupts the glossary
                        # for every later chapter -- but at a pace that does not burn
                        # the night's budget on a chapter nobody can translate.
                        log("    [!] гл.%04d не поддаётся, инженер отработал %d раза. "
                            "Нужен человек: fixes/stuck_%04d.json"
                            % (idx, fixer_runs, idx))
                        wait_while_stuck(idx, fp_attempt)
                        continue

                    if reject_needs_backoff(ok, why):
                        sleep_noisily(min(15 * attempts, 120), "перевод не прошёл приёмку")
                    else:
                        # Брак по содержанию: ждать нечего, следующая попытка — сразу.
                        time.sleep(2)
                    continue

            # Фраза, разрезанная между абзацами (запятая в конце, следующий со
            # строчной или с имени), склеивается сразу в обеих сторонах — до того,
            # как глава уйдёт в глоссарий, на сайт и к читателю.
            merged, _ = merger.fix_chapter(idx, apply=True)
            if merged:
                log("    склеено разрезанных фраз: %d" % merged)
            update_glossary(report, idx)
            state["done"].append(idx)
            save_state(state)
            # Публичная читалка получает главу в фоне, не чаще раза в SITE_EVERY_SEC:
            # следующая глава не ждёт EPUB/PDF, сбой сборки перевод не останавливает,
            # вывод — в .site_cache/build_site.log.
            _site["dirty"] = True
            site_build(site_cap(queue, n))
            # Манга: перевод сразу вписывается в страницы (manga_ru/), замечания —
            # в manga/chapter_NNNN/review.html. Сбой отрисовки перевод не останавливает.
            if IS_MANGA:
                rc, out = run_py("manga.py", "render", "--only", str(idx), allow_fail=True)
                if rc == 0 and out.strip():
                    log("    " + out.strip().splitlines()[-1])
            ok_count += 1
            elapsed = (time.time() - started) / 60
            log("    готово | %s | всего %d, %.0f мин, ~%.1f мин/глава"
                % (short(report), ok_count, elapsed,
                   elapsed / max(ok_count, 1)))
            since_audit, last_ok = since_audit + 1, idx
            audit_from = audit_from or idx
            if args.audit_every and since_audit >= args.audit_every:
                audit_glossary(args.judge_model or args.model, args.effort, audit_from, idx)
                since_audit, audit_from = 0, None
            break

    site_build(None)                # не ждёт: последняя глава не стоит за судьёй
    if args.audit_every and since_audit:
        audit_glossary(args.judge_model or args.model, args.effort, audit_from, last_ok)
    if ok_count and site_configured():
        site_build_final("--files")  # файлы для скачивания догоняют страницы в конце прогона
    log("=" * 62)
    log("Прогон закончен: переведено %d из %d за %.0f мин"
        % (ok_count, len(queue), (time.time() - started) / 60))
    log("Дальше: python verify.py")


if __name__ == "__main__":
    main()
