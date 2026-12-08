#!/usr/bin/env python3
"""Встроенный агент для OpenAI-совместимых API — замена `claude -p --agent`.

Принимает те же флаги, что и claude CLI, и печатает тот же JSON-конверт,
поэтому драйверам всё равно, кто отработал задание:

    python llm_agent.py -p "Файл задания: batches/task_0001.md" \\
        --agent translator --model ИМЯ_МОДЕЛИ --output-format json

Промпт агента и список его инструментов берутся из `.claude/agents/ИМЯ.md`
(тело файла и поле `tools:`). Инструменты повторяют набор Claude Code: Read,
Write, Edit, Bash, Grep, Glob. Файловые инструменты работают только внутри
каталога проекта.

Провайдер (адрес, ключ) — активный профиль `llm.py`. Запускать напрямую
обычно незачем: это делают `llm.agent_cmd()` и драйверы.
"""

import argparse
import base64
import fnmatch
import glob as globlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request

import llm

ROOT = llm.ROOT
AGENTS_DIR = os.path.join(ROOT, ".claude", "agents")
MAX_TURNS = 80
# Первый обрыв посреди вызова инструмента доходит до модели как ошибка JSON,
# и она может сменить подход. Второй обрыв подряд значит, что лимита вывода
# мало: дальше история только растёт, и каждый шаг упирается в тот же лимит.
MAX_CUT_TURNS = 2
READ_LIMIT = 2000           # строк за одно чтение
OUTPUT_LIMIT = 30000        # символов вывода инструмента
READ_CHARS = 100000  # символов за одно чтение Read (около 25k токенов, как у Read в Claude Code)
HTTP_TIMEOUT = 600
# Повторы на 429/5xx/обрыве при известном LLM_AGENT_TIMEOUT ограничены не
# числом, а временем: процесс агента
# убивает вызывающий драйвер (run_claude и др.) по своему таймауту, и сон,
# который до этого момента не кончится, только превратит понятный конверт
# «rate limit»/«service unavailable» в безликий таймаут.
RETRY_MAX = 12              # жёсткий предел попыток на один запрос — страховка
RETRY_STEP_CAP = 120        # самая длинная одиночная пауза отступа
RETRY_AFTER_CAP = 300       # больше этого Retry-After не слушаем
RETRY_RESERVE = 360         # за столько секунд до убийства новый сон не начинаем: нужен запас на сам повтор
                            # (у короткого таймаута — не больше его половины)
STARTED = time.time()       # примерно старт процесса — с него идут часы вызывающего
# Без LLM_AGENT_TIMEOUT таймаут вызывающего неизвестен: его ставит только
# run_claude, а llm.run_agent и прочие драйверы — нет, и среди них есть
# короткие (`llm.py test` — 180 с, morph_rename — 300 с) и длинные (до 3600 с).
# Тогда повторы прежние: столько попыток, пауза не длиннее LEGACY_SLEEP_CAP.
LEGACY_RETRIES = 4
LEGACY_SLEEP_CAP = 60

HARNESS = """

---
Среда выполнения. Ты работаешь автономно в каталоге проекта; пути к файлам —
относительно него. Действуй только через инструменты, вопросов не задавай:
на них некому ответить. Инструмент Read отдаёт строки с номерами
(«номер<TAB>текст») — номер и табуляция в файл не входят, в Edit и Write их
не переноси. Когда работа сделана, ответь обычным сообщением без вызова
инструментов: оно и будет твоим отчётом."""

