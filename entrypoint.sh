#!/usr/bin/env bash
set -e

# -------------------------------------------------------------
# 1. Install corrected /usr/local/bin/midclt compatibility shim
# -------------------------------------------------------------
cat << 'EOF' > /usr/local/bin/midclt
#!/usr/bin/env bash
if [ "$1" = "call" ]; then
    case "$2" in
        system.general.config)
            echo '{"ui_port": 80, "ui_httpsport": 443}' ;;
        mail.config)
            if [ -f /config/user/mail_config.json ]; then
                cat /config/user/mail_config.json
            elif [ -f /config/mail_config.json ]; then
                cat /config/mail_config.json
            else
                echo "{}"
            fi ;;
        system.info)
            echo '{"version": "TrueNAS-SCALE"}' ;;
        disk.query)
            lsblk -J -b -d -o NAME,MODEL,SERIAL,SIZE,ROTA 2>/dev/null | jq '[.blockdevices[]? | select((.name | startswith("loop")) or (.name | startswith("ram")) | not) | {name: .name, devname: .name, model: (.model // ""), serial: (.serial // ""), size: (.size // 0), type: (if .rota == true then "HDD" else "SSD" end), subsystem: "block", togglesmart: true}]' 2>/dev/null || echo "[]" ;;
        pool.query|enclosure.query|disk.get_unused)
            echo "[]" ;;
        *.config)
            echo "{}" ;;
        *)
            echo "[]" ;;
    esac
    exit 0
fi
exit 0
EOF
chmod +x /usr/local/bin/midclt

# -------------------------------------------------------------
# 2. Directory & Path Symlinks
# -------------------------------------------------------------
mkdir -p /config/user /config/base /reports /DS_Logs /app/legacy

# Ensure legacy scripts are executable
chmod +x /app/legacy/*.sh /app/legacy/*.py 2>/dev/null || true

# Execute main application
exec python3 /app/src/main.py
