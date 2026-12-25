"""Groq без сети: настоящий aiohttp-клиент против локального сервера."""

import io
import json

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from PIL import Image
from reportlab.pdfgen import canvas

from faktura import groq
from faktura.config import SAMPLES_DIR, Settings
from faktura.edits import apply_edit
from faktura.extract import _is_picture, make_reader
from faktura.groq import GroqReader, build_content
from faktura.models import Invoice, LimitReached, NotInvoice, ServiceDown, Unreadable
from faktura.texts import card

PARTY = {"name": "ООО", "inn": "0012045782"}
RAW = {
    "is_invoice": True, "number": "7", "date": "2026-12-23", "seller": PARTY, "buyer": PARTY,
    "currency": "RUB", "lines": [], "total_net": None, "total_vat": None, "total_gross": "5.50",
}  # fmt: skip
PDF = (SAMPLES_DIR / "files/11_bad_total.pdf").read_bytes()
PHOTO = (SAMPLES_DIR / "files/08_photo_rf.jpg").read_bytes()


def ok(raw=RAW, finish="stop"):
    text = raw if isinstance(raw, str) else json.dumps(raw)
    return 200, {
        "choices": [{"message": {"content": text}, "finish_reason": finish}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 3},
    }


@pytest.fixture
async def api():
    """api(ответ, ответ...) -> (reader, список полученных запросов)."""
    servers = []

    async def start(*answers, usage=None):
        got, queue = [], list(answers)

        async def handle(request):
            got.append((request.headers["Authorization"], await request.json()))
            status, body, *wait = queue.pop(0)
            headers = {"retry-after": wait[0] if wait else "0"}
            return web.json_response(body, status=status, headers=headers)

        app = web.Application(client_max_size=50_000_000)
        app.router.add_post("/", handle)
        server = TestServer(app)
        await server.start_server()
        servers.append(server)
        return GroqReader("k", "text-m", "eye-m", usage, str(server.make_url("/"))), got

    yield start
    for server in servers:
        await server.close()


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    async def instant(_):
        pass

    monkeypatch.setattr(groq.asyncio, "sleep", instant)


async def test_pdf_goes_to_text_model_with_strict_schema(api):
    used = []
    reader, got = await api(ok(), usage=lambda a, b: used.append((a, b)))
    invoice = await reader.extract(PDF, "application/pdf")
    assert "Прочитано с фото" not in card(invoice, [], None, demo=False)
    assert str(invoice.total_gross) == "5.50" and used == [(10, 3)]
    auth, body = got[0]
    schema = body["response_format"]["json_schema"]
    assert auth == "Bearer k" and body["model"] == "text-m" and schema["strict"]
    for part in (schema["schema"], *schema["schema"]["$defs"].values()):
        assert part["additionalProperties"] is False
        assert set(part["required"]) == set(part["properties"])
    system, user = body["messages"]
    assert "1 | Стеллаж металлический | шт | 5 | 4 890,00 | 22 %" in user["content"]
    assert "Стеллаж" not in system["content"]


async def test_photo_goes_to_vision_model(api):
    reader, got = await api(ok())
    invoice = await reader.extract(PHOTO, "image/jpeg")
    assert invoice.from_image and "from_image" not in invoice.model_dump_json()
    edited = apply_edit(invoice, "number", "8")
    assert "Прочитано с фото" in card(edited, [], None, demo=False)
    body = got[0][1]
    assert body["model"] == "eye-m"
    assert body["messages"][1]["content"][0]["image_url"]["url"].startswith("data:image/jpeg")


def scan(pages):
    out, picture = io.BytesIO(), io.BytesIO()
    Image.new("RGB", (60, 80), "white").save(picture, "PNG")
    from reportlab.lib.utils import ImageReader

    pdf = canvas.Canvas(out)
    for _ in range(pages):
        pdf.drawImage(ImageReader(picture), 0, 0)
        pdf.showPage()
    pdf.save()
    return out.getvalue()


def test_scanned_pdf_becomes_pictures():
    assert len(build_content(scan(2), "")) == 2
    with pytest.raises(Unreadable, match="скан на 4"):
        build_content(scan(4), "")


