"""One-time standalone setup utility to download local offline AI assets.

Strictly outside the application runtime (NEVER imported by core/, ui/, or main.py).
Downloads:
  1. Qwen2.5-1.5B-Instruct Q4_K_M GGUF -> models/qwen2.5-1.5b-instruct-q4_k_m.gguf
  2. Latest ggml-org/llama.cpp Windows CPU x64 -> extracts llama-server.exe + *.dll into models/bin/
  3. Latest ggml-org/llama.cpp Ubuntu CPU x64 -> saves archive into linux_deploy/llama-server-linux-x64.<ext>
"""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import sys
import tempfile
import urllib.request
import zipfile

GGUF_URL = (
    "https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct-GGUF/resolve/main/"
    "qwen2.5-1.5b-instruct-q4_k_m.gguf"
)
GGUF_MIN_BYTES = 900 * 1024 * 1024  # 900 MB sanity threshold
GITHUB_LATEST_RELEASE_API = "https://api.github.com/repos/ggml-org/llama.cpp/releases/latest"
GITHUB_RELEASES_LIST_API = "https://api.github.com/repos/ggml-org/llama.cpp/releases?per_page=20"
USER_AGENT = "YellappaBar-OfflineSetup/1.0"


def _project_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _download_file(url: str, dest: Path, label: str) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    part_path = dest.with_suffix(dest.suffix + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    print(f"[download] {label}\n  URL:  {url}\n  Dest: {dest}", flush=True)

    with urllib.request.urlopen(req, timeout=120) as resp:
        total = int(resp.headers.get("Content-Length") or 0)
        downloaded = 0
        next_report = 50 * 1024 * 1024
        with part_path.open("wb") as out:
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                downloaded += len(chunk)
                if downloaded >= next_report:
                    if total > 0:
                        pct = (downloaded / total) * 100.0
                        print(
                            f"  ... {downloaded / (1024 * 1024):.1f} / {total / (1024 * 1024):.1f} MB ({pct:.1f}%)",
                            flush=True,
                        )
                    else:
                        print(f"  ... {downloaded / (1024 * 1024):.1f} MB", flush=True)
                    next_report += 50 * 1024 * 1024

    if part_path.stat().st_size == 0:
        part_path.unlink(missing_ok=True)
        raise RuntimeError(f"Downloaded 0 bytes for {label}")

    part_path.replace(dest)
    print(f"[done] {label} ({dest.stat().st_size / (1024 * 1024):.1f} MB)", flush=True)
    return dest


def _fetch_json(url: str) -> object:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/vnd.github+json",
        },
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _fetch_latest_llama_release() -> dict:
    """Return the newest ggml-org/llama.cpp release that includes Windows & Linux CPU x64 binaries."""
    latest = _fetch_json(GITHUB_LATEST_RELEASE_API)
    if isinstance(latest, dict):
        assets = latest.get("assets") or []
        if _select_asset(assets, ("bin-win-cpu-x64.zip",)) and _select_asset(
            assets, ("bin-ubuntu-x64.tar.gz", "bin-ubuntu-x64.zip")
        ):
            return latest

    releases = _fetch_json(GITHUB_RELEASES_LIST_API)
    if isinstance(releases, list):
        for rel in releases:
            assets = rel.get("assets") or []
            if _select_asset(assets, ("bin-win-cpu-x64.zip",)) and _select_asset(
                assets, ("bin-ubuntu-x64.tar.gz", "bin-ubuntu-x64.zip")
            ):
                return rel
    raise RuntimeError("No recent ggml-org/llama.cpp release contained both Windows and Ubuntu CPU x64 binaries.")


def _select_asset(assets: list[dict], suffixes: tuple[str, ...]) -> dict | None:
    for suffix in suffixes:
        s_low = suffix.lower()
        for asset in assets:
            name = str(asset.get("name") or "").lower()
            if name.endswith(s_low):
                return asset
    return None


