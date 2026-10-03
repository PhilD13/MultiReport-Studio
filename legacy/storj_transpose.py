#!/usr/bin/env python3
import csv
import sys

if len(sys.argv) < 3:
    print("Usage: python3 transpose.py <input_csv> <output_csv>")
    sys.exit(1)

input_file = sys.argv[1]
output_file = sys.argv[2]

# 1. Read the input CSV
with open(input_file, 'r', newline='') as f:
    reader = list(csv.reader(f))
    
    # 2. Transpose the data
    # zip(*reader) takes rows and turns them into columns
    transposed_data = list(zip(*reader))

# 3. Write to output CSV (This will overwrite any existing file)
with open(output_file, 'w', newline='') as f:
    writer = csv.writer(f)
    writer.writerows(transposed_data)

print(f"Successfully transposed {input_file} to {output_file}")