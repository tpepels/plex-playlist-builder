"""Unprivileged, transactional yt-dlp/spotDL runtime updates.

Only the queue worker installs and activates releases between jobs. CLI
launchers hold a shared lease for their entire lifetime, including probes
and cookie checks; activation/pruning take an exclusive nonblocking lease.
The image tools are an immutable fallback. No privileged PATH is modified.
"""
from __future__ import annotations

import contextlib
import fcntl
import importlib.metadata
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from urllib.request import urlopen

from packaging.specifiers import SpecifierSet
from packaging.version import Version, InvalidVersion

from process_lifecycle import stop_process

INDEX = "https://pypi.org/pypi/yt-dlp/json"
TOOLS = ("yt-dlp", "spotdl")
BASE = Path("/usr/local/bin")
LAUNCHERS = Path("/opt/downloader-tools/bin")
SIX_HOURS = 21600
RELEASE = re.compile(r"release-[0-9a-f]{32}\Z")


def atomic_manifest(root, data):
    fd, path = tempfile.mkstemp(prefix=".manifest-", dir=root)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            json.dump(data, output, allow_nan=False)
            output.flush()
            os.fsync(output.fileno())
        os.replace(path, root / "manifest.json")
        fd = os.open(root, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        Path(path).unlink(missing_ok=True)


def manifest(root):
    try:
        value = json.loads((root / "manifest.json").read_text())
        if not isinstance(value, dict):
            return {}
        for field in ("active", "previous"):
            item = value.get(field)
            if item is not None and (not isinstance(item, dict) or
                    not RELEASE.fullmatch(str(item.get("directory", ""))) or
                    not isinstance(item.get("version"), str) or
                    not isinstance(item.get("abi"), str)):
                return {}
        return value
    except (OSError, ValueError, TypeError):
        return {}


@contextlib.contextmanager
def exclusive(root):
    with (root / "runtime.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def executable(root, record, tool, abi):
    if record and record["abi"] == abi:
        path = root / record["directory"] / "bin" / tool
        if path.is_file() and os.access(path, os.X_OK):
            return path
    return BASE / tool


def launch(tool, args):
    """Exec, retaining the lease FD so signals target the real downloader."""
    if tool not in TOOLS:
        raise SystemExit("Unknown downloader tool")
    root = os.environ.get("YTDLP_RUNTIME_ROOT")
    # Never execute a writable environment as root, even via docker exec.
    if not root or os.geteuid() == 0:
        os.execv(str(BASE / tool), [str(BASE / tool), *args])
    root = Path(root)
    try:
        fd = os.open(root / "runtime.lock", os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        os.execv(str(BASE / tool), [str(BASE / tool), *args])
    fcntl.flock(fd, fcntl.LOCK_SH)
    os.set_inheritable(fd, True)
    path = executable(root, manifest(root).get("active"), tool,
                      os.environ.get("YTDLP_RUNTIME_ABI", ""))
    os.execv(str(path), [str(path), *args])


def latest_version(channel):
    with urlopen(INDEX, timeout=15) as response:
        raw = response.read(8 * 1024 * 1024 + 1)
    if len(raw) > 8 * 1024 * 1024:
        raise ValueError("Package index response exceeds limit")
    versions = []
    for name, artifacts in json.loads(raw)["releases"].items():
        try:
            version = Version(name)
            if channel == "stable" and version.is_prerelease:
                continue
            if any(not item.get("yanked") and
                   SpecifierSet(item.get("requires_python") or "").contains(
                       ".".join(map(str, sys.version_info[:3])))
                   for item in artifacts):
                versions.append(version)
        except (ValueError, InvalidVersion):
            continue
    if not versions:
        raise ValueError("No compatible yt-dlp release in package index")
    return str(max(versions))


def run_checked(command, timeout=120):
    env = {key: val for key, val in os.environ.items()
           if key not in ("PYTHONPATH", "PYTHONHOME")}
    process = subprocess.Popen([str(v) for v in command], stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, text=True, env=env,
                               start_new_session=True)
    try:
        output, _ = process.communicate(timeout=timeout)
        if process.returncode:
            raise RuntimeError("Tool validation/install exited with code "
                               + str(process.returncode))
        return output.strip()
    finally:
        stop_process(process)


class RuntimeUpdater:
    def __init__(self, root, *, enabled, channel="stable", clock=time.monotonic):
        self.root = Path(root)
        self.enabled = bool(enabled and os.geteuid() != 0)
        self.channel = channel if channel in ("stable", "nightly") else "stable"
        self.clock = clock
        self.next_check = 0
        self.pending_rollback = None
        self.state_lock = threading.Lock()
        self.info = {"enabled": self.enabled, "channel": self.channel,
                     "status": "waiting" if self.enabled else "disabled",
                     "last_check": None, "detail": ""}
        self.abi = ""
        self.base_version = "unavailable"
        if self.enabled:
            try:
                self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
                self.base_version = importlib.metadata.version("yt-dlp")
                self.spotdl = importlib.metadata.version("spotdl")
                self.bgutil = importlib.metadata.version("bgutil-ytdlp-pot-provider")
                self.abi = f"{sys.version_info.major}.{sys.version_info.minor}:{self.spotdl}:{self.bgutil}:{self.base_version}"
                os.environ["YTDLP_RUNTIME_ROOT"] = str(self.root)
                os.environ["YTDLP_RUNTIME_ABI"] = self.abi
                os.environ["PATH"] = str(LAUNCHERS) + os.pathsep + os.environ["PATH"]
            except (OSError, KeyError, importlib.metadata.PackageNotFoundError):
                self.enabled = False
                self.set_info(enabled=False, status="error",
                              detail="Runtime storage or image dependencies unavailable.")

    def set_info(self, **values):
        with self.state_lock:
            self.info.update(values)

    def status(self):
        with self.state_lock:
            result = dict(self.info)
        data = manifest(self.root) if self.enabled else {}
        active = data.get("active")
        previous = data.get("previous")
        result.update(version=(active["version"] if active and
                      executable(self.root, active, "yt-dlp", self.abi) != BASE / "yt-dlp"
                      else self.base_version),
                      previous_version=(previous["version"] if previous and
                      previous["abi"] == self.abi else self.base_version),
                      activated_at=data.get("activated_at"))
        return result

    def validate(self, record):
        root = self.root / record["directory"]
        python = root / "bin/python"
        run_checked([python, "-m", "pip", "check"], 30)
        versions = run_checked([python, "-c",
            "import importlib.metadata as m; import yt_dlp, yt_dlp_ejs, spotdl; "
            "print(m.version('yt-dlp')); print(m.version('spotdl')); "
            "print(m.version('bgutil-ytdlp-pot-provider'))"], 30).splitlines()
        if len(versions) < 3 or Version(versions[-3]) != Version(record["version"]) or (
                versions[-2:] != [self.spotdl, self.bgutil]):
            raise RuntimeError("Incompatible downloader dependency versions")
        if Version(run_checked([root / "bin/yt-dlp", "--version"], 15)) != Version(record["version"]):
            raise RuntimeError("yt-dlp executable version mismatch")
        if run_checked([root / "bin/spotdl", "--version"], 30).splitlines()[-1] != self.spotdl:
            raise RuntimeError("spotDL executable version mismatch")

    def install(self, record):
        root = self.root / record["directory"]
        run_checked([sys.executable, "-m", "venv", root], 60)
        run_checked([root / "bin/python", "-m", "pip", "--isolated",
            "--disable-pip-version-check", "install", "--no-input",
            "--no-cache-dir", "--index-url", "https://pypi.org/simple",
            f"yt-dlp[default,curl-cffi]=={record['version']}",
            f"spotdl=={self.spotdl}", f"bgutil-ytdlp-pot-provider=={self.bgutil}"], 300)
        self.validate(record)

    def prune(self, data):
        keep = {record["directory"] for record in
                (data.get("active"), data.get("previous")) if record}
        for path in self.root.glob("release-*"):
            if RELEASE.fullmatch(path.name) and path.name not in keep and not path.is_symlink():
                shutil.rmtree(path, ignore_errors=True)

    def rollback(self, reason):
        if not self.enabled:
            return False
        self.pending_rollback = reason
        try:
            data = manifest(self.root)
            current = data.get("active")
            if not current or current["abi"] != self.abi:
                self.pending_rollback = None
                return False
            previous = data.get("previous")
            if previous and previous["abi"] == self.abi:
                try:
                    self.validate(previous)
                except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                    previous = None
            else:
                previous = None
            with exclusive(self.root):
                data.update(active=previous, previous=None,
                            rejected=current["version"], probation=False)
                atomic_manifest(self.root, data)
                self.prune(data)
            self.pending_rollback = None
            self.set_info(status="rolled_back", detail=reason)
            return True
        except (OSError, ValueError):
            self.set_info(status="error", detail="Rollback deferred; runtime busy or storage unavailable.")
            return False

    def note_job(self, *, success, solver_failed):
        """A new runtime remains on probation until a real successful job."""
        if (not self.enabled or self.pending_rollback or
                not manifest(self.root).get("probation")):
            return
        if solver_failed:
            self.rollback("New extractor failed its JavaScript solver; previous runtime restored.")
        elif success:
            try:
                with exclusive(self.root):
                    data = manifest(self.root)
                    data["probation"] = False
                    atomic_manifest(self.root, data)
            except OSError:
                pass

    def check_if_due(self):
        if not self.enabled:
            return
        if self.pending_rollback:
            self.rollback(self.pending_rollback)
            return
        if self.clock() < self.next_check:
            return
        self.next_check = self.clock() + SIX_HOURS
        self.set_info(status="checking", detail="", last_check=time.time())
        record = None
        try:
            data = manifest(self.root)
            active = data.get("active")
            if active and active["abi"] == self.abi:
                try:
                    self.validate(active)
                except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                    if not self.rollback("Installed runtime failed validation; previous runtime restored."):
                        return
                    data = manifest(self.root)
                    active = data.get("active")
            current = Version(active["version"] if active and active["abi"] == self.abi
                              else self.base_version)
            target = latest_version(self.channel)
            # A stable channel switch may intentionally replace a nightly.
            if Version(target) <= current and not (self.channel == "stable" and current.is_prerelease):
                self.set_info(status="up_to_date", detail="No newer compatible release.")
                return
            if data.get("rejected") == target and (not active or active["abi"] == self.abi):
                self.set_info(status="rolled_back", detail="Rejected release skipped until a newer version is available.")
                return
            record = {"directory": "release-" + uuid.uuid4().hex,
                      "version": target, "abi": self.abi}
            self.set_info(status="installing", detail="Preparing yt-dlp " + target)
            self.install(record)
            with exclusive(self.root):
                data = manifest(self.root)
                old = data.get("active")
                data.update(active=record, previous=old if old and old["abi"] == self.abi else None,
                            activated_at=time.time(), rejected=None, probation=True)
                atomic_manifest(self.root, data)
                self.prune(data)
            self.set_info(status="updated", detail="Validated new runtime activated.")
        except BlockingIOError:
            self.next_check = self.clock() + 60
            self.set_info(status="waiting", detail="A probe or other downloader operation is using the runtime.")
        except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError):
            self.set_info(status="error", detail="Update check/install failed; existing runtime retained.")
        finally:
            # Only remove this never-published candidate, not any active environment.
            if record and manifest(self.root).get("active") != record:
                shutil.rmtree(self.root / record["directory"], ignore_errors=True)


if __name__ == "__main__":
    launch(Path(sys.argv[0]).name, sys.argv[1:])
