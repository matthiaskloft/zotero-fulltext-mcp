"""Z5 spike (#135): what Zotero's local API can and cannot do for this project's writes.

Runs only in the isolated container, against its throwaway profile. Every observation is also
written to /work/local_api_findings.json so the write-up in docs/zotero-local-api-spike.md can
quote measured behaviour rather than documentation.

The test key is provisioned by writing Zotero's own key file before the first keyed request,
standing in for the user clicking "Always Allow" in the dialog that POST /api/local/authorize
opens. A real client must go through that endpoint; this shortcut exists only because the
container has no one to click.
"""

from __future__ import annotations

import http.client
import json
import os
import secrets
import string
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pymupdf
import pytest

from test_live_zotero import live as live  # noqa: F401 -- imported pytest fixture
from zotero_pdf_text.bibtex import execute_javascript
from zotero_pdf_text.config import load_config
from zotero_pdf_text.zotero_db import check_pdf_attachment

pytestmark = [
    pytest.mark.live_zotero_container,
    pytest.mark.skipif(os.environ.get("ZOTERO_LIVE_CONTAINER") != "1", reason="run in the isolated Zotero container"),
]

HOST, PORT = "127.0.0.1", 23119
PROFILE = Path("/work/profile")
FINDINGS_PATH = Path("/work/local_api_findings.json")
FINDINGS: dict[str, Any] = {}
DOI = "10.1000/container.localapi.spike"


