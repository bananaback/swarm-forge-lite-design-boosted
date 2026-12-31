"""Independent QA edge vectors for board image attachments (tess vision QA).

Complements tests/test_swarm_attachments.py with filename sanitization edges,
post-ref dedupe/total-cap boundaries, and GET id validation.
"""

from __future__ import annotations

import json
import os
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

from swarm.manager import SwarmManager
from swarm.store import SwarmStore
from swarm.watch import create_watch_server

# Minimal PNG with 1x1 IHDR (>=33 bytes, nonzero dimensions).
PNG = (
    b"\x89PNG\r\n\x1a\n"
    + b"\x00\x00\x00\rIHDR"
    + b"\x00\x00\x00\x01\x00\x00\x00\x01"
    + b"\x00" * 16
)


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


def _upload(port: int, filename: str | None = None, data: bytes = PNG, mime: str = "image/png"):
    hdrs = {"Content-Type": mime}
    if filename is not None:
        hdrs["X-Attachment-Name"] = urllib.parse.quote(filename)
    return _http(port, "POST", "/api/attachments", data=data, headers=hdrs)


def test_attachment_filename_sanitization_edges(tmp_path: Path) -> None:
    store, _mgr, server, port, thread = _setup(tmp_path)
    try:
        cases = [
            ("C:\\Users\\evil\\..\\pic.png", "pic.png"),
            ("a\nb\x00c.png", "abc.png"),
            ("..", "image.png"),
            ("   .hidden . ", "hidden"),
            ("x" * 300 + ".png", "x" * 128),
            ("写真.png", "写真.png"),
        ]
        for raw_name, expected in cases:
            status, _h, body = _upload(port, raw_name)
            assert status == 200, (raw_name, status, body)
            att = json.loads(body)["attachment"]
            assert att["filename"] == expected, (raw_name, att["filename"], expected)
            # Storage path is id-only, never derived from the filename.
            assert att["id"] in {p.name for p in (store.home_dir / "attachments").iterdir()}
        # No filename at all -> canonical fallback by sniffed type.
        status, _h, body = _upload(port, None)
        assert status == 200 and json.loads(body)["attachment"]["filename"] == "image.png"
    finally:
        server.shutdown()
        thread.join(timeout=2)


def test_post_refs_dedupe_and_total_cap_boundary(tmp_path: Path) -> None:
    import swarm.watch as watch_mod

    store, mgr, server, port, thread = _setup(tmp_path)
    try:
        status, _h, body = _upload(port)
        assert status == 200
        att = json.loads(body)["attachment"]
        att_id = att["id"]

        # Duplicate refs (string/dict forms) collapse to one canonical entry.
        status, _h, body = _http(
            port,
            "POST",
            "/api/post",
            data=json.dumps({
                "text": "dedupe",
                "attachments": [att_id, {"id": att_id}, att_id],
            }).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        assert status == 200, body
        post = json.loads(body)["post"]
        assert [a["id"] for a in post["attachments"]] == [att_id]

        # Exact total cap boundary is allowed; one extra image over cap is not.
        old_cap = watch_mod._ATTACHMENT_MAX_TOTAL_BYTES
        watch_mod._ATTACHMENT_MAX_TOTAL_BYTES = len(PNG)
        try:
            status, _h, body = _http(
                port,
                "POST",
                "/api/post",
                data=json.dumps({"text": "at cap", "attachments": [att_id]}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            assert status == 200, body

            status, _h, body2 = _upload(port)
            assert status == 200
            att2 = json.loads(body2)["attachment"]["id"]
            head_before = int(store.load_swarm(mgr.active_swarm_id, normalize=False)["board"]["headSeq"])
            status, _h, body = _http(
                port,
                "POST",
                "/api/post",
                data=json.dumps({"text": "over cap", "attachments": [att_id, att2]}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            assert status == 400 and json.loads(body)["code"] == "total_too_large"
            assert int(store.load_swarm(mgr.active_swarm_id, normalize=False)["board"]["headSeq"]) == head_before
        finally:
            watch_mod._ATTACHMENT_MAX_TOTAL_BYTES = old_cap
    finally:
        server.shutdown()
        thread.join(timeout=2)


def test_attachment_id_validation_and_png_polyglot(tmp_path: Path) -> None:
    store, _mgr, server, port, thread = _setup(tmp_path)
    try:
        status, _h, body = _upload(port)
        assert status == 200
        att_id = json.loads(body)["attachment"]["id"]

        # Uppercase / wrong length / NUL / slash-suffixed ids never resolve.
        for bad in (att_id.upper(), att_id[:-1], att_id + "0", "0" * 31, "%00", att_id + "/x"):
            status, _h, _b = _http(port, "GET", f"/api/attachments/{bad}")
            assert status == 404, (bad, status)

        # Truncated magic-only PNG and PNG magic + HTML polyglot are rejected.
        for payload in (
            b"\x89PNG\r\n\x1a\n" + b"<html>" * 8,
            b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + b"\x00" * 4 + b"x" * 32,
        ):
            status, _h, body = _upload(port, data=payload)
            assert status == 415 and json.loads(body)["code"] == "invalid_image", (status, body)
    finally:
        server.shutdown()
        thread.join(timeout=2)
