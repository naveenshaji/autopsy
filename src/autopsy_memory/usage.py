"""Usage events: what memory served, and what agents opened, rated and wrote.

Each event is one JSON line appended to ``<app support>/Usage/events-YYYY-MM.jsonl``.
Measuring never writes to the memory graph, so it costs no database save and no
backup. Recording never raises: a full disk or a read-only folder must not break
a recall.

Events:

- ``recall``: one recall answered (``surface`` says who asked: ``cli``, ``mcp``,
  ``worker`` for direct worker clients, or what the client sent, such as
  ``contextos-auto``), with the moments served and an estimate of their tokens.
- ``inject``: what a host actually put into an agent's context from a recall
  (only the host knows this; ContextOS records it).
- ``search``: a consult or graph search, with the keys it returned.
- ``open``: one memory read in full (``autopsy item``).
- ``feedback``: an agent's rating of one memory, with its reason.
- ``write``: a note an agent wrote.

``autopsy usage`` summarizes them.
"""

from __future__ import annotations

import json
import os
import sys
import uuid
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

# Appends below PIPE_BUF (4096) land whole even with several writers at once.
MAX_LINE_BYTES = 3800
KEEP_MONTHS = 13
RATINGS = ("useful", "not-useful", "neutral")
RATING_ALIASES = {
    "useful": "useful",
    "helpful": "useful",
    "not-useful": "not-useful",
    "not_useful": "not-useful",
    "notuseful": "not-useful",
    "unhelpful": "not-useful",
    "useless": "not-useful",
    "neutral": "neutral",
}
# Enough ratings to say anything about usefulness.
MIN_RATINGS_FOR_VERDICT = 30

_pruned_dirs: set[str] = set()


def usage_dir() -> Path:
    override = os.environ.get("AUTOPSY_USAGE_DIR")
    if override:
        return Path(override).expanduser()
    app_support = os.environ.get("AUTOPSY_APP_SUPPORT_DIR")
    if app_support:
        return Path(app_support).expanduser() / "Usage"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Autopsy" / "Usage"
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "autopsy" / "Usage"


def enabled() -> bool:
    return str(os.environ.get("AUTOPSY_USAGE_LOG", "1")).strip().lower() not in {"0", "false", "no", "off"}


def normalize_rating(value: Any) -> str:
    return RATING_ALIASES.get(str(value or "").strip().lower(), "")


# Hosts that start Autopsy for an agent (ContextOS sets these on each thread's MCP
# server) say who is calling; Claude Code's own session id is the fallback.
CALLER_ENVIRONMENT = (
    ("client", "AUTOPSY_CLIENT"),
    ("session", "AUTOPSY_CLIENT_SESSION"),
    ("thread", "AUTOPSY_CLIENT_THREAD"),
    ("role", "AUTOPSY_CLIENT_ROLE"),
    ("area", "AUTOPSY_CLIENT_AREA"),
)
CALLER_FIELDS = tuple(field for field, _name in CALLER_ENVIRONMENT)


def current_session() -> str:
    """The calling agent session as a memory stable key, when the environment says."""
    explicit = str(os.environ.get("AUTOPSY_CLIENT_SESSION") or "").strip()
    if explicit:
        return explicit
    session_id = str(os.environ.get("CLAUDE_CODE_SESSION_ID") or "").strip()
    return f"claude-session:{session_id}" if session_id else ""


def caller_fields() -> dict[str, str]:
    """Who is calling, from this process's environment: client, session, thread, role, area."""
    fields = {field: str(os.environ.get(name) or "").strip() for field, name in CALLER_ENVIRONMENT}
    fields["session"] = current_session()
    if not fields["thread"]:
        fields["thread"] = str(os.environ.get("CONTEXTOS_THREAD") or "").strip()
    return {key: value for key, value in fields.items() if value}


