# Canonical production container image for elgawa (standalone Docker,
# Docker Compose, and pre-built HAOS add-on releases).
# Zero pip dependencies (Python 3.12 standard library only).
#
# Official third-party reference datasets (MRA and manufacturer code table,
# (c) KAIT / ECHONET Consortium) are intentionally NOT bundled into the image;
# the bridge fetches them into persistent /data at startup when absent.
FROM python:3.12-slim

ENV PYTHONPATH=/opt/bridge/src \
    PYTHONIOENCODING=utf-8

WORKDIR /opt/bridge
COPY LICENSE /opt/bridge/LICENSE
COPY src/elgawa /opt/bridge/src/elgawa
COPY deploy/entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

EXPOSE 3610/udp

CMD ["/entrypoint.sh"]
