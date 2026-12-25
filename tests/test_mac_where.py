import importlib.util
import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
REPO = "naveenshaji/autopsy"
TIP, HEAD, OTHER = "a" * 40, "b" * 40, "c" * 40


def load():
    spec = importlib.util.spec_from_file_location("autopsy_mac_where", ROOT / "scripts" / "mac-where.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


mac_where = load()


def pull(repo=REPO, user="naveenshaji", ref="work", merge=TIP, head=HEAD, merged_at="2026-12-26T00:00:00Z", number=12):
    return {
        "number": number,
        "merged_at": merged_at,
        "merge_commit_sha": merge,
        "user": user and {"login": user},
        "head": {"sha": head, "ref": ref, "repo": repo and {"full_name": repo}},
    }


UNRELATED = pull(merge=OTHER, head="d" * 40, number=11)
FORK = pull("someone/autopsy", "someone")
GONE = pull(None, "someone")
DEPENDABOT = pull(user="dependabot[bot]", ref="dependabot/pip/redis-7")


def push(*commits, button=False):
    """A push of (commit, author's username) pairs, the last one its tip, which
    GitHub commits itself when it comes from the merge button."""
    commits = commits or ((TIP, "naveenshaji"),)
    listed = [{"id": sha, "author": {"username": who}, "committer": {"username": who}} for sha, who in commits]
    if button:
        listed[-1]["committer"] = {"username": "web-flow"}
    return {"after": commits[-1][0], "commits": listed}


OUTSIDE_PUSH = push((HEAD, "someone"), (TIP, "naveenshaji"), button=True)
# An outsider can write any name into their commits, the owner's too.
DISGUISED_PUSH = push((HEAD, "naveenshaji"), (TIP, "naveenshaji"), button=True)


def answers(pulls, passed=mac_where.CHECKS, run_head=HEAD, failed=()):
    """GitHub's answers; an exception is raised, anything else is returned as it is."""

    def get(path):
        if path.startswith("pulls?"):
            answer = pulls
        elif path.startswith("actions/workflows/ci.yml/runs?"):
            answer = {"workflow_runs": [{"id": 7, "head_sha": run_head}]}
        elif path.startswith("actions/runs/7/jobs"):
            jobs = [{"name": n, "conclusion": "success"} for n in passed] + [{"name": n, "conclusion": "failure"} for n in failed]
            answer = {"jobs": jobs}
        else:
            raise AssertionError(path)
        if isinstance(answer, Exception):
            raise answer
        return answer

    return get


def place(name, event, get=None):
    def none(path):
        raise AssertionError(f"asked for {path}")

    return mac_where.where(name, event, REPO, get or none)[0]


BAD_ANSWERS = {
    "no answer": OSError("timed out"),
    "not JSON": ValueError("Expecting value"),
    "nothing": None,
    "an empty list": [],
    "an empty object": {},
    "an error": {"message": "Not Found", "status": "404"},
    "a text": "<html>Unicorn!</html>",
    "a number": 0,
    "a list of nothing": [None],
    "a list of empty objects": [{}],
    "a list of texts": ["naveenshaji/autopsy"],
    "our own pull request, and one that makes no sense": [pull(), {}],
}


def with_a_field_missing(value, path=()):
    """Every copy of a JSON value with one field gone, or null in its place."""
    if isinstance(value, dict):
        for key in value:
            for null in (False, True):
                changed = dict(value)
                if null:
                    changed[key] = None
                else:
                    del changed[key]
                yield (*path, key, "null" if null else "missing"), changed
            for where, inner in with_a_field_missing(value[key], (*path, key)):
                yield where, {**value, key: inner}
    elif isinstance(value, list):
        yield (*path, "empty"), []
        for i, item in enumerate(value):
            yield (*path, i, "left out"), value[:i] + value[i + 1 :]
            for where, inner in with_a_field_missing(item, (*path, i)):
                yield where, [*value[:i], inner, *value[i + 1 :]]


class PullRequestTests(unittest.TestCase):
    def test_our_own_runs_on_the_mini(self):
        self.assertEqual(place("pull_request", {"pull_request": pull()}), "mini")

    def test_one_from_outside_runs_on_githubs_mac(self):
        for outside in (FORK, GONE, DEPENDABOT, pull(user="dependabot[bot]"), pull(ref="dependabot/pip/x"), pull(user=None)):
            with self.subTest(outside=outside):
                self.assertEqual(place("pull_request", {"pull_request": outside}), "github")

    def test_an_event_that_makes_no_sense_never_reaches_the_mini(self):
        for event in ({}, [], None, "x", {"pull_request": None}, {"pull_request": {}}, {"pull_request": {"head": {}}}):
            with self.subTest(event=event):
                self.assertEqual(place("pull_request", event), "github")

    def test_an_outside_one_with_any_field_missing_never_reaches_the_mini(self):
        for outside in (FORK, GONE, DEPENDABOT):
            for what, event in with_a_field_missing({"pull_request": outside}):
                # Dependabot's is known by its name and by its branch's: neither alone lets it in.
                with self.subTest(what=what):
                    self.assertEqual(place("pull_request", event), "github")

    def test_other_events_never_reach_the_mini(self):
        for name in ("pull_request_target", "workflow_dispatch", "schedule", ""):
            with self.subTest(name=name):
                self.assertEqual(place(name, {"pull_request": pull(), **push()}), "github")


class PushTests(unittest.TestCase):
    def test_our_own_runs_on_the_mini(self):
        self.assertEqual(place("push", push(), answers([UNRELATED])), "mini")
        self.assertEqual(place("push", push((HEAD, "naveenshaji"), (TIP, "naveenshaji")), answers([pull(), UNRELATED])), "mini")
        self.assertEqual(place("push", push((HEAD, "naveenshaji"), (TIP, "naveenshaji"), button=True), answers([pull()])), "mini")

    def test_our_own_merge_of_work_with_a_helpers_commits_runs_on_the_mini(self):
        self.assertEqual(place("push", OUTSIDE_PUSH, answers([pull()])), "mini")

    def test_an_outside_one_that_passed_on_githubs_mac_runs_nowhere(self):
        for outside in (FORK, GONE, DEPENDABOT):
            for event in (OUTSIDE_PUSH, DISGUISED_PUSH, push((TIP, "naveenshaji"))):  # (the last: squashed)
                with self.subTest(outside=outside, event=event):
                    self.assertEqual(place("push", event, answers([outside, UNRELATED])), "passed")

    def test_an_outside_one_that_isnt_shown_to_have_passed_runs_on_githubs_mac(self):
        one, *others = sorted(mac_where.CHECKS)
        for what, get in {
            "a check failed": answers([FORK], passed=others, failed=[one]),
            "a check is missing": answers([FORK], passed=others),
            "its checks had other names": answers([FORK], passed=["Homebrew formula"]),
            "the run is of another commit": answers([FORK], run_head=OTHER),
        }.items():
            with self.subTest(what=what):
                self.assertEqual(place("push", DISGUISED_PUSH, get), "github")

    def test_a_bad_answer_about_its_checks_sends_an_outside_one_to_githubs_mac(self):
        for which in ("actions/workflows", "actions/runs"):
            for what, bad in BAD_ANSWERS.items():

                def get(path, good=answers([FORK]), bad=bad):
                    if not path.startswith(which):
                        return good(path)
                    if isinstance(bad, Exception):
                        raise bad
                    return bad

                with self.subTest(which=which, what=what), mock.patch("builtins.print"):
                    self.assertEqual(place("push", DISGUISED_PUSH, get), "github")

    def test_a_bad_answer_about_pull_requests_sends_nothing_to_the_mini(self):
        for what, bad in BAD_ANSWERS.items():
            for event in (OUTSIDE_PUSH, DISGUISED_PUSH, push()):
                with self.subTest(what=what, event=event):
                    self.assertEqual(place("push", event, answers(bad)), "github")

    def test_an_outside_one_github_doesnt_know_as_merged_yet_never_reaches_the_mini(self):
        still_open = pull("someone/autopsy", "someone", merge=OTHER, merged_at=None)
        by_hand = push((HEAD, "naveenshaji"), (TIP, "naveenshaji"))  # merged here, then pushed
        for event in (DISGUISED_PUSH, by_hand):
            self.assertEqual(place("push", event, answers([still_open, UNRELATED])), "github")
        for event in (OUTSIDE_PUSH, DISGUISED_PUSH, push(button=True)):
            self.assertEqual(place("push", event, answers([UNRELATED])), "github")

    def test_an_outside_one_with_our_commits_on_top_never_reaches_the_mini(self):
        event = push((HEAD, "naveenshaji"), (TIP, "naveenshaji"), (OTHER, "naveenshaji"))
        self.assertEqual(place("push", event, answers([FORK])), "github")

    def test_an_outside_one_with_any_field_missing_never_reaches_the_mini(self):
        # What it was merged as, or its last commit: one of them is enough to know it.
        for outside in (FORK, GONE, DEPENDABOT):
            for what, pulls in with_a_field_missing([outside, UNRELATED]):
                with self.subTest(what=what), mock.patch("builtins.print"):
                    self.assertNotEqual(place("push", DISGUISED_PUSH, answers(pulls)), "mini")
            for what, event in with_a_field_missing(OUTSIDE_PUSH):
                with self.subTest(what=what), mock.patch("builtins.print"):
                    self.assertNotEqual(place("push", event, answers([outside, UNRELATED])), "mini")

    def test_commits_of_nobody_known_never_reach_the_mini(self):
        for who in (None, "", "someone", "Naveen Shaji"):
            with self.subTest(who=who):
                self.assertEqual(place("push", push((TIP, who)), answers([UNRELATED])), "github")
        taken = {"id": TIP, "author": {"username": "someone"}, "committer": {"username": "naveenshaji"}}
        self.assertEqual(place("push", {"after": TIP, "commits": [taken]}, answers([UNRELATED])), "github")
        self.assertEqual(place("push", {"after": TIP, "commits": [{"id": TIP, "author": None, "committer": None}]}, answers([UNRELATED])), "github")

    def test_a_push_github_doesnt_list_whole_never_reaches_the_mini(self):
        self.assertEqual(place("push", {**push(), "commits": []}, answers([UNRELATED])), "github")
        self.assertEqual(place("push", {**push(), "after": OTHER}, answers([UNRELATED])), "github")
        many = push(*((f"{i:040x}", "naveenshaji") for i in range(mac_where.MOST_COMMITS)))
        fewer = push(*((f"{i:040x}", "naveenshaji") for i in range(mac_where.MOST_COMMITS - 1)))
        self.assertEqual(place("push", fewer, answers([UNRELATED])), "mini")
        self.assertEqual(place("push", many, answers([UNRELATED])), "github")


class LookupTests(unittest.TestCase):
    def test_tries_three_times_then_gives_up(self):
        with (
            mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": REPO, "GH_TOKEN": "t"}),
            mock.patch.object(mac_where.time, "sleep"),
            mock.patch.object(mac_where.urllib.request, "urlopen", side_effect=OSError("down")) as urlopen,
        ):
            self.assertEqual(place("push", push(), mac_where.get), "github")
        self.assertEqual(urlopen.call_count, 3)

    def test_writes_the_place_for_the_workflow(self):
        with tempfile.TemporaryDirectory() as folder:
            event, output, summary = (Path(folder) / name for name in ("event", "output", "summary"))
            event.write_text(json.dumps({"pull_request": FORK}), encoding="utf-8")
            env = {"GITHUB_EVENT_PATH": str(event), "GITHUB_EVENT_NAME": "pull_request", "GITHUB_REPOSITORY": REPO,
                   "GITHUB_OUTPUT": str(output), "GITHUB_STEP_SUMMARY": str(summary)}
            with mock.patch.dict(os.environ, env), mock.patch("builtins.print"):
                mac_where.main()
            self.assertEqual(output.read_text(encoding="utf-8"), "where=github\n")


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        text = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.job = text[text.index("\n  mac:\n") :]

    def test_the_checks_have_the_names_a_passed_one_is_known_by(self):
        self.assertIn("name: ${{ matrix.name }} (Mac)", self.job)
        self.assertEqual({f"{name} (Mac)" for name in re.findall(r"^          - name: (.+)$", self.job, re.M)}, mac_where.CHECKS)

    def test_only_the_answer_mini_reaches_the_mini(self):
        step = re.search(r"- name: On the Mac mini\n((?:        .*\n)+)", self.job).group(1)
        self.assertIn("if: needs.mac-where.outputs.where == 'mini'\n", step)
        self.assertEqual(self.job.count("secrets."), step.count("secrets."))
        self.assertEqual(self.job.count("where != 'mini'"), 2)


if __name__ == "__main__":
    unittest.main()
