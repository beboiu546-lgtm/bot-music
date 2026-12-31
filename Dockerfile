FROM python:3.12-slim

# Cài FFmpeg
RUN apt-get update && apt-get install -y ffmpeg

# yt-dlp cần Deno để giải mã link YouTube
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno

WORKDIR /app
COPY . .

RUN pip install -r requirements.txt

CMD ["python", "bot.py"]
