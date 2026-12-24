#!/usr/bin/env python3
import argparse
import fcntl
import importlib.metadata
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any


SERVER_NAME = "autopsy_falkor_memory"
SERVER_VERSION = "0.1.0"
DEFAULT_GRAPH_NAME = "autopsy_memory"
RELATION_FIELDS = ("informed_by", "answers", "supersedes", "reverts", "depends_on", "implements", "constrains", "refines", "completes", "reopens")
AUTOPSY_CELLAR_VERSION_RE = re.compile(r"/Cellar/autopsy-memory/([^/\s]+)/")
REDISLITE_UNIX_SOCKET_RE = re.compile(r"(?:^|\s)unixsocket:([^\s]+)")
WORKER_REPLAY_SAFE_PATHS = frozenset({
    "/embed", "/rerank", "/memory/consult", "/memory/status", "/memory/health",
    "/memory/diagnostics", "/memory/repair-embedded-snapshot/plan",
    "/memory/timeline", "/memory/history", "/memory/neighbors", "/memory/snapshot",
    "/memory/graph/search", "/memory/graph/item", "/memory/remember",
})


class BridgeError(RuntimeError):
    pass


class WriteOutcomeUnknownError(BridgeError):
    """The worker may have committed a mutation before its response failed."""

    def __init__(self, path: str, message: str):
        super().__init__(
            f"Memory write outcome is unknown for {path}; the request was not replayed. "
            f"Inspect the affected memory and its history before retrying. Worker error: {message}"
        )


def app_support_dir() -> Path:
    override = os.environ.get("AUTOPSY_APP_SUPPORT_DIR")
    if override:
        return Path(override).expanduser()
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Autopsy"
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "autopsy"


DEFAULT_WORKSPACE_ROOT = str(app_support_dir() / "MemoryRoot")


def script_paths() -> dict[str, Path]:
    script = Path(__file__).resolve()
    package_dir = script.parent
    return {
        "script": script,
        "package_dir": package_dir,
        "worker": Path(os.environ.get("AUTOPSY_WORKER_SCRIPT") or package_dir / "worker.py").expanduser(),
        "tool": Path(os.environ.get("AUTOPSY_MEMORY_TOOL") or package_dir / "cli.py").expanduser(),
    }


def info_file() -> Path:
    return app_support_dir() / "CLI" / "ml-worker.json"


def lock_file() -> Path:
    return app_support_dir() / "CLI" / "ml-worker.lock"


def settings_file() -> Path:
    db_path = Path(
        os.environ.get("AUTOPSY_FALKORDB_LITE_PATH")
        or app_support_dir() / "FalkorDB" / "autopsy-memory.db"
    ).expanduser()
    return Path(str(db_path) + ".settings")


def worker_log_file() -> Path:
    return app_support_dir() / "CLI" / "mcp-worker.stderr.log"


def default_worker_environment() -> dict[str, str]:
    env = hardened_python_environment(os.environ)
    env["AUTOPSY_UNIFIED_MEMORY"] = env.get("AUTOPSY_UNIFIED_MEMORY") or "1"
    env["AUTOPSY_UNIFIED_MEMORY_ROOT"] = env.get("AUTOPSY_UNIFIED_MEMORY_ROOT") or DEFAULT_WORKSPACE_ROOT
    env["AUTOPSY_MEMORY_BACKEND"] = "falkordb"
    env["AUTOPSY_FALKORDB_ENABLED"] = "1"
    env["AUTOPSY_FALKORDB_GRAPH_NAME"] = env.get("AUTOPSY_FALKORDB_GRAPH_NAME") or DEFAULT_GRAPH_NAME
    env["AUTOPSY_EMBEDDED_DB_OWNER"] = "worker"
    if not env.get("AUTOPSY_FALKORDB_HOST") and not env.get("AUTOPSY_FALKORDB_PORT"):
        env["AUTOPSY_FALKORDB_LITE_PATH"] = env.get("AUTOPSY_FALKORDB_LITE_PATH") or str(
            app_support_dir() / "FalkorDB" / "autopsy-memory.db"
        )
    return env


def hardened_python_environment(source: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ if source is None else source)
    env.pop("PYTHONHOME", None)
    if str(env.get("AUTOPSY_ALLOW_PYTHONPATH") or "").strip().lower() not in {"1", "true", "yes", "on"}:
        env.pop("PYTHONPATH", None)
    env["PYTHONNOUSERSITE"] = "1"
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    return env


def can_import_modules(python: Path, modules: list[str]) -> bool:
    if not python.exists() or not os.access(python, os.X_OK):
        return False
    code = "; ".join(f"import {module}" for module in modules)
    result = subprocess.run(
        [str(python), "-c", code],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=hardened_python_environment(),
        timeout=20,
        check=False,
    )
    return result.returncode == 0


def python_candidates() -> list[Path]:
    candidates: list[Path] = []
    explicit_python = os.environ.get("AUTOPSY_PYTHON")
    if explicit_python:
        candidates.append(Path(explicit_python).expanduser())
    for value in (
        sys.executable,
        str(app_support_dir() / "Python" / "runtime" / "bin" / "python"),
    ):
        if value:
            candidates.append(Path(value).expanduser())
    for directory in os.environ.get("PATH", "").split(os.pathsep):
        if directory:
            candidates.append(Path(directory) / "python3")
    candidates.extend(
        [
            Path("/opt/homebrew/bin/python3"),
            Path("/usr/local/bin/python3"),
            Path("/usr/bin/python3"),
        ]
    )
    seen: set[str] = set()
    unique: list[Path] = []
    for candidate in candidates:
        key = str(candidate)
        if key not in seen:
            seen.add(key)
            unique.append(candidate)
    return unique


def resolve_worker_python() -> Path:
    required = ["redislite.falkordb_client", "falkordb", "redis"]
    for candidate in python_candidates():
        try:
            if can_import_modules(candidate, required):
                return candidate
        except Exception:
            continue
    raise BridgeError(
        "No Python runtime can import Autopsy memory dependencies "
        "(redislite.falkordb_client, falkordb, redis). "
        "Install the package with the local extra or run `autopsy doctor` for details."
    )


def read_worker_info() -> dict[str, Any] | None:
    path = info_file()
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def source_fingerprint() -> str:
    parts: list[str] = []
    paths = script_paths()
    paths["backups"] = paths["tool"].parent / "backups.py"
    paths["backup_retention"] = paths["tool"].parent / "backup_retention.py"
    for name in ("script", "worker", "tool", "backups", "backup_retention"):
        path = paths[name]
        try:
            stat = path.stat()
        except FileNotFoundError:
            parts.append(f"{name}:{path}:missing")
            continue
        parts.append(f"{name}:{path.resolve()}:{stat.st_mtime_ns}:{stat.st_size}")
    return "|".join(parts)


def worker_info_matches_current_sources(info: dict[str, Any]) -> bool:
    return str(info.get("source_fingerprint") or "") == source_fingerprint()


