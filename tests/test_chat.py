"""Модели без сети: настоящий aiohttp-клиент против локального сервера."""

import asyncio
import base64
import io
import json
import threading
import time
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from PIL import Image
from reportlab.pdfgen import canvas

from faktura import chat
from faktura.chat import ChatReader, Step, bind_printed, build_content, make_steps
from faktura.config import SAMPLES_DIR, Settings
from faktura.edits import apply_edit
from faktura.extract import RawDoc, _is_picture, make_reader, to_invoice
from faktura.models import Invoice, LimitReached, NotInvoice, ServiceDown, Unreadable
from faktura.texts import card
from faktura.validate import validate

PARTY = {"name": "ООО", "inn": "0012045782"}
RAW = {
    "is_invoice": True, "number": "7", "date": "2026-12-23", "seller": PARTY, "buyer": PARTY,
    "currency": "RUB", "total_net": None, "total_vat": None, "total_gross": "5.50",
    "lines": [
        {"name": "Стол"}
        | dict.fromkeys(("unit", "qty", "price", "vat_rate", "vat", "total")),
    ],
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

    async def start(*answers, usage=None, steps=None):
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
        url = str(server.make_url("/"))
        text, photo = steps or ([("groq", "text-m")], [("groq", "eye-m")])
        text, photo = ([Step(who, model, "k", url) for who, model in q] for q in (text, photo))
        return ChatReader(text, photo, usage), got

    yield start
    for server in servers:
        await server.close()


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    async def instant(_):
        pass

    monkeypatch.setattr(chat.asyncio, "sleep", instant)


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
        await ChatReader([Step("groq", "a", "k", "http://127.0.0.1:9/")], []).extract(PDF, "")
    with pytest.raises(ServiceDown):
        await ChatReader([Step("local", "a", "", "http://127.0.0.1:9/")], []).extract(PDF, "")


def models(**keys):
    text, photo = make_steps(Settings(_env_file=None, **keys))
    return [s.model for s in text], [s.model for s in photo]


def test_queue_order_and_models_without_sight(monkeypatch):
    for name in ("GEMINI_API_KEY", "GROQ_API_KEY", "ZAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    gemini = ["gemini-3.8-flash", "gemini-3.6-flash", "gemini-4-hydrogen"]
    text, photo = models(ZAI_API_KEY="z", GROQ_API_KEY="q", GEMINI_API_KEY="g")
    assert text == ["openai/gpt-oss-120b", *gemini, "glm-4.7-flash", "glm-4.5-flash"]
    assert photo == ["qwen/qwen3.8-27b", *gemini, "glm-4.6v-flash"]
    assert models(GROQ_API_KEY="q") == (["openai/gpt-oss-120b"], ["qwen/qwen3.8-27b"])
    settings = Settings(_env_file=None, ZAI_API_KEY="z", ANTHROPIC_API_KEY="k2")
    assert isinstance(make_reader(settings), ChatReader) and not settings.demo
    assert "secret" not in repr(Step("zai", "m", "secret"))


GEMINIS = [("gemini", "g1"), ("gemini", "g2"), ("gemini", "g3"), ("groq", "q1")]
QUEUE = [("gemini", "g1"), ("groq", "q1"), ("zai", "z1")]
GEMINI_DAY = 429, [{"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "details": [
    {"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}, {"retryDelay": "34s"},
]}}]  # fmt: skip


def asked(got):
    return [body["model"] for _, body in got]


@pytest.mark.parametrize(
    "refusal", [GEMINI_DAY, (429, {}), (503, {}), (401, {}), (404, {}), (400, {}), (413, {})]
)
async def test_next_model_reads_when_one_refuses(api, refusal):
    many = [refusal] * (2 if refusal[0] == 400 else 1)
    reader, got = await api(*many, ok(), steps=(QUEUE, QUEUE))
    assert (await reader.extract(PDF, "")).number == "7"
    assert asked(got) == ["g1"] * len(many) + ["q1"]


async def test_exhausted_model_is_skipped_for_the_next_document(api):
    reader, got = await api(GEMINI_DAY, ok(), ok(), steps=(QUEUE, QUEUE))
    await reader.extract(PDF, "")
    await reader.extract(PHOTO, "image/jpeg")
    assert asked(got) == ["g1", "q1", "q1"]


async def test_all_limits_reached(api):
    broke = 429, {"error": {"code": "1113", "message": "Insufficient balance or no resource"}}
    reader, got = await api(GEMINI_DAY, limit(DAILY), broke, steps=(QUEUE, QUEUE))
    with pytest.raises(LimitReached) as error:
        await reader.extract(PHOTO, "image/jpeg")
    assert error.value.daily and error.value.photo and len(got) == 3
    with pytest.raises(LimitReached):
        await reader.extract(PDF, "")
    assert len(got) == 3  # все на паузе: лишних запросов нет


@pytest.mark.parametrize("other", [(401, {}), (404, {})])
async def test_tomorrow_only_if_every_model_is_out_for_the_day(api, other):
    """Gemini на паузе 5 минут, у Groq кончились сутки: ответ может быть уже через 5 минут."""
    reader, _ = await api(other, limit(DAILY), steps=(QUEUE[:2], QUEUE[:2]))
    for _ in range(2):  # и сразу, и для следующего документа
        with pytest.raises(LimitReached) as error:
            await reader.extract(PHOTO, "image/jpeg")
        assert not error.value.daily


async def test_models_that_misread_do_not_hide_the_daily_limit(api):
    reader, _ = await api(limit(DAILY), ok("x"), ok("x"), steps=([], QUEUE[1:]))
    with pytest.raises(LimitReached) as error:
        await reader.extract(PHOTO, "image/jpeg")
    assert error.value.daily


@pytest.mark.parametrize("behaviour", ["hang", "nonsense", "busy"])
@pytest.mark.parametrize("groq_first", [True, False])
async def test_photo_never_takes_more_than_a_minute(api, monkeypatch, behaviour, groq_first):
    clock = [0.0]
    monkeypatch.setattr(chat.time, "monotonic", lambda: clock[0])
    reader, _ = await api(steps=([], REAL if groq_first else FULL))

    async def post(step, body, timeout):
        assert timeout >= chat.MIN_TIME
        if behaviour == "hang":
            clock[0] += timeout
            raise asyncio.TimeoutError
        clock[0] += min(timeout, 9)
        return (*(ok("нет") if behaviour == "nonsense" else (503, {})), 0.0)

    async def sleep(seconds):
        clock[0] += seconds

    monkeypatch.setattr(reader, "_post", post)
    monkeypatch.setattr(chat.asyncio, "sleep", sleep)
    with pytest.raises(ServiceDown):
        await reader.extract(PHOTO, "image/jpeg")
    assert 25 < clock[0] <= 60


async def test_photo_gives_gemini_forty_seconds_then_groq(api, monkeypatch):
    clock, limits = [0.0], []
    monkeypatch.setattr(chat.time, "monotonic", lambda: clock[0])
    reader, _ = await api(steps=([], GEMINIS))

    async def post(step, body, timeout):
        limits.append((step.model, timeout))
        if step.provider == "gemini":
            clock[0] += timeout
            raise asyncio.TimeoutError
        return (*ok(), 0.0)

    monkeypatch.setattr(reader, "_post", post)
    assert (await reader.extract(PHOTO, "image/jpeg")).number == "7"
    assert limits == [("g1", 20), ("g2", 20), ("q1", 20)]


async def timeline(api, monkeypatch, steps, content, answers, start=0.0):
    """answers: модель -> [(секунд, ответ)]. Ответ None = молчит. Возвращает [(начало, модель)]."""
    clock, log = [0.0], []
    monkeypatch.setattr(chat.time, "monotonic", lambda: clock[0])
    reader, _ = await api(steps=(steps, steps))

    async def post(step, body, timeout):
        log.append((clock[0], step.model))
        queue = answers[step.model]
        seconds, answer = queue.pop(0) if len(queue) > 1 else queue[0]
        clock[0] += min(seconds, timeout)
        if answer is None or seconds > timeout:
            raise asyncio.TimeoutError
        return (*answer, 0.0)

    async def sleep(seconds):
        assert seconds >= 0
        clock[0] += seconds

    def build(*_):
        clock[0] += start
        return content

    monkeypatch.setattr(reader, "_post", post)
    monkeypatch.setattr(chat.asyncio, "sleep", sleep)
    monkeypatch.setattr(chat, "build_content", build)
    assert (await reader.extract(b"", "")).number == "7"
    return log


HANG, FULL = [(999, None)], [*GEMINIS, ("zai", "z1")]
REAL = [("groq", "q1"), *GEMINIS[:3], ("zai", "z1")]  # порядок из make_steps


@pytest.mark.parametrize("content, moved", [([], 15), ("x" * 50, 30)])
async def test_silent_groq_gives_way_to_gemini(api, monkeypatch, content, moved):
    answers = {"q1": HANG, "g1": [(12, ok())]}
    log = await timeline(api, monkeypatch, REAL, content, answers)
    assert log == [(0, "q1"), (moved, "g1")]


async def test_silent_groq_is_left_alone_for_the_next_photo(api, monkeypatch):
    """Часы дробные: предел бывает на волосок меньше 15 с, и это всё равно поломка."""
    clock, log = [0.0], []
    reader, _ = await api(steps=([], REAL))

    async def post(step, body, timeout):
        log.append(step.model)
        if step.provider == "groq":
            clock[0] += timeout
            raise asyncio.TimeoutError
        return (*ok(), 0.0)

    def build(*_):
        clock[0] += 0.1
        return []

    def tick():
        clock[0] += 1e-6
        return clock[0]

    monkeypatch.setattr(chat.time, "monotonic", tick)
    monkeypatch.setattr(reader, "_post", post)
    monkeypatch.setattr(chat, "build_content", build)
    for _ in range(2):
        await reader.extract(b"", "")
    assert log == ["q1", "g1", "g1"]


async def test_silent_groq_and_gemini_leave_time_for_zai(api, monkeypatch):
    answers = {"q1": HANG, "g1": HANG, "g2": HANG, "z1": [(8, ok())]}
    log = await timeline(api, monkeypatch, REAL, [], answers)
    assert log == [(0, "q1"), (15, "g1"), (35, "g2"), (50, "z1")]


async def test_twenty_seconds_cover_both_tries(api, monkeypatch):
    answers = {"g1": HANG, "g2": [(18, ok("мусор"))], "q1": [(2, ok())]}
    log = await timeline(api, monkeypatch, FULL, [], answers)
    assert log == [(0, "g1"), (20, "g2"), (38, "q1")]


async def test_gemini_does_not_take_the_time_of_a_briefly_busy_groq(api, monkeypatch):
    answers = {"g1": HANG, "g2": HANG, "q1": [(0, (503, {})), (2, ok())], "z1": [(0, (503, {}))]}
    log = await timeline(api, monkeypatch, FULL, [], answers)
    assert log[-1] == (41.5, "q1") and "g3" not in dict((m, t) for t, m in log)


async def test_gemini_works_while_groq_waits_out_its_minute(api, monkeypatch):
    minute = 429, {"error": {"details": [{"retryDelay": "12s"}]}}
    answers = {"g1": HANG, "g2": HANG, "g3": HANG, "q1": [(0, minute), (1, ok())]}
    log = await timeline(api, monkeypatch, GEMINIS, "x" * 50, answers)
    assert log[2] == (30, "q1") and log[-1] == (42.5, "q1")
    assert log[3][1].startswith("g") and log[3][0] < 32  # не простаивает, пока Groq занят


async def test_slow_photo_preparation_leaves_time_for_groq(api, monkeypatch):
    answers = {"g1": HANG, "g2": HANG, "q1": [(2, ok())]}
    log = await timeline(api, monkeypatch, GEMINIS, [], answers, start=25)
    assert log[-1] == (50, "q1")


async def test_own_model_gets_all_the_time_there_is(api, monkeypatch):
    seen = []
    reader, _ = await api(steps=([], [("local", "own")]))
    reader.photo_time = 300

    async def post(step, body, timeout):
        seen.append(timeout)
        return (*ok(), 0.0)

    monkeypatch.setattr(reader, "_post", post)
    await reader.extract(PHOTO, "image/jpeg")
    assert seen[0] > 250


async def test_slow_preparation_counts_as_waiting(api, monkeypatch):
    reader, got = await api(ok())
    reader.photo_time = 0.05
    monkeypatch.setattr(chat, "build_content", lambda *_: threading.Event().wait(0.5))
    with pytest.raises(ServiceDown):
        await reader.extract(PHOTO, "image/jpeg")
    assert not got


async def test_glm_nulls_and_bare_numbers_are_accepted(api):
    """Так GLM отвечает на картинку, которая не документ: раньше ответ отбрасывался."""
    no = {**dict.fromkeys(RAW), "is_invoice": False, "lines": []}
    reader, got = await api(ok(no), steps=([], [("zai", "z1")]))
    with pytest.raises(NotInvoice):
        await reader.extract(PHOTO, "image/jpeg")
    assert len(got) == 1
    line = '{"name": "Болт", "qty": 1.10, "price": 5, "extra": 1}'
    answer = '{"is_invoice": true, "number": 7, "seller": null, "lines": [' + line + ", null]}"
    reader, _ = await api(ok(answer), steps=([], [("zai", "z1")]))
    invoice = await reader.extract(PHOTO, "image/jpeg")
    assert (invoice.number, invoice.seller.name, len(invoice.lines)) == ("7", None, 1)
    assert str(invoice.lines[0].qty) == "1.10" and invoice.lines[0].total is None


@pytest.mark.parametrize("bad", [
    '{"is_invoice": true, "lines": [["y", "1"]]}', '{"is_invoice": true, "lines": "none"}',
    '{"is_invoice": true, "lines": [], "seller": "ООО"}',
    '{"is_invoice": true, "lines": [], "total_gross": {"value": "5"}}',
    '{"is_invoice": true, "lines": [{"qty": true}]}',
    '{"$defs": {}}', '{"is_invoice": "yes", "lines": []}', '{"is_invoice": true}', "[]", "",
    json.dumps(chat._EXAMPLE), '{"a":' * 5000 + "1" + "}" * 5000,
])  # fmt: skip
def test_not_an_answer(bad):
    with pytest.raises(ValueError):
        chat._parse(bad)


LOCAL_ENV = {"LOCAL_BASE_URL": "http://gpu:8000/v1/", "LOCAL_MODEL": "qwen-vl"}
OUTSIDE = {"GEMINI_API_KEY": "g", "GROQ_API_KEY": "q", "ZAI_API_KEY": "z", "ANTHROPIC_API_KEY": "a"}


def test_own_model_turns_off_every_outside_service():
    settings = Settings(_env_file=None, **LOCAL_ENV, **OUTSIDE)
    text, photo = make_steps(settings)
    assert text == photo == [Step("local", "qwen-vl", "", "http://gpu:8000/v1/chat/completions")]
    assert not settings.demo and isinstance(make_reader(settings), ChatReader)
    assert not Settings(_env_file=None, **LOCAL_ENV).demo


@pytest.mark.parametrize("broken", [
    {"LOCAL_BASE_URL": "http://gpu:8000/v1"}, {"LOCAL_MODEL": "m"}, {"LOCAL_API_KEY": "k"},
    {"LOCAL_BASE_URL": "gpu:8000", "LOCAL_MODEL": "m"},
    {"LOCAL_BASE_URL": " ", "LOCAL_MODEL": "m"},
    {"LOCAL_BASE_URL": "http://u:p@gpu/v1", "LOCAL_MODEL": "m"},
])  # fmt: skip
def test_half_filled_own_model_stops_the_bot(broken):
    """Молча перейти на внешний сервис нельзя: документы ушли бы наружу."""
    with pytest.raises(ValueError, match="LOCAL_BASE_URL") as error:
        Settings(_env_file=None, **{**OUTSIDE, "GROQ_API_KEY": "secret-key"}, **broken)
    assert "secret-key" not in str(error.value)


LOCAL = [("local", "own")]


@pytest.mark.parametrize(("data", "status"), [(PDF, 400), (PHOTO, 422)])
async def test_own_model_request(api, data, status):
    reader, got = await api((status, {}), ok(), steps=(LOCAL, LOCAL))
    assert (await reader.extract(data, "")).number == "7"
    first, second = (body for _, body in got)
    assert first["response_format"] == {"type": "json_object"}
    assert "$defs" in first["messages"][0]["content"]
    assert "response_format" not in second and "reasoning_effort" not in second


def without_numbers(**changes):
    line = {"name": "Стол", "unit": "шт", "vat_rate": "12"}
    line |= dict.fromkeys(("qty", "price", "vat", "total"), "")
    totals = dict.fromkeys(("total_net", "total_vat", "total_gross"), "")
    return ok(json.dumps(RAW | {"lines": [line]} | totals | changes))


@pytest.mark.parametrize("data", [PDF, PHOTO])
@pytest.mark.parametrize("blank", ["", " ", None])
async def test_answer_without_any_number_is_asked_again(api, data, blank):
    """qwen3.5:9b со строгой схемой оставляла пустыми все количества и суммы."""
    reader, got = await api(without_numbers(total_net=blank), ok(), steps=(LOCAL, LOCAL))
    assert str((await reader.extract(data, "")).total_gross) == "5.50" and len(got) == 2


async def test_document_without_numbers_is_not_shown_as_read(api):
    reader, got = await api(without_numbers(), without_numbers(), steps=(LOCAL, LOCAL))
    with pytest.raises(Unreadable, match="суммы"):  # сервис работает, дело в документе
        await reader.extract(PDF, "")
    assert len(got) == 2


@pytest.mark.parametrize("found", [
    {"total_gross": "5.50"}, {"total_gross": "0"}, {"total_net": 5},
    {"lines": [{"name": "Стол", "qty": "3"}]},
])  # fmt: skip
async def test_one_number_is_enough(api, found):
    reader, got = await api(without_numbers(**found), steps=(LOCAL, LOCAL))
    assert (await reader.extract(PDF, "")).number == "7" and len(got) == 1


async def test_not_invoice_needs_no_numbers(api):
    reader, got = await api(without_numbers(is_invoice=False), steps=(LOCAL, LOCAL))
    with pytest.raises(NotInvoice):
        await reader.extract(PDF, "")
    assert len(got) == 1


async def test_next_model_reads_what_the_first_left_empty(api):
    queue = [("groq", "g1"), ("zai", "z1")]
    reader, got = await api(without_numbers(), without_numbers(), ok(), steps=(queue, queue))
    assert (await reader.extract(PDF, "")).number == "7" and len(got) == 3


async def test_own_model_failure_never_goes_outside(api, monkeypatch):
    monkeypatch.setattr(chat, "URLS", {})
    redirect = 307, {}
    reader, got = await api(redirect, ok(), steps=(LOCAL, LOCAL))
    with pytest.raises(ServiceDown):
        await reader.extract(PDF, "")
    assert (await reader.extract(PDF, "")).number == "7" and len(got) == 2  # без паузы


async def test_fenced_json_and_provider_fields(api):
    fenced = ok("```json\n" + json.dumps(RAW) + "\n```")
    reader, got = await api((401, {}), (401, {}), fenced, steps=(QUEUE, QUEUE))
    assert (await reader.extract(PDF, "")).number == "7"
    gemini, groq, zai = (body for _, body in got)
    assert gemini["reasoning_effort"] == "low" and "temperature" not in gemini
    assert groq["response_format"]["type"] == "json_schema"
    assert zai["thinking"] == {"type": "disabled"} and "response_format" not in zai


async def test_glm_gets_an_example_instead_of_schema(api):
    """GLM иногда возвращала саму JSON Schema вместо данных."""
    reader, got = await api(ok(), steps=([("zai", "z1")], []))
    await reader.extract(PDF, "")
    system = got[0][1]["messages"][0]["content"]
    example = json.loads(system[system.index('{"is_invoice"') :])
    RawDoc.model_validate(example)
    assert "$defs" not in system


async def test_glm_photo_gets_the_example_on_second_try(api):
    reader, got = await api(ok('{"$defs": {}}'), ok(), steps=([], [("zai", "z1")]))
    assert (await reader.extract(PHOTO, "image/jpeg")).number == "7"
    first, second = (body["messages"][0]["content"] for _, body in got)
    assert "$defs" in first and "$defs" not in second


async def test_zai_overload_is_not_a_limit(api):
    busy = 429, {"error": {"code": "1305", "message": "The service may be temporarily overloaded"}}
    reader, _ = await api(*[busy] * 51, steps=([("zai", "z1")], []))
    with pytest.raises(ServiceDown) as error:
        await reader.extract(PDF, "")
    assert not isinstance(error.value, LimitReached)


async def test_hanging_provider_gives_way_to_the_next_one(api, monkeypatch):
    """Бесплатный Gemini может молчать минутами: на все его модели один общий запас времени."""
    clock, limits = [0.0], []
    monkeypatch.setattr(chat.time, "monotonic", lambda: clock[0])
    reader, _ = await api(steps=(GEMINIS, []))

    async def post(step, body, timeout):
        limits.append((step.model, timeout))
        if step.provider == "gemini":
            clock[0] += timeout
            raise chat.asyncio.TimeoutError
        return (*ok(), 0.0)

    monkeypatch.setattr(reader, "_post", post)
    assert (await reader.extract(PDF, "")).number == "7"
    assert limits == [("g1", 20), ("g2", 10), ("q1", 120)]


async def test_last_provider_is_not_hurried(api, monkeypatch):
    limits = []
    reader, _ = await api((401, {}), ok(), steps=([("groq", "q1"), ("gemini", "g1")], []))
    real = reader._post

    async def post(step, body, timeout):
        limits.append(timeout)
        return await real(step, body, timeout)

    monkeypatch.setattr(reader, "_post", post)
    await reader.extract(PDF, "")
    assert limits == pytest.approx([30, 120], abs=1)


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


def raw_doc(**kw):
    line = {"name": "Лом", "unit": "т", "qty": "1", "price": "5", "vat_rate": None, "vat": None}
    return RawDoc.model_validate({**RAW, "lines": [{**line, "total": None}], **kw})


UPD = """ИНН/КПП продавца: | 3600000000/360000000 | ИНН/КПП покупателя: | 3664063243/366201001
[А] | [1] | [2а] | [5] | [9]
[1] 1 | [2а] т | [5] 535 808,00 | [8] --- | [9] ---
[1] Всего к оплате (9) | [5] 535 808,00 | [7] Х | [9] ---"""


def test_inn_and_dashed_total_come_from_the_page():
    fixed = bind_printed(raw_doc(total_gross=None), UPD)
    assert (fixed.seller.inn, fixed.buyer.inn) == ("3600000000", "3664063243")
    assert fixed.total_gross == fixed.lines[0].total == "535808.00"
    printed = bind_printed(raw_doc(total_gross="7"), UPD.replace("[9] ---", "[9] 642 969,60"))
    assert printed.total_gross == "7" and printed.lines[0].total == "642969.60"


def test_torg_inn_and_doubtful_labels():
    torg = """Поставщик | ООО "Абрис", ИНН 6729017878, р/с 1 в банке, ИНН 7707083893
Плательщик | ООО "Б", ИНН 3664063243"""
    fixed = bind_printed(raw_doc(), torg)
    assert (fixed.seller.inn, fixed.buyer.inn) == ("6729017878", "3664063243")
    two = "ИНН продавца 3600000000\nИНН продавца 6729017878"
    assert bind_printed(raw_doc(), two).seller.inn == PARTY["inn"]


FOREIGN = Path(__file__).parent / "pdf_local"  # чужие документы, в репозиторий не входят


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("upd_703", ["3600000000", "3664063243", "535808.00", "ВОРОНЕЖ-ВТОРМЕТ"]),
        ("upd_22_moysklad", ["7708123886", "7708129850", "Камнерезный станок DIAM SK-800 |"]),
        ("torg12_altpack", ["5029202226", "5029096223", "Поставщик | Общество с огр"]),
        ("torg12_abris", ["6729017878", 'Поставщик | ООО "Абрис"']),
    ],
)
def test_real_documents(name, expected):
    path = FOREIGN / f"{name}.pdf"
    if not path.exists():
        pytest.skip("нет файла")
    text = build_content(path.read_bytes(), "application/pdf")
    fixed = bind_printed(raw_doc(total_gross=None), text)
    seen = f"{fixed.seller.inn} {fixed.buyer.inn} {fixed.total_gross} {fixed.lines[0].total} {text}"
    assert fixed.seller.inn == expected[0]
    assert all(part in seen for part in expected)


