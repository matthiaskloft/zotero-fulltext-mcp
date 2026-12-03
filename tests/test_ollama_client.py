"""Tests for the OCR runtime client.

Runs a real HTTP server from the standard library on an ephemeral loopback port rather than
mocking urllib: the failure modes worth testing here (connection refused, retryable status
codes, malformed bodies) live in the transport, which a mock would paper over. No network, no
model, no GPU -- milliseconds on every supported platform.
"""

import base64
import json
import os
import socket
import struct
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

from zotero_pdf_text._ollama_client import OllamaError, generate, probe
from zotero_pdf_text.config import ImageOcrSettings
from zotero_pdf_text.zotero_local_api import is_loopback_endpoint


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _png(width: int = 10, height: int = 10) -> bytes:
    ihdr = struct.pack(">II", width, height) + bytes([8, 2, 0, 0, 0])
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + ihdr + b"\x00\x00\x00\x00"


class FakeOllama:
    """A scripted Ollama stand-in; `generate_script` is consumed one entry per request."""

    def __init__(self, *, models: list[str], generate_script: list[tuple[int, object]] | None = None):
        self.models = models
        self.generate_script = list(generate_script or [])
        self.requests: list[dict] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # noqa: A003 - silence the default stderr logging
                pass

            def _send(self, status: int, payload: object):
                body = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path == "/api/version":
                    self._send(200, {"version": "0.14.2"})
                elif self.path == "/api/tags":
                    self._send(200, {"models": [{"name": name} for name in outer.models]})
                else:
                    self._send(404, {"error": "not found"})

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                outer.requests.append(json.loads(self.rfile.read(length).decode("utf-8")))
                status, payload = (
                    outer.generate_script.pop(0)
                    if outer.generate_script
                    else (200, {"response": "default"})
                )
                self._send(status, payload)

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_port}"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


class ProbeTests(unittest.TestCase):
    def test_server_down_is_reported_as_unreachable(self):
        status = probe(f"http://127.0.0.1:{_free_port()}", "glm-ocr:q8_0", timeout=1.0)

        self.assertFalse(status.server_running)
        self.assertFalse(status.ok)
        self.assertIn("not reachable", status.detail)

    def test_server_up_with_the_model_present_is_ok(self):
        with FakeOllama(models=["glm-ocr:q8_0", "llama3:8b"]) as fake:
            status = probe(fake.base_url, "glm-ocr:q8_0")

        self.assertTrue(status.ok)
        self.assertTrue(status.server_running)
        self.assertTrue(status.model_present)
        self.assertEqual(status.version, "0.14.2")

    def test_server_up_without_the_model_family_says_how_to_pull_it(self):
        with FakeOllama(models=["llama3:8b"]) as fake:
            status = probe(fake.base_url, "glm-ocr:q8_0")

        self.assertTrue(status.server_running)
        self.assertFalse(status.model_present)
        self.assertFalse(status.ok)
        self.assertIn("ollama pull glm-ocr:q8_0", status.detail)

    def test_a_different_tag_of_the_same_family_is_reported_specifically(self):
        # Distinguishing "wrong tag" from "not installed" saves pulling a model already on disk.
        with FakeOllama(models=["glm-ocr:bf16"]) as fake:
            status = probe(fake.base_url, "glm-ocr:q8_0")

        self.assertFalse(status.model_present)
        self.assertIn("glm-ocr:bf16", status.detail)
        self.assertIn("image_ocr.model", status.detail)

    def test_probe_never_runs_an_inference(self):
        # On a CPU-only machine a real generation takes minutes; an availability check that did
        # one would be indistinguishable from a hang.
        with FakeOllama(models=["glm-ocr:q8_0"]) as fake:
            probe(fake.base_url, "glm-ocr:q8_0")
            self.assertEqual(fake.requests, [])


