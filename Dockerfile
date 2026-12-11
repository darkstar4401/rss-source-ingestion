FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY pyproject.toml README.md ./
COPY src/ ./src/
RUN pip install --no-cache-dir . \
    && mkdir /state \
    && chown 10001:10001 /state
USER 10001:10001
ENTRYPOINT ["rss-ingest"]
CMD ["--sources", "/config/sources.json", "--state", "/state/feeds.sqlite"]