@pytest.mark.parametrize(
    ("row", "read", "result"),
    [
        (
            "[1] 1 | [2] Форма прямоуг.145х120",
            "Форма прямоугольная 145х120",
            "Форма прямоуг.145х120",
        ),  # noqa: E501
        ("[1] 1 | [1а] Станок SK-800 | [2] 796", "Станок SK800", "Станок SK-800"),
        ("[1] 1 | [2] Форма алюминиевая", "Форма алюминиевая 145х120", "Форма алюминиевая 145х120"),
        ("[1] 1 | [2] Болт", "Гайка", "Гайка"),
        ("[1] Лом чёрный | [2] 168", "Лом черный", "Лом черный"),
    ],
)
def test_item_name_is_taken_as_printed(row, read, result):
    raw = raw_doc()
    raw.lines[0].name = read
    assert bind_printed(raw, row).lines[0].name == result


def test_roubles_on_the_page_fill_the_currency():
    assert bind_printed(raw_doc(currency=None), "Цена, руб. коп.").currency == "RUB"
    assert bind_printed(raw_doc(currency=None), "Белорусский рубль").currency is None
    assert bind_printed(raw_doc(currency="KGS"), "рублей").currency == "KGS"


def test_torg_number_comes_from_the_page():
    row = "ТОВАРНАЯ НАКЛАДНАЯ | 2 | 01.09.2025 | _ | дата"
    assert bind_printed(raw_doc(number="25"), row).number == "2"
    assert bind_printed(raw_doc(), "ТОВАРНАЯ НАКЛАДНАЯ | _ | дата").number == "7"


