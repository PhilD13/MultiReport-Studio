#!/bin/bash

# csv_to_prom.sh
# chmod +x csv_to_prom.sh

# Configuration
INPUT_FILE="statisticalsmartdata.csv"
OUTPUT_FILE="metrics.prom"

# Clear the old metrics file
> "$OUTPUT_FILE"

while IFS=',' read -r date time network device serial status temp size junk1 val1 val2 val3 val4 junk2 val5 val6 val7 val8 junk3 val9 junk4 bytes_read bytes_written; do

    # Skip header row if it exists (checks if the first column is 'date')
    [[ "$date" == "date" ]] && continue

    # Define Labels for reuse
    # Labels allow you to query specifically by serial or device type
    LABELS="device=\"$device\",serial=\"$serial\",status=\"$status\""

    # Write formatted metrics to the file
    {
        echo "hdd_temperature_celsius{$LABELS} $temp"
        echo "hdd_capacity_blocks{$LABELS} $size"
        echo "hdd_metric_val1{$LABELS} $val1"
        echo "hdd_metric_val2{$LABELS} $val2"
        echo "hdd_bytes_read_total{$LABELS} $bytes_read"
        echo "hdd_bytes_written_total{$LABELS} $bytes_written"
    } >> "$OUTPUT_FILE"

done < "$INPUT_FILE"

echo "Metrics generated at $OUTPUT_FILE"
