FROM debian:trixie-slim@sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979 AS base
FROM base AS scanner
RUN apt-get -o Acquire::Retries=4 update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    build-essential cmake pkg-config libsane-dev libusb-dev libusb-1.0-0-dev libjpeg-dev libncurses-dev \
    python3 curl ca-certificates
WORKDIR /src
RUN curl -fLSs --retry 4 -o /tmp/brscan.tar.gz https://codeload.github.com/dmikushin/brscan/tar.gz/8e0cd8f003f70e4437ca74d387fe358492157ae4 && \
    echo '095abd42734fbf2149301c6b36092da5e50971ddd58b2d587ec6de5ee41699d4  /tmp/brscan.tar.gz' | sha256sum -c - && \
    tar -xzf /tmp/brscan.tar.gz --strip-components=1
COPY adapt-scanner.py test-brscan.c ./
RUN python3 adapt-scanner.py && cmake -S . -B /build -DCMAKE_INSTALL_PREFIX=/usr -DCMAKE_BUILD_TYPE=Release && \
    cmake --build /build -j2 --target sane-brother brscandec brcolm && \
    mkdir -p /out/lib/aarch64-linux-gnu/sane /out/share/sane/brother /out/share/doc/ty-brscan /usr/share/sane/brother && \
    cp -L /build/libsane-brother.so.1 /out/lib/aarch64-linux-gnu/sane/ && \
    cp -L /build/libbrscandec.so.1 /out/lib/libbrscandec2.so && cp -L /build/libbrcolm.so.1 /out/lib/libbrcolm2.so && \
    cp data/Brsane.ini /out/share/sane/brother/Brsane2.ini && \
    cp data/Brsane.ini /usr/share/sane/brother/Brsane2.ini && \
    cp data/brsanenetdevice.cfg /out/share/sane/brother/brsanenetdevice2.cfg && \
    cp data/brsanenetdevice.cfg /usr/share/sane/brother/brsanenetdevice2.cfg && \
    cp -r libbrcolm/GrayCmData /out/share/sane/brother/ && \
    gcc -O2 -Wall -DBACKEND_NAME=brother -DBRSANESUFFIX=2 -DV_MAJOR=1 -DV_MINOR=0 \
      -Iinclude -Ilibsane-brother -Ilibbrscandec -Ilibbrcolm \
      test-brscan.c /build/CMakeFiles/sane-brother.dir/libsane-brother/*.c.o \
      -Wl,--wrap=usb_bulk_write -Wl,--wrap=usb_bulk_read -Wl,--wrap=usb_open -Wl,--wrap=usb_close \
      -Wl,--wrap=usb_claim_interface -Wl,--wrap=usb_release_interface -Wl,--wrap=usb_clear_halt \
      -Wl,--wrap=usb_control_msg -Wl,--wrap=sleep -Wl,--wrap=usleep -Wl,--wrap=gettimeofday \
      -ldl -lpthread -lusb -ljpeg -o /build/test-brscan && \
    /build/test-brscan && \
    cp Copying copying.brother copying.lib README.md /out/share/doc/ty-brscan/ && \
    tar --exclude='*.so*' -czf /out/share/doc/ty-brscan/source.tar.gz CMakeLists.txt cmake data include brsaneconfig \
        libbrcolm libbrscandec libsane-brother adapt-scanner.py test-brscan.c Copying copying.brother copying.lib

FROM base
COPY --from=scanner /out/ /usr/
RUN test "$(dpkg --print-architecture)" = arm64 && apt-get -o Acquire::Retries=4 update && \
    DEBIAN_FRONTEND=noninteractive apt-get -o Acquire::Retries=4 install -y --no-install-recommends \
    sane-utils libusb-0.1-4 python3-pil poppler-utils tesseract-ocr tesseract-ocr-eng tesseract-ocr-chi-sim \
    cups cups-filters cups-ppdc ghostscript printer-driver-escpr printer-driver-brlaser python3 xz-utils && \
    apt-get clean && find /var/lib/apt/lists /var/log -type f -delete
RUN mkdir -p /opt/print /jobs /tmp/drivers && ppdc -d /tmp/drivers /usr/share/cups/drv/brlaser.drv && \
    cp /tmp/drivers/br7040.ppd /opt/print/brother.ppd && \
    /usr/lib/cups/driver/escpr cat 'escpr:0/cups/model/epson-inkjet-printer-escpr/Epson-L3250_Series-epson-escpr-en.ppd' > /opt/print/epson.ppd && \
    grep -q rastertobrlaser /opt/print/brother.ppd && grep -q epson-escpr-wrapper /opt/print/epson.ppd && \
    find /tmp/drivers -type f -name '*.ppd' -delete && rmdir /tmp/drivers
RUN apt-get -o Acquire::Retries=4 update && \
    DEBIAN_FRONTEND=noninteractive apt-get -o Acquire::Retries=4 install -y --no-install-recommends \
    fonts-arphic-uming fonts-arphic-ukai fonts-droid-fallback && \
    test -r /usr/share/fonts/truetype/arphic/uming.ttc && test -r /usr/share/fonts/truetype/arphic/ukai.ttc && \
    test -r /usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf && \
    apt-get clean && find /var/lib/apt/lists /var/log -type f -delete && dpkg-query -W > /opt/print/versions.txt
RUN mkdir -p /opt/ty-sane /scans /state && echo brother > /opt/ty-sane/dll.conf && \
    python3 -c "import ctypes; [ctypes.CDLL(s) for s in ('libbrscandec2.so','libbrcolm2.so','/usr/lib/aarch64-linux-gnu/sane/libsane-brother.so.1')]" && \
    grep -q 'DCP-7040' /usr/share/sane/brother/Brsane2.ini
COPY runtime/ /opt/print/
RUN chmod 755 /opt/print && chmod 644 /opt/print/* && chown lp:lp /jobs
ENTRYPOINT ["/usr/bin/python3","-IB","/opt/print/main.py"]
