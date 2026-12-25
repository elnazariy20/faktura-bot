"""Поворот фото и сканов: находит, где у документа верх, и ставит его ровно.

Модель читает повёрнутый снимок с ошибками, но не сообщает об этом: путает продавца
с покупателем и теряет цифры. Поэтому поворот исправляется до отправки, на этом компьютере.
Сначала по рисунку строк видно, лежит ли снимок на боку. Потом Tesseract читает кусок
текста в обоих положениях: в правильном получаются слова, в перевёрнутом — мусор.
"""

from __future__ import annotations

import io
import logging
import os
import re
import subprocess
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor

from PIL import Image, ImageChops, ImageFilter, ImageStat

from faktura.models import NotInvoice, ServiceDown, Unreadable

log = logging.getLogger(__name__)

TURNED = (
    "Фото повёрнуто или снято нечётко: не удалось понять, где у документа верх. "
    "Пришлите ровное фото, текстом не набок и не вверх ногами."
)

_SIDE = 1000  # рабочий размер: буквы ещё различимы, считается быстро
_INK = 18  # насколько штрих темнее своего окружения
_BLANK = 0.002  # доля штрихов на пустой странице
_TILE = 60  # полоса с таким краем почти не чувствует наклон снимка
_SHIFT = 5  # примерно половина высоты строки
_RULE = re.compile(rb"\xff{22,}")  # длиннее буквы: линия таблицы или заливка
_UPRIGHT, _SIDEWAYS = 0.8, 2.0  # между ними бок не определён, проверяются все положения
_MAX_TILT = 15
_PAGE = 1200
_PATCH = (576, 256)
_PATCHES = 3  # если первый кусок ничего не решил, читаются следующие
_STEP = 8
_MIN_LETTERS = 24  # меньше похоже на случайный мусор
_LEAD = 2.0  # во столько раз больше букв должно быть в правильном положении
_TIMEOUT = 20
_LOCK = threading.Lock()  # Tesseract занимает память и ядра: документы по очереди


def _ink(image: Image.Image, side: int) -> Image.Image:
    """Штрихи белым на чёрном. Сравнение с окружением убирает тени и цвет бумаги."""
    gray = image.convert("L")
    gray.thumbnail((side, side))
    dark = ImageChops.subtract(gray.filter(ImageFilter.BoxBlur(12)), gray)
    return dark.point(lambda value: 255 if value > _INK else 0)


def _no_rules(ink: Image.Image) -> Image.Image:
    """Убирает горизонтальные линии: они есть и у ровного, и у повёрнутого документа."""
    width, height = ink.size
    data = ink.tobytes()
    clean = b"".join(
        _RULE.sub(lambda m: bytes(len(m[0])), data[i : i + width])
        for i in range(0, width * height, width)
    )
    return Image.frombytes("L", ink.size, clean)


def _waves(strips: Image.Image, shift: int) -> float:
    """Насколько резко чередуются сверху вниз строки текста и промежутки между ними."""
    difference = ImageChops.difference(strips, ImageChops.offset(strips, 0, shift))
    return ImageStat.Stat(difference).mean[0] ** 2 + ImageStat.Stat(difference).var[0]


