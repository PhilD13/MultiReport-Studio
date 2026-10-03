#!/bin/bash

# csv_to_promv2.sh
# chmod +x csv_to_prom.sh

# --- Configuration ---
SOURCE_DATA="statisticalsmartdata.csv"
OUTPUT_FILE="metrics.prom"

# 1. Create a secure temporary file with your required prefix
INPUT_FILE=$(mktemp /tmp/tmp_stat.XXXXXX) || exit 1

# 2. Ensure cleanup happens on exit (even if the script fails)
trap 'rm -f "$INPUT_FILE"; echo "Cleanup: Temporary file $INPUT_FILE removed."' EXIT

# 3. Populate the temp file: Header + Last 100 lines filtered by date
head -n 1 "$SOURCE_DATA" > "$INPUT_FILE"
tail -n 100 "$SOURCE_DATA" | grep "2026/02/15" >> "$INPUT_FILE"

# --- Metrics Generation ---
# Clear the old metrics file
> "$OUTPUT_FILE"

while IFS=',' read -r date time network device serial status temp size junk1 val1 val2 val3 val4 junk2 val5 val6 val7 val8 junk3 val9 junk4 bytes_read bytes_written; do

    # Skip header row
    [[ "$date" == "date" ]] && continue
    # Skip empty lines (in case grep returned nothing)
    [[ -z "$date" ]] && continue

    # Define Labels for Prometheus
    LABELS="device=\"$device\",serial=\"$serial\",status=\"$status\""

    # Write formatted metrics
    {
        echo "hdd_temperature_celsius{$LABELS} $temp"
        echo "hdd_capacity_blocks{$LABELS} $size"
        echo "hdd_metric_val1{$LABELS} $val1"
        echo "hdd_metric_val2{$LABELS} $val2"
        echo "hdd_bytes_read_total{$LABELS} $bytes_read"
        echo "hdd_bytes_written_total{$LABELS} $bytes_written"
    } >> "$OUTPUT_FILE"

done < "$INPUT_FILE"

echo "Success: Metrics generated at $OUTPUT_FILE from $(wc -l < "$INPUT_FILE") filtered rows."
