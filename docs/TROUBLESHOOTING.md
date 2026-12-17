# Troubleshooting

| Symptom | Check | Recovery |
| --- | --- | --- |
| No printer shown | Printer is powered and installed; `lpstat -r`, `lpstat -a` | Add the printer in macOS Printer settings or install the correct CUPS driver on Pi, then restart the app |
| “PDF inspection tool is missing” | `pdfinfo -v` | Install Poppler (`brew install poppler` on Mac, `sudo apt install poppler-utils` on Pi) and restart |
| Phone QR opens a timeout | Phone and kiosk on same local network; laptop firewall; router client isolation | Use a trusted local router/AP that allows phone-to-kiosk traffic; confirm the QR IP is reserved and reachable |
| QR appears broken | Python environment includes `qrcode` | Run `.venv/bin/python -m pip install -r requirements.txt`, restart; use the displayed local link only as a temporary fallback |
| Upload rejected | File is PDF, DOC/DOCX, or a supported image and is under size/page limits | Export a fresh PDF or DOCX, reduce size/pages, try again |
| DOC/DOCX upload cannot be converted | `libreoffice --version` | Install LibreOffice on the kiosk and restart the app; PDF and image uploads do not need LibreOffice |
| Preview is blank | Converted PDF is readable by the browser | Try another mobile browser or export the source again; don't proceed if the preview is wrong |
| Color or duplex option missing | Driver-reported CUPS capabilities (`lpoptions -p NAME -l`) | Install a correct model driver or use a supported printer; the UI hides options not reported by that driver |
| Wrong paper size | CUPS media option and printer tray loaded size | Select a supported size in the app and load the matching paper in the printer |
| Kiosk rejects the one-time print code | Code is eight digits and the pending job has not expired | Re-enter the latest code shown on the phone; after expiry, scan the current kiosk QR and submit the document again |
| Job says sent but nothing prints | CUPS queue, printer screen, paper, toner/ink, connection | Clear jam/error and verify the queue. Check before retrying to avoid a duplicate print |
| Job printed twice | User may have re-submitted after a slow printer response | Check the output and queue; the app intentionally does not auto-retry uncertain jobs |
| App won't start on port 8765 | Another service is using the port | Stop the other service or set `PORT=8766`, then use the new port in the firewall/router |
| Files remain after app crash | Operating system temporary folder and printer/CUPS queue | Remove abandoned app temp folders while the app is stopped; inspect/clear OS printer queue using approved admin controls. Physical secure erasure is not guaranteed |
| Error after print confirmation | Printer may have accepted the job even if phone connection failed | Check the physical printer and CUPS queue first; do not immediately re-submit |

For a public pilot, put an attendant/operator contact method on the kiosk enclosure and agree on jam, refund, abandoned-page, and lost-and-found procedures with the college. This free release issues a print code after free confirmation; it has no automated payment or refund flow.
