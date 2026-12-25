"""Asks the Mac mini to run a script of this repository at this commit, waits
for it, and ends the way it ended. See action.yml; standard library only.

The Mac takes its jobs from a private repository (RUNS), which checks what it
is asked: the app's key alone runs nothing but commits already on the branches
of the repositories it knows."""

import base64
import calendar
import io
import json
import os
import pathlib
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile

RUNS = "naveenshaji/mac-mini-ci"
API = "https://api.github.com"
LONGEST = 340 * 60  # a job here may take 6 hours, waiting included
FRESH = 14 * 86400  # a test that passed this lately needn't run again
STATE = pathlib.Path(os.environ.get("RUNNER_TEMP", tempfile.gettempdir())) / "mac-mini-run"


def end(line):
    print(f"::error title=Mac mini::{line}", flush=True)
    sys.exit(1)


class App:
    """Requests as the GitHub App, whose tokens last an hour."""

    def __init__(self):
        self.id, self.key = os.environ.get("MAC_MINI_APP", ""), os.environ.get("MAC_MINI_KEY", "")
        if not self.id or not self.key:
            end("no key here for the Mac mini, so nothing ran on a Mac. (GitHub gives none to pull requests from "
                "outside or from Dependabot: a maintainer puts those on a branch here first.)")
        self.until = 0.0

    def jwt(self):
        part = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=")
        now = int(time.time())
        text = part(b'{"alg":"RS256","typ":"JWT"}') + b"." + part(
            json.dumps({"iat": now - 60, "exp": now + 540, "iss": self.id}).encode())
        with tempfile.NamedTemporaryFile() as key:  # (only this account can read it)
            key.write(self.key.encode())
            key.flush()
            sig = subprocess.run(["openssl", "dgst", "-sha256", "-sign", key.name], input=text, capture_output=True, check=True)
        return (text + b"." + part(sig.stdout)).decode()

    def token(self):
        if time.time() > self.until:
            jwt = self.jwt()
            home = send("GET", f"/repos/{RUNS}/installation", jwt)["id"]
            ask = {"repositories": [RUNS.split("/")[1]], "permissions": {"actions": "write"}}
            self.value = send("POST", f"/app/installations/{home}/access_tokens", jwt, ask)["token"]
            print(f"::add-mask::{self.value}", flush=True)
            self.until = time.time() + 45 * 60
        return self.value

    def __call__(self, method, path, body=None, raw=False):
        return send(method, f"/repos/{RUNS}/actions{path}", self.token(), body, raw)


class Unauthorized(urllib.request.HTTPRedirectHandler):
    """A file's address carries its own permission: the token isn't sent on."""

    def redirect_request(self, req, *rest):
        new = super().redirect_request(req, *rest)
        if new:
            new.remove_header("Authorization")
        return new