TOOL_SPECS = {
    "Read": ("Прочитать текстовый файл. Возвращает строки с номерами. Для длинного "
             "файла приходит частями: в конце ответа сказано, с какого offset читать дальше. "
             "Картинку (png, jpg, webp) показывает целиком.",
             {"file_path": ("string", "путь к файлу"),
              "offset": ("integer", "номер первой строки, с 1"),
              "limit": ("integer", "сколько строк прочитать")}, ["file_path"]),
    "Write": ("Создать файл или полностью заменить его содержимое.",
              {"file_path": ("string", "путь к файлу"),
               "content": ("string", "полное содержимое файла")}, ["file_path", "content"]),
    "Edit": ("Точечная замена в файле: old_string обязан встречаться ровно один раз "
             "(или задай replace_all). Бери old_string из файла дословно, без номеров строк.",
             {"file_path": ("string", "путь к файлу"),
              "old_string": ("string", "заменяемый текст, дословно"),
              "new_string": ("string", "новый текст"),
              "replace_all": ("boolean", "заменить все вхождения")},
             ["file_path", "old_string", "new_string"]),
    "Bash": ("Выполнить команду оболочки в каталоге проекта.",
             {"command": ("string", "команда"),
              "timeout": ("integer", "секунд, по умолчанию 120, максимум 600")}, ["command"]),
    "Grep": ("Поиск регулярного выражения по файлам. Возвращает «файл:строка:текст».",
             {"pattern": ("string", "регулярное выражение"),
              "path": ("string", "файл или каталог, по умолчанию весь проект"),
              "glob": ("string", "маска имён файлов, например *.py")}, ["pattern"]),
    "Glob": ("Список файлов по маске, например ru/chapter_00*.txt или **/*.py.",
             {"pattern": ("string", "маска")}, ["pattern"]),
}


class ApiError(Exception):
    subtype = "error"           # поле subtype конверта


class FatalApiError(ApiError):
    """Повтором не лечится: неверный ключ, имя модели, сам запрос."""


class AuthApiError(FatalApiError):
    """Ключ, доступ или оплата: прогон правильно остановить."""
    subtype = "authentication_error"


class MaxTurnsError(FatalApiError):
    """Агент не уложился в MAX_TURNS шагов."""
    subtype = "error_max_turns"     # так называет этот исход claude CLI


class TruncatedError(FatalApiError):
    """Ответ модели обрезан лимитом вывода."""
    subtype = "error_max_output"


class RefusalError(FatalApiError):
    """Модель или модерация провайдера отказались отвечать."""
    subtype = "refusal"


# --------------------------------------------------------------------------
# Описание агента
# --------------------------------------------------------------------------

def load_agent(name):
    """(системный промпт, [инструменты]) из .claude/agents/NAME.md."""
    if not name:
        return "", []
    path = os.path.join(AGENTS_DIR, name + ".md")
    if not os.path.exists(path):
        raise FatalApiError("нет описания агента: .claude/agents/%s.md" % name)
    with open(path, encoding="utf-8") as f:
        text = f.read()
    tools = list(TOOL_SPECS)
    m = re.match(r"^---\n(.*?)\n---\n?", text, re.S)
    if m:
        t = re.search(r"^tools:\s*(.+)$", m.group(1), re.M)
        if t:
            tools = [x.strip() for x in t.group(1).split(",") if x.strip() in TOOL_SPECS]
        text = text[m.end():]
    return text.strip(), tools


def tool_schema(names):
    out = []
    for n in names:
        desc, props, required = TOOL_SPECS[n]
        out.append({"type": "function", "function": {
            "name": n, "description": desc,
            "parameters": {
                "type": "object",
                "properties": {k: {"type": t, "description": d} for k, (t, d) in props.items()},
                "required": required,
            }}})
    return out


# --------------------------------------------------------------------------
# Инструменты
# --------------------------------------------------------------------------

def safe_path(path):
    full = os.path.realpath(os.path.join(ROOT, str(path or "")))
    root = os.path.realpath(ROOT)
    if full != root and not full.startswith(root + os.sep):
        raise ValueError("путь вне каталога проекта: %s" % path)
    return full


def clip(text):
    if len(text) > OUTPUT_LIMIT:
        return text[:OUTPUT_LIMIT] + "\n… [вывод обрезан, всего %d символов]" % len(text)
    return text


IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
               ".webp": "image/webp", ".gif": "image/gif"}


class ImageResult(str):
    """Ответ Read на картинку. Сама картинка не помещается в сообщение
    инструмента (у OpenAI-совместимых API там только текст), поэтому run()
    прикладывает её следом отдельным сообщением пользователя."""

    def __new__(cls, path, rel):
        obj = str.__new__(cls, "картинка %s — приложена следующим сообщением" % rel)
        obj.path, obj.rel = path, rel
        return obj


def image_message(results):
    parts = []
    for r in results:
        with open(r.path, "rb") as f:
            data = base64.b64encode(f.read()).decode("ascii")
        mime = IMAGE_TYPES[os.path.splitext(r.path)[1].lower()]
        parts.append({"type": "text", "text": "Картинка из Read: %s" % r.rel})
        parts.append({"type": "image_url", "image_url": {"url": "data:%s;base64,%s" % (mime, data)}})
    return {"role": "user", "content": parts}


def tool_read(a):
    path = safe_path(a["file_path"])
    if os.path.splitext(path)[1].lower() in IMAGE_TYPES:
        return ImageResult(path, a["file_path"])
    with open(path, encoding="utf-8", errors="replace") as f:
        lines = f.read().split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    start = max(int(a.get("offset") or 1), 1)
    limit = min(int(a.get("limit") or READ_LIMIT), READ_LIMIT)
    chunk = lines[start - 1:start - 1 + limit]
    if not chunk:
        return "(пусто: в файле %d строк)" % len(lines)
    # режем по границам строк: не больше READ_CHARS символов, но хотя бы одна строка
    parts, used, last = [], 0, start - 1
    for n, ln in enumerate(chunk, start):
        row = "%6d\t%s" % (n, ln)
        cost = len(row) + (1 if parts else 0)
        if parts and used + cost > READ_CHARS:
            break
        if not parts and len(row) > READ_CHARS:
            # одна строка длиннее бюджета: отдаём её начало и говорим об этом
            parts.append(row[:READ_CHARS] + "\n… [строка %d обрезана: показано %d из %d символов]"
                         % (n, READ_CHARS, len(row)))
            last = n
            break
        parts.append(row)
        used += cost
        last = n
    out = "\n".join(parts)
    if last < len(lines):
        out += "\n… [показаны строки %d-%d из %d; продолжи Read с offset=%d]" % (
            start, last, len(lines), last + 1)
    return out


def tool_write(a):
    path = safe_path(a["file_path"])
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(a["content"])
    return "записано: %s (%d символов)" % (a["file_path"], len(a["content"]))


def tool_edit(a):
    path = safe_path(a["file_path"])
    with open(path, encoding="utf-8", newline="") as f:
        text = f.read()
    old, new = a["old_string"], a["new_string"]
    if old == new:
        return "ОШИБКА: old_string и new_string совпадают"
    count = text.count(old)
    if count == 0:
        return ("ОШИБКА: old_string не найден в файле. Перечитай нужные строки и "
                "возьми текст дословно, без номеров строк.")
    if count > 1 and not a.get("replace_all"):
        return ("ОШИБКА: old_string встречается %d раз. Расширь его контекстом до "
                "единственного вхождения или задай replace_all." % count)
    text = text.replace(old, new) if a.get("replace_all") else text.replace(old, new, 1)
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(text)
    return "заменено вхождений: %d" % (count if a.get("replace_all") else 1)


def tool_bash(a):
    timeout = min(int(a.get("timeout") or 120), 600)
    try:
        proc = subprocess.run(a["command"], shell=True, cwd=ROOT, capture_output=True,
                              timeout=timeout, encoding="utf-8", errors="replace")
    except subprocess.TimeoutExpired:
        return "ОШИБКА: команда не завершилась за %d с" % timeout
    out = (proc.stdout or "") + (proc.stderr or "")
    return clip("%s\n[код возврата %d]" % (out.rstrip(), proc.returncode))


