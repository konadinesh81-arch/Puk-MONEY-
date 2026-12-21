FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=5000

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    libopus0 \
    libopus-dev \
    gcc \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip \
    && pip uninstall -y discord.py-self || true \
    && pip install --no-cache-dir -r requirements.txt

COPY app.py .
COPY static/ ./static/

RUN mkdir -p /app/data /app/uploads

EXPOSE 5000

CMD ["gunicorn", "--worker-class", "gthread", "--workers", "1", "--threads", "16", "--timeout", "120", "--bind", "0.0.0.0:5000", "app:app"]
