FROM python:3.12-slim
# libarchive-tools and unar open .cbr comics, ffmpeg measures odd audio files
RUN apt-get update && apt-get install -y --no-install-recommends libarchive-tools unar ffmpeg && rm -rf /var/lib/apt/lists/*
WORKDIR /stackroom
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
ENV DATA_DIR=/config STACKROOM_DOCKER=1 PYTHONUNBUFFERED=1 PORT=8790
VOLUME /config
EXPOSE 8790
CMD ["python", "app/web.py"]