def numbers(line):
    return line.unit, line.qty, line.price, line.vat_rate, line.vat, line.total


def test_line_numbers_come_from_the_form_columns():
    """Модель принимала код единицы 796 за количество, а «10 000» выше строки не видела."""
    wrong = raw_doc().lines[0].model_dump() | {"unit": "796", "qty": "796", "total": "1"}
    torg = """ТОВАРНАЯ НАКЛАДНАЯ | 2 | 01.09.2025
[1] | [2] | [4] | [5] | [10] | [11] | [13] | [14] | [15]
[1] 1 | [2] Лом | [4] шт | [5] 796 | [10] 2,000 | [11] 25 000,00 | [13] 20% | [14] 1,00 | [15] 6,00
Итого | [10] 2,000 | [11] Х | [15] 6,00"""
    line = bind_printed(raw_doc(lines=[wrong]), torg).lines[0]
    assert numbers(line) == ("шт", "2.000", "25000.00", "20", "1.00", "6.00")
    upd = """[1] | [1а] | [2] | [2а] | [3] | [4] | [5] | [7] | [8] | [9]
[4] 10 000 | [5] 100 000 | [8] 22 000 | [9] 122 000
[1] 1 | [1а] Лом | [2] 796 | [2а] шт | [3] 10 | [7] 22%
Всего к оплате (9) | [5] 100 000 | [8] 22 000 | [9] 122 000"""
    line = bind_printed(raw_doc(lines=[wrong]), upd).lines[0]
    assert numbers(line) == ("шт", "10", "10000", "22", "22000", "122000")
    # Строк в ответе и в бланке не поровну: чьи это числа, неизвестно.
    assert bind_printed(raw_doc(lines=[wrong] * 2), upd).lines[0].qty == "796"


