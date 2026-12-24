import contextlib
import io
import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from autopsy_memory import cli, mcp_bridge, recall

NOW = datetime(2026, 12, 25, tzinfo=timezone.utc)


def score(**changes):
    facts = {"note": False, "similarity": 0.75, "relevance": 0.0, "covered": 0.5, "days": 3.0, "same": True, "rating": 0.0}
    return recall.usefulness(**{**facts, **changes})


class UsefulnessTests(unittest.TestCase):
    def test_what_counts_for_and_against_a_memory(self):
        usual = score()
        self.assertGreater(score(note=True), usual)
        self.assertGreater(score(similarity=0.85), usual)
        self.assertGreater(score(relevance=5.0), usual)
        self.assertGreater(score(covered=1.0), usual)
        self.assertGreater(score(rating=1.0), usual)
        self.assertLess(score(same=False), usual)
        self.assertLess(score(days=30.0), usual)
        self.assertLess(score(rating=-2.0), usual)
        self.assertEqual(score(same=None), usual)          # nobody said: no penalty

    def test_ratings_cannot_run_away(self):
        self.assertEqual(score(rating=5.0), score(rating=50.0))
        self.assertEqual(score(rating=-5.0), score(rating=-50.0))

    def test_cross_encoder_scores_come_on_one_scale(self):
        self.assertEqual(recall.relevance_logits([2.0, -11.0]), [2.0, -11.0])
        self.assertEqual(recall.relevance_logits([0.5], "bge-reranker"), [0.0])
        self.assertEqual(recall.relevance_logits([0.5], "ms-marco-MiniLM-L-6-v2"), [0.5])

    def test_an_area_says_more_than_a_folder(self):
        self.assertTrue(recall.same_project({"area": "a-1", "project": "site"}, {"area": "a-1", "project": "app"}))
        self.assertFalse(recall.same_project({"project": "site"}, {"area": "a-1", "project": "app"}))
        self.assertIsNone(recall.same_project({}, {"area": "a-1", "project": "app"}))


class SelectionTests(unittest.TestCase):
    def item(self, key, usefulness, session="", excerpt=None, note=False):
        return {"stable_key": key, "usefulness": usefulness, "session": session, "excerpt": excerpt or key, "note": note}

    def test_floor_limit_one_conversation_and_repeats(self):
        items = [self.item("a", 0.9, "s1"), self.item("b", 0.8, "s1"), self.item("c", 0.7, "s1"), self.item("d", 0.65, "s2"),
                 self.item("e", 0.6, "s3", excerpt="d"), self.item("f", 0.2, "s4")]
        self.assertEqual([item["stable_key"] for item in recall.select(items, limit=5, floor=0.4)], ["a", "b", "d"])
        self.assertEqual([item["stable_key"] for item in recall.select(items, limit=1, floor=0.4)], ["a"])

    def test_notes_keep_their_places_in_the_shortlist(self):
        conversations = [{"note": False, "similarity": 0.9, "covered": 0.0, "n": n} for n in range(50)]
        notes = [{"note": True, "similarity": 0.6, "covered": 0.0, "n": n} for n in range(3)]
        short = recall.shortlist(conversations + notes)
        self.assertEqual(sum(1 for item in short if item["note"]), 3)
        self.assertEqual(len(short), 3 + recall.CONVERSATION_CANDIDATES)


class WordingTests(unittest.TestCase):
    TEXT = "User: Why is it slow?\n\nClaude: It saved the whole database after every write.\n\nNow it waits."

    def test_the_excerpt_is_the_answer(self):
        self.assertEqual(recall.conversation_excerpt(self.TEXT, [self.TEXT]), "It saved the whole database after every write. Now it waits.")
        self.assertEqual(recall.conversation_excerpt(self.TEXT, ["Now it waits."]), "Now it waits.")
        self.assertEqual(recall.conversation_excerpt(self.TEXT, ["User: Why is it slow?"]), "It saved the whole database after every write. Now it waits.")
        self.assertEqual(recall.conversation_excerpt("User: Hi", ["User: Hi"]), "User: Hi")

    def test_a_host_wrapped_question_is_searched_by_its_words(self):
        self.assertEqual(recall.clean_query('<from-agent thread="c-1" title="Boss">\nFix the dock\n</from-agent>'), "Fix the dock")
        self.assertEqual(recall.clean_query("plain words"), "plain words")

    def test_an_answer_is_a_few_lines_per_memory(self):
        payload = {"results": [{"stable_key": "graph-note:1", "kind": "decision", "title": "Save once", "when": "2026-12-23T00:00:00Z",
                                "project": "shop", "passages": ["One save per import."], "files": []}]}
        text = recall.render_text(payload)
        self.assertIn("1. Save once\n   decision · shop · ", text)
        self.assertIn("[graph-note:1]\n   One save per import.", text)
        self.assertNotIn("{", text)
        self.assertIn("Nothing relevant", recall.render_text({"results": []}))
        self.assertEqual(recall._when("2026-12-23T00:00:00Z", NOW), "2 days ago")
        self.assertEqual(recall._when("2026-11-03T00:00:00Z", NOW), "3 Nov 2026")


