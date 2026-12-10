"""视觉模型 API：只验解析与失败路径，不依赖真实供应商。"""
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

from PIL import Image

import vision_api


class Handler(BaseHTTPRequestHandler):
    reply = {"choices": [{"message": {"content": json.dumps({"box": [100, 200, 900, 800]})}}]}
    status = 200

    def do_POST(self):  # noqa: N802 - http.server 接口
        length = int(self.headers.get("Content-Length", 0))
        self.rfile.read(length)
        body = json.dumps(self.reply).encode()
        self.send_response(self.status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class VisionApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), Handler)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def setUp(self):
        self._settings = vision_api.settings
        self._configured = vision_api.configured
        vision_api.settings = lambda with_secret=False: {
            "vision_base_url": f"http://127.0.0.1:{self.port}/v1",
            "vision_api_key": "k", "vision_model": "m", "vision_timeout": "5"}
        vision_api.configured = lambda: True
        Handler.reply = {"choices": [{"message": {"content": '{"box": [100, 200, 900, 800]}'}}]}
        Handler.status = 200

    def tearDown(self):
        vision_api.settings = self._settings
        vision_api.configured = self._configured

    def test_parses_box_and_maps_to_pixels(self):
        # 模型给的是 0~1000 归一化框，suggest_tray 要的是这张图上的像素
        box = vision_api.propose_seedbar(Image.new("RGB", (200, 100)))
        self.assertEqual((20, 20, 180, 80), box)

    def test_empty_box_means_no_candidate(self):
        Handler.reply = {"choices": [{"message": {"content": '{"box": []}'}}]}
        self.assertIsNone(vision_api.propose_seedbar(Image.new("RGB", (64, 64))))

    def test_http_error_surfaces_as_value_error(self):
        Handler.status = 500
        with self.assertRaises(ValueError):
            vision_api.propose_seedbar(Image.new("RGB", (64, 64)))

    def test_suggest_tray_maps_view_box_back_to_full_image(self):
        from seedbar_calibration import suggest_tray

        image = Image.new("RGB", (1000, 1920))

        def propose(view, **_):
            return (0, 0, view.width, view.height)

        self.assertEqual((0, 1300, 1000, 1920), suggest_tray(image, propose=propose))


if __name__ == "__main__":
    unittest.main()
