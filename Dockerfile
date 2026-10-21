# Pinned to Python 3.12 and Debian 13 (Trixie) for OpenZFS 2.3.9 parity
FROM python:3.12-slim-trixie

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV DEBIAN_FRONTEND=noninteractive

# Enable contrib for zfsutils-linux, install utilities & native smartmontools (7.4+)
RUN set -x && \
    if [ -f /etc/apt/sources.list.d/debian.sources ]; then \
        sed -i 's/Components: main/Components: main contrib/' /etc/apt/sources.list.d/debian.sources; \
    elif [ -f /etc/apt/sources.list ]; then \
        sed -i 's/main/main contrib/' /etc/apt/sources.list; \
    fi && \
    apt-get update && apt-get install -y --no-install-recommends \
        smartmontools \
        zfsutils-linux \
        lsscsi \
        wget \
        curl \
        git \
        sqlite3 \
        nvme-cli \
        util-linux \
        fdisk \
        gdisk \
        parted \
        e2fsprogs \
        gawk \
        jq \
        sed \
        grep \
        procps \
        hdparm \
        pciutils \
        usbutils \
        dmidecode \
        hostname \
        net-tools \
        tar \
        bzip2 \
        unzip \
        xz-utils \
        debianutils \
        bsdextrautils \
        bc \
        iproute2 \
        ca-certificates \
        sendemail \
        libnet-ssleay-perl \
        libio-socket-ssl-perl \
    && update-smart-drivedb || true \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY legacy/ /app/legacy/
RUN chmod +x /app/legacy/*.sh /app/legacy/*.py 2>/dev/null || true

COPY src/ /app/src/
COPY entrypoint.sh /app/entrypoint.sh
RUN chmod +x /app/entrypoint.sh

EXPOSE 8080

ENTRYPOINT ["/app/entrypoint.sh"]
