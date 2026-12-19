# 只构建 Classic AirPlay 与 stdout，内置 mDNS，不依赖宿主机的 Avahi / D-Bus。
FROM python:3.12-alpine AS airplay
RUN apk add --no-cache autoconf automake build-base git libconfig-dev openssl-dev popt-dev pkgconf
WORKDIR /src
RUN git clone --depth=1 --branch 4.3.7 https://github.com/mikebrady/shairport-sync.git . \
    && test "$(git rev-parse HEAD)" = 0b1c4391ffd398e7b145eb4b98416261380adeea \
    && autoreconf -fi \
    && CFLAGS="-O2 -std=gnu11" ./configure --with-ssl=openssl --with-stdout --with-tinysvcmdns \
    && make -j2 && strip shairport-sync

FROM python:3.12-alpine

LABEL description="mibox - play local music on Xiaomi AI speakers, with AirPlay, DLNA renderer and Home Assistant bridge"

RUN apk add --no-cache ffmpeg libconfig popt libcrypto3 libssl3
COPY --from=airplay /src/shairport-sync /usr/local/bin/
COPY --from=airplay /src/LICENSES /src/alac.c /src/tinysvcmdns.c /src/tinysvcmdns.h /usr/share/doc/shairport-sync/
RUN shairport-sync -V

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

RUN mkdir -p /app/conf /app/music

ENV TZ=Asia/Shanghai \
    PYTHONUNBUFFERED=1 \
    MIBOX_CONF_PATH=/app/conf \
    MIBOX_MUSIC_PATH=/app/music \
    MIBOX_HOSTNAME=192.168.31.145 \
    MIBOX_WEB_PORT=8080 \
    MIBOX_DLNA_PORT=8200

# TCP 8080: Web/API/媒体服务   TCP 8200: DLNA   UDP 1900: SSDP 组播
EXPOSE 8080 8200 5000 5353/udp 6001-6010/udp

VOLUME ["/app/conf", "/app/music"]

CMD ["python", "-u", "app.py"]
