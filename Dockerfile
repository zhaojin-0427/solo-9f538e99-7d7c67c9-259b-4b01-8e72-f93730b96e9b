FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATABASE_PATH=/data/gallery.db

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY schema.sql .

RUN mkdir -p /data
VOLUME ["/data"]

EXPOSE 8000

# 首次启动自动建库，随后由 gunicorn 提供服务
# threads>1 时 gunicorn 使用 gthread 工作模式：一张照片慢传只占一个线程，
# 其他馆员的移柜/签出请求照常处理；--timeout 给慢上传留足余量
CMD ["sh", "-c", "python -c \"from app.db import init_db; init_db('/data/gallery.db')\" && gunicorn --bind 0.0.0.0:8000 --workers 2 --threads 4 --timeout 120 app.wsgi:app"]
