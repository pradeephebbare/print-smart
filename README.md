# Campus Print kiosk

A local-network self-service printing application for one kiosk and its automatically selected printer. The touchscreen or laptop shows a rotating QR session and an eight-digit manual join code. A student's phone uploads and previews a PDF, DOC/DOCX, or common image, chooses supported print settings, and gets a one-time eight-digit code after free confirmation. The kiosk accepts that code before releasing the job to its printer.

The application uses no cloud service or database. App-managed job files live in a private temporary directory and are removed after the print request, cancellation, session expiry, or app shutdown. The operating system print spool and printer may keep their own temporary data or job history; this application cannot erase or guarantee the behavior of every driver or printer.

## What is included

- Touchscreen kiosk screen with a QR code and a short-lived session URL.
- Phone-friendly PDF, DOC/DOCX, and common image upload with a kiosk-converted PDF preview.
- CUPS printer discovery happens on the kiosk; the phone never chooses a printer. Paper size, color, and duplex choices come from the selected printer driver.
- Clear page selection for every upload: print all pages, one continuous range, or individual pages (for example `1, 4, 7`), plus copies and other printer-supported settings.
- The kiosk asks for the one-time print code before sending a job. This release offers free confirmation only and does not collect payment.
- A small payment-provider interface in `payments.py`; the only active provider is free campus printing, so no paid flow or dummy payment controls are exposed.
- In-memory single-job workflow, random session tokens, five-minute expiry, upload size and page limits, safe argument-based printer commands, minimal response logging, and cleanup tests.
- Raspberry Pi deployment and isolated Wi-Fi guidance in [Hardware and deployment](docs/HARDWARE-DEPLOYMENT.md), privacy controls in [Security and privacy](docs/SECURITY-PRIVACY.md), and common fixes in [Troubleshooting](docs/TROUBLESHOOTING.md).

## Laptop setup (macOS)

1. Add the printer in **System Settings → Printers & Scanners**. Print a test page. The laptop's CUPS print service must be running.
2. Install Python 3.9 or newer, Poppler's `pdfinfo` tool, and LibreOffice (required for DOC/DOCX conversion). With Homebrew:

   ```sh
   brew install python poppler
   brew install --cask libreoffice
   ```

3. Open Terminal in this folder and create the application environment. Installing the QR helper requires internet once; the kiosk app itself makes no Internet requests afterward.

   ```sh
   python3 -m venv .venv
   .venv/bin/python -m pip install -r requirements.txt
   ```

4. Start the kiosk:

   ```sh
   .venv/bin/python app.py
   ```

5. Open `http://127.0.0.1:8765/` on the laptop. The QR code contains the laptop's local network address. Connect the phone to the same trusted Wi-Fi and scan it. If scanning fails, open the shown `http://KIOSK-IP:8765/join` address on the phone and type the eight-digit code shown on the kiosk. If the Wi-Fi blocks device-to-device traffic, use a separate local access point as described in the hardware guide.
6. Stop with **Ctrl+C**. App-managed temporary files are removed at shutdown.

The laptop must stay awake with the application running. macOS Firewall may ask whether Python can accept local connections; allow connections on the trusted local network. The app binds to local interfaces so the phone can reach it. Do not expose port 8765 to the public Internet.

### Animation-only demo printer

To try the upload, settings, code-entry, and kiosk animation flow without a physical printer, start the app in demo mode:

```sh
DUMMY_PRINTER=1 PORT=8766 .venv/bin/python app.py --no-browser
```

The kiosk clearly labels the simulated printer and confirms that no physical pages were printed. Demo mode never sends a job to CUPS or runs `lp`. Unset `DUMMY_PRINTER` to return to physical printer discovery.

### Configuration

Copy `.env.example` as a reference. Set shell environment variables before startup if you need a fixed kiosk address or changed limits:

```sh
export KIOSK_HOST=192.168.50.10
export PORT=8765
export MAX_UPLOAD_MB=20
export MAX_PAGES=250
.venv/bin/python app.py
```

`KIOSK_HOST` must be reachable from the phone and should be reserved/static on the local router. Configuration contains no secrets. No uploaded content or job database should be included in backups.

## Checks

Run the automated unit and local HTTP flow tests from this folder:

```sh
.venv/bin/python -m unittest discover -s tests -v
```

The tests exercise the HTTP request handler with mocked CUPS/PDF tools and temporary files; they never bind a network port or send a real print job. For a real-device check, add a printer, start the app, scan from a phone, print one unimportant PDF, then check the printer's own queue/history settings.

## User flow and limits

The original file remains on the phone, and a temporary PDF copy is sent to the kiosk for preview and printing. PDF and image files are converted locally; DOC/DOCX conversion requires LibreOffice. Users can choose all pages, a page range, or specific page numbers, and set paper size, copies, color, and duplex after upload; the printer is selected automatically by the kiosk. The chosen pages are passed to the printer job, rather than only changing the preview. These are print settings, not edits to document content.

Printing is free. There is no payment-provider implementation, no card collection, no student account, no online dependency at print time, and no hidden payment button. A code is issued after free confirmation; it is not proof of payment. Do not set a nonzero price or offer paid printing until a real provider, campus policy, refunds, and network-loss behavior have been designed and integrated.

`lp` success means the operating system accepted the job. It does not prove paper has physically exited the printer. If pages do not appear, check the printer and its queue; avoid immediately submitting again because that can create duplicate prints.

## Release boundary

This application is designed for a single trusted local kiosk network. It is not an Internet-hosted service and does not provide end-to-end encryption over an untrusted Wi-Fi network. Before unattended campus deployment, complete a security review, verify the specific printer/driver options, configure an isolated Wi-Fi access point, confirm the institution's privacy and payment requirements, and run soak/failure tests on the final Raspberry Pi and printer. See the docs for the threat model and deployment steps.
