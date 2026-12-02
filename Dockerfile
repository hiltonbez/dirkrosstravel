FROM python:3.12-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates tzdata \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

EXPOSE 8000

CMD ["gunicorn", "--bind", "0.0.0.0:8000", "--threads", "4", "--timeout", "180", "--access-logfile", "-", "--access-logformat", "%(m)s %(s)s %(D)s", "--error-logfile", "-", "--log-level", "info", "app:app"]