def health_check(info: dict[str, Any], timeout: float = 2.0) -> bool:
    base_url = str(info.get("base_url") or "")
    token = str(info.get("token") or "")
    if not base_url or not token:
        return False
    request = urllib.request.Request(
        base_url.rstrip("/") + "/health",
        headers={"x-autopsy-token": token},
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            if response.status < 200 or response.status >= 300:
                return False
            payload = json.loads(response.read().decode("utf-8"))
            return bool(payload.get("ok"))
    except Exception:
        return False


def terminate_pid(pid: Any) -> None:
    try:
        value = int(pid)
    except Exception:
        return
    if value <= 0 or value == os.getpid():
        return
    try:
        os.kill(value, signal.SIGTERM)
    except ProcessLookupError:
        return
    except PermissionError:
        return
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        try:
            os.kill(value, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    try:
        os.kill(value, signal.SIGKILL)
    except ProcessLookupError:
        return
    except PermissionError:
        return
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        try:
            os.kill(value, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)


def wait_for_pid_exit(pid: Any, *, timeout: float) -> bool:
    try:
        value = int(pid)
    except Exception:
        return True
    deadline = time.monotonic() + max(0.0, float(timeout))
    while time.monotonic() < deadline:
        try:
            os.kill(value, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        time.sleep(0.05)
    return False


def redislite_unix_socket_from_command(command: str) -> str | None:
    match = REDISLITE_UNIX_SOCKET_RE.search(str(command or ""))
    if not match:
        return None
    value = match.group(1).strip().strip("'\"")
    return value or None


def redislite_shutdown_nosave(record: dict[str, Any], *, timeout: float = 1.0) -> bool:
    socket_path = redislite_unix_socket_from_command(str(record.get("command") or ""))
    if not socket_path or not Path(socket_path).exists():
        return False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(socket_path)
            sock.sendall(b"*2\r\n$8\r\nSHUTDOWN\r\n$6\r\nNOSAVE\r\n")
            try:
                sock.recv(16)
            except OSError:
                pass
    except OSError:
        return False
    return True


def terminate_redislite_record(record: dict[str, Any]) -> dict[str, Any]:
    pid = int(record["pid"])
    if redislite_shutdown_nosave(record) and wait_for_pid_exit(pid, timeout=3):
        return {"pid": pid, "method": "shutdown_nosave"}
    terminate_pid(pid)
    return {"pid": pid, "method": "signal"}


def clear_worker_info() -> None:
    try:
        info_file().unlink()
    except FileNotFoundError:
        pass


def clear_stale_falkor_settings() -> str | None:
    path = settings_file()
    if not path.exists():
        return None
    backup = path.with_name(path.name + ".stale-" + time.strftime("%Y%m%d%H%M%S"))
    path.replace(backup)
    return str(backup)


def read_falkor_settings() -> dict[str, Any] | None:
    path = settings_file()
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    return payload if isinstance(payload, dict) else None


def terminate_falkor_runtime_from_settings() -> dict[str, Any]:
    settings = read_falkor_settings() or {}
    pidfile = str(settings.get("pidfile") or "").strip()
    unixsocket = str(settings.get("unixsocket") or "").strip()
    payload: dict[str, Any] = {
        "pidfile": pidfile or None,
        "pid": None,
        "terminated": False,
        "termination_method": None,
        "settings_backup": None,
    }
    if pidfile:
        try:
            pid_text = Path(pidfile).read_text(encoding="utf-8").strip()
            payload["pid"] = int(pid_text)
        except Exception as exc:
            payload["pid_error"] = str(exc)
        if payload.get("pid"):
            termination = terminate_redislite_record({
                "pid": payload["pid"],
                "command": f"redis-server unixsocket:{unixsocket}" if unixsocket else "redis-server",
            })
            payload["terminated"] = True
            payload["termination_method"] = termination.get("method")
    payload["settings_backup"] = clear_stale_falkor_settings()
    return payload


def process_table_rows() -> list[dict[str, Any]]:
    try:
        result = subprocess.run(
            ["ps", "-axo", "pid=,command="],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
            check=False,
        )
    except Exception:
        return []
    rows: list[dict[str, Any]] = []
    for line in result.stdout.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        pid_text, _, command = stripped.partition(" ")
        try:
            pid = int(pid_text)
        except ValueError:
            continue
        rows.append({"pid": pid, "command": command.strip()})
    return rows


def process_cwd(pid: int) -> str | None:
    try:
        result = subprocess.run(
            ["lsof", "-a", "-p", str(int(pid)), "-d", "cwd", "-Fn"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
            check=False,
        )
    except Exception:
        return None
    if result.returncode != 0:
        return None
    for line in result.stdout.splitlines():
        if line.startswith("n"):
            return line[1:]
    return None


def worker_process_records(*, info_path: Path | None = None) -> list[dict[str, Any]]:
    info_text = str(info_path.expanduser()) if info_path else ""
    records: list[dict[str, Any]] = []
    for row in process_table_rows():
        command = str(row.get("command") or "")
        if "autopsy_memory/worker.py" not in command and "autopsy_memory.worker" not in command:
            continue
        if info_text and info_text not in command:
            continue
        records.append({"pid": int(row["pid"]), "command": command})
    return records


def redislite_process_records() -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for row in process_table_rows():
        command = str(row.get("command") or "")
        if "redislite/bin/redis-server" not in command:
            continue
        if "autopsy" not in command.lower():
            continue
        pid = int(row["pid"])
        records.append({"pid": pid, "command": command, "cwd": process_cwd(pid)})
    return records


def autopsy_distribution_version() -> str | None:
    try:
        return importlib.metadata.version("autopsy-memory")
    except importlib.metadata.PackageNotFoundError:
        return None
    except Exception:
        return None


def redislite_package_version(command: str) -> str | None:
    match = AUTOPSY_CELLAR_VERSION_RE.search(command)
    return match.group(1) if match else None


def annotate_redislite_process_records(records: list[dict[str, Any]], *, current_version: str | None) -> list[dict[str, Any]]:
    annotated: list[dict[str, Any]] = []
    current_prefix = str(Path(sys.prefix).resolve())
    current_app_support = app_support_dir().expanduser().resolve()
    current_settings = read_falkor_settings() or {}
    current_unixsocket = str(current_settings.get("unixsocket") or "").strip()
    for record in records:
        command = str(record.get("command") or "")
        cwd_text = str(record.get("cwd") or "").strip()
        try:
            cwd = Path(cwd_text).expanduser().resolve() if cwd_text else None
        except Exception:
            cwd = None
        socket_match = REDISLITE_UNIX_SOCKET_RE.search(command)
        unixsocket = str(socket_match.group(1) if socket_match else "").strip()
        matches_current_database = bool(current_unixsocket and unixsocket == current_unixsocket)
        in_current_app_support = bool(cwd and (cwd == current_app_support or current_app_support in cwd.parents))
        package_version = redislite_package_version(command)
        enriched = dict(record)
        enriched["unixsocket"] = unixsocket
        enriched["current_unixsocket"] = current_unixsocket
        enriched["matches_current_database"] = matches_current_database
        enriched["package_version"] = package_version
        enriched["current_package_version"] = current_version
        enriched["stale_package_version"] = bool(package_version and current_version and package_version != current_version)
        enriched["matches_current_prefix"] = bool(current_prefix and current_prefix in command)
        enriched["current_app_support"] = str(current_app_support)
        enriched["in_current_app_support"] = in_current_app_support
        enriched["in_current_runtime_scope"] = matches_current_database or in_current_app_support
        annotated.append(enriched)
    return annotated


def redislite_keep_score(record: dict[str, Any], *, current_version: str | None) -> tuple[int, int]:
    score = 0
    if current_version and record.get("package_version") == current_version:
        score += 100
    if record.get("matches_current_prefix"):
        score += 50
    try:
        pid = int(record.get("pid"))
    except Exception:
        pid = 0
    return score, -pid


def reap_stale_redislite_processes(*, expected_max: int = 1, cleanup_current_excess: bool = False) -> dict[str, Any]:
    current_version = autopsy_distribution_version()
    before = annotate_redislite_process_records(redislite_process_records(), current_version=current_version)
    expected = max(0, int(expected_max))
    cleanup_candidates = [record for record in before if record.get("in_current_runtime_scope")]
    terminate_records = [record for record in cleanup_candidates if record.get("stale_package_version")]

    if cleanup_current_excess:
        remaining = [record for record in cleanup_candidates if not record.get("stale_package_version")]
        kept = sorted(
            remaining,
            key=lambda record: redislite_keep_score(record, current_version=current_version),
            reverse=True,
        )[:expected]
        kept_pids = {int(record["pid"]) for record in kept}
        terminate_records.extend(record for record in remaining if int(record["pid"]) not in kept_pids)

    terminated: list[int] = []
    termination_methods: list[dict[str, Any]] = []
    seen: set[int] = set()
    for record in terminate_records:
        pid = int(record["pid"])
        if pid in seen:
            continue
        seen.add(pid)
        termination = terminate_redislite_record(record)
        terminated.append(pid)
        termination_methods.append(termination)

    after = annotate_redislite_process_records(redislite_process_records(), current_version=current_version)
    return {
        "terminated": terminated,
        "termination_methods": termination_methods,
        "before_count": len(before),
        "after_count": len(after),
        "expected_max": expected,
        "cleanup_current_excess": cleanup_current_excess,
        "current_package_version": current_version,
        "records_before": before[:20],
        "records_after": after[:20],
    }


def redislite_lifecycle_payload(*, expected_max: int = 1, cleanup: bool = False) -> dict[str, Any]:
    cleanup_payload = None
    if cleanup:
        cleanup_payload = reap_stale_redislite_processes(expected_max=expected_max, cleanup_current_excess=True)
    current_version = autopsy_distribution_version()
    all_records = annotate_redislite_process_records(redislite_process_records(), current_version=current_version)
    records = [record for record in all_records if record.get("in_current_runtime_scope")]
    ignored_records = [record for record in all_records if not record.get("in_current_runtime_scope")]
    expected = max(0, int(expected_max))
    excess_count = max(0, len(records) - expected)
    return {
        "name": "redislite_processes",
        "required": True,
        "ok": excess_count == 0,
        "count": len(records),
        "expected_max": expected,
        "excess_count": excess_count,
        "current_package_version": current_version,
        "cleanup": cleanup_payload,
        "records": records[:20],
        "ignored_count": len(ignored_records),
        "ignored_records": ignored_records[:20],
    }


def reap_stale_worker_processes(*, keep_pid: int | None = None, info_path: Path | None = None) -> dict[str, Any]:
    records = worker_process_records(info_path=info_path)
    terminated: list[int] = []
    for record in records:
        pid = int(record["pid"])
        if pid == os.getpid() or (keep_pid is not None and pid == keep_pid):
            continue
        terminate_pid(pid)
        terminated.append(pid)
    return {
        "terminated": terminated,
        "records": records,
        "keep_pid": keep_pid,
        "info_file": str(info_path.expanduser()) if info_path else None,
    }


def worker_lifecycle_payload(*, cleanup: bool = False) -> dict[str, Any]:
    info = read_worker_info()
    current_pid = None
    if isinstance(info, dict):
        try:
            current_pid = int(info.get("pid"))
        except Exception:
            current_pid = None
    current_matches = bool(info and worker_info_matches_current_sources(info))
    current_healthy = bool(info and current_matches and health_check(info))
    same_info_records = worker_process_records(info_path=info_file())
    all_records = worker_process_records()
    stale_same_info = [
        record for record in same_info_records
        if current_pid is None or int(record["pid"]) != current_pid
    ]
    stale_all = [
        record for record in all_records
        if current_pid is None or int(record["pid"]) != current_pid
    ]
    cleanup_payload = None
    if cleanup:
        cleanup_payload = reap_stale_worker_processes(keep_pid=current_pid if current_healthy else None, info_path=info_file())
    lifecycle_ok = (not info or (current_matches and current_healthy)) and not stale_same_info
    return {
        "name": "resident_worker",
        "required": False,
        "ok": lifecycle_ok,
        "current": {
            "present": bool(info),
            "pid": current_pid,
            "matches_current_sources": current_matches,
            "healthy": current_healthy,
            "info_file": str(info_file()),
        },
        "stale_same_info_count": len(stale_same_info),
        "stale_worker_count": len(stale_all),
        "stale_same_info": stale_same_info,
        "stale_workers": stale_all[:20],
        "cleanup": cleanup_payload,
    }


def start_worker_locked() -> dict[str, Any]:
    existing = read_worker_info()
    if existing and worker_info_matches_current_sources(existing) and health_check(existing):
        try:
            reap_stale_worker_processes(keep_pid=int(existing.get("pid")), info_path=info_file())
            reap_stale_redislite_processes(expected_max=1, cleanup_current_excess=False)
        except Exception:
            pass
        return existing

    if existing:
        try:
            reap_stale_redislite_processes(expected_max=0, cleanup_current_excess=True)
        except Exception:
            pass
        terminate_falkor_runtime_from_settings()
        terminate_pid(existing.get("pid"))
        clear_worker_info()
    reap_stale_worker_processes(info_path=info_file())
    reap_stale_redislite_processes(expected_max=0, cleanup_current_excess=True)

    paths = script_paths()
    if not paths["worker"].exists():
        raise BridgeError(f"Autopsy worker script not found: {paths['worker']}")
    if not paths["tool"].exists():
        raise BridgeError(f"Autopsy memory tool not found: {paths['tool']}")

    info_file().parent.mkdir(parents=True, exist_ok=True)
    worker_log_file().parent.mkdir(parents=True, exist_ok=True)
    python = resolve_worker_python()
    token = uuid.uuid4().hex.upper()
    env = default_worker_environment()
    stderr = worker_log_file().open("ab")
    stdout = subprocess.DEVNULL
    subprocess.Popen(
        [
            str(python),
            str(paths["worker"]),
            "--token",
            token,
            "--info-file",
            str(info_file()),
            "--source-fingerprint",
            source_fingerprint(),
        ],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=stdout,
        stderr=stderr,
        start_new_session=True,
    )

    deadline = time.monotonic() + 12
    last_info: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        last_info = read_worker_info()
        if last_info and last_info.get("token") == token and health_check(last_info):
            return last_info
        time.sleep(0.1)

    if last_info:
        terminate_pid(last_info.get("pid"))
    clear_worker_info()
    raise BridgeError(f"Autopsy worker did not become healthy. See {worker_log_file()}")


def ensure_worker() -> dict[str, Any]:
    info = read_worker_info()
    if info and worker_info_matches_current_sources(info) and health_check(info):
        return info

    lock_file().parent.mkdir(parents=True, exist_ok=True)
    with lock_file().open("a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            return start_worker_locked()
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def worker_request(path: str, payload: dict[str, Any], retry_on_stale_socket: bool = True) -> dict[str, Any]:
    info = ensure_worker()
    base_url = str(info["base_url"]).rstrip("/")
    token = str(info["token"])
    data = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        base_url + path,
        data=data,
        headers={
            "content-type": "application/json",
            "x-autopsy-token": token,
        },
        method="POST",
    )
    replay_safe = path in WORKER_REPLAY_SAFE_PATHS
    try:
        with urllib.request.urlopen(request, timeout=180) as response:
            body = response.read().decode("utf-8")
            result = json.loads(body) if body else {}
            if not isinstance(result, dict) or (not body and not replay_safe):
                raise ValueError("worker response must contain a JSON object")
            return result
    except urllib.error.HTTPError as error:
        body = error.read().decode("utf-8", errors="replace")
        try:
            error_payload = json.loads(body)
            message = str(error_payload.get("error") or body)
        except Exception:
            message = body
        if not replay_safe and error.code >= 500:
            raise WriteOutcomeUnknownError(path, message) from error
        if replay_safe and retry_on_stale_socket and is_stale_falkor_socket_error(message):
            recover_stale_falkor_socket(info)
            return worker_request(path, payload, retry_on_stale_socket=False)
        if replay_safe and retry_on_stale_socket and is_stale_worker_route_error(message):
            terminate_pid(info.get("pid"))
            clear_worker_info()
            return worker_request(path, payload, retry_on_stale_socket=False)
        raise BridgeError(message)
    except (urllib.error.URLError, OSError) as error:
        if not replay_safe:
            # Leave the worker running: it may still be completing the write.
            raise WriteOutcomeUnknownError(path, str(error)) from error
        if retry_on_stale_socket:
            terminate_pid(info.get("pid"))
            clear_worker_info()
            return worker_request(path, payload, retry_on_stale_socket=False)
        raise BridgeError(str(error))
    except (ValueError, UnicodeError) as error:
        if not replay_safe:
            raise WriteOutcomeUnknownError(path, str(error)) from error
        raise BridgeError(f"Invalid worker response: {error}") from error


def payload_for_retry(_path: str, request: urllib.request.Request) -> dict[str, Any]:
    data = request.data or b"{}"
    return json.loads(data.decode("utf-8"))


def is_stale_falkor_socket_error(message: str) -> bool:
    lowered = message.lower()
    return "redis.socket" in lowered and (
        "connection refused" in lowered
        or "no such file" in lowered
        or "error 2 connecting" in lowered
        or "stale" in lowered
    )


def is_stale_worker_route_error(message: str) -> bool:
    lowered = message.strip().lower()
    return (
        lowered == "not found"
        or "404" in lowered
        or "attempted relative import with no known parent package" in lowered
    )


def recover_stale_falkor_socket(info: dict[str, Any]) -> None:
    runtime_cleanup = terminate_falkor_runtime_from_settings()
    terminate_pid(info.get("pid"))
    clear_worker_info()
    backup = runtime_cleanup.get("settings_backup")
    if backup:
        log_diagnostic(f"Backed up stale Falkor settings to {backup}")


def log_diagnostic(message: str) -> None:
    print(f"{SERVER_NAME}: {message}", file=sys.stderr, flush=True)


def workspace_root(arguments: dict[str, Any]) -> str:
    value = arguments.get("workspace") or os.environ.get("AUTOPSY_UNIFIED_MEMORY_ROOT") or DEFAULT_WORKSPACE_ROOT
    return str(Path(str(value)).expanduser())


def cwd_for(arguments: dict[str, Any], workspace: str) -> str:
    value = arguments.get("cwd") or workspace
    return str(Path(str(value)).expanduser())


def int_argument(arguments: dict[str, Any], name: str, default: int) -> int:
    value = arguments.get(name)
    if value is None or value == "":
        return default
    return int(value)


def list_argument(arguments: dict[str, Any], name: str) -> list[Any]:
    value = arguments.get(name)
    if value is None or value == "":
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    return [value]


def metadata_argument(arguments: dict[str, Any]) -> Any:
    if "metadata" not in arguments:
        return []
    value = arguments.get("metadata")
    if value is None or value == "":
        return []
    if isinstance(value, dict):
        return value
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    return [value]


def filter_json_argument(arguments: dict[str, Any]) -> Any:
    if "filter_json" in arguments:
        value = arguments.get("filter_json")
    elif "filter" in arguments:
        value = arguments.get("filter")
    else:
        return None
    if value is None or value == "":
        return None
    return value


def entity_scope_arguments(arguments: dict[str, Any]) -> list[Any]:
    scopes: list[Any] = []
    for field in ("entity_scopes", "entity_scope"):
        if arguments.get(field):
            scopes.extend(list_argument(arguments, field))
    for argument_name, scope_type in (
        ("user_id", "user"),
        ("agent_id", "agent"),
        ("app_id", "app"),
        ("run_id", "run"),
        ("group_id", "group"),
    ):
        if arguments.get(argument_name):
            scopes.extend(f"{scope_type}:{value}" for value in list_argument(arguments, argument_name))
    return scopes


def base_payload(arguments: dict[str, Any]) -> dict[str, Any]:
    workspace = workspace_root(arguments)
    return {
        "tool_path": str(script_paths()["tool"]),
        "workspace": workspace,
        "cwd": cwd_for(arguments, workspace),
    }


def request_payload(arguments: dict[str, Any], request: dict[str, Any]) -> dict[str, Any]:
    payload = base_payload(arguments)
    payload["request"] = request
    return payload


# Who is calling, for usage analytics (see autopsy_memory.usage): hosts such as
# ContextOS set AUTOPSY_CLIENT_* on the MCP server they start for each agent.
CALLER_ENVIRONMENT = (
    ("client", "AUTOPSY_CLIENT"),
    ("session", "AUTOPSY_CLIENT_SESSION"),
    ("thread", "AUTOPSY_CLIENT_THREAD"),
    ("role", "AUTOPSY_CLIENT_ROLE"),
    ("area", "AUTOPSY_CLIENT_AREA"),
)


def caller_project() -> str:
    """The project the agent works in: this server runs in its folder. Same answer as
    autopsy_memory.usage.project_of (this bridge runs without the package)."""
    explicit = str(os.environ.get("AUTOPSY_CLIENT_PROJECT") or "").strip()
    if explicit:
        return explicit
    try:
        here, home = Path.cwd(), Path.home()
        for parent in (here, *here.parents):
            if parent == home or parent == parent.parent:
                break
            marker = parent / ".git"
            if marker.is_dir():
                return parent.name
            if marker.is_file():
                target = marker.read_text(encoding="utf-8").partition("gitdir:")[2].strip()
                main, inside, _rest = target.partition("/.git/worktrees/")
                return Path(main).name if inside else parent.name
        return "" if here in (home, Path(here.anchor)) else here.name
    except OSError:
        return ""


def caller_request_fields() -> dict[str, str]:
    fields = {field: str(os.environ.get(name) or "").strip() for field, name in CALLER_ENVIRONMENT}
    if not fields["session"] and os.environ.get("CLAUDE_CODE_SESSION_ID"):
        fields["session"] = f"claude-session:{os.environ['CLAUDE_CODE_SESSION_ID'].strip()}"
    if not fields["thread"]:
        fields["thread"] = str(os.environ.get("CONTEXTOS_THREAD") or "").strip()
    fields["caller_project"] = caller_project()
    fields["surface"] = "mcp"
    return {key: value for key, value in fields.items() if value}


def with_caller(request: dict[str, Any]) -> dict[str, Any]:
    """``request`` plus the caller fields the worker logs usage events with."""
    return {**caller_request_fields(), **request}



def tool_status(arguments: dict[str, Any]) -> dict[str, Any]:
    request = {
        "limit": int(arguments.get("limit") or 8),
        "section_limit": int(arguments.get("section_limit") or 4),
        "recent_days": int(arguments.get("recent_days") or 14),
    }
    for key in ("scope", "repo", "repository_root_path"):
        if arguments.get(key):
            request[key] = str(arguments[key])
    if arguments.get("thread_id"):
        request["thread_id"] = str(arguments["thread_id"])
    if arguments.get("as_of"):
        request["as_of"] = str(arguments["as_of"])
    return worker_request("/memory/status", request_payload(arguments, request))


def tool_health(arguments: dict[str, Any]) -> dict[str, Any]:
    request: dict[str, Any] = {}
    if arguments.get("repo"):
        request["repo"] = str(arguments["repo"])
    if arguments.get("repository_root_path"):
        request["repository_root_path"] = str(arguments["repository_root_path"])
    return worker_request("/memory/health", request_payload(arguments, request))


def tool_diagnostics(arguments: dict[str, Any]) -> dict[str, Any]:
    log = str(arguments.get("log") or "all").strip().lower().replace("_", "-")
    if log not in {"all", "memory-guard", "memory-relations"}:
        raise BridgeError("log must be all, memory-guard, or memory-relations")
    request = {
        "log": log,
        "limit": int_argument(arguments, "limit", 10),
    }
    return worker_request("/memory/diagnostics", request_payload(arguments, request))


def tool_repair_embedded_snapshot_plan(arguments: dict[str, Any]) -> dict[str, Any]:
    if arguments.get("restore_backup") and arguments.get("restore_latest_backup"):
        raise BridgeError("restore_backup and restore_latest_backup are mutually exclusive")
    request: dict[str, Any] = {
        "backup_limit": int_argument(arguments, "backup_limit", 5),
    }
    if arguments.get("lite_path"):
        request["lite_path"] = str(arguments["lite_path"])
    if arguments.get("restore_backup"):
        request["restore_backup"] = str(arguments["restore_backup"])
    if arguments.get("restore_latest_backup"):
        request["restore_latest_backup"] = bool(arguments.get("restore_latest_backup"))
    if arguments.get("include_operational"):
        request["include_operational"] = bool(arguments.get("include_operational"))
    return worker_request("/memory/repair-embedded-snapshot/plan", request_payload(arguments, request))


def tool_consult(arguments: dict[str, Any]) -> dict[str, Any]:
    query = str(arguments.get("query") or "").strip()
    if not query:
        raise BridgeError("query is required")
    route = str(arguments.get("route") or "auto").strip().lower()
    if route not in {"auto", "status", "lexical", "hybrid"}:
        route = "auto"
    request = {
        "query": query,
        "current_only": bool(arguments.get("current_only", True)),
        "limit": int_argument(arguments, "limit", 8),
        "inspect_limit": int_argument(arguments, "inspect_limit", 3),
        "route": route,
        "scope": str(arguments.get("scope") or "system"),
    }
    if arguments.get("repo"):
        request["repo"] = str(arguments["repo"])
    if arguments.get("repository_root_path"):
        request["repository_root_path"] = str(arguments["repository_root_path"])
    if arguments.get("kinds"):
        request["kinds"] = list(arguments.get("kinds") or [])
    elif arguments.get("kind"):
        request["kinds"] = list(arguments.get("kind") if isinstance(arguments.get("kind"), list) else [arguments.get("kind")])
    if arguments.get("memory_types"):
        request["memory_types"] = list_argument(arguments, "memory_types")
    elif arguments.get("memory_type"):
        request["memory_types"] = list_argument(arguments, "memory_type")
    if arguments.get("tags"):
        request["tags"] = list_argument(arguments, "tags")
    elif arguments.get("tag"):
        request["tags"] = list_argument(arguments, "tag")
    if arguments.get("namespaces"):
        request["namespaces"] = list_argument(arguments, "namespaces")
    elif arguments.get("namespace"):
        request["namespaces"] = list_argument(arguments, "namespace")
    entity_scopes = entity_scope_arguments(arguments)
    if entity_scopes:
        request["entity_scopes"] = entity_scopes
    if "metadata" in arguments:
        request["metadata"] = metadata_argument(arguments)
    if "filter_json" in arguments or "filter" in arguments:
        request["filter_json"] = filter_json_argument(arguments)
    if "min_fact_rating" in arguments:
        request["min_fact_rating"] = arguments.get("min_fact_rating")
    if arguments.get("thread_id"):
        request["thread_id"] = str(arguments["thread_id"])
    if arguments.get("as_of"):
        request["as_of"] = str(arguments["as_of"])
    payload = worker_request("/memory/consult", request_payload(arguments, with_caller(request)))
    return payload


def tool_remember(arguments: dict[str, Any]) -> Any:
    fields = ("query", "limit", "project", "exclude_session", "exclude_keys", "min_similarity", "min_usefulness")
    request = {key: arguments[key] for key in fields if key in arguments}
    payload = worker_request("/memory/remember", request_payload(arguments, with_caller({**request, "format": "text"})))
    text = payload.get("text")
    return f"{text}\nrecall_id: {payload['recall_id']}" if text and payload.get("recall_id") else text or payload


def tool_item(arguments: dict[str, Any]) -> Any:
    stable_key = str(arguments.get("stable_key") or "").strip()
    if not stable_key:
        raise BridgeError("stable_key is required")
    payload = worker_request("/memory/graph/item", request_payload(arguments, with_caller({"stable_key": stable_key})))
    return payload if arguments.get("verbose") else item_text(payload)


def item_text(payload: dict[str, Any]) -> Any:
    """One memory as an agent reads it. Replies that aren't a plain item (blocked, missing) stay whole."""
    item = payload.get("item") if isinstance(payload, dict) else None
    if not isinstance(item, dict) or not item.get("content"):
        return payload
    metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
    kind = {"timeline_event": "conversation", "timeline": "conversation", "memory_note": "note"}.get(
        str(item.get("kind") or ""), str(item.get("kind") or "memory").replace("_", " "))
    created = str(metadata.get("started") or item.get("createdAt") or item.get("created_at") or "")
    head = [kind, str(metadata.get("session_title") or ""), str(metadata.get("project") or metadata.get("area") or ""), created[:16].replace("T", " ")]
    lines = [str(item.get("title") or ""), " · ".join(part for part in head if part)]
    expired = str(item.get("expiredAt") or item.get("expired_at") or "")
    if expired:
        lines.append(f"Expired {expired[:16]}: {item.get('expirationReason') or item.get('expiration_reason') or 'no reason given'}")
    lines += ["", str(item["content"])]
    files = metadata.get("files") or []
    if files:
        lines += ["", "Files: " + ", ".join(str(path) for path in files)]
    for relation in item.get("relations") or []:
        if isinstance(relation, dict):
            target = relation.get("relatedStableKey") or relation.get("related_stable_key") or relation.get("stable_key") or ""
            name = relation.get("relatedTitle") or relation.get("related_title") or relation.get("label") or ""
            lines.append(f"{relation.get('direction') or ''} {relation.get('relation') or 'related to'}: {name} [{target}]".strip())
    if item.get("transcript"):
        lines += ["", f"Every step of it: {item['transcript']}"]
    return "\n".join(lines)


def tool_timeline(arguments: dict[str, Any]) -> dict[str, Any]:
    stable_key = str(arguments.get("stable_key") or "").strip()
    if not stable_key:
        raise BridgeError("stable_key is required")
    request = {"stable_key": stable_key}
    if arguments.get("as_of"):
        request["as_of"] = str(arguments["as_of"])
    return worker_request("/memory/timeline", request_payload(arguments, request))


def tool_history(arguments: dict[str, Any]) -> dict[str, Any]:
    stable_key = str(arguments.get("stable_key") or "").strip()
    if not stable_key:
        raise BridgeError("stable_key is required")
    request = {
        "stable_key": stable_key,
        "limit": int(arguments.get("limit") or 50),
    }
    return worker_request("/memory/history", request_payload(arguments, request))


def tool_neighbors(arguments: dict[str, Any]) -> dict[str, Any]:
    stable_key = str(arguments.get("stable_key") or "").strip()
    if not stable_key:
        raise BridgeError("stable_key is required")
    request = {
        "stable_key": stable_key,
        "relation_limit": int(arguments.get("relation_limit") or 12),
    }
    if "min_fact_rating" in arguments:
        request["min_fact_rating"] = arguments.get("min_fact_rating")
    return worker_request("/memory/neighbors", request_payload(arguments, request))


def tool_observe(arguments: dict[str, Any]) -> dict[str, Any]:
    stable_key = str(arguments.get("stable_key") or "").strip()
    if not stable_key:
        raise BridgeError("stable_key is required")
    request = {
        "stable_key": stable_key,
        "limit": int(arguments.get("limit") or 5),
        "write": bool(arguments.get("write")),
        "write_if_stale": bool(arguments.get("write_if_stale")),
    }
    if "min_fact_rating" in arguments:
        request["min_fact_rating"] = arguments.get("min_fact_rating")
    if arguments.get("title"):
        request["title"] = str(arguments["title"])
    return worker_request("/memory/observe", request_payload(arguments, request))


def tool_consolidate_session(arguments: dict[str, Any]) -> dict[str, Any]:
    stable_key = str(arguments.get("stable_key") or "").strip()
    if not stable_key:
        raise BridgeError("stable_key is required")
    kind = str(arguments.get("kind") or "memory_note").strip()
    if kind not in KIND_ENUM:
        raise BridgeError(f"kind must be one of: {', '.join(KIND_ENUM)}")
    request = {
        "stable_key": stable_key,
        "kind": kind,
        "title": str(arguments.get("title") or ""),
        "max_events": int_argument(arguments, "max_events", 80),
        "write": bool(arguments.get("write")),
    }
    return worker_request("/memory/consolidate-session", request_payload(arguments, request))


def tool_import_session(arguments: dict[str, Any]) -> dict[str, Any]:
    path = str(arguments.get("path") or "").strip()
    if not path:
        raise BridgeError("path is required")
    request = {
        "path": path,
        "title": str(arguments.get("title") or ""),
        "source": str(arguments.get("source") or "agent-jsonl"),
        "max_events": int_argument(arguments, "max_events", 200),
        "dry_run": bool(arguments.get("dry_run", True)),
    }
    if arguments.get("repo"):
        request["repo"] = str(arguments["repo"])
    if arguments.get("repository_root_path"):
        request["repository_root_path"] = str(arguments["repository_root_path"])
    return worker_request("/memory/import-session", request_payload(arguments, request))


FEEDBACK_RATINGS = ("useful", "not-useful", "neutral")


def tool_feedback(arguments: dict[str, Any]) -> dict[str, Any]:
    """Rate one memory (stable_key, rating, note) or several (items) in one call."""
    raw_items = arguments.get("items")
    shared_reason = str(arguments.get("reason") or arguments.get("note") or "").strip()
    shared_rating = str(arguments.get("rating") or "").strip().lower()
    entries: list[dict[str, Any]] = []
    if isinstance(raw_items, list) and raw_items:
        entries = [entry for entry in raw_items if isinstance(entry, dict)]
    if arguments.get("stable_key"):
        entries.insert(0, {"stable_key": arguments.get("stable_key")})
    items = []
    for entry in entries:
        stable_key = str(entry.get("stable_key") or entry.get("key") or "").strip()
        if not stable_key:
            continue
        rating = str(entry.get("rating") or shared_rating).strip().lower()
        if not rating:
            raise BridgeError(f"rating is required for {stable_key}")
        if rating not in FEEDBACK_RATINGS:
            raise BridgeError("rating must be useful, not-useful, or neutral")
        item = {"stable_key": stable_key, "rating": rating}
        reason = str(entry.get("reason") or entry.get("note") or shared_reason).strip()
        if reason:
            item["reason"] = reason
        items.append(item)
    if not items:
        raise BridgeError("stable_key is required")
    request: dict[str, Any] = {"source": str(arguments.get("source") or "mcp")}
    if len(items) == 1:
        request["stable_key"] = items[0]["stable_key"]
        request["rating"] = items[0]["rating"]
        if items[0].get("reason"):
            request["note"] = items[0]["reason"]
    else:
        request["items"] = items
    if arguments.get("recall_id"):
        request["recall_id"] = str(arguments["recall_id"])
    return worker_request("/memory/feedback", request_payload(arguments, with_caller(request)))


def tool_snapshot(arguments: dict[str, Any]) -> dict[str, Any]:
    stable_key = str(arguments.get("stable_key") or "").strip()
    if not stable_key:
        raise BridgeError("stable_key is required")
    request = {
        "stable_key": stable_key,
        "limit": int_argument(arguments, "limit", 20),
    }
    return worker_request("/memory/snapshot", request_payload(arguments, request))


def tool_expire_item(arguments: dict[str, Any]) -> dict[str, Any]:
    stable_key = str(arguments.get("stable_key") or "").strip()
    if not stable_key:
        raise BridgeError("stable_key is required")
    request = {
        "stable_key": stable_key,
        "expires_at": str(arguments.get("expires_at") or ""),
        "reason": str(arguments.get("reason") or ""),
        "clear": bool(arguments.get("clear")),
    }
    return worker_request("/memory/expire", request_payload(arguments, request))


def tool_pin_item(arguments: dict[str, Any]) -> dict[str, Any]:
    stable_key = str(arguments.get("stable_key") or "").strip()
    if not stable_key:
        raise BridgeError("stable_key is required")
    request = {
        "stable_key": stable_key,
        "label": str(arguments.get("label") or ""),
        "reason": str(arguments.get("reason") or ""),
        "description": str(arguments.get("description") or ""),
        "clear": bool(arguments.get("clear")),
    }
    if "block_limit" in arguments and arguments.get("block_limit") is not None:
        request["block_limit"] = int_argument(arguments, "block_limit", 0)
    if "read_only" in arguments and arguments.get("read_only") is not None:
        request["read_only"] = bool(arguments.get("read_only"))
    if "shared" in arguments and arguments.get("shared") is not None:
        request["shared"] = bool(arguments.get("shared"))
    return worker_request("/memory/pin", request_payload(arguments, request))


def tool_graph_search(arguments: dict[str, Any]) -> dict[str, Any]:
    query = str(arguments.get("query") or "").strip()
    if not query:
        raise BridgeError("query is required")
    request = {
        "query": query,
        "limit": int(arguments.get("limit") or 24),
    }
    if arguments.get("kinds"):
        request["kinds"] = list_argument(arguments, "kinds")
    elif arguments.get("kind"):
        request["kinds"] = list_argument(arguments, "kind")
    if arguments.get("memory_types"):
        request["memory_types"] = list_argument(arguments, "memory_types")
    elif arguments.get("memory_type"):
        request["memory_types"] = list_argument(arguments, "memory_type")
    if arguments.get("tags"):
        request["tags"] = list_argument(arguments, "tags")
    elif arguments.get("tag"):
        request["tags"] = list_argument(arguments, "tag")
    if arguments.get("namespaces"):
        request["namespaces"] = list_argument(arguments, "namespaces")
    elif arguments.get("namespace"):
        request["namespaces"] = list_argument(arguments, "namespace")
    entity_scopes = entity_scope_arguments(arguments)
    if entity_scopes:
        request["entity_scopes"] = entity_scopes
    if "metadata" in arguments:
        request["metadata"] = metadata_argument(arguments)
    if "filter_json" in arguments or "filter" in arguments:
        request["filter_json"] = filter_json_argument(arguments)
    if "min_fact_rating" in arguments:
        request["min_fact_rating"] = arguments.get("min_fact_rating")
    if arguments.get("as_of"):
        request["as_of"] = str(arguments["as_of"])
    return worker_request("/memory/graph/search", request_payload(arguments, with_caller(request)))


def tool_create_note(arguments: dict[str, Any]) -> dict[str, Any]:
    kind = str(arguments.get("kind") or "memory_note").strip()
    title = str(arguments.get("title") or "").strip()
    content = str(arguments.get("content") or "").strip()
    if not title:
        raise BridgeError("title is required")
    if not content:
        raise BridgeError("content is required")
    request = {
        "kind": kind,
        "title": title,
        "content": content,
    }
    if arguments.get("scope"):
        request["scope"] = str(arguments["scope"])
    if arguments.get("repo"):
        request["repo"] = str(arguments["repo"])
    if arguments.get("repository_root_path"):
        request["repository_root_path"] = str(arguments["repository_root_path"])
    if arguments.get("thread_id"):
        request["thread_id"] = str(arguments["thread_id"])
    if arguments.get("tags"):
        request["tags"] = list_argument(arguments, "tags")
    elif arguments.get("tag"):
        request["tags"] = list_argument(arguments, "tag")
    if arguments.get("namespaces"):
        request["namespaces"] = list_argument(arguments, "namespaces")
    elif arguments.get("namespace"):
        request["namespaces"] = list_argument(arguments, "namespace")
    entity_scopes = entity_scope_arguments(arguments)
    if entity_scopes:
        request["entity_scopes"] = entity_scopes
    if "metadata" in arguments:
        request["metadata"] = metadata_argument(arguments)
    for field in RELATION_FIELDS:
        values = arguments.get(field)
        if values:
            request[field] = values
    for field in ("relation_valid_at", "relation_invalid_at", "relation_expires_at"):
        if arguments.get(field):
            request[field] = str(arguments[field])
    if "fact_rating" in arguments:
        request["fact_rating"] = arguments.get("fact_rating")
    if arguments.get("no_relations_ok"):
        request["no_relations_ok"] = True
    if arguments.get("allow_unsafe_memory"):
        request["allow_unsafe_memory"] = True
    payload = worker_request("/memory/graph/note", request_payload(arguments, with_caller(request)))
    return payload if arguments.get("verbose") else brief_write_payload(payload)


def brief_write_payload(payload: Any) -> Any:
    """The new memory's key and any problems; blocked, unverified or unexpected replies stay whole.
    Mirrors autopsy_memory.cli.brief_write_payload (this bridge runs without the package)."""
    if not isinstance(payload, dict) or payload.get("blocked") or not isinstance(payload.get("item"), dict):
        return payload
    ack = payload.get("write_ack")
    if isinstance(ack, dict) and not ack.get("verified"):
        return payload
    item = payload["item"]
    quality = payload.get("write_quality") if isinstance(payload.get("write_quality"), dict) else {}
    warnings = [
        str(warning.get("code"))
        for warning in quality.get("warnings") or []
        if isinstance(warning, dict) and warning.get("code") and warning.get("code") != "missing_semantic_relation"
    ]
    brief: dict[str, Any] = {
        "ok": True,
        "stable_key": item.get("stable_key") or item.get("stableKey"),
        "kind": item.get("kind"),
        "title": item.get("title") or item.get("label"),
    }
    if warnings:
        brief["warnings"] = warnings
    return brief


def tool_update_item(arguments: dict[str, Any]) -> dict[str, Any]:
    stable_key = str(arguments.get("stable_key") or "").strip()
    kind = str(arguments.get("kind") or "memory_note").strip()
    title = str(arguments.get("title") or "").strip()
    content = str(arguments.get("content") or "").strip()
    if not stable_key:
        raise BridgeError("stable_key is required")
    if not title:
        raise BridgeError("title is required")
    if not content:
        raise BridgeError("content is required")
    request = {
        "stable_key": stable_key,
        "kind": kind,
        "title": title,
        "content": content,
    }
    if arguments.get("tags"):
        request["tags"] = list_argument(arguments, "tags")
    elif arguments.get("tag"):
        request["tags"] = list_argument(arguments, "tag")
    if arguments.get("namespaces"):
        request["namespaces"] = list_argument(arguments, "namespaces")
    elif arguments.get("namespace"):
        request["namespaces"] = list_argument(arguments, "namespace")
    entity_scopes = entity_scope_arguments(arguments)
    if entity_scopes:
        request["entity_scopes"] = entity_scopes
    if "metadata" in arguments:
        request["metadata"] = metadata_argument(arguments)
    if arguments.get("allow_unsafe_memory"):
        request["allow_unsafe_memory"] = True
    return worker_request("/memory/graph/item/update", request_payload(arguments, request))


def tool_delete_item(arguments: dict[str, Any]) -> dict[str, Any]:
    stable_key = str(arguments.get("stable_key") or "").strip()
    if not stable_key:
        raise BridgeError("stable_key is required")
    return worker_request("/memory/graph/item/delete", request_payload(arguments, {"stable_key": stable_key}))



def tool_worker_info(_arguments: dict[str, Any]) -> dict[str, Any]:
    info = ensure_worker()
    paths = script_paths()
    return {
        "ok": health_check(info),
        "worker": {
            "base_url": info.get("base_url"),
            "pid": info.get("pid"),
            "info_file": str(info_file()),
        },
        "paths": {
            "bridge": str(paths["script"]),
            "worker": str(paths["worker"]),
            "memory_tool": str(paths["tool"]),
            "settings": str(settings_file()),
            "log": str(worker_log_file()),
        },
        "graph": {
            "workspace_root": os.environ.get("AUTOPSY_UNIFIED_MEMORY_ROOT") or DEFAULT_WORKSPACE_ROOT,
            "lite_path": os.environ.get("AUTOPSY_FALKORDB_LITE_PATH")
            or str(app_support_dir() / "FalkorDB" / "autopsy-memory.db"),
            "graph_name": os.environ.get("AUTOPSY_FALKORDB_GRAPH_NAME") or DEFAULT_GRAPH_NAME,
        },
    }


KIND_ENUM = ["memory_note", "decision", "open_question", "preference", "attempt", "plan", "procedure", "observation", "summary"]


def relation_tool_properties() -> dict[str, Any]:
    return {
        field: {
            "type": "array",
            "items": {"type": "string"},
            "description": f"Stable keys this memory {field.replace('_', ' ')}.",
        }
        for field in RELATION_FIELDS
    }


def optional_workspace_properties() -> dict[str, Any]:
    return {
        "workspace": {
            "type": "string",
            "description": "Workspace root path. Defaults to AUTOPSY_UNIFIED_MEMORY_ROOT or the Autopsy app-support MemoryRoot.",
        },
        "cwd": {
            "type": "string",
            "description": "Execution cwd for workspace resolution. Defaults to workspace.",
        },
    }


def entity_scope_tool_properties() -> dict[str, Any]:
    return {
        "entity_scope": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Entity scopes as TYPE:ID values such as user:alice, agent:planner, app:web, run:ticket-42, or group:team-a.",
        },
        "entity_scopes": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Entity scopes as TYPE:ID values such as user:alice, agent:planner, app:web, run:ticket-42, or group:team-a.",
        },
        "user_id": {"type": "array", "items": {"type": "string"}, "description": "User-scoped memory partition."},
        "agent_id": {"type": "array", "items": {"type": "string"}, "description": "Agent-scoped memory partition."},
        "app_id": {"type": "array", "items": {"type": "string"}, "description": "Application-scoped memory partition."},
        "run_id": {"type": "array", "items": {"type": "string"}, "description": "Run/session-scoped memory partition."},
        "group_id": {"type": "array", "items": {"type": "string"}, "description": "Group/tenant-scoped memory partition."},
    }


TOOLS: dict[str, dict[str, Any]] = {
    "autopsy_memory_status": {
        "description": "Summarize current Autopsy memory state: active items, open loops, recent decisions, activity, and threads.",
        "handler": tool_status,
        "schema": {
            "type": "object",
            "properties": {
                **optional_workspace_properties(),
                "scope": {"type": "string", "enum": ["system", "repo"], "default": "system"},
                "repo": {"type": "string", "description": "Current project hint; system-wide search remains the default."},
                "repository_root_path": {"type": "string"},
                "thread_id": {"type": "string"},
                "limit": {"type": "integer", "default": 8},
                "section_limit": {"type": "integer", "default": 4},
                "recent_days": {"type": "integer", "default": 14},
                "as_of": {"type": "string"},
            },
        },
    },
    "autopsy_memory_health": {
        "description": "Inspect Autopsy memory runtime health, backup freshness, and rollback/recovery state.",
        "handler": tool_health,
        "schema": {
            "type": "object",
            "properties": {
                **optional_workspace_properties(),
                "repo": {"type": "string", "description": "Repository root to use when checking managed agent instructions."},
                "repository_root_path": {"type": "string", "description": "Alias for repo."},
            },
        },
    },
    "autopsy_memory_diagnostics": {
        "description": "Read sanitized Autopsy diagnostic logs without opening the memory graph.",
        "handler": tool_diagnostics,
        "schema": {
            "type": "object",
            "properties": {
                **optional_workspace_properties(),
                "log": {"type": "string", "enum": ["all", "memory-guard", "memory-relations"], "default": "all"},
                "limit": {"type": "integer", "default": 10},
            },
        },
    },
    "autopsy_memory_repair_embedded_snapshot_plan": {
        "description": "Preview the embedded FalkorDBLite rollback repair plan without moving files, restoring backups, exporting salvage, or cleaning up workers.",
        "handler": tool_repair_embedded_snapshot_plan,
        "schema": {
            "type": "object",
            "properties": {
                **optional_workspace_properties(),
                "lite_path": {"type": "string", "description": "Optional embedded FalkorDBLite database path. Defaults to the configured embedded path."},
                "restore_backup": {"type": "string", "description": "Optional Autopsy JSON backup path to evaluate as the selected restore source."},
                "restore_latest_backup": {"type": "boolean", "default": False, "description": "Select the newest valid default backup in the dry-run plan."},
                "backup_limit": {"type": "integer", "default": 5, "description": "Number of recent default backups to validate and include in the plan."},
                "include_operational": {"type": "boolean", "default": False, "description": "Include operational nodes when validating restore backup candidates."},
            },
        },
    },
    "autopsy_memory_consult": {
        "description": "Recall relevant high-signal Autopsy graph memory with workflow completeness, relations, embeddings, and reranker metadata.",
        "handler": tool_consult,
        "schema": {
            "type": "object",
            "properties": {
                **optional_workspace_properties(),
                "query": {"type": "string"},
                "thread_id": {"type": "string"},
                "current_only": {"type": "boolean", "default": True},
                "limit": {"type": "integer", "default": 8},
                "inspect_limit": {"type": "integer", "default": 3},
                "route": {"type": "string", "enum": ["auto", "status", "lexical", "hybrid"], "default": "auto"},
                "scope": {"type": "string", "enum": ["system", "repo"], "default": "system"},
                "repo": {"type": "string"},
                "repository_root_path": {"type": "string"},
                "kind": {"type": "array", "items": {"type": "string"}},
                "kinds": {"type": "array", "items": {"type": "string"}},
                "memory_type": {"type": "array", "items": {"type": "string"}, "description": "Cognitive memory types: semantic, episodic, procedural, or observation."},
                "memory_types": {"type": "array", "items": {"type": "string"}, "description": "Cognitive memory types: semantic, episodic, procedural, or observation."},
                "tag": {"type": "array", "items": {"type": "string"}},
                "tags": {"type": "array", "items": {"type": "string"}},
                "namespace": {"type": "array", "items": {"type": "string"}},
                "namespaces": {"type": "array", "items": {"type": "string"}},
                **entity_scope_tool_properties(),
                "metadata": {
                    "oneOf": [
                        {"type": "array", "items": {"type": "string"}},
                        {"type": "object", "additionalProperties": True},
                    ],
                    "description": "Metadata filters such as key=value, key!=value, key~=text, or score>=8.",
                },
                "filter_json": {
                    "oneOf": [
                        {"type": "string"},
                        {"type": "array", "items": {}},
                        {"type": "object", "additionalProperties": True},
                    ],
                    "description": "JSON boolean filter over kind, tag, namespace, entity scope, metadata, and item fields.",
                },
                "filter": {
                    "oneOf": [
                        {"type": "string"},
                        {"type": "array", "items": {}},
                        {"type": "object", "additionalProperties": True},
                    ],
                    "description": "Alias for filter_json.",
                },
                "min_fact_rating": {"type": "number", "minimum": 0, "maximum": 1, "description": "Filter relation/fact side-channel retrieval to facts rated at or above this threshold."},
                "as_of": {"type": "string"},
            },
            "required": ["query"],
        },
    },
    "autopsy_memory_remember": {
        "description": (
            "Recall what earlier work learned, decided or was asked, by meaning: agents' notes first, then "
            "past conversations. Use it before starting real work in a project, when something breaks that may "
            "have broken before, and whenever the user refers to something earlier (\"what we decided about…\", "
            "\"like last time\"). Name the thing, file or project in the query. Shows only what is likely to "
            "help, so it can come back empty. Read one in full with autopsy_memory_item."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "What to remember, in plain words."},
                "limit": {"type": "integer", "default": 5},
                "project": {"type": "string", "description": "Only memories of this project (folder name)."},
                "exclude_session": {"type": "string", "description": "Skip this session's own memories (stable key)."},
            },
            "required": ["query"],
        },
        "handler": tool_remember,
    },
    "autopsy_memory_item": {
        "description": "Read one memory in full by its key (shown in brackets).",
        "handler": tool_item,
        "schema": {
            "type": "object",
            "properties": {**optional_workspace_properties(), "stable_key": {"type": "string"},
                           "verbose": {"type": "boolean", "default": False, "description": "Every stored field, as JSON."}},
            "required": ["stable_key"],
        },
    },
    "autopsy_memory_timeline": {
        "description": "Fetch the temporal relation timeline for one Autopsy memory item.",
        "handler": tool_timeline,
        "schema": {
            "type": "object",
            "properties": {
                **optional_workspace_properties(),
                "stable_key": {"type": "string"},
                "as_of": {"type": "string"},
            },
            "required": ["stable_key"],
        },
    },
    "autopsy_memory_history": {
        "description": "Fetch recorded old/new change history for one Autopsy memory item, including updates, expiration, pinning, and deletion events.",
        "handler": tool_history,
        "schema": {
            "type": "object",
            "properties": {
                **optional_workspace_properties(),
                "stable_key": {"type": "string"},
                "limit": {"type": "integer", "default": 50},
            },
            "required": ["stable_key"],
        },
    },
    "autopsy_memory_neighbors": {
        "description": "Fetch graph neighbors and explicit relations around one Autopsy memory item.",
        "handler": tool_neighbors,
        "schema": {
            "type": "object",
            "properties": {
                **optional_workspace_properties(),
                "stable_key": {"type": "string"},
                "relation_limit": {"type": "integer", "default": 12},
                "min_fact_rating": {"type": "number", "minimum": 0, "maximum": 1, "description": "Filter semantic neighbors to relation facts rated at or above this threshold."},
            },
            "required": ["stable_key"],
        },
    },
    "autopsy_memory_observe": {
        "description": "Draft or materialize an evidence-backed observation from one seed memory and its semantic graph neighborhood.",
        "handler": tool_observe,
        "schema": {
            "type": "object",
            "properties": {
                **optional_workspace_properties(),
                "stable_key": {"type": "string"},
                "limit": {"type": "integer", "default": 5},
                "min_fact_rating": {"type": "number", "minimum": 0, "maximum": 1, "description": "Only use relation facts rated at or above this threshold as observation evidence."},
                "title": {"type": "string", "description": "Optional title override for the derived observation."},
                "write": {"type": "boolean", "default": False, "description": "When true, upsert the observation and link it back to evidence memories."},
                "write_if_stale": {"type": "boolean", "default": False, "description": "When true, upsert only if the existing observation is missing or its stored evidence fingerprint differs from current graph evidence."},
            },
            "required": ["stable_key"],
        },
    },
    "autopsy_memory_consolidate_session": {
        "description": "Draft or write semantic memory from an imported session timeline.",
        "handler": tool_consolidate_session,
        "schema": {
            "type": "object",
            "properties": {
                **optional_workspace_properties(),
                "stable_key": {"type": "string", "description": "Imported session stable key, for example session-import:<sha>."},
                "title": {"type": "string", "description": "Optional title for the consolidated memory."},
                "kind": {"type": "string", "enum": KIND_ENUM, "default": "memory_note"},
                "max_events": {"type": "integer", "default": 80},
                "write": {"type": "boolean", "default": False, "description": "When true, write the consolidation memory instead of returning a draft only."},
            },
            "required": ["stable_key"],
        },
    },
    "autopsy_memory_import_session": {
        "description": "Import an agent JSONL transcript as episodic timeline memory, or parse it as a dry run before writing.",
        "handler": tool_import_session,
        "schema": {
            "type": "object",
            "properties": {
                **optional_workspace_properties(),
                "path": {"type": "string", "description": "Path to a JSONL transcript file on this machine."},
                "title": {"type": "string", "description": "Optional title for the imported session timeline."},
                "source": {"type": "string", "default": "agent-jsonl", "description": "Source label such as claude-jsonl, codex-jsonl, or cursor-jsonl."},
                "max_events": {"type": "integer", "default": 200},
                "dry_run": {"type": "boolean", "default": True, "description": "Parse and summarize without writing. Set false to import into memory."},
                "repo": {"type": "string", "description": "Repository root to associate with the imported session."},
                "repository_root_path": {"type": "string", "description": "Alias for repo."},
            },
            "required": ["path"],
        },
    },
    "autopsy_memory_feedback": {
        "description": (
            "Rate memories you were given or opened: useful or not-useful (off-topic or wrong), with a few "
            "words why. Rate several at once with items. Ratings tune recall and show whether memory pays off."
        ),
        "handler": tool_feedback,
        "schema": {
            "type": "object",
            "properties": {
                **optional_workspace_properties(),
                "items": {
                    "type": "array",
                    "description": "Several ratings in one call.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "stable_key": {"type": "string"},
                            "rating": {"type": "string", "enum": list(FEEDBACK_RATINGS)},
                            "note": {"type": "string"},
                        },
                        "required": ["stable_key", "rating"],
                    },
                },
                "stable_key": {"type": "string", "description": "The memory's key, as shown in brackets."},
                "rating": {"type": "string", "enum": list(FEEDBACK_RATINGS)},
                "note": {"type": "string", "description": "A few words why."},
                "recall_id": {"type": "string", "description": "The recall_id the memory came from, when known."},
                "source": {"type": "string", "default": "mcp", "description": "Feedback source label."},
            },
        },
    },
    "autopsy_memory_snapshot": {
        "description": "Fetch a bounded graph snapshot around one Autopsy memory item.",
        "handler": tool_snapshot,
        "schema": {
            "type": "object",
            "properties": {
                **optional_workspace_properties(),
                "stable_key": {"type": "string"},
                "limit": {"type": "integer", "default": 20},
            },
            "required": ["stable_key"],
        },
    },
    "autopsy_memory_expire_item": {
        "description": "Soft-expire or restore one Autopsy memory item while keeping history inspectable.",
        "handler": tool_expire_item,
        "schema": {
            "type": "object",
            "properties": {
                **optional_workspace_properties(),
                "stable_key": {"type": "string"},
                "expires_at": {"type": "string", "description": "ISO-8601 expiration timestamp. Defaults to now when clear is false."},
                "reason": {"type": "string", "description": "Short reason for the lifecycle change."},
                "clear": {"type": "boolean", "default": False, "description": "Clear an existing expiration and restore the item to current reads."},
            },
            "required": ["stable_key"],
        },
    },
    "autopsy_memory_pin_item": {
        "description": "Pin, update, or unpin one Autopsy memory item as core context.",
        "handler": tool_pin_item,
        "schema": {
            "type": "object",
            "properties": {
                **optional_workspace_properties(),
                "stable_key": {"type": "string"},
                "label": {"type": "string", "description": "Optional short core-memory label."},
                "reason": {"type": "string", "description": "Short reason for pinning this memory."},
                "description": {"type": "string", "description": "Memory-block description telling agents how to use this core memory."},
                "block_limit": {"type": "integer", "description": "Maximum characters from this block value to expose in context."},
                "read_only": {"type": "boolean", "description": "Whether the memory block should be treated as read-only by agents."},
                "shared": {"type": "boolean", "description": "Whether the memory block can be shared across compatible scopes."},
                "clear": {"type": "boolean", "default": False, "description": "Unpin the memory from core context packs."},
            },
            "required": ["stable_key"],
        },
    },
    "autopsy_memory_search": {
        "description": "Search Autopsy memory nodes directly.",
        "handler": tool_graph_search,
        "schema": {
            "type": "object",
            "properties": {
                **optional_workspace_properties(),
                "query": {"type": "string"},
                "limit": {"type": "integer", "default": 24},
                "kind": {"type": "array", "items": {"type": "string"}},
                "kinds": {"type": "array", "items": {"type": "string"}},
                "memory_type": {"type": "array", "items": {"type": "string"}, "description": "Cognitive memory types: semantic, episodic, procedural, or observation."},
                "memory_types": {"type": "array", "items": {"type": "string"}, "description": "Cognitive memory types: semantic, episodic, procedural, or observation."},
                "tag": {"type": "array", "items": {"type": "string"}},
                "tags": {"type": "array", "items": {"type": "string"}},
                "namespace": {"type": "array", "items": {"type": "string"}},
                "namespaces": {"type": "array", "items": {"type": "string"}},
                **entity_scope_tool_properties(),
                "metadata": {
                    "oneOf": [
                        {"type": "array", "items": {"type": "string"}},
                        {"type": "object", "additionalProperties": True},
                    ],
                    "description": "Metadata filters such as key=value, key!=value, key~=text, or score>=8.",
                },
                "filter_json": {
                    "oneOf": [
                        {"type": "string"},
                        {"type": "array", "items": {}},
                        {"type": "object", "additionalProperties": True},
                    ],
                    "description": "JSON boolean filter over kind, tag, namespace, entity scope, metadata, and item fields.",
                },
                "filter": {
                    "oneOf": [
                        {"type": "string"},
                        {"type": "array", "items": {}},
                        {"type": "object", "additionalProperties": True},
                    ],
                    "description": "Alias for filter_json.",
                },
                "min_fact_rating": {"type": "number", "minimum": 0, "maximum": 1, "description": "Filter relation/fact side-channel retrieval to facts rated at or above this threshold."},
                "as_of": {"type": "string"},
            },
            "required": ["query"],
        },
    },
    "autopsy_memory_create_note": {
        "description": (
            "Save a note for future agents: a title that names the thing and one to four sentences of what came "
            "of the work and why. Replies with the new key (verbose: true for the full item)."
        ),
        "handler": tool_create_note,
        "schema": {
            "type": "object",
            "properties": {
                **optional_workspace_properties(),
                "kind": {"type": "string", "enum": KIND_ENUM, "default": "memory_note"},
                "title": {"type": "string"},
                "content": {"type": "string"},
                "scope": {"type": "string", "enum": ["system", "repo"], "default": "system"},
                "repo": {"type": "string"},
                "repository_root_path": {"type": "string"},
                "thread_id": {"type": "string"},
                "tag": {"type": "array", "items": {"type": "string"}},
                "tags": {"type": "array", "items": {"type": "string"}},
                "namespace": {"type": "array", "items": {"type": "string"}},
                "namespaces": {"type": "array", "items": {"type": "string"}},
                **entity_scope_tool_properties(),
                "metadata": {
                    "oneOf": [
                        {"type": "array", "items": {"type": "string"}},
                        {"type": "object", "additionalProperties": True},
                    ],
                    "description": "Structured memory metadata to persist with the item.",
                },
                "relation_valid_at": {"type": "string", "description": "ISO-8601 timestamp for when newly created semantic relation facts became true."},
                "relation_invalid_at": {"type": "string", "description": "ISO-8601 timestamp for when newly created semantic relation facts stopped being true."},
                "relation_expires_at": {"type": "string", "description": "ISO-8601 timestamp for when newly created semantic relation facts should leave current reads."},
                "fact_rating": {"type": "number", "minimum": 0, "maximum": 1, "description": "Optional quality rating to attach to newly created semantic relation facts."},
                **relation_tool_properties(),
                "no_relations_ok": {
                    "type": "boolean",
                    "default": False,
                    "description": "Only set true when the memory is intentionally standalone and no semantic relation applies.",
                },
                "allow_unsafe_memory": {
                    "type": "boolean",
                    "default": False,
                    "description": "Bypass the write-time safety guard for deliberate incident evidence; unsafe findings remain in write_quality.",
                },
                "verbose": {"type": "boolean", "default": False, "description": "Return the full stored item instead of its key."},
            },
            "required": ["title", "content"],
        },
    },
    "autopsy_memory_update_item": {
        "description": "Update a typed Autopsy graph memory item in the shared Falkor graph.",
        "handler": tool_update_item,
        "schema": {
            "type": "object",
            "properties": {
                **optional_workspace_properties(),
                "stable_key": {"type": "string"},
                "kind": {"type": "string", "enum": KIND_ENUM, "default": "memory_note"},
                "title": {"type": "string"},
                "content": {"type": "string"},
                "tag": {"type": "array", "items": {"type": "string"}},
                "tags": {"type": "array", "items": {"type": "string"}},
                "namespace": {"type": "array", "items": {"type": "string"}},
                "namespaces": {"type": "array", "items": {"type": "string"}},
                **entity_scope_tool_properties(),
                "metadata": {
                    "oneOf": [
                        {"type": "array", "items": {"type": "string"}},
                        {"type": "object", "additionalProperties": True},
                    ],
                    "description": "Structured memory metadata to replace or persist with the item.",
                },
                "allow_unsafe_memory": {
                    "type": "boolean",
                    "default": False,
                    "description": "Bypass the write-time safety guard for deliberate incident evidence; unsafe findings remain in write_quality.",
                },
            },
            "required": ["stable_key", "title", "content"],
        },
    },
    "autopsy_memory_delete_item": {
        "description": "Delete one Autopsy graph memory item by stable key.",
        "handler": tool_delete_item,
        "schema": {
            "type": "object",
            "properties": {**optional_workspace_properties(), "stable_key": {"type": "string"}},
            "required": ["stable_key"],
        },
    },
    "autopsy_memory_worker_info": {
        "description": "Check the shared Autopsy memory worker, bridge paths, and Falkor graph configuration.",
        "handler": tool_worker_info,
        "schema": {"type": "object", "properties": {}},
    },
}


