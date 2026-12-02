FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    VIBRATION_DATA_ROOT=/data

WORKDIR /app

# 预置数据根并把属主交给 uid 1000：默认 Compose 仍以 root 运行（兼容既有
# root 属主的数据卷）；docker-compose.perm-demo.yml 以 1000:1000 运行时，
# 全新命名卷会按此目录权限初始化，chmod 000 才能对服务进程真实生效。
RUN mkdir -p /data && chown -R 1000:1000 /data

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY templates ./templates
COPY static ./static
COPY docker/entrypoint.sh ./entrypoint.sh
RUN chmod +x ./entrypoint.sh

EXPOSE 8000
ENTRYPOINT ["./entrypoint.sh"]