def main() -> int:
    root = _project_root()
    models_dir = root / "models"
    bin_dir = models_dir / "bin"
    deploy_dir = root / "linux_deploy"
    models_dir.mkdir(parents=True, exist_ok=True)
    bin_dir.mkdir(parents=True, exist_ok=True)
    deploy_dir.mkdir(parents=True, exist_ok=True)

    # 1. Qwen 2.5 1.5B Instruct Q4_K_M GGUF
    gguf_dest = models_dir / "qwen2.5-1.5b-instruct-q4_k_m.gguf"
    if gguf_dest.is_file() and gguf_dest.stat().st_size >= GGUF_MIN_BYTES:
        print(
            f"[skip] GGUF model already present ({gguf_dest.stat().st_size / (1024 * 1024):.1f} MB): {gguf_dest}",
            flush=True,
        )
    else:
        _download_file(GGUF_URL, gguf_dest, "Qwen2.5-1.5B-Instruct Q4_K_M GGUF")

    # 2. Query latest ggml-org/llama.cpp release
    print("[github] Fetching latest ggml-org/llama.cpp release metadata...", flush=True)
    release = _fetch_latest_llama_release()
    tag = release.get("tag_name", "unknown")
    assets = release.get("assets") or []
    print(f"[github] Latest llama.cpp release: {tag} ({len(assets)} assets)", flush=True)

    # 2a. Windows CPU x64 -> extract llama-server.exe + *.dll into models/bin/
    win_exe = bin_dir / "llama-server.exe"
    if win_exe.is_file() and win_exe.stat().st_size > 1_000_000:
        print(f"[skip] Windows llama-server.exe already present: {win_exe}", flush=True)
    else:
        win_asset = _select_asset(assets, ("bin-win-cpu-x64.zip",))
        if win_asset is None:
            raise RuntimeError(f"Could not find *bin-win-cpu-x64.zip in llama.cpp release {tag}")
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_zip = Path(tmp_dir) / str(win_asset["name"])
            _download_file(str(win_asset["browser_download_url"]), tmp_zip, f"Windows llama.cpp ({win_asset['name']})")
            extracted_count = 0
            with zipfile.ZipFile(tmp_zip, "r") as zf:
                for member in zf.infolist():
                    if member.is_dir():
                        continue
                    fname = Path(member.filename).name
                    fl = fname.lower()
                    if fl == "llama-server.exe" or fl.endswith(".dll"):
                        target = bin_dir / fname
                        with zf.open(member, "r") as src, target.open("wb") as dst:
                            shutil.copyfileobj(src, dst)
                        extracted_count += 1
            print(f"[extract] Extracted {extracted_count} file(s) (llama-server.exe + DLLs) into {bin_dir}", flush=True)
        if not win_exe.is_file():
            raise RuntimeError("llama-server.exe was not found inside downloaded Windows zip archive.")

    # 2b. Linux Ubuntu CPU x64 -> save untouched in linux_deploy/llama-server-linux-x64.<ext>
    existing_linux = [
        p
        for p in (
            deploy_dir / "llama-server-linux-x64.tar.gz",
            deploy_dir / "llama-server-linux-x64.zip",
        )
        if p.is_file() and p.stat().st_size > 1_000_000
    ]
    if existing_linux:
        print(
            f"[skip] Linux llama-server archive already present: {existing_linux[0]}",
            flush=True,
        )
    else:
        linux_asset = _select_asset(
            assets,
            ("bin-ubuntu-x64.tar.gz", "bin-ubuntu-x64.zip"),
        )
        if linux_asset is None:
            raise RuntimeError(f"Could not find *bin-ubuntu-x64.tar.gz/.zip in llama.cpp release {tag}")
        asset_name = str(linux_asset["name"])
        ext = ".tar.gz" if asset_name.lower().endswith(".tar.gz") else ".zip"
        linux_dest = deploy_dir / f"llama-server-linux-x64{ext}"
        _download_file(
            str(linux_asset["browser_download_url"]),
            linux_dest,
            f"Linux llama.cpp ({asset_name})",
        )

    print("=== All local AI assets ready for 100% offline operation ===", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
