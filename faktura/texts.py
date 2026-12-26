"""Русские тексты и карточка документа (HTML для Telegram)."""

from __future__ import annotations

import re
from decimal import Decimal
from html import escape
from itertools import islice

from faktura.models import Invoice, Issue, Line
from faktura.validate import net_rows, row_totals, unchecked

MAX_CARD_LINES = 12
MAX_CARD_ISSUES = 8

# Полная форма занимает всю строку карточки, и само название обрезается. В базе и Excel она полная
_SHORT_FORMS = (
    (r"общество с ограниченной ответственностью", "ООО"),
    (r"товарищество с ограниченной ответственностью", "ТОО"),
    (r"публичное акционерное общество", "ПАО"),
    (r"непубличное акционерное общество", "НАО"),
    (r"закрытое акционерное общество", "ЗАО"),
    (r"открытое акционерное общество", "ОАО"),
    (r"акционерное общество", "АО"),
    (r"индивидуальный предприниматель", "ИП"),
)

START = (
    "Здравствуйте! Пришлите счёт-фактуру, накладную или УПД: PDF или фото.\n\n"
    "Я прочитаю документ, проверю суммы и ИНН и покажу результат. "
    "Ничего не сохраняется, пока вы не нажмёте «Сохранить».\n\n"
    "/demo — попробовать на образцах\n"
    "/export — все сохранённые документы в Excel"
)
DEMO_NOTE = "\n\n<b>ДЕМО</b>: ключ API не подключён, читаются только образцы из /demo."
LIMIT_ALL = "Бот на сегодня исчерпал общий лимит документов. Завтра можно продолжить."
DENIED = "Доступ к боту ограничен. Обратитесь к владельцу."
SEND_FILE = "Пришлите PDF или фото документа. Образцы: /demo"
READING = "Читаю документ…"
STILL_READING = "Всё ещё читаю документ… Обычно это занимает не больше минуты."
TOO_BIG = "Файл больше 20 МБ. Пришлите файл поменьше."
LIMIT = "На сегодня лимит исчерпан: {limit} документов. Завтра можно продолжить."
PHOTO_LIMIT = (
    "На сегодня исчерпан общий лимит распознавания фото и сканов. "
    "Пришлите этот документ в PDF от поставщика (с текстом, не скан) или попробуйте фото завтра. "
    "Эта попытка не списана с вашего лимита."
)
NOT_INVOICE = (
    "Это не похоже на счёт-фактуру или накладную. Ничего не сохранено. "
    "Если это документ, пришлите более чёткое фото или PDF."
)
SERVICE_DOWN = (
    "Сервис распознавания сейчас перегружен или недоступен. "
    "Отправьте документ ещё раз через 5 минут. Эта попытка не списана с вашего лимита."
)
FAILED = "Что-то пошло не так, документ не обработан. Попробуйте ещё раз."
STALE = "Эта карточка устарела. Пришлите документ заново."
PHOTO_NOTE = (
    "📷 Прочитано с фото: сверьте названия, количество и цены. PDF от поставщика читается надёжнее."
)
PHOTO_BAD_INN = (
    "📷 ИНН не сошёлся, значит, мелкий текст на фото мог прочитаться с ошибками. "
    "Названия компаний тоже сверьте. Лучше пришлите PDF или это же фото файлом, без сжатия."
)
EMPTY = "Пока нет сохранённых документов."


def money(value: Decimal | None) -> str:
    if value is None:
        return "не указано"
    text = (
        f"{value:,.2f}" if value == value.quantize(Decimal("0.01")) else f"{value.normalize():,f}"
    )
    return text.replace(",", "\u00a0").replace(".", ",")


def _number(value: Decimal | None) -> str:
    if value is None:
        return "?"
    return f"{value.normalize():,f}".replace(",", "\u00a0").replace(".", ",")


def _text(value: str | None, limit: int = 60) -> str:
    if not value:
        return "не указано"
    return escape(value if len(value) <= limit else value[: limit - 1] + "…", quote=False)


def _company(name: str | None) -> str:
    """Название с короткой формой: «ООО «Торговый дом …»» вместо обрезанного длинного."""
    for full, short in _SHORT_FORMS:
        name = re.sub(rf"\b{full}\b", short, name or "", flags=re.IGNORECASE)
    parts = [part.strip() for part in (name or "").split(",")]
    if len(parts) == 2 and parts[0] == parts[1]:  # «Общество … «А», ООО «А»»
        name = parts[0]
    return _text(name)


def _amount(line: Line, net: bool, total: Decimal | None) -> str:
    rate = f" {_number(line.vat_rate)}%" if line.vat_rate else ""
    if net:
        return f"{money(line.total)} + НДС{rate} {money(line.vat)} = {money(total)}"
    return f"всего {money(total)}" + (f" (вкл. НДС{rate})" if rate and line.vat else "")


def card(
    inv: Invoice,
    issues: list[Issue],
    duplicate: int | None,
    demo: bool,
    saved_id: int | None = None,
) -> str:
    currency = f" {_text(inv.currency, 8)}" if inv.currency else ""
    day = f"{inv.date:%d.%m.%Y}" if inv.date else "дата не указана"
    rows = [
        f"<b>Документ № {_text(inv.number)}</b> от {day}" + (" · <b>ДЕМО</b>" if demo else ""),
        f"Продавец: {_company(inv.seller.name)}, ИНН {_text(inv.seller.inn, 20)}",
        f"Покупатель: {_company(inv.buyer.name)}, ИНН {_text(inv.buyer.inn, 20)}",
        "",
    ]
    lines = zip(inv.lines, net_rows(inv), row_totals(inv), strict=True)
    for no, (line, net, total) in enumerate(islice(lines, MAX_CARD_LINES), 1):
        if line.qty is None and line.price is None:  # услуга: в документе только сумма
            rows.append(f"{no}. {_text(line.name)}: {money(total)}")
            continue
        rows.append(
            f"{no}. {_text(line.name)}: {_number(line.qty)} {_text(line.unit or 'ед.', 12)} × "
            f"{money(line.price)}, {_amount(line, net, total)}"
        )
    if len(inv.lines) > MAX_CARD_LINES:
        rows.append(f"… и ещё строк: {len(inv.lines) - MAX_CARD_LINES}")
    rows += [
        "",
        f"Без НДС: {money(inv.total_net)}",
        f"НДС: {money(inv.total_vat)}",
        f"<b>Всего: {money(inv.total_gross)}{currency}</b>",
        "",
    ]
    if issues:
        rows.append(f"⚠️ <b>Проверьте, замечаний: {len(issues)}</b>")
        rows += [f"• {_text(issue.message, 180)}" for issue in issues[:MAX_CARD_ISSUES]]
        if len(issues) > MAX_CARD_ISSUES:
            rows.append(f"… и ещё {len(issues) - MAX_CARD_ISSUES}")
    else:
        skipped = unchecked(inv)
        if skipped:
            rows.append("☑️ Ошибок не найдено, но проверено не всё. Сверьте сами:")
            rows += [f"• {_text(note, 180)}" for note in skipped]
        else:
            rows.append("✅ Суммы и ИНН сходятся")
    if inv.from_image and saved_id is None:
        misread = any(issue.code == "BAD_INN" for issue in issues)
        rows.append(PHOTO_BAD_INN if misread else PHOTO_NOTE)
    if duplicate is not None and saved_id is None:
        rows.append(f"⚠️ Такой документ уже сохранён (запись {duplicate}).")
    if saved_id is not None:
        rows.append(f"💾 <b>Сохранено, запись {saved_id}</b>")
    return "\n".join(rows)
