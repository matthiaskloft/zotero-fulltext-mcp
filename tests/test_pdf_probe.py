"""PDF probes run in a worker process with a timeout, never in the calling process (S3)."""

from __future__ import annotations

import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from zotero_pdf_text import pdf_probe
from zotero_pdf_text.converter import _sample_drawing_density
from zotero_pdf_text.pdf_probe import extract_early_text

CORPUS_PDF = Path(__file__).parent / "fixtures" / "ocr_corpus" / "corpus.pdf"

# Stand-in workers: they answer the start-up handshake, then misbehave on the first request.
_READY = 'import sys; sys.stdout.write(\'{"status": "ready"}\\n\'); sys.stdout.flush(); '
HANGING_WORKER = (
    _READY + "import json, time\n"
    "for line in sys.stdin:\n"
    "    if json.loads(line)['op'] == 'hang': time.sleep(60)\n"
    "    sys.stdout.write('{\"ok\": 1}\\n'); sys.stdout.flush()\n"
)
NOISY_START_WORKER = "print('banner from a site hook', flush=True); " + _READY + (
    "sys.stdin.readline(); sys.stdout.write('{\"ok\": 1}\\n'); sys.stdout.flush()"
)
CRASHING_WORKER = _READY + "import os; sys.stdin.readline(); os._exit(3)"


class PdfProbeIsolationTests(unittest.TestCase):
    def test_probes_do_not_open_the_pdf_in_this_process(self):
        import pymupdf

        with patch.object(pymupdf, "open", side_effect=AssertionError("PDF opened in the calling process")):
            text, page_count = extract_early_text(CORPUS_PDF, pages=3, max_page_chars=12000)
            density = _sample_drawing_density(CORPUS_PDF)
        self.assertEqual(page_count, 6)
        self.assertIn("CORPUSMARK", text)
        self.assertGreater(density, 0.0)

    def test_unreadable_pdf_raises_and_the_worker_keeps_serving(self):
        with tempfile.TemporaryDirectory() as tmp:
            junk = Path(tmp) / "junk.pdf"
            junk.write_bytes(b"%PDF-1.4\nnot really a pdf")
            with self.assertRaises(pdf_probe.PdfProbeError):
                extract_early_text(junk, pages=3, max_page_chars=100)
        _text, page_count = extract_early_text(CORPUS_PDF, pages=1, max_page_chars=100)
        self.assertEqual(page_count, 6)

    def test_concurrent_callers_each_get_their_own_reply(self):
        # `convert --workers N` probes from a thread pool; replies must not cross between callers.
        errors: list[BaseException] = []

        def probe(index: int) -> None:
            try:
                for _ in range(5):
                    if index % 2:
                        self.assertEqual(extract_early_text(CORPUS_PDF, pages=1, max_page_chars=50)[1], 6)
                    else:
                        self.assertGreater(pdf_probe.sample_drawing_density(CORPUS_PDF, sample_pages=2), -1)
            except BaseException as exc:  # noqa: BLE001 - reported below
                errors.append(exc)

        threads = [threading.Thread(target=probe, args=(index,)) for index in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])


class PdfProbeWorkerFailureTests(unittest.TestCase):
    def _worker(self, script: str) -> pdf_probe._ProbeWorker:
        worker = pdf_probe._ProbeWorker([sys.executable, "-c", script])
        self.addCleanup(worker.close)
        return worker

    def test_a_hanging_probe_times_out_and_the_worker_is_replaced(self):
        worker = self._worker(HANGING_WORKER)
        started = time.monotonic()
        with self.assertRaises(pdf_probe.PdfProbeTimeoutError):
            worker.request({"op": "hang"}, timeout=1)
        self.assertLess(time.monotonic() - started, 30)
        self.assertIsNone(worker._process)  # killed, not left running
        self.assertEqual(worker.request({"op": "quick"}, timeout=30), {"ok": 1})

    def test_output_before_the_handshake_is_skipped(self):
        self.assertEqual(self._worker(NOISY_START_WORKER).request({"op": "quick"}, timeout=30), {"ok": 1})

    def test_an_interrupted_request_does_not_leave_its_reply_for_the_next_caller(self):
        worker = self._worker(HANGING_WORKER)
        with patch.object(worker, "_next_reply", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                worker.request({"op": "quick"}, timeout=30)
        self.assertIsNone(worker._process)

    def test_a_crashing_probe_raises_instead_of_waiting_for_the_timeout(self):
        worker = self._worker(CRASHING_WORKER)
        started = time.monotonic()
        with self.assertRaisesRegex(pdf_probe.PdfProbeError, "exited"):
            worker.request({"op": "early_text"}, timeout=60)
        self.assertLess(time.monotonic() - started, 30)

    def test_dry_run_reports_a_failed_probe_as_an_error_row(self):
        # Not as empty early text, which would map the PDF as unverified instead of an error.
        from zotero_pdf_text.config import ProjectConfig
        from zotero_pdf_text.mapper import SourceFile, build_mapping_rows

        from test_mapper import _record

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pdf = root / "paper.pdf"
            source = SourceFile(path=pdf, suffix=".pdf", size=4, modified="2026-12-01T12:00:00", sha256="abc")
            config = ProjectConfig(root, root, root, root / "out")
            timeout = pdf_probe.PdfProbeTimeoutError("PDF probe exceeded 60 seconds")
            with patch("zotero_pdf_text.mapper.extract_early_text", side_effect=timeout):
                rows = build_mapping_rows(config, [_record("KEY", "attachments:paper.pdf")], [source], [])
        self.assertEqual((rows[0].classification, rows[0].identity_rule), ("error", "pdf_probe_failed"))
        self.assertIn("exceeded 60 seconds", rows[0].error)
    def test_a_worker_that_cannot_start_ends_the_run(self):
        # Not a per-PDF failure: dry-run must not mark every PDF unreadable and exit 0.
        worker = self._worker("import sys; sys.exit(1)")
        with self.assertRaisesRegex(pdf_probe.PdfProbeUnavailableError, "start-up"):
            worker.request({"op": "early_text"}, timeout=60)

    def test_dry_run_lets_an_unavailable_worker_end_the_run(self):
        from zotero_pdf_text.config import ProjectConfig
        from zotero_pdf_text.mapper import SourceFile, build_mapping_rows

        from test_mapper import _record

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = SourceFile(path=root / "paper.pdf", suffix=".pdf", size=4, modified="2026-12-01T12:00:00", sha256="abc")
            config = ProjectConfig(root, root, root, root / "out")
            unavailable = pdf_probe.PdfProbeUnavailableError("PDF probe worker exited during start-up")
            with patch("zotero_pdf_text.mapper.extract_early_text", side_effect=unavailable):
                with self.assertRaises(pdf_probe.PdfProbeUnavailableError):
                    build_mapping_rows(config, [_record("KEY", "attachments:paper.pdf")], [source], [])



if __name__ == "__main__":
    unittest.main()
