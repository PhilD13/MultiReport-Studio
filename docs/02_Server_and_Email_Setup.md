# Server Identity & Email Setup Guide

MultiReport Studio delivers automated storage status reports and critical hardware failure alerts directly to your inbox via standard SMTP or Google/Microsoft OAuth 2.0 (XOAUTH2).

Report tables adapt to the available width. In browsers and email clients that support horizontal scrolling, narrow views can scroll wide tables sideways. Email clients vary in their HTML support; if a table is clipped or looks misaligned, open the archived report in a browser or widen the email reading pane.

---

## 1. TrueNAS Mail Auto-Discovery (Recommended)

If you already configured outgoing mail in the TrueNAS SCALE Web GUI under **System Settings -> General -> Email**:

1. In MultiReport Studio, open **Configuration -> Server Identity & Email**.
2. Click **Auto-Import from TrueNAS** in the top action bar.
3. The engine connects to TrueNAS middlewared over the host socket (`/var/run/middleware/middlewared.sock`) or namespace bridge.
4. It automatically imports your outgoing server, port, security encryption mode, credentials, and OAuth tokens.
5. Click **Save Page**, then click **Send Test Email** to verify delivery.

---

## 2. Using Gmail with an App Password

Google blocks standard account passwords on SMTP connections. To send reports via Gmail:

1. Ensure **2-Step Verification** is enabled on your Google Account.
2. Go to [myaccount.google.com/apppasswords](https://myaccount.google.com/apppasswords).
3. Generate a new App Password (name it e.g. `TrueNAS MultiReport`).
4. Copy the generated 16-character code.
5. In MultiReport under **Server Identity & Email**:
   - **Outgoing SMTP Server**: `smtp.gmail.com`
   - **Port**: `587`
   - **Security**: `TLS`
   - **Authentication Method**: `Password`
   - **SMTP Username**: `your_email@gmail.com`
   - **SMTP Password**: Paste your 16-character App Password (without spaces).
6. Click **Save Page**, then click **Send Test Email**.

> **Port & Protocol Rule:**
> - **Port 587** requires **`TLS`** (STARTTLS).
> - **Port 465** requires **`SSL`** (Implicit TLS).
> Mismatches between port and security mode will cause connection timeouts.

---

## 3. OAuth 2.0 Authentication (Google & Microsoft 365)

MultiReport Studio features native support for SASL XOAUTH2 token exchange:

1. Under **Authentication Method**, select **OAuth 2.0**.
2. Enter your:
   - **Authenticated Email Address**
   - **OAuth Client ID**
   - **OAuth Client Secret**
   - **OAuth Refresh Token**
3. When dispatching emails, MultiReport securely contacts Google (`https://oauth2.googleapis.com/token`) or Microsoft (`https://login.microsoftonline.com/common/oauth2/v2.0/token`) to exchange the refresh token for a short-lived bearer token, authenticating seamlessly over SASL XOAUTH2.

---

## 4. Notification Routing & Alert Filters

Under **Section 3 & 4: Notification Routing & Filter Conditions**:

* **Primary Recipient Email(s)**: Comma-separated list of email addresses that receive routine scheduled storage reports.
* **Alert / Warning Recipient Email**: Secondary address designated for critical failure and threshold alerts. If left at the example placeholder, self-test failure alerts use the primary recipients.
* **Email on Long SMART Self-Test Failure**: Sends an alert when a monitored long self-test completes with a confirmed failure. This setting is independent of the routine report's **Auto-Send Email** setting; email delivery and SMTP must still be enabled.
* **Send on Alarm Only**: 
  - When **checked**: MultiReport suppresses routine emails when all pools and drives are healthy (`ALL HEALTHY`), emailing you **only** when a drive develops a defect, temperature alert, or pool fault.
  - When **unchecked**: You receive status reports on every scheduled run regardless of health.

---

## 5. Dynamic Subject Line Templates

Under **Section 5: Dynamic Email Subject Line Templates**, you can customize subject lines for each alert level:

* **Critical**: `*CRITICAL ERROR* SMART Testing Results for {hostname} *CRITICAL ERROR*`
* **Warning**: `*WARNING* SMART Testing Results for {hostname} *WARNING*`
* **Normal**: `SMART Testing Results for {hostname} - All is Good`

The placeholder `{hostname}` automatically substitutes your server's configured display name.

---

## 6. Automated SMART Tests and ZFS Scrubs

The scheduler reads SMART test durations when the drive inventory, capacity, or protocol changes and caches the result by serial number. Where smartctl does not publish a SAS/SCSI or NVMe short-test duration, the scheduler uses a two-minute nominal estimate. Confirmed short-test runtimes are also recorded; the **Determine Short-Test Wait** control uses that history with a safety margin and a 2.5-minute minimum for SAS/SCSI.

On TrueNAS, the scheduler reads each pool's scrub schedule through middleware and checks live scrub/resilver state from `zpool status`. Long tests are deferred when a relevant pool is actively scanning, when its scrub schedule cannot be verified, or when the estimated test duration plus its buffer would reach the next due scrub. The buffer is 25% of the estimated long-test duration, with a two-hour minimum and an eight-hour maximum. Drive assignments, duration sources, and scrub schedule inputs are cached for scheduling and diagnostics.

If the TrueNAS scrub schedule query is unavailable, long tests on pooled drives are held rather than assuming no scrub is scheduled. Unpooled drives are not blocked by pool scrub schedules.
