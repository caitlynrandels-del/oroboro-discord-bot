# libopus is needed to decode Discord voice. Everything else (ffmpeg, speech model) comes from pip / a download.
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends libopus0 ca-certificates \
    && ldconfig \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
# bake the Vosk model (en-us-daanzu-20200905-lgraph, ~133 MB download) into the image so cold starts don't download it
RUN python -m oroboro.stt fetch
ENV DATA_DIR=/data PYTHONUNBUFFERED=1
RUN mkdir -p /data
CMD ["python", "oroboro_discord_bot.py"]
