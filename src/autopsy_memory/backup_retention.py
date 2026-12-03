"""Keep the Backups folder bounded without ever losing the last good copy.

Every memory write can add a full snapshot, so without a limit the folder grows
forever. After a new snapshot is verified, `prune_backups` keeps a spread over
time and deletes the rest.

What makes this safe:

- Only files Autopsy named itself, with a readable sidecar that still matches, are
  ever deleted. Links, renamed files, exports, custom `--output` paths and files
  with a `.keep` marker are left alone. A file named `.keep` protects the whole folder.
- A matching checksum does not prove a snapshot can be restored. Every snapshot
  that is kept is checked with the real restore validation first. If the checks
  are not finished, nothing is deleted until a later run.
- If the newest snapshot suddenly got much smaller, the larger ones from before
  stay, in case memory was lost.
- One process prunes at a time, and deletions happen under the same lock that
  writers use.
"""

from __future__ import annotations

from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import time
from typing import Any, Callable, Iterable, Iterator

from . import backups as backup_storage

BACKUP_NAME = re.compile(r"autopsy-memory-(\d{8}T\d{12}Z)-[0-9a-f]{32}\.json")
KEEP_SUFFIX = ".keep"
MANUAL_ORIGIN = "manual"
AUTOMATIC_ORIGIN = "automatic"

# Never fewer than this many restorable snapshots, whatever their age or size.
MIN_KEEP = 3
KEEP_NEWEST = 5
KEEP_HOURLY = 6
KEEP_DAILY = 14
KEEP_WEEKLY = 8
KEEP_MONTHLY = 6
KEEP_MANUAL = 10
KEEP_UNRESTORABLE = 3
DEFAULT_MAX_TOTAL_MB = 2048
DEFAULT_MAX_AGE_DAYS = 180
# A newest snapshot below this share of the largest one looks like lost memory.
SHRINK_RATIO = 0.5
RECHECK_AFTER = timedelta(days=30)
# Another process may still be reading or copying a snapshot this young.
GRACE_SECONDS = 120.0
LEFTOVER_SECONDS = 24 * 60 * 60.0

Validator = Callable[[Path], bool]


@dataclass(frozen=True)
class Limits:
    max_total_bytes: int
    max_age: timedelta | None


@dataclass(frozen=True)
class Snapshot:
    path: Path
    taken_at: datetime
    bytes: int
    mtime_ns: int
    sha256: str
    origin: str
    group: str

    @property
    def name(self) -> str:
        return self.path.name


def retention_enabled() -> bool:
    raw = str(os.environ.get("AUTOPSY_BACKUP_RETENTION") or "").strip().lower()
    return raw not in {"0", "false", "no", "off", "disabled"}


