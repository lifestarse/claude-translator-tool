#!/usr/bin/env python3
"""Картинка манги: поиск облачков, стирание текста, вписывание перевода.

Модуль без агентов и без сети — только OpenCV, Pillow и numpy. Всё, что
требует понимания страницы (что здесь текст, что он значит, кто говорит),
делает агент manga-reader; здесь — пиксели:

- `sheets()`       длинную ленту вебтуна режет на листы по пустым полосам;
- `detect()`       кандидаты в текст: белые облачка с буквами внутри
                   (надёжно) и сгустки штрихов на рисунке (подсказка);
- `overlay()`      лист с пронумерованными кандидатами и сеткой процентов —
                   его смотрит агент;
- `Typesetter`     стирает оригинал в облачке и вписывает перевод.

Стирание: в белом облачке буквы — это «дыры» в белой области, их заливает
цвет фона облачка, контур не трогается. Текст поверх рисунка закрашивается
ровным фоном, если фон ровный, иначе восстанавливается инпейнтингом:
OpenCV (Telea) по умолчанию или LaMa, если стоит пакет simple-lama-inpainting
(см. `inpainter()`), — на видеокарте это заметно чище.

Вписывание: размер шрифта подбирается двоичным поиском под форму облачка:
ширина каждой строки — то, что облачко даёт на её высоте, так что текст
ложится «ромбом» в овал, как у живого тайпера. Длинное слово переносится
по слогам.
"""

import os
import re

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

ROOT = os.path.dirname(os.path.abspath(__file__))
FONT_DIR = os.path.join(ROOT, "fonts", "manga")
FONT_REGULAR = os.path.join(FONT_DIR, "Pangolin-Regular.ttf")
FONT_LOUD = os.path.join(FONT_DIR, "RubikMonoOne-Regular.ttf")
FONT_SANS = os.path.join(FONT_DIR, "PTSans-Bold.ttf")    # надписи, подписи, экраны
FONT_FALLBACK = "DejaVuSans.ttf"     # есть почти везде; Pillow найдёт сам

