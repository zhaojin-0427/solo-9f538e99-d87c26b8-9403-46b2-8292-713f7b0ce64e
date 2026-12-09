# 只读 FAT16 录音取回服务
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    IMAGE_ROOT=/data \
    SPILL_DIR=/spill \
    SPILL_VOLUMES="old:/spill-old,new:/spill-new" \
    SPILL_ACTIVE_VOLUME=old

WORKDIR /srv

# 非 root 运行；镜像目录只读挂载，两个暂存卷（old/new）为独立可写命名卷
RUN useradd --create-home --uid 10001 appuser \
    && mkdir -p /data /spill /spill-old /spill-new \
    && chown -R appuser:appuser /spill /spill-old /spill-new /srv

COPY requirements.txt /srv/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY app /srv/app
RUN chown -R appuser:appuser /srv/app

USER appuser
EXPOSE 8000

# 单 worker：作业计数器保存在进程内，且便于稳定核算峰值 RSS
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--no-access-log"]