def test_invented_quantity_is_dropped():
    row = "[1] 1 | [1а] Лом | [2а] | [5] 45 000,00 | [8] 9 900,00 | [9] 54 900,00"
    made_up = raw_doc().lines[0].model_dump() | {"qty": "45", "price": "1000", "unit": None}
    line = bind_printed(raw_doc(lines=[made_up]), row).lines[0]
    assert (line.qty, line.price, line.total) == (None, None, "54900.00")
    # Число напечатано, но попало не в свою графу: решает модель.
    assert bind_printed(raw_doc(lines=[made_up]), f"{row}\n45 | 1000").lines[0].qty == "45"


HEAD = "[1] | [1а] | [2] | [2а] | [3] | [4] | [5] | [7] | [8] | [9]\n"


def upd_line(text, name="Лом", **read):
    line = dict.fromkeys(chat._LINE) | {"name": name, "unit": "шт"}
    return bind_printed(raw_doc(lines=[line | read]), HEAD + text).lines[0]


def test_amount_split_between_rows_is_left_to_the_model():
    text = """[8] 2 633 | [9] 14 603
[1] 1 | [1а] Лом | [2а] шт | [3] 2 | [8] 400,00 | [9] 400,00"""
    line = upd_line(text, qty="2", vat="2633400.00", total="14603400.00")
    assert (line.qty, line.vat, line.total) == ("2", "2633400.00", "14603400.00")