class McpWordingTests(unittest.TestCase):
    def test_recall_asks_for_text_and_passes_the_callers_project(self):
        seen = {}

        def answer(endpoint, payload):
            seen.update(payload["request"], endpoint=endpoint)
            return {"text": "1. Save once", "recall_id": "r-1"}

        with mock.patch.object(mcp_bridge, "worker_request", answer), mock.patch.dict(os.environ, {"AUTOPSY_CLIENT_PROJECT": "shop", "AUTOPSY_CLIENT_AREA": "a-1"}):
            reply = mcp_bridge.tool_remember({"query": "saves", "exclude_keys": ["graph-note:1"]})
        self.assertEqual(reply, "1. Save once\nrecall_id: r-1")
        self.assertEqual((seen["endpoint"], seen["format"], seen["caller_project"], seen["area"], seen["exclude_keys"]),
                         ("/memory/remember", "text", "shop", "a-1", ["graph-note:1"]))

    def test_an_item_is_worded_and_verbose_gives_every_field(self):
        item = {"stableKey": "claude-session:s#1", "kind": "timeline_event", "title": "Why is it slow?", "content": "User: Why?\n\nClaude: Saves.",
                "metadata": {"project": "shop", "started": "2026-12-01T10:00:00Z", "files": ["/p/a.py"]}, "transcript": "/t/s.jsonl"}
        with mock.patch.object(mcp_bridge, "worker_request", lambda *_: {"workspace": {"root_path": "/x"}, "item": item}):
            text = mcp_bridge.tool_item({"stable_key": "claude-session:s#1"})
            whole = mcp_bridge.tool_item({"stable_key": "claude-session:s#1", "verbose": True})
        self.assertEqual(text, "Why is it slow?\nconversation · shop · 2026-12-01 10:00\n\nUser: Why?\n\nClaude: Saves.\n\n"
                               "Files: /p/a.py\n\nEvery step of it: /t/s.jsonl")
        self.assertEqual(whole["item"], item)


class Tool:
    def workspace_payload(self, workspace):
        return workspace


WORKSPACE = {"root_path": "/tmp/autopsy-recall-test", "workspace_key": "/tmp/autopsy-recall-test", "title": "Test", "slug": "test"}
CONFIG = {"enabled": False, "reranker": {"enabled": False}}


def line(kind, **fields):
    return json.dumps({"type": kind, "sessionId": "s-1", **fields})


def said(uuid, minute, role, text):
    content = text if role == "user" else [{"type": "text", "text": text}]
    return line(role, uuid=uuid, timestamp=f"2026-12-20T10:{minute:02d}:00.000Z", cwd="/nowhere/shop", message={"role": role, "content": content})


REPORT = ('<thread-update id="c-1" title="Import speed" state="finished a turn">\nThe zebracorn importer saves once now.\n</thread-update>')
TRANSCRIPT = [
    said("u1", 0, "user", "Why is the zebracorn importer slow?"),
    said("a1", 1, "assistant", "Looking at the logs."),
    said("a2", 2, "assistant", "The zebracorn importer saved the whole database after every write. " * 8),
    said("u2", 5, "user", REPORT),
    said("a3", 6, "assistant", "Noted."),
]


