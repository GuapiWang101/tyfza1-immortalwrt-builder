FROM debian:trixie-slim@sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979
RUN test "$(dpkg --print-architecture)" = arm64 && apt-get -o Acquire::Retries=4 update && \
    DEBIAN_FRONTEND=noninteractive apt-get -o Acquire::Retries=4 install -y --no-install-recommends \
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
COPY runtime/ /opt/print/
RUN chmod 755 /opt/print && chmod 644 /opt/print/* && chown lp:lp /jobs
ENTRYPOINT ["/usr/bin/python3","-IB","/opt/print/main.py"]
