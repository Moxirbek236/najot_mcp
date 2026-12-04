FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 MCP_TRANSPORT=http STATE_DIR=/data PORT=8000
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY server.py .
RUN useradd -m app && mkdir /data && chown app /data
USER app
VOLUME /data
EXPOSE 8000
CMD ["python", "server.py"]
