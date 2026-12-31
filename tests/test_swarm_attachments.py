"""Security and transport tests for board image attachments (vision support)."""

from __future__ import annotations

import http.client
import json
import os
import stat
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

PACK = Path(__file__).resolve().parents[1]
TOOLS = PACK / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from swarm.board import format_post_line
from swarm.manager import SwarmManager
from swarm.store import SwarmStore
from swarm.watch import create_watch_server


PNG = (
    b"\x89PNG\r\n\x1a\n"
    + b"\x00\x00\x00\rIHDR"
    + b"\x00\x00\x00\x01\x00\x00\x00\x01"
    + b"\x00" * 16
)
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 24
WEBP = b"RIFF" + (32).to_bytes(4, "little") + b"WEBP" + b"VP8 " + b"\x00" * 20
GIF = b"GIF89a" + b"\x00" * 16


def _setup(tmp_path: Path):
    store = SwarmStore(tmp_path / "board")
    mgr = SwarmManager(store, dsh_home=tmp_path / "no-dsh", launcher=lambda *a: os.getpid())
    server = create_watch_server(store, host="127.0.0.1", port=0, manager=mgr)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return store, mgr, server, port, thread


def _http(port: int, method: str, path: str, data: bytes | None = None, headers: dict[str, str] | None = None):
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=data,
        headers=headers or {},
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, dict(resp.headers.items()), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers.items()), exc.read()


def _upload(port: int, mime: str, data: bytes, *, filename: str | None = None, headers: dict[str, str] | None = None):
    hdrs = {"Content-Type": mime}
    if filename is not None:
        hdrs["X-Attachment-Name"] = urllib.parse.quote(filename)
    hdrs.update(headers or {})
    return _http(port, "POST", "/api/attachments", data=data, headers=hdrs)


def test_attachment_upload_store_serve_roundtrip(tmp_path: Path) -> None:
    store, _mgr, server, port, thread = _setup(tmp_path)
    try:
        for mime, data in (("image/png", PNG), ("image/jpeg", JPEG), ("image/webp", WEBP), ("image/gif", GIF)):
            status, _hdrs, body = _upload(port, mime, data, filename="../evil name.png")
            assert status == 200, body
            payload = json.loads(body)["attachment"]
            assert set(payload) == {"id", "filename", "mediaType", "size", "url"}
            assert len(payload["id"]) == 32
            assert payload["mediaType"] == mime and payload["size"] == len(data)
            assert payload["filename"] == "evil name.png"
            assert payload["url"] == f"/api/attachments/{payload['id']}"

            stored = store.home_dir / "attachments" / payload["id"]
            assert stored.is_file()
            assert stat.S_IMODE(stored.stat().st_mode) == 0o600
            assert stat.S_IMODE(stored.parent.stat().st_mode) == 0o700

            status, hdrs, served = _http(port, "GET", payload["url"])
            assert status == 200 and served == data
            assert hdrs["Content-Type"] == mime
            assert hdrs["X-Content-Type-Options"] == "nosniff"
            assert "default-src 'none'" in hdrs["Content-Security-Policy"]
            assert hdrs["Cross-Origin-Resource-Policy"] == "same-origin"
            assert hdrs["Content-Disposition"].startswith("inline; filename=\"attachment-")
            assert "immutable" in hdrs["Cache-Control"]

            status, hdrs, served = _http(port, "HEAD", payload["url"])
            assert status == 200 and served == b""
            assert hdrs["Content-Type"] == mime
    finally:
        server.shutdown()
        thread.join(timeout=2)