@pytest.mark.parametrize("label", ["[1а] Всего", "[1б] Всего", "[2а] Всего", "[1] Итого", "Всего"])
def test_document_total_is_not_taken_for_a_line(label):
    text = f"""[1] 1 | [1а] Лом | [2а] шт | [3] 1
{label} к оплате (9) | [5] 100,00 | [8] 22,00 | [9] 122,00"""
    line = upd_line(text, qty="1")
    assert (line.vat, line.total) == (None, None)


def test_item_named_total_keeps_its_numbers():
    text = "[1] 1 | [1а] Крем Всего | [2а] шт | [3] 2 | [9] 122,00"
    line = upd_line(text, "Крем Всего", total="1")
    assert (line.qty, line.total) == ("2", "122.00")


@pytest.mark.parametrize("glued", ["10  5 000,00", "10 5 000,00", "10  500,00"])
def test_two_numbers_in_one_cell_are_left_to_the_model(glued):
    text = f"[1] 1 | [1а] Лом | [2а] шт | [4] {glued} | [9] 50 000,00"
    line = upd_line(text, qty="10", price="5000.00", total="1")
    assert (line.qty, line.price, line.total) == ("10", "5000.00", "50000.00")


def test_amount_between_two_items_is_left_to_the_model():
    text = """[1] 1 | [1а] Стол | [2а] шт | [3] 1
[8] 20,00 | [9] 120,00
[1] 2 | [1а] Подарок | [2а] шт | [3] 1"""
    line = {"unit": "шт", "qty": "1", "price": None, "vat_rate": None, "vat": None}
    lines = [line | {"name": "Стол", "total": "120.00"}, line | {"name": "Подарок", "total": None}]
    fixed = bind_printed(raw_doc(lines=lines), HEAD + text).lines
    assert [x.total for x in fixed] == ["120.00", None]


