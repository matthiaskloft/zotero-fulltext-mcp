"""The preprint benchmark builder only parses PDFs whose SHA-256 the manifest pins. No network."""

from __future__ import annotations

import hashlib
import io
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import build_preprint_benchmark as builder  # noqa: E402

PDF = b"%PDF-1.7 preprint fixture"
PINNED = hashlib.sha256(PDF).hexdigest()


def _no_network(monkeypatch):
    monkeypatch.setattr(builder.urllib.request, "urlopen", lambda *a, **k: pytest.fail("Unexpected download"))


def _serve(monkeypatch, body: bytes) -> list[str]:
    calls: list[str] = []

    def urlopen(request, timeout):
        calls.append(request.full_url)
        return io.BytesIO(body)

    monkeypatch.setattr(builder.urllib.request, "urlopen", urlopen)
    return calls


def test_every_paper_in_the_manifest_is_well_formed():
    papers = builder.load_papers()
    assert papers
    for key, meta in papers.items():
        assert "sha256" in meta, f"{key}: sources.json must carry a sha256 entry (null until pinned)"
        pin = meta["sha256"]
        assert pin is None or re.fullmatch(r"[0-9a-f]{64}", pin), f"{key}: sha256 must be 64 lowercase hex"
        assert meta.get("osf_id") is None or builder.OSF_ID.fullmatch(meta["osf_id"]), f"{key}: bad osf_id"


def test_cache_hit_is_verified_against_the_pin(tmp_path, monkeypatch):
    _no_network(monkeypatch)
    (tmp_path / "paper.pdf").write_bytes(PDF)
    assert builder.fetch("paper", {"osf_id": "abcde", "sha256": PINNED}, tmp_path) == tmp_path / "paper.pdf"


def test_non_empty_cache_with_other_bytes_is_refused(tmp_path, monkeypatch):
    _no_network(monkeypatch)
    (tmp_path / "paper.pdf").write_bytes(b"%PDF-1.7 something else entirely")
    with pytest.raises(SystemExit, match="does not match"):
        builder.fetch("paper", {"osf_id": "abcde", "sha256": PINNED}, tmp_path)


def test_unpinned_paper_is_refused_without_downloading(tmp_path, monkeypatch):
    _no_network(monkeypatch)
    with pytest.raises(SystemExit, match="no sha256"):
        builder.fetch("paper", {"osf_id": "abcde", "sha256": None}, tmp_path)
    (tmp_path / "paper.pdf").write_bytes(PDF)
    with pytest.raises(SystemExit, match=PINNED):  # a manually placed copy: its digest, to review and pin
        builder.fetch("paper", {"osf_id": "abcde"}, tmp_path)


def test_download_is_verified_before_it_is_cached(tmp_path, monkeypatch):
    calls = _serve(monkeypatch, PDF)
    cache = tmp_path / "cache"
    assert builder.fetch("paper", {"osf_id": "abcde", "sha256": PINNED}, cache).read_bytes() == PDF
    assert calls == ["https://osf.io/abcde/download"]

    _serve(monkeypatch, b"%PDF-1.7 a newer upstream version")
    other = tmp_path / "other"
    with pytest.raises(SystemExit, match="does not match"):
        builder.fetch("paper", {"osf_id": "abcde", "sha256": PINNED}, other)
    assert not (other / "paper.pdf").exists()


def test_download_is_capped(tmp_path, monkeypatch):
    monkeypatch.setattr(builder, "MAX_PDF_BYTES", 16)
    _serve(monkeypatch, PDF + b"x" * 64)
    with pytest.raises(SystemExit, match="larger than"):
        builder.fetch("paper", {"osf_id": "abcde", "sha256": PINNED}, tmp_path)
    assert not (tmp_path / "paper.pdf").exists()


@pytest.mark.parametrize("osf_id", ["../x", "abc/de", "abcde?x=1"])
def test_malformed_osf_id_is_refused(tmp_path, monkeypatch, osf_id):
    _no_network(monkeypatch)
    with pytest.raises(SystemExit, match="osf_id"):
        builder.fetch("paper", {"osf_id": osf_id, "sha256": PINNED}, tmp_path)