def test_attachment_upload_rejects_bad_type_magic_size_and_guards(tmp_path: Path) -> None:
    store, _mgr, server, port, thread = _setup(tmp_path)
    try:
        status, _h, body = _upload(port, "text/plain", PNG)
        assert status == 415 and json.loads(body)["code"] == "unsupported_media_type"
        status, _h, body = _upload(port, "image/svg+xml", b"<svg/>")
        assert status == 415

        status, _h, body = _upload(port, "image/png", b"<html>not an image</html>")
        assert status == 415 and json.loads(body)["code"] == "invalid_image"
        status, _h, body = _upload(port, "image/png", b"\x89PNG\r\n\x1a\n" + b"<html>" * 8)
        assert status == 415 and json.loads(body)["code"] == "invalid_image"
        status, _h, body = _upload(port, "image/png", JPEG)
        assert status == 415 and json.loads(body)["code"] == "media_type_mismatch"
        status, _h, body = _upload(port, "image/png", b"")
        assert status == 400

        # Body exceeding the cap is rejected before reading.
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.putrequest("POST", "/api/attachments")
        conn.putheader("Content-Type", "image/png")
        conn.putheader("Content-Length", str(10 * 1024 * 1024 + 1))
        conn.endheaders()
        resp = conn.getresponse()
        body = json.loads(resp.read())
        conn.close()
        assert resp.status == 413 and body["code"] == "attachment_too_large" and body["maxBytes"] == 10 * 1024 * 1024

        # Host / Origin / Sec-Fetch-Site guards mirror other mutation routes.
        status, _h, body = _upload(port, "image/png", PNG, headers={"Host": "evil.example"})
        assert status == 403
        status, _h, body = _upload(port, "image/png", PNG, headers={"Origin": "http://evil.example"})
        assert status == 403
        status, _h, body = _upload(port, "image/png", PNG, headers={"Sec-Fetch-Site": "cross-site"})
        assert status == 403
        status, _h, body = _upload(port, "image/png", PNG, headers={"Origin": f"http://127.0.0.1:{port}"})
        assert status == 200

        # Traversal / malformed / missing / symlink escape -> 404.
        for path in (
            "/api/attachments/../etc/passwd",
            "/api/attachments/%2e%2e%2fetc%2fpasswd",
            "/api/attachments/" + "0" * 32,
        ):
            status, _h, _b = _http(port, "GET", path)
            assert status == 404

        att_dir = store.home_dir / "attachments"
        outside = tmp_path / "outside.png"
        outside.write_bytes(PNG)
        link_id = "a" * 32
        try:
            os.symlink(outside, att_dir / link_id)
        except OSError:
            pass
        else:
            status, _h, _b = _http(port, "GET", f"/api/attachments/{link_id}")
            assert status == 404
    finally:
        server.shutdown()
        thread.join(timeout=2)


def test_board_post_attachments_payload_and_validation(tmp_path: Path) -> None:
    store, mgr, server, port, thread = _setup(tmp_path)
    try:
        status, _h, body = _upload(port, "image/png", PNG)
        assert status == 200
        att1 = json.loads(body)["attachment"]
        status, _h, body = _upload(port, "image/jpeg", JPEG)
        assert status == 200
        att2 = json.loads(body)["attachment"]

        status, _h, body = _http(
            port,
            "POST",
            "/api/post",
            data=json.dumps({
                "text": "please inspect these",
                "attachments": [att1["id"], {"id": att2["id"], "filename": "../nice.jpg"}],
            }).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        assert status == 200, body
        post = json.loads(body)["post"]
        assert post["text"] == "please inspect these"
        assert [a["id"] for a in post["attachments"]] == [att1["id"], att2["id"]]
        assert post["attachments"][0]["mediaType"] == "image/png"
        assert post["attachments"][1]["filename"] == "nice.jpg"
        assert post["attachments"][1]["url"] == f"/api/attachments/{att2['id']}"
        line = format_post_line(post)
        assert "[attachments:" in line and att1["url"] in line
        saved = store.load_swarm(mgr.active_swarm_id, normalize=False)["board"]["posts"][-1]
        assert [a["id"] for a in saved["attachments"]] == [att1["id"], att2["id"]]

        # Text-only post keeps the legacy shape (no attachments key).
        status, _h, body = _http(
            port, "POST", "/api/post",
            data=json.dumps({"text": "plain text"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        assert status == 200 and "attachments" not in json.loads(body)["post"]

        # v1 contract: text stays required even when attachments are present.
        status, _h, body = _http(
            port, "POST", "/api/post",
            data=json.dumps({"text": "", "attachments": [att1["id"]]}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        assert status == 400, body

        head_before = int(store.load_swarm(mgr.active_swarm_id, normalize=False)["board"]["headSeq"])
        bad_cases = [
            {"text": "x", "attachments": ["f" * 32]},
            {"text": "x", "attachments": "not-a-list"},
            {"text": "x", "attachments": [{"id": "../evil"}]},
            {"text": "x", "attachments": [att1["id"]] * 5},
        ]
        for payload in bad_cases:
            status, _h, body = _http(
                port, "POST", "/api/post",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            assert status == 400, (payload, status, body)
        assert int(store.load_swarm(mgr.active_swarm_id, normalize=False)["board"]["headSeq"]) == head_before

        # Per-post total attachment bytes cap is enforced even below the count cap.
        import swarm.watch as watch_mod
        old_cap = watch_mod._ATTACHMENT_MAX_TOTAL_BYTES
        watch_mod._ATTACHMENT_MAX_TOTAL_BYTES = 10
        try:
            status, _h, body = _http(
                port, "POST", "/api/post",
                data=json.dumps({"text": "too big", "attachments": [att1["id"], att2["id"]]}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            assert status == 400 and json.loads(body)["code"] == "total_too_large"
        finally:
            watch_mod._ATTACHMENT_MAX_TOTAL_BYTES = old_cap
    finally:
        server.shutdown()
        thread.join(timeout=2)