def caller_from_request(request: dict[str, Any] | None, *, include_environment: bool = True) -> dict[str, str]:
    """Caller fields a client sent with a request, over this process's own environment.

    The shared worker passes ``include_environment=False``: it inherits the environment
    of whichever agent's process started it, which says nothing about who asked now.
    """
    fields = caller_fields() if include_environment else {}
    for field in CALLER_FIELDS:
        value = str((request or {}).get(field) or "").strip()
        if value:
            fields[field] = value
    return fields


def project_of(folder: str | Path) -> str:
    """The project a folder belongs to: its repository's name (a worktree's main repository),
    else the folder's own. Someone's home folder is no project."""
    try:
        here = Path(folder).expanduser()
        home = Path.home()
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


def current_project() -> str:
    explicit = str(os.environ.get("AUTOPSY_CLIENT_PROJECT") or "").strip()
    try:
        return explicit or project_of(Path.cwd())
    except OSError:
        return ""


def caller_origin() -> dict[str, str]:
    """What the caller is working on: a host's ``area`` for it and its ``project`` folder."""
    fields = {"area": str(os.environ.get("AUTOPSY_CLIENT_AREA") or "").strip(), "project": current_project()}
    return {key: value for key, value in fields.items() if value}


def origin_from_request(request: dict[str, Any] | None) -> dict[str, str]:
    """``caller_origin`` as a client sent it (``project`` in a recall already means a filter)."""
    fields = {"area": str((request or {}).get("area") or "").strip(),
              "project": str((request or {}).get("caller_project") or "").strip()}
    return {key: value for key, value in fields.items() if value}


def recorded_areas(days: float = 180) -> dict[str, dict[str, str]]:
    """Which area each session, and each note's author, worked in, as far as past events say."""
    areas: dict[str, dict[str, str]] = {"sessions": {}, "notes": {}}
    for event in read_events(days=days):
        area = str(event.get("area") or "")
        if not area:
            continue
        if event.get("session"):
            areas["sessions"][str(event["session"])] = area
        if event.get("event") == "write" and event.get("key"):
            areas["notes"][str(event["key"])] = area
    return areas


def new_recall_id() -> str:
    return "r-" + uuid.uuid4().hex[:12]


def estimate_tokens(chars: int) -> int:
    return (max(0, int(chars or 0)) + 3) // 4


IMPORTED_KINDS = frozenset({"passage", "timeline_event", "timeline"})


def item_origin(kind: str, source: str, session_title: str = "", role: str = "") -> str:
    """Where a memory came from, in the words analytics groups by: ``note`` for anything
    an agent or person wrote, ``contextos-report`` for a worker's turn as its orchestrator
    saw it, else the conversation source it was imported from."""
    source = str(source or "").strip()
    kind = str(kind or "").strip()
    if (kind and kind not in IMPORTED_KINDS) or source in {"graph_note", "note"}:
        return "note"
    if role == "report":
        return "contextos-report"
    if source == "claude-code":
        return "contextos-thread" if str(session_title or "").startswith("ContextOS · ") else "claude-code"
    return source or "unknown"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _fit(entry: dict[str, Any]) -> str:
    line = json.dumps(entry, separators=(",", ":"), ensure_ascii=False, default=str)
    if len(line.encode("utf-8")) <= MAX_LINE_BYTES:
        return line
    for field, limit in (("query", 120), ("reason", 200), ("query", 40), ("reason", 60)):
        if isinstance(entry.get(field), str):
            entry[field] = entry[field][:limit]
    while isinstance(entry.get("results"), list) and entry["results"]:
        line = json.dumps(entry, separators=(",", ":"), ensure_ascii=False, default=str)
        if len(line.encode("utf-8")) <= MAX_LINE_BYTES:
            return line
        entry["results"] = entry["results"][:-1]
        entry["truncated"] = True
    for field in ("keys",):
        while isinstance(entry.get(field), list) and entry[field]:
            line = json.dumps(entry, separators=(",", ":"), ensure_ascii=False, default=str)
            if len(line.encode("utf-8")) <= MAX_LINE_BYTES:
                return line
            entry[field] = entry[field][:-1]
            entry["truncated"] = True
    return json.dumps(entry, separators=(",", ":"), ensure_ascii=False, default=str)[: MAX_LINE_BYTES - 1]


