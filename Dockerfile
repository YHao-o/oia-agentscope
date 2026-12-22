ARG PYTHON_BASE_IMAGE=registry.ccdc.cn:5000/library/python:3.13-slim-tools-ppt

# ---- 构建阶段：仅使用随项目分发的离线 wheel ----
FROM ${PYTHON_BASE_IMAGE} AS builder

WORKDIR /build

COPY offline-bundle/manifests/requirements-resolved.txt ./requirements-resolved.txt
COPY offline-bundle/python/wheels/ /opt/offline-wheels/

RUN python -m pip install \
        --no-cache-dir \
        --no-index \
        --find-links=/opt/offline-wheels \
        --requirement requirements-resolved.txt \
        --target /build/deps

# ---- 运行阶段 ----
FROM ${PYTHON_BASE_IMAGE}

LABEL maintainer="yuanhao"

# Debian 13 (trixie) / amd64 的 LibreOffice、中文字体、docker.io 及递归运行依赖。
# 用 apt 本地源安装而非 dpkg -i 直装：dpkg 不做依赖拓扑排序，
# Pre-Depends 链（ucf → libreoffice-common → writer/calc/impress）会因
# 字母序错位而拒装；apt 会按正确顺序（含 Pre-Depends 分阶段）处理。
# Packages 为预生成的本地源索引（含各 deb 的元数据与校验和）。
# apt 仅读取本地源（sourcelist 指向本目录、sourceparts 置空），构建期间不访问 Debian 网络源。
COPY offline-bundle/apt/debs/ /opt/offline-debs/
RUN echo "deb [trusted=yes] file:/opt/offline-debs ./" > /etc/apt/sources.list.d/local-debs.list && \
    APT_OPTS="-o Dir::Etc::sourcelist=/etc/apt/sources.list.d/local-debs.list -o Dir::Etc::sourceparts=/dev/null -o APT::Get::List-Cleanup=0" && \
    apt-get update $APT_OPTS && \
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends $APT_OPTS \
        libreoffice-writer libreoffice-calc libreoffice-impress fonts-noto-cjk \
        docker.io docker-cli && \
    rm -rf /opt/offline-debs /etc/apt/sources.list.d/local-debs.list /var/lib/apt/lists/*

WORKDIR /app

# 拷贝 Python 依赖
COPY --from=builder /build/deps /usr/local/lib/python3.13/site-packages

# 拷贝应用代码
COPY app/ ./app/
COPY config/ ./config/
COPY skills/ ./skills/
COPY tools/ ./tools/
COPY scripts/ ./scripts/

# 创建工作区目录
RUN mkdir -p /data/docker-workspaces

EXPOSE 7010

# .env 通过 --env-file 或 volume 挂载注入，不打入镜像
CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "7010"]