def test_lines_in_another_order_keep_their_numbers():
    text = "\n".join(
        f"[1] {no} | [1а] {name} | [2а] шт | [3] {no} | [9] {no}00,00"
        for no, name in enumerate(("Стол", "Стул", "Шкаф"), 1)
    )
    line = {"unit": "шт", "price": None, "vat_rate": None, "vat": None}
    lines = [
        line | {"name": name, "qty": str(no), "total": f"{no}00"}
        for name, no in (("Стол", 1), ("Шкаф", 3), ("Стул", 2))
    ]
    fixed = bind_printed(raw_doc(lines=lines), HEAD + text).lines
    assert [(x.name, x.qty, x.total) for x in fixed] == [
        ("Стол", "1", "100"), ("Шкаф", "3", "300"), ("Стул", "2", "200"),
    ]  # fmt: skip


@pytest.mark.parametrize(
    ("read", "shown"),
    [
        ('ООО "Весна", 125047, г. Москва, тел. 1', 'ООО "Весна"'),
        ('ООО "Абрис", ИНН 6729017878', 'ООО "Абрис"'),
        ("ООО «А», г. Орёл", "ООО «А»"),
        ("ООО «Торговый дом «Весна», 125047, г. Орёл", "ООО «Торговый дом «Весна»"),
        ("ООО «Торговый дом, г. Тула»", "ООО «Торговый дом, г. Тула»"),
        ('ООО "Дом, г. Тула", г. Тула', 'ООО "Дом, г. Тула"'),
        ("125047, г. Москва, ООО «Весна»", "125047, г. Москва, ООО «Весна»"),
        ("ООО «Дом», ООО «Дом»", "ООО «Дом», ООО «Дом»"),
        (None, None),
    ],
)
def test_party_name_has_no_address(read, shown):
    raw = raw_doc(seller={"name": read, "inn": None})
    assert to_invoice(raw).seller.name == shown