def _record(name: str, value: Any) -> None:
    FINDINGS[name] = value
    FINDINGS_PATH.write_text(json.dumps(FINDINGS, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _api(
    method: str, path: str, body: Any = None, headers: dict[str, str] | None = None
) -> tuple[int, dict[str, str], str]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(f"http://{HOST}:{PORT}{path}", data=data, method=method)
    if data is not None:
        request.add_header("Content-Type", "application/json")
    for key, value in (headers or {}).items():
        request.add_header(key, value)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, dict(response.headers), response.read().decode("utf-8")
    except urllib.error.HTTPError as error:
        return error.code, dict(error.headers), error.read().decode("utf-8", "replace")


def _js(script: str) -> Any:
    result = execute_javascript(script, timeout=30)
    assert result.ok, result.error
    return result.result


def _set_local_api(enabled: bool) -> None:
    _js(f"Zotero.Prefs.set('httpServer.localAPI.enabled', {json.dumps(enabled)}); return true;")


def _major(version: str) -> int:
    return int(version.split(".", 1)[0])


@pytest.fixture(scope="module")
def api(live: dict) -> dict[str, Any]:
    """Enable the local API for this module, provision a key, and restore the pref afterwards."""
    FINDINGS.clear()
    was_enabled = _js("return Zotero.Prefs.get('httpServer.localAPI.enabled');")
    # Not the default when the volume is reused: an earlier run may have left the pref set.
    _record("local_api_enabled_before_this_run", was_enabled)
    key = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(32))
    # Overwrites any key file a previous run left in the persistent volume. Zotero loads the file
    # lazily on the first keyed request, so writing it now, before any such request in this
    # Zotero process, is enough.
    (PROFILE / "localAPIKeys.json").write_text(
        json.dumps({"keys": [{
            "key": key, "appName": "zotero-fulltext-mcp live test", "remember": True,
            "createdAt": datetime.now(timezone.utc).isoformat(),
        }]}),
        encoding="utf-8",
    )
    _set_local_api(True)
    status, headers, _ = _api("GET", "/api/")
    version = headers.get("X-Zotero-Version", "")
    _record("zotero_version_header", version)
    yield {
        "key": key,
        "version": version,
        "major": _major(version) if version else 0,
        "server_id": headers.get("Zotero-Server-ID"),
        "root_status": status,
    }
    _set_local_api(bool(was_enabled))


def _write_headers(api: dict[str, Any], **extra: str) -> dict[str, str]:
    headers = {"Zotero-API-Key": api["key"]}
    if api["server_id"]:
        headers["Zotero-Server-ID"] = api["server_id"]
    headers.update(extra)
    return headers


def test_disabled_local_api_is_refused_with_a_clear_status(api: dict) -> None:
    _set_local_api(False)
    try:
        status, headers, body = _api("GET", "/api/")
    finally:
        _set_local_api(True)
    _record("disabled", {"status": status, "body": body.strip(),
                         "has_x_zotero_version": "X-Zotero-Version" in headers})
    assert status == 403, (status, body)
    # Even a refusal names the running Zotero: version detection works without the API enabled.
    assert headers.get("X-Zotero-Version") == api["version"]


def test_root_reports_version_and_server_id(api: dict) -> None:
    status, headers, _ = _api("GET", "/api/")
    _record("root", {
        "status": status,
        "zotero_api_version": headers.get("Zotero-API-Version"),
        "has_server_id": "Zotero-Server-ID" in headers,
        "server_id_length": len(headers.get("Zotero-Server-ID") or ""),
    })
    assert status == 200
    assert headers.get("Zotero-API-Version") == "3"
    if api["major"] >= 10:
        assert len(headers.get("Zotero-Server-ID") or "") == 12


def test_foreign_host_header_is_rejected(api: dict) -> None:
    connection = http.client.HTTPConnection(HOST, PORT, timeout=30)
    try:
        connection.request("GET", "/api/", headers={"Host": "example.com"})
        response = connection.getresponse()
        status, body = response.status, response.read().decode("utf-8", "replace")
    finally:
        connection.close()
    _record("foreign_host", {"status": status, "body": body.strip()})
    assert status == 400


def test_pre_10_has_no_write_support(api: dict) -> None:
    if api["major"] >= 10:
        pytest.skip("Zotero 10+ supports writes; covered by the tests below")
    status, _, body = _api("POST", "/api/users/0/items", [{"itemType": "book", "title": "x"}],
                           _write_headers(api))
    _record("pre_10_write", {"status": status, "body": body.strip()[:200]})
    assert status >= 400


def _require_writes(api: dict) -> None:
    if api["major"] < 10:
        pytest.skip("local API writes need Zotero 10")


def test_write_preconditions(api: dict) -> None:
    _require_writes(api)
    item = [{"itemType": "book", "title": "Z5 precondition probe"}]
    results = {}
    no_key = _api("POST", "/api/users/0/items", item, {"Zotero-Server-ID": api["server_id"]})
    results["no_key"] = (no_key[0], no_key[1].get("WWW-Authenticate"))
    no_server_id = _api("POST", "/api/users/0/items", item, {"Zotero-API-Key": api["key"]})
    results["no_server_id"] = no_server_id[0]
    wrong_server_id = _api("POST", "/api/users/0/items", item,
                           _write_headers(api, **{"Zotero-Server-ID": "wrongwrongid"}))
    results["wrong_server_id"] = wrong_server_id[0]
    bad_key = _api("POST", "/api/users/0/items", item,
                   _write_headers(api, **{"Zotero-API-Key": "x" * 32}))
    results["bad_key"] = bad_key[0]
    _record("write_preconditions", results)
    assert results["no_key"][0] == 401
    assert results["no_server_id"] == 428
    assert results["wrong_server_id"] == 412
    assert results["bad_key"] == 401


@pytest.fixture(scope="module")
def created(api: dict, live: dict) -> dict[str, Any]:
    """Create a parent item and a linked-file PDF attachment through the local API."""
    _require_writes(api)
    config = load_config(live["config_path"])
    pdf = config.linked_attachments / "z5-local-api-spike.pdf"
    with pymupdf.open() as document:
        document.new_page().insert_text((72, 72), "Z5 local API spike")
        document.save(pdf)

    parent_key = "".join(secrets.choice("23456789ABCDEFGHIJKLMNPQRSTUVWXYZ") for _ in range(8))
    # Without a version, a key-based write is refused per item with 428, as on the web API.
    missing_version = _api("POST", "/api/users/0/items", [{
        "key": parent_key, "itemType": "journalArticle", "title": "Z5 key without version",
    }], _write_headers(api))
    _record("create_with_key_without_version", {
        "status": missing_version[0],
        "failed_code": ((json.loads(missing_version[2]).get("failed") or {}).get("0") or {}).get("code")
        if missing_version[0] == 200 else None,
    })
    status, headers, body = _api("POST", "/api/users/0/items", [{
        "key": parent_key,
        "version": 0,
        "itemType": "journalArticle",
        "title": "Z5 Local API Spike",
        "DOI": DOI,
        "creators": [{"creatorType": "author", "firstName": "Ann", "lastName": "Example"}],
    }], _write_headers(api))
    parent = json.loads(body) if status == 200 else {}
    _record("create_parent", {
        "status": status,
        "client_key_kept": (parent.get("success") or {}).get("0") == parent_key,
        "response_keys": sorted(parent),
        "last_modified_version": headers.get("Last-Modified-Version"),
        "failed": parent.get("failed"),
    })
    assert status == 200 and (parent.get("success") or {}).get("0") == parent_key, body

    attachments = {}
    for label, path in (("relative", "attachments:z5-local-api-spike.pdf"), ("absolute", str(pdf))):
        status, _, body = _api("POST", "/api/users/0/items", [{
            "itemType": "attachment",
            "parentItem": parent_key,
            "linkMode": "linked_file",
            "title": f"PDF ({label})",
            "contentType": "application/pdf",
            "path": path,
        }], _write_headers(api))
        result = json.loads(body) if status == 200 else {}
        attachments[label] = {
            "status": status,
            "key": (result.get("success") or {}).get("0"),
            "failed": result.get("failed"),
        }
    _record("create_linked_attachment", attachments)
    yield {"parent_key": parent_key, "attachments": attachments, "pdf": pdf, "config": config}

    keys = [parent_key] + [a["key"] for a in attachments.values() if a["key"]]
    _, headers, _ = _api("GET", "/api/users/0/items?limit=1")
    status, _, body = _api(
        "DELETE", f"/api/users/0/items?itemKey={','.join(keys)}", None,
        _write_headers(api, **{"If-Unmodified-Since-Version": headers.get("Last-Modified-Version", "0")}),
    )
    state = _js(f"""
const i = Zotero.Items.getByLibraryAndKey(Zotero.Libraries.userLibraryID, {json.dumps(parent_key)});
return i ? {{exists: true, deleted: i.deleted}} : {{exists: false}};
""")
    _record("delete", {"status": status, "body": body.strip()[:200], "parent_after": state})
    pdf.unlink(missing_ok=True)


def test_linked_file_attachments_are_created_as_linked_files(created: dict) -> None:
    states = {}
    for label, attachment in created["attachments"].items():
        assert attachment["status"] == 200 and attachment["key"], (label, attachment)
        states[label] = _js(f"""
const i = Zotero.Items.getByLibraryAndKey(Zotero.Libraries.userLibraryID, {json.dumps(attachment["key"])});
return {{
    linkMode: i.attachmentLinkMode,
    isLinkedFile: i.attachmentLinkMode === Zotero.Attachments.LINK_MODE_LINKED_FILE,
    storedPath: i.attachmentPath,
    resolves: !!(await i.getFilePathAsync()),
    parent: i.parentKey,
}};
""")
    _record("linked_attachment_state", states)
    for label, state in states.items():
        assert state["isLinkedFile"], (label, state)
        assert state["resolves"], (label, state)
        assert state["parent"] == created["parent_key"]


def test_this_package_reads_the_api_created_attachments(created: dict) -> None:
    result = check_pdf_attachment(created["parent_key"], created["config"].zotero_sqlite)
    _record("package_read_back", {
        "found": result["found"],
        "paths": sorted(str(a["path"]) for a in result["attachments"]),
    })
    assert result["found"]
    assert len(result["attachments"]) == 2


def test_stale_version_is_refused(api: dict, created: dict) -> None:
    key = created["parent_key"]
    status, headers, body = _api("GET", f"/api/users/0/items/{key}")
    assert status == 200, body
    version = int(json.loads(body)["version"])
    ok = _api("PATCH", f"/api/users/0/items/{key}", {"extra": "z5 spike edit"},
              _write_headers(api, **{"If-Unmodified-Since-Version": str(version)}))
    stale = _api("PATCH", f"/api/users/0/items/{key}", {"extra": "z5 stale edit"},
                 _write_headers(api, **{"If-Unmodified-Since-Version": str(version)}))
    _record("version_preconditions", {"current_version_patch": ok[0], "stale_version_patch": stale[0]})
    assert ok[0] == 204, ok
    assert stale[0] == 412, stale


def test_reads_find_items_by_doi_and_list_children(api: dict, created: dict) -> None:
    status, _, body = _api("GET", f"/api/users/0/items?q={DOI}&qmode=everything")
    by_doi = [entry["key"] for entry in json.loads(body)] if status == 200 else []
    status_children, _, body_children = _api("GET", f"/api/users/0/items/{created['parent_key']}/children")
    children = json.loads(body_children) if status_children == 200 else []
    _record("reads", {
        "doi_search_status": status, "doi_search_finds_parent": created["parent_key"] in by_doi,
        "children_status": status_children,
        "children_link_modes": sorted(c["data"].get("linkMode", "") for c in children),
    })
    assert created["parent_key"] in by_doi
    assert sorted(c["data"]["linkMode"] for c in children) == ["linked_file", "linked_file"]
