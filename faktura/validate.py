"""Арифметическая проверка счёта-фактуры и ИНН. Ничего не исправляет, только сообщает."""

from __future__ import annotations

import re
from decimal import ROUND_HALF_UP, Decimal

from faktura.models import Invoice, Issue, IssueCode, Line

TOLERANCE = Decimal("0.01")
HALF_CENT = Decimal("0.005")
# Валюты, по которым известен формат ИНН. В других странах проверять его нечем.
_KNOWN_CURRENCIES = ("RUB", "UZS", "KGS")

# Длина ИНН продавца по валюте документа. Для других валют формат неизвестен.
_INN_LENGTHS = {"RUB": (10, 12), "UZS": (9, 14), "KGS": (14,)}
_CENT = Decimal("0.01")
_ZERO = Decimal(0)
_COMMON_RATES = tuple(Decimal(rate) for rate in (5, 7, 10, 12, 15, 18, 20, 22))

_W10 = (2, 4, 10, 3, 5, 9, 4, 6, 8)
_W11 = (7, 2, 4, 10, 3, 5, 9, 4, 6, 8)
_W12 = (3, 7, 2, 4, 10, 3, 5, 9, 4, 6, 8)


def _check_digit(digits: list[int], weights: tuple[int, ...]) -> int:
    return sum(w * d for w, d in zip(weights, digits, strict=False)) % 11 % 10


def inn_ok(inn: str) -> bool:
    """10 и 12 цифр (РФ) — с контрольными числами; 9 (UZ) и 14 (KG) — только длина."""
    if not re.fullmatch(r"[0-9]+", inn) or len(set(inn)) == 1:
        return False
    d = [int(c) for c in inn]
    if len(d) == 10:
        return d[9] == _check_digit(d, _W10)
    if len(d) == 12:
        return d[10] == _check_digit(d, _W11) and d[11] == _check_digit(d, _W12)
    return len(d) in (9, 14)


def _money(value: Decimal) -> str:
    """1234.5 -> «1 234,50»; лишние знаки после запятой не отбрасываются."""
    exponent = value.as_tuple().exponent
    places = max(2, -exponent) if isinstance(exponent, int) else 2
    return f"{value:,.{places}f}".replace(",", " ").replace(".", ",")


def _number(value: Decimal) -> str:
    text = f"{value:,f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text.replace(",", " ").replace(".", ",")


def _round(value: Decimal) -> Decimal:
    return value.quantize(_CENT, rounding=ROUND_HALF_UP)


def _differs(a: Decimal, b: Decimal, tolerance: Decimal = TOLERANCE) -> bool:
    return abs(a - b) > tolerance


def _issue(code: IssueCode, message: str, line_no: int | None = None) -> Issue:
    return Issue(code=code, message=message, line_no=line_no)


def _inn_is_checkable(inv: Invoice) -> bool:
    return inv.currency is None or inv.currency in _KNOWN_CURRENCIES


def _vat_on_top(net: Decimal, rate: Decimal) -> Decimal:
    return _round(net * rate / 100)


def _vat_inside(gross: Decimal, rate: Decimal) -> Decimal:
    return _round(gross * rate / (100 + rate))


def _vat_place(total: Decimal, vat: Decimal, rate: Decimal | None) -> str:
    """Как посчитан НДС: "top" сверху суммы, "inside" внутри неё, "" неясно."""
    rates = (rate,) if rate is not None else _COMMON_RATES
    top = any(not _differs(vat, _vat_on_top(total, r)) for r in rates)
    inside = any(not _differs(vat, _vat_inside(total, r)) for r in rates)
    return "" if top == inside else "top" if top else "inside"


def net_rows(inv: Invoice) -> list[bool]:
    """Для каждой строки: её сумма напечатана без НДС, а НДС стоит отдельно.

    Сначала смотрим, сверху или изнутри посчитан НДС. Если это не помогло, решает
    количество × цена = сумма. Итог документа важнее обоих признаков.
    """
    line_sum = _line_sum(inv)
    cents = TOLERANCE * max(1, len(inv.lines))

    def adds_up_to(total: Decimal | None) -> bool:
        return line_sum is not None and total is not None and not _differs(line_sum, total, cents)

    if adds_up_to(inv.total_gross):  # строки складываются в итог, значит, НДС уже внутри
        return [False] * len(inv.lines)

    def is_net(line: Line) -> bool:
        if line.total is None or not line.vat:
            return False
        place = _vat_place(line.total, line.vat, line.vat_rate)
        if place:
            return place == "top"
        if line.qty is None or line.price is None:
            return adds_up_to(inv.total_net)
        tolerance = TOLERANCE + abs(line.qty) * HALF_CENT
        return not _differs(_round(line.qty * line.price), line.total, tolerance)

    return [is_net(line) for line in inv.lines]