class EmbeddedMemoryTests(unittest.TestCase):
    """The importer, the upgrade and recall against a real embedded graph."""

    @classmethod
    def setUpClass(cls):
        try:
            import redislite.falkordb_client  # noqa: F401
        except ImportError:
            raise unittest.SkipTest("needs the installed runtime dependencies")
        cls.folder = tempfile.TemporaryDirectory(prefix="autopsy-recall-test-")
        cli.configure_falkordblite_runtime()
        cls.client = cli.load_falkordblite()(str(Path(cls.folder.name) / "test.db"))

    @classmethod
    def tearDownClass(cls):
        cls.client.close()
        cls.folder.cleanup()

    def setUp(self):
        self.graph = self.client.select_graph(self.id().rsplit(".", 1)[-1])
        cli.ensure_runtime_indexes(self.graph)
        self.path = Path(self.folder.name) / f"{self._testMethodName}.jsonl"
        embeddings = mock.patch.object(cli, "load_embeddings_config", return_value=CONFIG)
        embeddings.start()
        self.addCleanup(embeddings.stop)

    def bring_in(self, lines, **options):
        self.path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return cli.build_import_claude_code_payload(self.graph, tool=Tool(), workspace=WORKSPACE, path=str(self.path), **options)

    def keys(self, kind):
        return sorted(row[0] for row in self.graph.query("MATCH (n:MemoryNode {kind: $kind}) RETURN n.stable_key", params={"kind": kind}).result_set)

    def metadata(self, key):
        return json.loads(self.graph.query("MATCH (n:MemoryNode {stable_key: $key}) RETURN n.memory_metadata", params={"key": key}).result_set[0][0])

    def ask(self, query, **options):
        options.setdefault("min_usefulness", 0.0)
        return cli.build_remember_payload(self.graph, tool=Tool(), workspace=WORKSPACE, config=CONFIG, query=query, **options)["results"]

    def test_import_keeps_what_was_asked_and_answered_once(self):
        first = self.bring_in(TRANSCRIPT, area="a-shop")
        self.assertEqual(first["changes"], {"new": 1, "updated": 0, "unchanged": 0, "removed": 0})
        self.assertEqual(self.keys("timeline_event"), ["claude-session:s-1#u1"])      # the worker's report is not stored
        self.assertEqual(self.keys("passage"), [])                                    # one passage: no copy of it
        self.assertEqual(self.metadata("claude-session:s-1#u1")["area"], "a-shop")
        writes = []
        with mock.patch.object(cli, "upsert_memory_node", lambda *args, **kwargs: writes.append(kwargs)):
            again = self.bring_in(TRANSCRIPT)
        self.assertEqual((writes, again["changes"]["unchanged"]), ([], 1))            # nothing changed: nothing written
        item = lambda: cli.build_graph_item_detail_payload(self.graph, tool=Tool(), workspace=WORKSPACE, stable_key="claude-session:s-1#u1")["item"]
        self.assertEqual(item()["transcript"], str(self.path.resolve()))              # every step is still to be found
        self.path.unlink()
        self.assertNotIn("transcript", item())

    def test_an_import_cut_off_partway_is_taken_up_again(self):
        with mock.patch.object(cli, "write_claude_code_passages", side_effect=RuntimeError("cut off")), self.assertRaises(RuntimeError):
            self.bring_in(TRANSCRIPT, area="a-shop")
        self.assertEqual(self.metadata("claude-session:s-1")["format"], 0)            # still waiting for an upgrade
        self.assertEqual(self.bring_in(TRANSCRIPT, area="a-shop")["changes"]["new"], 1)
        self.assertEqual([self.metadata("claude-session:s-1")[field] for field in ("format", "area")], [cli.claude_code_sessions.FORMAT_VERSION, "a-shop"])
        self.assertTrue(self.bring_in(TRANSCRIPT, area="a-shop")["unchanged"])

    def test_a_long_exchange_has_passages_until_it_is_short_again(self):
        self.bring_in([said("u1", 0, "user", "Zebracorn?"), said("a1", 1, "assistant", "\n\n".join(f"Part {n}. " + "word " * 100 for n in range(4)))])
        self.assertEqual(len(self.keys("passage")), 4)
        self.bring_in([said("u1", 0, "user", "Zebracorn?"), said("a1", 1, "assistant", "Short.")])
        self.assertEqual(self.keys("passage"), [])

    def test_a_later_area_reaches_moments_already_stored(self):
        self.bring_in(TRANSCRIPT)
        self.bring_in(TRANSCRIPT, area="a-shop")
        self.assertEqual({self.metadata(key).get("area") for key in ("claude-session:s-1", "claude-session:s-1#u1")}, {"a-shop"})
        self.bring_in(TRANSCRIPT)
        self.assertEqual(self.metadata("claude-session:s-1")["area"], "a-shop")       # kept when not given

    def store_old_format(self):
        """What a version before format 5 left behind for the same transcript."""
        self.bring_in(TRANSCRIPT)
        event = lambda key, role, text: (
            cli.upsert_memory_node(self.graph, kind="timeline_event", stable_key=key, label=text[:60], summary="old", detail_content=text, confidence=0.86,
                                   source_kind="claude-code", timestamp="2026-12-20T10:05:00Z", origin="unit", tags=["claude-code"],
                                   metadata={"source": "claude-code", "role": role, "project": "shop"}),
            self.graph.query("MATCH (n:MemoryNode {stable_key: $key}) SET n.session_stable_key = 'claude-session:s-1', n.session_event_sha = 'old'", params={"key": key}))
        event("claude-session:s-1#u1", "exchange", "User: Why is the zebracorn importer slow?\n\nClaude: " + "Looking.\n\n" * 400 + "It saved too often.\n\nFiles: /p/a.py")
        event("claude-session:s-1#u2", "report", "Report from worker “Import speed” (finished a turn):\nThe zebracorn importer saves once now.\n\nClaude: Noted.")
        self.graph.query("MATCH (n:MemoryNode {stable_key: 'claude-session:s-1'}) SET n.memory_metadata = $metadata",
                         params={"metadata": json.dumps({"source": "claude-code", "session_id": "s-1", "transcript": str(self.path)})})

    def upgrade(self, apply=True):
        with mock.patch.object(cli, "APP_SUPPORT_DIR_DEFAULT", Path(self.folder.name) / self._testMethodName), \
                mock.patch.object(cli, "backup_is_restorable", return_value=True), \
                mock.patch.object(cli.usage_events, "recorded_areas", return_value={"sessions": {"claude-session:s-1": "a-shop"}, "notes": {"graph-note:1": "a-shop"}}):
            return cli.build_upgrade_memory_payload(self.graph, tool=Tool(), workspace=WORKSPACE, config=CONFIG, apply=apply)

    def test_upgrade_reads_the_transcript_again(self):
        self.store_old_format()
        plan = self.upgrade(apply=False)
        self.assertEqual((plan["waiting"]["from_transcript"], plan["waiting"]["from_memory"]), (1, 0))
        self.assertEqual(len(self.keys("timeline_event")), 2)                         # a plan changes nothing
        result = self.upgrade()
        self.assertTrue(result["workflow"]["complete"])
        self.assertTrue(Path(result["backup"]["backup"] + ".keep").exists())
        self.assertEqual(self.keys("timeline_event"), ["claude-session:s-1#u1"])
        self.assertEqual(self.metadata("claude-session:s-1#u1")["area"], "a-shop")
        self.assertEqual(self.upgrade()["waiting"]["conversations"], 0)

    def test_upgrade_converts_a_conversation_whose_transcript_is_gone(self):
        self.store_old_format()
        cli.create_memory_node(self.graph, entity_id=900, kind="decision", stable_key="graph-note:1", label="Save once", summary="s", detail_content="d",
                               confidence=1.0, source_kind="graph_note", created_at="2026-12-01T00:00:00Z", updated_at="2026-12-01T00:00:00Z",
                               origin="unit", tags=[], metadata={"worktree": "/nowhere/shop"})
        self.path.unlink()
        self.assertEqual(self.upgrade(apply=False)["waiting"], {"conversations": 1, "from_transcript": 0, "from_memory": 1, "notes_without_project": 1})
        result = self.upgrade()
        self.assertEqual(result["done"], {"conversations": 1, "exchanges_removed": 1, "notes": 1})
        self.assertEqual(self.keys("timeline_event"), ["claude-session:s-1#u1"])
        text = self.graph.query("MATCH (n:MemoryNode {stable_key: 'claude-session:s-1#u1'}) RETURN n.detail_content").result_set[0][0]
        self.assertTrue(text.startswith("User: Why is the zebracorn importer slow?\n\nClaude: Looking."))
        self.assertTrue(text.endswith("It saved too often."))
        self.assertLess(len(text), 2600)
        note = self.metadata("graph-note:1")
        self.assertEqual((note["project"], note["area"]), ("shop", "a-shop"))
        self.assertTrue(self.upgrade(apply=False)["workflow"]["complete"])

    def test_recall_puts_the_note_first_and_leaves_out_what_was_shown(self):
        self.bring_in(TRANSCRIPT, area="a-shop")
        now = cli.utc_now_iso()
        for number, area in ((1, "a-shop"), (2, "a-other")):
            cli.create_memory_node(self.graph, entity_id=900 + number, kind="decision", stable_key=f"graph-note:{number}", label="Zebracorn importer saves once",
                                   summary="s", detail_content="The zebracorn importer was slow because of its saves.", confidence=1.0, source_kind="graph_note",
                                   created_at=now, updated_at=now, origin="unit", tags=[], metadata={"area": area})
        caller = {"area": "a-shop"}
        found = [result["stable_key"] for result in self.ask("why was the zebracorn importer slow", caller=caller)]
        self.assertEqual(found[0], "graph-note:1")
        self.assertIn("claude-session:s-1#u1", found)
        self.assertNotIn("graph-note:1", [result["stable_key"] for result in self.ask("why was the zebracorn importer slow", caller=caller, exclude_keys=["graph-note:1"])])
        self.assertEqual(self.ask("why was the zebracorn importer slow", min_usefulness=0.99), [])

    def test_a_backup_read_in_pages_holds_everything_but_vectors(self):
        self.bring_in(TRANSCRIPT)
        for number in (1, 2):
            cli.create_memory_node(self.graph, entity_id=900 + number, kind="decision", stable_key=f"graph-note:{number}", label="n", summary="s", detail_content="d",
                                   confidence=1.0, source_kind="graph_note", created_at="2026-12-01T00:00:00Z", updated_at=f"2026-12-0{number}T00:00:00Z",
                                   origin="unit", tags=[], metadata={})
        cli.upsert_fact_edge(self.graph, from_stable_key="graph-note:1", to_stable_key="graph-note:2", relation="supports", predicate="SUPPORTS",
                             fact_text="one supports two", timestamp="2026-12-02T00:00:00Z", origin="unit")
        self.graph.query("MATCH (n:MemoryNode {stable_key: 'graph-note:1'}) SET n.embedding = vecf32([0.1, 0.2]), n.feedback_score = 2.0")
        whole = cli.export_memory_payload(self.graph, workspace=WORKSPACE, include_operational=True)
        with mock.patch.object(cli, "BACKUP_PAGE_ITEMS", 2):
            paged = cli.export_memory_payload(self.graph, workspace=WORKSPACE, include_operational=True)
        for part in ("items", "relations", "structural_edges", "counts"):
            order = lambda value: sorted(value, key=json.dumps) if isinstance(value, list) else value
            self.assertEqual(order(paged[part]), order(whole[part]), part)
        self.assertEqual([item["updated_at"] for item in paged["items"]], sorted((item["updated_at"] for item in paged["items"]), reverse=True))
        note = next(item for item in paged["items"] if item["stable_key"] == "graph-note:1")
        self.assertEqual(note["properties"]["feedback_score"], 2.0)
        self.assertNotIn("embedding", note["properties"])
        self.assertEqual([(edge["from"], edge["to"], edge["fact_text"]) for edge in paged["relations"]], [("graph-note:1", "graph-note:2", "one supports two")])

    def test_looking_at_a_known_workspace_writes_nothing(self):
        cli.sync_workspace_payload(self.graph, workspace=WORKSPACE)
        writes = []
        with mock.patch.object(cli, "upsert_memory_node", lambda *args, **kwargs: writes.append(kwargs)):
            cli.sync_workspace_payload(self.graph, workspace=WORKSPACE)
            self.assertEqual(writes, [])
            cli.sync_workspace_payload(self.graph, workspace={**WORKSPACE, "title": "Renamed"})
        self.assertEqual([write["label"] for write in writes], ["Renamed"])

    def test_the_command_prints_text_unless_asked_for_json(self):
        args = mock.Mock(query="zebracorn", limit=5, project="", exclude_session="", min_similarity=None, min_usefulness=None, format="text")
        with mock.patch.object(cli, "open_workspace_graph", return_value=(Tool(), WORKSPACE, CONFIG, self.graph)), \
                mock.patch.dict(os.environ, {"AUTOPSY_USAGE_LOG": "0"}), contextlib.redirect_stdout(io.StringIO()) as printed:
            cli.cmd_remember(args)
            args.format = "json"
            cli.cmd_remember(args)
        text, _brace, rest = printed.getvalue().partition("{")
        self.assertTrue(text.startswith("Nothing relevant"))
        self.assertEqual(json.loads("{" + rest)["results"], [])


if __name__ == "__main__":
    unittest.main()
