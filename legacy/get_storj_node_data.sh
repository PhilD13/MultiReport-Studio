#!/bin/bash

# This script collects data from to storj nodes.  You only need to modify this script.
#
#  To only collect a single node, comment out lines: 21, 22, 23, 24
#
#  At line: 18 & 19, change 'ix-storj-storj-1' to your node name.  Use: `docker ps --format "{{.Names}}"` to list the docker container name.
#  If you are collecting data form multiple nodes, modify line 21 appropriatly.
#
# Run './get_storj_node_data.sh' and with the two other scripts (storj_collect_data.sh, storj_transpose.py), it will generate the following files:
#	1. storj_results --> The normal results output from the original script.
#	2. storj_stats_horizontal.csv --> A CSV file which gets appended to to maintain a history.  This file is appended to each time.
#	3. storj_status_vertical.csv --> A Vertical CSV, converted from the horizontal.csv file.  This file is regenerated each time.
#

# Obtain storj node data
SECONDS=0
echo "<><><> START NODE 'ix-storj-storj-1 <><><><><><><><><><>" > storj_results_temp.txt
./successrate_mark.sh -csv ix-storj-storj-1 >> storj_results_temp.txt
#echo "<><><><><><><><><><><><><><><><><><><><><><><><><><><><>" >> storj_results_temp.txt
#echo " "  >> storj_results_temp.txt
#echo "<><><> START NODE 'ix-storj2-storj-1' <><><><><><><><><>" >> storj_results_temp.txt
#./successrate_mark.sh -csv ix-storj2-storj-1 >> storj_results_temp.txt
echo "<><><><><><><><><><><>   END NODE   <><><><><><><><><><>" >> storj_results_temp.txt

python3 storj_transpose.py storj_stats_horizontal.csv storj_stats_vertical.csv

read TOTAL_MINUTES WHOLE_MINUTES REMAINDER_SECONDS <<< $(
    awk -v s="$SECONDS" 'BEGIN {
        # Set output format for 4 decimal places for TOTAL_MINUTES
        printf "%.4f %d %d", s / 60, int(s / 60), s % 60
    }'
)

echo "Duration: "$WHOLE_MINUTES:$REMAINDER_SECONDS | tee -a storj_results_temp.txt

# Lets strip the excape codes and save the file.
sed -E 's/\x1B\[[0-9;]*[JKmsu]//g' storj_results_temp.txt > storj_results.txt

if test -e "storj_results_temp.txt"; then rm "storj_results_temp.txt"; fi

