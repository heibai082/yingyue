FROM python:3.12-slim

WORKDIR /app
RUN pip install --no-cache-dir cryptography

COPY server.py source_engine.py server_extras.py ./
# 书源每日任务：拉新（source_hub）+ 体检（source_health）+ 编排（source_daily）
# 漏拷任何一个都会在容器里 ModuleNotFoundError 无限重启（1.4 时踩过一次）
COPY source_hub.py source_health.py source_daily.py ./
COPY static ./static

ENV DATA_DIR=/data \
    PORT=8090 \
    BACKUP_KEEP=14 \
    PYTHONUNBUFFERED=1

VOLUME ["/data"]
EXPOSE 8090

HEALTHCHECK --interval=30s --timeout=3s --start-period=5s \
  CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8090/api/health',timeout=3)" || exit 1

CMD ["python", "server.py"]
