# Security, privacy, and data handling

## Data flow

```text
Phone browser ── local Wi-Fi ──> kiosk web app ── CUPS/OS spool ──> printer
     │                                │
     └── local PDF preview            └── private temporary PDF, removed on finish/cancel/expiry
```

The application does not contact a cloud service, analytics service, or payment service. The QR code contains a bearer session link. Anyone who can read that code or access the open kiosk page on the kiosk network can use the current session; the random token protects against guessing from outside that network, not against other users of the same local network. Use a dedicated WPA2/WPA3 protected local access point, keep its password and kiosk area controlled, and do not bridge its clients to the campus network unless campus IT approves it.

## Retention table

| Data | Where it exists | Retention in this release | Limit |
| --- | --- | --- | --- |
| Original PDF on the phone | User's browser and selected local file | Until the page is closed or its preview object URL is released | Browser/device behavior is outside kiosk control |
| Normalized document PDF | Private temporary file on kiosk | Until printing, cancellation, five-minute expiry, or app shutdown | Normal file deletion is not a certified secure erase |
| Page count and chosen options | Server memory | For the current session only | Lost on restart |
| Session token and eight-digit join code | Page URL, kiosk screen, and server memory | Five minutes, rotated after print/cancel/expiry | Both are bearer credentials visible to people on the kiosk network; join attempts are rate-limited |
| One-time print code | Phone screen and server memory | Until successful kiosk entry or five-minute expiry | Required to release the pending job; kiosk entry attempts are rate-limited |
| HTTP access logs | App | Disabled | OS/service-manager logs may still contain startup/error events |
| Print job | CUPS/macOS print spool and printer | Controlled by OS/driver/printer | May contain the full job or history beyond app control |
| Payment or user identity | Nowhere | Not collected | The code follows free confirmation only; paid jobs and user accounts are not implemented |

The kiosk keeps one print session at a time and does not retain a job database. Accepted DOC/DOCX and image files are converted to a temporary PDF on the kiosk; both source and normalized temporary files are removed after conversion or session completion. The uploaded filename is not used as the stored filename and request paths are not written to access logs. RAM/disk behavior depends on the operating system's temporary directory. On Raspberry Pi, use a volatile `/run` or `tmpfs` spool location. Flash storage wear leveling means unlinking a file is not a physical secure erase.

## Threat model and current controls

| Threat | Current control | Remaining exposure |
| --- | --- | --- |
| Random Internet user guesses a print URL | 192-bit random bearer session token; no Internet service is configured | Do not port-forward the kiosk or place it on a public network |
| Other connected student takes over a session | One active session at a time, brief expiry, one job, random token rotation after completion | Kiosk QR is intentionally public to people on its Wi-Fi; local users can observe or race it |
| Upload path traversal or command injection | Random server-generated filenames; no shell; printer and media values are checked against driver discovery | Validate the exact CUPS/driver behavior on deployed models |
| Huge or malformed PDF | Upload byte cap, `pdfinfo` signature/page check, execution timeout, page cap | `pdfinfo` is not sandboxed; malicious parser inputs remain a risk |
| Accidental persistent app storage | No DB, cloud, or user directory; private temp directory and expiry cleanup | OS and printer spools may retain job content/history |
| Sensitive info in logs | HTTP access logging disabled; generic user-facing errors; filenames excluded from displayed server output | OS error/crash logging and OS print service logs need local policy review |
| CSRF from another website | Secret URL token is not in cookies; `no-referrer`, restrictive CSP, no cross-origin API | Shared local network and unencrypted HTTP still require a trusted isolated network |
| Printer failure causes duplicate jobs | Confirmation step and generic `lp` acceptance response | App cannot verify physical completion; user should inspect printer before retrying |

## Local HTTP tradeoff

This release uses HTTP because a phone browser cannot validate a private kiosk's self-signed certificate without a trust setup. On an untrusted Wi-Fi network, nearby devices can potentially observe or alter traffic. Do not use campus guest Wi-Fi or expose the port publicly. For pilot use, configure a dedicated protected access point with no Internet uplink, WPA2/WPA3, and only the kiosk and user device connected during printing. A production rollout should obtain a campus-approved TLS and network design and undergo a security review before handling sensitive documents.

## Operational checks

- Restrict physical access to the Pi, its SD card, and printer output tray.
- Use kiosk OS updates, a non-root service account, and a volatile spool directory.
- Disable CUPS remote administration and do not expose its admin port to student Wi-Fi.
- Set any printer job-history/retention controls to the shortest acceptable period.
- Test app shutdown, reboot, paper jam, full disk, printer unplug, malicious PDF, and Wi-Fi loss.
- Avoid backups of spool directories and never export documents to support logs.
- Put an on-screen contact route for an authorized campus operator before public deployment.
