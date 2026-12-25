#!/usr/bin/env python3
"""Says where this change's Mac checks run (`mac-where` in .github/workflows/ci.yml):

  mini    the project's own Mac: only a change shown to be our own
  github  GitHub's Mac: pull requests from forks and from Dependabot, and any
          change that isn't shown to be ours. A lookup that fails, comes back
          empty or makes no sense shows nothing.
  passed  nowhere: the push that merges an outside pull request whose checks
          have passed on GitHub's Mac

Ours is a pull request from a branch of this repository, its merge, or a push
of commits that are all the owner's own, none of them from an outside one.
"""

import json
import os
import time
import urllib.request

CHECKS = {"Release check (Mac)", "Homebrew formula (Mac)", "Homebrew current source (Mac)"}
MOST_COMMITS = 2048  # GitHub lists no more of a push than this


def get(path):
    """What GitHub's API answers, tried three times."""
    request = urllib.request.Request(
        f"https://api.github.com/repos/{os.environ['GITHUB_REPOSITORY']}/{path}",
        headers={"Authorization": f"Bearer {os.environ['GH_TOKEN']}", "Accept": "application/vnd.github+json"},
    )
    for wait in (5, 15, None):
        try:
            with urllib.request.urlopen(request, timeout=30) as answer:
                return json.load(answer)
        except (OSError, ValueError):
            if wait is None:
                raise
            time.sleep(wait)


def is_ours(pull, repository):
    """Whether a pull request comes from a branch of this repository, and not from Dependabot."""
    head, author = pull["head"], (pull["user"] or {}).get("login")
    return (
        (head["repo"] or {}).get("full_name") == repository  # (no repo: a fork that is gone)
        and author not in (None, "", "dependabot[bot]")
        and not head["ref"].startswith("dependabot/")
    )


def for_push(event, repository, get):
    tip, commits = event["after"], event["commits"]
    pushed = {commit["id"] for commit in commits}
    if tip not in pushed or len(commits) >= MOST_COMMITS:
        return "github", "GitHub doesn't list every commit of this push"
    pulls = get("pulls?state=all&sort=updated&direction=desc&per_page=100")
    if not isinstance(pulls, list) or not pulls:  # (this repository has some)
        return "github", "GitHub lists no pull requests, so this can't be shown to be ours"

    # All of them are read first: one that makes no sense ends this.
    known = [(pull, is_ours(pull, repository), pull["merged_at"], pull["merge_commit_sha"], pull["head"]["sha"]) for pull in pulls]
    if any(ours and merged_at and merge == tip for _, ours, merged_at, merge, _ in known):
        return "mini", "the merge of our own pull request"
    outside = [pull for pull, ours, _, merge, head in known if not ours and (merge in pushed or head in pushed)]
    if outside:
        merged = [pull for pull in outside if pull["merged_at"] and pull["merge_commit_sha"] == tip]
        if len(outside) == 1 and merged and passed_on_github(merged[0]["head"]["sha"], get):
            return "passed", f"pull request {merged[0]['number']}, from outside, passed on GitHub's Mac"
        return "github", f"it brings in pull request {outside[0]['number']}, from outside"
    owner = repository.split("/")[0]
    # (What GitHub's buttons merge is committed by "web-flow": a pull request it forgot to list.)
    if all((commit[role] or {}).get("username") == owner for commit in commits for role in ("author", "committer")):
        return "mini", f"every commit is {owner}'s, made and pushed without a pull request"
    return "github", "it has commits of somebody else's, and no pull request of ours"


def passed_on_github(head, get):
    """Whether every Mac check passed in the newest CI run of an outside pull request's last commit."""
    try:
        run = get(f"actions/workflows/ci.yml/runs?event=pull_request&head_sha={head}")["workflow_runs"][0]
        if run["head_sha"] != head:
            return False
        jobs = get(f"actions/runs/{int(run['id'])}/jobs?per_page=100")["jobs"]
        return CHECKS <= {job["name"] for job in jobs if job["conclusion"] == "success"}
    except Exception as error:  # not shown to have passed, so checked again
        print(f"(can't tell whether it passed on GitHub's Mac: {error!r})")
        return False


def where(name, event, repository, get):
    """The place, and why."""
    try:
        if name == "pull_request":
            if is_ours(event["pull_request"], repository):
                return "mini", "a pull request of our own"
            return "github", "a pull request from outside"
        if name == "push":
            return for_push(event, repository, get)
        return "github", f"nothing is known about a {name}"
    except Exception as error:  # whatever it is, it shows nothing to be ours
        return "github", f"this can't be shown to be ours: {error!r}"


def main():
    with open(os.environ["GITHUB_EVENT_PATH"], encoding="utf-8") as file:
        event = json.load(file)
    place, why = where(os.environ["GITHUB_EVENT_NAME"], event, os.environ["GITHUB_REPOSITORY"], get)
    line = f"Mac checks: {place} ({why})"
    print(f"::notice title=Where the Mac checks run::{line}")
    for variable, text in (("GITHUB_OUTPUT", f"where={place}"), ("GITHUB_STEP_SUMMARY", line)):
        with open(os.environ[variable], "a", encoding="utf-8") as file:
            file.write(text + "\n")


if __name__ == "__main__":
    main()
