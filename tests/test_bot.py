"""Сквозные сценарии: настоящие Dispatcher и Store, вместо Telegram — записывающая сессия."""

import asyncio
import json
from datetime import datetime, timezone
from io import BytesIO

import pytest
from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.base import BaseSession
from aiogram.methods import (
    AnswerCallbackQuery,
    EditMessageReplyMarkup,
    EditMessageText,
    GetFile,
    SendDocument,
    SendMessage,
)
from aiogram.types import Chat, File, Message, Update, User
from openpyxl import load_workbook

from faktura import bot as bot_module
from faktura import texts
from faktura.bot import FakturaBot, build_dispatcher
from faktura.config import SAMPLES_DIR, Settings
from faktura.extract import make_reader
from faktura.models import Invoice, LimitReached, NotInvoice, ServiceDown, Unreadable
from faktura.store import Store

GOOD = Invoice.model_validate(
    {
        "number": "А-15",
        "date": "23.12.2026",
        "seller": {"name": "ООО «Пример»", "inn": "000123456"},
        "buyer": {"name": "ИП Образцов", "inn": "000654321"},
        "currency": "UZS",
        "lines": [
            {"name": "Стол", "unit": "шт", "qty": "2", "price": "100", "vat_rate": "12",
             "vat": "24", "total": "224"}
        ],
        "total_net": "200",
        "total_vat": "24",
        "total_gross": "224",
    }
)  # fmt: skip


class FakeSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls = []

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        if isinstance(method, GetFile):
            return File(file_id="f", file_unique_id="u", file_path="docs/f")
        if isinstance(method, (SendMessage, SendDocument, EditMessageText, EditMessageReplyMarkup)):
            text = getattr(method, "text", None)
            return message(1, text or "ok", len(self.calls), is_bot=True).as_(bot)
        return True

    async def stream_content(self, *args, **kwargs):
        yield b"file-bytes"

    async def close(self):
        pass


def message(user_id, text=None, message_id=1, is_bot=False, chat_type="private", **extra):
    return Message(
        message_id=message_id,
        date=datetime.now(timezone.utc),
        chat=Chat(id=user_id, type=chat_type),
        from_user=User(id=user_id, is_bot=is_bot, first_name="T"),
        text=text,
        **extra,
    )


class FakeReader:
    def __init__(self, result):
        self.result = result
        self.count = 0

    async def extract(self, data, mime):
        self.count += 1
        if isinstance(self.result, Exception):
            raise self.result
        return self.result.model_copy(deep=True)


class Client:
    """Пользовательская сторона: шлёт обновления и нажимает кнопки."""

    def __init__(self, tmp_path, reader=None, **settings):
        self.session = FakeSession()
        self.bot = Bot("1:test", self.session, DefaultBotProperties(parse_mode="HTML"))
        self.store = Store(":memory:")
        self.reader = reader or FakeReader(GOOD)
        options = {"ANTHROPIC_API_KEY": "test-value", **settings}
        self.app = FakturaBot(
            self.reader, self.store, Settings(_env_file=None, **options), tmp_path
        )
        self.dp = build_dispatcher(self.app)
        self.n = 0

    async def _feed(self, **kwargs):
        self.n += 1
        before = len(self.session.calls)
        await self.dp.feed_update(self.bot, Update(update_id=self.n, **kwargs))
        return self.session.calls[before:]

    async def text(self, text, user=1, **kw):
        return await self._feed(message=message(user, text, **kw))

    async def file(self, user=1, size=100, **kw):
        document = {"file_id": "f", "file_unique_id": "u", "file_size": size,
                    "mime_type": "application/pdf"}  # fmt: skip
        return await self._feed(message=message(user, document=document, **kw))

    async def press(self, data, user=1):
        return await self._feed(
            callback_query={
                "id": "q",
                "from": {"id": user, "is_bot": False, "first_name": "T"},
                "chat_instance": "c",
                "data": data,
                "message": message(user, "card", 5, is_bot=True),
            }
        )


def buttons(calls):
    markup = [c.reply_markup for c in calls if getattr(c, "reply_markup", None)][-1]
    return {b.text: b.callback_data for row in markup.inline_keyboard for b in row}


