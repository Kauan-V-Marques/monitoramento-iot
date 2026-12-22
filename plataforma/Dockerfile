FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
COPY pyproject.toml ./
COPY plataforma ./plataforma
RUN pip install --no-cache-dir . && useradd --create-home app

USER app
EXPOSE 8000

# /api/saude answers 503 when the database is down; urllib turns that into a non-zero exit
HEALTHCHECK --interval=15s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/saude', timeout=4)"

CMD ["python", "-m", "plataforma", "--porta", "8000"]
