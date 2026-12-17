#!/usr/bin/env python3
"""Local-only single-kiosk printing server for macOS and Raspberry Pi/CUPS."""
from __future__ import annotations

import argparse
import email
import email.policy
import html
import http.server
import io
import json
import os
import re
import secrets
import signal
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import webbrowser
from pathlib import Path
from payments import PAYMENT_PROVIDER
from PIL import Image, ImageOps, UnidentifiedImageError

try:
    import qrcode
    from qrcode.image.svg import SvgPathImage
except ImportError:  # Show the URL if the optional QR helper was not installed.
    qrcode = None
    SvgPathImage = None

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"
MAX_UPLOAD = int(os.environ.get("MAX_UPLOAD_MB", "20")) * 1024 * 1024
MAX_REQUEST = MAX_UPLOAD + 256 * 1024
MAX_COPIES = 20
MAX_PAGES = int(os.environ.get("MAX_PAGES", "250"))
SESSION_SECONDS = 5 * 60
JOB_SECONDS = 5 * 60
MAX_ATTEMPTS_PER_MINUTE = 10
PORT = int(os.environ.get("PORT", "8765"))
DUMMY_PRINTER = os.environ.get("DUMMY_PRINTER", "").lower() in ("1", "true", "yes")
DEMO_PRINTER = {"name": "Demo_Printer", "media": ["A4", "Letter"], "duplex": True, "color": True}
SPOOL_BASE = os.environ.get("CAMPUS_SPOOL_DIR")
RATE: dict[str, list[float]] = {}
STATE_LOCK = threading.RLock()
STATE: dict = {"token": None, "code": None, "pickup_code": None, "expires": 0, "phase": "starting", "job": None, "message": "Starting"}
if SPOOL_BASE:
    Path(SPOOL_BASE).mkdir(parents=True, exist_ok=True)
SPOOL_DIR = Path(tempfile.mkdtemp(prefix="campus-print-", dir=SPOOL_BASE))
os.chmod(SPOOL_DIR, 0o700)


