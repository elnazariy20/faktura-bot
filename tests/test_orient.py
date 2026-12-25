"""Повёрнутые фото: документ должен попасть к модели ровно либо не попасть вовсе."""

import io
import os
import subprocess

import pypdfium2 as pdfium
import pytest
from PIL import Image, ImageChops, ImageDraw, ImageStat

from faktura import orient
from faktura.chat import build_content
from faktura.config import SAMPLES_DIR
from faktura.extract import prepare
from faktura.models import NotInvoice, ServiceDown, Unreadable

PHOTOS = ["07_photo_uz", "08_photo_rf", "09_photo_kg"]
# На CI Tesseract обязан быть: иначе проверки молча пропадут.
real_ocr = pytest.mark.skipif(
    not orient.tesseract_ready() and not os.environ.get("CI"), reason="нет Tesseract"
)


def straight(image: Image.Image) -> Image.Image:
    return orient.upright([image])[0]


def photo(name: str) -> Image.Image:
    return Image.open(SAMPLES_DIR / "files" / f"{name}.jpg").convert("RGB")


def jpeg(image: Image.Image) -> bytes:
    out = io.BytesIO()
    image.save(out, "JPEG", quality=90)
    return out.getvalue()


def same(left: Image.Image, right: Image.Image) -> bool:
    if left.size != right.size:
        return False
    small = [image.convert("L").resize((200, 200)) for image in (left, right)]
    return ImageStat.Stat(ImageChops.difference(*small)).mean[0] < 4


@pytest.mark.parametrize("name", PHOTOS)
@pytest.mark.parametrize("turned", [0, 90, 180, 270])
def test_sideways_is_seen_without_ocr(name, turned):
    ink = orient._ink(photo(name).rotate(turned, expand=True), 1000)
    score = orient.sideways_score(ink)
    assert score > orient._SIDEWAYS if turned in (90, 270) else score < orient._UPRIGHT


@real_ocr
@pytest.mark.parametrize("name", PHOTOS)
@pytest.mark.parametrize("turned", [0, 90, 180, 270])
def test_photo_reaches_model_upright(name, turned):
    source = photo(name)
    data, _ = prepare(jpeg(source.rotate(turned, expand=True)), "image/jpeg")
    expected = source.copy()
    expected.thumbnail((2500, 2500))
    assert same(Image.open(io.BytesIO(data)), expected)


@real_ocr
@pytest.mark.parametrize("turned", [90, 180, 270])
def test_tilted_photo(turned):
    tilted = photo("08_photo_rf").rotate(6, expand=True, fillcolor="gray")
    assert same(straight(tilted.rotate(turned, expand=True)), tilted)


@real_ocr
@pytest.mark.parametrize("turned", [90, 180, 270])
def test_scanned_pdf_page(turned, monkeypatch):
    page = pdfium.PdfDocument(SAMPLES_DIR / "files" / "01_rf_sf_22.pdf")[0]
    source = page.render(scale=2).to_pil().convert("RGB")
    out = io.BytesIO()
    source.rotate(turned, expand=True).save(out, "PDF", resolution=144)
    seen = []
    monkeypatch.setattr("faktura.chat._image_part", lambda data: seen.append(data) or {})
    build_content(out.getvalue(), "application/pdf")
    result = Image.open(io.BytesIO(seen[0])).resize(source.size)
    assert same(result, source)


# Дальше Tesseract подменён: проверяются решения, а не распознавание.


def fake_ocr(monkeypatch, *letters):
    answers = iter(letters)
    lock = orient.threading.Lock()

    def read(patch):
        with lock:
            return next(answers)

    monkeypatch.setattr(orient, "ThreadPoolExecutor", _InOrder)
    monkeypatch.setattr(orient, "_letters", read)


class _InOrder:
    def __init__(self, workers): ...
    def __enter__(self):
        return self

    def __exit__(self, *error): ...

    map = staticmethod(map)


@pytest.mark.parametrize("turned, letters", [(0, (90, 9)), (180, (9, 90)), (90, (9, 90))])
def test_turns_to_readable_side(monkeypatch, turned, letters):
    fake_ocr(monkeypatch, *letters)
    source = photo("08_photo_rf")
    assert same(straight(source.rotate(turned, expand=True)), source)


def test_next_patch_decides(monkeypatch):
    fake_ocr(monkeypatch, 12, 13, 80, 5)
    source = photo("08_photo_rf")
    assert same(straight(source), source)


@pytest.mark.parametrize("letters", [(12, 13) * 3, (90, 80) * 3])
def test_unclear_photo_is_refused(monkeypatch, letters):
    fake_ocr(monkeypatch, *letters)
    with pytest.raises(Unreadable, match="Фото повёрнуто") as error:
        prepare(jpeg(photo("08_photo_rf")), "image/jpeg")
    assert "ровное" in str(error.value)