def said(calls):
    return "\n".join(getattr(c, "text", None) or "" for c in calls)


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    return Client(tmp_path)


async def test_nothing_saved_until_confirmed(client):
    calls = await client.file()
    assert "Суммы и ИНН сходятся" in said(calls)
    assert "2 шт × 100,00, всего 224,00 (вкл. НДС 12%)" in said(calls)
    assert client.store.list_invoices(1) == []
    await client.press(buttons(calls)["Сохранить"])
    assert client.store.list_invoices(1) == [GOOD]


async def test_double_click_saves_once(client):
    save = buttons(await client.file())["Сохранить"]
    await asyncio.gather(client.press(save), client.press(save))
    assert len(client.store.list_invoices(1)) == 1


async def test_cancel_kills_card(client):
    keys = buttons(await client.file())
    await client.press(keys["Отмена"])
    assert texts.STALE in said(await client.press(keys["Сохранить"]))
    assert client.store.list_invoices(1) == []


async def test_foreign_user_cannot_touch_draft_or_export(client):
    keys = buttons(await client.file(user=1))
    for data in keys.values():
        assert texts.STALE in said(await client.press(data, user=2))
    await client.press(keys["Сохранить"], user=1)
    assert texts.EMPTY in said(await client.text("/export", user=2))


async def test_edit_field_revalidates_and_old_card_dies(client):
    keys = buttons(await client.file())
    menu = buttons(await client.press(keys["Исправить"]))
    await client.press(menu["Итого с НДС"])
    assert "Не понял число" in said(await client.text("много"))
    calls = await client.text("999")
    assert "замечаний" in said(calls) and "Сохранить как есть" in buttons(calls)
    assert texts.STALE in said(await client.press(keys["Сохранить"]))
    await client.press(buttons(calls)["Сохранить как есть"])
    assert client.store.list_invoices(1)[0].total_gross == 999


async def test_edit_line(client):
    menu = buttons(await client.press(buttons(await client.file())["Исправить"]))
    lines = buttons(await client.press(menu["Строки таблицы »"]))
    fields = buttons(await client.press(lines["Строка 1"]))
    await client.press(fields["Количество"])
    assert "замечаний" in said(await client.text("3"))


async def test_duplicate_is_warned_also_between_two_open_cards(client):
    first, second = buttons(await client.file()), buttons(await client.file())
    await client.press(first["Сохранить"])
    calls = await client.press(second["Сохранить"])
    assert "уже сохранён" in said(calls) and len(client.store.list_invoices(1)) == 1
    assert "уже сохранён" in said(await client.file())
    await client.press(buttons(calls)["Сохранить как есть"])
    assert len(client.store.list_invoices(1)) == 2


async def test_export_and_xml(client):
    calls = await client.press(buttons(await client.file())["Сохранить"])
    xml = await client.press(buttons(calls)["Скачать XML"])
    assert b"\xd0\x90-15" in next(c for c in xml if isinstance(c, SendDocument)).document.data
    sent = next(c for c in await client.text("/export") if isinstance(c, SendDocument))
    assert load_workbook(BytesIO(sent.document.data)).sheetnames == ["Документы", "Строки"]


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (NotInvoice(), texts.NOT_INVOICE),
        (Unreadable("Файл под паролем"), "Файл под паролем"),
        (ServiceDown(), texts.SERVICE_DOWN),
        (RuntimeError("секрет"), texts.FAILED),
    ],
)
async def test_errors_are_human(tmp_path, error, expected):
    client = Client(tmp_path, FakeReader(error))
    answer = said(await client.file())
    assert expected in answer and "секрет" not in answer


async def test_too_big_file_is_not_downloaded(client):
    calls = await client.file(size=21 * 1024 * 1024)
    assert texts.TOO_BIG in said(calls) and client.reader.count == 0
    assert not any(isinstance(c, GetFile) for c in calls)


async def test_daily_limit_holds_for_parallel_files(tmp_path):
    client = Client(tmp_path, daily_limit=2)
    await asyncio.gather(*(client.file() for _ in range(4)))
    assert client.reader.count == 2
    await client.file(user=2)
    assert client.reader.count == 3