class AppError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def run(command: list[str], timeout: int = 5) -> subprocess.CompletedProcess:
    """Run a fixed executable/argument vector; never invoke a shell."""
    try:
        return subprocess.run(command, capture_output=True, text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as exc:
        if command and command[0] == "lp":
            raise AppError(503, "The printer response timed out; the job may have been accepted. Check the printer queue before retrying.") from exc
        if command and command[0] == "pdfinfo":
            raise AppError(400, "This PDF took too long to inspect. Try exporting a smaller PDF.") from exc
        if command and command[0] == "libreoffice":
            raise AppError(400, "This office document took too long to convert. Try exporting a smaller file.") from exc
        raise AppError(503, "The printer service is not responding. Check its connection and try again.") from exc
    except OSError as exc:
        if command and command[0] == "pdfinfo":
            raise AppError(503, "The PDF inspection tool is missing. Install Poppler, then restart the kiosk.") from exc
        if command and command[0] == "libreoffice":
            raise AppError(503, "Office document conversion is unavailable. Install LibreOffice, then restart the kiosk.") from exc
        raise AppError(503, "The printer service is not responding. Check its connection and try again.") from exc


def discover_printers() -> list[dict]:
    if DUMMY_PRINTER:
        return [dict(DEMO_PRINTER)]
    if sys.platform.startswith("win"):
        result = run([
            "powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
            "Get-Printer | Where-Object { $_.Type -eq 'Local' -or $_.Type -eq 'Connection' } | Select-Object Name,PrinterStatus,PortName | ConvertTo-Json -Compress"
        ], timeout=15)
        if result.returncode:
            return []
        try:
            data = json.loads(result.stdout.strip() or "[]")
        except json.JSONDecodeError:
            return []
        if isinstance(data, dict):
            data = [data]
        printers = []
        for item in data:
            name = str(item.get("Name", "")).strip()
            status = str(item.get("PrinterStatus", "")).strip()
            port = str(item.get("PortName", "")).strip()
            if not name:
                continue
            lower_name = name.lower()
            if any(marker in lower_name for marker in ("onenote", "fax", "microsoft xps", "microsoft print to pdf", "pdf writer")):
                continue
            if status.lower() in ("offline", "error", "paper jam", "out of paper"):
                continue
            printers.append({
                "name": name,
                "media": ["A4", "Letter"],
                "duplex": True,
                "color": True,
            })
        printers.sort(key=lambda item: ("epson" not in item["name"].lower(), item["name"].lower()))
        return printers
    try:
        status = run(["lpstat", "-r"])
    except AppError:
        return []
    if "scheduler is not running" in (status.stdout + status.stderr).lower():
        return []
    result = run(["lpstat", "-a"])
    printers = []
    for line in result.stdout.splitlines():
        pieces = line.split()
        if not pieces:
            continue
        name = pieces[0]
        state = run(["lpstat", "-p", name])
        if re.search(r"\bdisabled\b", state.stdout, re.IGNORECASE):
            continue
        cap_result = run(["lpoptions", "-p", name, "-l"])
        caps = parse_cups_capabilities(cap_result.stdout)
        if not caps["media"]:
            continue
        printers.append({"name": name, **caps})
    printers.sort(key=lambda item: ("epson" not in item["name"].lower(), item["name"].lower()))
    return printers


def parse_page_ranges(value: str, page_count: int) -> tuple[str, int]:
    """Validate a user page-range expression and return CUPS syntax and count."""
    raw = value.strip()
    if not raw:
        return "", page_count
    selected: set[int] = set()
    canonical = []
    for chunk in raw.split(","):
        chunk = chunk.strip()
        match = re.fullmatch(r"([1-9][0-9]*)(?:\s*-\s*([1-9][0-9]*))?", chunk)
        if not match:
            raise AppError(400, "Enter pages like 1-3, 5, or leave the field blank to print all pages.")
        start = int(match.group(1))
        end = int(match.group(2) or start)
        if start > end or end > page_count:
            raise AppError(400, f"Page ranges must be between 1 and {page_count} and list the start before the end.")
        if any(page in selected for page in range(start, end + 1)):
            raise AppError(400, "Page ranges cannot overlap or repeat a page.")
        selected.update(range(start, end + 1))
        canonical.append(str(start) if start == end else f"{start}-{end}")
    return ",".join(canonical), len(selected)


def parse_cups_capabilities(output: str) -> dict:
    media = []
    duplex = False
    color = False
    for line in output.splitlines():
        if line.startswith("PageSize/") or line.startswith("PageSize ") or line.startswith("media/"):
            values = line.split(":", 1)[-1].split()
            media = [word.lstrip("*") for word in values if word.lstrip("*")]
        lower = line.lower()
        if any(key in line for key in ("DuplexNoTumble", "DuplexTumble", "sides/two-sided")):
            duplex = True
        if any(key in lower for key in ("colormodel", "print-color-mode", "color/")):
            if not any(mono in lower for mono in ("gray", "grey", "monochrome")) or any(col in lower for col in ("rgb", "color", "colour")):
                color = True
    # CUPS' -l reports available values; the printer name/default remain opaque to users.
    media = [m for m in media if re.fullmatch(r"[A-Za-z0-9_.-]{1,32}", m)]
    return {"media": list(dict.fromkeys(media)), "duplex": duplex, "color": color}


def choose_printer(name: str) -> dict:
    for printer in discover_printers():
        if secrets.compare_digest(printer["name"], name):
            return printer
    raise AppError(400, "That printer is no longer available. Refresh the kiosk and choose an available printer.")


def submit_print_job(job: dict) -> bool:
    settings = job["settings"]
    path = Path(job["path"])
    if path == SPOOL_DIR or SPOOL_DIR not in path.parents or not path.is_file():
        raise AppError(410, "The temporary document is no longer available.")
    printer = choose_printer(settings["printer"])
    if settings["media"] not in printer["media"]:
        raise AppError(409, "The selected paper size is no longer supported. Ask the kiosk attendant to check the printer.")
    if DUMMY_PRINTER:
        time.sleep(2.5)
        return True
    if sys.platform.startswith("win"):
        if shutil.which("pdftoppm") is None:
            raise AppError(503, "The PDF rendering tool is missing. Install Poppler, then restart the kiosk.")

        import ctypes
        from ctypes import wintypes

        page_numbers: list[int] | None = None
        if settings["page_range"]:
            page_numbers = []
            for chunk in settings["page_range"].split(","):
                chunk = chunk.strip()
                if "-" in chunk:
                    start, end = (int(value) for value in chunk.split("-", 1))
                    page_numbers.extend(range(start, end + 1))
                else:
                    page_numbers.append(int(chunk))

        winspool = ctypes.WinDLL("winspool.drv", use_last_error=True)
        winspool.SetDefaultPrinterW.argtypes = [wintypes.LPCWSTR]
        winspool.SetDefaultPrinterW.restype = wintypes.BOOL
        winspool.SetDefaultPrinterW(settings["printer"])

        class DEVMODEW(ctypes.Structure):
            _fields_ = [
                ("dmDeviceName", wintypes.WCHAR * 32),
                ("dmSpecVersion", wintypes.WORD), ("dmDriverVersion", wintypes.WORD),
                ("dmSize", wintypes.WORD), ("dmDriverExtra", wintypes.WORD),
                ("dmFields", wintypes.DWORD),
                ("dmOrientation", wintypes.SHORT), ("dmPaperSize", wintypes.SHORT),
                ("dmPaperLength", wintypes.SHORT), ("dmPaperWidth", wintypes.SHORT),
                ("dmScale", wintypes.SHORT), ("dmCopies", wintypes.SHORT),
                ("dmDefaultSource", wintypes.SHORT), ("dmPrintQuality", wintypes.SHORT),
                ("dmColor", wintypes.SHORT), ("dmDuplex", wintypes.SHORT),
                ("dmYResolution", wintypes.SHORT), ("dmTTOption", wintypes.SHORT),
                ("dmCollate", wintypes.SHORT), ("dmFormName", wintypes.WCHAR * 32),
                ("dmLogPixels", wintypes.WORD), ("dmBitsPerPel", wintypes.DWORD),
                ("dmPelsWidth", wintypes.DWORD), ("dmPelsHeight", wintypes.DWORD),
                ("dmDisplayFlags", wintypes.DWORD), ("dmDisplayFrequency", wintypes.DWORD),
                ("dmICMMethod", wintypes.DWORD), ("dmICMIntent", wintypes.DWORD),
                ("dmMediaType", wintypes.DWORD), ("dmDitherType", wintypes.DWORD),
                ("dmReserved1", wintypes.DWORD), ("dmReserved2", wintypes.DWORD),
                ("dmPanningWidth", wintypes.DWORD), ("dmPanningHeight", wintypes.DWORD),
            ]

        DM_IN_BUFFER = 0x00000008
        DM_OUT_BUFFER = 0x00000002
        DM_COPIES = 0x00000100
        DM_DEFAULTSOURCE = 0x00000200
        DM_PRINTQUALITY = 0x00000400
        DM_COLOR = 0x00000800
        DM_DUPLEX = 0x00001000
        DM_PAPERSIZE = 0x00000002

        h_printer = wintypes.HANDLE()
        winspool.OpenPrinterW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.HANDLE), wintypes.LPVOID]
        winspool.OpenPrinterW.restype = wintypes.BOOL
        winspool.DocumentPropertiesW.argtypes = [wintypes.HWND, wintypes.HANDLE, wintypes.LPCWSTR,
                                                   ctypes.POINTER(DEVMODEW), ctypes.POINTER(DEVMODEW), wintypes.DWORD]
        winspool.DocumentPropertiesW.restype = wintypes.LONG
        winspool.ClosePrinter.argtypes = [wintypes.HANDLE]
        winspool.ClosePrinter.restype = wintypes.BOOL

        devmode = None
        if winspool.OpenPrinterW(settings["printer"], ctypes.byref(h_printer), None):
            try:
                size = winspool.DocumentPropertiesW(None, h_printer, settings["printer"], None, None, 0)
                if size > ctypes.sizeof(DEVMODEW):
                    buffer = (ctypes.c_ubyte * size)()
                    devmode = ctypes.cast(buffer, ctypes.POINTER(DEVMODEW))
                    result = winspool.DocumentPropertiesW(None, h_printer, settings["printer"], devmode, devmode, DM_OUT_BUFFER | DM_IN_BUFFER)
                    if result < 0:
                        devmode = None
                    elif devmode:
                        devmode.contents.dmFields |= DM_COPIES | DM_COLOR | DM_DUPLEX | DM_PAPERSIZE
                        devmode.contents.dmCopies = max(1, int(settings["copies"]))
                        devmode.contents.dmColor = 2 if settings["color"] == "color" else 1
                        devmode.contents.dmDuplex = 3 if settings["duplex"] else 1
                        devmode.contents.dmPaperSize = 9 if settings["media"].lower() == "a4" else 1
                        devmode.contents.dmDeviceName = settings["printer"]
            finally:
                winspool.ClosePrinter(h_printer)

        gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
        gdi32.CreateDCW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPVOID]
        gdi32.CreateDCW.restype = wintypes.HDC

        hdc = gdi32.CreateDCW(None, settings["printer"], None, devmode)
        if not hdc:
            raise AppError(502, "The printer driver could not open the printer. Check the printer connection and queue.")

        try:
            doc = wintypes.BYTE * 0
            class DOCINFO(ctypes.Structure):
                _fields_ = [("cbSize", wintypes.UINT), ("lpszDocName", wintypes.LPCWSTR),
                            ("lpszOutput", wintypes.LPCWSTR), ("lpszDatatype", wintypes.LPCWSTR),
                            ("fwType", wintypes.DWORD)]

            doc_info = DOCINFO(ctypes.sizeof(DOCINFO), "Campus Print Job", None, None, 0)
            if gdi32.StartDocW(hdc, ctypes.byref(doc_info)) <= 0:
                raise AppError(502, "The printer driver did not accept the print job.")

            with tempfile.TemporaryDirectory(dir=str(SPOOL_DIR), prefix="print-pages-") as page_dir:
                render = run(["pdftoppm", "-png", "-r", "150", str(path), str(Path(page_dir) / "page")], timeout=120)
                if render.returncode:
                    gdi32.EndDoc(hdc)
                    raise AppError(400, "The PDF could not be rendered by the printer driver.")

                rendered_pages = sort_rendered_pages(Path(page_dir).glob("page-*.png"))
                if page_numbers:
                    rendered_pages = [rendered_pages[number - 1] for number in page_numbers if number <= len(rendered_pages)]

                if not rendered_pages:
                    gdi32.EndDoc(hdc)
                    raise AppError(400, "No printable pages were found.")

                PHYSICALOFFSETX = 112
                PHYSICALOFFSETY = 113
                PHYSICALWIDTH = 110
                PHYSICALHEIGHT = 111
                HORZRES = 8
                VERTRES = 10

                printable_x = gdi32.GetDeviceCaps(hdc, PHYSICALOFFSETX)
                printable_y = gdi32.GetDeviceCaps(hdc, PHYSICALOFFSETY)
                printable_w = gdi32.GetDeviceCaps(hdc, HORZRES)
                printable_h = gdi32.GetDeviceCaps(hdc, VERTRES)

                class BITMAPINFOHEADER(ctypes.Structure):
                    _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG),
                                ("biHeight", wintypes.LONG), ("biPlanes", wintypes.WORD),
                                ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                                ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
                                ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
                                ("biClrImportant", wintypes.DWORD)]

                for _ in range(settings["copies"]):
                    for page_file in rendered_pages:
                        with Image.open(page_file) as source:
                            image = source.convert("RGB" if settings["color"] == "color" else "L")
                            if settings["color"] == "monochrome":
                                image = Image.merge("RGB", (image, image, image))
                            src_w, src_h = image.size
                            scale = min(printable_w / src_w, printable_h / src_h)
                            dest_w = max(1, int(src_w * scale))
                            dest_h = max(1, int(src_h * scale))
                            dest_x = printable_x + (printable_w - dest_w) // 2
                            dest_y = printable_y + (printable_h - dest_h) // 2
                            image = image.resize((dest_w, dest_h), Image.Resampling.LANCZOS)

                            pixels = ctypes.create_string_buffer(image.transpose(Image.Transpose.FLIP_TOP_BOTTOM).tobytes())
                            row_size = (dest_w * 3 + 3) & ~3
                            if row_size != dest_w * 3:
                                flattened = bytearray(row_size * dest_h)
                                raw = image.transpose(Image.Transpose.FLIP_TOP_BOTTOM).tobytes()
                                for row in range(dest_h):
                                    start = row * dest_w * 3
                                    end = start + dest_w * 3
                                    flattened[row * row_size:(row * row_size + dest_w * 3)] = raw[start:end]
                                pixels = ctypes.create_string_buffer(bytes(flattened))

                            bmi = BITMAPINFOHEADER()
                            ctypes.memset(ctypes.byref(bmi), 0, ctypes.sizeof(bmi))
                            bmi.biSize = ctypes.sizeof(bmi)
                            bmi.biWidth = dest_w
                            bmi.biHeight = dest_h
                            bmi.biPlanes = 1
                            bmi.biBitCount = 24

                        if gdi32.StartPage(hdc) <= 0:
                            gdi32.EndDoc(hdc)
                            raise AppError(502, "The printer driver failed to start a page.")

                        gdi32.SetDIBitsToDevice.argtypes = [wintypes.HDC, wintypes.INT, wintypes.INT,
                            wintypes.DWORD, wintypes.DWORD, wintypes.INT, wintypes.INT,
                            wintypes.DWORD, wintypes.DWORD, wintypes.LPCVOID,
                            ctypes.POINTER(BITMAPINFOHEADER), wintypes.UINT]
                        gdi32.SetDIBitsToDevice.restype = wintypes.INT
                        bmi_ptr = ctypes.pointer(bmi)
                        result = gdi32.SetDIBitsToDevice(hdc, dest_x, dest_y, dest_w, dest_h,
                            0, 0, 0, dest_h, pixels, bmi_ptr, 0)
                        if result == 0:
                            gdi32.EndPage(hdc)
                            gdi32.EndDoc(hdc)
                            raise AppError(502, "The printer driver failed to render a page.")
                        gdi32.EndPage(hdc)

            gdi32.EndDoc(hdc)
        finally:
            gdi32.DeleteDC(hdc)
        return False

    cmd = ["lp", "-d", settings["printer"], "-n", str(settings["copies"]), "-o", "media=" + settings["media"]]
    if settings["page_range"]:
        cmd += ["-o", "page-ranges=" + settings["page_range"]]
    cmd += ["-o", "sides=" + ("two-sided-long-edge" if settings["duplex"] else "one-sided")]
    cmd += ["-o", "print-color-mode=" + settings["color"], str(path)]
    result = run(cmd, timeout=45)
    if result.returncode:
        raise AppError(502, "The printer did not accept this job. Check the printer before trying again.")
    return False


