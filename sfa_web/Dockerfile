# 两阶段构建：先把依赖编成 wheel，运行镜像里不带 build-essential。
FROM python:3.11-slim AS builder

ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /build
COPY sfa_web/requirements.txt ./requirements.txt
# Gate 23A：本地 OCR 引擎 rapidocr-onnxruntime（纯 CPU ONNX，不安装 PaddlePaddle）。
# rapidocr 声明的 opencv-python（非 headless）会覆盖 opencv-python-headless 并引入 libGL 依赖，
# 因此主依赖照常构建 wheel，rapidocr 用 --no-deps 单独构建，其 ONNX 运行库依赖在下方显式列出。
RUN grep -v '^rapidocr-onnxruntime' requirements.txt > /tmp/req-base.txt \
 && pip wheel --wheel-dir /wheels -r /tmp/req-base.txt \
 && pip wheel --wheel-dir /wheels --no-deps rapidocr-onnxruntime==1.4.4 \
 && pip wheel --wheel-dir /wheels onnxruntime==1.32.0 pyclipper==1.4.0 shapely==2.2.0 \
      six==1.17.0 tqdm==4.70.2 flatbuffers==26.12.11 protobuf==7.37.1


FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# tesseract 与中文包是 main 分支 OCR 链路的硬依赖；
# libusb 是 hdc 的动态依赖（即便只用 TCP，加载阶段也会解析该符号）。
# Gate 12F：headless JRE 供 AGC 自动重签脚本（hap-sign-tool.jar）在容器内执行；
# Debian trixie 基础镜像中 openjdk-17-jre-headless 不可用，使用 default-jre-headless（21）。
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      tesseract-ocr tesseract-ocr-chi-sim tesseract-ocr-eng \
      libusb-1.0-0 curl ca-certificates tini tzdata \
      default-jre-headless \
 && apt-get clean \
 && rm -rf /var/lib/apt/lists/*

COPY --from=builder /wheels /wheels
COPY sfa_web/requirements.txt /tmp/requirements.txt
RUN grep -v '^rapidocr-onnxruntime' /tmp/requirements.txt > /tmp/req-base.txt \
 && pip install --no-index --find-links=/wheels -r /tmp/req-base.txt \
 && pip install --no-index --find-links=/wheels --no-deps rapidocr-onnxruntime==1.4.4 \
 && pip install --no-index --find-links=/wheels onnxruntime==1.32.0 pyclipper==1.4.0 \
      shapely==2.2.0 six==1.17.0 tqdm==4.70.2 flatbuffers==26.12.11 protobuf==7.37.1 \
 && rm -rf /wheels /tmp/requirements.txt /tmp/req-base.txt

# 可选：在 arm64 主机上运行 x86_64 版 hdc（官方 SDK 只提供 x86_64 的 hdc）。
# Buildx 会注入 TARGETARCH；arm64 目标自动开启，amd64 目标不装这一层。
ARG TARGETARCH
ARG ENABLE_AMD64_EMU=0
RUN if [ "${TARGETARCH:-amd64}" = "arm64" ] || [ "$ENABLE_AMD64_EMU" = "1" ]; then \
      dpkg --add-architecture amd64 \
      && echo "deb [arch=amd64] http://deb.debian.org/debian bookworm main" \
           > /etc/apt/sources.list.d/amd64.list \
      && apt-get update \
      && apt-get install -y --no-install-recommends \
           qemu-user-static libc6:amd64 libstdc++6:amd64 libatomic1:amd64 \
           libgcc-s1:amd64 libusb-1.0-0:amd64 \
      && apt-get clean && rm -rf /var/lib/apt/lists/*; \
    fi

# hdc 不在镜像里，需要外部提供：要么构建期注入，要么用卷挂载（推荐）。
#   --build-arg HDC_URL=https://内网/hdc
ARG HDC_URL=""
RUN if [ -n "$HDC_URL" ]; then \
      curl -fsSL -o /usr/local/bin/hdc "$HDC_URL" && chmod 0755 /usr/local/bin/hdc; \
    fi

RUN useradd --uid 10001 --create-home --shell /usr/sbin/nologin sfa

WORKDIR /app
# 业务核心（farm.py / page_positions.py 等）必须在，适配层只读加载
COPY --chown=sfa:sfa . /app

RUN mkdir -p /data && chown -R sfa:sfa /data

USER sfa

# 统一东八区：日志与倒计时都以北京时间输出
ENV TZ=Asia/Shanghai \
    SFA_DATA_DIR=/data \
    SFA_DB=/data/sfa.db \
    SFA_BIND_HOST=127.0.0.1 \
    SFA_BIND_PORT=8100 \
    SFA_HDC=/usr/local/bin/hdc

EXPOSE 8100

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request as u; u.urlopen('http://127.0.0.1:8100/healthz', timeout=3)"

ENTRYPOINT ["tini", "--"]
CMD ["python", "-m", "sfa_web.run"]