def test_date_absent_from_the_page_is_dropped():
    blank = "Счет-фактура N 22 от | 26.12.2011"
    assert bind_printed(raw_doc(date="2026-12-04"), blank).date is None
    for page in ("от 04.12.2026", "4 декабря 2 026 г.", "от 04.12.26 г."):
        assert bind_printed(raw_doc(date="2026-12-04"), page).date == "2026-12-04"
    assert bind_printed(raw_doc(date=None), "2026").date is None


TRACED = """[1] 1 | [1а] Станок | [2а] шт | [5] 100,00 | [9] 122,00 | [12] 111 | [13] 50
[12] 111 | [12а] шт | [13] 100
[1] 2 | [1а] Пила | [2а] шт | [5] 10,00 | [9] 12,20
[2а] Всего к оплате (9) | [5] 110,00 | [9] 134,20"""


def test_wrapped_rows_do_not_become_items():
    base = raw_doc().lines[0].model_dump()
    rows = [("Станок", "122.00"), ("Станок", "61.00"), (None, None), ("Пила", "12.20")]
    lines = [{**base, "name": name, "total": total} for name, total in rows]
    fixed = bind_printed(raw_doc(lines=lines, total_gross="134.20"), TRACED)
    assert [(line.name, line.total) for line in fixed.lines] == [rows[0], rows[3]]
    # Итог не сходится: возможно, номера строк прочитались не все. Ничего не убираем.
    assert len(bind_printed(raw_doc(lines=lines, total_gross="195.20"), TRACED).lines) == 4


PDFS = sorted((SAMPLES_DIR / "files").glob("*.pdf"))


@pytest.mark.parametrize("path", PDFS, ids=lambda p: p.stem)
def test_binding_does_not_spoil_correct_answers(path):
    items = json.loads((SAMPLES_DIR / "manifest.json").read_text("utf-8"))
    expected = next(i["expected"] for i in items if i["file"].endswith(path.name))
    if expected is None:
        return
    right = json.loads((SAMPLES_DIR / expected).read_text("utf-8"))
    raw = RawDoc.model_validate({"is_invoice": True, **right})
    text = build_content(path.read_bytes(), "application/pdf")
    assert bind_printed(raw, text) == raw


NO_LINES = RAW | {"lines": []}


@pytest.mark.parametrize("data", [PDF, PHOTO])
async def test_answer_without_lines_is_asked_again(api, data):
    """Счёт-фактура на 14 строк: пришли только итоги, а при повторе все строки."""
    reader, got = await api(ok(NO_LINES), ok())
    assert len((await reader.extract(data, "")).lines) == 1 and len(got) == 2


async def test_next_model_finds_the_lines(api):
    queue = [("groq", "g1"), ("zai", "z1")]
    reader, got = await api(ok(NO_LINES), ok(NO_LINES), ok(), steps=(queue, queue))
    assert len((await reader.extract(PDF, "")).lines) == 1 and len(got) == 3


async def test_totals_are_shown_if_no_model_finds_lines(api):
    reader, got = await api(ok(NO_LINES), ok(NO_LINES))
    invoice = await reader.extract(PDF, "")
    assert str(invoice.total_gross) == "5.50" and not invoice.lines and len(got) == 2


