FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOST=0.0.0.0 \
    PORT=6100 \
    FLASK_DEBUG=0 \
    PYMONEY_DB_PATH=/app/data/pymoney.db

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py database.py ./
COPY services/ ./services/
COPY templates/ ./templates/

RUN mkdir -p /app/data

EXPOSE 6100

CMD ["python", "app.py"]
