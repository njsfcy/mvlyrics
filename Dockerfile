# MV 歌词字幕自动下载 —— Web 版
# 极空间/zspace 直接导入镜像用，端口 20213
FROM python:3.11-slim

ENV TZ=Asia/Shanghai \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    MVS_ROOT=/mv \
    MVS_PORT=20213

# ffmpeg 用来读视频时长/前奏 + 在线转码；intel-media-va-driver 提供核显 VAAPI 驱动
# （配合 docker run --device /dev/dri:/dev/dri 使用，不映射也能启动，只是转码走 CPU）
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg intel-media-va-driver tzdata \
 && ln -snf /usr/share/zoneinfo/$TZ /etc/localtime && echo $TZ > /etc/timezone \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py index.html core.pyw ./
RUN mkdir -p /mv

EXPOSE 20213
HEALTHCHECK --interval=60s --timeout=5s --start-period=20s \
  CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:20213/api/state',timeout=4)"

CMD ["python", "-u", "app.py"]