@pytest.mark.parametrize(
    "error, answer",
    [(FileNotFoundError(), Unreadable), (subprocess.TimeoutExpired("tesseract", 20), ServiceDown)],
)
def test_without_tesseract(monkeypatch, error, answer):
    def broken(patch):
        raise error

    monkeypatch.setattr(orient, "_letters", broken)
    source = photo("08_photo_rf")
    assert same(straight(source), source)  # строки идут как надо: читаем, как раньше
    with pytest.raises(answer):
        straight(source.rotate(90, expand=True))


def back_page() -> Image.Image:
    """Оборот листа на скане: тёмная кромка и следы дырокола, слов нет."""
    page = Image.new("RGB", (1000, 1400), "white")
    draw = ImageDraw.Draw(page)
    draw.rectangle((0, 0, 999, 1399), outline="black", width=14)
    draw.ellipse((40, 500, 80, 540), fill="black")
    draw.ellipse((40, 860, 80, 900), fill="black")
    return page


@pytest.mark.parametrize("extra", [back_page(), Image.new("RGB", (800, 1100), "white")])
def test_page_without_words_does_not_block_scan(monkeypatch, extra):
    source = photo("08_photo_rf")
    monkeypatch.setattr(orient, "_straighten", _straighten_with({id(source): (90, 0)}))
    assert orient.upright([source, extra]) == [source, extra]


@pytest.mark.parametrize("turned", [0, 90])
def test_picture_without_words_is_not_an_invoice(monkeypatch, turned):
    """Обычная картинка: просьба повернуть фото здесь сбивает с толку."""
    fake_ocr(monkeypatch, *(3, 0) * 6)
    picture = photo("08_photo_rf").rotate(turned, expand=True)
    with pytest.raises(NotInvoice):
        prepare(jpeg(picture), "image/jpeg")
    with pytest.raises(NotInvoice):
        orient.upright([back_page()])


def test_unreadable_sideways_page_of_a_scan_is_not_skipped(monkeypatch):
    source = photo("08_photo_rf")
    side = source.rotate(90, expand=True)
    monkeypatch.setattr(orient, "_straighten", _straighten_with({id(source): (90, 0)}))
    with pytest.raises(Unreadable, match="повёрнуто"):
        orient.upright([source, side])


def test_slow_tesseract_is_not_a_broken_file(monkeypatch):
    def slow(patch):
        raise subprocess.TimeoutExpired("tesseract", 20)

    monkeypatch.setattr(orient, "_letters", slow)
    with pytest.raises(ServiceDown):
        prepare(jpeg(photo("08_photo_rf").rotate(90, expand=True)), "image/jpeg")


def _straighten_with(letters):
    real = orient._straighten

    def run(page, alone):
        answers = list(letters.get(id(page), (0, 0)))
        orient._letters, saved = lambda patch: answers.pop(0) if answers else 0, orient._letters
        orient.ThreadPoolExecutor, pool = _InOrder, orient.ThreadPoolExecutor
        try:
            return real(page, alone)
        finally:
            orient._letters, orient.ThreadPoolExecutor = saved, pool

    return run


@pytest.mark.parametrize("top", [60, 120, 700])
@pytest.mark.parametrize("tilted", [0, 7])
def test_tilt_with_little_text(top, tilted):
    page = Image.new("L", (1654, 2339), "white")
    draw = ImageDraw.Draw(page)
    for row in range(4):
        for word in range(12):
            left = 120 + word * 110
            draw.rectangle((left, top + row * 50, left + 80, top + row * 50 + 20), fill="black")
    ink = orient._ink(page.rotate(-tilted, expand=True, fillcolor="white"), 1000)
    assert abs(orient._tilt(ink) - tilted) <= 1


def test_letters_counts_only_sure_words(monkeypatch):
    def row(conf, text):
        return "\t".join(["5", *["1"] * 9, conf, text])

    table = "\n".join(
        ["\t".join(["head"] * 12), row("95.1", "Продавец:"), row("20", "мусор"), row("96", "ИП")]
        + [row("-1", ""), "обрыв", row("88", "12\ufffd45")]
    )
    monkeypatch.setenv("GROQ_API_KEY", "secret")
    calls = {}

    def run(command, **options):
        calls.update(options)
        return subprocess.CompletedProcess(command, 0, table.encode())

    monkeypatch.setattr(orient.subprocess, "run", run)
    assert orient._letters(Image.new("L", (50, 20))) == len("Продавец") + 4
    assert "GROQ_API_KEY" not in calls["env"]


@pytest.mark.parametrize("langs, ready", [(b"eng\nosd\n", False), (b"eng\nosd\nrus\n", True)])
def test_ready_needs_russian(monkeypatch, langs, ready):
    done = subprocess.CompletedProcess([], 0, langs)
    monkeypatch.setattr(orient.subprocess, "run", lambda *args, **options: done)
    assert orient.tesseract_ready() is ready


@pytest.mark.parametrize("size", [(1, 1), (30, 2000), (2000, 30), (100, 100)])
def test_tiny_and_narrow_pictures(monkeypatch, size):
    monkeypatch.setattr(orient, "_letters", lambda patch: 0)
    noise = Image.effect_noise(size, 90).convert("RGB")
    try:
        straight(noise)
    except (Unreadable, NotInvoice):
        pass
