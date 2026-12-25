"""Ошибки, найденные независимой проверкой. Каждый тест сначала падал."""

import io
import subprocess
import sys
import tracemalloc
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

import pytest
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendMessage
from PIL import Image
from test_bot import Client, FakeReader, buttons, said

from faktura.export import to_xml
from faktura.extract import prepare
from faktura.models import Invoice, Unreadable, parse_date, parse_decimal
from faktura.texts import card
from faktura.validate import unchecked, validate

HEAD = {"number": "1", "date": "2026-12-23", "currency": "RUB",
        "seller": {"name": "ООО", "inn": "0012045782"}}  # fmt: skip


def inv(lines, **totals):
    return Invoice.model_validate({**HEAD, "lines": lines, **totals})


def line(**kw):
    return {"name": "Товар", **kw}


def codes(invoice):
    return [i.code for i in validate(invoice)]


def test_net_price_rounded_from_gross_is_not_an_error():
    """Цена с НДС круглая, цена без НДС округлена до копеек: частый случай в 1С."""
    cent = Decimal("0.01")
    for qty in range(1, 101):
        for price in (Decimal("100"), Decimal("49.90"), Decimal("7.35")):
            total = qty * price
            vat = (total * 22 / 122).quantize(cent, ROUND_HALF_UP)
            net_price = (price * 100 / 122).quantize(cent, ROUND_HALF_UP)
            row = line(qty=qty, price=net_price, vat_rate="22", vat=vat, total=total)
            doc = inv([row], total_net=total - vat, total_vat=vat, total_gross=total)
            assert validate(doc) == [], (qty, price)


def test_real_line_error_is_still_found():
    row = line(qty="7", price="83.33", vat_rate="20", vat="116.67", total="710")
    assert "LINE_MISMATCH" in codes(inv([row], total_gross="710"))


def test_net_price_with_only_gross_amount_column():
    row = line(qty="2", price="100", vat_rate="20", total="240")
    assert validate(inv([row], total_net="200", total_vat="40", total_gross="240")) == []


@pytest.mark.parametrize(
    "totals",
    [
        {"total_net": "190", "total_vat": "50"},  # ставка 20% даёт 40
        {"total_vat": "999"},
        {"total_net": "100"},
    ],
)
def test_wrong_vat_totals_are_caught(totals):
    row = line(qty="2", price="120", vat_rate="20", total="240")
    assert "TOTAL_MISMATCH" in codes(inv([row], total_gross="240", **totals))
    bare = line(qty="2", price="120", total="240")
    if totals != {"total_net": "190", "total_vat": "50"}:
        assert "TOTAL_MISMATCH" in codes(inv([bare], total_gross="240", **totals))


def test_unchecked_parts_are_not_called_correct():
    doc = inv([line(price="120", total="240")], total_vat="40", total_gross="240")
    assert validate(doc) == []
    notes = unchecked(doc)
    assert len(notes) == 2 and "1" in notes[0]
    text = card(doc, [], None, demo=False)
    assert "сходятся" not in text and "проверено не всё" in text
    full = inv([line(qty="2", price="120", total="240")], total_gross="240")
    assert unchecked(full) == [] and "сходятся" in card(full, [], None, demo=False)


@pytest.mark.parametrize(
    ("text", "value"),
    [("76 164,20.", "76164.20"), ("12.50,", "12.50"), ("$1,500.00", "1500"), ("100 USD", "100")],
)
def test_parse_decimal_edges(text, value):
    assert parse_decimal(text) == Decimal(value)


@pytest.mark.parametrize("text", ["12,34,56", "1.2.3", "1,23.456,7", "9" * 30])
def test_parse_decimal_garbage_is_none(text):
    assert parse_decimal(text) is None


def test_parse_date_edges():
    assert parse_date("23.12.20261") is None
    assert str(parse_date("23.12.26")) == str(parse_date("23 dekabr 2026")) == "2026-12-23"


def test_inn_is_normalized_and_checked_by_country():
    party = Invoice.model_validate({"seller": {"inn": "0012045782 / 001201001"}}).seller
    assert party.inn == "0012045782"
    assert Invoice.model_validate({"seller": {"inn": "303 456 789"}}).seller.inn == "303456789"
    row = line(qty="1", price="5", total="5")
    short = inv([row], total_gross="5").model_copy(deep=True)
    short.seller.inn = "001204578"  # в рублёвом документе потеряна цифра
    assert codes(short) == ["BAD_INN"]
    foreign = short.model_copy(deep=True)
    foreign.currency, foreign.seller.inn = "EUR", "DE123456789"
    assert validate(foreign) == [] and unchecked(foreign) == ["ИНН продавца"]


def test_xml_does_not_invent_vat_exemption():
    xml = to_xml(inv([line(vat="40", total="240")])).decode()
    assert "Без НДС" not in xml and "СтавкаНДС" not in xml


def _png(side, mode="RGBA"):
    out = io.BytesIO()
    Image.new(mode, (side, side)).save(out, "PNG")
    return out.getvalue()


def test_image_bomb_is_rejected_before_decoding():
    data = _png(7000)
    tracemalloc.start()
    with pytest.raises(Unreadable):
        prepare(data, "image/png")
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    assert peak < 20_000_000
    with pytest.raises(Unreadable):
        out = io.BytesIO()
        Image.new("RGB", (5, 5)).save(out, "BMP")
        prepare(out.getvalue(), "image/bmp")


def _break(client, kind, times=1, error="timeout"):
    original, left = client.session.make_request, [times]

    async def flaky(bot, method, timeout=None):
        if isinstance(method, kind) and left[0]:
            left[0] -= 1
            raise TelegramNetworkError(method=method, message=error)
        return await original(bot, method, timeout)

    client.session.make_request = flaky


