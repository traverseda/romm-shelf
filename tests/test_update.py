"""The updater: a release's wheel, checked against its SHA256SUMS, installed with uv."""

from __future__ import annotations

import hashlib
import subprocess

import httpx
import pytest

from romm_shelf import update

BODY = b"new wheel bytes"
SUMS = f"{hashlib.sha256(BODY).hexdigest()}  romm_shelf-0.2.0-py3-none-any.whl\n" \
       f"{'0' * 64}  romm_shelf-0.2.0.tar.gz\n"


def make_release(body: bytes = BODY, *, version: str = "0.2.0", sha256: str | None = None,
                 size: int | None = None) -> update.Release:
    return update.Release(
        version=version,
        url=f"https://example.test/romm_shelf-{version}-py3-none-any.whl",
        sha256=sha256 or hashlib.sha256(body).hexdigest(),
        size=len(body) if size is None else size,
    )


def client(body: bytes, status: int = 200) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(
        lambda request: httpx.Response(status, content=body)))


def release_client(version: str = "0.2.0") -> httpx.Client:
    """latest.json, then the release's SHA256SUMS and wheel."""
    def answer(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("latest.json"):
            return httpx.Response(200, json={"version": version, "released_at": "2026-11-13T12:00:00Z"})
        if path.endswith(f"v{version}/SHA256SUMS"):
            return httpx.Response(200, text=SUMS)
        if path.endswith(update.wheel_name(version)):
            return httpx.Response(200, content=BODY)
        return httpx.Response(404)
    return httpx.Client(transport=httpx.MockTransport(answer))


def test_a_release_is_its_wheel_and_the_checksum_its_sums_list(monkeypatch):
    monkeypatch.setenv(update.REPO_ENV, "https://github.com/o/romm-shelf")
    found = update.release("0.2.0", http=release_client())
    assert found.url == "https://github.com/o/romm-shelf/releases/download/v0.2.0/romm_shelf-0.2.0-py3-none-any.whl"
    assert found.sha256 == hashlib.sha256(BODY).hexdigest()


def test_remote_follows_latest_json(monkeypatch):
    monkeypatch.setenv("ROMM_SHELF_MANIFEST_URL", "https://example.test/latest.json")
    found = update.remote(http=release_client("0.2.0"))
    assert (found.version, found.released_at) == ("0.2.0", "2026-11-13T12:00:00Z")


def test_a_release_without_the_wheel_in_its_sums_is_refused():
    with pytest.raises(update.UpdateError, match="no romm_shelf-0.3.0"):
        update.release("0.3.0", http=httpx.Client(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, text=SUMS))))


def test_current_when_installed_is_not_older():
    assert update.is_current(update.Release(update.__version__, "u", "s"))
    assert update.is_current(update.Release("0.0.1", "u", "s"))
    assert not update.is_current(update.Release("99.0.0", "u", "s"))


def test_download_refuses_a_wrong_checksum_and_leaves_nothing(tmp_path):
    with pytest.raises(update.UpdateError, match="SHA-256"):
        update.download(make_release(sha256="0" * 64), tmp_path, http=client(BODY))
    assert not list(tmp_path.iterdir())


def test_download_refuses_a_wrong_size(tmp_path):
    with pytest.raises(update.UpdateError, match="bytes"):
        update.download(make_release(size=len(BODY) + 1), tmp_path, http=client(BODY))


def test_download_reports_an_http_error(tmp_path):
    with pytest.raises(update.UpdateError, match="404"):
        update.download(make_release(), tmp_path, http=client(b"missing", status=404))


def test_download_reports_progress(tmp_path):
    seen: list[tuple[int, int]] = []
    update.download(make_release(), tmp_path, http=client(BODY),
                    progress=lambda done, total: seen.append((done, total)))
    assert seen[-1] == (len(BODY), len(BODY))


def uv_tool(monkeypatch, tmp_path):
    env = tmp_path / "tools/romm-shelf"
    env.mkdir(parents=True)
    (env / "uv-receipt.toml").write_text("[tool]\n")
    monkeypatch.setattr(update.sys, "prefix", str(env))
    monkeypatch.setattr(update, "uv", lambda: tmp_path / "bin/uv")
    return env


def test_install_hands_the_verified_wheel_to_uv(monkeypatch, tmp_path):
    uv_tool(monkeypatch, tmp_path)
    ran = []

    def run(command, **kwargs):
        ran.append((command, open(command[-1], "rb").read()))
        return subprocess.CompletedProcess(command, 0, "", "")

    update.install(make_release(), http=client(BODY), run=run)

    command, wheel = ran[0]
    assert command[:4] == [str(tmp_path / "bin/uv"), "tool", "install", "--force"]
    assert command[-1].endswith("romm_shelf-0.2.0-py3-none-any.whl")
    assert wheel == BODY


def test_install_never_runs_uv_on_a_bad_download(monkeypatch, tmp_path):
    uv_tool(monkeypatch, tmp_path)
    ran = []
    with pytest.raises(update.UpdateError, match="SHA-256"):
        update.install(make_release(sha256="0" * 64), http=client(BODY),
                       run=lambda command, **kw: ran.append(command))
    assert ran == []


def test_install_reports_uv_failing(monkeypatch, tmp_path):
    uv_tool(monkeypatch, tmp_path)
    with pytest.raises(update.UpdateError, match="no Python"):
        update.install(make_release(), http=client(BODY),
                       run=lambda command, **kw: subprocess.CompletedProcess(command, 2, "", "no Python"))


def test_status_says_a_uv_tool_install_can_update(monkeypatch, tmp_path):
    env = uv_tool(monkeypatch, tmp_path)
    monkeypatch.setattr(update, "remote", lambda http=None: make_release())

    state = update.status()

    assert state["available"] == "0.2.0"
    assert state["can_update"] is True
    assert state["destination"] == str(env)


def test_status_from_a_checkout_says_how_to_update(monkeypatch, tmp_path):
    monkeypatch.setattr(update.sys, "prefix", str(tmp_path))
    monkeypatch.setattr(update, "remote", lambda http=None: make_release())

    state = update.status()

    assert state["can_update"] is False
    assert state["destination"] is None
    assert "nix profile upgrade" in state["note"]