def _env_number(name: str, default: int) -> float:
    """A missing, broken or negative value falls back to the default; 0 turns the limit off."""
    try:
        value = float(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default
    return value if 0 <= value < float("inf") else default


def retention_limits() -> Limits:
    days = _env_number("AUTOPSY_BACKUP_MAX_AGE_DAYS", DEFAULT_MAX_AGE_DAYS)
    return Limits(
        max_total_bytes=int(_env_number("AUTOPSY_BACKUP_MAX_TOTAL_MB", DEFAULT_MAX_TOTAL_MB) * 1024 * 1024),
        # A huge number of days would overflow a timedelta; it means "no limit" anyway.
        max_age=timedelta(days=days) if 0 < days < 100_000 else None,
    )


def describe_limits() -> dict[str, Any]:
    limits = retention_limits()
    return {
        "enabled": retention_enabled(),
        "minimum": MIN_KEEP,
        "newest": KEEP_NEWEST, "hourly": KEEP_HOURLY, "daily": KEEP_DAILY,
        "weekly": KEEP_WEEKLY, "monthly": KEEP_MONTHLY, "manual": KEEP_MANUAL,
        "max_total_bytes": limits.max_total_bytes or None,
        "max_age_days": limits.max_age.days if limits.max_age else None,
    }


def keep_marker_path(path: Path) -> Path:
    return path.with_name(path.name + KEEP_SUFFIX)


def _snapshot_group(path: Path) -> str:
    """Which memory a snapshot belongs to, read from its header without loading the items.

    Backups of different graphs can share a folder. They must not push each other out.
    """
    with path.open("rb") as stream:
        head = stream.read(64 * 1024)
    end = head.find(b',"items":[')
    if end < 0:
        raise ValueError("snapshot header not found")
    header = json.loads(head[:end] + b"}")
    workspace = header.get("workspace") if isinstance(header.get("workspace"), dict) else {}
    return json.dumps([str(header.get("graph_name") or ""), str(workspace.get("id") or "")])


def _read_snapshot(path: Path, *, now: datetime) -> Snapshot | None:
    """None means retention must not touch this file."""
    match = BACKUP_NAME.fullmatch(path.name)
    if not match:
        return None
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or os.path.lexists(keep_marker_path(path)):
            return None
        manifest_path = backup_storage.backup_manifest_path(path)
        if not stat.S_ISREG(manifest_path.lstat().st_mode):
            return None
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if (
            not isinstance(manifest, dict) or manifest.get("schema_version") != 1
            or manifest.get("algorithm") != "sha256" or not isinstance(manifest.get("sha256"), str)
            or manifest.get("filename") != path.name or manifest.get("bytes") != info.st_size
        ):
            return None
        taken_at = datetime.strptime(match[1], "%Y%m%dT%H%M%S%fZ").replace(tzinfo=timezone.utc)
        if taken_at > now + timedelta(minutes=5):  # a wrong clock must not outrank real backups
            return None
        return Snapshot(
            path=path, taken_at=taken_at, bytes=info.st_size, mtime_ns=info.st_mtime_ns,
            sha256=manifest["sha256"],
            origin=MANUAL_ORIGIN if manifest.get("origin") == MANUAL_ORIGIN else AUTOMATIC_ORIGIN,
            group=_snapshot_group(path),
        )
    except (OSError, ValueError, TypeError):
        return None


def list_snapshots(directory: Path, *, now: datetime) -> tuple[list[Snapshot], int]:
    """Snapshots retention may manage (oldest first), and how many others it leaves alone."""
    managed: list[Snapshot] = []
    others = 0
    for path in sorted(directory.glob("autopsy-memory-*.json")):
        snapshot = _read_snapshot(path, now=now)
        if snapshot is None:
            others += 1
        else:
            managed.append(snapshot)
    managed.sort(key=lambda entry: (entry.taken_at, entry.name))
    return managed, others


def _newest_per_period(newest_first: list[Snapshot], count: int, period: Callable[[datetime], Any]) -> set[Snapshot]:
    """The newest snapshot of each of the last `count` periods that have one.

    Counting periods that have a backup, not calendar time, means a computer left
    off for months does not lose its history when it comes back.
    """
    chosen: dict[Any, Snapshot] = {}
    for entry in newest_first:
        key = period(entry.taken_at)
        if key in chosen:
            continue
        if len(chosen) == count:
            break
        chosen[key] = entry
    return set(chosen.values())


def plan_group(entries: Iterable[Snapshot], *, now: datetime, limits: Limits) -> set[Snapshot]:
    """Choose which snapshots of one memory to keep. Never returns fewer than MIN_KEEP if that many exist."""
    newest_first = sorted(entries, key=lambda entry: (entry.taken_at, entry.name), reverse=True)
    if not newest_first:
        return set()
    floor = set(newest_first[:MIN_KEEP])
    newest = newest_first[0]
    if newest.bytes < SHRINK_RATIO * max(entry.bytes for entry in newest_first):
        larger = [entry for entry in newest_first if newest.bytes < SHRINK_RATIO * entry.bytes]
        floor.update(larger[:MIN_KEEP])

    keep = set(newest_first[:KEEP_NEWEST])
    keep |= _newest_per_period(newest_first, KEEP_HOURLY, lambda at: at.strftime("%Y%m%d%H"))
    keep |= _newest_per_period(newest_first, KEEP_DAILY, lambda at: at.date())
    keep |= _newest_per_period(newest_first, KEEP_WEEKLY, lambda at: at.isocalendar()[:2])
    keep |= _newest_per_period(newest_first, KEEP_MONTHLY, lambda at: (at.year, at.month))
    manual = set([entry for entry in newest_first if entry.origin == MANUAL_ORIGIN][:KEEP_MANUAL])
    keep |= manual
    if limits.max_age is not None:
        keep = {entry for entry in keep if now - entry.taken_at <= limits.max_age}
    keep |= floor
    manual &= keep

    if limits.max_total_bytes:
        total = sum(entry.bytes for entry in keep)
        # Over the size limit, drop the snapshot that leaves the smallest hole for its age, so
        # the rest still reach back in time. Automatic ones go before ones a person asked for.
        for droppable in (keep - floor - manual, manual - floor):
            candidates = set(droppable)
            while total > limits.max_total_bytes and candidates:
                ordered = sorted(keep, key=lambda entry: (entry.taken_at, entry.name))
                position = {entry: index for index, entry in enumerate(ordered)}

                def hole(entry: Snapshot) -> tuple[float, datetime]:
                    index = position[entry]
                    newer = ordered[index + 1].taken_at if index + 1 < len(ordered) else now
                    older = ordered[index - 1].taken_at if index else datetime.min.replace(tzinfo=timezone.utc)
                    age = max((now - entry.taken_at).total_seconds(), 1.0)
                    return ((newer - older).total_seconds() / age, entry.taken_at)

                dropped = min(candidates, key=hole)
                candidates.discard(dropped)
                keep.discard(dropped)
                total -= dropped.bytes
    return keep


@contextmanager
def _prune_lock(app_support: Path) -> Iterator[bool]:
    """Yield False at once if another process is already pruning."""
    directory = app_support / "Config"
    directory.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(directory / "backup-prune.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
    finally:
        os.close(descriptor)


def _load_checks(path: Path) -> dict[str, dict[str, Any]]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        checks = payload.get("checks") if payload.get("schema_version") == 1 else None
        return {str(k): v for k, v in checks.items() if isinstance(v, dict)} if isinstance(checks, dict) else {}
    except (OSError, ValueError, TypeError, AttributeError):
        return {}


def _known_result(checks: dict[str, dict[str, Any]], entry: Snapshot, *, now: datetime) -> bool | None:
    record = checks.get(entry.name)
    if not record or record.get("sha256") != entry.sha256 or record.get("bytes") != entry.bytes or record.get("mtime_ns") != entry.mtime_ns:
        return None
    try:
        checked_at = datetime.fromisoformat(str(record.get("checked_at")))
        if not timedelta(0) <= now - checked_at <= RECHECK_AFTER:
            return None
    except (ValueError, TypeError):
        return None
    result = record.get("restorable")
    return result if isinstance(result, bool) else None


def _check(entry: Snapshot, validate: Validator) -> bool:
    # Bytes against the sidecar here; `validate` then checks that the contents can be restored.
    if not backup_storage._verify_backup_snapshot(entry.path, require_manifest=True, validate_json=False).get("valid"):
        return False
    return bool(validate(entry.path))


def _plan(
    entries: list[Snapshot], known: Callable[[Snapshot], bool | None], *, now: datetime, limits: Limits
) -> tuple[set[Snapshot], set[Snapshot], list[Snapshot]]:
    """Return (snapshots to keep, snapshots that may go, kept ones that still need a check)."""
    groups: dict[str, list[Snapshot]] = defaultdict(list)
    keep: set[Snapshot] = set()
    settled: set[Snapshot] = set()
    for entry in entries:
        if known(entry) is None and now.timestamp() - entry.mtime_ns / 1e9 < GRACE_SECONDS:
            # Just written by another process and not checked yet: keep it, but do not let
            # it stand in for an older snapshot that is known to be good.
            keep.add(entry)
            settled.add(entry)
        else:
            groups[entry.group].append(entry)
    for members in groups.values():
        good = [entry for entry in members if known(entry) is not False]
        broken = sorted((e for e in members if known(e) is False), key=lambda e: (e.taken_at, e.name), reverse=True)
        chosen = plan_group(good, now=now, limits=limits)
        keep |= chosen
        # A failed check could be the checker's fault: without enough good copies, keep them all.
        keep.update(broken if len(chosen) < MIN_KEEP else broken[:KEEP_UNRESTORABLE])
    unchecked = [entry for entry in keep - settled if known(entry) is None]
    unchecked.sort(key=lambda entry: (entry.taken_at, entry.name), reverse=True)
    return keep, set(entries) - keep, unchecked


def _remove_leftovers(directory: Path, *, now: float) -> None:
    """Remove half-written files left by a crash. The caller holds the storage lock."""
    for path in directory.glob(".autopsy-backup-*.tmp"):
        try:
            info = path.lstat()
            if stat.S_ISREG(info.st_mode) and now - info.st_mtime >= LEFTOVER_SECONDS:
                path.unlink()
        except OSError:
            continue


def prune_backups(
    *, app_support: str | Path, validate: Validator, verified: str | Path | None = None,
    dry_run: bool = False, check_seconds: float | None = None, now: datetime | None = None,
) -> dict[str, Any]:
    """Apply the limits to the default Backups folder.

    `verified` is a snapshot the caller just validated. `check_seconds` caps the time
    spent checking snapshots, so a write never waits long: unfinished work is picked
    up by the next run, and nothing is deleted until every kept snapshot has passed.
    """
    app_support = Path(app_support).expanduser()
    directory = app_support / "Backups"
    report: dict[str, Any] = {"status": "ok", "dry_run": dry_run, "removed": 0, "removed_bytes": 0}
    if not retention_enabled():
        return {**report, "status": "disabled"}
    if not directory.is_dir():
        return {**report, "kept": 0, "kept_bytes": 0}
    if os.path.lexists(directory / KEEP_SUFFIX):  # a whole folder set aside, whoever writes to it
        return {**report, "status": "disabled", "reason": f"{directory / KEEP_SUFFIX} keeps everything"}
    limits = retention_limits()
    checks_path = app_support / "Config" / "backup-checks.json"
    started = time.monotonic()
    fixed_now = now

    with _prune_lock(app_support) as owner:
        if not owner:
            return {**report, "status": "busy", "reason": "another process is pruning"}
        checks = _load_checks(checks_path)

        def current() -> datetime:
            return fixed_now or datetime.now(timezone.utc)

        def record(entry: Snapshot, restorable: bool) -> None:
            checks[entry.name] = {
                "sha256": entry.sha256, "bytes": entry.bytes, "mtime_ns": entry.mtime_ns,
                "restorable": restorable, "checked_at": current().isoformat(),
            }

        def save_checks() -> None:
            present = {path.name for path in directory.glob("autopsy-memory-*.json")}
            kept = {name: value for name, value in checks.items() if name in present}
            backup_storage._atomic_write_bytes(
                checks_path, backup_storage._json_bytes({"schema_version": 1, "checks": kept}), replace=True)

        def survey() -> tuple[list[Snapshot], int, set[Snapshot], set[Snapshot], list[Snapshot]]:
            at = current()
            entries, others = list_snapshots(directory, now=at)
            return entries, others, *_plan(
                entries, lambda entry: _known_result(checks, entry, now=at), now=at, limits=limits)

        if verified is not None:
            for entry in list_snapshots(directory, now=current())[0]:
                if entry.name == Path(verified).name:
                    record(entry, True)

        # Check what the plan keeps. A failure changes the plan, so plan again each time.
        pending = False
        checked = 0
        while True:
            entries, others, keep, remove, unchecked = survey()
            if not remove or not unchecked:
                break
            # Always check at least one, so every run makes progress.
            if checked and check_seconds is not None and time.monotonic() - started >= check_seconds:
                pending = True
                break
            record(unchecked[0], _check(unchecked[0], validate))
            checked += 1

        if pending:
            report.update(status="checking", reason="older snapshots are still being checked; nothing was deleted",
                          unchecked=len(unchecked))
        elif remove and not dry_run:
            with backup_storage._storage_lock(app_support):
                # Other processes may have added snapshots while the checks ran. Plan again under
                # their lock, and only delete if everything the new plan keeps is already checked.
                entries, others, keep, remove, unchecked = survey()
                if unchecked:
                    report.update(status="checking", reason="new snapshots arrived; nothing was deleted", unchecked=len(unchecked))
                else:
                    errors: list[str] = []
                    for entry in sorted(remove, key=lambda e: e.taken_at):
                        try:
                            # Snapshot first: a crash here leaves a stray sidecar, not a snapshot
                            # that can no longer be verified.
                            entry.path.unlink()
                            report["removed"] += 1
                            report["removed_bytes"] += entry.bytes
                            backup_storage.backup_manifest_path(entry.path).unlink(missing_ok=True)
                        except OSError as exc:
                            errors.append(f"{entry.name}: {exc}")
                    if errors:
                        report.update(status="error", errors=errors[:5])
                    if report["removed"]:
                        backup_storage._fsync_directory(directory)
        if dry_run and not pending:
            report.update(would_remove=len(remove), would_remove_bytes=sum(e.bytes for e in remove),
                          would_remove_files=[e.name for e in sorted(remove, key=lambda e: e.taken_at)])
        elif not dry_run:
            with backup_storage._storage_lock(app_support):
                _remove_leftovers(directory, now=current().timestamp())
        save_checks()
        report.update(
            kept=len(keep), kept_bytes=sum(entry.bytes for entry in keep), not_managed=others,
            unrestorable=sum(_known_result(checks, entry, now=current()) is False for entry in entries if entry in keep),
        )
        if keep:
            report["oldest"] = min(entry.taken_at for entry in keep).isoformat(timespec="seconds")
            report["newest"] = max(entry.taken_at for entry in keep).isoformat(timespec="seconds")
    return report


def prune_after_write(*, app_support: str | Path, validate: Validator, verified: str | Path | None = None) -> dict[str, Any]:
    """Prune after a successful backup. A cleanup problem must never fail the write it follows."""
    try:
        return prune_backups(app_support=app_support, validate=validate, verified=verified, check_seconds=3.0)
    except Exception as exc:
        return {"status": "error", "error": str(exc), "removed": 0}
