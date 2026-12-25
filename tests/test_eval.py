import importlib.util
from pathlib import Path

from faktura.models import Invoice

PATH = Path(__file__).resolve().parent.parent / "scripts" / "eval.py"
spec = importlib.util.spec_from_file_location("eval_script", PATH)
ev = importlib.util.module_from_spec(spec)
import sys  # noqa: E402

sys.modules["eval_script"] = ev  # нужен dataclass
spec.loader.exec_module(ev)

A = Invoice.model_validate({"number": "1", "lines": [{"name": "Стол", "qty": "2,00"}]})


def test_compare():
    fields, wrong = ev.compare(A, A.model_copy(deep=True))
    assert (fields, wrong) == (3, [])
    b = Invoice.model_validate({"number": "2", "lines": [{"name": "Стол", "qty": "2"}] * 2})
    fields, wrong = ev.compare(A, b)
    assert fields == 5 and wrong == ["lines.1.name", "lines.1.qty", "number"]


def test_report_counts_failures_as_wrong():
    ok = ev.Result("01", "a", fields=8, wrong=["number"], tokens_in=1_000_000)
    bad = ev.Result("02", "b", fields=2, error="ServiceDown")
    text = ev.report("claude-opus-5-6", [ok, bad])
    assert "7 из 10 (70.0%)" in text and "0 из 2" in text
    assert "$4.000" in text and "сбой: ServiceDown" in text