def row_totals(inv: Invoice) -> list[Decimal | None]:
    """Суммы строк с НДС: напечатанные или «сумма без НДС + НДС»."""
    return [
        line.total + line.vat if net and line.total is not None and line.vat else line.total
        for line, net in zip(inv.lines, net_rows(inv), strict=True)
    ]


def _line_matches(line: Line, qty: Decimal, price: Decimal, total: Decimal) -> bool:
    """Цена может быть без НДС или с НДС, а сумма НДС по строке может быть не напечатана.

    Пересчитанная на НДС цена округлена до копеек, поэтому погрешность растёт с количеством.
    """
    amount = _round(qty * price)
    if not line.vat_rate and not line.vat:
        return not _differs(amount, total)
    net = total - (line.vat or _ZERO)
    if line.vat is None and line.vat_rate and line.vat_rate > 0:
        net = _round(total * 100 / (100 + line.vat_rate))
    tolerance = TOLERANCE + abs(qty) * HALF_CENT
    return not _differs(amount, total, tolerance) or not _differs(amount, net, tolerance)


def _check_line(no: int, line: Line, net: bool) -> list[Issue]:
    issues: list[Issue] = []
    absent = [
        label
        for label, value in (("наименование", line.name), ("сумма", line.total))
        if value is None
    ]
    if absent:
        issues.append(_issue("MISSING", f"Строка {no}: не указано: {', '.join(absent)}", no))
    total, vat, rate = line.total, line.vat, line.vat_rate
    if total is None:
        return issues
    if line.qty is not None and line.price is not None:
        if not _line_matches(line, line.qty, line.price, total):
            text = (
                f"Строка {no}: {_number(line.qty)} × {_money(line.price)} = "
                f"{_money(_round(line.qty * line.price))}, а в документе {_money(total)}"
            )
            if vat:
                text += f" (без НДС {_money(total - vat)})"
            issues.append(_issue("LINE_MISMATCH", text, no))
    if rate is not None and rate >= 0 and vat is not None:
        expected = _vat_on_top(total, rate) if net else _vat_inside(total, rate)
        rounded = _vat_on_top(total if net else total - vat, rate)
        if _differs(vat, expected) and _differs(vat, rounded):
            text = (
                f"Строка {no}: НДС {_number(rate)}% от суммы {_money(total)} должен быть "
                f"{_money(expected)}, а в документе {_money(vat)}"
            )
            issues.append(_issue("VAT_MISMATCH", text, no))
    return issues


def _line_sum(inv: Invoice) -> Decimal | None:
    """Сумма строк или None, если хотя бы у одной строки сумма не указана."""
    totals = [line.total for line in inv.lines if line.total is not None]
    return sum(totals, _ZERO) if totals and len(totals) == len(inv.lines) else None


def _tax_below(inv: Invoice) -> bool:
    """Строки без налога, налог только в итогах: сумма строк + НДС = всего."""
    line_sum = _line_sum(inv)
    if not inv.total_vat or line_sum is None or any(line.vat is not None for line in inv.lines):
        return False
    if inv.total_gross is not None and not _differs(line_sum + inv.total_vat, inv.total_gross):
        return True
    return (  # итог неверный, но видно, что строки складываются в сумму без НДС
        inv.total_net is not None
        and not _differs(line_sum, inv.total_net)
        and (inv.total_gross is None or _differs(line_sum, inv.total_gross))
    )


def _vat_by_lines(inv: Invoice) -> Decimal | None:
    """НДС по строкам: напечатанный или посчитанный по ставке. None = данных нет."""
    if not any(line.vat is not None or line.vat_rate is not None for line in inv.lines):
        return None
    result, on_top = _ZERO, _tax_below(inv)
    for line in inv.lines:
        if line.vat is not None:
            result += line.vat
        elif line.vat_rate is not None and line.vat_rate >= 0:
            if line.total is None:
                return None
            base = 100 if on_top else 100 + line.vat_rate
            result += _round(line.total * line.vat_rate / base)
    return result