async def test_failed_second_try_keeps_the_totals(api):
    reader, _ = await api(ok(NO_LINES), (429, {"error": {"message": "per day"}}, "900"))
    assert str((await reader.extract(PDF, "")).total_gross) == "5.50"


async def test_page_without_rows_is_not_asked_again(api):
    out = io.BytesIO()
    pdf = canvas.Canvas(out)
    pdf.drawString(50, 700, "Invoice 7 for consulting services, total amount 5.50 RUB")
    pdf.save()
    reader, got = await api(ok(NO_LINES))
    await reader.extract(out.getvalue(), "")
    assert len(got) == 1


def test_scan_on_a_tiny_page_keeps_its_pixels():
    """Приложение-сканер сохранило лист А4 как страницу 12 см: мелкий текст пропадал."""
    from reportlab.lib.utils import ImageReader

    out = io.BytesIO()
    pdf = canvas.Canvas(out, pagesize=(337, 242))
    pdf.drawImage(ImageReader(Image.new("RGB", (2020, 1450), "white")), 0, 0, 337, 242)
    pdf.save()
    [part] = build_content(out.getvalue(), "")
    jpeg = base64.b64decode(part["image_url"]["url"].split(",")[1])
    assert max(Image.open(io.BytesIO(jpeg)).size) >= 1990


def test_wrong_inn_on_a_photo_casts_doubt_on_names():
    invoice = to_invoice(
        RawDoc.model_validate(RAW | {"seller": {"name": "А", "inn": "7727029996"}})
    )
    invoice.from_image = True
    assert "Названия компаний тоже" in card(invoice, validate(invoice), None, demo=False)
    assert "Названия компаний тоже" not in card(invoice, [], None, demo=False)


@pytest.mark.parametrize(("text", "lost"), [
    ("[1] 1 | [1а] Стол", True), ("[А] 12.43.1 | [1] 1 | [1а] Станок", True),
    ("7 | мм | - | 778 | упак", True), ("[1] 1 | [2] 2 | [3] 3", False), ("Итого | 5.50", False),
])  # fmt: skip
def test_rows_are_seen_in_the_text(text, lost):
    assert chat._lines_lost(RawDoc.model_validate(NO_LINES), text) is lost


def test_missing_rows_of_the_form_are_noticed():
    """Модель вернула 6 строк из 14, а итоги верные."""
    text = "[1] 1 | [2а] шт | [9] 5\n[1] 2 | [2а] шт | [9] 6"
    one = RawDoc.model_validate(RAW)
    assert chat._lines_lost(one, text)
    assert not chat._lines_lost(one.model_copy(update={"lines": one.lines * 2}), text)
    assert not chat._lines_lost(one, text.splitlines()[0])
    copies = "\n".join([text.splitlines()[0]] * 2)
    assert not chat._lines_lost(one, copies)  # два экземпляра одного документа


@pytest.mark.parametrize(("name", "kept"), [
    ("ИНН/КПП продавца", None), ("Покупатель:", None), ('ООО "Продавец"', 'ООО "Продавец"'),
])  # fmt: skip
def test_label_is_not_a_company_name(name, kept):
    raw = RawDoc.model_validate(RAW | {"seller": {"name": name, "inn": None}})
    assert to_invoice(raw).seller.name == kept


def test_long_label_like_name_does_not_hang():
    raw = RawDoc.model_validate(RAW | {"seller": {"name": "продав" * 5000 + "!", "inn": None}})
    started = time.monotonic()
    to_invoice(raw)
    assert time.monotonic() - started < 2


def test_empty_form_is_not_a_document():
    """В пустом бланке напечатано «руб.», и бот показывал карточку из одних «не указано»."""
    nothing = dict.fromkeys(("name", "inn"))
    raw = RawDoc.model_validate(
        dict.fromkeys(RAW) | {"is_invoice": True, "seller": nothing, "buyer": nothing, "lines": []}
    )
    with pytest.raises(Unreadable):
        to_invoice(bind_printed(raw, "Счет-фактура № | от\nСумма, руб. коп."))


BLURRED = RAW | {
    "seller": {"name": "А", "inn": "7727029996"}, "buyer": {"name": "Б", "inn": "7727029997"},
    "lines": [RAW["lines"][0] | {"qty": "2", "price": "87990", "total": "1019856"}],
    "total_gross": "1219856",
}  # fmt: skip


async def test_photo_read_at_random_goes_to_the_next_model(api):
    queue = [("groq", "g1"), ("zai", "z1")]
    reader, got = await api(ok(BLURRED), ok(), steps=(queue, queue))
    assert str((await reader.extract(PHOTO, "")).total_gross) == "5.50" and len(got) == 2


async def test_photo_read_at_random_is_not_shown(api):
    reader, _ = await api(ok(BLURRED))
    with pytest.raises(Unreadable, match="без сжатия"):
        await reader.extract(PHOTO, "")


@pytest.mark.parametrize("change", [
    {"buyer": PARTY}, {"lines": RAW["lines"], "total_gross": "5.50"},
])  # fmt: skip
async def test_one_kind_of_mistake_on_a_photo_is_shown_with_a_warning(api, change):
    reader, _ = await api(ok(BLURRED | change))
    assert (await reader.extract(PHOTO, "")).number == "7"