IMAGE_EXT = (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif")

# Лента вебтуна режется на листы не выше SHEET_RATIO ширин: агент видит
# картинку ужатой до ~1568 точек по длинной стороне, на длинной ленте буквы
# превратились бы в пыль.
SHEET_RATIO = 1.6
SPLIT_FROM = 2.2           # страница выше 2.2 ширин — это лента, а не страница

# Кегль перевода к высоте строки оригинала: у кириллицы строчные ниже
# знака хангыля или иероглифа, и тем же кеглем перевод выглядит мельче.
STYLE_SIZE = 1.2
BRIGHT = 205               # порог «белого» фона облачка (из 255)
KINDS = ("speech", "thought", "caption", "sign", "sfx", "other")


# --------------------------------------------------------------------------
# Загрузка и листы
# --------------------------------------------------------------------------

def load_rgb(path):
    """Картинка как RGB-массив. Прозрачность ложится на белое."""
    img = Image.open(path)
    if img.mode in ("RGBA", "LA", "P"):
        img = img.convert("RGBA")
        bg = Image.new("RGBA", img.size, (255, 255, 255, 255))
        img = Image.alpha_composite(bg, img)
    return np.array(img.convert("RGB"))


def save_rgb(arr, path, like=None):
    """Сохранить в формате оригинала: jpg остаётся jpg (качество 95), прочее — png."""
    ext = os.path.splitext(like or path)[1].lower()
    img = Image.fromarray(arr)
    if ext in (".jpg", ".jpeg"):
        img.save(path, quality=95, subsampling=0)
    elif ext == ".webp":
        img.save(path, quality=95, method=6)
    else:
        img.save(path)


def sheets(h, w, gray=None):
    """[(y0, y1)] — листы страницы. Обычная страница — один лист.

    Ленту режем у целевой высоты по самой «пустой» строке поблизости: между
    панелями вебтуна идут ровные полосы фона, и разрез по ним не рвёт облачко.
    """
    if h <= w * SPLIT_FROM or gray is None:
        return [(0, h)]
    return cut_rows(gray.std(axis=1), h, w)


def row_profile(gray):
    """Разброс яркости по строкам — по нему ищутся пустые полосы между панелями."""
    return gray.std(axis=1)


def cut_rows(row_std, h, w):
    """[(y0, y1)] — разрезы ленты высотой h по профилю строк row_std."""
    target = int(w * SHEET_RATIO)
    out, y0 = [], 0
    while h - y0 > target * 1.25:
        # Самая ровная строка; среди одинаково ровных — ближе к цели. Нет
        # ровной рядом с целью — ищем шире: лист выйдет короче или длиннее,
        # зато разрез не пройдёт через облачко.
        for a, b in ((0.6, 1.15), (0.35, 1.6)):
            lo, hi = y0 + int(target * a), min(y0 + int(target * b), h - 1)
            window = row_std[lo:hi]
            best = int(np.argmin(window + np.abs(np.arange(lo, hi) - (y0 + target)) * 1e-3))
            if window[best] < 6:
                break
        cut = lo + best
        out.append((y0, cut))
        y0 = cut
    out.append((y0, h))
    return out


# --------------------------------------------------------------------------
# Кандидаты в текст
# --------------------------------------------------------------------------

class Region(object):
    """Белое облачко: внешний контур белой области и «дыры» в ней — буквы."""

    def __init__(self, contour, holes, shape):
        self.contour = contour
        self.holes = holes
        self.shape = shape
        x, y, w, h = cv2.boundingRect(contour)
        self.box = (x, y, x + w, y + h)

    def filled(self):
        m = np.zeros(self.shape, np.uint8)
        cv2.drawContours(m, [self.contour], -1, 255, -1)
        return m

    def hole_mask(self):
        m = np.zeros(self.shape, np.uint8)
        if self.holes:
            cv2.drawContours(m, self.holes, -1, 255, -1)
        return m

    def text_box(self):
        if not self.holes:
            return self.box
        pts = np.vstack([h.reshape(-1, 2) for h in self.holes])
        x, y, w, h = cv2.boundingRect(pts)
        return (x, y, x + w, y + h)

    def glyph_height(self):
        """Размер знака оригинала — ориентир для кегля перевода.

        Дыра — связный штрих, а не знак: иероглиф из трёх частей даёт три
        дыры. Поэтому не медиана, а 90-й перцентиль большей стороны: крупные
        штрихи почти равны знаку."""
        if not self.holes:
            return 0
        sides = [max(cv2.boundingRect(h)[2:]) for h in self.holes]
        return int(np.percentile(sides, 90))


def bubbles(gray):
    """Белые облачка с буквами внутри — список Region."""
    h, w = gray.shape
    area = float(h * w)
    bright = (gray >= BRIGHT).astype(np.uint8) * 255
    # Тонкий шум и сглаживание не должны рвать контур облачка.
    bright = cv2.morphologyEx(bright, cv2.MORPH_OPEN, np.ones((2, 2), np.uint8))
    contours, hier = cv2.findContours(bright, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
    if hier is None:
        return []
    hier = hier[0]
    found = []
    for i, c in enumerate(contours):
        if hier[i][3] != -1:
            continue                       # дыра, а не внешняя белая область
        a = cv2.contourArea(c)
        if not (area * 0.0008 <= a <= area * 0.3):
            continue
        x, y, bw, bh = cv2.boundingRect(c)
        if bw < 12 or bh < 12:
            continue
        holes, hole_area = [], 0.0
        j = hier[i][2]
        while j != -1:
            ha = cv2.contourArea(contours[j])
            hx, hy, hw_, hh_ = cv2.boundingRect(contours[j])
            # Буква: мелкая дыра; крупная дыра — рисунок внутри белого.
            if 2 <= hw_ <= bw * 0.6 and 2 <= hh_ <= bh * 0.6 and hw_ * hh_ <= a * 0.12:
                holes.append(contours[j])
                hole_area += ha
            j = hier[j][0]
        if len(holes) < 3:
            continue
        # Облачко в основном белое; заливка буквами — от 1 до 45 %.
        if not (0.005 <= hole_area / max(a, 1) <= 0.45):
            continue
        # Буквы одного размера: разброс высот у текста небольшой, у штриховки — огромный.
        hs = np.array([cv2.boundingRect(hc)[3] for hc in holes], float)
        if hs.size >= 4 and np.percentile(hs, 75) > np.percentile(hs, 25) * 4 + 4:
            continue
        reg = Region(c, holes, gray.shape)
        # Буквы собраны в плотный блок посреди облачка. Белый фон панели со
        # штриховкой тоже «белая область с мелкими дырами», но дыры-штрихи
        # рассыпаны по всей области: их общая рамка почти равна самой области,
        # а заполнена редко.
        tx0, ty0, tx1, ty1 = reg.text_box()
        tb_area = float(max((tx1 - tx0) * (ty1 - ty0), 1))
        if tb_area > bw * bh * 0.6 or hole_area / tb_area < 0.06:
            continue
        found.append(reg)
    return found


def text_blobs(gray, skip_boxes=()):
    """Сгустки штрихов, похожие на строки текста, вне облачков. Только подсказка
    агенту: на детальном рисунке ложных срабатываний много, решает он."""
    h, w = gray.shape
    out = []
    # Две полярности: тёмные буквы на светлом и светлые на тёмной плашке.
    for binary in ((gray < 110).astype(np.uint8), (gray > 170).astype(np.uint8)):
        chars = _char_boxes(binary, h)
        for box, n_chars in _cluster(chars, (h, w)):
            if any(overlap(box, b) > 0.3 for b in skip_boxes):
                continue
            if any(overlap(box, b) > 0.5 for b, _ in out):
                continue
            out.append((box, n_chars))
    out.sort(key=lambda t: -t[1])
    return [b for b, _ in out[:20]]


def _char_boxes(binary, page_h):
    """Связные компоненты размером с букву: не точка, не рамка, не длинный штрих."""
    n, _, st, _ = cv2.connectedComponentsWithStats(binary, 8)
    lo, hi = max(8, int(page_h * 0.008)), int(page_h * 0.09)
    out = []
    for x, y, cw, ch, a in st[1:]:
        big = max(cw, ch)
        if not (lo <= big <= hi):
            continue
        if cw > ch * 4 or ch > cw * 6:
            continue
        fill = a / float(cw * ch)
        if not (0.08 <= fill <= 0.85):
            continue
        out.append((x, y, x + cw, y + ch))
    return out


def _cluster(chars, shape):
    """Соседние буквы — в надписи. [(рамка, число букв)] с двух букв и выше,
    высоты букв в надписи близки (у случайных штрихов — разброс)."""
    if not chars:
        return []
    hs = sorted(max(b[2] - b[0], b[3] - b[1]) for b in chars)
    k = max(3, int(hs[len(hs) // 2] * 1.3))
    mask = np.zeros(shape, np.uint8)
    for x0, y0, x1, y1 in chars:
        mask[y0:y1, x0:x1] = 255
    mask = cv2.dilate(mask, cv2.getStructuringElement(cv2.MORPH_RECT, (k, k)))
    n, labels, st, _ = cv2.connectedComponentsWithStats(mask, 8)
    groups = {}
    for b in chars:
        cx, cy = (b[0] + b[2]) // 2, (b[1] + b[3]) // 2
        groups.setdefault(labels[cy, cx], []).append(b)
    out = []
    for lab, bs in groups.items():
        if lab == 0 or len(bs) < 2:
            continue
        sizes = np.array([max(b[2] - b[0], b[3] - b[1]) for b in bs], float)
        if np.percentile(sizes, 90) > np.percentile(sizes, 10) * 2.5:
            continue
        box = (min(b[0] for b in bs), min(b[1] for b in bs),
               max(b[2] for b in bs), max(b[3] for b in bs))
        bw_, bh_ = box[2] - box[0], box[3] - box[1]
        # Надпись — строка или столбец, а не пятно во всю панель.
        if bw_ * bh_ > shape[0] * shape[1] * 0.05:
            continue
        out.append((box, len(bs)))
    return out


def overlap(a, b):
    """Доля площади меньшего прямоугольника, покрытая пересечением."""
    ix = max(0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    small = min((a[2] - a[0]) * (a[3] - a[1]), (b[2] - b[0]) * (b[3] - b[1]))
    return inter / float(max(small, 1))


def detect(rgb):
    """Кандидаты листа: [{id, box, strong}] в пикселях листа, в порядке сверху вниз.

    strong — белое облачко с буквами: агент обязан либо взять его, либо
    объяснить, почему пропускает. Слабые — подсказки, их можно не упоминать.
    """
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    regs = bubbles(gray)
    strong = [r.text_box() for r in regs]
    weak = text_blobs(gray, skip_boxes=[r.box for r in regs])
    items = [(b, True) for b in strong] + [(b, False) for b in weak]
    items.sort(key=lambda t: (t[0][1] // 40, t[0][0]))
    return [{"id": i + 1, "box": [int(v) for v in b], "strong": s}
            for i, (b, s) in enumerate(items)]


# --------------------------------------------------------------------------
# Картинка для агента
# --------------------------------------------------------------------------

def _label_font(size):
    for path in (FONT_LOUD, FONT_FALLBACK):
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    return ImageFont.load_default()


def overlay(rgb, cands, out_path, long_side=1500):
    """Лист для агента: кандидаты в рамках с номерами и сетка по 10 %.

    Рамка тонкая и снаружи текста, номер — на плашке у угла: сам текст
    агент должен видеть незаслонённым. Возвращает масштаб (лист → картинка).
    """
    h, w = rgb.shape[:2]
    scale = min(1.0, long_side / float(max(h, w)))
    img = Image.fromarray(rgb).convert("RGB")
    if scale < 1.0:
        img = img.resize((int(w * scale), int(h * scale)), Image.LANCZOS)
    W, H = img.size
    draw = ImageDraw.Draw(img, "RGBA")
    small = _label_font(max(11, W // 70))
    for p in range(10, 100, 10):
        x, y = W * p / 100.0, H * p / 100.0
        draw.line([(x, 0), (x, H)], fill=(0, 120, 255, 70), width=1)
        draw.line([(0, y), (W, y)], fill=(0, 120, 255, 70), width=1)
        draw.text((x + 2, 2), str(p), font=small, fill=(0, 90, 220, 230))
        draw.text((2, y + 2), str(p), font=small, fill=(0, 90, 220, 230))
    label = _label_font(max(14, W // 45))
    for c in cands:
        x0, y0, x1, y1 = [v * scale for v in c["box"]]
        pad = 3
        color = (230, 20, 20, 255) if c["strong"] else (240, 140, 0, 255)
        draw.rectangle([x0 - pad, y0 - pad, x1 + pad, y1 + pad], outline=color, width=2)
        t = str(c["id"])
        tw, th = draw.textbbox((0, 0), t, font=label)[2:]
        lx, ly = max(0, x0 - pad - tw - 6), max(0, y0 - pad - th - 4)
        draw.rectangle([lx, ly, lx + tw + 6, ly + th + 4], fill=color)
        draw.text((lx + 3, ly + 1), t, font=label, fill=(255, 255, 255, 255))
    img.save(out_path)
    return scale


# --------------------------------------------------------------------------
# Стирание
# --------------------------------------------------------------------------

_LAMA = None


def inpainter(kind="auto"):
    """Функция инпейнтинга (rgb, mask) -> rgb.

    auto — LaMa, если стоит simple-lama-inpainting (pip; с CUDA — быстро,
    на процессоре — секунды на облачко), иначе OpenCV Telea. На слабом
    сервере без видеокарты Telea — разумный выбор: текст поверх рисунка
    всё равно уходит человеку на просмотр.
    """
    global _LAMA
    if kind in ("auto", "lama"):
        try:
            if _LAMA is None:
                from simple_lama_inpainting import SimpleLama   # noqa: WPS433
                _LAMA = SimpleLama()

            def lama(rgb, mask):
                # Только кусок вокруг маски с запасом на контекст: лист
                # вебтуна целиком — это гигабайт памяти и минуты на
                # процессоре, а кусок вокруг надписи — секунды.
                ys, xs = np.nonzero(mask)
                if not len(xs):
                    return rgb
                h, w = mask.shape
                m = max(32, int(0.5 * max(xs.max() - xs.min(), ys.max() - ys.min())))
                x0, y0 = max(0, xs.min() - m), max(0, ys.min() - m)
                x1, y1 = min(w, xs.max() + m + 1), min(h, ys.max() + m + 1)
                crop, cmask = rgb[y0:y1, x0:x1], mask[y0:y1, x0:x1]
                res = _LAMA(Image.fromarray(crop), Image.fromarray(cmask).convert("L"))
                res = np.array(res.convert("RGB"))[:crop.shape[0], :crop.shape[1]]
                out = rgb.copy()
                sel = cmask > 0
                out[y0:y1, x0:x1][sel] = res[sel]   # вне маски — пиксели оригинала
                return out
            return lama
        except Exception:               # пакет не стоит или не поднялся
            if kind == "lama":
                raise SystemExit("LaMa недоступна: pip install simple-lama-inpainting")

    def telea(rgb, mask):
        return cv2.inpaint(rgb, mask, 5, cv2.INPAINT_TELEA)
    return telea


def text_threshold(core):
    """(порог, светлые ли буквы) для рамки текста.

    Буквы — меньшинство пикселей рамки. Порог — по самим буквам, а не Оцу:
    ореол, свечение, обводка и водяной знак бледнее букв, а по Оцу они тоже
    «текст» — тянут рамку за собой и уходят в стирание вместе с рисунком."""
    thr, _ = cv2.threshold(core, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    light = _polarity(core, thr)
    vals = core[core > thr] if light else core[core <= thr]
    if len(vals):
        med = float(np.median(vals))
        thr = max(thr, med * 0.75) if light else min(thr, med + (255 - med) * 0.3)
    return thr, light


def _polarity(core, thr):
    """Светлые ли буквы. Решает форма пятен, а не их доля: в широкой рамке
    вокруг узкой колонки текста рисунка больше, чем букв, и «меньшинство
    пикселей» указывает на рисунок. Из двух полярностей берём ту, где
    больше пятен, похожих на знаки."""
    best, light = -1.0, (core > thr).mean() < 0.5
    for lt in (True, False):
        t = ((core > thr) if lt else (core <= thr)).astype(np.uint8)
        _n, _l, st, _ = cv2.connectedComponentsWithStats(t, 8)
        hs = [ch for _x, _y, cw, ch, _a in st[1:] if 6 <= ch <= core.shape[0] * 0.9]
        if not hs:
            continue
        g = float(np.percentile(hs, 75))
        good = sum(a for _x, _y, cw, ch, a in st[1:] if ch >= 6 and glyph_kind(cw, ch, a, g))
        score = good / float(t.sum() + 1)
        if score > best + 0.02:
            best, light = score, lt
    return light


def glyph_kind(cw, ch, area, g, loose=False):
    """'g' — знак (или его часть), 'p' — точка/запятая, None — не текст.

    Тонкое пятно — буква, только если оно плотное («ㅣ», «!»): диагональная
    игла свечения или штрих рисунка того же размера заполняет свою рамку
    наполовину."""
    fill = area / float(max(cw * ch, 1))
    lo, hi = (0.3, 1.5) if loose else (0.5, 1.35)
    if lo * g <= ch <= hi * g and cw <= g * (2.0 if loose else 1.8):
        if cw < g * 0.3 and fill < 0.6:
            return None
        return "g"
    if ch <= g * 0.45 and cw <= g * 0.45 and fill >= 0.4:
        return "p"
    if ch <= g * 0.25 and cw <= g * 1.5 and fill >= 0.5:
        return "p"                      # подчёркивание, тире, «_» поля экрана
    return None


def glyph_mask(gray, box, core_only=False):
    """Маска букв в рамке: только связные пятна размером со знак или точку.

    Что стирать на рисунке. Раньше это был весь «текст» по Оцу, и в него
    попадали светлые куски рисунка — инпейнтинг размазывал полпанели.
    Обводка букв (тёмная вокруг светлых) захватывается расширением маски.
    Возвращает (маска во весь лист, высота знака) или (None, 0)."""
    h, w = gray.shape
    x0, y0, x1, y1 = [int(v) for v in box]
    x0, y0, x1, y1 = max(0, x0 - 4), max(0, y0 - 4), min(w, x1 + 4), min(h, y1 + 4)
    if x1 - x0 < 4 or y1 - y0 < 4:
        return None, 0
    core = gray[y0:y1, x0:x1]
    thr, light = text_threshold(core)
    text = ((core > thr) if light else (core <= thr)).astype(np.uint8)
    n, labels, st, _ = cv2.connectedComponentsWithStats(text, 8)
    tall = [ch for _x, _y, cw, ch, _a in st[1:] if 4 <= ch < (y1 - y0) * 0.9 and cw < (x1 - x0) * 0.9]
    if not tall:
        return None, 0
    g = float(np.percentile(tall, 75))
    keep = np.zeros(n, bool)
    for i, (_x, _y, cw, ch, a) in enumerate(st[1:], 1):
        keep[i] = glyph_kind(cw, ch, a, g, loose=True) is not None
    m = keep[labels].astype(np.uint8) * 255
    if not m.any():
        return None, 0
    if core_only:
        full = np.zeros((h, w), np.uint8)
        full[y0:y1, x0:x1] = m
        return full, g
    k = max(2, int(round(g * 0.15)))
    m = cv2.dilate(m, np.ones((2 * k + 1, 2 * k + 1), np.uint8))
    full = np.zeros((h, w), np.uint8)
    full[y0:y1, x0:x1] = m
    return full, g


def grow_box(gray, box, max_growth=6.0, n_chars=0):
    """Рамка, дотянутая до всех букв той же надписи.

    Рамку собирают из кандидатов программы, а они часто покрывают только
    кусок текста: середину тёмного облачка, один слог на экране статуса,
    «그래» без «…!». Стёртым остаётся только то, что в рамке, — остальное
    торчит из-под перевода. Здесь от букв в рамке шагаем к соседним
    знакам того же размера и той же полярности, пока они рядом.
    """
    h, w = gray.shape
    x0, y0, x1, y1 = [int(v) for v in box]
    x0, y0, x1, y1 = max(0, x0), max(0, y0), min(w, x1), min(h, y1)
    if x1 - x0 < 2 or y1 - y0 < 2:
        return box
    thr, light = text_threshold(gray[y0:y1, x0:x1])
    g0 = max(y1 - y0, 12)
    wx0, wy0 = max(0, x0 - max(x1 - x0, 4 * g0)), max(0, y0 - 3 * g0)
    wx1, wy1 = min(w, x1 + max(x1 - x0, 4 * g0)), min(h, y1 + 3 * g0)
    win = gray[wy0:wy1, wx0:wx1]
    text = (win > thr) if light else (win <= thr)
    n, _, st, _ = cv2.connectedComponentsWithStats(text.astype(np.uint8), 8)
    comps = [(cx + wx0, cy + wy0, cx + wx0 + cw, cy + wy0 + ch, a)
             for cx, cy, cw, ch, a in st[1:]]
    inside = [c for c in comps if overlap(c, (x0, y0, x1, y1)) > 0.5
              and c[2] - c[0] < (wx1 - wx0) * 0.9 and c[3] - c[1] < (wy1 - wy0) * 0.9]
    tall = [c[3] - c[1] for c in inside if c[3] - c[1] >= 4]
    if not tall:
        return box
    g = float(np.percentile(tall, 75))           # высота знака
    def kind(c):
        return glyph_kind(c[2] - c[0], c[3] - c[1], c[4], g)
    cur = [min(c[0] for c in inside), min(c[1] for c in inside),
           max(c[2] for c in inside), max(c[3] for c in inside)]
    cur = [min(cur[0], x0), min(cur[1], y0), max(cur[2], x1), max(cur[3], y1)]
    pool = [(c, kind(c)) for c in comps]
    pool = [(c, k) for c, k in pool if k]
    changed = True
    while changed:
        changed = False
        for c, k in pool:
            if c[0] >= cur[0] and c[1] >= cur[1] and c[2] <= cur[2] and c[3] <= cur[3]:
                continue
            dx = max(cur[0] - c[2], c[0] - cur[2], 0)
            dy = max(cur[1] - c[3], c[1] - cur[3], 0)
            # Знак — сосед по строке или в следующей строке того же блока;
            # точка и «!» — только хвостом строки, вплотную.
            if k == "g" and ((dy == 0 and dx <= g * 1.0) or (dx == 0 and dy <= g * 0.8)) \
                    or k == "p" and dy == 0 and dx <= g * 0.5:
                cur = [min(cur[0], c[0]), min(cur[1], c[1]), max(cur[2], c[2]), max(cur[3], c[3])]
                changed = True
    # Сколько места занимает такой текст: по 2 площади знака на букву с
    # запасом — рамка из одного слога вырастает до всей надписи, но не до
    # соседней строки экрана.
    area0 = float((x1 - x0) * (y1 - y0))
    limit = max(area0 * max_growth, n_chars * g * g * 3.0)
    if (cur[2] - cur[0]) * (cur[3] - cur[1]) > limit:
        return box                               # растеклось по рисунку — не верим
    return cur


def bubble_at(gray, box, regions=None):
    """Облачко, в котором лежит рамка текста, или None (текст на рисунке)."""
    regions = regions if regions is not None else bubbles(gray)
    best, best_score = None, 0.0
    bx0, by0, bx1, by1 = box
    barea = max((bx1 - bx0) * (by1 - by0), 1)
    for r in regions:
        tb = r.text_box()
        score = overlap(box, tb)
        rx0, ry0, rx1, ry1 = r.box
        rarea = (rx1 - rx0) * (ry1 - ry0)
        if score > best_score and rarea <= barea * 400:
            best, best_score = r, score
    return best if best_score >= 0.3 else None


def clean_bubble(rgb, region):
    """Залить буквы цветом фона облачка, контур облачка не трогать."""
    filled = region.filled()
    inner = cv2.erode(filled, np.ones((5, 5), np.uint8))
    text = cv2.dilate(region.hole_mask(), np.ones((3, 3), np.uint8), iterations=2)
    text = cv2.bitwise_and(text, inner)
    # Сглаженные серые края букв тоже уходят: всё в облачке темнее фона.
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    halo = ((gray < BRIGHT) & (inner > 0)).astype(np.uint8) * 255
    near = cv2.dilate(region.hole_mask(), np.ones((5, 5), np.uint8), iterations=2)
    text = cv2.bitwise_or(text, cv2.bitwise_and(halo, near))
    bg_px = rgb[(filled > 0) & (gray >= BRIGHT)]
    color = np.median(bg_px, axis=0) if len(bg_px) else np.array([255, 255, 255])
    out = rgb.copy()
    out[text > 0] = color.astype(np.uint8)
    return out, color


def clean_free(rgb, box, inpaint):
    """Стереть текст вне облачка.

    Возвращает (картинка, цвет фона, ровный ли фон, рамка для перевода).
    Ровный фон — обычно плашка подписи: тогда находится вся плашка этого
    цвета, заливается целиком (с точками «…», которые в рамку букв не
    попали) и отдаётся под перевод — места там больше, чем у тесной рамки
    букв. Неровный — стирается только текст, фон восстанавливает инпейнтинг.
    """
    h, w = rgb.shape[:2]
    x0, y0, x1, y1 = box
    pad = max(3, int(0.06 * max(x1 - x0, y1 - y0)))
    x0, y0, x1, y1 = max(0, x0 - pad), max(0, y0 - pad), min(w, x1 + pad), min(h, y1 + pad)
    crop = rgb[y0:y1, x0:x1]
    gray = cv2.cvtColor(crop, cv2.COLOR_RGB2GRAY)
    full, g = glyph_mask(cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY), box)
    # Текст как меньшинство по Оцу ловит и обломки букв на пёстром фоне,
    # и светлые куски рисунка. Поэтому берём его только рядом с найденными
    # знаками (на ползнака вокруг), а без знаков — как есть.
    _, bw = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    otsu = bw if (bw > 0).mean() < 0.5 else 255 - bw
    otsu = cv2.dilate(otsu, np.ones((3, 3), np.uint8), iterations=2)
    if full is not None:
        glyphs = full[y0:y1, x0:x1]
        k = max(3, int(g * 0.5))
        near = cv2.dilate(glyphs, np.ones((2 * k + 1, 2 * k + 1), np.uint8))
        text = cv2.bitwise_or(glyphs, cv2.bitwise_and(otsu, near))
    else:
        text = otsu
    bg = crop[text == 0]
    color = np.median(bg, axis=0) if len(bg) else np.array([255, 255, 255])
    # Ровный фон: почти все пиксели вокруг букв — одного цвета. Не разброс:
    # пара игл свечения или угол панели в рамке раздувают его, хотя
    # залить фон цветом всё равно правильно.
    dev = np.abs(bg.astype(np.int16) - color.astype(np.int16)).max(axis=1) if len(bg) else None
    flat = dev is not None and float((dev <= 24).mean()) >= 0.8
    # Заливать плашку и прямоугольник можно только по-настоящему ровный
    # фон: на текстуре (экран статуса) ровная заплатка видна издалека.
    uniform = dev is not None and float((dev <= 10).mean()) >= 0.95
    out = rgb.copy()
    area_box = [x0, y0, x1, y1]
    if flat and not uniform:
        mask = np.zeros((h, w), np.uint8)
        mask[y0:y1, x0:x1] = text
        out = inpaint(out, mask)
    elif flat:
        plate = _plate(rgb, (x0, y0, x1, y1), color)
        if plate is not None:
            mask, area_box = plate
            out[mask > 0] = color.astype(np.uint8)
        else:
            # Фон ровный, но плашки нет (вся панель такого цвета): заливаем
            # прямоугольник текста целиком — бледные края букв и тонкие
            # штрихи, не попавшие в маску, уходят вместе с буквами.
            out[y0:y1, x0:x1] = color.astype(np.uint8)
    else:
        mask = np.zeros((h, w), np.uint8)
        mask[y0:y1, x0:x1] = text
        out = inpaint(out, mask)
    return out, color, flat, area_box


def _plate(rgb, box, color, tol=28):
    """Плашка ровного цвета вокруг надписи: (маска с дырами-буквами залитыми, рамка) или None.

    Плашка — связная область цвета фона, касающаяся рамки надписи и не
    уходящая далеко за неё: если «фон» растёкся на полстраницы, это не
    плашка, а белая страница, и заливать её целиком нельзя.
    """
    h, w = rgb.shape[:2]
    x0, y0, x1, y1 = box
    bh, bw = y1 - y0, x1 - x0
    # Поиск — в окрестности надписи: плашка шире текста, но не страница.
    sx0, sy0 = max(0, x0 - bw // 2), max(0, y0 - 2 * bh)
    sx1, sy1 = min(w, x1 + bw // 2), min(h, y1 + 2 * bh)
    sub = rgb[sy0:sy1, sx0:sx1].astype(np.int16)
    same = (np.abs(sub - color.astype(np.int16)).max(axis=2) <= tol).astype(np.uint8)
    n, labels, st, _ = cv2.connectedComponentsWithStats(same, 4)
    # Компонента фона — та, что занимает больше всего пикселей внутри рамки надписи.
    inside = labels[y0 - sy0:y1 - sy0, x0 - sx0:x1 - sx0]
    ids, counts = np.unique(inside[inside > 0], return_counts=True)
    if not len(ids):
        return None
    lab = int(ids[np.argmax(counts)])
    px, py, pw, ph = st[lab][:4]
    # Растеклась до края окна поиска — значит, это не плашка.
    if px == 0 and sx0 > 0 or py == 0 and sy0 > 0 or \
            px + pw >= sx1 - sx0 and sx1 < w or py + ph >= sy1 - sy0 and sy1 < h:
        return None
    comp = (labels == lab).astype(np.uint8) * 255
    contours, _ = cv2.findContours(comp, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    filled = np.zeros_like(comp)
    cv2.drawContours(filled, contours, -1, 255, -1)
    # Край плашки (сглаженный переход к рамке) не трогаем.
    filled = cv2.erode(filled, np.ones((3, 3), np.uint8))
    mask = np.zeros((h, w), np.uint8)
    mask[sy0:sy1, sx0:sx1] = filled
    m = max(2, int(0.08 * min(pw, ph)))
    return mask, [sx0 + px + m, sy0 + py + m, sx0 + px + pw - m, sy0 + py + ph - m]


# --------------------------------------------------------------------------
# Вписывание
# --------------------------------------------------------------------------

_VOWELS = set("аеёиоуыэюяaeiouy")
_NO_SPLIT_BEFORE = set("ьъй")


def hyphen_points(word):
    """Позиции переноса в слове: после гласной, по два знака с каждой стороны,
    не перед ь/ъ/й. Грубо, но для облачка хватает."""
    low = word.lower()
    pts = []
    for i in range(2, len(word) - 1):
        if low[i - 1] in _VOWELS and low[i] not in _NO_SPLIT_BEFORE and \
                any(ch in _VOWELS for ch in low[i:]) and len(word) - i >= 2:
            pts.append(i)
        elif low[i - 1] not in _VOWELS and low[i] not in _VOWELS and low[i] not in _NO_SPLIT_BEFORE \
                and any(ch in _VOWELS for ch in low[:i]) and any(ch in _VOWELS for ch in low[i:]) \
                and i >= 3 and len(word) - i >= 3:
            pts.append(i)
    return pts


class Font(object):
    def __init__(self, path):
        self.path = path
        self._cache = {}

    def at(self, size):
        f = self._cache.get(size)
        if f is None:
            try:
                f = ImageFont.truetype(self.path, size)
            except OSError:
                f = ImageFont.truetype(FONT_FALLBACK, size)
            self._cache[size] = f
        return f

    def width(self, text, size):
        return self.at(size).getlength(text)


def spans(mask, cx):
    """Для каждой строки маски — отрезок [l, r) непрерывной области через cx."""
    h, w = mask.shape
    out = np.zeros((h, 2), int)
    for y in range(h):
        row = mask[y]
        if not row[cx]:
            out[y] = (cx, cx)
            continue
        l = cx
        while l > 0 and row[l - 1]:
            l -= 1
        r = cx
        while r < w and row[r]:
            r += 1
        out[y] = (l, r)
    return out


def wrap(words, widths, font, size, hyphens=True):
    """Разложить слова по строкам заданных ширин. Список строк или None."""
    sp = font.width(" ", size)
    lines, cur, i = [], "", 0
    queue = list(words)
    while queue:
        if i >= len(widths):
            return None
        word = queue.pop(0)
        cand = word if not cur else cur + " " + word
        if font.width(cand, size) <= widths[i]:
            cur = cand
            continue
        if cur:
            # Слово не лезет в хвост строки: перенести его часть или начать новую строку.
            room = widths[i] - font.width(cur, size) - sp
            part = _split_fit(word, room, font, size) if hyphens else None
            if part:
                lines.append(cur + " " + part[0])
                queue.insert(0, part[1])
            else:
                lines.append(cur)
                queue.insert(0, word)
            cur, i = "", i + 1
            continue
        part = _split_fit(word, widths[i], font, size) if hyphens else None
        if not part:
            return None
        lines.append(part[0])
        queue.insert(0, part[1])
        i += 1
    if cur:
        if i >= len(widths):
            return None
        lines.append(cur)
    return lines


def _split_fit(word, room, font, size):
    """(начало с дефисом, остаток) — самый длинный перенос, влезающий в room."""
    for p in reversed(hyphen_points(word)):
        head = word[:p] + "-"
        if font.width(head, size) <= room:
            return head, word[p:]
    return None


def layout(text, mask, font, max_size, min_size=9, leading=1.12):
    """Подобрать кегль и строки под маску. (size, [(x_center, y_top, line)], fits)."""
    ys, xs = np.nonzero(mask)
    if len(xs) == 0:
        return min_size, [], False
    # Центр — самая «глубокая» точка области: у кривого облачка это не центр рамки.
    dist = cv2.distanceTransform(mask.astype(np.uint8), cv2.DIST_L2, 5)
    cy, cx = np.unravel_index(int(np.argmax(dist)), dist.shape)
    sp = spans(mask, cx)
    words = text.split()
    top_m, bot_m = int(ys.min()), int(ys.max())

    def attempt(size, hyphens):
        lh = max(1, int(round(size * leading)))
        asc, desc = font.at(size).getmetrics()
        for n in range(1, 40):
            block = lh * (n - 1) + asc + desc
            if block > bot_m - top_m + 1:
                return None
            top = int(cy - block / 2.0)
            top = max(top_m, min(top, bot_m - block + 1))
            widths, centers = [], []
            for k in range(n):
                y0 = top + k * lh
                y1 = min(y0 + asc + desc, mask.shape[0])
                band = sp[y0:y1]
                l, r = int(band[:, 0].max()), int(band[:, 1].min())
                widths.append(max(0, r - l))
                centers.append((l + r) / 2.0)
            lines = wrap(words, widths, font, size, hyphens)
            if lines is not None and len(lines) == n:
                return [(centers[k], top + k * lh, ln) for k, ln in enumerate(lines)]
        return None

    def search(hyphens):
        lo, hi, best = min_size, max(min_size, int(max_size)), None
        while lo <= hi:
            mid = (lo + hi) // 2
            res = attempt(mid, hyphens)
            if res:
                best, lo = (mid, res), mid + 1
            else:
                hi = mid - 1
        return best

    # Переносы в облачке — крайняя мера: без них допустимо на треть мельче,
    # а одно слово (обычно возглас) не рвётся вовсе, пока влезает целым.
    plain, hyph = search(False), search(True)
    if plain and (not hyph or len(words) == 1 or plain[0] >= hyph[0] * 0.65):
        return plain[0], plain[1], True
    if hyph:
        return hyph[0], hyph[1], True
    # Не влезло даже мелко: ставим мелким кеглем по ширине рамки, на просмотр.
    size = min_size
    lh = int(round(size * leading))
    width = max(10, xs.max() - xs.min())
    lines = wrap(words, [width] * 40, font, size) or [text]
    block = lh * len(lines)
    top = int(cy - block / 2.0)
    return size, [(float(cx), top + k * lh, ln) for k, ln in enumerate(lines)], False


def luminance(color):
    r, g, b = [float(v) for v in color[:3]]
    return 0.299 * r + 0.587 * g + 0.114 * b


def text_style(rgb, gray, box):
    """Как написан оригинал: {fill, stroke, g, box} или None.

    fill — цвет букв, stroke — цвет обводки (None, если её нет), g — высота
    знака, box — тесная рамка букв. Перевод пишется тем же цветом, той же
    обводкой и того же размера: белые буквы с синей обводкой на экране
    статуса остаются белыми с синей обводкой, а не чёрными."""
    core, g = glyph_mask(gray, box, core_only=True)
    if core is None or g < 4:
        return None
    ys, xs = np.nonzero(core)
    tight = [int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1]
    inner = cv2.erode(core, np.ones((3, 3), np.uint8))
    px = rgb[inner > 0] if inner.any() else rgb[core > 0]
    # Высота знака — по строкам, а не по пятнам: корейский слог (и
    # иероглиф) распадается на несколько пятен, каждое вдвое ниже знака.
    rows = core[tight[1]:tight[3], tight[0]:tight[2]].any(axis=1)
    runs, run = [], 0
    for r in list(rows) + [False]:
        if r:
            run += 1
        elif run:
            runs.append(run)
            run = 0
    runs = [r for r in runs if r >= g * 0.5]
    if runs:
        g = min(float(np.median(runs)), g * 2.2)
    # Цвет — по «телу» букв: сглаженный край темнее светлой буквы и
    # светлее тёмной, медиана по всем пикселям даёт серый.
    lum = px @ np.array([0.299, 0.587, 0.114])
    fill0 = np.median(px, axis=0)
    k = max(2, int(round(g * 0.15)))
    near = cv2.dilate(core, np.ones((3, 3), np.uint8))
    ring = cv2.subtract(cv2.dilate(core, np.ones((2 * k + 1, 2 * k + 1), np.uint8)), near)
    far = cv2.subtract(cv2.dilate(core, np.ones((6 * k + 1, 6 * k + 1), np.uint8)),
                       cv2.dilate(core, np.ones((4 * k + 1, 4 * k + 1), np.uint8)))
    if not far.any():
        return {"fill": fill0, "stroke": None, "g": g, "box": tight}
    bg_c = np.median(rgb[far > 0], axis=0)
    light = luminance(fill0) > luminance(bg_c)
    body = px[lum >= np.median(lum)] if light else px[lum <= np.median(lum)]
    fill = np.median(body, axis=0) if len(body) else fill0
    if not ring.any():
        return {"fill": fill, "stroke": None, "g": g, "box": tight, "bg": bg_c}
    ring_c = np.median(rgb[ring > 0], axis=0)
    # Обводка есть, если кольцо вокруг букв отличается и от букв, и от фона.
    stroke = ring_c if (abs(luminance(ring_c) - luminance(fill)) > 40
                        and np.abs(ring_c - bg_c).max() > 30) else None
    return {"fill": fill, "stroke": stroke, "g": g, "box": tight, "bg": bg_c}


class Typesetter(object):
    """Перевод одной страницы: стереть, вписать, собрать замечания."""

    def __init__(self, inpaint="auto", sfx="note", min_size=None):
        self.inpaint = inpainter(inpaint)
        self.sfx = sfx                  # note | clean | keep
        self.min_size = min_size
        self.regular = Font(FONT_REGULAR if os.path.exists(FONT_REGULAR) else FONT_FALLBACK)
        self.loud = Font(FONT_LOUD if os.path.exists(FONT_LOUD) else FONT_FALLBACK)
        self.sans = Font(FONT_SANS if os.path.exists(FONT_SANS) else FONT_FALLBACK)

    def page(self, rgb, items):
        """items: [{n, box, kind, loud, ru}] в пикселях страницы.
        Возвращает (новая страница, [замечания {n, what}])."""
        out = rgb.copy()
        notes = []
        h, w = rgb.shape[:2]
        gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
        regions = bubbles(gray)
        min_size = self.min_size or max(9, int(round(w / 95.0)))
        draws = []
        orig = {it["n"]: [int(v) for v in it["box"]] for it in items}
        others = list(orig.values())
        for it in items:
            ru = (it.get("ru") or "").strip()
            if not ru:
                notes.append({"n": it["n"], "what": "нет перевода — оригинал оставлен"})
                continue
            box = [int(v) for v in it["box"]]
            kind = it.get("kind") or "speech"
            font = self.loud if (it.get("loud") or kind == "sfx") else self.regular
            if kind == "sfx" and self.sfx != "clean":
                if self.sfx == "note":
                    draws.append(self._sfx_note(out, box, ru, font, min_size))
                    notes.append({"n": it["n"], "what": "звук: оригинал оставлен, перевод подписан рядом"})
                continue
            reg = bubble_at(gray, box, regions)
            style = None
            if reg is None:
                grown = grow_box(gray, box, n_chars=len("".join((it.get("src") or "").split())))
                # Выросшая рамка не должна наезжать на соседнюю надпись: строки
                # окна статуса стоят вплотную, и рамка одной съедает другую.
                if not any(overlap(grown, o) > 0.2 for o in others if o is not orig[it["n"]]):
                    box = grown
            if reg is not None:
                out, bg = clean_bubble(out, reg)
                inner = cv2.erode(reg.filled(), np.ones((3, 3), np.uint8))
                m = max(3, int(0.08 * min(reg.box[2] - reg.box[0], reg.box[3] - reg.box[1])))
                area = cv2.erode(inner, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * m + 1, 2 * m + 1)))
                glyph = reg.glyph_height()
                stroke = 0
            else:
                style = text_style(rgb, gray, box)
                if not it.get("loud"):
                    font = self.sans
                out, bg, flat, abox = clean_free(out, box, self.inpaint)
                if not flat:
                    notes.append({"n": it["n"], "what": "текст на рисунке: фон восстановлен инпейнтингом, проверь"})
                area = np.zeros((h, w), np.uint8)
                x0, y0, x1, y1 = abox
                area[max(0, y0):min(h, y1), max(0, x0):min(w, x1)] = 255
                glyph = int(0.8 * min(x1 - x0, y1 - y0))
                stroke = 0 if flat else max(2, min_size // 6)
            # Потолок кегля: чуть крупнее знака оригинала (русский текст
            # длиннее, но читаться должен не мельче) и не больше пятой части
            # облачка — иначе одно короткое слово раздуется на всё облачко.
            dark_bg = luminance(bg) < 110
            fill = (255, 255, 255) if dark_bg else (0, 0, 0)
            stroke_fill = (0, 0, 0) if dark_bg else (255, 255, 255)
            if style is not None:
                glyph = style["g"]
                # Цвет оригинала — если он читается на фоне; обводка — своя.
                if abs(luminance(style["fill"]) - luminance(bg)) > 60 or style["stroke"] is not None:
                    fill = tuple(int(v) for v in style["fill"])
                if style["stroke"] is not None:
                    stroke = max(1, int(round(glyph * 0.08)))
                    stroke_fill = tuple(int(v) for v in style["stroke"])
            # Список строк экрана (у соседней надписи тот же левый край) —
            # по левому краю, как в оригинале, а не по центру рамки.
            left = style is not None and kind == "sign" and any(
                o is not orig[it["n"]] and abs(o[0] - orig[it["n"]][0]) <= max(8, glyph * 0.6)
                for o in others)
            if left:
                size, lines, fits = self._left(ru, style, font, others, orig[it["n"]], w, min_size)
                draws.append([font, size, lines, fill, stroke, stroke_fill, "la", style["g"]])
                continue
            # Потолок кегля: у облачка — чуть крупнее знака оригинала (русский
            # текст длиннее, но читаться должен не мельче) и не больше пятой
            # части облачка; у надписи — размер знака оригинала.
            if style is not None:
                # Строка надписи: место по высоте — полторы строки оригинала,
                # иначе рамка в рост букв не пустит кегль оригинала.
                ax, ay, aw, ah = cv2.boundingRect(area)
                need = int(style["g"] * 1.6)
                if ah < need:
                    cy_ = ay + ah // 2
                    area[max(0, cy_ - need // 2):min(h, cy_ + need // 2), ax:ax + aw] = 255
            bw_, bh_ = cv2.boundingRect(area)[2:]
            cap = int(min(bw_, bh_) * (0.2 if reg is not None else 0.8))
            if style is not None:
                cap = int(bw_ * 0.8)
            grow_k = 1.6 if style is None else STYLE_SIZE
            max_size = min(72, cap, max(int(glyph * grow_k), min_size * 2))
            max_size = max(max_size, min_size + 1)
            size, lines, fits = layout(ru, area > 0, font, max_size, min_size)
            if not fits:
                notes.append({"n": it["n"], "what": "текст не влез — поставлен мелко, поправь вручную"})
            draws.append([font, size, lines, fill, stroke, stroke_fill, "ma", None])
        # Строки одного списка — одним кеглем: «Сила» не крупнее «Выносливости».
        lefts = [d for d in draws if d[6] == "la"]
        if lefts:
            # Кегль — по медиане знака списка; строка, которой тесно, тянет
            # общий кегль вниз, но не ниже трёх четвертей.
            target = int(round(float(np.median([d[7] for d in lefts])) * STYLE_SIZE))
            size = max(min_size, min([target] + [max(d[1], int(target * 0.75)) for d in lefts]))
            for d in lefts:
                # Строка остаётся на своей средней линии.
                d[2] = [(x, int(top + (d[1] - size) * 0.5), ln) for x, top, ln in d[2]]
                d[1] = size
                if d[4]:
                    d[4] = max(1, int(round(size * 0.08)))
        img = Image.fromarray(out)
        dr = ImageDraw.Draw(img)
        for font, size, lines, fill, stroke, stroke_fill, anchor, _g in draws:
            f = font.at(size)
            for cx, top, line in lines:
                dr.text((cx, top), line, font=f, fill=fill, anchor=anchor,
                        stroke_width=stroke, stroke_fill=stroke_fill)
        return np.array(img), notes

    def _left(self, ru, style, font, others, own, w, min_size):
        """Строка экрана по левому краю: с того же места, высотой знака
        оригинала. Ширина — до следующей надписи в этой строке или до края."""
        x0, y0, x1, y1 = style["box"]
        g = style["g"]
        right = w - max(4, int(g * 0.5))
        for o in others:
            if o is own:
                continue
            same_row = min(o[3], y1) - max(o[1], y0) > 0
            if same_row and o[0] > x1:
                right = min(right, o[0] - int(g * 0.4))
        room = max(10, right - x0)
        size = max(min_size, int(round(g * STYLE_SIZE)))
        while size > min_size and font.width(ru, size) > room:
            size -= 1
        asc, desc = font.at(size).getmetrics()
        cy = (y0 + y1) / 2.0
        if font.width(ru, size) <= room:
            return size, [(x0, int(cy - (asc + desc) / 2.0), ru)], True
        lines = wrap(ru.split(), [room] * 6, font, size) or [ru]
        lh = int(round(size * 1.1))
        top = int(cy - lh * len(lines) / 2.0)
        return size, [(x0, top + k * lh, ln) for k, ln in enumerate(lines)], False

    def _sfx_note(self, rgb, box, ru, font, min_size):
        """Подпись перевода звука под ним (или над, если снизу нет места)."""
        h, w = rgb.shape[:2]
        x0, y0, x1, y1 = box
        size = int(min(48, max(min_size * 1.3, (y1 - y0) * 0.35)))
        cx = (x0 + x1) / 2.0
        top = y1 + 4 if y1 + size * 1.5 < h else max(0, y0 - int(size * 1.4))
        cx = min(max(cx, font.width(ru, size) / 2 + 2), w - font.width(ru, size) / 2 - 2)
        return [font, size, [(cx, top, ru)], (0, 0, 0), max(2, size // 6), (255, 255, 255), "ma", None]


def merge_boxes(boxes):
    """Общая рамка нескольких кандидатов (одно облачко, распознанное кусками)."""
    xs0, ys0, xs1, ys1 = zip(*boxes)
    return [min(xs0), min(ys0), max(xs1), max(ys1)]


def natural_key(name):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", name)]
