from __future__ import annotations

import os
import sys
import tempfile
import threading
import types
import urllib.error
import urllib.request
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


# The HTTP page tests don't need the optional HA/audio integrations.
events_stub = types.ModuleType("pi_con.events")
events_stub.EventBus = type("EventBus", (), {})
state_stub = types.ModuleType("pi_con.ai.state")
state_stub.KEY_ENV = {}
ai_stub = types.ModuleType("pi_con.ai")
ai_stub.__path__ = []
ha_stub = types.ModuleType("pi_con.ha")
ha_stub.HLS_PREFIX = "/api/hls/"
ha_stub.HomeAssistant = type("HomeAssistant", (), {})
ha_stub.HomeAssistantError = type("HomeAssistantError", (Exception,), {})
ha_stub.device_list = lambda *_args, **_kwargs: []
sys.modules.update({"pi_con.events": events_stub, "pi_con.ai": ai_stub,
                    "pi_con.ai.state": state_stub, "pi_con.ha": ha_stub})

from pi_con import ui


class LocalUiCssOverrideTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="picon-local-css-test-")
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "ui-overrides.css"

    def load_page(self):
        with patch.object(ui, "LOCAL_UI_CSS_PATH", str(self.path)), patch.object(
            ui, "LOCAL_UI_CSS_OWNER_UID", os.geteuid()
        ):
            return ui._load_page_and_local_css("wake word", "test-boot")

    def dispatch_css(self, css: bytes | None, path: str):
        result = {}

        class HandlerStub:
            server = SimpleNamespace(local_ui_css=css)

            def _send(self, status, content_type, body):
                result.update(status=status, content_type=content_type, body=body)

        handler = HandlerStub()
        handler.path = path
        ui._Handler.do_GET(handler)
        return result

    def test_absent_override_keeps_stock_page_and_route_off(self):
        page, css = self.load_page()
        html = page.decode("utf-8")
        self.assertIsNone(css)
        self.assertNotIn(ui.LOCAL_UI_CSS_URL, html)
        self.assertFalse((Path(__file__).resolve().parents[1] / "src/pi_con/static/photo-fullscreen.css").exists())
        self.assertEqual(self.dispatch_css(css, ui.LOCAL_UI_CSS_URL)["status"], 404)

    def test_valid_local_override_is_linked_and_served(self):
        self.path.write_text(".sample { color: rebeccapurple; }\n", encoding="utf-8")
        self.path.chmod(0o644)
        page, css = self.load_page()
        html = page.decode("utf-8")
        response = self.dispatch_css(css, ui.LOCAL_UI_CSS_URL)
        self.assertIn(f'<link rel="stylesheet" href="{ui.LOCAL_UI_CSS_URL}">', html)
        self.assertEqual(html.count(ui.LOCAL_UI_CSS_URL), 1)
        self.assertEqual(response["status"], 200)
        self.assertTrue(response["content_type"].startswith("text/css"))
        self.assertEqual(response["body"], self.path.read_bytes())

    def test_symlink_is_rejected(self):
        target = self.path.with_name("target.css")
        target.write_text(".hero img { width: 100%; }\n", encoding="utf-8")
        target.chmod(0o644)
        self.path.symlink_to(target.name)
        page, css = self.load_page()
        self.assertIsNone(css)
        self.assertNotIn(ui.LOCAL_UI_CSS_URL, page.decode("utf-8"))

    def test_writable_by_group_or_others_is_rejected(self):
        self.path.write_text(".hero img { width: 100%; }\n", encoding="utf-8")
        self.path.chmod(0o666)
        page, css = self.load_page()
        self.assertIsNone(css)
        self.assertNotIn(ui.LOCAL_UI_CSS_URL, page.decode("utf-8"))

    def test_group_writable_parent_directory_is_rejected(self):
        self.path.write_text(".sample { color: rebeccapurple; }\n", encoding="utf-8")
        self.path.chmod(0o644)
        Path(self.tmp.name).chmod(0o775)
        page, css = self.load_page()
        self.assertIsNone(css)
        self.assertNotIn(ui.LOCAL_UI_CSS_URL, page.decode("utf-8"))

    def test_oversized_override_is_rejected(self):
        self.path.write_bytes(b"x" * (ui.LOCAL_UI_CSS_MAX_BYTES + 1))
        self.path.chmod(0o644)
        page, css = self.load_page()
        self.assertIsNone(css)
        self.assertNotIn(ui.LOCAL_UI_CSS_URL, page.decode("utf-8"))

    def test_http_integration_stock_then_local_override(self):
        def request_with_override(expected_css: bytes | None):
            with patch.object(ui, "LOCAL_UI_CSS_PATH", str(self.path)), patch.object(
                ui, "LOCAL_UI_CSS_OWNER_UID", os.geteuid()
            ):
                server = ui.UiServer(("127.0.0.1", 0), events_stub.EventBus())
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base_url = f"http://127.0.0.1:{server.server_address[1]}"
            try:
                with urllib.request.urlopen(base_url + "/", timeout=3) as response:
                    html = response.read().decode("utf-8")
                    self.assertEqual(response.status, 200)
                    self.assertTrue(response.headers["Content-Type"].startswith("text/html"))
                with urllib.request.urlopen(base_url + "/healthz", timeout=3) as response:
                    self.assertEqual((response.status, response.read()), (200, b"ok"))
                if expected_css is None:
                    self.assertNotIn(ui.LOCAL_UI_CSS_URL, html)
                    with self.assertRaises(urllib.error.HTTPError) as err:
                        urllib.request.urlopen(base_url + ui.LOCAL_UI_CSS_URL, timeout=3)
                    self.assertEqual(err.exception.code, 404)
                else:
                    self.assertIn(ui.LOCAL_UI_CSS_URL, html)
                    with urllib.request.urlopen(base_url + ui.LOCAL_UI_CSS_URL, timeout=3) as response:
                        self.assertEqual(response.status, 200)
                        self.assertTrue(response.headers["Content-Type"].startswith("text/css"))
                        self.assertEqual(response.read(), expected_css)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=3)

        request_with_override(None)
        self.path.write_bytes(b".sample { color: rebeccapurple; }\n")
        self.path.chmod(0o644)
        request_with_override(self.path.read_bytes())


if __name__ == "__main__":
    unittest.main()
