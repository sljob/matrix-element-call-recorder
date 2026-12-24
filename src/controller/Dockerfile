# Recording controller: validates the one-time Matrix OpenID token, checks
# room permissions with the service bot token and dispatches start/stop to
# the recording workers.
FROM python:3.12-slim-bookworm
WORKDIR /app
RUN pip install --no-cache-dir Flask==3.1.2 requests==2.32.5 PyJWT==2.10.1
COPY app.py /app/app.py
CMD ["python", "/app/app.py"]
