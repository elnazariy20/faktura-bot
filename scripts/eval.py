"""Измеряет точность распознавания на образцах. Запросы к API платные.

python scripts/eval.py --yes                          # модель из .env
python scripts/eval.py --yes --model claude-sonnet-5-6
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from faktura.chat import make_steps
from faktura.config import SAMPLES_DIR, Settings
from faktura.extract import make_reader
from faktura.models import Invoice, NotInvoice

# Доллары за 1 млн токенов (вход, выход), прайс Anthropic на декабрь 2026
PRICES = {
    "claude-opus-5-6": (4.0, 20.0),
    "claude-sonnet-5-6": (2.0, 10.0),
    "claude-haiku-5-5": (0.1, 0.5),
}


def flatten(inv: Invoice) -> dict[str, Any]:
    """{"number": ..., "seller.inn": ..., "lines.0.qty": ...}"""
    flat: dict[str, Any] = {}
    for name, value in inv.model_dump().items():
        if isinstance(value, dict):
            flat.update({f"{name}.{k}": v for k, v in value.items()})
        elif isinstance(value, list):
            for i, line in enumerate(value):
                flat.update({f"{name}.{i}.{k}": v for k, v in line.items()})
        else:
            flat[name] = value
    # Пустые поля не считаем: совпадение «нет» и «нет» завышало бы процент.
    return {k: v for k, v in flat.items() if v is not None}


def compare(expected: Invoice, got: Invoice) -> tuple[int, list[str]]:
    """Сколько полей сравнивали и какие не совпали. Лишние строки тоже ошибка."""
    a, b = flatten(expected), flatten(got)
    keys = sorted(a.keys() | b.keys())
    return len(keys), [k for k in keys if a.get(k) != b.get(k)]


@dataclass
class Result:
    id: str
    title: str
    fields: int = 0
    wrong: list[str] = field(default_factory=list)
    seconds: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    error: str = ""


async def check(settings: Settings, item: dict[str, Any]) -> Result:
    result = Result(item["id"], item["title"])

    def usage(tokens_in: int, tokens_out: int) -> None:
        result.tokens_in += tokens_in
        result.tokens_out += tokens_out

    data = (SAMPLES_DIR / item["file"]).read_bytes()
    raw = (SAMPLES_DIR / item["expected"]).read_text("utf-8") if item["expected"] else None
    expected = Invoice.model_validate_json(raw) if raw else None
    result.fields = len(flatten(expected)) if expected else 1
    started = time.perf_counter()
    try:
        got = await make_reader(settings, usage).extract(data, item["mime"])
        if expected is None:
            result.wrong = ["is_invoice"]
        else:
            result.fields, result.wrong = compare(expected, got)
    except NotInvoice:
        result.wrong = ["is_invoice"] if expected else []
    except Exception as exc:
        result.error = type(exc).__name__
    result.seconds = time.perf_counter() - started
    return result


def report(model: str, results: list[Result]) -> str:
    fields = sum(r.fields for r in results)
    good = sum(r.fields - len(r.wrong) for r in results if not r.error)
    perfect = sum(not r.wrong and not r.error for r in results)
    rows = [
        f"## {model}",
        "",
        f"- Полей верно: {good} из {fields} ({good / fields:.1%})",
        f"- Документов без единой ошибки: {perfect} из {len(results)}",
        f"- Среднее время: {sum(r.seconds for r in results) / len(results):.1f} с",
    ]
    if model in PRICES:
        price_in, price_out = PRICES[model]
        cost = sum(r.tokens_in * price_in + r.tokens_out * price_out for r in results) / 1e6
        rows.append(f"- Стоимость: ${cost:.3f}, на документ ${cost / len(results):.4f}")
    tokens = sum(r.tokens_in + r.tokens_out for r in results)
    rows.append(f"- Токенов на документ: {tokens // len(results)}")
    rows += ["", "| Образец | Полей | Ошибки | Секунд |", "|---|---|---|---|"]
    for r in results:
        problems = f"сбой: {r.error}" if r.error else ", ".join(r.wrong) or "нет"
        rows.append(f"| {r.id} {r.title} | {r.fields} | {problems} | {r.seconds:.1f} |")
    return "\n".join(rows) + "\n"


async def main() -> None:
    parser = argparse.ArgumentParser(description="Точность распознавания на образцах")
    parser.add_argument("--yes", action="store_true", help="согласен на платные запросы")
    args = parser.parse_args()
    settings = Settings()
    model = settings.model
    text, photo = make_steps(settings)
    if text:  # очередь: каждый документ читает первая свободная модель
        model = ", ".join(dict.fromkeys(step.model for step in text + photo))
    items = json.loads((SAMPLES_DIR / "manifest.json").read_text("utf-8"))
    if settings.demo:
        raise SystemExit("Нужен хотя бы один ключ модели в .env")
    if not args.yes:
        raise SystemExit(f"Будет {len(items)} платных запросов к {model}. Добавьте --yes.")

    # Лимит токенов в минуту свой у каждой модели: PDF и фото идут двумя
    # очередями, внутри очереди по одному.
    async def queue(part: list[dict[str, Any]]) -> list[Result]:
        return [await check(settings, item) for item in part]

    pdfs = [item for item in items if item["file"].endswith(".pdf")]
    photos = [item for item in items if item not in pdfs]
    done = await asyncio.gather(queue(pdfs), queue(photos))
    results = [result for part in done for result in part]
    text = report(model, results)
    path = SAMPLES_DIR.parent / "docs" / "accuracy.md"
    path.write_text(text, encoding="utf-8", newline="\n")
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    print(text, f"Записано в {path}", sep="\n")


if __name__ == "__main__":
    asyncio.run(main())
