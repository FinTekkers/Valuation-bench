"""A snapshot: every source response as served, plus the fetch inputs, in one directory.

    <dir>/manifest.json         inputs and, per URL, status, content type, sha256 and size
    <dir>/files/<key>.gz        the body, gzip with mtime 0 and no file name

The manifest holds no fetch time, so two fetches of the same responses write the same bytes.
An N-PORT filing is recorded with its identifiers masked (`nport.mask`): its entry says
`"masked": "nport-identifiers"`, and its sha256 and size are the masked body's, not the original
filing's.
`ReplayTransport` serves a snapshot back by URL: the recorded responses tests run on.
"""
from __future__ import annotations

import gzip
import hashlib
import json
from pathlib import Path

from .http import FetchError, Response

MANIFEST = "manifest.json"
MASKED = "nport-identifiers"


class NotRecorded(FetchError):
    pass


def _key(url: str) -> str:
    return hashlib.sha256(url.encode()).hexdigest()[:20]


def canonical_json(obj) -> bytes:
    return (json.dumps(obj, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode()


class Snapshot:
    def __init__(self, dir: Path):
        self.dir = Path(dir)
        self.inputs: dict = {}
        self.responses: dict[str, dict] = {}
        m = self.dir / MANIFEST
        if m.exists():
            data = json.loads(m.read_text())
            self.inputs = data["inputs"]
            self.responses = {r["url"]: r for r in data["responses"]}

    @classmethod
    def create(cls, dir: Path, inputs: dict) -> Snapshot:
        dir = Path(dir)
        if dir.exists() and any(dir.iterdir()):
            raise FileExistsError(f"{dir} is not empty; fetch writes a fresh snapshot")
        (dir / "files").mkdir(parents=True, exist_ok=True)
        snap = cls(dir)
        snap.inputs = inputs
        return snap

    def put(self, url: str, resp: Response, masked: bool = False) -> None:
        """Record `resp`. `masked` says its body is a masked N-PORT filing, not the body as served."""
        key = _key(url)
        (self.dir / "files" / f"{key}.gz").write_bytes(gzip.compress(resp.body, compresslevel=9, mtime=0))
        self.responses[url] = {"url": url, "status": resp.status, "file": f"files/{key}.gz",
                               "content_type": resp.headers.get("Content-Type", ""),
                               "sha256": hashlib.sha256(resp.body).hexdigest(), "size": len(resp.body)}
        if masked:
            self.responses[url]["masked"] = MASKED

    def response(self, url: str) -> Response:
        rec = self.responses.get(url)
        if rec is None:
            raise NotRecorded(f"{url} is not in the snapshot at {self.dir}")
        body = gzip.decompress((self.dir / rec["file"]).read_bytes())
        if hashlib.sha256(body).hexdigest() != rec["sha256"]:
            raise FetchError(f"{self.dir / rec['file']} does not match its sha256 in the manifest")
        return Response(rec["status"], {"Content-Type": rec["content_type"]}, body)

    def read(self, url: str) -> bytes:
        resp = self.response(url)
        if resp.status != 200:
            raise FetchError(f"{url} was recorded with status {resp.status}")
        return resp.body

    @property
    def manifest(self) -> dict:
        return {"inputs": self.inputs, "responses": [self.responses[u] for u in sorted(self.responses)]}

    def write_manifest(self) -> None:
        (self.dir / MANIFEST).write_bytes(canonical_json(self.manifest))


class ReplayTransport:
    """Serves a recorded snapshot by URL and records every request it is asked for."""

    def __init__(self, snapshot_dir: Path):
        self.snapshot = Snapshot(snapshot_dir)
        self.calls: list[tuple[str, dict[str, str]]] = []

    def __call__(self, url: str, headers: dict[str, str]) -> Response:
        self.calls.append((url, dict(headers)))
        return self.snapshot.response(url)
