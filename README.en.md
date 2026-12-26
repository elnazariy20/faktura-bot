# Faktura Bot

[Русский](README.md)

A Telegram bot that reads invoices (PDF or photo), checks the arithmetic and tax IDs, and exports to Excel and XML after a person confirms the result. The bot's interface is in Russian. Try it: [@kamyuter_exsel_bot](https://t.me/kamyuter_exsel_bot), command `/demo`.

| Input (the printed total is wrong on purpose) | Excel export |
|---|---|
| ![Invoice](docs/img/invoice.png) | ![Excel](docs/img/excel.png) |

## How it works

1. **Read.** A language model copies the printed fields without calculating or correcting anything; numbers and dates are put into one standard format. Anything not visible stays empty. PDF columns come from the drawn table lines, so empty cells in official Russian forms do not shift the numbers.
2. **Check.** Plain `Decimal` code, no AI: quantity × price, VAT, totals, and Russian tax ID check digits (length only for Uzbekistan and Kyrgyzstan).
3. **Confirm.** Nothing is stored until the user presses Save. Header and line fields can be corrected in the chat, and the checks run again. If there is not enough data for a check, the bot says what was not checked.
4. **Export.** `/export` returns an Excel file with all documents and line items. A button under each document returns XML.

The bot warns when the same document (tax ID, number and date) was already saved.

## Run it

Python 3.10+ is required.

```bash
python -m venv .venv
.venv/Scripts/pip install -e ".[dev]"     # Linux/macOS: .venv/bin/pip
cp .env.example .env                      # set FB_BOT_TOKEN from @BotFather
.venv/Scripts/python -m faktura
```

Without a model key the bot runs in demo mode: `/demo` walks through 12 fictional samples with pre-recorded answers, and each card is labelled "ДЕМО". With a key it reads any invoice:

- `GROQ_API_KEY`: `gpt-oss-120b` reads PDFs that contain text; `qwen3.8-27b` reads photos and scans (up to 3 pages), because `gpt-oss-120b` cannot see images.
- `GEMINI_API_KEY`: `gemini-3.8-flash`, `gemini-3.6-flash` and `gemini-4-hydrogen` read PDFs and photos.
- `ZAI_API_KEY`: `glm-4.7-flash` and `glm-4.5-flash` read PDFs that contain text; `glm-4.6v-flash` reads photos and scans.
- Several keys form a queue in this order: when one model hits its limit or is down, the next one reads the document.
- `ANTHROPIC_API_KEY`: Claude reads everything. Used when there are no other keys.

Tests: `.venv/Scripts/python -m pytest -q`

## Accuracy

On the 12 fictional samples in `samples/`, 599 of 601 fields were read correctly (Groq, 25 Dec 2026). These are 9 PDFs and 3 simulated photos, and the prompt was tuned on them, so real documents may score lower. The bot was also run on 4 third-party PDFs found online (filled-in УПД and ТОРГ-12 forms): number, date, quantities, prices and totals were correct in all four, with small slips in names. Column parsing was fixed using these files, so this is not an independent measurement. Details: [docs/accuracy.md](docs/accuracy.md). To repeat it (12 API requests), run `scripts/eval.py --yes`.

## Limits

- The XML is a simple format of our own (described in `faktura/export.py`). Loading it into 1C needs an import rule for the specific configuration, and it has not been tested in a real 1C.
- Documents are sent to the model provider (Google, Groq, Z.ai or Anthropic). On the free Gemini tier Google uses submitted data to improve its models. Agree this with the client before using real ones.
- Table rows cannot be added or removed in the chat. A separate discount column triggers a line warning to review by hand.
- Files up to 20 MB, PDFs up to 10 pages. Unconfirmed cards live in memory and are lost on restart.
- Free models get overloaded. Groq reads first; if it stays silent for 30 seconds (15 for photos), the document goes to Gemini. Gemini can hang for minutes at peak times, so it is limited too: 30 seconds (40 for photos), then Z.ai. A photo takes a minute at most; if no model has answered by then, the bot asks to resend it in 5 minutes and does not count the attempt. Z.ai is the last resort: slower and more error-prone, especially on photos. The arithmetic checks catch wrong sums; compare names and numbers with the document.
- Photos are less reliable than PDFs: small digits can be misread in a way that still adds up, so every photo card asks the user to compare it with the paper. Sideways and upside-down photos are turned upright before reading; if the bot cannot tell which way is up, it asks for a straight photo (blurry or handwritten ones may be refused). For scanned PDFs this applies to the Gemini, Groq and Z.ai readers.
- The Docker image is built in CI but the bot itself runs as a systemd service. The unit is in [deploy/](deploy/faktura-bot.service); it also needs the packages `tesseract-ocr tesseract-ocr-rus tesseract-ocr-eng`, which are used to find which way is up. Without them sideways photos are refused and upside-down ones go unnoticed.

## Installing on the client's server

Documents can be read by a model running on the client's own hardware: vLLM, Ollama or any other server with an OpenAI-compatible API. The model must support images.

```
LOCAL_BASE_URL=http://localhost:11434/v1
LOCAL_MODEL=qwen3.5:9b
LOCAL_API_KEY=            # only if the model server requires one
```

Measured on 26 Dec 2026 on the 12 documents in `samples/`, Ollama, Tesla T4 cards:

| Model | Correct fields | Video memory | One-page document |
|---|---|---|---|
| `qwen3.5:9b` | 589 of 601 | 7 GB | 16–27 s, one photo 58 s |
| `qwen3.8:27b` | 599 of 601 | 20 GB (two cards) | 21–38 s |

The first document after a start waits 2–3 minutes for the model to load. Both models also read 9 third-party PDFs from public sources. Quantities, prices and amounts are right in all nine. At first `qwen3.5:9b` misread or invented a quantity or price in four of them, so the bot now takes line numbers straight from the form's columns. The code was fixed using these files, so this is not an independent test. Expect lower accuracy on real documents.

- While `LOCAL_BASE_URL` is set, Gemini, Groq, Z.ai and Claude are never called, even if their keys are still in `.env`. If the local model is down, the bot says so and sends the document nowhere else. With incomplete settings the bot refuses to start.
- Start Ollama with `OLLAMA_CONTEXT_LENGTH=16384`; with the default context long documents are silently cut.
- The file itself still arrives through Telegram's servers.
- Photos get 60 seconds in total. On slow hardware raise `FB_PHOTO_TIME`.
- If the model runs on another machine, keep its port off the internet or use https.
- Measure accuracy with `python scripts/eval.py --yes`; it depends on the model.

All companies, people and tax IDs in `samples/` are fictional.
