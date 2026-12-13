from __future__ import annotations

import hashlib
import tempfile
import sys
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


# Keep this focused server test independent of the application's optional audio/HA
# dependencies; the tested GET paths only need the EventBus and import symbols.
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


ROOT = Path(__file__).resolve().parents[1]
HISTORICAL_A = ROOT / "experiments/picon-ui-optimization-D/pi-reference-20261113/index.html"
CSS_FILE = ROOT / "src/pi_con/static/photo-fullscreen.css"


class Resource:
    def __init__(self, path: Path):
        self.path = path

    def read_text(self, encoding="utf-8"):
        return self.path.read_text(encoding=encoding)

    def read_bytes(self):
        return self.path.read_bytes()


class PackageResources:
    def __init__(self, html: Path, css: Path | None):
        self.html, self.css = html, css

    def joinpath(self, name: str):
        if name == "static/index.html":
            return Resource(self.html)
        if name == "static/photo-fullscreen.css" and self.css is not None:
            return Resource(self.css)
        if name == "static/photo-fullscreen.css":
            raise FileNotFoundError(name)
        raise AssertionError(f"unexpected resource request: {name}")


class PhotoCssExtensionTests(unittest.TestCase):
    def load_page(self, css_path: Path | None):
        resource_package = PackageResources(HISTORICAL_A, css_path)
        with patch.object(ui, "files", return_value=resource_package):
            return ui._load_page_and_photo_css("the wake word", "test-boot")

    def dispatch_css(self, css: bytes | None, path: str):
        result = {}

        class HandlerStub:
            server = SimpleNamespace(photo_fullscreen_css=css)

            def _send(self, status, content_type, body):
                result.update(status=status, content_type=content_type, body=body)

        handler = HandlerStub()
        handler.path = path
        ui._Handler.do_GET(handler)
        return result

    def test_external_css_is_hash_pinned_and_served_after_original_style(self):
        original_hash = hashlib.sha256(HISTORICAL_A.read_bytes()).hexdigest()
        css_hash = hashlib.sha256(CSS_FILE.read_bytes()).hexdigest()
        self.assertEqual(original_hash, "209a58508c64961d859ca44f75eae5101f1ff10377f8e56cc2c3e224c13e7bcc")
        self.assertEqual(css_hash, ui.PHOTO_FULLSCREEN_CSS_SHA256)

        page_bytes, css_response = self.load_page(CSS_FILE)
        page = page_bytes.decode()
        route = self.dispatch_css(css_response, ui.PHOTO_FULLSCREEN_CSS_URL)

        self.assertEqual(route["status"], 200)
        self.assertTrue(route["content_type"].startswith("text/css"))
        self.assertEqual(route["body"], CSS_FILE.read_bytes())
        self.assertEqual(page.count('<link rel="stylesheet" href="/static/photo-fullscreen.css">'), 1)
        self.assertLess(page.index("</style>"), page.index("/static/photo-fullscreen.css"))
        self.assertLess(page.index("/static/photo-fullscreen.css"), page.index("</head>"))
        self.assertIn(b"object-fit: contain", css_response)
        self.assertNotIn(b"max-height: calc(100dvh - 300px)", css_response)
        self.assertEqual(hashlib.sha256(HISTORICAL_A.read_bytes()).hexdigest(), original_hash)

    def test_absent_or_altered_css_does_not_change_served_a(self):
        page_without_css, css = self.load_page(None)
        self.assertIsNone(css)
        self.assertNotIn(b"photo-fullscreen.css", page_without_css)
        self.assertEqual(self.dispatch_css(css, ui.PHOTO_FULLSCREEN_CSS_URL)["status"], 404)

        with tempfile.TemporaryDirectory(prefix="picon-photo-css-test-") as temp_dir:
            altered = Path(temp_dir) / "photo-fullscreen.css"
            altered.write_bytes(CSS_FILE.read_bytes() + b"\n/* altered */\n")
            page_with_bad_asset, bad_css = self.load_page(altered)
            self.assertIsNone(bad_css)
            self.assertNotIn(b"photo-fullscreen.css", page_with_bad_asset)
            self.assertEqual(self.dispatch_css(bad_css, ui.PHOTO_FULLSCREEN_CSS_URL)["status"], 404)

    def test_css_route_is_exact(self):
        _page, css = self.load_page(CSS_FILE)
        for path in ("/static/../photo-fullscreen.css", "/static/hls.min.js/../photo-fullscreen.css"):
            with self.subTest(path=path):
                self.assertEqual(self.dispatch_css(css, path)["status"], 404)


if __name__ == "__main__":
    unittest.main()
