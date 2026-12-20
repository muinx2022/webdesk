FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

RUN groupadd --system webdesk \
    && useradd --system --gid webdesk --create-home --home-dir /home/webdesk webdesk

COPY requirements-server.txt ./
RUN pip install --no-cache-dir -r requirements-server.txt

COPY --chown=webdesk:webdesk server ./server
COPY --chown=webdesk:webdesk web ./web

USER webdesk

EXPOSE 17890

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:17890/api/health', timeout=3).read()"

CMD ["python", "-m", "uvicorn", "server.main:app", "--host", "0.0.0.0", "--port", "17890", "--proxy-headers", "--forwarded-allow-ips", "*"]