def sideways_score(ink: Image.Image) -> float:
    """Больше 1 — строки идут сверху вниз (снимок лежит на боку), меньше 1 — слева направо."""
    turned = _no_rules(_no_rules(ink).transpose(Image.Transpose.ROTATE_90))
    both = []
    for page in (turned, turned.transpose(Image.Transpose.ROTATE_270)):
        size = (max(page.width // _TILE, 1), page.height)
        both.append(_waves(page.resize(size, Image.Resampling.BOX), _SHIFT))
    along, across = both
    return (along + 1) / (across + 1)


def _tilt(ink: Image.Image) -> int:
    """На сколько градусов довернуть снимок, чтобы строки легли горизонтально."""
    ink = ink.crop(ink.getbbox())  # текст бывает только вверху страницы

    def sharpness(angle: int) -> float:
        page = ink.rotate(angle, Image.Resampling.BILINEAR, expand=True)
        # Сумма, а не среднее: размер страницы при повороте меняется.
        strips = page.resize((2, page.height), Image.Resampling.BOX)
        return _waves(strips, 4) * page.width**2 * page.height

    best = max(range(-_MAX_TILT, _MAX_TILT + 1), key=sharpness)
    return best if sharpness(best) > 1.1 * sharpness(0) else 0


def _patches(page: Image.Image) -> Iterator[Image.Image]:
    """Самые исписанные куски страницы, без повторов."""
    width, height = min(_PATCH[0], page.width), min(_PATCH[1], page.height)
    small = _no_rules(_ink(page, _PAGE)).reduce(_STEP)
    w, h = width // _STEP, height // _STEP
    for _ in range(_PATCHES):
        x, y = max(
            (
                (x, y)
                for y in range(0, small.height - h + 1, 5)
                for x in range(0, small.width - w + 1, 5)
            ),
            key=lambda c: ImageStat.Stat(small.crop((*c, c[0] + w, c[1] + h))).sum[0],
        )
        left, top = x * _STEP, y * _STEP
        yield page.crop((left, top, left + width, top + height))
        small.paste(0, (x, y, x + w, y + h))


def _environment() -> dict[str, str]:
    """Без ключей и токена бота: Tesseract они не нужны."""
    keep = ("PATH", "SYSTEMROOT", "TESSDATA_PREFIX")
    return {"OMP_THREAD_LIMIT": "1"} | {key: os.environ[key] for key in keep if key in os.environ}


def tesseract_ready() -> bool:
    """Установлен ли Tesseract вместе с русским и английским языком."""
    command = ["tesseract", "--list-langs"]
    try:
        result = subprocess.run(command, capture_output=True, timeout=_TIMEOUT, env=_environment())
    except (OSError, subprocess.SubprocessError):
        return False
    return {b"rus", b"eng"} <= set(result.stdout.split())


def _letters(patch: Image.Image) -> int:
    """Сколько букв и цифр Tesseract уверенно прочитал в словах от трёх знаков."""
    out = io.BytesIO()
    patch.resize((patch.width * 2, patch.height * 2), Image.Resampling.LANCZOS).save(out, "PNG")
    command = ["tesseract", "stdin", "stdout", "--psm", "6", "-l", "rus+eng", "--dpi", "200", "tsv"]
    result = subprocess.run(
        command,
        input=out.getvalue(),
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=_TIMEOUT,
        check=True,
        env=_environment(),
    )
    total = 0
    for row in result.stdout.decode("utf-8", "replace").splitlines()[1:]:
        cells = row.split("\t")
        if len(cells) == 12 and float(cells[10]) > 60:
            size = sum(char.isalnum() for char in cells[11])
            total += size if size >= 3 else 0
    return total


def _top(image: Image.Image, turns: tuple[int, ...]) -> tuple[int | None, bool]:
    """Какой поворот из turns ставит текст ровно. Проверяются и перевёрнутые варианты.

    Второе значение: нашлись ли на странице слова вообще.
    """
    pages = {}
    for turn in turns:
        page = image.rotate(turn, expand=True).convert("L")
        page.thumbnail((_PAGE, _PAGE))
        tilt = _tilt(_ink(page, _SIDE))
        pages[turn] = page.rotate(tilt, Image.Resampling.BICUBIC, expand=True, fillcolor=128)
    score = dict.fromkeys([angle for turn in turns for angle in (turn, turn + 180)], 0)
    with ThreadPoolExecutor(2) as pool:
        for patches in zip(*(_patches(page) for page in pages.values()), strict=True):
            views = []
            for patch in patches:
                views += [patch, patch.transpose(Image.Transpose.ROTATE_180)]
            for angle, letters in zip(score, pool.map(_letters, views), strict=True):
                score[angle] += letters
            best, second = sorted(score.values(), reverse=True)[:2]
            if best >= _MIN_LETTERS and best >= _LEAD * second:
                return max(score, key=lambda angle: score[angle]), True
    return None, best >= _MIN_LETTERS


def _blank(ink: Image.Image) -> bool:
    return ImageStat.Stat(ink).mean[0] / 255 < _BLANK


def _straighten(image: Image.Image, alone: bool) -> Image.Image | None:
    """Страница ровно. None — на ней нет слов: пустой оборот, печать, подпись, просто картинка."""
    ink = _ink(image, _SIDE)
    if _blank(ink):
        return None
    side = sideways_score(ink)
    turns = (0,) if side < _UPRIGHT else (90,) if side > _SIDEWAYS else (0, 90)
    try:
        with _LOCK:
            angle, words = _top(image, turns)
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("Tesseract: %s, поворот фото не проверен", type(exc).__name__)
        if turns == (0,):  # строки идут как надо, проверить «вверх ногами» нечем
            return image
        if isinstance(exc, subprocess.TimeoutExpired):
            raise ServiceDown from exc
        raise Unreadable(TURNED) from exc
    if angle is None:
        # Боковая страница среди других может быть нечётким документом, молча её не пропускаем.
        if words or (side > _SIDEWAYS and not alone):
            raise Unreadable(TURNED)
        return None
    if angle:
        log.info("Фото повёрнуто, исправлено на %d°", angle)
    return image.rotate(angle, expand=True) if angle else image


def upright(pages: list[Image.Image]) -> list[Image.Image]:
    """Ставит страницы документа ровно. Если верх не найден, просит прислать другое фото.

    Слов нет нигде — это не документ (NotInvoice).
    Страница без слов остаётся как есть, если на других страницах текст прочитан.
    """
    straight = [_straighten(page, len(pages) == 1) for page in pages]
    if not any(straight) and not all(_blank(_ink(page, _SIDE)) for page in pages):
        raise NotInvoice
    return [new or old for new, old in zip(straight, pages, strict=True)]
