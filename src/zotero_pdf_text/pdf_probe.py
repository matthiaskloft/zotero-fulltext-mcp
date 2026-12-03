"""Small PDF probes (early-page text, drawing density) run in a worker process with a timeout.

A PDF that makes MuPDF hang or crash must not take the calling process with it, as the
extractor subprocess already guarantees for conversion. Starting a process per PDF costs far
more than the probe itself, so one worker serves every probe of this process and is replaced
after a timeout or crash. Requests and replies are JSON lines on the worker's stdin and stdout.
"""

from __future__ import annotations

import atexit
import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

# A probe reads a few pages (early text) or samples up to 40 pages' drawings; both take well
# under a second on ordinary papers. Past this the PDF is treated as unreadable.
PROBE_TIMEOUT_SECONDS = 60
# Starting the worker imports PyMuPDF, which can take several seconds on a cold disk or under
# an antivirus scan. It is not counted against the first PDF's probe timeout.
WORKER_START_TIMEOUT_SECONDS = 120
_READY = "ready"


class PdfProbeError(RuntimeError):
    """The probe could not read the PDF: MuPDF raised, the worker crashed or it timed out."""


class PdfProbeTimeoutError(PdfProbeError):
    pass


class PdfProbeUnavailableError(RuntimeError):
    """The worker process could not start, so no PDF can be probed. Not a per-PDF failure:
    callers let it end the run instead of marking every PDF unreadable."""


def extract_early_text(path: Path, *, pages: int, max_page_chars: int) -> tuple[str, int]:
    """Text of the first `pages` pages (each cut to `max_page_chars`) and the page count."""
    reply = _WORKER.request(
        {"op": "early_text", "path": str(path), "pages": pages, "max_page_chars": max_page_chars},
        PROBE_TIMEOUT_SECONDS,
    )
    return str(reply["text"]), int(reply["page_count"])


def sample_drawing_density(path: Path, *, sample_pages: int) -> float:
    """Average vector-drawing count per page over the first `sample_pages` pages."""
    reply = _WORKER.request({"op": "drawing_density", "path": str(path), "sample_pages": sample_pages}, PROBE_TIMEOUT_SECONDS)
    return float(reply["density"])


