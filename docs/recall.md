# Recall

`autopsy remember "<what you need>"` finds what earlier work learned, decided or
was asked, by meaning and by keyword. Over MCP it is `autopsy_memory_remember`.

```text
1. Imports save the database once
   decision · 3 days ago [graph-note:5c7f43840c48…]
   Each write saved the whole database, so an import took a minute. It now saves
   at most every 30 seconds and once at the end.
In full: autopsy item KEY. When done, rate them: autopsy feedback KEY useful|not-useful "why".
```

Each result is a few lines: a title, where it is from and when, its key, and the
part that answers. `autopsy item <key>` reads it in full and names the
transcript of a conversation, which has every step. Recall can come back empty:
that is meant to be better than showing something that won't help.

`--format json` gives everything: scores, files, timings, stored fields.

## What is kept of a conversation

`autopsy import-session <transcript> --source claude-code` (or `codex`) stores
each prompt with its answer: the last message of the turn, or the last few when
that one is very short. Commentary between tool calls stays in the transcript.
So do repeats: a worker's report to its orchestrator, whose own session holds the
same words, and every recap of a long session but the newest.

The transcript itself is only read, never changed.

## What comes first

Autopsy estimates how useful each candidate would be to the agent asking, from 0
to 1 (`usefulness` in the JSON). The weights come from about 1,100 rated recalls:

- notes agents left help about twice as often as old conversations;
- memories of the same project beat those of other projects;
- meaning, a cross-encoder and the question's own words each count;
- memories fade, conversations sooner than notes;
- useful and not-useful ratings move a memory a little, never far.

A search shows up to 5 results at 0.4 or more (`--limit`, `--min-usefulness`).
Results at 0.5 or more are marked `confident`: good enough to show an agent that
didn't ask.

## For hosts

A host that recalls for its agents gets better answers by saying who asks. Send
these with the worker's `/memory/remember` request, or as MCP arguments where
they exist:

| Field | What it does |
| --- | --- |
| `area` | The host's own name for what the agent works on. Several folders can share one. |
| `caller_project` | The agent's project, when there is no area. The MCP bridge and the command line fill it in from the folder they run in. |
| `exclude_session` | The agent's own session: it is in context already. |
| `exclude_keys` | Memories the agent was already shown. |
| `min_usefulness` | `0.5` for something nobody asked for. |
| `format` | `"text"` for wording an agent can read as it is. |

`AUTOPSY_CLIENT_AREA` and `AUTOPSY_CLIENT_PROJECT` set the first two for the MCP
bridge and the command line. `/memory/import-session` takes `area` too, and notes
record the area and project they were written in.

Don't recall for a prompt that repeats, such as a scheduled goal's: it mostly
finds its own earlier runs.

## Upgrading memory from before 0.2.0

```bash
autopsy upgrade-memory           # what is waiting
autopsy upgrade-memory --apply
```

This brings stored conversations to the smaller format: read again from the
transcript, or converted from what memory holds when the transcript is gone. It
also records which project older notes belong to. It takes a verified backup
first and keeps that one for good. It works one conversation at a time, so it can
be stopped at any moment and run again, and memory stays usable meanwhile.
Without it, conversations are upgraded as they are next imported.
