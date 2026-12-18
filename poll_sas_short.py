#!/usr/bin/env python3
import json
import subprocess
import sys
import time


def run_smartctl(args):
    # Note: smartctl uses bitmask exit codes (e.g., bit 2/3 can be set even on valid output)
    proc = subprocess.run(["smartctl", *args], capture_output=True, text=True)
    return proc.returncode, proc.stdout, proc.stderr


def poll_sas_short_test(device, poll_interval=5, timeout=600):
    print(f"Starting background short SMART test on {device}...")
    rc, out, err = run_smartctl(["-t", "short", device])
    if rc != 0 and "Short Background Self Test has begun" not in out:
        print(f"Failed to start test (exit {rc}): {err.strip() or out.strip()}")
        sys.exit(1)

    start_time = time.monotonic()
    # Give the drive a moment to register the new test at scsi_self_test_0
    time.sleep(2)

    while True:
        elapsed = time.monotonic() - start_time
        if elapsed > timeout:
            print(f"\nTimed out after {elapsed:.1f}s waiting for test to finish.")
            sys.exit(1)

        _, json_out, err = run_smartctl(["-l", "selftest", "-j", device])
        try:
            data = json.loads(json_out)
        except json.JSONDecodeError:
            print(f"\nError parsing smartctl JSON: {err.strip()}")
            sys.exit(1)

        latest = data.get("scsi_self_test_0", {})
        result = latest.get("result", {})
        status_val = result.get("value")
        status_str = result.get("string", "Unknown")

        # Value 15 = "Self test in progress..."
        if status_val == 15:
            print(
                f"[{elapsed:5.1f}s] Status: {status_str} (code {status_val})", end="\r"
            )
            time.sleep(poll_interval)
        else:
            print(f"\n[{elapsed:5.1f}s] Finished! Final status: {status_str} (code {status_val})")
            break


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else "/dev/sds"
    poll_sas_short_test(target)
