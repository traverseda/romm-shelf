"""Self-update for a `uv tool install` (design.md § Distribution).

romm-shelf is installed with `uv tool install <release wheel>`, so `~/.local/bin/romm-shelf` stays
the same file across updates and units, desktop entries and Steam shortcuts keep working. An update
downloads a release's wheel, checks it against that release's SHA256SUMS, and installs it over the
current one with `uv tool install --force`. Any release can be installed the same way, so going back
needs no kept copy: `romm-shelf update --version <older>`.

The release to move to comes from GitHub's `releases/latest` (never a prerelease); `latest.json`
names its version.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import httpx

from romm_shelf import __version__, packs

REPO_ENV = "ROMM_SHELF_REPO_URL"
DEFAULT_REPO = "https://github.com/traverseda/romm-shelf"
PROJECT = "romm-shelf"


class UpdateError(Exception):
    """romm-shelf cannot be updated."""


@dataclass(frozen=True)
class Release:
    """A release's wheel."""

    version: str
    url: str
    sha256: str
    size: int = 0
    released_at: str = ""


def repo_url() -> str:
    return os.environ.get(REPO_ENV, DEFAULT_REPO).rstrip("/")


def wheel_name(version: str) -> str:
    return f"romm_shelf-{version}-py3-none-any.whl"


def parse_sums(text: str, name: str) -> str:
    """The SHA-256 SHA256SUMS lists for `name`."""
    for line in text.splitlines():
        digest, _, file = line.strip().partition(" ")
        if file.strip().lstrip("*") == name:
            return digest.lower()
    raise UpdateError(f"SHA256SUMS has no {name}")


def release(version: str, http: httpx.Client | None = None, released_at: str = "") -> Release:
    """Release `version`'s wheel, with the checksum from that release's SHA256SUMS."""
    base = f"{repo_url()}/releases/download/v{version}"
    name = wheel_name(version)
    try:
        if http is None:
            with httpx.Client(follow_redirects=True, timeout=30) as client:
                response = client.get(f"{base}/SHA256SUMS")
        else:
            response = http.get(f"{base}/SHA256SUMS")
        response.raise_for_status()
    except httpx.HTTPError as e:
        raise UpdateError(f"release {version}: {e}") from e
    return Release(version, f"{base}/{name}", parse_sums(response.text, name), released_at=released_at)


def remote(http: httpx.Client | None = None) -> Release:
    """The release GitHub publishes as latest (never a prerelease)."""
    try:
        data = packs.fetch_manifest(http=http)
    except packs.PackError as e:
        raise UpdateError(str(e)) from e
    version = str(data.get("version") or "")
    if not version:
        raise UpdateError("latest.json has no version")
    return release(version, http=http, released_at=str(data.get("released_at") or ""))


def is_current(release: Release) -> bool:
    return packs.version_tuple(__version__) >= packs.version_tuple(release.version)


def tool_env() -> Path:
    """The uv tool environment this process runs from; an update replaces it."""
    prefix = Path(sys.prefix)
    if not (prefix / "uv-receipt.toml").is_file():
        raise UpdateError("not installed with `uv tool install`; update the way you installed "
                          "romm-shelf (nix profile upgrade, or git pull in a checkout)")
    return prefix


def uv() -> Path:
    """uv, which installed romm-shelf: on PATH, or where its installer puts it."""
    if found := shutil.which("uv"):
        return Path(found)
    for path in (Path.home() / ".local/bin/uv", Path.home() / ".cargo/bin/uv"):
        if path.is_file():
            return path
    raise UpdateError("uv is not installed (https://docs.astral.sh/uv/)")


def install_command(wheel: Path) -> list[str]:
    return [str(uv()), "tool", "install", "--force", str(wheel)]


def status(http: httpx.Client | None = None) -> dict:
    """What a front end shows: the installed version, the release it can move to, and whether
    this installation can replace itself.

    From a checkout or a Nix install the release is still reported so the UI can say an update
    exists; `can_update` is false and `note` says how that installation is updated instead.
    """
    latest = remote(http=http)
    out = {
        "installed": __version__,
        "available": latest.version,
        "current": is_current(latest),
        "url": latest.url,
        "sha256": latest.sha256,
        "size": latest.size,
        "released_at": latest.released_at,
        "destination": None,
        "can_update": False,
        "note": None,
    }
    try:
        out["destination"] = str(tool_env())
        uv()
        out["can_update"] = True
    except UpdateError as e:
        out["note"] = str(e)
    return out


def download(release: Release, folder: Path, *, http: httpx.Client | None = None,
             progress: Callable[[int, int], None] | None = None) -> Path:
    """Fetch the release's wheel into `folder` and verify it. Nothing is installed."""
    dest = Path(folder) / wheel_name(release.version)
    try:
        if http is None:
            with httpx.Client(follow_redirects=True, timeout=httpx.Timeout(60, read=300)) as client:
                _fetch(client, release, dest, progress)
        else:
            _fetch(http, release, dest, progress)
    except BaseException:
        dest.unlink(missing_ok=True)
        raise
    return dest


def _fetch(http: httpx.Client, release: Release, dest: Path,
           progress: Callable[[int, int], None] | None = None) -> None:
    digest = hashlib.sha256()
    total = 0
    try:
        with http.stream("GET", release.url) as response:
            response.raise_for_status()
            with dest.open("wb") as fh:
                for chunk in response.iter_bytes():
                    fh.write(chunk)
                    digest.update(chunk)
                    total += len(chunk)
                    if progress is not None:
                        progress(total, release.size or 0)
    except httpx.HTTPError as e:
        raise UpdateError(f"{release.url}: {e}") from e
    actual = digest.hexdigest()
    if actual != release.sha256:
        raise UpdateError(f"{release.url}: SHA-256 is {actual}, not {release.sha256}")
    if release.size and total != release.size:
        raise UpdateError(f"{release.url}: {total} bytes, not {release.size}")


def install(release: Release, *, http: httpx.Client | None = None,
            progress: Callable[[int, int], None] | None = None,
            run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> None:
    """Download and verify the release's wheel, then install it in place of this one. Running
    processes keep the code they loaded; the new version takes effect when they restart."""
    tool_env()
    with tempfile.TemporaryDirectory(prefix="romm-shelf-update-") as folder:
        wheel = download(release, Path(folder), http=http, progress=progress)
        done = run(install_command(wheel), capture_output=True, text=True, check=False)
    if done.returncode != 0:
        raise UpdateError(f"uv tool install failed: {(done.stderr or done.stdout).strip()}")
