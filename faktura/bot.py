"""Telegram-слой: принимает файл, показывает карточку, сохраняет только после подтверждения."""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
from collections import OrderedDict, defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date
from io import BytesIO
from pathlib import Path
from typing import Any

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BotCommand,
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    TelegramObject,
)

from faktura import texts
from faktura.config import MAX_FILE_BYTES, SAMPLES_DIR, Settings
from faktura.edits import HEADER_FIELDS, LINE_FIELDS, apply_edit, field_label
from faktura.export import to_xlsx, to_xml
from faktura.extract import Reader, make_reader
from faktura.models import Invoice, LimitReached, NotInvoice, ServiceDown, Unreadable
from faktura.orient import tesseract_ready
from faktura.store import Store
from faktura.validate import validate

log = logging.getLogger(__name__)

MAX_DRAFTS = 5000
MAX_USER_DRAFTS = 50
MAX_PARALLEL = 3
LINES_PER_PAGE = 20
STILL_AFTER = 20  # секунд, потом пишем, что работа идёт
XLSX_NAME = "documents.xlsx"


@dataclass
class Draft:
    user_id: int
    invoice: Invoice
    duplicate: int | None = None
    saved_id: int | None = None


class Drafts:
    """Неподтверждённые документы. Живут только в памяти и только у своего владельца."""

    def __init__(self) -> None:
        self._items: OrderedDict[str, Draft] = OrderedDict()

    def add(self, draft: Draft) -> str:
        token = secrets.token_hex(6)
        own = [key for key, item in self._items.items() if item.user_id == draft.user_id]
        if len(own) >= MAX_USER_DRAFTS:
            del self._items[own[0]]
        self._items[token] = draft
        while len(self._items) > MAX_DRAFTS:
            self._items.popitem(last=False)
        return token

    def get(self, token: str, user_id: int) -> Draft | None:
        draft = self._items.get(token)
        return draft if draft and draft.user_id == user_id else None

    def restore(self, token: str, draft: Draft) -> None:
        self._items[token] = draft

    def remove(self, token: str) -> None:
        self._items.pop(token, None)


class AccessMiddleware(BaseMiddleware):
    def __init__(self, allowed: frozenset[int]) -> None:
        self.allowed = allowed

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user = data.get("event_from_user")
        if user is None or (self.allowed and user.id not in self.allowed):
            if isinstance(event, (Message, CallbackQuery)):
                await event.answer(texts.DENIED)
            return None
        return await handler(event, data)


def _keyboard(rows: list[list[tuple[str, str]]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=text, callback_data=data) for text, data in row]
            for row in rows
        ]
    )


def _pairs(buttons: list[tuple[str, str]]) -> list[list[tuple[str, str]]]:
    return [buttons[i : i + 2] for i in range(0, len(buttons), 2)]


async def _quiet(call: Awaitable[Any]) -> bool:
    """Необязательный вызов Telegram: сбой сети не должен ломать уже сделанную работу."""
    try:
        await call
    except TelegramAPIError as exc:
        if "message is not modified" in str(exc):  # второе нажатие: всё уже показано
            return True
        log.warning("telegram: %s", type(exc).__name__)
        return False
    return True


async def _replace(status: Message, text: str, markup: InlineKeyboardMarkup | None = None) -> None:
    """Меняет сообщение «Читаю…» на результат, а если не вышло, присылает результат новым."""
    if not await _quiet(status.edit_text(text, reply_markup=markup)):
        await status.answer(text, reply_markup=markup)


async def _still_reading(status: Message, done: asyncio.Event) -> None:
    try:
        await asyncio.wait_for(done.wait(), STILL_AFTER)
    except asyncio.TimeoutError:
        await _quiet(status.edit_text(texts.STILL_READING))


