FROM bluenviron/mediamtx:1 AS mtx

FROM python:3.12-alpine
RUN apk add --no-cache ffmpeg bash tzdata
COPY --from=mtx /mediamtx /usr/local/bin/mediamtx
COPY mediamtx.yml /etc/mediamtx.yml
WORKDIR /app
COPY iwfcam ./iwfcam
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh
ENV PYTHONUNBUFFERED=1
EXPOSE 8554/tcp
ENTRYPOINT ["/entrypoint.sh"]