def compact_response(payload: Any) -> str:
    """Tool results go back to the model as they are when worded, else as compact JSON text."""
    if isinstance(payload, str):
        return payload
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)


def tool_definitions() -> list[dict[str, Any]]:
    return [
        {
            "name": name,
            "description": spec["description"],
            "inputSchema": spec["schema"],
        }
        for name, spec in TOOLS.items()
    ]


# MCP's stdio transport is newline-delimited JSON (Claude Code, most clients); some
# clients use LSP-style Content-Length framing. Detect from the first message and
# answer in the same framing.
_FRAMING: dict[str, str] = {"mode": ""}


def read_message() -> dict[str, Any] | None:
    while True:
        line = sys.stdin.buffer.readline()
        if line == b"":
            return None
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith(b"{"):
            _FRAMING["mode"] = "newline"
            return json.loads(stripped.decode("utf-8"))
        break
    _FRAMING["mode"] = "content-length"
    headers: dict[str, str] = {}
    while True:
        text = line.decode("utf-8").strip()
        if text == "":
            break
        key, _, value = text.partition(":")
        headers[key.lower()] = value.strip()
        line = sys.stdin.buffer.readline()
        if line == b"":
            return None
    length = int(headers.get("content-length") or "0")
    if length <= 0:
        return None
    body = sys.stdin.buffer.read(length)
    return json.loads(body.decode("utf-8"))


