FROM python:3.12-slim-trixie

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV DEBIAN_FRONTEND=noninteractive

# 1. Enable Debian contrib (for zfsutils-linux OpenZFS 2.3.x)
# 2. Add trixie-backports (for smartmontools 7.5)
# 3. Install core Linux storage diagnostics suite (including ethtool, ipmitool, lm-sensors, mdadm)
RUN set -x && \
    if [ -f /etc/apt/sources.list.d/debian.sources ]; then \
        sed -i 's/Components: main/Components: main contrib/' /etc/apt/sources.list.d/debian.sources; \
    elif [ -f /etc/apt/sources.list ]; then \
        sed -i 's/main/main contrib/' /etc/apt/sources.list; \
    fi && \
    echo "deb http://deb.debian.org/debian trixie-backports main" > /etc/apt/sources.list.d/backports.list && \
    apt-get update && apt-get install -y --no-install-recommends \
        zfsutils-linux \
        lsscsi \
        sg3-utils \
        ledmon \
        udev \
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
        ethtool \
        ipmitool \
        lm-sensors \
        mdadm \
        tar \
        bzip2 \
        unzip \
        xz-utils \
        debianutils \
        bsdextrautils \
        bc \
        iproute2 \
        ca-certificates \
    && apt-get install -y --no-install-recommends -t trixie-backports \
        smartmontools \
    && update-smart-drivedb || true \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY src/ /app/src/
COPY docs/ /app/docs/
COPY tests/ /app/tests/
COPY deploy.py /app/deploy.py

EXPOSE 8080

ENTRYPOINT ["python3", "src/main.py"]