def _month(value: datetime) -> str:
    return value.strftime("%Y-%m")


def _prune_once(directory: Path, now: datetime) -> None:
    key = str(directory)
    if key in _pruned_dirs:
        return
    _pruned_dirs.add(key)
    oldest = now.year * 12 + now.month - KEEP_MONTHS
    for path in directory.glob("events-*.jsonl"):
        try:
            year, month = path.stem.split("-", 1)[1].split("-")
            if int(year) * 12 + int(month) < oldest:
                path.unlink()
        except (ValueError, OSError):
            continue


def record(event: str, **fields: Any) -> None:
    """Append one usage event. Never raises."""
    if not enabled():
        return
    try:
        now = _now()
        entry: dict[str, Any] = {"ts": now.isoformat(timespec="seconds").replace("+00:00", "Z"), "event": str(event)}
        for key, value in fields.items():
            if value is None or value == "" or value == [] or value == {}:
                continue
            entry[key] = value
        line = _fit(entry)
        directory = usage_dir()
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"events-{_month(now)}.jsonl"
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, (line + "\n").encode("utf-8"))
        finally:
            os.close(fd)
        _prune_once(directory, now)
    except Exception:
        return


def recall_results(results: Iterable[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """The served moments as compact event entries, and the characters they carry."""
    entries: list[dict[str, Any]] = []
    total = 0
    for rank, result in enumerate(results, start=1):
        chars = len(str(result.get("title") or "")) + sum(len(str(passage or "")) for passage in result.get("passages") or [])
        total += chars
        entries.append({
            "key": str(result.get("stable_key") or ""),
            "kind": str(result.get("kind") or ""),
            "origin": item_origin(str(result.get("kind") or ""), str(result.get("source") or ""),
                                  str(result.get("session_title") or ""), str(result.get("role") or "")),
            "project": str(result.get("project") or ""),
            "rank": rank,
            "score": result.get("score"),
            "chars": chars,
        })
    return entries, total


def record_recall(
    payload: dict[str, Any],
    *,
    surface: str,
    caller: dict[str, str] | None = None,
    reply_chars: int | None = None,
    took_s: float | None = None,
) -> str:
    """Record a recall answered with ``payload`` and stamp it with a recall id."""
    recall_id = str(payload.get("recall_id") or new_recall_id())
    payload["recall_id"] = recall_id
    entries, chars = recall_results(payload.get("results") or [])
    record(
        "recall",
        recall_id=recall_id,
        surface=surface or "unknown",
        **(caller if caller is not None else caller_fields()),
        query=str(payload.get("query") or "")[:160],
        results=entries,
        served_chars=chars,
        served_tokens=estimate_tokens(chars),
        reply_tokens=estimate_tokens(reply_chars) if reply_chars is not None else None,
        took_s=round(float(took_s), 3) if took_s is not None else None,
    )
    return recall_id


# ---------------------------------------------------------------------------
# Reading and summarizing


def read_events(*, days: float | None = 30, now: datetime | None = None, directory: Path | None = None) -> list[dict[str, Any]]:
    now = now or _now()
    directory = directory or usage_dir()
    since = now - timedelta(days=days) if days else None
    events: list[dict[str, Any]] = []
    if not directory.is_dir():
        return events
    for path in sorted(directory.glob("events-*.jsonl")):
        if since is not None:
            try:
                year, month = (int(part) for part in path.stem.split("-", 1)[1].split("-"))
            except ValueError:
                continue
            if (year, month) < (since.year, since.month):
                continue
        try:
            handle = path.open(encoding="utf-8", errors="replace")
        except OSError:
            continue
        with handle:
            for line in handle:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                if since is not None:
                    try:
                        at = datetime.fromisoformat(str(event.get("ts") or "").replace("Z", "+00:00"))
                    except ValueError:
                        continue
                    if at < since:
                        continue
                events.append(event)
    return events


def _percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int(fraction * len(ordered)))], 3)


