FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    REWORK_DB=/data/rework.db

WORKDIR /srv

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY wsgi.py ./

RUN mkdir -p /data && useradd -m -u 10001 rework && chown -R rework /data /srv \
    && chmod -R a+rX /srv
USER rework

EXPOSE 5000
VOLUME ["/data"]
CMD ["gunicorn", "--bind", "0.0.0.0:5000", "--workers", "1", "--threads", "4", \
     "--access-logfile", "-", "wsgi:app"]
