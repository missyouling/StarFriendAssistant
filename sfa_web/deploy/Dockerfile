# 两阶段构建：先把依赖编成 wheel，运行镜像里不带 build-essential。
FROM python:3.12-slim AS builder

ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /build
COPY sfa_web/requirements.txt ./requirements.txt
RUN pip wheel --wheel-dir /wheels -r requirements.txt


FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# tesseract 与中文包是 main 分支 OCR 链路的硬依赖
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      tesseract-ocr tesseract-ocr-chi-sim tesseract-ocr-eng \
      ca-certificates tini \
 && apt-get clean \
 && rm -rf /var/lib/apt/lists/*

COPY --from=builder /wheels /wheels
COPY sfa_web/requirements.txt /tmp/requirements.txt
RUN pip install --no-index --find-links=/wheels -r /tmp/requirements.txt \
 && rm -rf /wheels /tmp/requirements.txt

RUN useradd --uid 10001 --create-home --shell /usr/sbin/nologin sfa

WORKDIR /app
# 业务核心（farm.py / page_positions.py 等）必须在，适配层只读加载
COPY --chown=sfa:sfa . /app

RUN mkdir -p /data && chown -R sfa:sfa /data

USER sfa

ENV SFA_DATA_DIR=/data \
    SFA_DB=/data/sfa.db \
    SFA_BIND_HOST=127.0.0.1 \
    SFA_BIND_PORT=8100

EXPOSE 8100

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request as u; u.urlopen('http://127.0.0.1:8100/healthz', timeout=3)"

ENTRYPOINT ["tini", "--"]
CMD ["python", "-m", "sfa_web.run"]