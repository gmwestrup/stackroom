FROM python:3.12-slim
# libarchive-tools and unar open .cbr comics, ffmpeg measures audio, plays odd formats and reads chapters
RUN apt-get update && apt-get install -y --no-install-recommends libarchive-tools unar ffmpeg && rm -rf /var/lib/apt/lists/*
# --build-arg CONVERT=1 adds Calibre's command-line tools, for converting books and writing into Kindle files (the :full image)
ARG CONVERT=0
RUN if [ "$CONVERT" = 1 ]; then apt-get update && apt-get install -y --no-install-recommends calibre && rm -rf /var/lib/apt/lists/*; fi
WORKDIR /stackroom
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
ENV DATA_DIR=/config STACKROOM_DOCKER=1 PYTHONUNBUFFERED=1 PORT=8790 QT_QPA_PLATFORM=offscreen
VOLUME /config
EXPOSE 8790
CMD ["python", "app/web.py"]
