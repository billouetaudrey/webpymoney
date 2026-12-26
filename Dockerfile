FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOST=0.0.0.0 \
    PORT=6100 \
    FLASK_DEBUG=0 \
    PYMONEY_DB_PATH=/app/data/pymoney.db \
    WOOB_WORKDIR=/app/woob_data

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py database.py sync_bank.py update_woob.py exemple_mensualites.csv VERSION ./
COPY services/ ./services/
COPY static/ ./static/
COPY templates/ ./templates/

RUN mkdir -p /app/data /app/woob_data

EXPOSE 6100

CMD ["python", "app.py"]