class GenerateTests(unittest.TestCase):
    def test_sends_the_image_base64_encoded_with_the_task_prompt(self):
        with tempfile.TemporaryDirectory() as tmp:
            crop = Path(tmp) / "crop.png"
            crop.write_bytes(_png())

            with FakeOllama(
                models=["glm-ocr:q8_0"], generate_script=[(200, {"response": "E = mc^2"})]
            ) as fake:
                text = generate(
                    fake.base_url, "glm-ocr:q8_0", "Formula Recognition:", crop, timeout=5
                )
                sent = fake.requests[0]

        self.assertEqual(text, "E = mc^2")
        self.assertEqual(sent["prompt"], "Formula Recognition:")
        self.assertEqual(sent["model"], "glm-ocr:q8_0")
        self.assertFalse(sent["stream"])
        self.assertEqual(base64.b64decode(sent["images"][0]), _png())

    def test_decoding_is_deterministic(self):
        # A resumed run must splice the same notation the interrupted one produced.
        with tempfile.TemporaryDirectory() as tmp:
            crop = Path(tmp) / "crop.png"
            crop.write_bytes(_png())
            with FakeOllama(models=["glm-ocr:q8_0"]) as fake:
                generate(fake.base_url, "glm-ocr:q8_0", "Formula Recognition:", crop, timeout=5)

        self.assertEqual(fake.requests[0]["options"]["temperature"], 0)

    def test_sends_context_and_output_limits_only_when_given(self):
        with tempfile.TemporaryDirectory() as tmp:
            crop = Path(tmp) / "crop.png"
            crop.write_bytes(_png())
            with FakeOllama(models=["glm-ocr:q8_0"]) as fake:
                generate(fake.base_url, "glm-ocr:q8_0", "p", crop, timeout=5, num_ctx=16384, num_predict=4096)
                generate(fake.base_url, "glm-ocr:q8_0", "p", crop, timeout=5)

        self.assertEqual(fake.requests[0]["options"], {"temperature": 0, "num_ctx": 16384, "num_predict": 4096})
        self.assertEqual(fake.requests[1]["options"], {"temperature": 0})

    def test_an_answer_cut_off_by_the_output_limit_is_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            crop = Path(tmp) / "crop.png"
            crop.write_bytes(_png())
            with FakeOllama(
                models=["glm-ocr:q8_0"],
                generate_script=[
                    (200, {"response": "$$ x + y", "done_reason": "length"}),
                    (200, {"response": "$$ x + y $$", "done_reason": "stop"}),
                ],
            ) as fake:
                with self.assertRaises(OllamaError) as caught:
                    generate(fake.base_url, "glm-ocr:q8_0", "p", crop, timeout=5, num_predict=4096)
                self.assertIn("num_predict", str(caught.exception))
                self.assertEqual(
                    generate(fake.base_url, "glm-ocr:q8_0", "p", crop, timeout=5, num_predict=4096),
                    "$$ x + y $$",
                )
            # Not retried: the same request would hit the same limit.
            self.assertEqual(len(fake.requests), 2)

    def test_retries_a_retryable_status_then_succeeds(self):
        with tempfile.TemporaryDirectory() as tmp:
            crop = Path(tmp) / "crop.png"
            crop.write_bytes(_png())

            with FakeOllama(
                models=["glm-ocr:q8_0"],
                generate_script=[
                    (503, {"error": "loading model"}),
                    (200, {"response": "recovered"}),
                ],
            ) as fake:
                text = generate(
                    fake.base_url, "glm-ocr:q8_0", "Formula Recognition:", crop, timeout=5
                )

            self.assertEqual(text, "recovered")
            self.assertEqual(len(fake.requests), 2)

    def test_does_not_retry_a_non_retryable_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            crop = Path(tmp) / "crop.png"
            crop.write_bytes(_png())

            with FakeOllama(
                models=["glm-ocr:q8_0"], generate_script=[(404, {"error": "model not found"})]
            ) as fake:
                with self.assertRaises(OllamaError) as caught:
                    generate(fake.base_url, "glm-ocr:q8_0", "Formula Recognition:", crop, timeout=5)

            self.assertEqual(len(fake.requests), 1)
            # Ollama's own error body is passed through; it names the actual problem.
            self.assertIn("model not found", str(caught.exception))

    def test_gives_up_after_exhausting_retries(self):
        with tempfile.TemporaryDirectory() as tmp:
            crop = Path(tmp) / "crop.png"
            crop.write_bytes(_png())

            with FakeOllama(
                models=["glm-ocr:q8_0"],
                generate_script=[(500, {"error": "boom"})] * 3,
            ) as fake:
                with self.assertRaises(OllamaError):
                    generate(
                        fake.base_url,
                        "glm-ocr:q8_0",
                        "Formula Recognition:",
                        crop,
                        timeout=5,
                        attempts=3,
                    )

            self.assertEqual(len(fake.requests), 3)

    def test_a_response_without_the_expected_field_is_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            crop = Path(tmp) / "crop.png"
            crop.write_bytes(_png())

            with FakeOllama(
                models=["glm-ocr:q8_0"], generate_script=[(200, {"unexpected": "shape"})]
            ) as fake:
                with self.assertRaises(OllamaError):
                    generate(fake.base_url, "glm-ocr:q8_0", "Formula Recognition:", crop, timeout=5)

    def test_a_non_json_body_is_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            crop = Path(tmp) / "crop.png"
            crop.write_bytes(_png())

            with FakeOllama(
                models=["glm-ocr:q8_0"], generate_script=[(200, b"<html>not json</html>")]
            ) as fake:
                with self.assertRaises(OllamaError):
                    generate(fake.base_url, "glm-ocr:q8_0", "Formula Recognition:", crop, timeout=5)