class _ProbeWorker:
    """One worker process, started on first use. Requests are serialised: PyMuPDF is not
    thread-safe, and `convert --workers N` probes from a thread pool (#242)."""

    def __init__(self, argv: list[str] | None = None) -> None:
        self._argv = argv or [sys.executable, "-m", "zotero_pdf_text.pdf_probe"]
        self._lock = threading.Lock()
        self._process: subprocess.Popen[bytes] | None = None
        self._replies: queue.Queue[bytes | None] = queue.Queue()

    def request(self, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
        with self._lock:
            process = self._started()
            assert process.stdin is not None
            try:
                process.stdin.write(json.dumps(payload).encode("ascii") + b"\n")
                process.stdin.flush()
                reply = self._next_reply(timeout)
            except OSError as exc:
                self._stop()
                raise PdfProbeError(f"PDF probe worker is not running: {exc}") from exc
            except BaseException:
                # Interrupted with a request outstanding (KeyboardInterrupt, say): its reply must
                # not reach the next caller, so the worker goes too.
                self._stop()
                raise
        if "error" in reply:
            raise PdfProbeError(str(reply["error"]))
        return reply

    def _started(self) -> subprocess.Popen[bytes]:
        if self._process is not None and self._process.poll() is None:
            return self._process
        self._stop()
        process = subprocess.Popen(
            self._argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            # Not a pipe: nobody would drain it, and MuPDF's warnings could fill it and block.
            stderr=subprocess.DEVNULL,
        )
        # A queue per process, so a reply a killed worker left behind is never read as the next one.
        replies: queue.Queue[bytes | None] = queue.Queue()
        threading.Thread(target=_pump, args=(process, replies), daemon=True).start()
        self._process, self._replies = process, replies
        try:
            self._wait_ready()
        except BaseException:
            self._stop()
            raise
        return process

    def _wait_ready(self) -> None:
        # Lines before the handshake (a site hook printing at interpreter start-up) are skipped.
        deadline = time.monotonic() + WORKER_START_TIMEOUT_SECONDS
        while True:
            try:
                line = self._replies.get(timeout=max(0.0, deadline - time.monotonic()))
            except queue.Empty:
                raise PdfProbeUnavailableError(
                    f"PDF probe worker did not start within {WORKER_START_TIMEOUT_SECONDS} seconds"
                ) from None
            if line is None:
                raise PdfProbeUnavailableError(
                    f"PDF probe worker exited during start-up ({' '.join(self._argv)})"
                )
            try:
                if json.loads(line) == {"status": _READY}:
                    return
            except ValueError:
                pass

    def _next_reply(self, timeout: float) -> dict[str, Any]:
        try:
            line = self._replies.get(timeout=timeout)
        except queue.Empty:
            self._stop()
            raise PdfProbeTimeoutError(f"PDF probe exceeded {timeout:g} seconds") from None
        if line is None:
            self._stop()
            raise PdfProbeError("PDF probe worker exited unexpectedly")
        try:
            reply = json.loads(line)
        except ValueError:
            self._stop()
            raise PdfProbeError("PDF probe worker sent an unreadable reply") from None
        if not isinstance(reply, dict):
            self._stop()
            raise PdfProbeError("PDF probe worker sent an unreadable reply")
        return reply

    def _stop(self) -> None:
        process, self._process = self._process, None
        if process is None:
            return
        if process.stdin is not None:
            try:
                process.stdin.close()
            except OSError:
                pass
        if process.poll() is None:
            process.kill()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass

    def close(self) -> None:
        with self._lock:
            self._stop()


def _pump(process: subprocess.Popen[bytes], replies: queue.Queue[bytes | None]) -> None:
    assert process.stdout is not None
    for line in process.stdout:
        replies.put(line)
    replies.put(None)


_WORKER = _ProbeWorker()
atexit.register(_WORKER.close)


# --- worker side: runs as `python -m zotero_pdf_text.pdf_probe` ---------------------------------


def _serve() -> int:
    # Replies go to a private copy of stdout; fd 1 itself is pointed at the null device, so
    # anything MuPDF or a library prints cannot be mistaken for a reply.
    replies = os.fdopen(os.dup(1), "wb")
    devnull = os.open(os.devnull, os.O_WRONLY)
    os.dup2(devnull, 1)
    sys.stdout = sys.stderr

    def send(message: dict[str, Any]) -> None:
        replies.write(json.dumps(message).encode("ascii") + b"\n")
        replies.flush()

    import pymupdf as fitz

    send({"status": _READY})
    for line in sys.stdin.buffer:
        try:
            request = json.loads(line)
            if request["op"] == "early_text":
                send(_early_text(fitz, request))
            elif request["op"] == "drawing_density":
                send(_drawing_density(fitz, request))
            else:
                send({"error": f"unknown probe {request['op']!r}"})
        except Exception as exc:  # one unreadable PDF must not end the worker
            send({"error": f"{type(exc).__name__}: {exc}"})
    return 0


def _early_text(fitz: Any, request: dict[str, Any]) -> dict[str, Any]:
    chunks: list[str] = []
    with fitz.open(request["path"]) as doc:
        page_count = int(doc.page_count)
        for index in range(min(int(request["pages"]), page_count)):
            text = doc.load_page(index).get_text("text") or ""
            chunks.append(text[: int(request["max_page_chars"])])
    return {"text": "\n".join(chunks), "page_count": page_count}


def _drawing_density(fitz: Any, request: dict[str, Any]) -> dict[str, Any]:
    with fitz.open(request["path"]) as document:
        sample_size = min(len(document), int(request["sample_pages"]))
        if sample_size == 0:
            return {"density": 0.0}
        total_drawings = sum(len(document[i].get_drawings()) for i in range(sample_size))
    return {"density": total_drawings / sample_size}


if __name__ == "__main__":
    raise SystemExit(_serve())
