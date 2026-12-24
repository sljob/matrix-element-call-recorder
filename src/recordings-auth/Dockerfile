FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir flask requests gunicorn
COPY app.py recordings_page.py /app/
COPY locales/ /app/locales/
WORKDIR /app
CMD gunicorn -w 1 --threads 4 -b 0.0.0.0:80 app:app