def _ratio(part: int | float, whole: int | float) -> float | None:
    return round(part / whole, 3) if whole else None


def _rating_counts() -> dict[str, int]:
    return {"useful": 0, "not-useful": 0, "neutral": 0}


def summarize(events: list[dict[str, Any]], *, days: float | None = 30) -> dict[str, Any]:
    recalls = [event for event in events if event.get("event") == "recall"]
    injects = [event for event in events if event.get("event") == "inject"]
    opens = [event for event in events if event.get("event") == "open"]
    feedback = [event for event in events if event.get("event") == "feedback"]
    writes = [event for event in events if event.get("event") == "write"]
    searches = [event for event in events if event.get("event") == "search"]

    # What each served key was, so ratings and opens can be grouped by where it came from.
    served_meta: dict[str, dict[str, str]] = {}
    served_by_origin: Counter[str] = Counter()
    served_by_kind: Counter[str] = Counter()
    served_by_surface: Counter[str] = Counter()
    served_keys: set[str] = set()
    served_tokens_by_surface: Counter[str] = Counter()
    empty = 0
    latencies: list[float] = []
    for event in recalls:
        surface = str(event.get("surface") or "unknown")
        results = event.get("results") or []
        if not results:
            empty += 1
        served_by_surface[surface] += 1
        served_tokens_by_surface[surface] += int(event.get("served_tokens") or 0)
        if event.get("took_s") is not None:
            try:
                latencies.append(float(event["took_s"]))
            except (TypeError, ValueError):
                pass
        for result in results:
            key = str(result.get("key") or "")
            if not key:
                continue
            served_keys.add(key)
            origin = str(result.get("origin") or "unknown")
            kind = str(result.get("kind") or "unknown")
            served_meta.setdefault(key, {"origin": origin, "kind": kind})
            served_by_origin[origin] += 1
            served_by_kind[kind] += 1

    items_served = sum(len(event.get("results") or []) for event in recalls)
    served_tokens = sum(int(event.get("served_tokens") or 0) for event in recalls)
    injected_tokens = sum(int(event.get("tokens") or estimate_tokens(int(event.get("chars") or 0))) for event in injects)
    injected_items = sum(len(event.get("keys") or []) for event in injects)
    hints = sum(1 for event in injects if event.get("hint") and not event.get("keys"))

    searched_keys = {str(key) for event in searches for key in (event.get("keys") or []) if key}
    opened_keys = {str(event.get("key") or "") for event in opens if event.get("key")}
    opened_served = opened_keys & served_keys

    ratings = _rating_counts()
    by_origin: dict[str, dict[str, int]] = defaultdict(_rating_counts)
    by_kind: dict[str, dict[str, int]] = defaultdict(_rating_counts)
    by_surface: dict[str, dict[str, int]] = defaultdict(_rating_counts)
    rated_keys: set[str] = set()
    reasons: list[dict[str, Any]] = []
    for event in feedback:
        rating = normalize_rating(event.get("rating"))
        if not rating:
            continue
        key = str(event.get("key") or "")
        rated_keys.add(key)
        meta = served_meta.get(key, {})
        origin = str(event.get("origin") or meta.get("origin") or "unknown")
        kind = str(event.get("kind") or meta.get("kind") or "unknown")
        ratings[rating] += 1
        by_origin[origin][rating] += 1
        by_kind[kind][rating] += 1
        by_surface[str(event.get("surface") or "unknown")][rating] += 1
        if event.get("reason"):
            reasons.append({"ts": event.get("ts"), "key": key, "rating": rating, "origin": origin, "reason": event.get("reason")})

    def with_rates(groups: dict[str, dict[str, int]], served: Counter[str] | None = None) -> dict[str, dict[str, Any]]:
        table: dict[str, dict[str, Any]] = {}
        for name in sorted(set(groups) | set(served or {})):
            counts = groups.get(name) or _rating_counts()
            judged = counts["useful"] + counts["not-useful"]
            row: dict[str, Any] = dict(counts)
            if served is not None:
                row["served"] = int(served.get(name, 0))
            row["useful_rate"] = _ratio(counts["useful"], judged)
            table[name] = row
        return table

    write_kinds = Counter(str(event.get("kind") or "unknown") for event in writes)
    write_surfaces = Counter(str(event.get("surface") or "unknown") for event in writes)
    judged = ratings["useful"] + ratings["not-useful"]
    context_tokens = injected_tokens if injects else served_tokens
    sessions_recalled = {str(event.get("session") or "") for event in recalls if event.get("session")}
    sessions_rating = {str(event.get("session") or "") for event in feedback if event.get("session")}

    signals: list[str] = []
    if not events:
        signals.append("No usage recorded yet in this window.")
    if judged < MIN_RATINGS_FOR_VERDICT:
        signals.append(f"Only {judged} useful/not-useful ratings so far; at least {MIN_RATINGS_FOR_VERDICT} are needed before usefulness means much.")
    else:
        signals.append(f"{round(100 * ratings['useful'] / judged)}% of rated memories were useful ({ratings['useful']} of {judged}).")
    if served_keys:
        signals.append(f"{round(100 * len(rated_keys & served_keys) / len(served_keys))}% of served memories were rated and {round(100 * len(opened_served) / len(served_keys))}% opened in full.")
    if recalls and empty:
        signals.append(f"{round(100 * empty / len(recalls))}% of recalls found nothing.")
    if not injects and served_by_surface:
        signals.append("No inject events: context tokens are estimated from what recall served, not what the host injected.")

    return {
        "window_days": days,
        "events": len(events),
        "first_event_at": min((str(event.get("ts") or "") for event in events), default=None),
        "last_event_at": max((str(event.get("ts") or "") for event in events), default=None),
        "recall": {
            "count": len(recalls),
            "by_surface": dict(served_by_surface),
            "empty": empty,
            "items_served": items_served,
            "distinct_items_served": len(served_keys),
            "served_by_origin": dict(served_by_origin),
            "served_by_kind": dict(served_by_kind),
            "served_tokens": served_tokens,
            "served_tokens_by_surface": dict(served_tokens_by_surface),
            "sessions": len(sessions_recalled),
            "latency_p50_s": _percentile(latencies, 0.5),
            "latency_p95_s": _percentile(latencies, 0.95),
        },
        "inject": {
            "count": len(injects),
            "blocks": len(injects) - hints,
            "hints": hints,
            "items": injected_items,
            "tokens": injected_tokens,
            "tokens_per_inject": round(injected_tokens / len(injects)) if injects else None,
        },
        "search": {
            "count": len(searches),
            "by_tool": dict(Counter(str(event.get("tool") or "unknown") for event in searches)),
            "by_surface": dict(Counter(str(event.get("surface") or "unknown") for event in searches)),
            "empty": sum(1 for event in searches if not event.get("keys")),
        },
        "open": {
            "count": len(opens),
            "distinct_items": len(opened_keys),
            "of_served": len(opened_served),
            "of_searched": len(opened_keys & searched_keys),
            "open_rate": _ratio(len(opened_served), len(served_keys)),
        },
        "feedback": {
            "count": sum(ratings.values()),
            "ratings": ratings,
            "useful_rate": _ratio(ratings["useful"], judged),
            "distinct_items": len(rated_keys),
            "rated_of_served": len(rated_keys & served_keys),
            "rate_rate": _ratio(len(rated_keys & served_keys), len(served_keys)),
            "sessions": len(sessions_rating),
            "by_origin": with_rates(by_origin, served_by_origin),
            "by_kind": with_rates(by_kind, served_by_kind),
            "by_surface": with_rates(by_surface),
            "recent_reasons": sorted(reasons, key=lambda row: str(row.get("ts") or ""))[-8:],
        },
        "writes": {
            "count": len(writes),
            "by_kind": dict(write_kinds),
            "by_surface": dict(write_surfaces),
            "with_relations": sum(1 for event in writes if int(event.get("relations") or 0) > 0),
        },
        "cost": {
            "context_tokens": context_tokens,
            "context_tokens_source": "inject" if injects else "served",
            "tokens_per_useful": round(context_tokens / ratings["useful"]) if ratings["useful"] else None,
        },
        "signals": signals,
    }


