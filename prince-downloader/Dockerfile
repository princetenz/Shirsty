FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir "yt-dlp[default]"
WORKDIR /app
COPY server.py index.html ./
ENV DOWNLOAD_DIR=/tmp/downloads
EXPOSE 8765
CMD ["python3", "server.py"]