SKIP_DIRS = {".git", "__pycache__", "node_modules"}


def tool_grep(a):
    rx = re.compile(a["pattern"])
    base = safe_path(a.get("path") or ".")
    mask = a.get("glob")
    files = [base] if os.path.isfile(base) else []
    if not files:
        for d, dirs, names in os.walk(base):
            dirs[:] = [x for x in dirs if x not in SKIP_DIRS]
            for n in sorted(names):
                if not mask or fnmatch.fnmatch(n, mask):
                    files.append(os.path.join(d, n))
    hits = []
    for path in sorted(files):
        try:
            with open(path, encoding="utf-8") as f:
                for n, line in enumerate(f, 1):
                    if rx.search(line):
                        hits.append("%s:%d:%s" % (os.path.relpath(path, ROOT), n,
                                                  line.rstrip("\n")[:300]))
                        if len(hits) >= 300:
                            return "\n".join(hits) + "\n… [обрезано на 300 совпадениях]"
        except (OSError, UnicodeDecodeError):
            continue
    return "\n".join(hits) or "(совпадений нет)"


def tool_glob(a):
    safe_path(os.path.dirname(a["pattern"]) or ".")
    found = sorted(globlib.glob(os.path.join(ROOT, a["pattern"]), recursive=True))
    found = [os.path.relpath(p, ROOT) for p in found if safe_path(p)]
    return "\n".join(found[:1000]) or "(ничего не найдено)"


TOOLS = {"Read": tool_read, "Write": tool_write, "Edit": tool_edit,
         "Bash": tool_bash, "Grep": tool_grep, "Glob": tool_glob}


def args_parse(raw_args):
    """True, если аргументы вызова — целый JSON-объект."""
    # Правило то же, что в run_tool: пусто — это {}, не объект — сломано.
    try:
        return isinstance(json.loads(raw_args or "{}"), dict)
    except ValueError:
        return False


def run_tool(name, raw_args, allowed):
    if name not in allowed:
        return "ОШИБКА: инструмент %s этому агенту недоступен" % name
    try:
        args = json.loads(raw_args or "{}")
        if not isinstance(args, dict):
            raise ValueError("аргументы должны быть объектом")
    except ValueError as exc:
        return "ОШИБКА: аргументы не разобрались как JSON (%s)" % exc
    try:
        return TOOLS[name](args)
    except KeyError as exc:
        return "ОШИБКА: не хватает аргумента %s" % exc
    except (OSError, ValueError, re.error) as exc:
        return "ОШИБКА: %s" % exc


# --------------------------------------------------------------------------
# API
# --------------------------------------------------------------------------

def retry_deadline():
    """Момент, после которого новый сон перед повтором начинать нельзя.

    LLM_AGENT_TIMEOUT ставит run_claude — это его таймаут на весь процесс.
    Нет переменной или в ней не конечное положительное число — None: срок
    неизвестен, chat() повторяет по-старому (LEGACY_RETRIES попыток).
    """
    try:
        limit = float(os.environ.get("LLM_AGENT_TIMEOUT") or "")
    except ValueError:
        return None
    if not 0 < limit < float("inf"):       # заодно отсекает nan
        return None
    # Короткому таймауту — запас в половину: иначе ни одного повтора.
    return STARTED + limit - min(RETRY_RESERVE, limit / 2)