def write_message(message: dict[str, Any]) -> None:
    data = json.dumps(message, separators=(",", ":")).encode("utf-8")
    if _FRAMING["mode"] == "newline":
        sys.stdout.buffer.write(data + b"\n")
        sys.stdout.buffer.flush()
        return
    sys.stdout.buffer.write(f"Content-Length: {len(data)}\r\n\r\n".encode("ascii"))
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()


def success(request_id: Any, result: dict[str, Any]) -> None:
    write_message({"jsonrpc": "2.0", "id": request_id, "result": result})


def error(request_id: Any, code: int, message: str) -> None:
    write_message({"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}})


def handle_request(message: dict[str, Any]) -> None:
    method = message.get("method")
    request_id = message.get("id")
    params = message.get("params") or {}
    if request_id is None and method != "ping":
        return

    try:
        if method == "initialize":
            success(
                request_id,
                {
                    "protocolVersion": params.get("protocolVersion") or "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                },
            )
        elif method == "ping":
            if request_id is not None:
                success(request_id, {})
        elif method == "tools/list":
            success(request_id, {"tools": tool_definitions()})
        elif method == "tools/call":
            name = str(params.get("name") or "")
            arguments = params.get("arguments") or {}
            if name not in TOOLS:
                raise BridgeError(f"Unknown tool: {name}")
            handler = TOOLS[name]["handler"]
            payload = handler(arguments)
            success(
                request_id,
                {
                    "content": [{"type": "text", "text": compact_response(payload)}],
                    "isError": False,
                },
            )
        else:
            error(request_id, -32601, f"Method not found: {method}")
    except Exception as exc:
        if method == "tools/call":
            success(
                request_id,
                {
                    "content": [{"type": "text", "text": str(exc)}],
                    "isError": True,
                },
            )
        else:
            error(request_id, -32000, str(exc))


def serve() -> None:
    while True:
        message = read_message()
        if message is None:
            return
        handle_request(message)


def print_config() -> None:
    print(json.dumps(tool_worker_info({}), indent=2, sort_keys=True))


def main() -> None:
    parser = argparse.ArgumentParser(description="Autopsy worker-backed MCP memory bridge.")
    parser.add_argument("--print-config", action="store_true", help="Start/check the worker and print bridge configuration.")
    args = parser.parse_args()
    if args.print_config:
        print_config()
        return
    serve()


if __name__ == "__main__":
    main()
