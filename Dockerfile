FROM python:3.12-slim
WORKDIR /app
# Tesseract определяет, где у фото верх
RUN apt-get update \
    && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-rus tesseract-ocr-eng \
    && rm -rf /var/lib/apt/lists/*
COPY pyproject.toml ./
COPY faktura ./faktura
COPY samples ./samples
RUN pip install --no-cache-dir -e . \
    && useradd --create-home bot && mkdir data && chown bot data
USER bot
VOLUME /app/data
CMD ["python", "-m", "faktura"]