def summary_text(summary: dict[str, Any]) -> str:
    recall = summary["recall"]
    inject = summary["inject"]
    opened = summary["open"]
    rated = summary["feedback"]
    writes = summary["writes"]
    cost = summary["cost"]

    def pct(value: float | None) -> str:
        return "n/a" if value is None else f"{round(100 * value)}%"

    window = f"last {summary['window_days']:g} days" if summary.get("window_days") else "all time"
    lines = [f"Autopsy usage, {window} ({summary['events']} events)"]
    surfaces = ", ".join(f"{name} {count}" for name, count in sorted(recall["by_surface"].items(), key=lambda pair: -pair[1])) or "none"
    lines.append(f"Recalls: {recall['count']} ({surfaces}); {recall['empty']} empty; {recall['items_served']} moments served, {recall['distinct_items_served']} distinct; ~{recall['served_tokens']} tokens served")
    if inject["count"]:
        lines.append(
            f"Injected: {inject['blocks']} memory blocks with {inject['items']} moments and {inject['hints']} search hints, "
            f"~{inject['tokens']} tokens (~{inject['tokens_per_inject']} each)"
        )
    if summary["search"]["count"]:
        tools = ", ".join(f"{name} {count}" for name, count in sorted(summary["search"]["by_tool"].items()))
        lines.append(f"Searches: {summary['search']['count']} ({tools}); {summary['search']['empty']} empty")
    lines.append(f"Opened in full: {opened['count']} ({opened['of_served']} of served moments, {pct(opened['open_rate'])})")
    ratings = rated["ratings"]
    lines.append(
        f"Rated: {rated['count']} (useful {ratings['useful']}, not useful {ratings['not-useful']}, neutral {ratings['neutral']}); "
        f"useful rate {pct(rated['useful_rate'])}; {pct(rated['rate_rate'])} of served moments rated"
    )
    for name, row in sorted(rated["by_origin"].items(), key=lambda pair: -(pair[1].get("served") or 0)):
        lines.append(f"  {name}: served {row.get('served', 0)}, useful {row['useful']}, not useful {row['not-useful']}, useful rate {pct(row['useful_rate'])}")
    kinds = ", ".join(f"{name} {count}" for name, count in sorted(writes["by_kind"].items(), key=lambda pair: -pair[1])) or "none"
    lines.append(f"Notes written: {writes['count']} ({kinds}); {writes['with_relations']} with relations")
    per_useful = "n/a" if cost["tokens_per_useful"] is None else f"~{cost['tokens_per_useful']}"
    lines.append(f"Context cost: ~{cost['context_tokens']} tokens ({cost['context_tokens_source']}); {per_useful} tokens per useful rating")
    for row in rated["recent_reasons"][-5:]:
        lines.append(f"  {row['rating']}: {str(row['reason'])[:120]} [{row['key']}]")
    lines.extend(summary["signals"])
    return "\n".join(lines)


def report(days: float | None = 30) -> dict[str, Any]:
    """The usage summary for the last ``days`` days (all recorded time when ``None``)."""
    summary = summarize(read_events(days=days), days=days)
    summary["path"] = str(usage_dir())
    summary["logging"] = enabled()
    return summary
