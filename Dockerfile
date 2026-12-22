FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8080

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    libopus0 \
    libffi-dev \
    build-essential \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
RUN mkdir -p data uploads uploads/avatars static

EXPOSE 8080

CMD ["sh", "-c", "gunicorn --worker-class gthread --threads 8 --workers 1 --timeout 120 --bind 0.0.0.0:${PORT:-8080} app:app"]