def send(method, path, token, body=None, raw=False):
    """One request, tried again for a few minutes when GitHub doesn't answer."""
    req = urllib.request.Request(API + path, method=method, data=json.dumps(body).encode() if body is not None else None, headers={
        "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "mac-mini-action"})
    for wait in (5, 15, 30, 60, 120, None):
        try:
            with urllib.request.build_opener(Unauthorized).open(req, timeout=60) as r:
                got = r.read()
                return got if raw else json.loads(got or b"null")
        except urllib.error.HTTPError as e:
            # (A dispatch isn't sent twice: it may have arrived.)
            if e.code < 500 or wait is None or method == "POST":
                raise
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if wait is None or method == "POST":
                raise
        time.sleep(wait)


def git(*args):
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout.strip()


def summary(line):
    if path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(path, "a") as f:
            f.write(line + "\n")


def say(line):
    print(f"[{time.strftime('%H:%M:%S')}] {line}", flush=True)


def earlier(app, title):
    """A run of the same script on the same files: one that passed, else one under way."""
    runs = app("GET", "/workflows/run.yml/runs?per_page=100")["workflow_runs"]
    runs = [r for r in runs if r["display_title"] == title]
    new = lambda r: time.time() - calendar.timegm(time.strptime(r["created_at"], "%Y-%m-%dT%H:%M:%SZ")) < FRESH
    passed = [r for r in runs if r["conclusion"] == "success" and new(r)]
    return (passed or [r for r in runs if r["status"] != "completed"] or [None])[0]


def follow(app, run):
    """Waits for a run to end: how it ended."""
    start, last = time.time(), None
    while True:
        r = app("GET", f"/runs/{run}")
        if r["status"] != last:
            last = r["status"]
            say({"completed": f"ended: {r['conclusion']}", "in_progress": "on the Mac mini (it may still wait there for an app build, which goes first)"}
                .get(last, "waiting for the Mac mini: it is busy with another job, or off"))
        if last == "completed":
            return r["conclusion"]
        if time.time() - start > LONGEST:
            app("POST", f"/runs/{run}/cancel")
            end(f"gave up after {LONGEST // 3600} hours, so nothing passed. " + (
                "It was making way for app builds on the Mac mini, or still running." if last == "in_progress"
                else "The Mac mini never took it: it is off, can't be reached, or was busy with other jobs."))
        time.sleep(15)


def files(app, run):
    """What the run left: its log, and the files for `out`."""
    found = [a for a in app("GET", f"/runs/{run}/artifacts")["artifacts"] if a["name"] == "result" and not a["expired"]]
    if not found:
        return None
    return zipfile.ZipFile(io.BytesIO(app("GET", f"/artifacts/{found[0]['id']}/zip", raw=True)))


def run():
    e = lambda name: os.environ.get(f"MAC_MINI_{name}", "")
    app = App()
    repo, sha, tree = os.environ["GITHUB_REPOSITORY"], git("rev-parse", "HEAD"), git("rev-parse", "HEAD^{tree}")
    # A pull request's own commit, not GitHub's merge of it, which is on no branch.
    with open(os.environ["GITHUB_EVENT_PATH"]) as f:
        head = json.load(f).get("pull_request", {}).get("head", {}).get("sha")
    if head and head != sha:
        git("fetch", "-q", "--depth", "1", "origin", head)
        sha, tree = head, git("rev-parse", f"{head}^{{tree}}")
    kind, script, of = e("KIND"), e("SCRIPT"), e("FROM")
    title = f"{kind} {repo} {tree} {script}" + (f" from {of}" if of else "")
    number = ending = None
    # The same files aren't tested twice, whichever branch, pull request or
    # tag they came with.
    if kind == "test" and not of and (r := earlier(app, title)):
        number, ending = r["id"], r["conclusion"]
        if ending == "success":
            say(f"these files already passed {script} on the Mac mini: run {number}, {r['created_at']}")
            summary(f"`{script}` passed on the Mac mini for these files on {r['created_at']} (run {number}); not run again.")
        else:
            say(f"these files are already on their way through {script}: run {number}")
            ending = follow(app, number)
            if ending == "cancelled":  # with the workflow that had asked for it
                number = None
    if not number:
        got = app("POST", "/workflows/run.yml/dispatches", {"ref": "main", "return_run_details": True, "inputs": {
            "repository": repo, "sha": sha, "tree": tree, "script": script, "kind": kind,
            "minutes": e("MINUTES"), "homebrew": e("HOMEBREW"), "from_run": of}})
        number = got["workflow_run_id"]
        STATE.write_text(str(number))
        say(f"asked for {script} at {sha[:9]}: run {number}")

        def ended(*_):
            app("POST", f"/runs/{number}/cancel")
            STATE.unlink(missing_ok=True)
            sys.exit(130)

        signal.signal(signal.SIGINT, ended)
        signal.signal(signal.SIGTERM, ended)
        ending = follow(app, number)
        STATE.unlink(missing_ok=True)
    left = files(app, number)
    if left and "log.txt" in left.namelist():
        print(f"\n---- {script} on the Mac mini, run {number} ----")
        sys.stdout.flush()
        sys.stdout.buffer.write(left.read("log.txt"))
        print("----", flush=True)
    if ending != "success":
        end(f"{script} on the Mac mini: {ending} (run {number})")
    if to := e("OUT"):
        names = [n for n in left.namelist() if n.startswith("out/") and not n.endswith("/")] if left else []
        if not names:
            end(f"run {number} left no files")
        for n in names:
            path = pathlib.Path(to) / n.removeprefix("out/")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(left.read(n))
            say(f"{path}, {path.stat().st_size:,} bytes")
    if path := os.environ.get("GITHUB_OUTPUT"):
        with open(path, "a") as f:
            f.write(f"run={number}\n")


def cancel():
    if STATE.exists():
        App()("POST", f"/runs/{STATE.read_text()}/cancel")
        say(f"run {STATE.read_text()} on the Mac mini is cancelled")


{"run": run, "cancel": cancel}[sys.argv[1]]()