def chat(p, key, body):
    """Один запрос /chat/completions с повторами на перегрузке и обрыве.

    Повторы идут, пока следующий сон успевает кончиться до retry_deadline(),
    но не больше RETRY_MAX попыток; без срока — прежние LEGACY_RETRIES попыток.
    Таймаут самого urlopen не урезаем: зависание стало бы конвертом «network»,
    которого драйвер ждёт бесконечно.
    """
    deadline = retry_deadline()
    url = p["base_url"].rstrip("/") + "/chat/completions"
    data = json.dumps(body).encode("utf-8")
    headers = {"Content-Type": "application/json", "User-Agent": "claude-translator-tool"}
    if key:
        headers["Authorization"] = "Bearer " + key
    last = ""
    for attempt in range(RETRY_MAX):
        try:
            req = urllib.request.Request(url, data=data, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
            if exc.code == 429:
                last = "rate limit (HTTP 429): %s" % detail
            elif exc.code in (408, 425) or exc.code >= 500:
                # 408/425 — временные, как и 5xx; формулировку ловят NETWORK_PATTERNS
                last = "service unavailable (HTTP %d): %s" % (exc.code, detail)
            else:
                # 400/401/403/404/409 повтором не лечатся: ключ, модель или запрос.
                # Литерал authentication_error ловят AUTH-шаблоны драйверов.
                auth = "authentication_error: HTTP %d от %s: %s" % (exc.code, url, detail)
                if exc.code in (401, 402):
                    raise AuthApiError(auth)
                if exc.code == 403:
                    low = detail.lower()
                    if "moderation" in low or "flagged" in low:
                        # 403 модерации (OpenRouter): ключ в порядке, отказ по тексту.
                        raise RefusalError("отказ модерации провайдера: HTTP 403: " + detail[:200])
                    raise AuthApiError(auth)
                raise FatalApiError("HTTP %d от %s: %s" % (exc.code, url, detail))
            wait = exc.headers.get("Retry-After") if exc.headers else None
            if wait and wait.replace(".", "", 1).isdigit():
                delay = min(float(wait), RETRY_AFTER_CAP)
            else:
                delay = min(5 * 2 ** attempt, RETRY_STEP_CAP)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            last = "network error: %s" % exc
            delay = min(5 * 2 ** attempt, RETRY_STEP_CAP)
        # Сон, который не успеет кончиться до убийства процесса, бесполезен:
        # лучше сразу отдать драйверу понятную ошибку.
        if deadline is None:
            if attempt >= LEGACY_RETRIES - 1:
                break
            delay = min(delay, LEGACY_SLEEP_CAP)
        elif attempt == RETRY_MAX - 1 or time.time() + delay > deadline:
            break
        time.sleep(delay)
    raise ApiError(last)


def run(prompt, agent, model, p, usage):
    key = llm.api_key(p)
    system, tool_names = load_agent(agent)
    messages = []
    if system or tool_names:
        messages.append({"role": "system", "content": (system + HARNESS).strip()})
    messages.append({"role": "user", "content": prompt})
    cost, turns, cut_turns = None, 0, 0

    while turns < MAX_TURNS:
        turns += 1
        body = {"model": model, "messages": messages}
        if tool_names:
            body["tools"] = tool_schema(tool_names)
        body.update(p.get("extra_body") or {})
        reply = chat(p, key, body)

        u = reply.get("usage") or {}
        cached = ((u.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
        usage["input_tokens"] += max((u.get("prompt_tokens") or 0) - cached, 0)
        usage["cache_read_input_tokens"] += cached
        usage["output_tokens"] += u.get("completion_tokens") or 0
        if isinstance(u.get("cost"), (int, float)):
            cost = (cost or 0) + u["cost"]

        choices = reply.get("choices") or []
        if not choices:
            raise ApiError("пустой ответ провайдера: %s" % json.dumps(reply)[:300])
        msg = choices[0].get("message") or {}
        calls = msg.get("tool_calls") or []
        fr = choices[0].get("finish_reason")
        # До проверки вызовов: вызовы, оборванные фильтром, не исполняем.
        # Текст модели в сообщение не берём — драйверы ищут в нём шаблоны.
        if fr in ("content_filter", "safety", "refusal"):
            raise RefusalError("модель отказалась отвечать (finish_reason=%s)" % fr)
        if not calls:
            if fr == "length":
                raise TruncatedError("ответ обрезан по длине: у модели не хватило лимита вывода "
                                     "(подними его через extra_body в .llm.json)")
            refusal = msg.get("refusal")
            if isinstance(refusal, str) and refusal.strip():
                raise RefusalError("модель отказалась отвечать (refusal)")
            return (msg.get("content") or "").strip(), cost, turns

        # Обрыв по длине посреди вызова инструмента. Первый пропускаем: целые
        # вызовы исполнятся, оборванный вернёт модели ошибку JSON, и у неё есть
        # шанс сменить подход. Второй подряд — лимита вывода не хватает, и цикл
        # без этой проверки крутился бы до MAX_TURNS на растущей истории.
        if fr == "length" and not all(
                args_parse((c.get("function") or {}).get("arguments")) for c in calls):
            cut_turns += 1
            if cut_turns >= MAX_CUT_TURNS:
                raise TruncatedError("ответ обрезан по длине %d раз подряд посреди вызова "
                                     "инструмента: у модели не хватает лимита вывода "
                                     "(подними max_tokens или max_completion_tokens через "
                                     "extra_body в .llm.json)" % cut_turns)
        else:
            cut_turns = 0

        # Сообщение ассистента возвращается провайдеру как есть: в нём могут
        # быть поля, без которых он не свяжет ответы инструментов с вызовами.
        keep = dict(msg)
        keep["role"] = "assistant"
        keep.setdefault("content", "")
        if keep["content"] is None:
            keep["content"] = ""
        messages.append(keep)
        images = []
        for call in calls:
            fn = call.get("function") or {}
            result = run_tool(fn.get("name", ""), fn.get("arguments"), tool_names)
            if isinstance(result, ImageResult):
                images.append(result)
            messages.append({"role": "tool", "tool_call_id": call.get("id", ""),
                             "content": str(result)})
        # Картинки (manga-reader) — после всех ответов инструментов: между
        # вызовом и его ответом провайдер чужих сообщений не допускает.
        if images:
            messages.append(image_message(images))
    raise MaxTurnsError("агент не закончил за %d шагов" % MAX_TURNS)


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="Агент для OpenAI-совместимых API")
    # Без значения — задание читается со stdin (autorun --inline).
    ap.add_argument("-p", "--print", dest="prompt", nargs="?", default=None)
    ap.add_argument("--agent")
    ap.add_argument("--model", required=True)
    ap.add_argument("--permission-mode", default="bypassPermissions")   # совместимость
    ap.add_argument("--output-format", default="json")
    args = ap.parse_args()

    if args.prompt is None:
        if hasattr(sys.stdin, "reconfigure"):
            sys.stdin.reconfigure(encoding="utf-8")
        args.prompt = sys.stdin.read()

    started = time.time()
    envelope = {"type": "result", "is_error": False, "num_turns": 0, "result": "",
                "usage": {}, "total_cost_usd": None, "model": args.model}
    # Счётчик живёт снаружи run(): при сбое посреди работы уже потраченные
    # токены остаются в конверте, и драйвер не примет сбой за обрыв сети.
    usage = {"input_tokens": 0, "output_tokens": 0,
             "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
    envelope["usage"] = usage
    try:
        p = llm.provider()
        if p["kind"] != "openai":
            raise FatalApiError("профиль «%s» работает через claude CLI, а не через "
                                "llm_agent.py" % p["name"])
        text, cost, turns = run(args.prompt, args.agent, args.model, p, usage)
        envelope.update(result=text, total_cost_usd=cost, num_turns=turns)
    except ApiError as exc:
        envelope.update(is_error=True, subtype=getattr(exc, "subtype", "error"),
                        result=str(exc), fatal=isinstance(exc, FatalApiError))
        if isinstance(exc, AuthApiError):
            envelope["auth"] = True
    envelope["duration_ms"] = int((time.time() - started) * 1000)

    if args.output_format == "json":
        print(json.dumps(envelope, ensure_ascii=False))
    else:
        print(envelope["result"])
    raise SystemExit(1 if envelope["is_error"] else 0)


if __name__ == "__main__":
    main()
