FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 MCP_TRANSPORT=http STATE_DIR=/data PORT=8000 PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH=/usr/bin/chromium
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends chromium fonts-liberation nodejs npm unar && rm -rf /var/lib/apt/lists/*
COPY requirements.txt package.json ./
RUN pip install --no-cache-dir -r requirements.txt && npm install --omit=dev
COPY server.py keep_alive.js start.sh ./
RUN chmod +x /app/start.sh && useradd -m app && mkdir /data && chown app /data
USER app
VOLUME /data
EXPOSE 8000
CMD ["/app/start.sh"]
