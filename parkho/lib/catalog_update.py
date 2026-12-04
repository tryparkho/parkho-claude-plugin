"""Downloads a newer reviewed catalog, only when you turned internet access on (/parkho:settings; D2).

At most once a day, from the background digest the hooks start (ingest.py --quiet). It fetches catalog.json from
Parkho's public repository on raw.githubusercontent.com, then each text-only entry's files from the same place,
checks every file against the catalog's hashes, and writes the result under the plugin's data folder (catalog/).
Each request is a plain GET with a generic User-Agent, no cookies and no query string: nothing about you is sent.
An entry whose files do not match is left out; nothing that fails a check is written. This is the only module that
opens a network connection.
"""
from __future__ import annotations

import fcntl
import functools
import hashlib
import json
import os
import shutil
import ssl
import time
import urllib.request
from pathlib import Path

import catalog

HOST = "raw.githubusercontent.com"
BASE = f"https://{HOST}/tryparkho/parkho-claude-plugin/main/parkho/catalog"
EVERY_S = 24 * 3600
MAX_BYTES = 5_000_000
TIMEOUT_S = 20
# The system's own list of trusted certificates: macOS, then Debian/Ubuntu, then Fedora/RHEL.
SYSTEM_CERTS = ("/etc/ssl/cert.pem", "/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt")


@functools.lru_cache(maxsize=None)
def tls() -> ssl.SSLContext:
    """Checks the server's certificate as Python normally does. Python from python.org on macOS has no certificates
    of its own until you run its "Install Certificates" step, so there every download failed; then this trusts the
    system's list instead. Checking is never turned off."""
    ctx = ssl.create_default_context()
    paths = ssl.get_default_verify_paths()
    if not paths.cafile and not (paths.capath and any(Path(paths.capath).iterdir())):
        system = next((f for f in SYSTEM_CERTS if os.path.isfile(f)), None)
        if system:
            ctx.load_verify_locations(cafile=system)
    return ctx


def fetch(url: str) -> bytes:
    if not url.startswith(f"https://{HOST}/"):
        raise ValueError(f"not {HOST}: {url}")
    req = urllib.request.Request(url, headers={"User-Agent": "parkho-catalog"})
    with urllib.request.urlopen(req, timeout=TIMEOUT_S, context=tls()) as resp:  # noqa: S310 (https, one fixed host)
        body = resp.read(MAX_BYTES + 1)
    if len(body) > MAX_BYTES:
        raise ValueError(f"larger than {MAX_BYTES} bytes: {url}")
    return body


folder_hash = catalog.hash_files  # the same hash public_install checks before it copies


def _safe(rel: str) -> bool:
    p = Path(rel)
    return bool(rel) and not p.is_absolute() and ".." not in p.parts


def entry_files(entry: dict) -> list[tuple[str, str | None]]:
    """(relative path, sha256 or None) of an entry's shipped files, as the catalog lists them."""
    out = []
    for f in entry.get("files") or []:
        rel, digest = (f.get("path"), f.get("sha256")) if isinstance(f, dict) else (f, None)
        if isinstance(rel, str) and _safe(rel):
            out.append((rel, digest))
    return out


def due(folder: Path) -> bool:
    try:
        return time.time() - (folder / ".last_update").stat().st_mtime >= EVERY_S
    except OSError:
        return True


def update(conn, fetch=fetch) -> str:
    """Downloads and verifies a newer catalog when internet access is on and a day has passed. Returns what it did."""
    folder = catalog.catalog_dir()
    if folder is None or not catalog.internet_on(conn):
        return "internet access is off: nothing downloaded"
    folder.mkdir(parents=True, exist_ok=True)
    if not due(folder):
        return "checked within the last day"
    with (folder / ".update.lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return "another update is running"
        (folder / ".last_update").touch()  # a failed download also waits a day before trying again
        data = json.loads(fetch(f"{BASE}/catalog.json"))
        if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
            return "the downloaded catalog has no entries: kept the one you have"
        have = catalog._read(folder / "catalog.json") or catalog._read(catalog.shipped_path())
        if str(data.get("generated_at", "")) <= str(have.get("generated_at", "")):
            return "no newer catalog"
        tmp = folder / f".new-{os.getpid()}"
        shutil.rmtree(tmp, ignore_errors=True)
        kept, dropped = [], []
        for e in data["entries"]:
            copy = (e.get("install") or {}).get("copy_path") if isinstance(e, dict) else None
            if not copy:
                kept.append(e)  # plugins and MCP servers: Claude Code installs them, nothing to download
                continue
            listed = entry_files(e)
            if not _safe(str(copy)) or not listed:
                dropped.append(e.get("id"))
                continue
            try:
                files = {rel: fetch(f"{BASE}/{copy}/{rel}") for rel, _ in listed}
            except (OSError, ValueError):
                dropped.append(e.get("id"))
                continue
            ok = all(digest is None or hashlib.sha256(files[rel]).hexdigest() == digest for rel, digest in listed)
            if not ok or not e.get("content_hash") or folder_hash(files) != e["content_hash"]:
                dropped.append(e.get("id"))
                continue
            for rel, body in files.items():
                (tmp / copy / rel).parent.mkdir(parents=True, exist_ok=True)
                (tmp / copy / rel).write_bytes(body)
            kept.append(e)
        (tmp).mkdir(parents=True, exist_ok=True)
        (tmp / "catalog.json").write_text(json.dumps({**data, "entries": kept}))
        if (folder / "files").exists():
            shutil.rmtree(folder / "files")
        if (tmp / "files").exists():
            os.replace(tmp / "files", folder / "files")
        os.replace(tmp / "catalog.json", folder / "catalog.json")  # last: the files are in place before it names them
        shutil.rmtree(tmp, ignore_errors=True)
    return f"downloaded catalog {data.get('generated_at')}: {len(kept)} entries" + \
        (f", left out {len(dropped)} that failed checks: {', '.join(map(str, dropped))}" if dropped else "")
