"""Corpus preparation runs on the host and never needs a live Zotero instance."""

import hashlib
import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "fetch_public_pdf_corpus", Path(__file__).resolve().parents[1] / "tools" / "fetch_public_pdf_corpus.py",
)
assert spec is not None and spec.loader is not None
corpus = importlib.util.module_from_spec(spec)
spec.loader.exec_module(corpus)


def test_cached_pdf_is_verified_without_network(tmp_path, monkeypatch):
    data = b"%PDF-corpus-fixture"
    target = tmp_path / "fixture.pdf"
    target.write_bytes(data)
    source = {"id": "fixture", "sha256": hashlib.sha256(data).hexdigest()}
    monkeypatch.setattr(corpus.urllib.request, "urlopen", lambda *a, **k: pytest.fail("Unexpected download"))
    assert corpus.fetch(source, tmp_path) == target
    target.write_bytes(b"changed")
    with pytest.raises(ValueError, match="Checksum mismatch"):
        corpus.fetch(source, tmp_path)


def test_changed_download_is_not_saved(tmp_path, monkeypatch):
    import io

    monkeypatch.setattr(corpus.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(b"%PDF-changed upstream"))
    with pytest.raises(ValueError, match="Checksum mismatch"):
        corpus.fetch({"id": "fixture", "url": "https://example.org/fixture.pdf", "sha256": "0" * 64}, tmp_path)
    assert not (tmp_path / "fixture.pdf").exists()


def test_blocked_download_points_to_manual_save(tmp_path, monkeypatch):
    import io

    monkeypatch.setattr(corpus.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(b"<!DOCTYPE html>challenge"))
    with pytest.raises(ValueError, match="returned no PDF; save it manually"):
        corpus.fetch({"id": "fixture", "url": "https://example.org/fixture.pdf", "sha256": "0" * 64}, tmp_path)
    assert not (tmp_path / "fixture.pdf").exists()



def test_successful_download_writes_cache_and_reuses_verified_bytes(tmp_path, monkeypatch):
    import io
    data = b"%PDF-public-download-fixture"
    source = {"id": "fixture", "url": "https://example.org/fixture.pdf", "sha256": hashlib.sha256(data).hexdigest()}
    calls = []
    def download(request, timeout):
        calls.append(request.full_url)
        return io.BytesIO(data)
    monkeypatch.setattr(corpus.urllib.request, "urlopen", download)
    cache = tmp_path / "new-cache"
    target = corpus.fetch(source, cache)
    assert target.read_bytes() == data
    assert corpus.fetch(source, cache) == target
    assert calls == [source["url"]]


def test_every_current_manifest_entry_is_well_formed():
    sources = corpus.load_sources()
    assert len(sources) == len({source["id"] for source in sources}) > 0


@pytest.mark.parametrize("bad_id", ["../escaped", "..", ".hidden", "a/b", "a\\b", "a..b", "", "C:x", None])
def test_ids_that_could_leave_the_cache_are_rejected(tmp_path, monkeypatch, bad_id):
    monkeypatch.setattr(corpus.urllib.request, "urlopen", lambda *a, **k: pytest.fail("Unexpected download"))
    source = {"id": bad_id, "url": "https://example.org/x.pdf", "sha256": "0" * 64}
    with pytest.raises(ValueError, match="id"):
        corpus.fetch(source, tmp_path / "cache")
    assert not any(tmp_path.rglob("*.pdf"))


@pytest.mark.parametrize(
    "bad_url", ["file:///etc/hosts", "http://example.org/x.pdf", "ftp://example.org/x.pdf", "https:///x.pdf", None]
)
def test_only_https_urls_are_downloaded(tmp_path, monkeypatch, bad_url):
    monkeypatch.setattr(corpus.urllib.request, "urlopen", lambda *a, **k: pytest.fail("Unexpected download"))
    with pytest.raises(ValueError, match="https"):
        corpus.fetch({"id": "fixture", "url": bad_url, "sha256": "0" * 64}, tmp_path)


def test_loader_names_every_malformed_entry(tmp_path):
    import json

    manifest = tmp_path / "sources.json"
    good = {"id": "fine", "url": "https://example.org/a.pdf", "sha256": "a" * 64}
    manifest.write_text(json.dumps({"sources": [
        good,
        {"id": "../escaped", "url": "https://example.org/b.pdf", "sha256": "b" * 64},
        {"id": "local", "url": "file:///tmp/c.pdf", "sha256": "c" * 64},
        {"id": "short-hash", "url": "https://example.org/d.pdf", "sha256": "abc"},
        {"id": "local", "url": "https://example.org/e.pdf", "sha256": "e" * 64},
    ]}), encoding="utf-8")
    with pytest.raises(ValueError) as caught:
        corpus.load_sources(manifest)
    message = str(caught.value)
    assert "'../escaped'" in message and "'local'" in message and "'short-hash'" in message
    assert "duplicate" in message
    assert "'fine'" not in message


def test_download_is_capped(tmp_path, monkeypatch):
    import io

    monkeypatch.setattr(corpus, "MAX_DOWNLOAD_BYTES", 16)
    monkeypatch.setattr(corpus.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(b"%PDF-" + b"x" * 64))
    with pytest.raises(ValueError, match="larger than"):
        corpus.fetch({"id": "fixture", "url": "https://example.org/x.pdf", "sha256": "0" * 64}, tmp_path)
    assert not (tmp_path / "fixture.pdf").exists()
