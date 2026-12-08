#!/usr/bin/env python3
"""Перевод манги: страницы → облачка → перевод → готовые страницы.

Манга идёт через тот же конвейер, что и новелла. Агент manga-reader
переписывает текст со страниц, и глава становится обычным файлом
`chapters/chapter_NNNN.txt`: заголовок и по абзацу на облачко. Дальше
работает всё, что уже есть: autorun.py и переводчик, глоссарий, приёмка,
аудит терминов. Перевод `ru/chapter_NNNN.txt` вписывается обратно в
страницы, абзац N+1 → облачко N.

    python manga.py import ПАПКА|АРХИВ.cbz ...   страницы → sources/manga/
    python manga.py ocr [--range LO HI]           агент читает облачки
    python autorun.py --until HI                  перевод (как у новеллы)
    python manga.py render [--range LO HI]        стереть и вписать → manga_ru/
    python manga.py pack [--range LO HI]          главы в .cbz
    python manga.py run --range LO HI             ocr → перевод → render подряд
    python manga.py status

Перед началом в BOOK.md: «Формат: манга» и язык оригинала. Направление
чтения берётся из строки «Направление чтения» (справа налево / слева
направо), по умолчанию у японского — справа налево, у остальных — слева
направо.

Нужны пакеты opencv-python-headless, pillow, numpy (requirements.txt).
С пакетом simple-lama-inpainting текст на рисунке стирается чище
(`--inpaint lama`; на видеокарте быстро, на процессоре — медленно).

Где что лежит:
    sources/manga/chapter_NNNN/001.png       страницы оригинала
    manga/chapter_NNNN/                      рабочее: листы для агента,
        sheets.json, read_NN.md/json,         задания и ответы агента,
        bubbles.json, context.md,             облачка, подсказки переводчику,
        review.html                           страница проверки
    manga/characters.json                    персонажи и их пол — на весь тайтл
    manga_ru/chapter_NNNN/001.png            готовые страницы
"""

import argparse
import html
import json
import os
import re
import shutil
import sys
import zipfile

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)

from lang import IS_MANGA, LANG, _book_field  # noqa: E402
from common import (  # noqa: E402
    chapter_path,
    load_glossary,
    load_json,
    read_text,
    ru_path,
    save_json,
    split_paragraphs,
    write_text,
)

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

SRC_DIR = os.path.join(ROOT, "sources", "manga")
WORK_DIR = os.path.join(ROOT, "manga")
OUT_DIR = os.path.join(ROOT, "manga_ru")
INDEX_FILE = os.path.join(WORK_DIR, "index.json")
CHARACTERS_FILE = os.path.join(WORK_DIR, "characters.json")