def _check_totals(inv: Invoice) -> list[Issue]:
    issues: list[Issue] = []

    def add(text: str) -> None:
        issues.append(_issue("TOTAL_MISMATCH", text))

    net, vat, gross = inv.total_net, inv.total_vat, inv.total_gross
    line_vat = _vat_by_lines(inv)
    totals = [total for total in row_totals(inv) if total is not None]
    line_sum = sum(totals, _ZERO) if totals and len(totals) == len(inv.lines) else None
    if line_sum is not None and vat is not None and _tax_below(inv):
        line_sum += vat
    cents = TOLERANCE * max(1, len(inv.lines))  # НДС в каждой строке округлён отдельно
    both = net + vat if net is not None and vat is not None else None
    if gross is not None and both is not None and _differs(both, gross):
        add(
            f"Без НДС {_money(net or _ZERO)} + НДС {_money(vat or _ZERO)} = {_money(both)}, "
            f"а итого в документе {_money(gross)}, разница {_money(abs(gross - both))}"
        )
        if line_sum is not None and not _differs(line_sum, both, cents):
            return issues  # строки сходятся, неверен только итог
    if gross is not None and line_sum is not None and _differs(line_sum, gross, cents):
        add(
            f"Сумма строк {_money(line_sum)}, а итого в документе {_money(gross)}, "
            f"разница {_money(abs(gross - line_sum))}"
        )
    if vat is not None and line_vat is not None and not issues:
        if _differs(line_vat, vat, cents):
            add(f"Сумма НДС по строкам {_money(line_vat)}, а в итоге документа {_money(vat)}")
    # Только если выше ошибок нет: иначе это та же неверная сумма второй раз.
    if issues or gross is None or both is not None:
        return issues
    if net is not None:
        expected = line_vat or _ZERO
        if _differs(gross - net, expected, cents):
            add(
                f"Итого {_money(gross)} больше суммы без НДС {_money(net)} на "
                f"{_money(gross - net)}, а НДС по документу {_money(expected)}"
            )
    elif vat is not None and vat and abs(vat) >= abs(gross):
        add(f"НДС {_money(vat)} не может быть больше итога {_money(gross)}")
    return issues


def unchecked(inv: Invoice) -> list[str]:
    """Что проверить не удалось, потому что в документе не хватает данных."""
    notes = []
    rows = [
        str(no)
        for no, line in enumerate(inv.lines, 1)
        if line.total is not None and (line.qty is None or line.price is None)
    ]
    if rows:
        shown = ", ".join(rows[:10]) + (" …" if len(rows) > 10 else "")
        notes.append(f"количество × цена (строки: {shown})")
    if inv.total_vat is not None and inv.total_net is None and _vat_by_lines(inv) is None:
        if not _tax_below(inv):
            notes.append("итоговый НДС")
    if inv.seller.inn is not None and not _inn_is_checkable(inv):
        notes.append("ИНН продавца")
    return notes


def validate(inv: Invoice) -> list[Issue]:
    issues = [
        _issue("MISSING", f"Не указано: {label}")
        for label, value in (
            ("номер документа", inv.number),
            ("дата документа", inv.date),
            ("наименование продавца", inv.seller.name),
            ("ИНН продавца", inv.seller.inn),
            ("итоговая сумма", inv.total_gross),
        )
        if value is None
    ]
    if _inn_is_checkable(inv):
        for role, inn in (("продавца", inv.seller.inn), ("покупателя", inv.buyer.inn)):
            if inn is not None and not inn_ok(inn):
                issues.append(_issue("BAD_INN", f"Неверный ИНН {role}: {inn}"))
        seller = inv.seller.inn or ""
        if len(seller) == 9 and inn_ok(seller) and inv.currency in ("RUB", "KGS"):
            text = f"Проверьте ИНН продавца: {seller}. 9 цифр бывает только в Узбекистане"
            issues.append(_issue("BAD_INN", text))
    if not inv.lines:
        issues.append(_issue("NO_LINES", "В документе нет строк с товарами или услугами"))
    # Числа меньше 1e12 (models.MAX_NUMBER), поэтому точности Decimal хватает.
    for no, (line, net) in enumerate(zip(inv.lines, net_rows(inv), strict=True), 1):
        issues += _check_line(no, line, net)
    return issues + _check_totals(inv)
