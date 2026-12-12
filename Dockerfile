FROM python:3.11-slim

WORKDIR /app

# Установка системных зависимостей (если понадобятся)
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    && rm -rf /var/lib/apt/lists/*

# Python зависимости
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Код приложения
COPY . .

# Постоянное хранилище для базы данных
VOLUME /data

CMD ["python", "src/code.py"]