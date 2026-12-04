import csv
import hashlib
import itertools
import json
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from zotero_pdf_text.config import ProjectConfig
from zotero_pdf_text.converter import convert_sample, convert_unverified, convert_verified, default_worker_count


class ConverterTests(unittest.TestCase):
    def test_default_worker_count_caps_windows_concurrency(self):
        with patch("zotero_pdf_text.converter.os.cpu_count", return_value=12):
            with patch("zotero_pdf_text.converter.sys.platform", "win32"):
                self.assertEqual(default_worker_count(), 2)
            with patch("zotero_pdf_text.converter.sys.platform", "linux"):
                self.assertEqual(default_worker_count(), 8)
        with patch("zotero_pdf_text.converter.os.cpu_count", return_value=4):
            with patch("zotero_pdf_text.converter.sys.platform", "win32"):
                self.assertEqual(default_worker_count(), 1)

    def test_native_failure_without_stderr_reports_code_without_source_path(self):
        from zotero_pdf_text.converter import _stderr_tail

        error = subprocess.CalledProcessError(0xC000070A, ["python", "private-paper.pdf"])
        self.assertEqual(_stderr_tail(error), "NativeExtractorCrash: exit status 3221227274")

    def test_native_primary_crash_retries_fallback_at_lower_concurrency(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pdf = root / "paper.pdf"
            pdf.write_bytes(b"%PDF")
            report = root / "mapping_report.csv"
            _write_mapping_report(report, pdf)
            calls = []

            def extract(args, **kwargs):
                tool = args[args.index("--tool") + 1]
                calls.append(tool)
                if len(calls) == 1:
                    raise subprocess.CalledProcessError(0xC000070A, args, stderr="private path")
                Path(args[4]).write_text("Fallback" if len(calls) == 2 else "Primary", encoding="utf-8")

            config = ProjectConfig(root, root, root, root / "output")
            with patch("zotero_pdf_text.converter.subprocess.run", side_effect=extract):
                run_dir = convert_verified(config, report, workers=4)
            self.assertEqual(run_dir.parent, config.output_root / "runs")
            self.assertTrue(run_dir.name.endswith("_convert-verified"))
            with (run_dir / "manifest.csv").open(encoding="utf-8-sig", newline="") as handle:
                result = next(csv.DictReader(handle))
            self.assertEqual(calls, ["pymupdf4llm.to_markdown", "pymupdf.get_text", "pymupdf4llm.to_markdown"])
            self.assertEqual(result["status"], "converted")
            self.assertEqual(result["extraction_tool"], "pymupdf4llm.to_markdown")
            self.assertEqual(len(result["source_sha256"]), 64)
            self.assertIn("Primary", Path(result["output_path"]).read_text(encoding="utf-8"))
            summary = (run_dir / "summary.md").read_text(encoding="utf-8")
            self.assertIn("Native crash retries attempted: 1 (workers: 2)", summary)
            self.assertIn("Native crash retries recovered: 1", summary)
            self.assertNotIn("private path", summary)

    def test_native_retry_failure_preserves_existing_markdown_and_images(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pdf = root / "paper.pdf"
            pdf.write_bytes(b"%PDF")
            report = root / "mapping_report.csv"
            _write_mapping_report(report, pdf)
            run_dir = root / "output" / "run"
            markdown = run_dir / "markdown" / "0001_zotero_PARENT.md"
            markdown.parent.mkdir(parents=True)
            markdown.write_text("Usable old text", encoding="utf-8")
            image_dir = run_dir / "images" / markdown.stem
            image_dir.mkdir(parents=True)
            image = image_dir / "figure.png"
            image.write_bytes(b"old image")
            calls = []

            def crash(args, **kwargs):
                calls.append(args[args.index("--tool") + 1])
                raise subprocess.CalledProcessError(0xC000070A, args, stderr="private path")

            config = ProjectConfig(root, root, root, root / "output")
            with patch("zotero_pdf_text.converter.subprocess.run", side_effect=crash):
                convert_verified(config, report, output_dir=run_dir, resume=True, force=True, workers=4)
            self.assertEqual(len(calls), 4)
            self.assertEqual(markdown.read_text(encoding="utf-8"), "Usable old text")
            self.assertEqual(image.read_bytes(), b"old image")
            with (run_dir / "manifest.csv").open(encoding="utf-8-sig", newline="") as handle:
                result = next(csv.DictReader(handle))
            self.assertEqual(result["status"], "error")
            self.assertIn("native crash retry: native exit status 3221227274", result["error"])
            self.assertNotIn("private path", result["error"])
            self.assertIn("Native crash retries still-failed: 1", (run_dir / "summary.md").read_text(encoding="utf-8"))

    def test_native_fallback_does_not_replace_existing_markdown_before_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pdf = root / "paper.pdf"
            pdf.write_bytes(b"%PDF")
            report = root / "mapping_report.csv"
            _write_mapping_report(report, pdf)
            run_dir = root / "output" / "run"
            markdown = run_dir / "markdown" / "0001_zotero_PARENT.md"
            markdown.parent.mkdir(parents=True)
            markdown.write_text("Previously indexed body", encoding="utf-8")
            calls = []

            def extract(args, **kwargs):
                calls.append(args[args.index("--tool") + 1])
                if len(calls) == 2:
                    Path(args[4]).write_text("Inferior fallback", encoding="utf-8")
                    return
                raise subprocess.CalledProcessError(0xC000070A, args)

            config = ProjectConfig(root, root, root, root / "output")
            with patch("zotero_pdf_text.converter.subprocess.run", side_effect=extract):
                convert_verified(config, report, output_dir=run_dir, resume=True, force=True, workers=4)
            self.assertEqual(len(calls), 4)
            self.assertEqual(markdown.read_text(encoding="utf-8"), "Previously indexed body")
            with (run_dir / "manifest.csv").open(encoding="utf-8-sig", newline="") as handle:
                result = next(csv.DictReader(handle))
            self.assertEqual(result["status"], "error")
            self.assertIn("existing Markdown retained", result["error"])

    def test_fully_failed_native_crash_recovers_in_one_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pdf = root / "paper.pdf"
            pdf.write_bytes(b"%PDF")
            report = root / "mapping_report.csv"
            _write_mapping_report(report, pdf)
            calls = []

            def extract(args, **kwargs):
                calls.append(args[args.index("--tool") + 1])
                if len(calls) <= 2:
                    raise subprocess.CalledProcessError(0xC000070A, args)
                Path(args[4]).write_text("Recovered primary", encoding="utf-8")

            config = ProjectConfig(root, root, root, root / "output")
            with patch("zotero_pdf_text.converter.subprocess.run", side_effect=extract):
                run_dir = convert_verified(config, report, workers=4)
            self.assertEqual(len(calls), 3)
            with (run_dir / "manifest.csv").open(encoding="utf-8-sig", newline="") as handle:
                result = next(csv.DictReader(handle))
            self.assertEqual(result["status"], "converted")
            self.assertEqual(result["extraction_tool"], "pymupdf4llm.to_markdown")
            self.assertEqual(len(result["source_sha256"]), 64)
            self.assertIn("Native crash retries recovered: 1", (run_dir / "summary.md").read_text(encoding="utf-8"))

    def test_failed_upgrade_keeps_initial_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pdf = root / "paper.pdf"
            pdf.write_bytes(b"%PDF")
            report = root / "mapping_report.csv"
            _write_mapping_report(report, pdf)
            calls = []

            def extract(args, **kwargs):
                calls.append(args[args.index("--tool") + 1])
                if len(calls) == 1:
                    raise subprocess.CalledProcessError(0xC000070A, args)
                if len(calls) == 3:
                    raise subprocess.CalledProcessError(1, args, stderr="ordinary failure")
                Path(args[4]).write_text(
                    "Usable fallback" if len(calls) == 2 else "Different fallback", encoding="utf-8"
                )

            config = ProjectConfig(root, root, root, root / "output")
            with patch("zotero_pdf_text.converter.subprocess.run", side_effect=extract):
                run_dir = convert_verified(config, report, workers=4)
            self.assertEqual(len(calls), 4)
            with (run_dir / "manifest.csv").open(encoding="utf-8-sig", newline="") as handle:
                result = next(csv.DictReader(handle))
            self.assertEqual(result["status"], "converted")
            self.assertEqual(result["extraction_tool"], "pymupdf.get_text")
            self.assertIn("Usable fallback", Path(result["output_path"]).read_text(encoding="utf-8"))
            self.assertIn("Native crash retries fallback-only: 1", (run_dir / "summary.md").read_text(encoding="utf-8"))

    def test_successful_forced_conversion_promotes_staged_images(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pdf = root / "paper.pdf"
            pdf.write_bytes(b"%PDF")
            report = root / "mapping_report.csv"
            _write_mapping_report(report, pdf)
            run_dir = root / "output" / "run"
            markdown = run_dir / "markdown" / "0001_zotero_PARENT.md"
            markdown.parent.mkdir(parents=True)
            markdown.write_text("Old body", encoding="utf-8")
            image_dir = run_dir / "images" / markdown.stem
            image_dir.mkdir(parents=True)
            (image_dir / "old.png").write_bytes(b"old")

            def extract(args, **kwargs):
                staged_dir = Path(args[args.index("--image-dir") + 1])
                staged_dir.mkdir(parents=True)
                (staged_dir / "new.png").write_bytes(b"new")
                Path(args[4]).write_text(f"![figure]({(staged_dir / 'new.png').as_posix()})", encoding="utf-8")

            config = ProjectConfig(root, root, root, root / "output")
            with patch("zotero_pdf_text.converter.subprocess.run", side_effect=extract):
                convert_verified(config, report, output_dir=run_dir, resume=True, force=True, workers=1)
            self.assertEqual((image_dir / "new.png").read_bytes(), b"new")
            self.assertFalse((image_dir / "old.png").exists())
            self.assertIn("](../images/0001_zotero_PARENT/new.png)", markdown.read_text(encoding="utf-8"))

    def test_ordinary_extractor_error_and_timeout_do_not_retry(self):
        for first_error in (
            subprocess.CalledProcessError(1, ["python"], stderr="ordinary failure"),
            subprocess.CalledProcessError(1, ["python"], stderr="NativeExtractorCrash: exit status 3221227274"),
            subprocess.TimeoutExpired(["python"], 5),
        ):
            with self.subTest(first_error=type(first_error).__name__), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                pdf = root / "paper.pdf"
                pdf.write_bytes(b"%PDF")
                report = root / "mapping_report.csv"
                _write_mapping_report(report, pdf)
                calls = []

                def extract(args, **kwargs):
                    calls.append(args[args.index("--tool") + 1])
                    if len(calls) == 1:
                        raise first_error
                    Path(args[4]).write_text("Fallback", encoding="utf-8")

                config = ProjectConfig(root, root, root, root / "output")
                with patch("zotero_pdf_text.converter.subprocess.run", side_effect=extract):
                    run_dir = convert_verified(config, report, workers=4)
                self.assertEqual(len(calls), 2)
                self.assertIn("Native crash retries attempted: 0", (run_dir / "summary.md").read_text(encoding="utf-8"))

    def test_convert_sample_writes_markdown_and_manifest_for_verified_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "mapping_report.csv"
            pdf = root / "paper.pdf"
            pdf.write_bytes(b"%PDF")
            _write_mapping_report(report, pdf)
            config = ProjectConfig(root, root, root, root / "output")

            with patch("zotero_pdf_text.converter.subprocess.run", side_effect=_write_raw_markdown):
                run_dir = convert_sample(config, report, limit=1)

            manifest = run_dir / "manifest.csv"
            markdown_files = list((run_dir / "markdown").glob("*.md"))
            self.assertEqual(len(markdown_files), 1)
            self.assertTrue(manifest.exists())
            markdown = markdown_files[0].read_text(encoding="utf-8")
            self.assertTrue(markdown_files[0].name.startswith("0001_"))
            self.assertIn('zotero_attachment_key: "ATTACH"', markdown)
            self.assertIn('citation_key: "smithTitle2024"', markdown)
            self.assertIn('extraction_tool: "pymupdf4llm.to_markdown"', markdown)
            self.assertIn("# Extracted", markdown)
            with manifest.open("r", encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(rows[0]["status"], "converted")
            self.assertEqual(rows[0]["extraction_tool"], "pymupdf4llm.to_markdown")
            self.assertEqual(rows[0]["zotero_parent_key"], "PARENT")
            self.assertEqual(rows[0]["citation_key"], "smithTitle2024")
            self.assertEqual(rows[0]["output_path"], str(markdown_files[0]))

    def test_convert_sample_passes_image_dir_for_primary_tool_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "mapping_report.csv"
            pdf = root / "paper.pdf"
            pdf.write_bytes(b"%PDF")
            _write_mapping_report(report, pdf)
            config = ProjectConfig(root, root, root, root / "output")

            calls: list[list[str]] = []

            def _capture_and_write(args, **kwargs):
                calls.append(args)
                _write_raw_markdown(args, **kwargs)

            with patch("zotero_pdf_text.converter.subprocess.run", side_effect=_capture_and_write):
                run_dir = convert_sample(config, report, limit=1)

            markdown_files = list((run_dir / "markdown").glob("*.md"))
            expected_images_dir = run_dir / "images" / markdown_files[0].stem
            self.assertEqual(len(calls), 1)
            self.assertIn("--image-dir", calls[0])
            self.assertEqual(calls[0][calls[0].index("--image-dir") + 1], str(expected_images_dir))
            self.assertEqual(calls[0][calls[0].index("--tool") + 1], "pymupdf4llm.to_markdown")

    def test_convert_sample_scales_timeout_for_long_documents(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "mapping_report.csv"
            pdf = root / "paper.pdf"
            pdf.write_bytes(b"%PDF")
            _write_mapping_report(report, pdf, page_count="500")
            config = ProjectConfig(root, root, root, root / "output")

            calls: list[dict] = []

            def _capture_and_write(args, **kwargs):
                calls.append(kwargs)
                _write_raw_markdown(args, **kwargs)

            with patch("zotero_pdf_text.converter.subprocess.run", side_effect=_capture_and_write):
                convert_sample(config, report, limit=1, timeout_seconds=600)

            self.assertEqual(calls[0]["timeout"], 2000)

    def test_convert_sample_keeps_base_timeout_for_short_documents(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "mapping_report.csv"
            pdf = root / "paper.pdf"
            pdf.write_bytes(b"%PDF")
            _write_mapping_report(report, pdf, page_count="10")
            config = ProjectConfig(root, root, root, root / "output")

            calls: list[dict] = []

            def _capture_and_write(args, **kwargs):
                calls.append(kwargs)
                _write_raw_markdown(args, **kwargs)

            with patch("zotero_pdf_text.converter.subprocess.run", side_effect=_capture_and_write):
                convert_sample(config, report, limit=1, timeout_seconds=600)

            self.assertEqual(calls[0]["timeout"], 600)

    def test_convert_sample_extends_timeout_for_drawing_dense_documents(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "mapping_report.csv"
            pdf = root / "paper.pdf"
            pdf.write_bytes(b"%PDF")
            _write_mapping_report(report, pdf, page_count="200")
            config = ProjectConfig(root, root, root, root / "output")

            calls: list[dict] = []

            def _capture_and_write(args, **kwargs):
                calls.append(kwargs)
                _write_raw_markdown(args, **kwargs)

            with (
                patch("zotero_pdf_text.converter.subprocess.run", side_effect=_capture_and_write),
                patch("zotero_pdf_text.converter._sample_drawing_density", return_value=40.0),
            ):
                convert_sample(config, report, limit=1, timeout_seconds=600)

            # density 40 / divisor 10 = +4x, capped at the 5x multiplier: 200 * 4 * 5 = 4000
            self.assertEqual(calls[0]["timeout"], 4000)

    def test_convert_sample_ignores_drawing_density_when_scan_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "mapping_report.csv"
            pdf = root / "paper.pdf"
            pdf.write_bytes(b"%PDF")
            _write_mapping_report(report, pdf, page_count="500")
            config = ProjectConfig(root, root, root, root / "output")

            calls: list[dict] = []

            def _capture_and_write(args, **kwargs):
                calls.append(kwargs)
                _write_raw_markdown(args, **kwargs)

            with patch("zotero_pdf_text.converter.subprocess.run", side_effect=_capture_and_write):
                convert_sample(config, report, limit=1, timeout_seconds=600)

            # unreadable/fake PDF bytes -> density scan fails closed to 0 -> plain page-count timeout
            self.assertEqual(calls[0]["timeout"], 2000)

    def test_persisted_skip_list_skips_straight_to_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "mapping_report.csv"
            pdf = root / "paper.pdf"
            pdf.write_bytes(b"%PDF")
            _write_mapping_report(report, pdf)
            output_root = root / "output"
            (output_root / "review").mkdir(parents=True, exist_ok=True)
            (output_root / "review" / "timeout_skip_list.json").write_text(
                json.dumps({"version": 1, "entries": {"ATTACH": {"reason": "test"}}}), encoding="utf-8"
            )
            config = ProjectConfig(root, root, root, output_root)

            calls: list[list[str]] = []

            def _capture_and_write_fallback(args, **kwargs):
                calls.append(args)
                Path(args[4]).write_text("Fallback text", encoding="utf-8")

            with patch("zotero_pdf_text.converter.subprocess.run", side_effect=_capture_and_write_fallback):
                run_dir = convert_sample(config, report, limit=1)

            markdown_file = next((run_dir / "markdown").glob("*.md"))
            markdown = markdown_file.read_text(encoding="utf-8")
            self.assertIn('extraction_tool: "pymupdf.get_text"', markdown)
            # only the fallback ran -- the primary extractor was never invoked
            self.assertEqual(len(calls), 1)
            self.assertNotIn("--image-dir", calls[0])
            with (run_dir / "manifest.csv").open("r", encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertIn("primary extractor skipped", rows[0]["error"])

    def test_corrupt_skip_list_file_fails_open(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "mapping_report.csv"
            pdf = root / "paper.pdf"
            pdf.write_bytes(b"%PDF")
            _write_mapping_report(report, pdf)
            output_root = root / "output"
            (output_root / "review").mkdir(parents=True, exist_ok=True)
            (output_root / "review" / "timeout_skip_list.json").write_text("{not valid json", encoding="utf-8")
            config = ProjectConfig(root, root, root, output_root)

            with patch("zotero_pdf_text.converter.subprocess.run", side_effect=_write_raw_markdown):
                run_dir = convert_sample(config, report, limit=1)

            with (run_dir / "manifest.csv").open("r", encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))
            # corrupt skip list -> no entries skipped -> primary extractor still ran normally
            self.assertEqual(rows[0]["status"], "converted")
            self.assertEqual(rows[0]["extraction_tool"], "pymupdf4llm.to_markdown")

    def test_timeout_error_reports_scaled_duration_not_base_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "mapping_report.csv"
            pdf = root / "paper.pdf"
            pdf.write_bytes(b"%PDF")
            _write_mapping_report(report, pdf, page_count="500")
            config = ProjectConfig(root, root, root, root / "output")

            def _raise_timeout(args, **kwargs):
                raise subprocess.TimeoutExpired(cmd=args, timeout=kwargs.get("timeout"))

            with patch("zotero_pdf_text.converter.subprocess.run", side_effect=_raise_timeout):
                run_dir = convert_sample(config, report, limit=1, timeout_seconds=600)

            with (run_dir / "manifest.csv").open("r", encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(rows[0]["status"], "error")
            self.assertIn("exceeded 2000 seconds", rows[0]["error"])

    def test_convert_sample_uses_fallback_after_primary_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "mapping_report.csv"
            pdf = root / "paper.pdf"
            pdf.write_bytes(b"%PDF")
            _write_mapping_report(report, pdf)
            config = ProjectConfig(root, root, root, root / "output")

            calls: list[list[str]] = []

            def _capture_then_fallback(args, **kwargs):
                calls.append(args)
                return _fail_primary_then_write_fallback(args, **kwargs)

            with patch("zotero_pdf_text.converter.subprocess.run", side_effect=_capture_then_fallback):
                run_dir = convert_sample(config, report, limit=1)

            markdown_file = next((run_dir / "markdown").glob("*.md"))
            markdown = markdown_file.read_text(encoding="utf-8")
            self.assertIn('extraction_tool: "pymupdf.get_text"', markdown)
            self.assertIn("Fallback text", markdown)
            with (run_dir / "manifest.csv").open("r", encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(rows[0]["status"], "converted")
            self.assertEqual(rows[0]["extraction_tool"], "pymupdf.get_text")
            self.assertEqual(len(calls), 2)
            self.assertIn("--image-dir", calls[0])
            self.assertNotIn("--image-dir", calls[1])
            self.assertIn("Primary extractor failed; fallback used", rows[0]["error"])

    def test_primary_timeout_writes_timeout_candidate_with_fallback_used(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "mapping_report.csv"
            pdf = root / "paper.pdf"
            pdf.write_bytes(b"%PDF")
            _write_mapping_report(report, pdf, page_count="10")
            output_root = root / "output"
            config = ProjectConfig(root, root, root, output_root)

            with patch("zotero_pdf_text.converter.subprocess.run", side_effect=_timeout_primary_then_write_fallback):
                run_dir = convert_sample(config, report, limit=1, timeout_seconds=600)

            with (run_dir / "timeout_candidates.csv").open("r", encoding="utf-8-sig", newline="") as handle:
                run_rows = list(csv.DictReader(handle))
            self.assertEqual(len(run_rows), 1)
            self.assertEqual(run_rows[0]["fallback_outcome"], "fallback_used")
            self.assertEqual(run_rows[0]["conversion_status"], "converted")
            self.assertEqual(run_rows[0]["attempted_timeout_seconds"], "600")
            self.assertEqual(run_rows[0]["suggested_next_timeout_seconds"], "1200")

            master_path = output_root / "review" / "timeout_candidates.jsonl"
            master_records = [json.loads(line) for line in master_path.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(master_records), 1)
            self.assertEqual(master_records[0]["status"], "pending")
            self.assertEqual(master_records[0]["occurrence_count"], 1)
            self.assertEqual(master_records[0]["zotero_attachment_key"], "ATTACH")

    def test_primary_and_fallback_timeout_writes_timeout_candidate_with_fallback_failed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "mapping_report.csv"
            pdf = root / "paper.pdf"
            pdf.write_bytes(b"%PDF")
            _write_mapping_report(report, pdf, page_count="10")
            output_root = root / "output"
            config = ProjectConfig(root, root, root, output_root)

            with patch("zotero_pdf_text.converter.subprocess.run", side_effect=_timeout_primary_and_fallback):
                run_dir = convert_sample(config, report, limit=1, timeout_seconds=600)

            with (run_dir / "manifest.csv").open("r", encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(rows[0]["status"], "error")

            with (run_dir / "timeout_candidates.csv").open("r", encoding="utf-8-sig", newline="") as handle:
                run_rows = list(csv.DictReader(handle))
            self.assertEqual(len(run_rows), 1)
            self.assertEqual(run_rows[0]["fallback_outcome"], "fallback_failed")
            self.assertEqual(run_rows[0]["conversion_status"], "error")
            # The source hash at the timed-out attempt is kept, even though no text was produced.
            self.assertEqual(run_rows[0]["source_sha256"], hashlib.sha256(b"%PDF").hexdigest())

    def test_called_process_error_on_primary_does_not_write_timeout_candidate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "mapping_report.csv"
            pdf = root / "paper.pdf"
            pdf.write_bytes(b"%PDF")
            _write_mapping_report(report, pdf, page_count="10")
            output_root = root / "output"
            config = ProjectConfig(root, root, root, output_root)

            with patch("zotero_pdf_text.converter.subprocess.run", side_effect=_fail_primary_then_write_fallback):
                run_dir = convert_sample(config, report, limit=1, timeout_seconds=600)

            with (run_dir / "timeout_candidates.csv").open("r", encoding="utf-8-sig", newline="") as handle:
                run_rows = list(csv.DictReader(handle))
            self.assertEqual(run_rows, [])
            self.assertFalse((output_root / "review" / "timeout_candidates.jsonl").exists())

    def test_master_timeout_candidates_jsonl_accumulates_occurrence_count_across_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "mapping_report.csv"
            pdf = root / "paper.pdf"
            pdf.write_bytes(b"%PDF")
            _write_mapping_report(report, pdf, page_count="10")
            output_root = root / "output"
            config = ProjectConfig(root, root, root, output_root)

            master_path = output_root / "review" / "timeout_candidates.jsonl"

            def read_master():
                lines = master_path.read_text(encoding="utf-8").splitlines()
                return [json.loads(line) for line in lines]

            # Detection timestamps come from the wall clock, so pin them: the invariant under test
            # is that a re-detection KEEPS first_detected_at while refreshing last_detected_at, and
            # that is only observable when the two runs carry *different* timestamps. Reading the
            # real clock leaves the assertion at the mercy of whether the runs straddle a second
            # boundary -- it passes on a fast machine whether the code is right or not, and the
            # original equality assertion failed on macOS for exactly that reason.
            # The clock advances a day on every reading, so run 2's detection can never share a
            # timestamp with run 1's. The converter calls now() for other things too (run summaries),
            # hence an advancing clock rather than a fixed pair of values.
            ticks = itertools.count()
            def advancing_now():
                return datetime(2026, 1, 1, 9, 0, 0) + timedelta(days=next(ticks))

            with (
                patch("zotero_pdf_text.converter.subprocess.run", side_effect=_timeout_primary_then_write_fallback),
                patch("zotero_pdf_text.converter.datetime") as clock,
            ):
                clock.now.side_effect = advancing_now
                convert_sample(config, report, limit=1, timeout_seconds=600, output_dir=root / "run1")
                first_run = read_master()[0]
                convert_sample(config, report, limit=1, timeout_seconds=600, output_dir=root / "run2")

            master_records = read_master()
            self.assertEqual(len(master_records), 1)
            self.assertEqual(master_records[0]["occurrence_count"], 2)
            self.assertEqual(master_records[0]["first_detected_at"], first_run["first_detected_at"])
            self.assertLess(
                master_records[0]["first_detected_at"], master_records[0]["last_detected_at"]
            )

    def test_convert_unverified_targets_unverified_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "mapping_report.csv"
            pdf = root / "paper.pdf"
            pdf.write_bytes(b"%PDF")
            _write_mapping_report(report, pdf)
            config = ProjectConfig(root, root, root, root / "output")

            with patch("zotero_pdf_text.converter.subprocess.run", side_effect=_write_raw_markdown):
                run_dir = convert_unverified(config, report, workers=1)

            with (run_dir / "manifest.csv").open("r", encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["classification"], "mapped_unverified")

    def test_convert_unverified_skips_attachments_already_in_sidecar_index(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "mapping_report.csv"
            pdf_indexed = root / "indexed.pdf"
            pdf_new = root / "new.pdf"
            pdf_indexed.write_bytes(b"%PDF")
            pdf_new.write_bytes(b"%PDF")
            _write_unverified_mapping_report(
                report,
                [("ALREADY_INDEXED", pdf_indexed), ("NEW_ATTACH", pdf_new)],
            )
            output_root = root / "output"
            index_jsonl = output_root / "index" / "zotero_text_index.jsonl"
            index_jsonl.parent.mkdir(parents=True, exist_ok=True)
            index_jsonl.write_text(
                json.dumps({"zotero_attachment_key": "ALREADY_INDEXED"}) + "\n", encoding="utf-8"
            )
            config = ProjectConfig(root, root, root, output_root)

            with patch("zotero_pdf_text.converter.subprocess.run", side_effect=_write_raw_markdown):
                run_dir = convert_unverified(config, report, workers=1)

            with (run_dir / "manifest.csv").open("r", encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["zotero_attachment_key"], "NEW_ATTACH")

    def test_convert_unverified_accepts_explicit_index_jsonl_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "mapping_report.csv"
            pdf_indexed = root / "indexed.pdf"
            pdf_new = root / "new.pdf"
            pdf_indexed.write_bytes(b"%PDF")
            pdf_new.write_bytes(b"%PDF")
            _write_unverified_mapping_report(
                report,
                [("ALREADY_INDEXED", pdf_indexed), ("NEW_ATTACH", pdf_new)],
            )
            output_root = root / "output"
            custom_index = root / "custom_index.jsonl"
            custom_index.write_text(
                json.dumps({"zotero_attachment_key": "ALREADY_INDEXED"}) + "\n", encoding="utf-8"
            )
            config = ProjectConfig(root, root, root, output_root)

            with patch("zotero_pdf_text.converter.subprocess.run", side_effect=_write_raw_markdown):
                run_dir = convert_unverified(config, report, workers=1, index_jsonl=custom_index)

            with (run_dir / "manifest.csv").open("r", encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["zotero_attachment_key"], "NEW_ATTACH")

    def test_convert_unverified_fails_open_on_missing_or_corrupt_index(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "mapping_report.csv"
            pdf = root / "paper.pdf"
            pdf.write_bytes(b"%PDF")
            _write_unverified_mapping_report(report, [("ATTACH", pdf)])
            output_root = root / "output"
            index_jsonl = output_root / "index" / "zotero_text_index.jsonl"
            index_jsonl.parent.mkdir(parents=True, exist_ok=True)
            index_jsonl.write_text("{not valid json", encoding="utf-8")
            config = ProjectConfig(root, root, root, output_root)

            with patch("zotero_pdf_text.converter.subprocess.run", side_effect=_write_raw_markdown):
                run_dir = convert_unverified(config, report, workers=1)

            with (run_dir / "manifest.csv").open("r", encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))
            # a corrupt index just means nothing is skipped, not a conversion failure
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["zotero_attachment_key"], "ATTACH")

    def test_convert_unverified_fails_open_on_valid_non_object_json_line(self):
        # A syntactically valid JSON line that isn't an object (e.g. "[]" or "null") must not
        # crash load_indexed_keys with AttributeError from calling .get() on a non-dict value --
        # it should be skipped like any other line with no zotero_attachment_key, not treated as a
        # fatal error that aborts the whole run.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "mapping_report.csv"
            pdf = root / "paper.pdf"
            pdf.write_bytes(b"%PDF")
            _write_unverified_mapping_report(report, [("ATTACH", pdf)])
            output_root = root / "output"
            index_jsonl = output_root / "index" / "zotero_text_index.jsonl"
            index_jsonl.parent.mkdir(parents=True, exist_ok=True)
            index_jsonl.write_text("[]\nnull\n42\n", encoding="utf-8")
            config = ProjectConfig(root, root, root, output_root)

            with patch("zotero_pdf_text.converter.subprocess.run", side_effect=_write_raw_markdown):
                run_dir = convert_unverified(config, report, workers=1)

            with (run_dir / "manifest.csv").open("r", encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["zotero_attachment_key"], "ATTACH")

    def test_has_math_flows_from_sidecar_into_front_matter_and_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "mapping_report.csv"
            pdf = root / "paper.pdf"
            pdf.write_bytes(b"%PDF")
            _write_mapping_report(report, pdf)
            config = ProjectConfig(root, root, root, root / "output")

            with patch("zotero_pdf_text.converter.subprocess.run", side_effect=_write_raw_markdown_with_math):
                run_dir = convert_sample(config, report, limit=1)

            markdown_file = next((run_dir / "markdown").glob("*.md"))
            markdown = markdown_file.read_text(encoding="utf-8")
            self.assertIn("has_math: true", markdown)
            # A fresh extraction records the PDF library it ran on.
            self.assertRegex(markdown, r'\nextractor_version: "pymupdf \d+\.\d+[^"]*"\n')
            with (run_dir / "manifest.csv").open("r", encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(rows[0]["has_math"], "true")

    def test_resume_refreshes_front_matter_for_existing_markdown(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "mapping_report.csv"
            pdf = root / "paper.pdf"
            pdf.write_bytes(b"%PDF")
            _write_mapping_report(report, pdf, citation_key="newKey2024", title="New Title")
            run_dir = root / "output" / "run"
            markdown_dir = run_dir / "markdown"
            markdown_dir.mkdir(parents=True)
            markdown = markdown_dir / "0001_zotero_PARENT.md"
            markdown.write_text(
                '---\ntitle: "Old Title"\ncitation_key: "oldKey"\nextraction_tool: "pymupdf.get_text"\n'
                'extractor_version: "pymupdf 1.28.0"\n---\n\n# Old Body\n',
                encoding="utf-8",
            )
            config = ProjectConfig(root, root, root, root / "output")

            result_dir = convert_verified(config, report, output_dir=run_dir, resume=True, workers=1)

            self.assertEqual(result_dir, run_dir)
            refreshed = markdown.read_text(encoding="utf-8")
            self.assertIn('title: "New Title"', refreshed)
            self.assertIn('citation_key: "newKey2024"', refreshed)
            self.assertIn('extraction_tool: "pymupdf.get_text"', refreshed)
            # The body was not re-extracted, so the version it was extracted with stays.
            self.assertIn('extractor_version: "pymupdf 1.28.0"', refreshed)
            self.assertIn("# Old Body", refreshed)
            with (run_dir / "manifest.csv").open("r", encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(rows[0]["status"], "skipped_existing")
            self.assertEqual(rows[0]["citation_key"], "newKey2024")

    def test_force_reconverts_existing_markdown(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "mapping_report.csv"
            pdf = root / "paper.pdf"
            pdf.write_bytes(b"%PDF")
            _write_mapping_report(report, pdf)
            run_dir = root / "output" / "run"
            markdown_dir = run_dir / "markdown"
            markdown_dir.mkdir(parents=True)
            markdown = markdown_dir / "0001_zotero_PARENT.md"
            markdown.write_text("---\n---\n\nOld body", encoding="utf-8")
            config = ProjectConfig(root, root, root, root / "output")

            with patch("zotero_pdf_text.converter.subprocess.run", side_effect=_write_raw_markdown):
                convert_verified(config, report, output_dir=run_dir, resume=True, force=True, workers=1)

            refreshed = markdown.read_text(encoding="utf-8")
            self.assertIn("# Extracted", refreshed)
            self.assertNotIn("Old body", refreshed)
            with (run_dir / "manifest.csv").open("r", encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(rows[0]["status"], "converted")

    def test_force_failure_preserves_existing_markdown(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "mapping_report.csv"
            pdf = root / "paper.pdf"
            pdf.write_bytes(b"%PDF")
            _write_mapping_report(report, pdf)
            run_dir = root / "output" / "run"
            markdown_dir = run_dir / "markdown"
            markdown_dir.mkdir(parents=True)
            markdown = markdown_dir / "0001_zotero_PARENT.md"
            markdown.write_text("Old body", encoding="utf-8")
            config = ProjectConfig(root, root, root, root / "output")

            with patch("zotero_pdf_text.converter.subprocess.run", side_effect=subprocess.CalledProcessError(1, "cmd", stderr="failed")):
                convert_verified(config, report, output_dir=run_dir, resume=True, force=True, workers=1)

            self.assertEqual(markdown.read_text(encoding="utf-8"), "Old body")
            with (run_dir / "manifest.csv").open("r", encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(rows[0]["status"], "error")
            self.assertIn("CalledProcessError", rows[0]["error"])

    def test_resume_refresh_replace_failure_keeps_previous_markdown(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "mapping_report.csv"
            pdf = root / "paper.pdf"
            pdf.write_bytes(b"%PDF")
            _write_mapping_report(report, pdf, title="New Title")
            run_dir = root / "output" / "run"
            markdown_dir = run_dir / "markdown"
            markdown_dir.mkdir(parents=True)
            markdown = markdown_dir / "0001_zotero_PARENT.md"
            original = '---\ntitle: "Old Title"\nextraction_tool: "pymupdf.get_text"\n---\n\n# Old Body\n'
            markdown.write_text(original, encoding="utf-8", newline="\n")
            config = ProjectConfig(root, root, root, root / "output")

            with patch("zotero_pdf_text._atomic.replace_with_retry", side_effect=OSError("disk full")):
                convert_verified(config, report, output_dir=run_dir, resume=True, workers=1)

            self.assertEqual(markdown.read_text(encoding="utf-8"), original)
            self.assertEqual([path.name for path in markdown_dir.iterdir()], [markdown.name])
            with (run_dir / "manifest.csv").open("r", encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(rows[0]["status"], "error")

    def test_conversion_replace_failure_leaves_no_partial_markdown(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "mapping_report.csv"
            pdf = root / "paper.pdf"
            pdf.write_bytes(b"%PDF")
            _write_mapping_report(report, pdf)
            run_dir = root / "output" / "run"
            config = ProjectConfig(root, root, root, root / "output")

            with (
                patch("zotero_pdf_text.converter.subprocess.run", side_effect=_write_raw_markdown),
                patch("zotero_pdf_text._atomic.replace_with_retry", side_effect=OSError("disk full")),
            ):
                convert_verified(config, report, output_dir=run_dir, resume=True, workers=1)

            self.assertEqual(list((run_dir / "markdown").iterdir()), [])
            with (run_dir / "manifest.csv").open("r", encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(rows[0]["status"], "error")
            self.assertIn("disk full", rows[0]["error"])


def _write_mapping_report(
    path: Path, pdf: Path, *, citation_key: str = "smithTitle2024", title: str = "Title", page_count: str = "3"
) -> None:
    fieldnames = [
        "classification",
        "source_path",
        "safe_folder_id",
        "zotero_parent_key",
        "zotero_attachment_key",
        "title",
        "creators",
        "year",
        "doi",
        "citation_key",
        "page_count",
        "identity_status",
        "identity_rule",
    ]
    rows = [
        {
            "classification": "mapped_unverified",
            "source_path": str(pdf),
            "safe_folder_id": "skip",
        },
        {
            "classification": "mapped_verified",
            "source_path": str(pdf),
            "safe_folder_id": "zotero_PARENT",
                "zotero_parent_key": "PARENT",
                "zotero_attachment_key": "ATTACH",
                "title": title,
                "creators": "Jane Smith",
                "year": "2024",
                "doi": "10.1000/test",
                "citation_key": citation_key,
                "page_count": page_count,
            "identity_status": "verified",
            "identity_rule": "doi_exact",
        },
    ]
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def _write_unverified_mapping_report(path: Path, attachments: list[tuple[str, Path]]) -> None:
    fieldnames = [
        "classification",
        "source_path",
        "safe_folder_id",
        "zotero_parent_key",
        "zotero_attachment_key",
        "title",
        "creators",
        "year",
        "doi",
        "citation_key",
        "page_count",
        "identity_status",
        "identity_rule",
    ]
    rows = [
        {
            "classification": "mapped_unverified",
            "source_path": str(pdf),
            "safe_folder_id": f"zotero_{attachment_key}",
            "zotero_parent_key": f"PARENT_{attachment_key}",
            "zotero_attachment_key": attachment_key,
            "title": "Title",
            "creators": "Jane Smith",
            "year": "2024",
            "doi": "10.1000/test",
            "citation_key": f"smith{attachment_key}2024",
            "page_count": "3",
            "identity_status": "unverified",
            "identity_rule": "insufficient_evidence",
        }
        for attachment_key, pdf in attachments
    ]
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def _write_raw_markdown(args, **kwargs):
    Path(args[4]).write_text("# Extracted\n\nBody text", encoding="utf-8")


class PyMuPDFThreadSafetyTests(unittest.TestCase):
    """PyMuPDF does not support concurrent use from several threads (#242).

    `convert --workers N` runs rows on a thread pool. No PDF is opened in this process: the
    drawing-density sample runs in the probe worker, which serialises its callers
    (tests/test_pdf_probe.py), and extraction runs in a subprocess per paper.
    """

    def test_in_process_pymupdf_use_is_pinned(self):
        """Guard: a new in-process PyMuPDF call must be reviewed for thread safety and isolation.

        Only these modules import PyMuPDF. `_extract_markdown` and `math_detection` run in the
        extractor subprocess, and `pdf_probe` imports it only in the worker process's `_serve`.
        `converter` imports pymupdf4llm only to report whether it is installed.
        """
        import ast

        import zotero_pdf_text

        package = Path(zotero_pdf_text.__file__).parent
        importers = set()
        for module in package.glob("*.py"):
            tree = ast.parse(module.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                names = []
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom) and node.module:
                    names = [node.module]
                if any(name.split(".")[0] in {"pymupdf", "pymupdf4llm", "fitz"} for name in names):
                    importers.add(module.stem)
        self.assertEqual(importers, {"converter", "_extract_markdown", "math_detection", "pdf_probe"})

        tree = ast.parse((package / "converter.py").read_text(encoding="utf-8"))
        users = {
            function.name
            for function in ast.walk(tree)
            if isinstance(function, ast.FunctionDef)
            for node in ast.walk(function)
            if isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id in {"fitz", "pymupdf", "pymupdf4llm"}
        }
        self.assertEqual(users, set())

        tree = ast.parse((package / "pdf_probe.py").read_text(encoding="utf-8"))
        probe_importers = {
            function.name
            for function in ast.walk(tree)
            if isinstance(function, ast.FunctionDef)
            for node in ast.walk(function)
            if isinstance(node, ast.Import) and any(alias.name == "pymupdf" for alias in node.names)
        }
        self.assertEqual(probe_importers, {"_serve"})
        top_level = [node for node in tree.body if isinstance(node, (ast.Import, ast.ImportFrom))]
        self.assertFalse(any("pymupdf" in ast.dump(node) for node in top_level))


class PageScaledTimeoutCapTests(unittest.TestCase):
    """The page count is what the PDF declares, so the timeout scaled from it is bounded (S3)."""

    def test_a_huge_declared_page_count_is_capped(self):
        from zotero_pdf_text.converter import MAX_PAGE_SCALED_TIMEOUT_SECONDS, _effective_timeout

        for density in (0.0, 40.0):
            timeout = _effective_timeout({"page_count": "100000"}, 600, density)
            self.assertEqual(timeout, MAX_PAGE_SCALED_TIMEOUT_SECONDS)
        self.assertLessEqual(MAX_PAGE_SCALED_TIMEOUT_SECONDS, 7200)

    def test_an_explicit_larger_timeout_is_not_capped(self):
        # retry-timeout passes the candidate's longer budget as timeout_seconds.
        from zotero_pdf_text.converter import _effective_timeout

        self.assertEqual(_effective_timeout({"page_count": "100000"}, 14400, 0.0), 14400)

    def test_a_capped_paper_ends_as_a_timeout_candidate(self):
        from zotero_pdf_text.converter import MAX_PAGE_SCALED_TIMEOUT_SECONDS

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "mapping_report.csv"
            pdf = root / "paper.pdf"
            pdf.write_bytes(b"%PDF")
            _write_mapping_report(report, pdf, page_count="100000")
            config = ProjectConfig(root, root, root, root / "output")

            timeouts: list[int] = []

            def _record_timeout(args, **kwargs):
                timeouts.append(kwargs["timeout"])
                return _timeout_primary_then_write_fallback(args, **kwargs)

            with patch("zotero_pdf_text.converter.subprocess.run", side_effect=_record_timeout):
                run_dir = convert_sample(config, report, limit=1, timeout_seconds=600)

            with (run_dir / "timeout_candidates.csv").open("r", encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))
        self.assertEqual(timeouts, [MAX_PAGE_SCALED_TIMEOUT_SECONDS] * 2)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["attempted_timeout_seconds"], str(MAX_PAGE_SCALED_TIMEOUT_SECONDS))
        self.assertEqual(rows[0]["suggested_next_timeout_seconds"], str(MAX_PAGE_SCALED_TIMEOUT_SECONDS * 2))


class SourceStabilityTests(unittest.TestCase):
    """Provenance must describe the bytes that were actually extracted.

    Hashing only after extraction pairs PDF A's text with PDF B's hash whenever the file is
    replaced while the extractor runs. That is worse than recording no hash at all: an audit
    reads `source_changed` as clean and the drift becomes permanently invisible.
    """

    def _convert(self, side_effect):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(__import__("shutil").rmtree, root, True)
        report = root / "mapping_report.csv"
        pdf = root / "paper.pdf"
        pdf.write_bytes(b"%PDF original")
        _write_mapping_report(report, pdf)
        config = ProjectConfig(root, root, root, root / "output")
        with patch("zotero_pdf_text.converter.subprocess.run", side_effect=side_effect(pdf)):
            run_dir = convert_sample(config, report, limit=1)
        # manifest.jsonl, not manifest.csv: the CSV writer derives its columns from the
        # dataclass too, but the JSONL is what `rebuild-index` reads, so it is the artifact
        # whose provenance actually has to be right.
        lines = (run_dir / "manifest.jsonl").read_text(encoding="utf-8").splitlines()
        rows = [json.loads(line) for line in lines if line.strip()]
        self.assertEqual(len(rows), 1)
        return run_dir, rows[0], pdf

    def test_a_stable_source_is_hashed_and_recorded(self):
        def side_effect(pdf):
            return _write_raw_markdown

        _run_dir, row, pdf = self._convert(side_effect)
        self.assertEqual(row["status"], "converted")
        import hashlib

        self.assertEqual(row["source_sha256"], hashlib.sha256(pdf.read_bytes()).hexdigest())

    def test_a_source_replaced_mid_extraction_publishes_no_markdown(self):
        def side_effect(pdf):
            def run(args, **kwargs):
                # The extractor reads PDF A and writes its text; the file becomes PDF B before
                # it returns. Hashing only afterwards would attach B's hash to A's text.
                _write_raw_markdown(args, **kwargs)
                pdf.write_bytes(b"%PDF replaced")

            return run

        run_dir, row, _pdf = self._convert(side_effect)
        self.assertEqual(row["status"], "error")
        self.assertIn("changed while", row["error"])
        self.assertEqual(row["source_sha256"], "")
        self.assertEqual(row["output_path"], "")
        self.assertEqual(list((run_dir / "markdown").glob("*.md")), [])


def _write_raw_markdown_with_math(args, **kwargs):
    raw_output_path = Path(args[4])
    raw_output_path.write_text("# Extracted\n\nBody text", encoding="utf-8")
    raw_output_path.with_suffix(".math.json").write_text(
        '{"has_math": true, "font_signals": ["cmmi"], "unicode_math_char_count": 3, '
        '"unicode_math_density": 0.01, "pages_sampled": 2}',
        encoding="utf-8",
    )


def _fail_primary_then_write_fallback(args, **kwargs):
    tool = args[args.index("--tool") + 1]
    if tool == "pymupdf4llm.to_markdown":
        raise subprocess.CalledProcessError(returncode=1, cmd=args, stderr="primary failed")
    Path(args[4]).write_text("Fallback text", encoding="utf-8")


def _timeout_primary_then_write_fallback(args, **kwargs):
    tool = args[args.index("--tool") + 1]
    if tool == "pymupdf4llm.to_markdown":
        raise subprocess.TimeoutExpired(cmd=args, timeout=kwargs.get("timeout"))
    Path(args[4]).write_text("Fallback text", encoding="utf-8")


def _timeout_primary_and_fallback(args, **kwargs):
    raise subprocess.TimeoutExpired(cmd=args, timeout=kwargs.get("timeout"))


if __name__ == "__main__":
    unittest.main()


class CanonicalLibraryTests(unittest.TestCase):
    """convert_verified writes eligible rows straight to library/, keyed by attachment key."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(__import__("shutil").rmtree, self.root, True)
        self.pdf = self.root / "paper.pdf"
        self.pdf.write_bytes(b"%PDF")
        self.config = ProjectConfig(self.root, self.root, self.root, self.root / "output")
        self.library = self.config.output_root / "library"

    def _report(self, *rows: dict[str, str]) -> Path:
        report = self.root / "mapping_report.csv"
        base = {
            "classification": "mapped_verified",
            "source_path": str(self.pdf),
            "zotero_parent_key": "PARENT01",
            "title": "Title",
            "identity_status": "verified",
            "identity_rule": "doi_exact",
        }
        full = [{**base, "safe_folder_id": f"zotero_{row['zotero_attachment_key']}", **row} for row in rows]
        with report.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(full[0]))
            writer.writeheader()
            writer.writerows(full)
        return report

    def _manifest(self, run_dir: Path) -> list[dict[str, str]]:
        with (run_dir / "manifest.csv").open(encoding="utf-8-sig", newline="") as handle:
            return list(csv.DictReader(handle))

    def test_eligible_row_writes_markdown_and_images_to_the_library_only(self):
        def extract(args, **kwargs):
            image_dir = Path(args[args.index("--image-dir") + 1])
            image_dir.mkdir(parents=True)
            (image_dir / "fig.png").write_bytes(b"png")
            Path(args[4]).write_text(f"# Body\n\n![fig]({(image_dir / 'fig.png').as_posix()})", encoding="utf-8")

        with patch("zotero_pdf_text.converter.subprocess.run", side_effect=extract):
            run_dir = convert_verified(self.config, self._report({"zotero_attachment_key": "ATTKEY01"}), workers=1)

        markdown = self.library / "ATTKEY01" / "ATTKEY01.md"
        image = self.library / "ATTKEY01" / "images" / "fig.png"
        self.assertEqual(self._manifest(run_dir)[0]["output_path"], str(markdown))
        self.assertEqual(image.read_bytes(), b"png")
        self.assertIn("](images/fig.png)", markdown.read_text(encoding="utf-8"))
        self.assertEqual(list(run_dir.glob("markdown/*")), [])
        self.assertFalse((run_dir / "images").exists())
        self.assertIn(f"Markdown folder: `{markdown.parent}`", (run_dir / "summary.md").read_text(encoding="utf-8"))

    def test_ineligible_row_keeps_its_output_in_the_run_folder(self):
        report = self._report({"zotero_attachment_key": "ATTKEY01", "identity_status": "unverified"})
        with patch("zotero_pdf_text.converter.subprocess.run", side_effect=_write_raw_markdown):
            run_dir = convert_verified(self.config, report, workers=1)

        self.assertEqual(Path(self._manifest(run_dir)[0]["output_path"]).parent, run_dir / "markdown")
        self.assertFalse(self.library.exists())

    def test_rows_sharing_an_attachment_key_are_both_refused(self):
        report = self._report({"zotero_attachment_key": "ATTKEY01"}, {"zotero_attachment_key": "ATTKEY01"})
        with patch("zotero_pdf_text.converter.subprocess.run", side_effect=_write_raw_markdown) as run:
            run_dir = convert_verified(self.config, report, workers=1)

        run.assert_not_called()
        self.assertEqual([row["status"] for row in self._manifest(run_dir)], ["error", "error"])
        self.assertIn("same attachment key", self._manifest(run_dir)[0]["error"])
        self.assertFalse((self.library / "ATTKEY01" / "ATTKEY01.md").exists())

    def test_library_markdown_from_another_run_is_reextracted_not_reused(self):
        markdown = self.library / "ATTKEY01" / "ATTKEY01.md"
        markdown.parent.mkdir(parents=True)
        markdown.write_text("---\n---\n\nOld body", encoding="utf-8")

        with patch("zotero_pdf_text.converter.subprocess.run", side_effect=_write_raw_markdown):
            run_dir = convert_verified(self.config, self._report({"zotero_attachment_key": "ATTKEY01"}), workers=1)

        row = self._manifest(run_dir)[0]
        self.assertEqual(row["status"], "converted")
        self.assertEqual(row["source_sha256"], hashlib.sha256(b"%PDF").hexdigest())
        self.assertNotIn("Old body", markdown.read_text(encoding="utf-8"))

    def test_resumed_run_reuses_library_markdown_through_its_checkpoint(self):
        report = self._report({"zotero_attachment_key": "ATTKEY01"})
        run_dir = self.config.output_root / "conversion-runs" / "verified" / "run"
        with patch("zotero_pdf_text.converter.subprocess.run", side_effect=_write_raw_markdown):
            convert_verified(self.config, report, output_dir=run_dir, workers=1)
        with patch("zotero_pdf_text.converter.subprocess.run") as run:
            convert_verified(self.config, report, output_dir=run_dir, resume=True, workers=1)

        run.assert_not_called()
        row = self._manifest(run_dir)[0]
        self.assertEqual(row["status"], "converted")
        self.assertEqual(len(row["source_sha256"]), 64)
        self.assertIn('"output": "../../../library/ATTKEY01/ATTKEY01.md"', (run_dir / "conversion_checkpoint.jsonl").read_text(encoding="utf-8"))

    def test_samples_never_write_to_the_library(self):
        with patch("zotero_pdf_text.converter.subprocess.run", side_effect=_write_raw_markdown):
            convert_sample(self.config, self._report({"zotero_attachment_key": "ATTKEY01"}), limit=1)

        self.assertFalse(self.library.exists())

    def _publish(self, run_dir: Path) -> None:
        from zotero_pdf_text.artifacts import stage_and_publish, write_jsonl_from_conversion_manifest

        index_root = self.config.output_root / "index"
        stage_and_publish(index_root, write_jsonl_from_conversion_manifest(run_dir / "manifest.csv"), command="test")

    def test_a_later_run_reuses_library_markdown_the_index_already_holds(self):
        report = self._report({"zotero_attachment_key": "ATTKEY01"})
        with patch("zotero_pdf_text.converter.subprocess.run", side_effect=_write_raw_markdown):
            first = convert_verified(self.config, report, workers=1)
        self._publish(first)
        markdown = self.library / "ATTKEY01" / "ATTKEY01.md"
        indexed_bytes = markdown.read_bytes()

        with patch("zotero_pdf_text.converter.subprocess.run") as run:
            second = convert_verified(self.config, report, output_dir=first.parent / "second", workers=1)

        run.assert_not_called()
        row = self._manifest(second)[0]
        self.assertEqual((row["status"], row["source_sha256"]), ("converted", hashlib.sha256(b"%PDF").hexdigest()))
        self.assertEqual(markdown.read_bytes(), indexed_bytes)
        self.assertIn("Reused from checkpoint without re-extraction: 1", (second / "summary.md").read_text(encoding="utf-8"))

    def test_a_later_run_reextracts_when_the_source_pdf_changed_since_indexing(self):
        report = self._report({"zotero_attachment_key": "ATTKEY01"})
        with patch("zotero_pdf_text.converter.subprocess.run", side_effect=_write_raw_markdown):
            first = convert_verified(self.config, report, workers=1)
        self._publish(first)
        self.pdf.write_bytes(b"%PDF revised")

        with patch("zotero_pdf_text.converter.subprocess.run", side_effect=_write_raw_markdown) as run:
            second = convert_verified(self.config, report, output_dir=first.parent / "second", workers=1)

        run.assert_called()
        self.assertEqual(self._manifest(second)[0]["source_sha256"], hashlib.sha256(b"%PDF revised").hexdigest())

    def test_a_failed_row_leaves_no_images_in_the_library(self):
        def primary_writes_images_then_everything_times_out(args, **kwargs):
            if "--image-dir" in args:
                image_dir = Path(args[args.index("--image-dir") + 1])
                image_dir.mkdir(parents=True)
                (image_dir / "partial.png").write_bytes(b"png")
            raise subprocess.TimeoutExpired(cmd=args, timeout=kwargs.get("timeout"))

        with patch("zotero_pdf_text.converter.subprocess.run", side_effect=primary_writes_images_then_everything_times_out):
            run_dir = convert_verified(self.config, self._report({"zotero_attachment_key": "ATTKEY01"}), workers=1)

        self.assertEqual(self._manifest(run_dir)[0]["status"], "error")
        self.assertFalse((self.library / "ATTKEY01" / "images").exists())

    def test_fallback_text_leaves_no_partial_primary_images(self):
        def primary_writes_images_then_times_out(args, **kwargs):
            if "--image-dir" in args:
                image_dir = Path(args[args.index("--image-dir") + 1])
                image_dir.mkdir(parents=True)
                (image_dir / "partial.png").write_bytes(b"png")
                raise subprocess.TimeoutExpired(cmd=args, timeout=kwargs.get("timeout"))
            Path(args[4]).write_text("Fallback text", encoding="utf-8")

        with patch("zotero_pdf_text.converter.subprocess.run", side_effect=primary_writes_images_then_times_out):
            run_dir = convert_verified(self.config, self._report({"zotero_attachment_key": "ATTKEY01"}), workers=1)

        self.assertEqual(self._manifest(run_dir)[0]["extraction_tool"], "pymupdf.get_text")
        self.assertFalse((self.library / "ATTKEY01" / "images").exists())

    def test_forced_reconversion_swaps_library_images_and_leaves_no_staging(self):
        images = self.library / "ATTKEY01" / "images"
        images.mkdir(parents=True)
        (images / "old.png").write_bytes(b"old")
        markdown = self.library / "ATTKEY01" / "ATTKEY01.md"
        markdown.parent.mkdir(parents=True, exist_ok=True)
        markdown.write_text("---\n---\n\nOld body", encoding="utf-8")

        def extract(args, **kwargs):
            image_dir = Path(args[args.index("--image-dir") + 1])
            image_dir.mkdir(parents=True)
            (image_dir / "new.png").write_bytes(b"new")
            Path(args[4]).write_text(f"![fig]({(image_dir / 'new.png').as_posix()})", encoding="utf-8")

        with patch("zotero_pdf_text.converter.subprocess.run", side_effect=extract):
            convert_verified(self.config, self._report({"zotero_attachment_key": "ATTKEY01"}), force=True, workers=1)

        self.assertEqual(sorted(path.name for path in images.iterdir()), ["new.png"])
        self.assertEqual([path.name for path in self.library.iterdir()], ["ATTKEY01"])
        self.assertIn("](images/new.png)", markdown.read_text(encoding="utf-8"))

    def test_failed_image_restore_keeps_the_previous_images(self):
        from zotero_pdf_text._atomic import replace_with_retry as real_replace

        images = self.library / "ATTKEY01" / "images"
        images.mkdir(parents=True)
        (images / "old.png").write_bytes(b"old")
        markdown = self.library / "ATTKEY01" / "ATTKEY01.md"
        markdown.parent.mkdir(parents=True, exist_ok=True)
        markdown.write_text("Old body", encoding="utf-8")
        calls = []

        def replace(src, dst, **kwargs):
            calls.append(dst)
            # Moving the old images aside succeeds; publishing the Markdown and moving the
            # images back both fail, as when a sync client holds the files.
            if len(calls) == 1:
                return real_replace(src, dst, **kwargs)
            raise PermissionError("held by sync client")

        with (
            patch("zotero_pdf_text.converter.subprocess.run", side_effect=_write_raw_markdown),
            patch("zotero_pdf_text.converter.replace_with_retry", side_effect=replace),
        ):
            run_dir = convert_verified(self.config, self._report({"zotero_attachment_key": "ATTKEY01"}), force=True, workers=1)

        row = self._manifest(run_dir)[0]
        self.assertEqual(row["status"], "error")
        self.assertIn("previous images could not be restored", row["error"])
        self.assertEqual(markdown.read_text(encoding="utf-8"), "Old body")
        kept = list(self.library.glob(".conversion-*/previous-images/old.png"))
        self.assertEqual([path.read_bytes() for path in kept], [b"old"])

    def test_native_crash_retry_publishes_primary_text_to_the_library(self):
        calls = []

        def extract(args, **kwargs):
            calls.append(args[args.index("--tool") + 1])
            if len(calls) == 1:
                raise subprocess.CalledProcessError(0xC000070A, args, stderr="")
            Path(args[4]).write_text("Fallback" if len(calls) == 2 else "Primary", encoding="utf-8")

        with patch("zotero_pdf_text.converter.subprocess.run", side_effect=extract):
            run_dir = convert_verified(self.config, self._report({"zotero_attachment_key": "ATTKEY01"}), workers=2)

        row = self._manifest(run_dir)[0]
        self.assertEqual((row["status"], row["extraction_tool"]), ("converted", "pymupdf4llm.to_markdown"))
        self.assertIn("Primary", (self.library / "ATTKEY01" / "ATTKEY01.md").read_text(encoding="utf-8"))
        self.assertEqual([path.name for path in self.library.iterdir()], ["ATTKEY01"])
        self.assertFalse((self.library / "ATTKEY01" / "images").exists())

    def test_several_workers_write_each_paper_to_its_own_library_file(self):
        keys = [f"ATTKEY0{n}" for n in range(1, 6)]
        report = self._report(*({"zotero_attachment_key": key} for key in keys))
        with patch("zotero_pdf_text.converter.subprocess.run", side_effect=_write_raw_markdown):
            run_dir = convert_verified(self.config, report, workers=3)

        self.assertEqual({row["status"] for row in self._manifest(run_dir)}, {"converted"})
        self.assertEqual(sorted(path.stem for path in self.library.glob("*/*.md")), keys)
        for key in keys:
            text = (self.library / key / f"{key}.md").read_text(encoding="utf-8")
            self.assertIn(f'zotero_attachment_key: "{key}"', text)


    def test_a_second_run_into_the_same_folder_needs_resume(self):
        run_dir = self.config.output_root / "conversion-runs" / "verified" / "run"
        with patch("zotero_pdf_text.converter.subprocess.run", side_effect=_write_raw_markdown):
            convert_verified(self.config, self._report({"zotero_attachment_key": "ATTKEY01"}), output_dir=run_dir, workers=1)
            with self.assertRaises(FileExistsError):
                convert_verified(self.config, self._report({"zotero_attachment_key": "ATTKEY02"}), output_dir=run_dir, workers=1)

        self.assertEqual([row["zotero_attachment_key"] for row in self._manifest(run_dir)], ["ATTKEY01"])

    def test_an_empty_output_folder_is_not_an_existing_run(self):
        run_dir = self.config.output_root / "conversion-runs" / "verified" / "run"
        run_dir.mkdir(parents=True)
        with patch("zotero_pdf_text.converter.subprocess.run", side_effect=_write_raw_markdown):
            convert_verified(self.config, self._report({"zotero_attachment_key": "ATTKEY01"}), output_dir=run_dir, workers=1)

        self.assertEqual(self._manifest(run_dir)[0]["status"], "converted")

    def test_a_key_shared_by_an_eligible_and_an_ineligible_row_refuses_both(self):
        report = self._report(
            {"zotero_attachment_key": "ATTKEY01"},
            {"zotero_attachment_key": "ATTKEY01", "identity_status": "unknown"},
        )
        with patch("zotero_pdf_text.converter.subprocess.run", side_effect=_write_raw_markdown) as run:
            run_dir = convert_verified(self.config, report, workers=1)

        run.assert_not_called()
        self.assertEqual([row["status"] for row in self._manifest(run_dir)], ["error", "error"])
        self.assertFalse(self.library.exists())

    def _library_paper_with_old_images(self) -> tuple[Path, Path]:
        images = self.library / "ATTKEY01" / "images"
        images.mkdir(parents=True)
        (images / "old.png").write_bytes(b"old")
        markdown = self.library / "ATTKEY01" / "ATTKEY01.md"
        markdown.parent.mkdir(parents=True, exist_ok=True)
        markdown.write_text("Old body", encoding="utf-8")
        return markdown, images

    def test_an_interrupt_between_the_swaps_puts_the_previous_images_back(self):
        from zotero_pdf_text._atomic import replace_with_retry as real_replace

        markdown, images = self._library_paper_with_old_images()
        calls = []

        def replace(src, dst, **kwargs):
            calls.append(dst)
            if len(calls) == 2:  # after the old images were moved aside, before the Markdown
                raise KeyboardInterrupt
            return real_replace(src, dst, **kwargs)

        with (
            patch("zotero_pdf_text.converter.subprocess.run", side_effect=_write_raw_markdown),
            patch("zotero_pdf_text.converter.replace_with_retry", side_effect=replace),
            self.assertRaises(KeyboardInterrupt),
        ):
            convert_verified(self.config, self._report({"zotero_attachment_key": "ATTKEY01"}), force=True, workers=1)

        self.assertEqual(markdown.read_text(encoding="utf-8"), "Old body")
        self.assertEqual([path.name for path in images.iterdir()], ["old.png"])
        self.assertEqual([path.name for path in self.library.iterdir()], ["ATTKEY01"])

    def _staging(
        self, *, staged_markdown: bool, backup: bool = False, marker: bool = False, target: str | None = "ATTKEY01/images"
    ) -> Path:
        staging = self.library / ".conversion-crashed"
        staging.mkdir(parents=True)
        if target is not None:
            (staging / "images-target").write_text(target, encoding="utf-8")
        if staged_markdown:
            (staging / "ATTKEY01.md").write_text("New body", encoding="utf-8")
        if backup:
            (staging / "previous-images").mkdir()
            (staging / "previous-images" / "old.png").write_bytes(b"old")
        if marker:
            (staging / "no-previous-images").touch()
        return staging

    def _convert_another_paper(self) -> None:
        with patch("zotero_pdf_text.converter.subprocess.run", side_effect=_write_raw_markdown):
            convert_verified(self.config, self._report({"zotero_attachment_key": "ATTKEY02"}), workers=1)

    def test_recovery_never_guesses_a_target_under_the_library(self):
        for target in (None, "", "ATTKEY01", "../outside/images"):
            with self.subTest(target=target):
                paper = self.library / "ATTKEY01"
                (paper / "images").mkdir(parents=True)
                (paper / "ATTKEY01.md").write_text("Old body", encoding="utf-8")
                staging = self._staging(staged_markdown=True, marker=True, target=target)

                self._convert_another_paper()

                self.assertEqual((paper / "ATTKEY01.md").read_text(encoding="utf-8"), "Old body")
                self.assertTrue((paper / "images").is_dir())
                self.assertTrue(staging.exists())
                shutil.rmtree(self.library)

    def test_a_hard_exit_before_publishing_is_undone_by_the_next_run(self):
        images = self.library / "ATTKEY01" / "images"
        staging = self._staging(staged_markdown=True, backup=True)
        images.mkdir(parents=True)
        (images / "new.png").write_bytes(b"new")

        self._convert_another_paper()

        self.assertEqual([path.name for path in images.iterdir()], ["old.png"])
        self.assertFalse(staging.exists())

    def test_a_hard_exit_for_a_paper_without_previous_images_removes_the_new_ones(self):
        images = self.library / "ATTKEY01" / "images"
        staging = self._staging(staged_markdown=True, marker=True)
        images.mkdir(parents=True)
        (images / "new.png").write_bytes(b"new")

        self._convert_another_paper()

        self.assertFalse(images.exists())
        self.assertFalse(staging.exists())

    def test_a_hard_exit_before_moving_anything_keeps_the_original_images(self):
        images = self.library / "ATTKEY01" / "images"
        staging = self._staging(staged_markdown=True)
        images.mkdir(parents=True)
        (images / "old.png").write_bytes(b"old")

        self._convert_another_paper()

        self.assertEqual([path.name for path in images.iterdir()], ["old.png"])
        self.assertFalse(staging.exists())

    def test_a_hard_exit_after_publishing_only_drops_the_obsolete_backup(self):
        images = self.library / "ATTKEY01" / "images"
        staging = self._staging(staged_markdown=False, backup=True)
        images.mkdir(parents=True)
        (images / "new.png").write_bytes(b"new")

        self._convert_another_paper()

        self.assertEqual([path.name for path in images.iterdir()], ["new.png"])
        self.assertFalse(staging.exists())


class FrontMatterEscapingTests(unittest.TestCase):
    """A Zotero field with a line break must stay inside its front-matter line."""

    SOURCE = "/data/papers/paper.pdf"

    def _markdown(self, title: str) -> str:
        from zotero_pdf_text.converter import _with_front_matter

        row = {"zotero_parent_key": "PPPPPPPP", "zotero_attachment_key": "AAAAAAAA", "title": title,
               "source_path": self.SOURCE}
        return _with_front_matter(row, "Actual body text.", "pymupdf4llm.to_markdown")

    def assert_contained(self, title: str) -> None:
        from zotero_pdf_text.converter import _existing_extraction_tool, _existing_has_math, _existing_markdown_body
        from zotero_pdf_text.identity import front_matter_fields, strip_front_matter

        markdown = self._markdown(title)
        self.assertEqual(strip_front_matter(markdown), "Actual body text.")
        fields = front_matter_fields(markdown)
        self.assertEqual(fields["title"], title)
        self.assertEqual(fields["zotero_attachment_key"], "AAAAAAAA")
        self.assertEqual(fields["source_path"], self.SOURCE)
        self.assertEqual(set(fields), {
            "zotero_parent_key", "zotero_attachment_key", "title", "creators", "year", "doi", "citation_key",
            "source_path", "extraction_tool", "has_math",
        })
        # The resume path reads the file back with splitlines(), which also breaks at \r, \x85,
        #   and the other Unicode line separators.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "paper.md"
            path.write_text(markdown, encoding="utf-8", newline="\n")
            self.assertEqual(_existing_extraction_tool(path), "pymupdf4llm.to_markdown")
            self.assertFalse(_existing_has_math(path))
            self.assertEqual(_existing_markdown_body(path), "Actual body text.")

    def test_a_title_cannot_end_the_front_matter_early(self):
        markdown = self._markdown("Real title\n---\nInjected text")
        self.assertNotIn(self.SOURCE, markdown.split("\n---\n", 1)[1])
        self.assert_contained("Real title\n---\nInjected text")

    def test_a_title_cannot_add_a_field(self):
        self.assert_contained('T"\nzotero_attachment_key: "XXXXXXXX')
        self.assert_contained('T\nimage_ocr_tool: "x"')

    def test_source_spells_line_separators_as_escapes(self):
        import zotero_pdf_text.converter as converter

        source = Path(converter.__file__).read_text(encoding="utf-8")
        self.assertNotIn("\u2028", source)
        self.assertNotIn("\u2029", source)
        for char in ("\u2028", "\u2029"):
            self.assertIn(char, converter._YAML_NAMED_ESCAPES)
            self.assertTrue(converter._YAML_ESCAPED_CHARS_RE.search(f"a{char}b"))

    def test_other_line_breaks_are_escaped_too(self):
        self.assert_contained('T\r---\rextraction_tool: "x"\rhas_math: true')
        self.assert_contained('T extraction_tool: "x"\x85has_math: true\x0bmore\x0c\x1c\x1d\x1e')

    def test_values_round_trip(self):
        self.assert_contained('Back\\slash "quoted" tab\there \x00\x07\x1b\x7f\x9f   \\n ü')


class CheckpointPathTests(unittest.TestCase):
    def test_an_output_on_another_drive_is_recorded_by_its_absolute_path(self):
        from zotero_pdf_text.checkpoint import ConversionCheckpoint

        with tempfile.TemporaryDirectory() as tmp:
            checkpoint = ConversionCheckpoint(Path(tmp))
            output = Path(tmp) / "elsewhere.md"
            with patch("zotero_pdf_text.checkpoint.os.path.relpath", side_effect=ValueError("different drive")):
                self.assertEqual(checkpoint.relative(output), output.resolve().as_posix())
