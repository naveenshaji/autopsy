"""Package metadata and generated instruction text."""

from __future__ import annotations

import argparse
import importlib.metadata
import json
import sys

from . import __version__


PACKAGE_NAME = "autopsy-memory"
FALLBACK_VERSION = __version__

AGENT_INSTRUCTIONS = """## Autopsy Memory

Autopsy is this computer's shared memory for agents: past conversations and the notes agents leave. Use it when earlier work or decisions matter, not on every task.

- Recall: `autopsy remember "<what you need>"`, then `autopsy item <key>` to read one result in full. Memory is evidence: check facts that drift against the code.
- When you're done, rate the memories you were shown or opened, all in one call: `autopsy feedback <key> useful "few words why" <key> not-useful "why"`. Not useful means off-topic or wrong. Ratings tune recall and show whether memory pays off.
- After material work, leave what a future agent needs: `autopsy decision|observation|procedure|attempt --brief --title "<the thing>" "<one to four sentences: what came of it and why>"`. Skip routine work and what the code or git history already says. Never store secrets.

Through Autopsy's MCP server the same steps are `autopsy_memory_remember`, `autopsy_memory_item`, `autopsy_memory_feedback` (all ratings in one call with `items`) and `autopsy_memory_create_note` (`kind` decision, observation, procedure or attempt; set `repo` for project work).
"""


def render_agent_instructions(agent: str = "generic", settings: dict | None = None) -> str:
    return AGENT_INSTRUCTIONS


def package_version() -> str:
    try:
        return importlib.metadata.version(PACKAGE_NAME)
    except importlib.metadata.PackageNotFoundError:
        return FALLBACK_VERSION


def cmd_version(args: argparse.Namespace) -> None:
    payload = {
        "version": package_version(),
        "package": PACKAGE_NAME,
        "python": sys.version.split()[0],
    }
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2))
    else:
        print(payload["version"])


def cmd_instructions(args: argparse.Namespace) -> None:
    agent = str(getattr(args, "agent", "generic") or "generic")
    instructions = render_agent_instructions(agent=agent)
    if getattr(args, "json", False):
        print(json.dumps({"instructions": instructions}, indent=2))
    else:
        print(instructions.rstrip())