def inspect_pdf(path: Path) -> int:
    try:
        with path.open("rb") as source:
            if source.read(5) != b"%PDF-":
                raise AppError(400, "This file is not a PDF. Please choose a PDF document.")
        result = run(["pdfinfo", str(path)], timeout=12)
        if result.returncode != 0:
            raise AppError(400, "This PDF could not be read. Try exporting it as a new PDF.")
        match = re.search(r"^Pages:\s+(\d+)\s*$", result.stdout, re.MULTILINE)
        if not match:
            raise AppError(400, "The page count could not be read from this PDF.")
        pages = int(match.group(1))
        if pages < 1 or pages > MAX_PAGES:
            raise AppError(400, f"This kiosk accepts documents with 1 to {MAX_PAGES} pages.")
        return pages
    except OSError as exc:
        raise AppError(503, "The PDF inspection tool is missing. Install Poppler, then restart the kiosk.") from exc


def parse_multipart(content_type: str, body: bytes) -> tuple[str, bytes]:
    if not content_type.lower().startswith("multipart/form-data;"):
        raise AppError(400, "Upload a document using the kiosk upload form.")
    message = email.message_from_bytes(
        b"Content-Type: " + content_type.encode("ascii", "strict") + b"\r\nMIME-Version: 1.0\r\n\r\n" + body,
        policy=email.policy.default,
    )
    files = [part for part in message.iter_parts() if part.get_content_disposition() == "form-data" and part.get_param("name", header="content-disposition") == "document"]
    if len(files) != 1:
        raise AppError(400, "Choose one document and try again.")
    part = files[0]
    filename = Path(part.get_filename() or "document.pdf").name
    extension = Path(filename).suffix.lower()
    if extension not in {".pdf", ".doc", ".docx", ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".gif", ".webp"}:
        raise AppError(400, "Choose a PDF, DOC/DOCX, or common image file.")
    payload = part.get_payload(decode=True)
    if not payload or len(payload) > MAX_UPLOAD:
        raise AppError(413, f"Choose a document smaller than {MAX_UPLOAD // (1024 * 1024)} MB.")
    return extension, payload