async def test_busy_is_retried_then_works(api):
    reader, got = await api((429, {}), (503, {}), ok())
    assert (await reader.extract(PDF, "")).number == "7" and len(got) == 3


@pytest.mark.parametrize(
    ("answers", "error"),
    [
        ([(429, {})] * 51, ServiceDown),  # 75 с ожидания по 1,5 с
        ([(401, {"error": {"code": "invalid_api_key"}})], ServiceDown),
        ([(413, {"error": {"code": "x"}})], Unreadable),
        ([ok("не json"), ok("{}")], ServiceDown),
        ([(400, {"error": {"code": "json_validate_failed"}})] * 2, ServiceDown),
        ([ok(finish="length")], Unreadable),
        ([ok({**RAW, "is_invoice": False})], NotInvoice),
        ([(200, {"choices": []})] * 2, ServiceDown),
    ],
)
async def test_errors(api, answers, error, caplog):
    reader, got = await api(*answers)
    with pytest.raises(error):
        await reader.extract(PDF, "")
    assert len(got) == len(answers) and "Стеллаж" not in caplog.text


async def test_bad_answer_is_asked_again(api):
    reader, _ = await api(ok("{"), ok())
    assert (await reader.extract(PDF, "")).number == "7"


async def test_no_network():
    with pytest.raises(ServiceDown):
        await GroqReader("k", "a", "b", url="http://127.0.0.1:9/").extract(PDF, "")


def test_groq_key_wins_and_turns_demo_off():
    settings = Settings(_env_file=None, GROQ_API_KEY="k", ANTHROPIC_API_KEY="k2")
    reader = make_reader(settings)
    assert isinstance(reader, GroqReader) and reader.text_model == "openai/gpt-oss-120b"
    assert not settings.demo


def test_stamp_does_not_mix_with_rows():
    text = build_content((SAMPLES_DIR / "files/10_multipage_rf.pdf").read_bytes(), "")
    numbers = [line.split(" | ")[0] for line in text.splitlines() if line.count(" | ") == 7]
    assert [n for n in numbers if n.isdigit()] == [str(n) for n in range(1, 35)]
    assert "15 | Затирка для швов серая | кг | 24,600 | 168,00 | 22 % | 909,22 | 5 042,02" in text
    assert "Всего к оплате, RUB: | 546 181,87" in text


def test_scan_is_marked_as_picture():
    assert _is_picture(PHOTO) and _is_picture(scan(1)) and not _is_picture(PDF)


def limit(message="Rate limit reached on tokens per minute (TPM): Limit 8000", wait="600"):
    return 429, {"error": {"message": message, "code": "rate_limit_exceeded"}}, wait


DAILY = "Rate limit reached for model `m` on tokens per day (TPD): Limit 200000, Used 199900"


@pytest.mark.parametrize(("data", "mime", "photo"), [
    (PDF, "application/pdf", False), (PHOTO, "image/jpeg", True),
])  # fmt: skip
async def test_daily_limit_is_told_apart(api, data, mime, photo, caplog):
    reader, got = await api(limit(DAILY))
    with pytest.raises(LimitReached) as error:
        await reader.extract(data, mime)
    assert (error.value.daily, error.value.photo) == (True, photo)
    assert len(got) == 1  # сутки не ждём
    assert "Used" not in caplog.text


async def test_minute_limit_is_not_called_daily(api):
    reader, _ = await api(*[limit(wait="0")] * 51)
    with pytest.raises(LimitReached) as error:
        await reader.extract(PDF, "application/pdf")
    assert not error.value.daily


async def test_overload_is_not_a_limit(api):
    reader, _ = await api(*[(503, {})] * 51)
    with pytest.raises(ServiceDown) as error:
        await reader.extract(PDF, "application/pdf")
    assert not isinstance(error.value, LimitReached)


def test_service_line_shows_only_name_and_sum():
    line = {"name": "Консультация", "total": "12000"}
    invoice = Invoice(lines=[line, {**line, "qty": "2"}, {**line, "vat_rate": "20", "vat": "2000"}])
    text = card(invoice, [], None, False)
    assert "1. Консультация: 12\u00a0000,00\n" in text
    assert "2. Консультация: 2 ед. × не указано, всего" in text  # количество напечатано: видно
    assert "3. Консультация: 12\u00a0000,00\n" in text
