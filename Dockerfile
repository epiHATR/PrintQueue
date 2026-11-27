FROM python:3.12-slim-bookworm

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    CUPS_SERVER=localhost

RUN apt-get update && apt-get install -y --no-install-recommends \
    cups cups-client cups-filters printer-driver-brlaser \
    ghostscript poppler-utils libreoffice-writer \
    supervisor curl && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /opt/printqueue
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY docker/supervisord.conf /etc/supervisor/conf.d/printqueue.conf
COPY docker/start.sh /usr/local/bin/start-printqueue
RUN chmod +x /usr/local/bin/start-printqueue && \
    mkdir -p /data/uploads /data/tmp /run/cups /var/log/supervisor && \
    chown -R root:lp /data

EXPOSE 8000 631
VOLUME ["/data"]
CMD ["/usr/local/bin/start-printqueue"]
