# Usage and usefulness

Autopsy records how memory is used, so you can tell whether it pays for the
tokens it adds to agents' context.

```bash
autopsy usage                  # last 30 days, JSON
autopsy usage --format text    # the same, for reading
autopsy usage --days 7
autopsy usage --days 0         # everything recorded
autopsy usage --graph          # also notes and ratings stored in the graph,
                               # including those from before usage was logged
```

From Python, `autopsy_memory.usage.report(days=30)` returns the same summary.

## What it reports

- **Recalls**: how many, who asked (`surface`: `cli`, `mcp`, `worker` for
  direct worker clients, or what a host sends, such as `contextos-auto`), how
  many found nothing, how many moments were served and their estimated tokens.
- **Injected**: what a host actually put into an agent's context from those
  recalls, when the host reports it (see below). Search hints shown when nothing
  was recalled are counted on their own.
- **Searches**: `consult` and graph searches.
- **Opened**: memories read in full with `autopsy item`, and what share of the
  served ones that is.
- **Rated**: useful, not useful and neutral ratings, the useful share, and the
  share of served memories that were rated, broken down by where the memory
  came from (`note`, `claude-code`, `codex`, `contextos-thread`,
  `contextos-report`) and by kind.
- **Notes written**: by kind and surface, and how many carry relations.
- **Context cost**: tokens of recalled memory put in front of agents, and
  tokens per useful rating.
- **Signals**: plain sentences, including a warning while there are too few
  ratings (fewer than 30) to judge usefulness.

## How agents rate memories

```bash
autopsy feedback <key> useful "had the fix" <key> not-useful "off topic"
```

Over MCP, `autopsy_memory_feedback` takes one `stable_key`, `rating` and
`note`, or several at once in `items`. One call with several ratings saves the
database once; separate calls save it once each.

Ratings are stored on the memory too. Recall uses them as a small nudge: each
net useful rating adds 0.05 to a moment's score (at most 0.1), each net not
useful rating takes 0.05 away (at most 0.15). Scores run from about 0.6 to 3,
so ratings reorder close results but never hide a strong match.

## Where events are kept

One JSON line per event in `Usage/events-YYYY-MM.jsonl` inside the Autopsy data
folder (`~/.local/share/autopsy/Usage` on Linux,
`~/Library/Application Support/Autopsy/Usage` on macOS; `AUTOPSY_USAGE_DIR`
moves it). Files older than 13 months are deleted. Logging never writes to the
memory graph, so it adds no database saves and no backups.

Events stay on this computer. A recall event keeps the first 160 characters of
the query and the keys, kinds and scores of what was served, not the memory
text. A rating keeps its reason (up to 300 characters).

Set `AUTOPSY_USAGE_LOG=0` to turn logging off.

## Who is calling

Events carry the caller when Autopsy can tell: a host that starts Autopsy's
MCP server, or runs the `autopsy` command, for an agent can set
`AUTOPSY_CLIENT`, `AUTOPSY_CLIENT_SESSION` (the session's memory key, such as
`claude-session:<id>`), `AUTOPSY_CLIENT_THREAD`, `AUTOPSY_CLIENT_ROLE` and
`AUTOPSY_CLIENT_AREA`. Without them, Claude Code's `CLAUDE_CODE_SESSION_ID`
names the session. Worker requests may carry the same fields (`client`,
`session`, `thread`, `role`, `area`, `surface`).

## For hosts that inject recall

A host that puts recalled memory into an agent's context should record what it
injected, since only it knows:

```python
from autopsy_memory import usage

usage.record("inject", surface="contextos-auto", session="claude-session:<id>",
             recall_id=reply["recall_id"], keys=[...], chars=len(block))
usage.record("inject", surface="contextos-auto", session="claude-session:<id>",
             hint=True, chars=len(hint))   # a "search memory yourself" hint
```

Every recall reply carries a `recall_id` for this. Without inject events, the
context cost is estimated from what recall served. The command line equivalent
is `autopsy usage --record inject --fields '{"keys": [...], "chars": 1200}'`.
