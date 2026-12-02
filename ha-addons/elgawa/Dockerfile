# The Supervisor builds this folder as-is (build context = the app
# folder). The bridge source is mirrored into rootfs/ by tools/addon_sync.py
# before committing; the app has ZERO pip dependencies (standard library only).
#
# Official third-party reference datasets (MRA and manufacturer code table,
# (c) KAIT / ECHONET Consortium) are intentionally NOT bundled into the image;
# the bridge fetches them into persistent /data at startup when absent.
FROM python:3.12-slim

ENV PYTHONPATH=/opt/bridge/src \
    PYTHONIOENCODING=utf-8

COPY rootfs/ /
RUN chmod +x /entrypoint.sh

EXPOSE 3610/udp

CMD ["/entrypoint.sh"]
