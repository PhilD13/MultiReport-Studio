FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV DEBIAN_FRONTEND=noninteractive

# 1. Enable Debian contrib repository
# 2. Install complete utility suite for multi_report.sh, drive_selftest.sh, and render_case.py
RUN set -x && \
    if [ -f /etc/apt/sources.list.d/debian.sources ]; then \
        sed -i 's/Components: main/Components: main contrib/' /etc/apt/sources.list.d/debian.sources; \
    elif [ -f /etc/apt/sources.list ]; then \
        sed -i 's/main/main contrib/' /etc/apt/sources.list; \
    fi && \
    apt-get update && apt-get install -y --no-install-recommends \
        lsscsi \
        wget \
        curl \
        git \
        sqlite3 \
        smartmontools \
        nvme-cli \
        util-linux \
        fdisk \
        gdisk \
        parted \
        e2fsprogs \
        zfsutils-linux \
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
        bsdmainutils \
        bsdextrautils \
        bc \
        iproute2 \
        ca-certificates \
        bsd-mailx \
        sendemail \
        libnet-ssleay-perl \
        libio-socket-ssl-perl \
    && rm -rf /var/lib/apt/lists/*

# Install permanent midclt compatibility shim (serving disk queries and TrueNAS host mail config)
RUN printf '#!/usr/bin/env bash\n\
if [ "$1" = "call" ]; then\n\
    case "$2" in\n\
        system.general.config)\n\
            echo "{\\"ui_port\\": 80, \\"ui_httpsport\\": 443}" ;;\n\
        mail.config)\n\
            if [ -f /config/mail_config.json ]; then\n\
                cat /config/mail_config.json\n\
            elif [ -f /config/mail_config.json ]; then\n\
            else\n\
                echo "{}"\n\
            fi ;;\n\
        system.info)\n\
            echo "{\\"version\\": \\"TrueNAS-SCALE\\"}" ;;\n\
        disk.query)\n\
            lsblk -J -b -d -o NAME,MODEL,SERIAL,SIZE,ROTA 2>/dev/null | jq '\''[.blockdevices[]? | select((.name | startswith("loop")) or (.name | startswith("ram")) | not) | {name: .name, devname: .name, model: (.model // ""), serial: (.serial // ""), size: (.size // 0), type: (if .rota == true then "HDD" else "SSD" end), subsystem: "block", togglesmart: true}]'\'' 2>/dev/null || echo "[]" ;;\n\
        pool.query|enclosure.query|disk.get_unused)\n\
            echo "[]" ;;\n\
        *.config)\n\
            echo "{}" ;;\n\
        *)\n\
            echo "[]" ;;\n\
    esac\n\
    exit 0\n\
fi\n\
exit 0\n' > /usr/local/bin/midclt && chmod +x /usr/local/bin/midclt

WORKDIR /app

# Install all Python dependencies (including requests and google-api-client for sendemail.py)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy application and entrypoint
COPY legacy/ /app/legacy/
RUN chmod +x /app/legacy/*.sh /app/legacy/*.py 2>/dev/null || true

COPY src/ /app/src/
COPY entrypoint.sh /app/entrypoint.sh
RUN chmod +x /app/entrypoint.sh

EXPOSE 8080

ENTRYPOINT ["/app/entrypoint.sh"]
