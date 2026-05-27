FROM python:3.10-slim

RUN apt-get update && apt-get install -y \
    curl \
    nodejs \
    xz-utils \
    && rm -rf /var/lib/apt/lists/*

# Install static FFmpeg 7.x (no more apt's ancient 4.3 that breaks .jpg segments)
RUN curl -fsSL https://johnvansickle.com/ffmpeg/releases/ffmpeg-release-amd64-static.tar.xz \
    | tar -xJ --strip-components=1 -C /usr/local/bin --wildcards '*/ffmpeg' '*/ffprobe'

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

CMD ["python3", "bot.py"]
