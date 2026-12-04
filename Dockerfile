FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY agent.py db.py server.py ./
COPY static ./static
# Cloud Run sets PORT. The demo ledger (SQLite) lives in the container and resets on a new instance.
CMD exec uvicorn server:app --host 0.0.0.0 --port ${PORT:-8080} --ws-ping-interval 20
