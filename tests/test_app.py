import email.message
import io
import json
import tempfile
import unittest
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import app
from PIL import Image


PRINTER = {"name": "Lab_Printer", "media": ["A4", "Letter"], "duplex": True, "color": True}


class CampusPrintTests(unittest.TestCase):
    def setUp(self):
        self.platform_patcher = patch.object(app.sys, "platform", "linux")
        self.platform_patcher.start()
        self.temp = tempfile.TemporaryDirectory()
        self.old_spool = app.SPOOL_DIR
        app.SPOOL_DIR = Path(self.temp.name)
        with app.STATE_LOCK:
            app.STATE.update({"token": "test-session-token-0123456789", "expires": app.time.time() + 600,
                              "code": "12345678", "pickup_code": None, "phase": "ready", "job": None, "message": "Ready"})
        app.RATE.clear()
    def tearDown(self):
        self.platform_patcher.stop()
        app.SPOOL_DIR = self.old_spool
        with app.STATE_LOCK:
            app.STATE.update({"token": None, "expires": 0, "phase": "ready", "job": None, "message": ""})
        self.temp.cleanup()

    def post(self, path, payload, content_type="application/json"):
        if isinstance(payload, str):
            payload = payload.encode()
        handler = object.__new__(app.Handler)
        handler.path = path
        handler.headers = email.message.Message()
        handler.headers["Content-Type"] = content_type
        handler.headers["Content-Length"] = str(len(payload))
        handler.rfile = io.BytesIO(payload)
        handler.client_address = ("127.0.0.1", 1234)
        captured = {}
        handler.json = lambda status, data: captured.update(status=status, data=data)
        handler.do_POST()
        return captured["status"], captured["data"]

    def get(self, path):
        handler = object.__new__(app.Handler)
        handler.path = path
        captured = {"headers": {}}
        handler.send_response = lambda status: captured.update(status=status)
        handler.send_header = lambda name, value: captured["headers"].update({name: value})
        handler.end_headers = lambda: None
        handler.wfile = io.BytesIO()
        handler.do_GET()
        captured["body"] = handler.wfile.getvalue()
        return captured

    @property
    def api(self):
        return "/api/" + app.STATE["token"] + "/"

    def multipart(self, filename="../../private.pdf", payload=b"%PDF-fake"):
        boundary = "campus-boundary"
        body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"document\"; filename=\"{filename}\"\r\n"
                "Content-Type: application/octet-stream\r\n\r\n").encode() + payload + f"\r\n--{boundary}--\r\n".encode()
        return body, f"multipart/form-data; boundary={boundary}"

    def test_page_ranges_validate_and_count_selected_pages(self):
        self.assertEqual(app.parse_page_ranges("1-3, 5, 8-9", 10), ("1-3,5,8-9", 6))
        self.assertEqual(app.parse_page_ranges("2", 10), ("2", 1))
        self.assertEqual(app.parse_page_ranges("1, 4, 7", 10), ("1,4,7", 3))
        self.assertEqual(app.parse_page_ranges("", 4), ("", 4))
        for value in ("0", "3-1", "1-12", "one", "1,,2"):
            with self.subTest(value=value), self.assertRaises(app.AppError):
                app.parse_page_ranges(value, 10)
        with self.assertRaises(app.AppError):
            app.parse_page_ranges("1-3, 3-5", 10)

    def test_rendered_pages_are_sorted_numerically(self):
        pages = [Path(f"page-{number}.png") for number in (1, 10, 2, 12, 3)]
        self.assertEqual(
            [page.name for page in app.sort_rendered_pages(pages)],
            [f"page-{number}.png" for number in (1, 2, 3, 10, 12)],
        )

    def test_printer_capabilities_are_read_from_cups_output(self):
        found = app.parse_cups_capabilities(
            "PageSize/Media Size: *A4 Letter\nDuplex/2-Sided: None *DuplexNoTumble\nColorModel/Color: *RGB Gray\n")
        self.assertEqual(found["media"], ["A4", "Letter"])
        self.assertTrue(found["duplex"])
        self.assertTrue(found["color"])

    def test_qr_code_is_generated_as_local_svg(self):
        if not app.qrcode:
            self.skipTest("Optional QR dependency is not installed")
        import io as memory_io
        from qrcode.image.svg import SvgPathImage
        image = app.qrcode.make("http://192.168.50.10:8765/u/session", image_factory=SvgPathImage)
        stream = memory_io.BytesIO()
        image.save(stream)
        self.assertIn(b"<svg", stream.getvalue())

    def test_image_upload_is_converted_to_pdf(self):
        image_buffer = io.BytesIO()
        Image.new("RGB", (20, 20), "white").save(image_buffer, format="PNG")
        path = app.convert_document(".png", image_buffer.getvalue(), "image-test")
        try:
            self.assertEqual(path.read_bytes()[:5], b"%PDF-")
        finally:
            path.unlink()

    def test_phone_page_hides_printer_picker_and_supports_requested_formats(self):
        page = app.student_page(app.STATE["token"]).decode()
        self.assertNotIn("<label>Printer", page)
        self.assertIn(".docx", page)
        self.assertIn(".png", page)
        self.assertIn("Color", page)
        self.assertIn("Copies", page)
        self.assertIn('value="all"', page)
        self.assertIn('value="range"', page)
        self.assertIn('value="specific"', page)
        self.assertIn('id="specific-pages"', page)

    def test_dummy_printer_never_runs_a_physical_print_command(self):
        path = Path(self.temp.name) / "demo.pdf"
        path.write_bytes(b"%PDF-demo")
        job = {"path": str(path), "settings": {"printer": "Demo_Printer", "media": "A4", "copies": 1,
                "page_range": "", "duplex": False, "color": "monochrome"}}
        with patch.object(app, "DUMMY_PRINTER", True), patch.object(app.time, "sleep") as pause, \
             patch.object(app, "run") as command:
            self.assertTrue(app.submit_print_job(job))
        pause.assert_called_once_with(2.5)
        command.assert_not_called()

    def test_dummy_printer_is_visibly_marked_as_simulation(self):
        server = SimpleNamespace(lan_ip="127.0.0.1", server_port=8766)
        with patch.object(app, "DUMMY_PRINTER", True):
            kiosk = app.kiosk_page(server).decode()
            phone = app.student_page(app.STATE["token"]).decode()
        self.assertIn("Demo printer · animations only", kiosk)
        self.assertIn('id="demo-printer"', kiosk)
        self.assertIn('id="print-completion"', kiosk)
        self.assertIn("no physical pages will be printed", phone)

    def test_dummy_print_code_returns_simulation_completion(self):
        body, content_type = self.multipart()
        with patch.object(app, "DUMMY_PRINTER", True), patch.object(app, "inspect_pdf", return_value=1):
            self.assertEqual(self.post(self.api + "upload", body, content_type)[0], 200)
            settings = {"media": "A4", "page_range": "", "copies": 1,
                        "color": "monochrome", "duplex": False}
            self.assertEqual(self.post(self.api + "settings", json.dumps(settings))[0], 200)
            _, checkout = self.post(self.api + "checkout", b'{"confirm":true}')
            with patch.object(app.time, "sleep"), patch.object(app, "run") as command:
                status, result = self.post("/api/kiosk-print", json.dumps({"code": checkout["code"]}))
        self.assertEqual(status, 200, result)
        self.assertTrue(result["simulated"])
        self.assertIn("no physical pages", result["message"].lower())
        command.assert_not_called()
        self.assertIn("Demo complete", app.STATE["message"])

    def test_preview_is_embeddable_only_from_same_origin(self):
        path = Path(self.temp.name) / "preview.pdf"
        path.write_bytes(b"%PDF-preview")
        with app.STATE_LOCK:
            app.STATE.update({"phase": "review", "job": {"path": str(path), "pages": 1}})
        response = self.get(f"/api/{app.STATE['token']}/preview")
        self.assertEqual(response["status"], 200)
        self.assertTrue(response["body"].startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertEqual(response["headers"]["X-Frame-Options"], "DENY")
        self.assertIn("frame-ancestors 'none'", response["headers"]["Content-Security-Policy"])

    def test_upload_settings_require_kiosk_code_before_print(self):
        body, content_type = self.multipart()
        with patch.object(app, "inspect_pdf", return_value=4), patch.object(app, "discover_printers", return_value=[PRINTER]):
            status, result = self.post(self.api + "upload", body, content_type)
        self.assertEqual(status, 200, result)
        self.assertEqual(result["pages"], 4)
        self.assertNotIn("printers", result)
        job = app.current_job()
        stored_path = Path(job["path"])
        self.assertTrue(stored_path.is_file())
        self.assertEqual(stored_path.parent, Path(self.temp.name))
        settings = {"media": "A4", "page_range": "1-2,4", "copies": "2",
                    "color": "monochrome", "duplex": True}
        with patch.object(app, "discover_printers", return_value=[PRINTER]):
            status, result = self.post(self.api + "settings", json.dumps(settings))
        self.assertEqual(status, 200, result)
        self.assertEqual(result["pages"], 3)
        self.assertEqual(result["price_paise"], 0)
        with patch.object(app, "discover_printers", return_value=[PRINTER]), \
             patch.object(app, "run", return_value=app.subprocess.CompletedProcess(["lp"], 0, "request id is Lab_Printer-4", "")) as print_run:
            status, result = self.post(self.api + "checkout", b'{"confirm":true}')
            print_run.assert_not_called()
        self.assertEqual(status, 200, result)
        self.assertEqual(len(result["code"]), 8)
        self.assertTrue(stored_path.exists())
        self.assertEqual(app.STATE["phase"], "awaiting_code")
        status, _ = self.post("/api/kiosk-print", json.dumps({"code": "00000000"}))
        self.assertEqual(status, 400)
        self.assertTrue(stored_path.exists())
        with patch.object(app, "discover_printers", return_value=[PRINTER]), \
             patch.object(app, "run", return_value=app.subprocess.CompletedProcess(["lp"], 0, "request id is Lab_Printer-4", "")) as print_run:
            status, result = self.post("/api/kiosk-print", json.dumps({"code": result["code"]}))
        self.assertEqual(status, 200, result)
        self.assertFalse(stored_path.exists())
        self.assertIsNone(app.current_job())
        self.assertIn("page-ranges=1-2,4", print_run.call_args.args[0])
        self.assertIn("-n", print_run.call_args.args[0])
        self.assertNotEqual(app.STATE["token"], "test-session-token-0123456789")
        status, result = self.post("/api/test-session-token-0123456789/checkout", b'{"confirm":true}')
        self.assertEqual(status, 410)

    def test_cancel_removes_temporary_file(self):
        path = Path(self.temp.name) / "private.pdf"
        path.write_bytes(b"PDF")
        with app.STATE_LOCK:
            app.STATE.update({"phase": "review", "job": {"path": str(path), "pages": 1}})
        status, _ = self.post(self.api + "cancel", b'{}')
        self.assertEqual(status, 200)
        self.assertFalse(path.exists())
        self.assertIsNone(app.current_job())

    def test_expired_review_session_deletes_upload_and_rotates_token(self):
        path = Path(self.temp.name) / "expired.pdf"
        path.write_bytes(b"PDF")
        old_token = app.STATE["token"]
        with app.STATE_LOCK:
            app.STATE.update({"phase": "review", "expires": 50,
                              "job": {"path": str(path), "pages": 1}})
        self.assertTrue(app.expire_stale_session(now=51))
        self.assertFalse(path.exists())
        self.assertNotEqual(app.STATE["token"], old_token)
        self.assertFalse(app.expire_stale_session(now=51))

    def test_expired_kiosk_code_removes_pending_document(self):
        path = Path(self.temp.name) / "pending.pdf"
        path.write_bytes(b"PDF")
        with app.STATE_LOCK:
            app.STATE.update({"phase": "awaiting_code", "expires": 50, "pickup_code": "87654321",
                              "job": {"path": str(path), "pages": 1}})
        self.assertTrue(app.expire_stale_session(now=51))
        self.assertFalse(path.exists())
        self.assertIsNone(app.STATE["pickup_code"])

    def test_invalid_upload_does_not_leave_temporary_file(self):
        body, content_type = self.multipart(payload=b"not a PDF")
        with patch.object(app, "discover_printers", return_value=[PRINTER]):
            status, _ = self.post(self.api + "upload", body, content_type)
        self.assertEqual(status, 400)
        self.assertEqual(list(Path(self.temp.name).iterdir()), [])
        self.assertEqual(app.STATE["phase"], "ready")

    def test_print_rejection_removes_file_and_rotates_session(self):
        body, content_type = self.multipart()
        with patch.object(app, "inspect_pdf", return_value=1), patch.object(app, "discover_printers", return_value=[PRINTER]):
            self.assertEqual(self.post(self.api + "upload", body, content_type)[0], 200)
        job = app.current_job()
        path = Path(job["path"])
        data = {"media": "A4", "page_range": "", "copies": 1,
                "color": "monochrome", "duplex": False}
        with patch.object(app, "discover_printers", return_value=[PRINTER]):
            self.assertEqual(self.post(self.api + "settings", json.dumps(data))[0], 200)
        status, result = self.post(self.api + "checkout", b'{"confirm":true}')
        self.assertEqual(status, 200, result)
        old_token = app.STATE["token"]
        with patch.object(app, "discover_printers", return_value=[PRINTER]), \
             patch.object(app, "run", return_value=app.subprocess.CompletedProcess(["lp"], 1, "", "printer error")):
            status, result = self.post("/api/kiosk-print", json.dumps({"code": result["code"]}))
        self.assertEqual(status, 502)
        self.assertIn("did not accept", result["error"])
        self.assertFalse(path.exists())
        self.assertNotEqual(app.STATE["token"], old_token)
        self.assertEqual(app.STATE["phase"], "ready")

    def test_bad_session_is_rejected_before_body_processing(self):
        with patch.object(app, "parse_multipart", side_effect=AssertionError("must not parse")):
            status, result = self.post("/api/guessing-session-token123/upload", b"garbage", "text/plain")
        self.assertEqual(status, 410)
        self.assertIn("expired", result["error"].lower())

    def test_manual_session_code_joins_and_rejects_wrong_code(self):
        status, result = self.post("/api/session-code", json.dumps({"code": "12345678"}))
        self.assertEqual(status, 200)
        self.assertEqual(result["url"], "/u/test-session-token-0123456789")
        status, result = self.post("/api/session-code", json.dumps({"code": "00000000"}))
        self.assertEqual(status, 410)
        self.assertIn("incorrect or expired", result["error"])


if __name__ == "__main__":
    unittest.main()
