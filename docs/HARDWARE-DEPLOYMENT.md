# Hardware and deployment guide

## Laptop pilot

1. Install Poppler (`pdfinfo`) and the Python requirements in the project README.
2. Add the printer using the laptop operating system and its official driver. Verify available options with its properties/print dialog.
3. Run `python app.py` while connected to a trusted Wi-Fi network. Scan the kiosk QR from a phone on the same network, upload and configure the document there, then enter the one-time print code on the kiosk.
4. If scanning fails, type the displayed local `/join` address on the phone and enter the eight-digit code. If the phone cannot reach the laptop, the Wi-Fi access point likely isolates clients. Try a private local router or phone hotspot; do not weaken campus Wi-Fi controls without authorization.
5. Test one unimportant PDF with a single copy first. Check paper size, margins, orientation, color, duplex, page ranges, queue cleanup, and printer history.

## Raspberry Pi bill of materials

- Raspberry Pi 4 (4 GB) or newer, with a supported current 64-bit Raspberry Pi OS release.
- Compatible 7–10 inch touchscreen, mounted for the intended standing height and lighting.
- Printer with documented Linux/CUPS driver support. A monochrome laser printer with USB or Ethernet and a reliable paper tray is a simple first campus choice; verify actual model/driver support before purchase.
- Official Pi power supply, printer power, surge protection, accessible power switch, and protected cable routing.
- Separate WPA2/WPA3 travel router or access point with DHCP. This can provide local connectivity without an Internet connection. Keep it separate from campus infrastructure unless campus IT approves integration.
- Ventilated, lockable enclosure with protected paper access, printer service access, ventilation paths, and safe separation from hot printer components. Do not block printer vents or make toner/ink replacement difficult.
- Optional UPS if the kiosk needs controlled shutdown during outages.

## Local isolated network

A dedicated local router is the easiest pilot network:

1. Configure an SSID such as `Campus-Print` with WPA2-AES/WPA3 and a changed administrator password. Do not connect the router's WAN port for an offline pilot.
2. Use a private subnet, for example `192.168.50.0/24`; reserve `192.168.50.10` for the Pi and give the router `192.168.50.1`.
3. Connect the Pi to the router by Ethernet when practical. Connect phones to the SSID to scan and upload locally.
4. Set `KIOSK_HOST=192.168.50.10`. The QR points to the local Pi. Students do not need the Internet for upload, preview, settings, or printing.
5. If students must retain campus Internet while printing, a second phone network interface or a campus-managed VLAN/AP policy is needed. Ask campus IT to design it; do not bridge the kiosk network or expose the print service to campus without review.

The application does not configure a Pi access point itself. Router/AP setup varies by hardware and OS version; a dedicated router avoids coupling the print app to hostapd, DNS, firewall, and DHCP maintenance.

## Raspberry Pi software setup

Install the operating system, connect the printer, then install packages. LibreOffice is required to accept DOC/DOCX uploads; PDF and image uploads do not need it:

```sh
sudo apt update
sudo apt install cups cups-client poppler-utils libreoffice python3 python3-venv
```

Install a printer driver supported by the exact printer model. Confirm CUPS sees it before installing the app:

```sh
lpstat -r
lpstat -a
lpoptions -p PRINTER_NAME -l
```

Create a non-login service account and grant it only the CUPS access required by the OS image (group names can vary by distribution):

```sh
sudo adduser --system --group --no-create-home campusprint
sudo usermod -aG lp campusprint
```

If CUPS denies print submissions, review the local CUPS socket permissions and distribution policy; do not solve this by running the web app as root or granting broad administrator access.

Copy this project to `/opt/campus-print`, then set up its environment:

```sh
sudo python3 -m venv /opt/campus-print/.venv
sudo /opt/campus-print/.venv/bin/python -m pip install -r /opt/campus-print/requirements.txt
```

Package installation needs Internet or an approved package mirror once. Printing and document transfer are local after setup. Keep the service unprivileged and give that service account access to CUPS; don't run the print web app as root.

Create `/etc/systemd/system/campus-print.service` and adjust `User` and `Group` to the service account configured on the Pi:

```ini
[Unit]
Description=Campus Print local kiosk
After=network-online.target cups.service
Wants=network-online.target

[Service]
Type=simple
User=campusprint
Group=campusprint
SupplementaryGroups=lp
WorkingDirectory=/opt/campus-print
Environment=BIND_HOST=0.0.0.0
Environment=PORT=8765
Environment=KIOSK_HOST=192.168.50.10
Environment=MAX_UPLOAD_MB=20
Environment=MAX_PAGES=250
Environment=CAMPUS_SPOOL_DIR=/run/campus-print
RuntimeDirectory=campus-print
RuntimeDirectoryMode=0700
UMask=0077
ExecStart=/opt/campus-print/.venv/bin/python /opt/campus-print/app.py --no-browser
Restart=on-failure
RestartSec=3
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true
ReadWritePaths=/run/campus-print

[Install]
WantedBy=multi-user.target
```

Then start it:

```sh
sudo systemctl daemon-reload
sudo systemctl enable --now campus-print
systemctl status campus-print
```

For a touchscreen, configure the OS to open Chromium in kiosk mode at `http://127.0.0.1:8765/` after the graphical desktop starts. Keep desktop administration and CUPS settings out of the public touchscreen session. Test that auto-start, screen wake behavior, Wi-Fi recovery, and physical power recovery work before installation.

The QR target uses the Pi's reserved IP and port. Restrict firewall ingress to the kiosk subnet and port 8765; keep CUPS administration local to the Pi/operator subnet. Do not expose port 631 or 8765 to the Internet.

## Maintenance and recovery

- Print a maintenance test page after driver, OS, or printer changes.
- Monitor only service health, CUPS state, and disk space; do not add document names/content to monitoring.
- Back up the OS image/configuration and printer setup, excluding temporary spool files and documents.
- Update the OS and Python dependency environment during a maintenance window; restart and test with a sample PDF.
- If paper jams or the printer runs out, stop taking users, clear the device, check CUPS queue, and test one copy. Avoid automatic retries that could double print.
- If the network is down, local printing can continue only if the phone can connect to the kiosk AP. Online payment and campus Internet are not implemented or needed in this free release.