class FakturaBot:
    def __init__(
        self, reader: Reader, store: Store, settings: Settings, samples_dir: Path = SAMPLES_DIR
    ) -> None:
        self.reader = reader
        self.store = store
        self.settings = settings
        self.samples_dir = samples_dir
        self.drafts = Drafts()
        self.waiting: dict[int, tuple[str, str]] = {}  # user_id -> (черновик, поле)
        self.user_locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self.slots = asyncio.Semaphore(MAX_PARALLEL)

    def router(self) -> Router:
        router = Router()
        router.message.filter(F.chat.type == "private")
        for observer in (router.message, router.callback_query):
            observer.middleware(AccessMiddleware(self.settings.allowed_users))
        router.message.register(self.on_start, CommandStart())
        router.message.register(self.on_start, Command("help"))
        router.message.register(self.on_demo, Command("demo"))
        router.message.register(self.on_export, Command("export"))
        router.message.register(self.on_file, F.document | F.photo)
        router.message.register(self.on_text, F.text)
        router.message.register(self.on_other)
        router.callback_query.register(self.on_sample, F.data.startswith("demo:"))
        router.callback_query.register(self.on_action, F.data)
        return router

    # --- команды ---

    def _stop_waiting(self, message: Message) -> None:
        if message.from_user:
            self.waiting.pop(message.from_user.id, None)

    async def on_start(self, message: Message) -> None:
        self._stop_waiting(message)
        await message.answer(texts.START + (texts.DEMO_NOTE if self.settings.demo else ""))

    def _samples(self) -> list[dict[str, Any]]:
        path = self.samples_dir / "manifest.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []

    async def on_demo(self, message: Message) -> None:
        self._stop_waiting(message)
        buttons = [[(item["title"], f"demo:{item['id']}")] for item in self._samples()]
        await message.answer(
            "Выберите образец. Все данные вымышлены.", reply_markup=_keyboard(buttons)
        )

    async def on_export(self, message: Message) -> None:
        assert message.from_user
        self._stop_waiting(message)
        invoices = self.store.list_invoices(message.from_user.id)
        if not invoices:
            await message.answer(texts.EMPTY)
            return
        data = await asyncio.to_thread(to_xlsx, invoices)
        await message.answer_document(
            BufferedInputFile(data, XLSX_NAME), caption=f"Документов: {len(invoices)}"
        )

    # --- приём документа ---

    async def on_file(self, message: Message, bot: Bot) -> None:
        assert message.from_user
        file = message.document or (message.photo[-1] if message.photo else None)
        if file is None:
            return
        if (file.file_size or 0) > MAX_FILE_BYTES:
            await message.answer(texts.TOO_BIG)
            return
        mime = (message.document.mime_type if message.document else "image/jpeg") or ""

        async def load() -> bytes:
            buffer = BytesIO()
            await bot.download(file, destination=buffer)
            return buffer.getvalue()

        await self._process(message, message.from_user.id, load, mime)

    async def on_sample(self, query: CallbackQuery) -> None:
        sample_id = (query.data or "").split(":", 1)[1]
        item = next((s for s in self._samples() if s["id"] == sample_id), None)
        await query.answer()
        if item is None or not isinstance(query.message, Message):
            return
        path = self.samples_dir / item["file"]
        data = await asyncio.to_thread(path.read_bytes)
        await query.message.answer_document(BufferedInputFile(data, path.name))

        async def load() -> bytes:
            return data

        await self._process(query.message, query.from_user.id, load, item["mime"])

    async def _process(
        self, message: Message, user_id: int, load: Callable[[], Awaitable[bytes]], mime: str
    ) -> None:
        self.waiting.pop(user_id, None)
        day: date | None = None
        async with self.user_locks[user_id]:  # альбом из нескольких файлов идёт по очереди
            if not self.settings.demo:
                personal = self.settings.user_limits
                limit = personal.get(user_id, self.settings.daily_limit)
                if self.store.count_today(user_id) >= limit:
                    await message.answer(texts.LIMIT.format(limit=limit))
                    return
                total = self.store.count_today_all(exclude=personal)
                if user_id not in personal and total >= self.settings.total_daily_limit:
                    await message.answer(texts.LIMIT_ALL)
                    return
                day = self.store.add_usage(user_id)
            status = await message.answer(texts.READING)
            done = asyncio.Event()
            notice = asyncio.create_task(_still_reading(status, done))
            try:
                try:
                    async with self.slots:
                        invoice = await self.reader.extract(await load(), mime)
                finally:  # ждём, а не отменяем: начатая правка могла бы затереть результат
                    done.set()
                    await notice
            except NotInvoice:
                await _replace(status, texts.NOT_INVOICE)
            except Unreadable as exc:
                await _replace(status, str(exc))
            except ServiceDown as exc:  # пользователь не виноват, попытка возвращается
                if day is not None:
                    self.store.refund_usage(user_id, day)
                text = texts.SERVICE_DOWN
                if isinstance(exc, LimitReached) and exc.daily:
                    text = texts.PHOTO_LIMIT if exc.photo else texts.LIMIT_ALL
                await _replace(status, text)
            except Exception as exc:  # в журнал только тип ошибки: текст может содержать данные
                log.error("document failed: %s", type(exc).__name__)
                await _replace(status, texts.FAILED)
            else:
                await self._show(status, Draft(user_id, invoice))

    # --- карточка ---

    def _render(self, token: str, draft: Draft) -> tuple[str, InlineKeyboardMarkup]:
        issues = validate(draft.invoice)
        text = texts.card(
            draft.invoice, issues, draft.duplicate, self.settings.demo, draft.saved_id
        )
        if draft.saved_id is not None:
            return text, _keyboard([[("Скачать XML", f"xml:{token}")]])
        warn = bool(issues) or draft.duplicate is not None
        save = "Сохранить как есть" if warn else "Сохранить"
        return text, _keyboard(
            [
                [(save, f"save:{token}")],
                [("Исправить", f"edit:{token}"), ("Отмена", f"cancel:{token}")],
            ]
        )

    async def _show(self, target: Message, draft: Draft) -> None:
        draft.duplicate = self.store.find_duplicate(draft.user_id, draft.invoice)
        text, markup = self._render(self.drafts.add(draft), draft)
        await _replace(target, text, markup)

    async def on_action(self, query: CallbackQuery) -> None:
        action, _, rest = (query.data or "").partition(":")
        token, _, argument = rest.partition(":")
        draft = self.drafts.get(token, query.from_user.id)
        message = query.message
        if draft is None or not isinstance(message, Message):
            await query.answer(texts.STALE, show_alert=True)
            return
        if action == "xml":
            await query.answer()
            data = to_xml(draft.invoice)
            await message.answer_document(BufferedInputFile(data, f"document_{draft.saved_id}.xml"))
            return
        if draft.saved_id is not None:
            await _quiet(query.answer("Уже сохранено"))
            text, markup = self._render(token, draft)  # прошлый показ мог сорваться
            await _quiet(message.edit_text(text, reply_markup=markup))
            return
        if action == "save":
            await self._save(query, message, token, draft)
        elif action == "cancel":
            self.drafts.remove(token)
            await query.answer()
            await message.edit_text("Отменено. Ничего не сохранено.")
        elif action == "back":
            await query.answer()
            text, markup = self._render(token, draft)
            await message.edit_text(text, reply_markup=markup)
        elif action == "edit":
            await query.answer()
            await message.edit_reply_markup(reply_markup=self._edit_menu(token, draft, argument))
        elif action == "field":
            await self._ask_value(query, message, token, draft, argument)

    async def _save(self, query: CallbackQuery, message: Message, token: str, draft: Draft) -> None:
        duplicate = self.store.find_duplicate(draft.user_id, draft.invoice)
        if duplicate is not None and draft.duplicate is None:  # появился, пока карточка висела
            draft.duplicate = duplicate
            await _quiet(query.answer("Такой документ уже сохранён", show_alert=True))
        else:
            # Между проверкой saved_id и записью нет await: двойное нажатие не создаст копию.
            draft.saved_id = self.store.save(draft.user_id, draft.invoice)
            self.waiting.pop(draft.user_id, None)
            await _quiet(query.answer("Сохранено"))
        text, markup = self._render(token, draft)
        await _replace(message, text, markup)

    # --- исправление ---

    def _edit_menu(self, token: str, draft: Draft, argument: str) -> InlineKeyboardMarkup:
        """argument: "" — шапка, "p0" — список строк, "l3" — поля строки."""
        kind, digits = argument[:1], argument[1:]
        index = int(digits) if digits.isdecimal() else 0
        count = len(draft.invoice.lines)
        if kind == "l" and index < count:
            buttons = [(v, f"field:{token}:lines.{index}.{k}") for k, v in LINE_FIELDS.items()]
            return _keyboard([*_pairs(buttons), [("« Назад", f"edit:{token}:p0")]])
        if kind == "p":
            end = min(index + LINES_PER_PAGE, count)
            buttons = [(f"Строка {i + 1}", f"edit:{token}:l{i}") for i in range(index, end)]
            rows = _pairs(buttons)
            if end < count:
                rows.append([("Дальше »", f"edit:{token}:p{end}")])
            return _keyboard([*rows, [("« Назад", f"edit:{token}")]])
        rows = _pairs([(v, f"field:{token}:{k}") for k, v in HEADER_FIELDS.items()])
        if count:
            rows.append([("Строки таблицы »", f"edit:{token}:p0")])
        return _keyboard([*rows, [("« Назад", f"back:{token}")]])

    async def _ask_value(
        self, query: CallbackQuery, message: Message, token: str, draft: Draft, path: str
    ) -> None:
        try:
            label = field_label(path)
        except (KeyError, ValueError):
            await query.answer(texts.STALE)
            return
        self.waiting[draft.user_id] = (token, path)
        await query.answer()
        await message.answer(f"{label}: пришлите новое значение. «-» очистит поле.")

    async def on_text(self, message: Message) -> None:
        assert message.from_user and message.text is not None
        user_id = message.from_user.id
        if message.text.startswith("/"):
            self._stop_waiting(message)
        token, path = self.waiting.get(user_id, ("", ""))
        draft = self.drafts.get(token, user_id)
        if draft is None or draft.saved_id is not None:
            self.waiting.pop(user_id, None)
            await message.answer(texts.SEND_FILE)
            return
        try:
            invoice = apply_edit(draft.invoice, path, message.text)
        except ValueError as exc:
            await message.answer(str(exc))
            return
        updated = Draft(user_id, invoice, self.store.find_duplicate(user_id, invoice))
        new_token = self.drafts.add(updated)
        text, markup = self._render(new_token, updated)
        # Старая карточка показывает старые числа. Гасим её до await, чтобы её не успели сохранить.
        self.waiting.pop(user_id, None)
        self.drafts.remove(token)
        try:
            await message.answer(text, reply_markup=markup)
        except TelegramAPIError:  # новую карточку не увидели: возвращаем старую
            self.drafts.remove(new_token)
            self.drafts.restore(token, draft)
            self.waiting[user_id] = (token, path)
            raise

    async def on_other(self, message: Message) -> None:
        await message.answer(texts.SEND_FILE)


def build_dispatcher(app: FakturaBot) -> Dispatcher:
    dispatcher = Dispatcher()
    dispatcher.include_router(app.router())
    return dispatcher


async def run() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    settings = Settings()
    token = settings.bot_token.get_secret_value()
    if not token:
        raise SystemExit("Не задан FB_BOT_TOKEN. Скопируйте .env.example в .env и впишите токен.")
    if not settings.demo and not await asyncio.to_thread(tesseract_ready):
        log.warning("Нет Tesseract с языками rus и eng: повёрнутые фото не исправляются")
    if settings.local_base_url:
        log.info("Своя модель %s: внешние сервисы отключены", settings.local_model)
    store = Store(settings.db_path)
    bot = Bot(token, default=DefaultBotProperties(parse_mode="HTML"))
    app = FakturaBot(make_reader(settings), store, settings)
    try:
        await bot.set_my_commands(
            [
                BotCommand(command="demo", description="Попробовать на образцах"),
                BotCommand(command="export", description="Скачать всё в Excel"),
                BotCommand(command="help", description="Как пользоваться"),
            ]
        )
        await build_dispatcher(app).start_polling(bot)
    finally:
        await bot.session.close()
        store.close()
