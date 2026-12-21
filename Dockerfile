# Для Bothost без кастомного Dockerfile платформа сгенерирует свой образ и запустит main.py.
# Если включена галочка «Использовать собственный Dockerfile», сборка идёт по этому файлу
# (CMD запускает ту же точку входа python main.py).
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=Europe/Moscow

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

RUN mkdir -p /app/data && chmod 777 /app/data

EXPOSE 3000

CMD ["python", "main.py"]
