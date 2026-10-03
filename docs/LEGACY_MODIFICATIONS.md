# Upstream Script Modifications & Containerization Notes

This document details all direct modifications made to the upstream `legacy/` scripts, along with the container environment adaptations required to run them inside Docker on TrueNAS SCALE.

---

### 1. Direct Modifications to Upstream Scripts

Direct code edits to upstream (original multi-report) scripts have been kept to an absolute minimum to preserve upstream stability.

#### `legacy/multi_report.sh`
* **Location**: Lines ~1521–1525 (Disk Layout SCSI Address Mapper)
* **Change**: Added an empty string guard check (`if [[ -n "$current_serial" ]]; then ... fi`) before populating the associative array:
  ```bash
  if [[ -n "$current_serial" ]]; then
      live_serial_to_index_map["$current_serial"]="$array_index"
      live_addr_to_serial["$current_addr"]="$current_serial"
  fi
  ```

**Why:** In Bash, associative array keys (declare -A) cannot be empty strings ([""]). When looping through devices discovered by lsscsi, any device without a serial number (such as /dev/sr0, optical drives, virtual devices, or unprobed SAS backplane nodes) sets $current_serial="", crashing Bash with bad array subscript. The guard safely skips non-serial devices.

#### legacy/sendemail.py

`Location: Line ~1132 (Directly above attachment_count_valid = send_email(...))`

 Change: Added a report archiving hook:  

```python

    if args.mail_body_html:
        try:
            os.makedirs("/reports", exist_ok=True)
            archive_filename = f"/reports/multi_report_{time.strftime('%Y-%m-%d_%H%M%S')}.html"
            if os.path.exists(args.mail_body_html):
                shutil.copy2(args.mail_body_html, archive_filename)
            else:
                with open(archive_filename, "w", encoding="utf-8") as f:
                    f.write(args.mail_body_html)
            append_log(f"Archived report to {archive_filename}")
        except Exception as e:
            append_log(f"Report archiving error: {e}")
```
**Why:** multi_report.sh compiles its final HTML report into a temporary file in /tmp/ and deletes it upon script exit. This hook copies the finalized report into /reports/ before it is purged, feeding the web GUI's Reports Viewer tab.    

#### legacy/truenas-smr-check/

**Change:** Removed the nested `.git/ folder (rm -rf legacy/truenas-smr-check/.git)`.

**Why:** Allowed Git to track the scripts as normal files rather than an unconfigured submodule.

#### 2. Infrastructure & Environment Solutions

The following issues were resolved at the containerization and HAL level rather than modifying upstream code:

**Issue: python3: can't open file `render_case.py`**	multi_report.sh calls companion scripts via relative paths. 	
 
 **Resolution:** Resolved by setting `cwd="/app/legacy"` in `supervisor.py` and adding symlinks in `entrypoint.sh`.

**Issue : ModuleNotFoundError: No module named `requests` & `googleapiclient`**

**Resolution:** Added to requirements.txt inside the container image.

**Issue: Total Drives Recognized: 0 in `drive_selftest.sh`	lsblk inside Docker cannot read serials without udev.**

**Resolved** by mounting `/run/udev:/run/udev:ro` in `docker-compose.yml`.

**Issue: midclt: command not found on TrueNAS SCALE**	

**Resolution:** Built an internal `/usr/local/bin/midclt` compatibility shim inside the Docker container to answer disk queries and serve TrueNAS mail credentials.

**Issue: fdisk, lsscsi, sqlite3, wget: command not found**

 **Resolution:** Installed the utility suite via Debian contrib in the Dockerfile.

**Issue: "Found Old Configuration File" warning**	

**Resolution:** Dynamically parsed `multi_report.sh` version tags and `/etc/version` in `src/config/bridge.py` so the header is always in sync.
code Code

---