async def test_allowed_users_and_groups(tmp_path):
    client = Client(tmp_path, allowed_users="7")
    assert texts.DENIED in said(await client.file(user=1))
    assert client.reader.count == 0
    await client.file(user=7)
    assert client.reader.count == 1
    assert await client.file(user=7, chat_type="group") == []


async def test_demo_button_runs_whole_flow(tmp_path):
    (tmp_path / "a.pdf").write_bytes(b"%PDF-demo")
    item = {"id": "01", "file": "a.pdf", "mime": "application/pdf", "title": "Чистый PDF"}
    (tmp_path / "manifest.json").write_text(json.dumps([item]), encoding="utf-8")
    client = Client(tmp_path, ANTHROPIC_API_KEY="")
    menu = buttons(await client.text("/demo"))
    calls = await client.press(menu["Чистый PDF"])
    assert any(isinstance(c, SendDocument) for c in calls)
    assert "ДЕМО" in said(calls) and "ДЕМО" in said(await client.text("/start"))
    await client.press(buttons(calls)["Сохранить"])
    assert len(client.store.list_invoices(1)) == 1


async def test_random_text_gets_hint(client):
    assert texts.SEND_FILE in said(await client.text("привет"))
    assert any(isinstance(c, AnswerCallbackQuery) for c in await client.press("save:zzz"))


async def test_every_real_sample_in_demo_mode(monkeypatch):
    """/demo целиком: настоящие образцы, настоящий DemoReader, проверка, сохранение, выгрузка."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    client = Client(SAMPLES_DIR, make_reader(Settings(_env_file=None)), ANTHROPIC_API_KEY="")
    menu = buttons(await client.text("/demo"))
    assert len(menu) == 12
    for title, data in menu.items():
        calls = await client.press(data)
        if data == "demo:12":
            assert texts.NOT_INVOICE in said(calls)
            continue
        bad = data == "demo:11"
        assert ("замечаний: 1" in said(calls)) == bad, title
        await client.press(buttons(calls)["Сохранить как есть" if bad else "Сохранить"])
    assert len(client.store.list_invoices(1)) == 11


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (LimitReached(daily=True, photo=True), texts.PHOTO_LIMIT),
        (LimitReached(daily=True, photo=False), texts.LIMIT_ALL),
        (LimitReached(daily=False, photo=True), "через 5 минут"),
        (ServiceDown(), "через 5 минут"),
    ],
)
async def test_service_limit_does_not_spend_user_limit(tmp_path, error, expected):
    client = Client(tmp_path, FakeReader(error), daily_limit=1)
    for _ in range(3):
        assert expected in said(await client.file())
    assert client.reader.count == 3
    assert client.store.count_today(1) == client.store.count_today_all() == 0
    client.reader.result = GOOD
    await client.file()
    assert client.store.count_today(1) == 1


@pytest.mark.parametrize(("seconds", "shown"), [(0.3, True), (0, False)])
async def test_long_reading_is_announced(tmp_path, monkeypatch, seconds, shown):
    monkeypatch.setattr(bot_module, "STILL_AFTER", 0.05)

    class Slow(FakeReader):
        async def extract(self, data, mime):
            await asyncio.sleep(seconds)
            return await super().extract(data, mime)

    calls = await Client(tmp_path, Slow(GOOD)).file()
    said_texts = [c.text for c in calls if isinstance(c, EditMessageText)]
    assert (said_texts[0] == texts.STILL_READING) == shown
    assert "А-15" in said_texts[-1] and len(said_texts) == 1 + shown


async def test_personal_limit_is_apart_from_the_common_one(tmp_path):
    client = Client(tmp_path, daily_limit=1, total_daily_limit=2, user_limits="7:4, 8:1")
    for _ in range(5):
        await client.file(user=7)
    assert client.store.count_today(7) == 4
    for user in (1, 1, 2, 3):
        await client.file(user=user)
    assert [client.store.count_today(user) for user in (1, 2, 3)] == [1, 1, 0]