@pytest.mark.parametrize("kind", [AnswerCallbackQuery, EditMessageText])
async def test_card_recovers_after_telegram_error_on_save(tmp_path, kind):
    client = Client(tmp_path)
    save = buttons(await client.file())["Сохранить"]
    _break(client, kind)
    await client.press(save)
    assert "Скачать XML" in buttons(await client.press(save))
    assert len(client.store.list_invoices(1)) == 1


async def test_result_is_sent_anew_if_status_cannot_be_edited(tmp_path):
    client = Client(tmp_path)
    _break(client, EditMessageText)
    assert "Сохранить" in buttons(await client.file())


async def test_command_cancels_waiting_edit(tmp_path):
    client = Client(tmp_path)
    menu = buttons(await client.press(buttons(await client.file())["Исправить"]))
    await client.press(menu["Продавец"])
    await client.text("/cancel")
    assert "Пришлите PDF" in said(await client.text("Спасибо"))


async def test_currency_and_unit_are_editable(tmp_path):
    client = Client(tmp_path)
    menu = buttons(await client.press(buttons(await client.file())["Исправить"]))
    assert "Валюта" in menu
    rows = buttons(await client.press(menu["Строки таблицы »"]))
    assert "Единица" in buttons(await client.press(rows["Строка 1"]))


async def test_total_daily_limit_protects_owner(tmp_path):
    reader = FakeReader(inv([]))
    client = Client(tmp_path, reader, total_daily_limit=2)
    for user in (1, 2, 3):
        await client.file(user=user)
    assert reader.count == 2


async def test_one_user_cannot_evict_drafts_of_another(tmp_path):
    client = Client(tmp_path, daily_limit=2000, total_daily_limit=5000)
    save = buttons(await client.file(user=1))["Сохранить"]
    for _ in range(1100):
        client.app.drafts.add(type(client.app.drafts.get(save[5:], 1))(2, inv([])))
    await client.press(save, user=1)
    assert len(client.store.list_invoices(1)) == 1


@pytest.mark.parametrize(("name", "code"), [("руб.", "RUB"), ("сум", "UZS"), ("сом", "KGS")])
def test_currency_name_does_not_switch_off_inn_check(name, code):
    doc = inv([line(qty="1", price="5", total="5")], total_gross="5")
    data = doc.model_dump() | {"currency": name, "seller": {"name": "ООО", "inn": "123"}}
    changed = Invoice.model_validate(data)
    assert changed.currency == code and codes(changed) == ["BAD_INN"]


def test_kyrgyz_seller_invoicing_in_rubles_is_fine():
    doc = inv([line(qty="1", price="5", total="5")], total_gross="5")
    doc.seller.inn = "00002104198765"
    assert validate(doc) == []


def test_largest_numbers_do_not_crash():
    big = "999999999999.99"
    row = line(qty=big, price=big, vat_rate=big, vat=big, total=big)
    doc = inv([row] * 3, total_net=big, total_vat=big, total_gross=big)
    assert "LINE_MISMATCH" in codes(doc)
    assert card(doc, validate(doc), None, demo=False) and unchecked(doc) == []


def test_more_text_edges():
    assert str(parse_date("15 iyun 2026")) == "2026-06-15"
    assert str(parse_date("15 июля 2026 г.")) == "2026-07-15"
    assert parse_decimal("0.123.456") is None
    assert parse_decimal("1 234,50 сум.") == Decimal("1234.50")


def test_large_black_and_white_scan_is_accepted():
    out = io.BytesIO()
    Image.new("1", (4960, 7016), 1).save(out, "PNG")
    assert prepare(out.getvalue(), "image/png")[1] == "image/jpeg"


async def test_old_card_is_dead_while_new_one_is_being_sent(tmp_path):
    client = Client(tmp_path)
    keys = buttons(await client.file())
    await client.press(buttons(await client.press(keys["Исправить"]))["Номер"])
    original = client.session.make_request

    async def slow(bot, method, timeout=None):
        if isinstance(method, SendMessage) and "Б-7" in (method.text or ""):
            client.session.make_request = original
            await client.press(keys["Сохранить"])
        return await original(bot, method, timeout)

    client.session.make_request = slow
    await client.text("Б-7")
    assert client.store.list_invoices(1) == []


async def test_draft_returns_if_new_card_was_not_sent(tmp_path):
    client = Client(tmp_path)
    keys = buttons(await client.file())
    await client.press(buttons(await client.press(keys["Исправить"]))["Номер"])
    _break(client, SendMessage)
    with pytest.raises(TelegramNetworkError):
        await client.text("Б-7")
    await client.text("Б-8")
    assert client.app.drafts.get(keys["Сохранить"][5:], 1) is None
    assert any(d.invoice.number == "Б-8" for d in client.app.drafts._items.values())


async def test_not_modified_does_not_send_second_card(tmp_path):
    client = Client(tmp_path)
    save = buttons(await client.file())["Сохранить"]
    _break(client, EditMessageText, error="message is not modified")
    assert not any(isinstance(c, SendMessage) for c in await client.press(save))


def test_gross_price_rounded_from_net_is_not_an_error():
    row = line(qty="793", price="12019.75", vat_rate="22", vat="1718823.54", total="9531657.79")
    assert validate(inv([row], total_gross="9531657.79")) == []


def test_demo_mode_does_not_load_heavy_sdk():
    code = "import sys, faktura.extract as e; e.DemoReader(); assert 'anthropic' not in sys.modules"
    root = Path(__file__).resolve().parent.parent
    subprocess.run([sys.executable, "-c", code], cwd=root, check=True, timeout=60)