IMAGE_EXT = (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif")
BATCH = 6             # листов на один вызов агента: ~1,6 тыс. токенов картинки на лист
READ_TIMEOUT = 1800
KINDS = ("speech", "thought", "caption", "sign", "sfx", "other")
UNREADABLE_RE = re.compile(r"\s*\[\?\]\s*")   # пометка агента «здесь неразборчиво»
CHAPTER_HEAD = {"zh": "第%d章", "ja": "第%d話", "ko": "%d화"}


def cv():
    """manga_cv грузится по требованию: status и import без OpenCV тоже работают."""
    try:
        import manga_cv
    except ImportError as exc:
        raise SystemExit("Нет пакетов для картинок (%s). Поставь: "
                         "pip install opencv-python-headless pillow numpy" % exc)
    return manga_cv


def work(idx, *parts):
    return os.path.join(WORK_DIR, "chapter_%04d" % idx, *parts)


def src_pages(idx):
    d = os.path.join(SRC_DIR, "chapter_%04d" % idx)
    if not os.path.isdir(d):
        return []
    return sorted((f for f in os.listdir(d) if f.lower().endswith(IMAGE_EXT)), key=natural_key)


def natural_key(name):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", name)]


def reading_rtl():
    """Справа налево? Строка BOOK.md важнее языка: китайская манга бывает и такой."""
    field = _book_field("Направление чтения").lower()
    if "справа" in field or "rtl" in field:
        return True
    if "слева" in field or "ltr" in field:
        return False
    return LANG.code == "ja"


def known_chapters():
    return sorted(int(d[8:]) for d in os.listdir(SRC_DIR)
                  if re.fullmatch(r"chapter_\d{4}", d)) if os.path.isdir(SRC_DIR) else []


def select(args):
    have = known_chapters()
    if getattr(args, "only", None):
        return [i for i in args.only if i in have]
    if getattr(args, "range", None):
        lo, hi = args.range
        return [i for i in have if lo <= i <= hi]
    return have


# --------------------------------------------------------------------------
# import
# --------------------------------------------------------------------------

CH_NUM_RE = re.compile(r"(?:ch(?:apter)?|глава|гл|第|ep(?:isode)?)[ ._\-]*0*(\d+)", re.I)


def chapter_number(name):
    """Номер главы из имени папки или архива: «Vol.2 Ch.015» → 15, «第12話» → 12."""
    m = CH_NUM_RE.search(name)
    if m:
        return int(m.group(1))
    nums = re.findall(r"\d+", name)
    return int(nums[-1]) if nums else None


def _sources(paths):
    """[(имя, [(имя файла, байты-или-путь)])] — главы из папок и архивов."""
    out = []
    for path in paths:
        path = os.path.abspath(path)
        if os.path.isfile(path) and path.lower().endswith((".cbz", ".zip")):
            out.append((os.path.splitext(os.path.basename(path))[0], _zip_pages(path)))
            continue
        if not os.path.isdir(path):
            print("    [!] не папка и не .cbz/.zip: %s" % path)
            continue
        entries = sorted(os.listdir(path), key=natural_key)
        images = [e for e in entries if e.lower().endswith(IMAGE_EXT)]
        if images:
            out.append((os.path.basename(path), [(e, os.path.join(path, e)) for e in images]))
            continue
        # Папка тайтла: внутри главы — папками или архивами.
        for e in entries:
            full = os.path.join(path, e)
            if os.path.isdir(full):
                imgs = sorted((f for f in os.listdir(full) if f.lower().endswith(IMAGE_EXT)),
                              key=natural_key)
                if imgs:
                    out.append((e, [(f, os.path.join(full, f)) for f in imgs]))
            elif e.lower().endswith((".cbz", ".zip")):
                out.append((os.path.splitext(e)[0], _zip_pages(full)))
    return out


def _zip_pages(path):
    """Картинки из архива по порядку имён. Имена внутри архива в пути не
    используются: страница ложится под своим номером, а не под чужим путём."""
    with zipfile.ZipFile(path) as z:
        names = [n for n in z.namelist()
                 if n.lower().endswith(IMAGE_EXT) and not n.startswith("__MACOSX")
                 and not n.endswith("/")]
        names.sort(key=natural_key)
        return [(os.path.basename(n), z.read(n)) for n in names]


def cmd_import(args):
    chapters = _sources(args.paths)
    if not chapters:
        raise SystemExit("Страниц не найдено.")
    have = known_chapters()
    idx = args.start or (max(have) + 1 if have else 1)
    index = load_json(INDEX_FILE, {}) or {}
    for name, pages in chapters:
        while idx in have and not args.force:
            idx += 1
        dst = os.path.join(SRC_DIR, "chapter_%04d" % idx)
        if os.path.isdir(dst):
            shutil.rmtree(dst)
        os.makedirs(dst)
        for k, (fname, data) in enumerate(pages, 1):
            ext = os.path.splitext(fname)[1].lower()
            out = os.path.join(dst, "%03d%s" % (k, ext))
            if isinstance(data, bytes):
                with open(out, "wb") as f:
                    f.write(data)
            else:
                shutil.copyfile(data, out)
        num = chapter_number(name)
        index[str(idx)] = {"name": name, "number": num if num is not None else idx,
                           "pages": len(pages)}
        print("    гл.%04d ← %s (%d стр.)" % (idx, name, len(pages)))
        have.append(idx)
        idx += 1
    os.makedirs(WORK_DIR, exist_ok=True)
    save_json(INDEX_FILE, index)
    if not IS_MANGA:
        print("[!] В BOOK.md формат не «манга»: впиши строку «- Формат: манга», "
              "иначе перевод склеит облачка как абзацы прозы.")


# --------------------------------------------------------------------------
# ocr
# --------------------------------------------------------------------------

class Strip(object):
    """Страницы вебтуна как одна лента: источник нарезал её по высоте, не
    глядя на облачка, и реплика рвётся между файлами. Лента собирается по
    кускам — вся глава в памяти не держится (118 страниц 720×1100 — это
    почти 300 МБ), — а результат раскладывается обратно по тем же файлам.
    """

    def __init__(self, m, folder, pages):
        self.m, self.folder, self.pages = m, folder, pages
        self.heights, self.offsets, y = [], [], 0
        from PIL import Image
        for p in pages:
            with Image.open(os.path.join(folder, p)) as im:
                w, h = im.size
            self.offsets.append(y)
            self.heights.append(h)
            y += h
        self.h, self.w = y, w
        self.cache, self.dirty = {}, set()

    def _page(self, k):
        if k not in self.cache:
            self.cache[k] = self.m.load_rgb(os.path.join(self.folder, self.pages[k]))
        return self.cache[k]

    def _span(self, y0, y1):
        for k, (off, h) in enumerate(zip(self.offsets, self.heights)):
            a, b = max(y0, off), min(y1, off + h)
            if a < b:
                yield k, a - off, b - off, a - y0

    def get(self, y0, y1):
        import numpy as np
        return np.concatenate([self._page(k)[a:b] for k, a, b, _ in self._span(y0, y1)], axis=0)

    def put(self, y0, arr):
        for k, a, b, at in self._span(y0, y0 + arr.shape[0]):
            self._page(k)[a:b] = arr[at:at + b - a]
            self.dirty.add(k)

    def page_at(self, y):
        for k, (off, h) in enumerate(zip(self.offsets, self.heights)):
            if off <= y < off + h:
                return self.pages[k]
        return self.pages[-1]

    def flush(self, below, save):
        """Отдать save(k, rgb) страницы, целиком лежащие выше y=below, и забыть их."""
        for k in sorted(self.cache):
            if self.offsets[k] + self.heights[k] <= below:
                save(k, self.cache.pop(k))


def is_strip(idx):
    """Глава — лента вебтуна? Строка BOOK.md «Лента (вебтун)» важнее; без неё —
    по страницам: все одной ширины и больше четверти стыков режут рисунок
    (у манги стык страниц — белое поле)."""
    field = _book_field("Лента").lower()
    if field.startswith(("да", "yes")):
        return True
    if field.startswith(("нет", "no")):
        return False
    pages = src_pages(idx)
    if len(pages) < 3:
        return False
    m = cv()
    folder = os.path.join(SRC_DIR, "chapter_%04d" % idx)
    widths, cuts, prev = set(), 0, None
    for p in pages:
        g = m.cv2.cvtColor(m.load_rgb(os.path.join(folder, p)), m.cv2.COLOR_RGB2GRAY)
        widths.add(g.shape[1])
        if len(widths) > 1:
            return False
        if prev is not None and max(float(prev.std()), float(g[0].std())) > 12:
            cuts += 1
        prev = g[-1]
    return cuts > (len(pages) - 1) * 0.25


def build_sheets(idx):
    """Листы главы, кандидаты и картинки для агента. Кэш — sheets.json."""
    m = cv()
    path = work(idx, "sheets.json")
    cached = load_json(path, None)
    if cached:
        return cached
    os.makedirs(work(idx, "sheets"), exist_ok=True)
    if is_strip(idx):
        return _build_strip_sheets(idx, m, path)
    out, n = [], 0
    for page in src_pages(idx):
        rgb = m.load_rgb(os.path.join(SRC_DIR, "chapter_%04d" % idx, page))
        gray = m.cv2.cvtColor(rgb, m.cv2.COLOR_RGB2GRAY)
        h, w = gray.shape
        for y0, y1 in m.sheets(h, w, gray):
            n += 1
            sid = "s%03d" % n
            sub = rgb[y0:y1]
            cands = m.detect(sub)
            img = work(idx, "sheets", sid + ".png")
            scale = m.overlay(sub, cands, img)
            out.append({"sheet": sid, "page": page, "y0": int(y0), "y1": int(y1), "w": int(w),
                        "image": os.path.relpath(img, ROOT).replace(os.sep, "/"),
                        "scale": scale, "cands": cands})
    save_json(path, out)
    return out


def _build_strip_sheets(idx, m, path):
    """Листы ленты: y0/y1 — в координатах ленты, page — страница, где лист начинается."""
    import numpy as np
    strip = Strip(m, os.path.join(SRC_DIR, "chapter_%04d" % idx), src_pages(idx))
    prof = []
    for k in range(len(strip.pages)):
        prof.append(m.row_profile(m.cv2.cvtColor(strip._page(k), m.cv2.COLOR_RGB2GRAY)))
        strip.cache.pop(k)
    cuts = m.cut_rows(np.concatenate(prof), strip.h, strip.w)
    out = []
    for n, (y0, y1) in enumerate(cuts, 1):
        sid = "s%03d" % n
        sub = strip.get(y0, y1)
        cands = m.detect(sub)
        img = work(idx, "sheets", sid + ".png")
        scale = m.overlay(sub, cands, img)
        out.append({"sheet": sid, "page": strip.page_at(y0), "strip": True,
                    "y0": int(y0), "y1": int(y1), "w": int(strip.w),
                    "image": rel(img), "scale": scale, "cands": cands})
        strip.flush(y1, lambda k, rgb: None)
    save_json(path, out)
    return out


def characters():
    return load_json(CHARACTERS_FILE, []) or []


def known_names_block():
    chars = characters()
    curated, _auto, _pr = load_glossary()
    people = [t for t in curated if (t.get("gender") or "").strip()][:80]
    lines = []
    if chars:
        lines.append("Известные персонажи (имя — пол — примета):")
        lines += ["- %s — %s — %s" % (c.get("name", ""), c.get("gender", "?"), c.get("note", ""))
                  for c in chars]
    if people:
        lines.append("")
        lines.append("Имена из глоссария (оригинал = русский, род):")
        lines += ["- %s = %s (%s)" % (t["cn"], t["ru"], t.get("gender", "")) for t in people]
    return "\n".join(lines) if lines else "Известных персонажей пока нет."


def write_read_task(idx, num, batch):
    direction = ("справа налево (японская манга): панели — с правой верхней, облачка в панели — справа налево"
                 if reading_rtl() else "слева направо, сверху вниз")
    parts = ["# Задание: прочитать листы главы %04d, часть %02d" % (idx, num), "",
             "Записать результат в: `%s`" % rel(work(idx, "read_%02d.json" % num)), "",
             "Язык оригинала: %s. Направление чтения: %s." % (LANG.name, direction), "",
             "## Персонажи", "", known_names_block(), "", "## Листы", ""]
    for s in batch:
        strong = [c for c in s["cands"] if c["strong"]]
        weak = [c for c in s["cands"] if not c["strong"]]
        parts.append("### %s — `%s`" % (s["sheet"], s["image"]))
        parts.append("")
        parts.append("Красные (сильные, каждую взять или объяснить в skip): %s"
                     % (", ".join(str(c["id"]) for c in strong) or "нет"))
        parts.append("Оранжевые (подсказки): %s" % (", ".join(str(c["id"]) for c in weak) or "нет"))
        parts.append("")
    path = work(idx, "read_%02d.md" % num)
    write_text(path, "\n".join(parts) + "\n")
    return path


def rel(path):
    return os.path.relpath(path, ROOT).replace(os.sep, "/")


def check_read(result_path, batch):
    """Проблемы ответа агента — список строк, пустой — принят."""
    try:
        data = json.loads(read_text(result_path))
    except (OSError, ValueError) as exc:
        return ["файл результата не читается как JSON: %s" % exc], None
    problems = []
    by_id = {s.get("sheet"): s for s in data.get("sheets") or [] if isinstance(s, dict)}
    for s in batch:
        got = by_id.get(s["sheet"])
        if got is None:
            problems.append("нет листа %s" % s["sheet"])
            continue
        ids = {c["id"] for c in s["cands"]}
        used = set()
        for k, it in enumerate(got.get("items") or [], 1):
            where = "%s, элемент %d" % (s["sheet"], k)
            if not (it.get("src") or "").strip():
                problems.append("%s: пустой src" % where)
            if it.get("kind") not in KINDS:
                problems.append("%s: kind «%s» не из списка" % (where, it.get("kind")))
            cand, box = it.get("cand"), it.get("box")
            if cand:
                bad = [c for c in cand if c not in ids]
                if bad:
                    problems.append("%s: нет рамок %s на листе" % (where, bad))
                used.update(cand)
            elif box:
                if not (isinstance(box, list) and len(box) == 4
                        and all(isinstance(v, (int, float)) and 0 <= v <= 100 for v in box)
                        and box[0] < box[2] and box[1] < box[3]):
                    problems.append("%s: box должен быть [x0, y0, x1, y1] в процентах, x0<x1, y0<y1"
                                    % where)
            else:
                problems.append("%s: нет ни cand, ни box" % where)
        skipped = {sk.get("cand") for sk in got.get("skip") or [] if isinstance(sk, dict)}
        lost = sorted(c["id"] for c in s["cands"] if c["strong"]
                      and c["id"] not in used and c["id"] not in skipped)
        if lost:
            problems.append("%s: красные рамки %s не взяты и не объяснены в skip" % (s["sheet"], lost))
    return problems, data


def run_reader(idx, num, batch, model, effort):
    import autorun     # тяжёлый модуль с ожиданием лимитов и сети — только когда нужен
    task = write_read_task(idx, num, batch)
    result = work(idx, "read_%02d.json" % num)
    if os.path.exists(result):
        os.remove(result)
    prompt = "Файл задания: %s" % rel(task)
    problems = []
    for attempt in (1, 2):
        ok, report = autorun.run_claude(prompt, "manga-reader", timeout=READ_TIMEOUT,
                                        tag="гл.%04d ч.%02d" % (idx, num), model=model,
                                        effort=effort)
        if not ok:
            return None, "агент не отработал: %s" % report
        problems, data = check_read(result, batch)
        if not problems:
            return data, report
        print("      ответ не принят (%d): %s" % (attempt, "; ".join(problems[:4])))
        prompt = ("Файл задания: %s\n\nТвой прошлый ответ в %s не принят. Исправь в нём, "
                  "ничего больше не меняя: %s" % (rel(task), rel(result), "; ".join(problems[:12])))
    return None, "; ".join(problems[:4])


def merge_reads(idx, sheets, reads):
    """Ответы агента → облачки в пикселях страницы, нумерация по порядку чтения."""
    m = cv()
    by_sheet = {}
    for data in reads:
        for s in data.get("sheets") or []:
            by_sheet[s.get("sheet")] = s
    bubbles = []
    strip = None
    if any(s.get("strip") for s in sheets):
        strip = Strip(m, os.path.join(SRC_DIR, "chapter_%04d" % idx), src_pages(idx))
    for s in sheets:
        got = by_sheet.get(s["sheet"]) or {}
        cands = {c["id"]: c["box"] for c in s["cands"]}
        h = s["y1"] - s["y0"]
        for it in got.get("items") or []:
            # Целиком неразборчивое («[?]», «[?]!») — переводить и вписывать
            # нечего: на странице остаётся оригинал.
            if not UNREADABLE_RE.sub("", it.get("src") or "").strip(" .,!?…~-—"):
                continue
            if it.get("cand"):
                box = m.merge_boxes([cands[c] for c in it["cand"]])
            else:
                x0, y0, x1, y1 = it["box"]
                box = [x0 * s["w"] / 100.0, y0 * h / 100.0, x1 * s["w"] / 100.0, y1 * h / 100.0]
            box = [int(round(box[0])), int(round(box[1])) + s["y0"],
                   int(round(box[2])), int(round(box[3])) + s["y0"]]
            src = " ".join((it.get("src") or "").split())
            page = strip.page_at((box[1] + box[3]) // 2) if strip else s["page"]
            bubbles.append({"n": len(bubbles) + 1, "page": page, "sheet": s["sheet"],
                            "box": box, "kind": it.get("kind") or "speech",
                            "speaker": (it.get("speaker") or "").strip(),
                            "ruby": (it.get("ruby") or "").strip(),
                            "loud": bool(it.get("loud")), "src": src})
    return bubbles


def add_characters(reads):
    chars = characters()
    names = {c.get("name", "").lower() for c in chars}
    for data in reads:
        for c in data.get("characters") or []:
            name = (c.get("name") or "").strip()
            if name and name.lower() not in names:
                chars.append({"name": name, "gender": c.get("gender", "?"), "note": c.get("note", "")})
                names.add(name.lower())
    os.makedirs(WORK_DIR, exist_ok=True)
    save_json(CHARACTERS_FILE, chars)


def title_line(idx):
    info = (load_json(INDEX_FILE, {}) or {}).get(str(idx)) or {}
    num = info.get("number", idx)
    return (CHAPTER_HEAD.get(LANG.code) or "Chapter %d") % num


KIND_RU = {"speech": "реплика", "thought": "мысль", "caption": "подпись", "sign": "надпись",
           "sfx": "звук", "other": "другое"}


def write_chapter(idx, bubbles):
    """chapters/chapter_NNNN.txt и подсказки переводчику manga/…/context.md."""
    paras = [title_line(idx)] + [b["src"] for b in bubbles]
    write_text(chapter_path(idx), "\n\n".join(paras) + "\n")
    rows = ["## Манга", "",
            "Каждый абзац после заголовка — одно облачко или надпись со страницы, в порядке "
            "чтения. Правила — в разделе «Манга» твоего промпта.", "",
            "| абзац | вид | кто говорит | чтение имени |", "|---|---|---|---|"]
    for b in bubbles:
        kind = KIND_RU.get(b["kind"], b["kind"]) + (", крик" if b.get("loud") else "")
        rows.append("| [%d] | %s | %s | %s |" % (b["n"] + 1, kind, b["speaker"] or "—", b["ruby"] or ""))
    chars = characters()
    if chars:
        rows += ["", "Персонажи тайтла: " + "; ".join(
            "%s (%s)" % (c.get("name", ""), c.get("gender", "?")) for c in chars)]
    write_text(work(idx, "context.md"), "\n".join(rows) + "\n")


def cmd_ocr(args):
    todo = select(args)
    if not todo:
        raise SystemExit("Нет глав: сначала python manga.py import …")
    for idx in todo:
        done = work(idx, "bubbles.json")
        if os.path.exists(done) and not args.redo:
            continue
        sheets = build_sheets(idx)
        print("гл.%04d: %d стр., %d листов, кандидатов %d"
              % (idx, len(src_pages(idx)), len(sheets), sum(len(s["cands"]) for s in sheets)))
        reads, failed = [], None
        for num, k in enumerate(range(0, len(sheets), args.batch), 1):
            batch = sheets[k:k + args.batch]
            data, report = run_reader(idx, num, batch, args.model, args.effort)
            if data is None:
                failed = report
                break
            print("    ч.%02d: %s" % (num, (report or "").strip()[:160]))
            reads.append(data)
            # Персонажи части сразу видны следующей части той же главы.
            add_characters([data])
        if failed:
            print("    [!] гл.%04d не прочитана: %s" % (idx, failed))
            continue
        bubbles = merge_reads(idx, sheets, reads)
        save_json(done, {"chapter": idx, "sheets": sheets, "bubbles": bubbles})
        if bubbles:
            write_chapter(idx, bubbles)
            print("    облачков: %d → %s" % (len(bubbles), rel(chapter_path(idx))))
        else:
            print("    текста нет — страницы уйдут в manga_ru/ как есть")


# --------------------------------------------------------------------------
# render
# --------------------------------------------------------------------------

def translated_lines(idx, n_bubbles):
    """Перевод облачков по номерам или (None, причина)."""
    path = ru_path(idx)
    if not os.path.exists(path):
        return None, "нет перевода"
    paras = split_paragraphs(read_text(path))
    if paras and re.match(r"^\[\d+\]", paras[-1]):
        return None, "перевод не финализирован (остались маркеры [N])"
    if len(paras) != n_bubbles + 1:
        return None, "абзацев перевода %d, а облачков %d + заголовок" % (len(paras), n_bubbles)
    return paras, None


def cmd_render(args):
    m = cv()
    ts = m.Typesetter(inpaint=args.inpaint, sfx=args.sfx)
    for idx in select(args):
        data = load_json(work(idx, "bubbles.json"), None)
        if data is None:
            continue
        bubbles = data["bubbles"]
        if bubbles:
            paras, why = translated_lines(idx, len(bubbles))
            if paras is None:
                print("гл.%04d: пропуск — %s" % (idx, why))
                continue
            for b in bubbles:
                b["ru"] = paras[b["n"]]
            title = paras[0]
        else:
            title = ""
        out_dir = os.path.join(OUT_DIR, "chapter_%04d" % idx)
        os.makedirs(out_dir, exist_ok=True)
        # «[?]» агента на страницу не попадает: от «БУ[?]» остаётся «БУ»,
        # а пустое — не вписывается вовсе.
        items_all = []
        for b in bubbles:
            it = dict(b)
            it["ru"] = re.sub(r"\s{2,}", " ", UNREADABLE_RE.sub(" ", b.get("ru") or "")).strip()
            if not it["ru"].strip(" .,!?…~-—"):
                it["ru"] = ""
            items_all.append(it)
        if any(s.get("strip") for s in data.get("sheets") or []):
            notes = _render_strip(idx, m, ts, data["sheets"], items_all, out_dir)
        else:
            notes = _render_pages(idx, m, ts, items_all, out_dir)
        save_json(work(idx, "bubbles.json"), data)
        save_json(work(idx, "render_notes.json"), notes)
        write_review(idx, title, items_all, notes)
        print("гл.%04d: %d стр. → %s, замечаний %d, проверка: %s"
              % (idx, len(os.listdir(out_dir)), rel(out_dir), len(notes), rel(work(idx, "review.html"))))


STRIP_CHUNK = 12000   # высота куска готовой ленты: webp не берёт выше 16383 точек


def _render_strip(idx, m, ts, sheets, bubbles, out_dir):
    """Лента: каждый лист вписывается целиком (разрез — по пустой полосе, облачко
    не делится). Готовая лента пишется кусками до STRIP_CHUNK точек, разрезы —
    только по границам листов: в читалке в режиме вебтуна это сплошная лента.
    Страницы источника (нарезанные по высоте как попало) не восстанавливаются."""
    import numpy as np
    folder = os.path.join(SRC_DIR, "chapter_%04d" % idx)
    strip = Strip(m, folder, src_pages(idx))
    ext = os.path.splitext(strip.pages[0])[1].lower() or ".png"
    for f in os.listdir(out_dir):
        os.remove(os.path.join(out_dir, f))
    notes, chunk, num = [], [], 0
    by_n = {b["n"]: b for b in bubbles}

    def write():
        nonlocal chunk, num
        if chunk:
            num += 1
            m.save_rgb(np.concatenate(chunk, axis=0), os.path.join(out_dir, "%03d%s" % (num, ext)))
            chunk = []

    for s in sheets:
        y0, y1 = s["y0"], s["y1"]
        part = strip.get(y0, y1)
        items = [dict(b, box=[b["box"][0], b["box"][1] - y0, b["box"][2], b["box"][3] - y0])
                 for b in bubbles if b["sheet"] == s["sheet"]]
        if items:
            part, sheet_notes = ts.page(part, items)
            notes += sheet_notes
        if chunk and sum(c.shape[0] for c in chunk) + part.shape[0] > STRIP_CHUNK:
            write()
        chunk.append(part)
        for nt in notes:
            nt.setdefault("page", "%03d%s" % (num + 1, ext))
        for it in items:
            by_n[it["n"]]["out"] = "%03d%s" % (num + 1, ext)
        strip.flush(y1, lambda k, rgb: None)
    write()
    return notes


def _render_pages(idx, m, ts, bubbles, out_dir):
    """Обычная манга: страница за страницей."""
    notes = []
    for page in src_pages(idx):
        src = os.path.join(SRC_DIR, "chapter_%04d" % idx, page)
        dst = os.path.join(out_dir, page)
        items = [b for b in bubbles if b["page"] == page]
        if not items:
            shutil.copyfile(src, dst)
            continue
        out, page_notes = ts.page(m.load_rgb(src), items)
        m.save_rgb(out, dst, like=src)
        for nt in page_notes:
            nt["page"] = page
        notes += page_notes
    return notes


def write_review(idx, title, bubbles, notes):
    """Страница проверки: оригинал и результат рядом, под ними облачка и замечания."""
    by_n = {}
    for nt in notes:
        by_n.setdefault(nt["n"], []).append(nt["what"])
    up = "../../"
    out = ["<!doctype html><meta charset=utf-8><title>Гл. %04d — проверка</title>" % idx,
           "<style>body{font:15px sans-serif;margin:16px;background:#f4f4f4}"
           ".pg{background:#fff;margin:0 0 28px;padding:12px;border-radius:8px}"
           ".two{display:flex;gap:8px}.two img{width:50%;height:auto;border:1px solid #ccc}"
           "table{border-collapse:collapse;width:100%;margin-top:8px}"
           "td{border-top:1px solid #ddd;padding:4px 6px;vertical-align:top}"
           ".warn{background:#fff3cd}.n{color:#888;width:3em}</style>",
           "<h1>Глава %04d. %s</h1>" % (idx, html.escape(title)),
           "<p>Облачков: %d, замечаний: %d. Жёлтым — что стоит проверить глазами.</p>"
           % (len(bubbles), len(notes))]
    strip = any(b.get("out") for b in bubbles)
    pages = (sorted(os.listdir(os.path.join(OUT_DIR, "chapter_%04d" % idx)), key=natural_key)
             if strip else src_pages(idx))
    for page in pages:
        if strip:
            # Лента: куски результата не совпадают со страницами источника —
            # только результат, оригинал облачка — в таблице.
            items = [b for b in bubbles if b.get("out") == page]
            out.append("<div class=pg><h3>Кусок ленты %s</h3>" % html.escape(page))
            out.append("<img loading=lazy style='max-width:720px;width:100%%' "
                       "src='%smanga_ru/chapter_%04d/%s'>" % (up, idx, page))
        else:
            items = [b for b in bubbles if b["page"] == page]
            out.append("<div class=pg><h3>Стр. %s</h3><div class=two>" % html.escape(page))
            out.append("<img loading=lazy src='%ssources/manga/chapter_%04d/%s'>" % (up, idx, page))
            out.append("<img loading=lazy src='%smanga_ru/chapter_%04d/%s'></div>" % (up, idx, page))
        if items:
            out.append("<table>")
            for b in items:
                warn = by_n.get(b["n"])
                out.append("<tr class='%s'><td class=n>%d</td><td>%s</td><td>%s</td><td>%s</td>"
                           "<td>%s</td></tr>" % (
                               "warn" if warn else "", b["n"], KIND_RU.get(b["kind"], b["kind"]),
                               html.escape(b["src"]), html.escape(b.get("ru", "")),
                               html.escape("; ".join(warn or []))))
            out.append("</table>")
        out.append("</div>")
    write_text(work(idx, "review.html"), "\n".join(out) + "\n")


# --------------------------------------------------------------------------
# pack, status, run
# --------------------------------------------------------------------------

def cmd_pack(args):
    for idx in select(args):
        d = os.path.join(OUT_DIR, "chapter_%04d" % idx)
        if not os.path.isdir(d):
            continue
        pages = sorted((f for f in os.listdir(d) if f.lower().endswith(IMAGE_EXT)), key=natural_key)
        path = d + ".cbz"
        with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as z:
            for p in pages:
                z.write(os.path.join(d, p), p)
        print("гл.%04d → %s (%d стр.)" % (idx, rel(path), len(pages)))


def cmd_status(args):
    print("Формат тайтла: %s%s; язык: %s; чтение: %s" % (
        "манга" if IS_MANGA else "НЕ манга",
        "" if IS_MANGA else " (впиши «- Формат: манга» в BOOK.md)",
        LANG.name, "справа налево" if reading_rtl() else "слева направо"))
    print("%-6s %6s %8s %10s %10s %10s" % ("глава", "стр.", "облачков", "перевод", "страницы", "замечаний"))
    for idx in select(args):
        data = load_json(work(idx, "bubbles.json"), None)
        nb = len(data["bubbles"]) if data else None
        ru = "есть" if os.path.exists(ru_path(idx)) else "—"
        out = os.path.join(OUT_DIR, "chapter_%04d" % idx)
        done = len(os.listdir(out)) if os.path.isdir(out) else 0
        notes = load_json(work(idx, "render_notes.json"), None)
        print("%04d   %6d %8s %10s %10s %10s" % (
            idx, len(src_pages(idx)), "—" if nb is None else nb, ru,
            done or "—", "—" if notes is None else len(notes)))


def cmd_run(args):
    import subprocess
    cmd_ocr(args)
    todo = select(args)
    if not todo:
        return
    hi = max(todo)
    cmd = [sys.executable, os.path.join(ROOT, "autorun.py"), "--until", str(hi),
           "--count", "100000", "--model", args.translate_model]
    if args.effort:
        cmd += ["--effort", args.effort]
    print("Перевод: %s" % " ".join(cmd[1:]))
    subprocess.run(cmd, cwd=ROOT)
    cmd_render(args)


def main():
    ap = argparse.ArgumentParser(description="Перевод манги: страницы → облачка → перевод → страницы")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def chapters_args(p):
        p.add_argument("--range", type=int, nargs=2, metavar=("LO", "HI"))
        p.add_argument("--only", type=int, nargs="+", metavar="N")

    p = sub.add_parser("import", help="страницы из папок и .cbz/.zip → sources/manga/")
    p.add_argument("paths", nargs="+")
    p.add_argument("--start", type=int, help="номер первой главы (по умолчанию — следующий свободный)")
    p.add_argument("--force", action="store_true", help="перезаписать главы с теми же номерами")

    def ocr_args(p):
        p.add_argument("--model", default="opus", help="модель manga-reader (по умолчанию opus)")
        p.add_argument("--effort", choices=("low", "medium", "high", "xhigh", "max"))
        p.add_argument("--batch", type=int, default=BATCH, help="листов на вызов агента (6)")
        p.add_argument("--redo", action="store_true", help="перечитать уже прочитанные главы")

    def render_args(p):
        p.add_argument("--inpaint", choices=("auto", "lama", "opencv"), default="auto",
                       help="чем восстанавливать рисунок под текстом (auto: LaMa, если стоит)")
        p.add_argument("--sfx", choices=("note", "clean", "keep"), default="note",
                       help="звуки: note — оставить и подписать перевод рядом (по умолчанию), "
                            "clean — стереть и вписать, keep — не трогать")

    p = sub.add_parser("ocr", help="агент читает облачка → chapters/chapter_NNNN.txt")
    chapters_args(p)
    ocr_args(p)
    p = sub.add_parser("render", help="вписать перевод → manga_ru/")
    chapters_args(p)
    render_args(p)
    p = sub.add_parser("pack", help="главы manga_ru/ → .cbz")
    chapters_args(p)
    p = sub.add_parser("status", help="что готово")
    chapters_args(p)
    p = sub.add_parser("run", help="ocr → перевод (autorun.py) → render")
    chapters_args(p)
    ocr_args(p)
    render_args(p)
    p.add_argument("--translate-model", default="claude-opus-5-5")

    args = ap.parse_args()
    {"import": cmd_import, "ocr": cmd_ocr, "render": cmd_render, "pack": cmd_pack,
     "status": cmd_status, "run": cmd_run}[args.cmd](args)


if __name__ == "__main__":
    main()
