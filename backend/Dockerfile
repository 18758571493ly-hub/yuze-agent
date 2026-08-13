FROM python:3.12-slim

WORKDIR /app

# 使用阿里云镜像源加速（仅启动配置优化，不影响项目逻辑）
RUN sed -i 's/deb.debian.org/mirrors.aliyun.com/g' /etc/apt/sources.list.d/debian.sources 2>/dev/null || \
    sed -i 's/deb.debian.org/mirrors.aliyun.com/g' /etc/apt/sources.list 2>/dev/null || true

RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    libpq-dev \
    postgresql-client \
    curl \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

RUN curl -fsSL https://deb.nodesource.com/setup_22.x | bash - \
    && apt-get install -y nodejs \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .

# 使用清华 pip 镜像源加速（仅启动配置优化，不影响项目逻辑）
RUN pip config set global.index-url https://pypi.tuna.tsinghua.edu.cn/simple

RUN pip install --no-cache-dir -r requirements.txt

COPY . .

RUN mkdir -p /tmp/yuze/uploads /var/log/yuze /home/yuze/.yuze

RUN groupadd -r yuze && useradd -r -m -g yuze yuze \
    && chown -R yuze:yuze /tmp/yuze /var/log/yuze /home/yuze

COPY docker/entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

ENV PYTHONPATH=/app
ENV PYTHONUNBUFFERED=1

USER yuze

EXPOSE 2811

HEALTHCHECK --interval=30s --timeout=10s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:2811/health')" || exit 1

ENTRYPOINT ["/entrypoint.sh"]
