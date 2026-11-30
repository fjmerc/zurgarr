FROM rclone/rclone:1.73.2 AS rclone-stage

FROM python:3.11.12-alpine3.21
COPY --from=rclone-stage /usr/local/bin/rclone /usr/local/bin/rclone

WORKDIR /

ADD . / ./
ADD https://raw.githubusercontent.com/debridmediamanager/zurg-public/ae54761f514023a1fd3bdb48e65f8e91329f8e1e/config.yml /zurg/
ADD https://raw.githubusercontent.com/debridmediamanager/zurg-public/ae54761f514023a1fd3bdb48e65f8e91329f8e1e/scripts/plex_update.sh /zurg/

ENV \
  XDG_CONFIG_HOME=/config \
  TERM=xterm

RUN \
  apk add --update --no-cache gcompat libstdc++ libxml2-utils curl tzdata nano ca-certificates wget fuse3 python3 build-base py3-pip python3-dev linux-headers ffmpeg rust cargo && \
  ln -sf python3 /usr/bin/python && \
  mkdir /log && \
  python3 -m venv /venv && \
  source /venv/bin/activate && \
  pip3 install --upgrade pip && \
  pip3 install -r /plex_debrid/requirements.txt && \
  pip3 install -r /requirements.txt

# The commit this image is built from, shown on the status page and in the
# startup log (.git isn't in the build context).  rebuild scripts pass
# --build-arg ZURGARR_COMMIT=$(git rev-parse --short HEAD).  After the
# package layer so a new commit doesn't redo the slow install.
ARG ZURGARR_COMMIT=unknown
ENV ZURGARR_COMMIT=${ZURGARR_COMMIT}

HEALTHCHECK --interval=60s --timeout=10s --start-period=120s \
  CMD ["/bin/sh", "-c", "source /venv/bin/activate && python /healthcheck.py"]
ENTRYPOINT ["/bin/sh", "-c", "source /venv/bin/activate && python /main.py"]
