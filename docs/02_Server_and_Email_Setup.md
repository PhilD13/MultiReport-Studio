# Server Identity & Email Setup Guide

Multi-Report delivers automated status reports directly to your inbox via standard SMTP or Google/Microsoft OAuth 2.0.

## 1. TrueNAS Mail Auto-Discovery
If you already configured outgoing mail in the TrueNAS SCALE Web GUI under **System Settings -> General -> Email**:
1. Open **Configuration -> Server & Email Setup**.
2. Click **Auto-Import from TrueNAS**.
3. The engine will query TrueNAS middlewared via the host socket and automatically populate your outgoing server, port, and security credentials.

## 2. Using Gmail with an App Password (Recommended)
Google blocks standard account passwords on SMTP. To send emails via Gmail:
1. Ensure **2-Step Verification** is enabled on your Google Account.
2. Go to [myaccount.google.com/apppasswords](https://myaccount.google.com/apppasswords).
3. Create a new App Password (e.g. name it `TrueNAS Monitor`).
4. Copy the generated 16-character code.
5. In Multi-Report under **Server & Email Setup**:
   - **Outgoing SMTP Server**: `smtp.gmail.com`
   - **Port**: `587`
   - **Security**: `TLS`
   - **Username**: `your_email@gmail.com`
   - **Password**: `[Your 16-character App Password]`
6. Click **Save Page**, then click **Send Test Email**.
