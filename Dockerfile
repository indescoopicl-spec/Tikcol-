FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates && rm -rf /var/lib/apt/lists/*
WORKDIR /app
RUN pip install --no-cache-dir 'Flask>=3.1,<4' 'waitress>=3,<4' 'boto3>=1.35,<2' yt-dlp
COPY app.py .
ENV PORT=8080
CMD ["python","-u","app.py"]
