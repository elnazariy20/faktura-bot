FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml ./
COPY faktura ./faktura
COPY samples ./samples
RUN pip install --no-cache-dir -e . \
    && useradd --create-home bot && mkdir data && chown bot data
USER bot
VOLUME /app/data
CMD ["python", "-m", "faktura"]