def convert_document(extension: str, payload: bytes, job_id: str) -> Path:
    """Convert accepted uploads to a private, normalized PDF for preview and printing."""
    pdf_path = SPOOL_DIR / f"{job_id}.pdf"
    if extension == ".pdf":
        try:
            with pdf_path.open("xb") as output:
                os.chmod(pdf_path, 0o600)
                output.write(payload)
        except OSError:
            try:
                pdf_path.unlink()
            except FileNotFoundError:
                pass
            raise
        return pdf_path
    if extension in {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".gif", ".webp"}:
        try:
            with Image.open(io.BytesIO(payload)) as source:
                frames = []
                for index in range(getattr(source, "n_frames", 1)):
                    if index >= MAX_PAGES:
                        raise AppError(400, f"This kiosk accepts documents with 1 to {MAX_PAGES} pages.")
                    source.seek(index)
                    frame = ImageOps.exif_transpose(source.copy()).convert("RGB")
                    if frame.width * frame.height > 40_000_000:
                        raise AppError(400, "This image is too large to process. Resize it and try again.")
                    page_size = (1240, 1754) if frame.width <= frame.height else (1754, 1240)
                    frame.thumbnail((page_size[0] - 80, page_size[1] - 80), Image.LANCZOS)
                    page = Image.new("RGB", page_size, "white")
                    page.paste(frame, ((page_size[0] - frame.width) // 2, (page_size[1] - frame.height) // 2))
                    frames.append(page)
                if not frames:
                    raise AppError(400, "This image could not be read.")
                frames[0].save(pdf_path, "PDF", resolution=150, save_all=True, append_images=frames[1:])
            os.chmod(pdf_path, 0o600)
            return pdf_path
        except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
            try:
                pdf_path.unlink()
            except FileNotFoundError:
                pass
            raise AppError(400, "This image could not be read. Try exporting it as a new image.") from exc

    source_path = SPOOL_DIR / f"{job_id}{extension}"
    profile_path = SPOOL_DIR / f"lo-{job_id}"
    converted = False
    try:
        with source_path.open("xb") as output:
            os.chmod(source_path, 0o600)
            output.write(payload)
        result = run([
            "libreoffice", "--headless", f"-env:UserInstallation={profile_path.as_uri()}",
            "--convert-to", "pdf", "--outdir", str(SPOOL_DIR), str(source_path),
        ], timeout=30)
        if result.returncode or not pdf_path.is_file():
            raise AppError(400, "This office document could not be converted. Try saving it as a new DOCX or PDF.")
        os.chmod(pdf_path, 0o600)
        converted = True
        return pdf_path
    finally:
        if not converted:
            try:
                pdf_path.unlink()
            except FileNotFoundError:
                pass
        cleanup_error = None
        for path in (source_path, profile_path):
            try:
                if path.is_dir():
                    shutil.rmtree(path)
                else:
                    path.unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                cleanup_error = cleanup_error or exc
        if cleanup_error:
            try:
                pdf_path.unlink()
            except FileNotFoundError:
                pass
            raise AppError(500, "Temporary conversion files could not be removed. Ask the kiosk attendant for help.") from cleanup_error


def current_job():
    with STATE_LOCK:
        job = STATE.get("job")
        return dict(job) if job else None


def make_session() -> str:
    with STATE_LOCK:
        STATE["token"] = secrets.token_urlsafe(24)
        STATE["code"] = f"{secrets.randbelow(100_000_000):08d}"
        STATE["pickup_code"] = None
        STATE["expires"] = time.time() + SESSION_SECONDS
        STATE["phase"] = "ready"
        STATE["job"] = None
        STATE["message"] = "Ready to print"
        return STATE["token"]


def token_is_valid(token: str) -> bool:
    with STATE_LOCK:
        return bool(STATE["token"] and time.time() < STATE["expires"] and secrets.compare_digest(STATE["token"], token))


def rate_allowed(address: str) -> bool:
    now = time.time()
    attempts = [t for t in RATE.get(address, []) if now - t < 60]
    if len(attempts) >= MAX_ATTEMPTS_PER_MINUTE:
        RATE[address] = attempts
        return False
    attempts.append(now)
    RATE[address] = attempts
    if len(RATE) > 512:
        for key in list(RATE):
            RATE[key] = [t for t in RATE[key] if now - t < 60]
            if not RATE[key]:
                RATE.pop(key, None)
    return True


def expire_stale_session(now=None) -> bool:
    now = time.time() if now is None else now
    expired_path = None
    with STATE_LOCK:
        if not STATE.get("token") or now <= STATE["expires"] or STATE["phase"] not in ("ready", "review", "awaiting_code"):
            return False
        job = STATE.get("job")
        if job:
            expired_path = job.get("path")
        STATE["job"] = None
        STATE["message"] = "Session expired. A fresh session is ready."
        make_session()
        STATE["message"] = "Session expired. A fresh session is ready."
    if expired_path:
        try:
            os.remove(expired_path)
        except FileNotFoundError:
            pass
    return True


def cleanup_expired():
    while True:
        time.sleep(5)
        expire_stale_session()


def escape(value) -> str:
    return html.escape(str(value), quote=True)


def sort_rendered_pages(paths):
    """Sort Poppler page images by their numeric page suffix, not lexically."""
    return sorted(paths, key=lambda page: int(re.search(r"-(\d+)\.png$", page.name).group(1)))


def html_page(title: str, content: str, body_class: str = "") -> bytes:
    css_version = (STATIC / "styles.css").stat().st_mtime_ns
    js_version = (STATIC / "app.js").stat().st_mtime_ns
    return (f'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="color-scheme" content="light"><title>{escape(title)}</title><link rel="stylesheet" href="/static/styles.css?v={css_version}"></head><body class="{escape(body_class)}">{content}<script src="/static/app.js?v={js_version}" defer></script></body></html>''').encode()


def student_page(token: str) -> bytes:
    demo_warning = '<p class="fine demo-warning">Demo printer active: this flow only animates; no physical pages will be printed.</p>' if DUMMY_PRINTER else ""
    content = f'''<main class="student-shell"><header class="student-header"><a class="brand" href="/" aria-label="Campus Print home"><span class="brand-mark" aria-hidden="true">P</span><span><span class="eyebrow">CAMPUS PRINT</span><strong>Print, your way.</strong></span></a><span class="secure-label"><i></i> PRIVATE SESSION</span></header>
<section class="student-hero"><p class="eyebrow">A BETTER WAY TO PRINT</p><h1>Ready when<br><em>you are.</em></h1><p class="intro">Upload from your phone, choose exactly what you need, then release your print at the kiosk.</p><div class="hero-meta"><span><b>01</b> Upload</span><span><b>02</b> Customize</span><span><b>03</b> Collect</span></div></section>
<section class="card upload-card"><div class="card-heading"><div class="step"><span>01</span><div><h2>Choose your document</h2><p>PDF, DOC/DOCX, or images · up to {MAX_UPLOAD // 1024 // 1024} MB · {MAX_PAGES} pages max</p></div></div><span class="format-badge">PDF · DOC · IMG</span></div>
<form id="upload-form"><input type="hidden" name="token" value="{escape(token)}"><label class="dropzone" for="document"><span class="upload-icon" aria-hidden="true">↑</span><strong id="file-label">Tap to choose a file</strong><span>PDF, Word, or image · your file stays on this kiosk</span><span class="browse-link">Browse files</span><input id="document" name="document" type="file" accept="application/pdf,.pdf,.doc,.docx,.png,.jpg,.jpeg,.tif,.tiff,.bmp,.gif,.webp" data-max-bytes="{MAX_UPLOAD}" required></label>
<div id="preview-wrap" class="preview-wrap" hidden><div class="preview-heading"><span class="file-info"><span class="file-icon" aria-hidden="true">PDF</span><span><strong id="file-summary"></strong><small id="page-count-label">Document preview</small></span></span><button type="button" class="quiet" id="remove-file">Remove</button></div><img id="pdf-preview" alt="First page of your converted document preview"></div>
<div id="settings" class="settings" hidden><div class="section-divider"></div><div class="card-heading settings-heading"><div class="step"><span>02</span><div><h2>Make it yours</h2><p>Fine-tune your print before sending it to the kiosk.</p></div></div></div>
<section class="page-picker" aria-labelledby="page-picker-title"><div class="picker-heading"><div><h3 id="page-picker-title">Which pages?</h3><p id="page-count">Loading page count…</p></div><span class="picker-icon" aria-hidden="true">▤</span></div><div class="page-modes" role="radiogroup" aria-label="Pages to print"><label class="mode-card is-selected"><input type="radio" name="page-mode" value="all" checked><span class="mode-check" aria-hidden="true"></span><strong>All pages</strong><small>Complete document</small></label><label class="mode-card"><input type="radio" name="page-mode" value="range"><span class="mode-check" aria-hidden="true"></span><strong>Page range</strong><small>A continuous section</small></label><label class="mode-card"><input type="radio" name="page-mode" value="specific"><span class="mode-check" aria-hidden="true"></span><strong>Specific pages</strong><small>Pick individual pages</small></label></div><div id="range-fields" class="page-entry" hidden><label for="range-pages">Enter a range</label><input id="range-pages" type="text" inputmode="numeric" placeholder="Example: 1-3" aria-describedby="range-help"><span id="range-help" class="field-hint">Use a hyphen for a continuous range, such as 2-5.</span></div><div id="specific-fields" class="page-entry" hidden><label for="specific-pages">Enter page numbers</label><input id="specific-pages" type="text" inputmode="numeric" placeholder="Example: 1, 4, 7" aria-describedby="specific-help"><span id="specific-help" class="field-hint">Separate individual pages with commas. Page order is preserved.</span></div><input name="page-range" id="page-range" type="hidden" value=""></section>
<div class="fields"><label>Paper size<select name="media" id="media" required></select></label><label>Copies<input name="copies" id="copies" type="number" min="1" max="{MAX_COPIES}" value="1" required></label><label>Color<select name="color" id="color"><option value="monochrome">Black &amp; white</option><option value="color">Color</option></select></label><label class="check" id="duplex-wrap"><input name="duplex" id="duplex" type="checkbox"><span>Print on both sides</span></label></div>
<div class="price-row"><div><strong id="price-title">Campus price</strong><span id="price-detail">Free confirmation · payment is not configured</span></div><strong id="price">₹0</strong></div>
<button class="primary" id="print-button" type="submit"><span>Get my kiosk code</span><span aria-hidden="true">→</span></button><p class="fine">Free confirmation · no payment required. Your code releases the job at the kiosk.</p>{demo_warning}</div></form>
<div id="pickup-code-result" class="pickup-code-result" hidden><span>ONE-TIME KIOSK CODE</span><strong id="pickup-code-display"></strong><p>Enter this code on the kiosk screen to release your print job.</p></div>
<div id="message" class="message" role="status" aria-live="polite"></div></section>
<footer class="student-footer"><span><i></i> Processed securely on this kiosk</span><span>Session expires in 5 minutes</span></footer></main>'''
    return html_page("Print a document · Campus Print", content, "student-page")


def join_page() -> bytes:
    content = '''<main class="student-shell"><header class="brand"><div class="brand-mark" aria-hidden="true">P</div><div><p class="eyebrow">CAMPUS SELF-SERVICE</p><h1>Join a print session</h1></div></header><p class="intro">Type the eight-digit code shown on the kiosk screen.</p><section class="card"><form id="join-form"><label for="session-code">Session code</label><input id="session-code" name="code" type="text" inputmode="numeric" pattern="[0-9]{8}" maxlength="8" autocomplete="one-time-code" required><button class="primary" type="submit">Continue</button></form><div id="message" class="message" role="status" aria-live="polite"></div><p class="fine">Connect to the same local Wi-Fi as the kiosk first. The code expires after five minutes.</p></section></main>'''
    return html_page("Join a print session · Campus Print", content, "join-page")


def kiosk_page(server) -> bytes:
    token = STATE.get("token")
    lan_ip = getattr(server, "lan_ip", "127.0.0.1")
    url = f"http://{lan_ip}:{server.server_port}/u/{token}" if token else ""
    qr = f'<img class="qr" id="kiosk-qr" src="/qr/{escape(token)}.svg" width="220" height="220" alt="Scan to start a private print session">' if token else '<div class="qr qr-fallback">QR setup<br>not installed</div>'
    printers = discover_printers()
    printer_status = "Demo printer · animations only" if DUMMY_PRINTER else ("Printer ready" if printers else "Add a printer to this laptop to continue")
    demo_visual = '''<div id="demo-printer" class="demo-printer" aria-live="polite"><div class="demo-printer-machine"><div class="demo-slot"></div><div class="demo-tray"></div><div class="demo-paper"></div></div><div><strong>Demo printer</strong><span id="demo-printer-status">Ready · simulation only</span></div></div>''' if DUMMY_PRINTER else ""
    completion = '''<div id="print-completion" class="print-completion" role="status" aria-live="polite" hidden><span class="completion-check" aria-hidden="true">✓</span><div><strong id="completion-title">Print complete</strong><p id="completion-message"></p></div></div>'''
    content = f'''<main class="kiosk-shell"><header class="kiosk-top"><div class="brand"><div class="brand-mark" aria-hidden="true">P</div><div><p class="eyebrow">CAMPUS PRINT</p><h1>Print something.</h1></div></div><span class="live"><i></i> LOCAL KIOSK</span></header>
<section class="kiosk-content"><div class="kiosk-copy"><p class="eyebrow">SELF-SERVICE PRINTING</p><h2>Upload. Confirm.<br><em>Collect.</em></h2><p class="intro">Upload and adjust your document on your phone. Enter the code you receive here to release the print job.</p><div class="steps"><div><span>1</span><p>Scan the code to upload and set print options</p></div><div><span>2</span><p>Get your one-time code on your phone</p></div><div><span>3</span><p>Enter the code here and collect your pages</p></div></div><div class="printer-pill{' demo' if DUMMY_PRINTER else ''}"><i></i><span id="printer-status">{escape(printer_status)}</span></div>{demo_visual}{completion}</div>
<aside class="scan-card"><div class="scan-heading"><span>START A PRINT SESSION</span><span class="lock" aria-label="Private session">●</span></div>{qr}<p class="scan-hint">Scan to upload, preview, and set options</p><p class="session-url">No camera? Open <strong>http://{escape(lan_ip)}:{server.server_port}/join</strong><br>and enter the session code:</p><p class="session-code" id="session-code">{escape(STATE.get("code", "--------"))}</p><div class="pickup-area"><form id="pickup-form"><label for="pickup-code">One-time print code</label><input id="pickup-code" name="code" type="text" inputmode="numeric" pattern="[0-9]{{8}}" maxlength="8" autocomplete="one-time-code" placeholder="Enter code from phone" disabled required><button class="primary" id="pickup-button" type="submit" disabled>Release print job</button></form><p id="pickup-status" class="pickup-status">A print code will be requested after document setup.</p></div><p class="privacy-note">Your document is processed on this kiosk and removed after printing or session expiry. The printer may keep its own job history.</p></aside></section>
<footer><span>Works on the local network</span><span id="job-status" role="status">Ready for a new print</span></footer></main>'''
    return html_page("Campus Print kiosk", content, "kiosk-page")


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "CampusPrint"
    sys_version = ""

    def setup(self):
        super().setup()
        self.request.settimeout(20)

    def log_message(self, *_args):
        # Request paths contain session credentials. Never write access logs.
        pass

    def send(self, status: int, body: bytes, content_type: str = "text/html; charset=utf-8", no_store: bool = True, allow_frame: bool = False):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "SAMEORIGIN" if allow_frame else "DENY")
        frame_policy = "'self'" if allow_frame else "'none'"
        self.send_header("Content-Security-Policy", f"default-src 'self' blob:; img-src 'self' data:; object-src 'none'; base-uri 'none'; frame-ancestors {frame_policy}; form-action 'self'; connect-src 'self'")
        self.send_header("Cache-Control", "no-store" if no_store else "public, max-age=3600")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def json(self, status: int, payload: dict):
        self.send(status, json.dumps(payload, separators=(",", ":")).encode(), "application/json; charset=utf-8")

    def do_GET(self):
        route = urllib.parse.urlsplit(self.path).path
        if route == "/":
            return self.send(200, kiosk_page(self.server))
        if route == "/join":
            return self.send(200, join_page())
        if route.startswith("/u/"):
            token = route[len("/u/"):]
            if not token_is_valid(token):
                return self.send(410, html_page("Session expired", '<main class="student-shell"><section class="card"><h1>This session has expired</h1><p>Scan the current kiosk code to start again.</p></section></main>'))
            return self.send(200, student_page(token))
        if route == "/api/kiosk-status":
            with STATE_LOCK:
                try:
                    has_printer = bool(discover_printers())
                except AppError:
                    has_printer = False
                payload = {"phase": STATE["phase"], "message": STATE["message"], "has_printer": has_printer, "demo_printer": DUMMY_PRINTER, "token": STATE["token"], "code": STATE["code"]}
            return self.json(200, payload)
        preview_match = re.fullmatch(r"/api/([A-Za-z0-9_-]{20,48})/preview", route)
        if preview_match:
            token = preview_match.group(1)
            if not token_is_valid(token):
                return self.send(410, b"This session has expired.", "text/plain; charset=utf-8")
            with STATE_LOCK:
                job = STATE.get("job")
                path = Path(job["path"]) if job and STATE.get("token") == token else None
            if not path or not path.is_file():
                return self.send(404, b"Preview unavailable", "text/plain; charset=utf-8")
            if shutil.which("pdftoppm") is not None:
                with tempfile.TemporaryDirectory(dir=str(SPOOL_DIR), prefix="preview-") as preview_dir:
                    output_base = str(Path(preview_dir) / "preview")
                    result = run(["pdftoppm", "-png", "-f", "1", "-singlefile", "-r", "96", str(path), output_base], timeout=30)
                    preview_path = Path(output_base + ".png")
                    if result.returncode == 0 and preview_path.is_file():
                        return self.send(200, preview_path.read_bytes(), "image/png")
            with __import__("io").BytesIO() as output:
                Image.new("RGB", (320, 450), "white").save(output, format="PNG")
                return self.send(200, output.getvalue(), "image/png")
        if route.startswith("/qr/") and route.endswith(".svg"):
            token = route[4:-4]
            if not token_is_valid(token):
                return self.send(404, b"Not found", "text/plain")
            if not qrcode:
                return self.send(503, b"QR helper is not installed", "text/plain")
            image = qrcode.make(f"http://{self.server.lan_ip}:{self.server.server_port}/u/{token}", image_factory=SvgPathImage, box_size=8, border=3)
            import io
            out = io.BytesIO()
            image.save(out)
            return self.send(200, out.getvalue(), "image/svg+xml")
        if route.startswith("/static/"):
            path = (STATIC / route.removeprefix("/static/")).resolve()
            if not path.is_relative_to(STATIC.resolve()) or not path.is_file() or path.suffix not in (".css", ".js"):
                return self.send(404, b"Not found", "text/plain")
            mime = "text/css; charset=utf-8" if path.suffix == ".css" else "text/javascript; charset=utf-8"
            return self.send(200, path.read_bytes(), mime, no_store=False)
        self.send(404, b"Not found", "text/plain")

    def read_body(self, maximum: int = MAX_REQUEST) -> bytes:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise AppError(400, "Invalid upload size.") from exc
        if length <= 0 or length > maximum:
            raise AppError(413, "This request is too large or empty.")
        return self.rfile.read(length)

    def parse_json(self) -> dict:
        if self.headers.get("Content-Type", "").split(";", 1)[0] != "application/json":
            raise AppError(400, "Invalid request.")
        try:
            payload = json.loads(self.read_body(maximum=8192))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise AppError(400, "Invalid request.") from exc
        if not isinstance(payload, dict):
            raise AppError(400, "Invalid request.")
        return payload

    def do_POST(self):
        route = urllib.parse.urlsplit(self.path).path
        if route == "/api/kiosk-print":
            expire_stale_session()
            if not rate_allowed(self.client_address[0]):
                return self.json(429, {"error": "Too many attempts from this device. Wait one minute and try again."})
            claimed_print = False
            try:
                data = self.parse_json()
                submitted = str(data.get("code", ""))
                if not re.fullmatch(r"[0-9]{8}", submitted):
                    raise AppError(400, "Enter the eight-digit code shown on the phone.")
                with STATE_LOCK:
                    job = STATE.get("job")
                    valid = bool(
                        STATE["phase"] == "awaiting_code"
                        and job
                        and STATE.get("pickup_code")
                        and secrets.compare_digest(STATE["pickup_code"], submitted)
                    )
                    if not valid:
                        raise AppError(400, "That code is incorrect or expired. Check the phone for the current code.")
                    STATE["phase"] = "printing"
                    STATE["message"] = "Sending the confirmed job to the printer"
                    claimed_print = True
                    job = dict(job)
                simulated = submit_print_job(job)
                try:
                    os.remove(job["path"])
                except FileNotFoundError:
                    pass
                with STATE_LOCK:
                    STATE["job"] = None
                    make_session()
                    STATE["message"] = "Demo complete. No physical pages were printed." if simulated else "Print job sent. Please collect your pages."
                message = "Demo complete. No physical pages were printed." if simulated else "Print job sent. Please collect your pages."
                return self.json(200, {"message": message, "simulated": simulated})
            except AppError as exc:
                if claimed_print:
                    with STATE_LOCK:
                        job = STATE.get("job")
                        if job:
                            try:
                                os.remove(job["path"])
                            except FileNotFoundError:
                                pass
                        STATE["job"] = None
                        make_session()
                        STATE["message"] = "Print request failed. Check the printer; a fresh session is ready."
                return self.json(exc.status, {"error": exc.message})
            except Exception:
                if claimed_print:
                    with STATE_LOCK:
                        job = STATE.get("job")
                        if job:
                            try:
                                os.remove(job["path"])
                            except FileNotFoundError:
                                pass
                        STATE["job"] = None
                        make_session()
                        STATE["message"] = "Print status may be uncertain. Check the printer queue before retrying."
                return self.json(500, {"error": "Print status may be uncertain. Check the printer queue before retrying."})
        if route == "/api/session-code":
            if not rate_allowed(self.client_address[0]):
                return self.json(429, {"error": "Too many attempts from this device. Wait one minute and try again."})
            try:
                data = self.parse_json()
                submitted = str(data.get("code", ""))
                with STATE_LOCK:
                    valid = bool(STATE.get("code") and time.time() < STATE["expires"] and secrets.compare_digest(STATE["code"], submitted))
                    token = STATE["token"] if valid else None
                if not token:
                    raise AppError(410, "That code is incorrect or expired. Check the current code on the kiosk.")
                return self.json(200, {"url": "/u/" + token})
            except AppError as exc:
                return self.json(exc.status, {"error": exc.message})
        match = re.fullmatch(r"/api/([A-Za-z0-9_-]{20,48})/(upload|settings|checkout|cancel)", route)
        if not match:
            return self.json(404, {"error": "Not found"})
        token, action = match.groups()
        if not token_is_valid(token):
            return self.json(410, {"error": "This session has expired. Scan the current kiosk code."})
        if not rate_allowed(self.client_address[0]):
            return self.json(429, {"error": "Too many attempts from this device. Wait one minute and try again."})
        temp_path = None
        claimed_upload = False
        claimed_checkout = False
        try:
            if action == "upload":
                body = self.read_body()
                extension, payload = parse_multipart(self.headers.get("Content-Type", ""), body)
                with STATE_LOCK:
                    if STATE["phase"] != "ready" or STATE["token"] != token:
                        raise AppError(409, "This kiosk is already handling a print job. Wait for it to become ready.")
                    STATE["phase"] = "uploading"
                    STATE["message"] = "Checking the document"
                    claimed_upload = True
                job_id = secrets.token_urlsafe(16)
                temp_path = convert_document(extension, payload, job_id)
                pages = inspect_pdf(temp_path)
                printers = discover_printers()
                if not printers:
                    raise AppError(503, "No printer is ready. Ask the kiosk attendant to check the printer.")
                if not printers[0]["media"]:
                    raise AppError(503, "This printer driver did not report paper sizes. Ask the kiosk attendant to update its driver.")
                with STATE_LOCK:
                    if STATE["token"] != token or STATE["phase"] != "uploading":
                        raise AppError(409, "This session changed. Scan the current kiosk code and start again.")
                    STATE["job"] = {"id": job_id, "path": str(temp_path), "pages": pages, "created": time.time(), "settings": {"printer": printers[0]["name"], "media": printers[0]["media"][0], "page_range": "", "print_pages": pages, "copies": 1, "color": "monochrome", "duplex": False, "configured": False}}
                    STATE["phase"] = "review"
                    STATE["expires"] = time.time() + JOB_SECONDS
                    STATE["message"] = "Document ready for review"
                return self.json(200, {"pages": pages, "media": printers[0]["media"], "duplex": printers[0]["duplex"], "color": printers[0]["color"], "demo_printer": DUMMY_PRINTER, "message": "Document uploaded to this kiosk. Review the page count and print options."})
            if action == "settings":
                data = self.parse_json()
                with STATE_LOCK:
                    job = STATE.get("job")
                    if STATE["phase"] != "review" or not job:
                        raise AppError(409, "Upload a document before choosing print settings.")
                    page_count = job["pages"]
                    printer_name = job["settings"]["printer"]
                printer = choose_printer(printer_name)
                media = str(data.get("media", ""))
                if media not in printer["media"]:
                    raise AppError(400, "Choose a paper size supported by this printer.")
                try:
                    copies = int(data.get("copies", 1))
                except (ValueError, TypeError) as exc:
                    raise AppError(400, "Choose a valid number of copies.") from exc
                if not 1 <= copies <= MAX_COPIES:
                    raise AppError(400, f"Choose between 1 and {MAX_COPIES} copies.")
                color = str(data.get("color", "monochrome"))
                if color not in ("color", "monochrome") or (color == "color" and not printer["color"]):
                    raise AppError(400, "Choose a color mode supported by this printer.")
                if not isinstance(data.get("duplex", False), bool):
                    raise AppError(400, "Invalid two-sided print setting.")
                duplex = data.get("duplex", False)
                if duplex and not printer["duplex"]:
                    raise AppError(400, "Two-sided printing is not supported by this printer.")
                page_range, selected_pages = parse_page_ranges(str(data.get("page_range", "")), page_count)
                with STATE_LOCK:
                    if STATE.get("token") != token or STATE["phase"] != "review" or not STATE.get("job"):
                        raise AppError(409, "This session changed. Scan the current kiosk code and start again.")
                    job = STATE["job"]
                    amount, price_display = PAYMENT_PROVIDER.quote(selected_pages, copies)
                    job["settings"] = {"printer": printer["name"], "media": media, "page_range": page_range, "print_pages": selected_pages, "copies": copies, "color": color, "duplex": duplex, "configured": True, "price_paise": amount}
                return self.json(200, {"pages": selected_pages, "copies": copies, "price_paise": amount, "price_display": price_display, "settings": job["settings"]})
            if action == "checkout":
                self.parse_json()
                with STATE_LOCK:
                    job = STATE.get("job")
                    if STATE["phase"] != "review" or not job or time.time() > STATE["expires"]:
                        raise AppError(409, "The print session expired. Start again from the current kiosk code.")
                    settings = dict(job["settings"])
                    if not settings.get("configured"):
                        raise AppError(409, "Review the print options before confirming the job.")
                    path = Path(job["path"])
                    if not path.is_file():
                        raise AppError(410, "The temporary document is no longer available. Upload it again.")
                    STATE["phase"] = "confirming"
                    STATE["message"] = "Confirming the free print request"
                    claimed_checkout = True
                if not PAYMENT_PROVIDER.collect(settings["price_paise"], job["id"]):
                    raise AppError(402, "Free confirmation was not completed. No print code was issued.")
                with STATE_LOCK:
                    if STATE.get("token") != token or STATE["phase"] != "confirming" or STATE.get("job", {}).get("id") != job["id"]:
                        raise AppError(409, "This print session changed. Start again from the kiosk.")
                    pickup_code = f"{secrets.randbelow(100_000_000):08d}"
                    STATE["pickup_code"] = pickup_code
                    STATE["phase"] = "awaiting_code"
                    STATE["expires"] = time.time() + JOB_SECONDS
                    STATE["message"] = "Print code ready. Enter the code on the kiosk."
                    claimed_checkout = False
                return self.json(200, {"code": pickup_code, "message": "Free confirmation complete. Enter this one-time code on the kiosk to print."})
            if action == "cancel":
                with STATE_LOCK:
                    job = STATE.get("job")
                    if STATE["phase"] not in ("ready", "review", "awaiting_code"):
                        raise AppError(409, "This print job can no longer be cancelled from the phone.")
                    temp_path = Path(job["path"]) if job else None
                    STATE["job"] = None
                    make_session()
                    STATE["message"] = "The print session was cancelled. A fresh session is ready."
                if temp_path:
                    try:
                        os.remove(temp_path)
                    except FileNotFoundError:
                        pass
                return self.json(200, {"message": "Session cancelled. The temporary upload was deleted."})
        except AppError as exc:
            if temp_path:
                try:
                    os.remove(temp_path)
                except FileNotFoundError:
                    pass
            with STATE_LOCK:
                if STATE.get("token") == token and ((claimed_upload and STATE["phase"] == "uploading") or (claimed_checkout and STATE["phase"] == "confirming")):
                    if claimed_upload:
                        active_job = STATE.get("job")
                        if active_job:
                            try:
                                os.remove(active_job["path"])
                            except FileNotFoundError:
                                pass
                        STATE["job"] = None
                        STATE["phase"] = "ready"
                        STATE["token"] = token
                        STATE["expires"] = time.time() + SESSION_SECONDS
                        STATE["message"] = "Upload could not be completed. This session is ready to try again."
                    else:
                        STATE["phase"] = "review"
                        STATE["expires"] = time.time() + JOB_SECONDS
                        STATE["message"] = "Confirmation could not be completed. Review the job and try again."
            return self.json(exc.status, {"error": exc.message})
        except Exception:
            if temp_path:
                try:
                    os.remove(temp_path)
                except FileNotFoundError:
                    pass
            with STATE_LOCK:
                if STATE.get("token") == token and ((claimed_upload and STATE["phase"] == "uploading") or (claimed_checkout and STATE["phase"] == "confirming")):
                    if claimed_upload:
                        active_job = STATE.get("job")
                        if active_job:
                            try:
                                os.remove(active_job["path"])
                            except FileNotFoundError:
                                pass
                        STATE["job"] = None
                        STATE["phase"] = "ready"
                        STATE["token"] = token
                        STATE["expires"] = time.time() + SESSION_SECONDS
                        STATE["message"] = "Upload could not be completed. This session is ready to try again."
                    else:
                        STATE["phase"] = "review"
                        STATE["expires"] = time.time() + JOB_SECONDS
                        STATE["message"] = "Confirmation could not be completed. Review the job and try again."
            error = ("Free confirmation failed. Your document is still available; try again."
                     if claimed_checkout else "Something went wrong. The temporary upload was removed; try this session again.")
            return self.json(500, {"error": error})

    def do_HEAD(self):
        return self.send(405, b"Method not allowed", "text/plain")


class KioskHTTPServer(http.server.ThreadingHTTPServer):
    def handle_error(self, _request, _client_address):
        # Default HTTPServer diagnostics include client addresses and tracebacks.
        pass


def detect_lan_ip():
    configured = os.environ.get("KIOSK_HOST")
    if configured:
        return configured
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.connect(("192.0.2.1", 80))
        address = sock.getsockname()[0]
        sock.close()
        return address
    except OSError:
        return "127.0.0.1"


def stop_on_sigterm(_signum, _frame):
    raise KeyboardInterrupt


def main():
    parser = argparse.ArgumentParser(description="Run the Campus Print local kiosk")
    parser.add_argument("--host", default=os.environ.get("BIND_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    make_session()
    threading.Thread(target=cleanup_expired, daemon=True, name="temporary-file-cleaner").start()
    server = KioskHTTPServer((args.host, args.port), Handler)
    server.daemon_threads = False
    server.block_on_close = True
    server.lan_ip = detect_lan_ip()
    print(f"Campus Print kiosk: http://127.0.0.1:{args.port}/")
    print(f"Phone network:     http://{server.lan_ip}:{args.port}/")
    print("Requests are not written to access logs. Keep this process running; Ctrl+C stops it and deletes app-managed temporary files.")
    if not args.no_browser:
        webbrowser.open(f"http://127.0.0.1:{args.port}/")
    signal.signal(signal.SIGTERM, stop_on_sigterm)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        shutil.rmtree(SPOOL_DIR, ignore_errors=True)


if __name__ == "__main__":
    main()