class _Listener:
    """A loopback HTTP server that records each request line and answers with ``answer``."""

    def __init__(self, answer):
        self.seen: list[tuple[str, str]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # noqa: A003 - silence the default stderr logging
                pass

            def _handle(self):
                length = int(self.headers.get("Content-Length", 0))
                self.rfile.read(length)
                outer.seen.append((self.command, self.path))
                status, headers, body = answer(self)
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = _handle

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_port}"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


def _redirect_to_target(handler):
    if handler.path.endswith("/target"):
        return 200, {"Content-Type": "application/json"}, json.dumps({"response": "redirected"}).encode()
    location = f"http://127.0.0.1:{handler.server.server_port}/target"
    return 302, {"Location": location}, b""


class TransportTests(unittest.TestCase):
    """Page crops go only to the configured server: no proxy for loopback, no redirects, bounded."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.crop = Path(self.tmp.name) / "crop.png"
        self.crop.write_bytes(_png())

    def tearDown(self):
        self.tmp.cleanup()

    def _generate(self, base_url: str) -> str:
        return generate(base_url, "glm-ocr:q8_0", "Formula Recognition:", self.crop, timeout=5, attempts=1)

    def test_a_loopback_host_ignores_proxy_settings(self):
        answer = (200, {"Content-Type": "application/json"}, json.dumps({"response": "from the proxy"}).encode())
        with _Listener(lambda handler: answer) as proxy:
            environment = {"HTTP_PROXY": proxy.url, "http_proxy": proxy.url, "NO_PROXY": "", "no_proxy": ""}
            # urlopen keeps the proxy settings it first saw in a module-wide opener; drop it so a
            # client using that opener would read the settings above.
            with patch.dict(os.environ, environment), patch("urllib.request._opener", None):
                with self.assertRaises(OllamaError):
                    # Nothing listens there, so only the proxy could answer.
                    self._generate(f"http://127.0.0.1:{_free_port()}")
        self.assertEqual(proxy.seen, [])

    def test_a_redirect_from_a_loopback_host_is_refused(self):
        with _Listener(_redirect_to_target) as server:
            with self.assertRaisesRegex(OllamaError, "redirect refused"):
                self._generate(server.url)
        self.assertEqual(server.seen, [("POST", "/api/generate")])

    def test_another_host_still_uses_the_proxy_but_refuses_its_redirect(self):
        with _Listener(_redirect_to_target) as proxy:
            environment = {"HTTP_PROXY": proxy.url, "http_proxy": proxy.url, "NO_PROXY": "", "no_proxy": ""}
            with patch.dict(os.environ, environment):
                with self.assertRaisesRegex(OllamaError, "redirect refused"):
                    self._generate("http://ollama.invalid:11434")
        self.assertEqual(proxy.seen, [("POST", "http://ollama.invalid:11434/api/generate")])

    def test_an_oversized_response_is_refused(self):
        body = json.dumps({"response": "x" * 5000}).encode()
        with _Listener(lambda handler: (200, {"Content-Type": "application/json"}, body)) as server:
            with patch("zotero_pdf_text._ollama_client.MAX_RESPONSE_BYTES", 1000):
                with self.assertRaisesRegex(OllamaError, "larger than 1000 bytes"):
                    self._generate(server.url)
            self.assertEqual(self._generate(server.url), "x" * 5000)

    def test_configured_loopback_hosts_are_recognized(self):
        for host in ("localhost", "127.0.0.1", "::1", "[::1]"):
            with self.subTest(host=host):
                url = ImageOcrSettings(host=host).base_url
                self.assertTrue(is_loopback_endpoint(url), url)
        self.assertEqual(ImageOcrSettings(host="::1", port=8080).base_url, "http://[::1]:8080")
        self.assertFalse(is_loopback_endpoint(ImageOcrSettings(host="ollama.example").base_url))

    def test_other_loopback_spellings(self):
        for host in ("localhost.", "LocalHost.", "127.0.0.2", "[::ffff:127.0.0.1]", "[::ffff:7f00:1]"):
            with self.subTest(host=host):
                self.assertTrue(is_loopback_endpoint(f"http://{host}:11434"), host)
        # Not a loopback destination, or not one without a name lookup.
        for host in ("0.0.0.0", "[::]", "127.1", "127.0.0.1.", "localhost..", "foo.localhost",
                     "[::ffff:10.0.0.1]", "[::ffff:0.0.0.0]", "localhost.example"):
            with self.subTest(host=host):
                self.assertFalse(is_loopback_endpoint(f"http://{host}:11434"), host)


if __name__ == "__main__":
    unittest.main()
