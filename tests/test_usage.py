"""Usage analytics, agent feedback, and the status and instruction fixes that ship with them."""
import contextlib
import io
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from autopsy_memory import cli, init as init_module, mcp_bridge, usage


WORKSPACE = {"id": "usage-test", "root_path": "/tmp/autopsy-usage-test", "slug": "usage-test", "title": "Usage test"}
CALLER_VARIABLES = ("AUTOPSY_CLIENT", "AUTOPSY_CLIENT_SESSION", "AUTOPSY_CLIENT_THREAD", "AUTOPSY_CLIENT_ROLE",
                    "AUTOPSY_CLIENT_AREA", "CLAUDE_CODE_SESSION_ID", "CONTEXTOS_THREAD", "CLAUDE_CONFIG_DIR", "CODEX_HOME")


class UsageDirTestCase(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="autopsy-usage-")
        self.addCleanup(self.temporary.cleanup)
        self.dir = Path(self.temporary.name) / "Usage"
        environment = {name: value for name, value in os.environ.items() if name not in CALLER_VARIABLES}
        environment.update({"AUTOPSY_USAGE_DIR": str(self.dir), "AUTOPSY_USAGE_LOG": "1"})
        patcher = mock.patch.dict(os.environ, environment, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def events(self):
        return [json.loads(line) for path in sorted(self.dir.glob("events-*.jsonl")) for line in path.read_text().splitlines()]


class RecordTests(UsageDirTestCase):
    def test_record_appends_one_line_per_event_and_drops_empty_fields(self):
        usage.record("open", key="graph-note:a", surface="cli", session="", keys=[])
        usage.record("open", key="graph-note:b", surface="mcp")
        events = self.events()
        self.assertEqual([event["key"] for event in events], ["graph-note:a", "graph-note:b"])
        self.assertNotIn("session", events[0])
        self.assertNotIn("keys", events[0])
        self.assertTrue(events[0]["ts"].endswith("Z"))

    def test_logging_can_be_turned_off(self):
        with mock.patch.dict(os.environ, {"AUTOPSY_USAGE_LOG": "0"}):
            usage.record("open", key="graph-note:a")
        self.assertFalse(self.dir.exists())

    def test_record_never_raises(self):
        self.dir.parent.mkdir(parents=True, exist_ok=True)
        self.dir.write_text("a file where the folder should be")
        usage.record("open", key="graph-note:a")  # must not raise

    def test_large_recalls_are_trimmed_to_one_atomic_line(self):
        payload = {"query": "q" * 5000, "results": [
            {"stable_key": f"claude-session:{'s' * 36}#{index:036d}", "kind": "timeline_event", "title": "t" * 200,
             "passages": ["p" * 3000], "source": "claude-code", "session_title": "ContextOS · x"}
            for index in range(40)
        ]}
        usage.record_recall(payload, surface="worker")
        line = next(self.dir.glob("events-*.jsonl")).read_text().splitlines()[0]
        self.assertLessEqual(len(line.encode()), usage.MAX_LINE_BYTES)
        event = json.loads(line)
        self.assertTrue(event["truncated"])
        self.assertEqual(event["results"][0]["origin"], "contextos-thread")
        self.assertGreater(event["served_tokens"], 40 * 750)
        self.assertTrue(payload["recall_id"].startswith("r-"))

    def test_caller_comes_from_host_variables_then_claude_code(self):
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "abc"}):
            self.assertEqual(usage.caller_fields(), {"session": "claude-session:abc"})
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "abc", "AUTOPSY_CLIENT": "contextos",
                                          "AUTOPSY_CLIENT_SESSION": "claude-session:host", "AUTOPSY_CLIENT_THREAD": "c-1",
                                          "AUTOPSY_CLIENT_ROLE": "worker", "AUTOPSY_CLIENT_AREA": "a-autopsy"}):
            self.assertEqual(usage.caller_fields(), {"client": "contextos", "session": "claude-session:host", "thread": "c-1",
                                                     "role": "worker", "area": "a-autopsy"})
            self.assertEqual(usage.caller_from_request({"session": "claude-session:sent", "client": ""})["session"], "claude-session:sent")

    def test_old_month_files_are_pruned(self):
        self.dir.mkdir(parents=True)
        (self.dir / "events-2020-01.jsonl").write_text("{}\n")
        usage._pruned_dirs.discard(str(self.dir))
        usage.record("open", key="graph-note:a")
        self.assertFalse((self.dir / "events-2020-01.jsonl").exists())

    def test_item_origin(self):
        self.assertEqual(usage.item_origin("decision", "cli"), "note")
        self.assertEqual(usage.item_origin("timeline_event", "claude-code", "ContextOS · Autopsy"), "contextos-thread")
        self.assertEqual(usage.item_origin("timeline_event", "claude-code", "fix the bug"), "claude-code")
        self.assertEqual(usage.item_origin("passage", "codex"), "codex")


class SummaryTests(UsageDirTestCase):
    def test_summary_joins_recalls_opens_ratings_and_writes(self):
        served = {"results": [
            {"stable_key": "claude-session:s#1", "kind": "timeline_event", "source": "claude-code", "session_title": "fix", "title": "a", "passages": ["x" * 400]},
            {"stable_key": "graph-note:2", "kind": "decision", "source": "graph_note", "title": "b", "passages": ["y" * 400]},
        ]}
        usage.record_recall(dict(served), surface="contextos-auto", caller={"session": "claude-session:me"}, took_s=0.5)
        usage.record_recall({"results": []}, surface="mcp", took_s=0.2)
        usage.record("inject", session="claude-session:me", keys=["claude-session:s#1", "graph-note:2"], chars=1200)
        usage.record("inject", session="claude-session:me", hint=True, chars=400)
        usage.record("open", key="graph-note:2", surface="mcp")
        usage.record("feedback", key="graph-note:2", rating="useful", reason="had the decision", surface="mcp")
        usage.record("feedback", key="claude-session:s#1", rating="not-useful", reason="off topic", surface="mcp")
        usage.record("write", key="graph-note:3", kind="decision", relations=1, surface="mcp")
        usage.record("search", tool="consult", keys=[], surface="mcp")
        report = usage.report(days=30)

        self.assertEqual(report["recall"]["count"], 2)
        self.assertEqual(report["recall"]["empty"], 1)
        self.assertEqual(report["recall"]["by_surface"], {"contextos-auto": 1, "mcp": 1})
        self.assertEqual(report["inject"]["blocks"], 1)
        self.assertEqual(report["inject"]["hints"], 1)
        self.assertEqual(report["inject"]["tokens"], 400)
        self.assertEqual(report["open"]["of_served"], 1)
        self.assertEqual(report["open"]["open_rate"], 0.5)
        self.assertEqual(report["feedback"]["ratings"], {"useful": 1, "not-useful": 1, "neutral": 0})
        self.assertEqual(report["feedback"]["useful_rate"], 0.5)
        self.assertEqual(report["feedback"]["by_origin"]["note"]["useful"], 1)
        self.assertEqual(report["feedback"]["by_origin"]["claude-code"]["not-useful"], 1)
        self.assertEqual(report["feedback"]["by_origin"]["note"]["served"], 1)
        self.assertEqual(report["writes"]["by_kind"], {"decision": 1})
        self.assertEqual(report["writes"]["with_relations"], 1)
        self.assertEqual(report["search"]["empty"], 1)
        self.assertEqual(report["cost"]["context_tokens_source"], "inject")
        self.assertEqual(report["cost"]["tokens_per_useful"], 400)
        self.assertTrue(any("at least" in signal for signal in report["signals"]))
        text = usage.summary_text(report)
        self.assertIn("Recalls: 2", text)
        self.assertIn("1 search hints", text)

    def test_usage_command_prints_json_text_and_records_events(self):
        parser = cli.build_parser()
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            cli.cmd_usage(parser.parse_args(["usage", "--record", "inject", "--fields", json.dumps({"keys": ["graph-note:1"], "chars": 80, "event": "x"})]))
        self.assertTrue(json.loads(stream.getvalue())["ok"])
        self.assertEqual(self.events()[0]["event"], "inject")
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            cli.cmd_usage(parser.parse_args(["usage", "--days", "7"]))
        self.assertEqual(json.loads(stream.getvalue())["inject"]["items"], 1)
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            cli.cmd_usage(parser.parse_args(["usage", "--format", "text"]))
        self.assertIn("Autopsy usage, last 30 days", stream.getvalue())


class FeedbackParsingTests(unittest.TestCase):
    def test_keys_ratings_and_reasons_repeat(self):
        items = cli.parse_feedback_tokens(["claude-session:a#1", "useful", "had", "the", "fix",
                                           "graph-note:2", "graph-note:3", "not-useful", "off topic"])
        self.assertEqual(items, [
            {"stable_key": "claude-session:a#1", "rating": "useful", "reason": "had the fix"},
            {"stable_key": "graph-note:2", "rating": "not-useful", "reason": "off topic"},
            {"stable_key": "graph-note:3", "rating": "not-useful", "reason": "off topic"},
        ])

    def test_a_key_like_word_in_a_reason_without_a_later_rating_stays_in_the_reason(self):
        items = cli.parse_feedback_tokens(["graph-note:1", "useful", "see", "graph-note:9"])
        self.assertEqual(items, [{"stable_key": "graph-note:1", "rating": "useful", "reason": "see graph-note:9"}])

    def test_flags_fill_in_and_a_missing_rating_fails(self):
        self.assertEqual(cli.parse_feedback_tokens(["graph-note:1"], rating="not_useful", reason="stale"),
                         [{"stable_key": "graph-note:1", "rating": "not-useful", "reason": "stale"}])
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            cli.parse_feedback_tokens(["graph-note:1"])

    def test_requests_take_items_keys_and_reason_aliases(self):
        self.assertEqual(cli.feedback_items_from_request({"stable_key": "k:1", "rating": "useful", "reason": "why"}),
                         [{"stable_key": "k:1", "rating": "useful", "reason": "why"}])
        self.assertEqual(cli.feedback_items_from_request({"stable_keys": "k:1, k:2", "rating": "neutral"}),
                         [{"stable_key": "k:1", "rating": "neutral", "reason": ""}, {"stable_key": "k:2", "rating": "neutral", "reason": ""}])
        self.assertEqual(cli.feedback_items_from_request({"items": [{"stable_key": "k:1", "rating": "useful", "note": "a"},
                                                                    {"key": "k:2", "rating": "not-useful"}]}),
                         [{"stable_key": "k:1", "rating": "useful", "reason": "a"}, {"stable_key": "k:2", "rating": "not-useful", "reason": ""}])
        with self.assertRaises(ValueError):
            cli.feedback_items_from_request({"stable_key": "k:1", "rating": "great"})

    def test_feedback_nudges_rank_within_bounds(self):
        self.assertEqual(cli.remember_feedback_adjustment(0), 0)
        self.assertAlmostEqual(cli.remember_feedback_adjustment(1), 0.05)
        self.assertAlmostEqual(cli.remember_feedback_adjustment(10), 0.1)
        self.assertAlmostEqual(cli.remember_feedback_adjustment(-10), -0.15)


class McpFeedbackTests(unittest.TestCase):
    def capture(self, arguments, environment=None):
        captured = {}

        def fake_worker_request(endpoint, payload):
            captured["endpoint"] = endpoint
            captured["request"] = payload["request"]
            return {"ok": True}

        clean = {name: value for name, value in os.environ.items() if name not in CALLER_VARIABLES}
        clean.update(environment or {})
        with mock.patch.object(mcp_bridge, "worker_request", fake_worker_request), mock.patch.dict(os.environ, clean, clear=True):
            mcp_bridge.tool_feedback(arguments)
        return captured

    def test_several_ratings_go_in_one_request_with_the_caller(self):
        captured = self.capture(
            {"items": [{"stable_key": "k:1", "rating": "useful", "note": "fix"}, {"stable_key": "k:2", "rating": "not-useful"}]},
            {"AUTOPSY_CLIENT": "contextos", "AUTOPSY_CLIENT_SESSION": "claude-session:me", "AUTOPSY_CLIENT_THREAD": "c-1"},
        )
        request = captured["request"]
        self.assertEqual(captured["endpoint"], "/memory/feedback")
        self.assertEqual(request["items"], [{"stable_key": "k:1", "rating": "useful", "reason": "fix"}, {"stable_key": "k:2", "rating": "not-useful"}])
        self.assertEqual((request["surface"], request["client"], request["session"], request["thread"]), ("mcp", "contextos", "claude-session:me", "c-1"))

    def test_one_rating_keeps_the_original_request_shape(self):
        request = self.capture({"stable_key": "k:1", "rating": "useful", "reason": "why"}, {"CLAUDE_CODE_SESSION_ID": "abc"})["request"]
        self.assertEqual((request["stable_key"], request["rating"], request["note"]), ("k:1", "useful", "why"))
        self.assertEqual(request["session"], "claude-session:abc")
        with self.assertRaises(mcp_bridge.BridgeError):
            self.capture({"stable_key": "k:1"})


class WorkerRecallLoggingTests(UsageDirTestCase):
    def test_recall_is_logged_with_its_surface_and_session_and_gets_an_id(self):
        payload = {"query": "what did we decide", "results": [{"stable_key": "graph-note:1", "kind": "decision", "title": "t", "passages": ["p"]}]}
        cli.log_recall(payload, surface="worker", request={"exclude_session": "claude-session:me", "client": "contextos"}, took_s=0.25)
        event = self.events()[0]
        self.assertEqual(event["recall_id"], payload["recall_id"])
        self.assertEqual((event["surface"], event["session"], event["client"]), ("worker", "claude-session:me", "contextos"))
        self.assertEqual(event["results"][0]["origin"], "note")
        self.assertEqual(event["took_s"], 0.25)

    def test_the_worker_does_not_attribute_requests_to_whoever_started_it(self):
        with mock.patch.dict(os.environ, {"AUTOPSY_CLIENT_SESSION": "claude-session:starter", "CLAUDE_CODE_SESSION_ID": "starter"}):
            cli.log_recall({"query": "q", "results": []}, surface="worker", request={})
            cli.log_open({"stable_key": "graph-note:1", "kind": "decision"}, surface="mcp", request={"session": "claude-session:asker"})
            cli.log_open({"stable_key": "graph-note:1", "kind": "decision"}, surface="cli")
        recall, worker_open, cli_open = self.events()
        self.assertNotIn("session", recall)
        self.assertEqual(worker_open["session"], "claude-session:asker")
        self.assertEqual(cli_open["session"], "claude-session:starter")


class InstructionBlockTests(unittest.TestCase):
    def test_an_older_block_is_replaced_not_duplicated(self):
        old = "# Mine\n\n<!-- AUTOPSY_MEMORY_START v1 -->\n## Autopsy Memory Usage\nlong ritual\n<!-- AUTOPSY_MEMORY_END -->\n\n## Other\n"
        new_text, action = init_module.patch_managed_block(old, init_module.managed_instruction_block())
        self.assertEqual(action, "updated")
        self.assertEqual(new_text.count("AUTOPSY_MEMORY_START"), 1)
        self.assertIn(init_module.MANAGED_START, new_text)
        self.assertNotIn("long ritual", new_text)
        self.assertTrue(new_text.startswith("# Mine\n"))
        self.assertIn("## Other", new_text)

    def test_status_reports_whether_a_block_is_current(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "CLAUDE.md"
            target = init_module.InstructionTarget(agent="claude", scope="global", path=path, description="test")
            path.write_text("<!-- AUTOPSY_MEMORY_START v1 -->\nold\n<!-- AUTOPSY_MEMORY_END -->\n")
            self.assertEqual((init_module.target_status(target)["state"], init_module.target_status(target)["current"]), ("managed", False))
            init_module.write_target(target, dry_run=False)
            self.assertTrue(init_module.target_status(target)["current"])

    def test_global_targets_follow_moved_config_folders(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": f"{folder}/claude", "CODEX_HOME": f"{folder}/codex"}):
            targets = init_module.instruction_targets(home=Path(folder) / "home", repo_path=None, install_global=True, agent="all")
            paths = {target.agent: target.path for target in targets}
        self.assertEqual(paths["claude"], Path(folder) / "claude" / "CLAUDE.md")
        self.assertEqual(paths["codex"], Path(folder) / "codex" / "AGENTS.md")
        self.assertEqual(paths["gemini"], Path(folder) / "home" / ".gemini" / "GEMINI.md")


class Tool:
    def workspace_payload(self, workspace):
        return workspace

    def workflow_step(self, name, reason, command):
        return {"name": name, "reason": reason, "command": command}


class EmbeddedGraphTests(UsageDirTestCase):
    """Status and feedback against a real embedded graph."""

    @classmethod
    def setUpClass(cls):
        try:
            import redislite.falkordb_client  # noqa: F401
        except ImportError:
            raise unittest.SkipTest("the embedded Falkor round trip needs the installed runtime dependencies")
        cls.graph_folder = tempfile.TemporaryDirectory(prefix="autopsy-usage-graph-")
        cli.configure_falkordblite_runtime()
        cls.lite_path = str(Path(cls.graph_folder.name) / "test.db")
        cls.client = cli.load_falkordblite()(cls.lite_path)

    @classmethod
    def tearDownClass(cls):
        cls.client.close()
        cls.graph_folder.cleanup()

    def node(self, graph, entity_id, kind, stable_key, updated_at, source_kind="graph_note"):
        cli.create_memory_node(graph, entity_id=entity_id, kind=kind, stable_key=stable_key, label=f"{kind} {entity_id}", summary="s",
                               detail_content="d", confidence=1.0, source_kind=source_kind, created_at=updated_at,
                               updated_at=updated_at, origin="unit", tags=[], metadata={})

    def test_status_finds_notes_behind_many_newer_imported_passages(self):
        graph = self.client.select_graph("status")
        self.node(graph, 1, "decision", "graph-note:decision", "2026-11-01T00:00:00Z")
        self.node(graph, 2, "observation", "graph-note:observation", "2026-11-01T00:00:00Z")
        for entity_id in range(10, 110):
            self.node(graph, entity_id, "passage", f"claude-session:s#{entity_id}", f"2026-12-01T00:{entity_id % 60:02d}:00Z", source_kind="claude-code")
        payload = cli.build_status_payload(graph, tool=Tool(), workspace=WORKSPACE, thread_id=None, limit=8, section_limit=4, recent_days=21)
        status = payload["status"]
        self.assertNotIn("No memory has been written yet", status["summary"])
        self.assertEqual([item["stable_key"] for item in status["recent_decisions"]], ["graph-note:decision"])
        self.assertEqual([item["stable_key"] for item in status["observations"]], ["graph-note:observation"])

    def test_several_ratings_save_once_and_feed_recall_ranking(self):
        raw = self.client.select_graph("feedback")
        for entity_id, key in enumerate(("graph-note:a", "graph-note:b", "graph-note:c"), start=1):
            self.node(raw, entity_id, "decision", key, "2026-11-01T00:00:00Z")
        graph = cli.guarded_falkor_graph(raw, lite_path=self.lite_path, graph_name="feedback")
        saves = lambda: int(raw.client.info("commandstats").get("cmdstat_save", {}).get("calls", 0))
        items = cli.parse_feedback_tokens(["graph-note:a", "graph-note:b", "useful", "had it", "graph-note:c", "graph-note:gone", "not-useful", "stale"])
        with mock.patch.dict(os.environ, {"AUTOPSY_MEMORY_GUARD_DISABLED": "", "AUTOPSY_CLIENT_SESSION": "claude-session:me"}):
            before = saves()
            result = cli.record_feedback_items(graph, items, source="cli", surface="cli")
            self.assertLessEqual(saves() - before, 1)
        self.assertEqual([row["stable_key"] for row in result["rated"]], ["graph-note:a", "graph-note:b", "graph-note:c"])
        self.assertEqual(result["missing"], ["graph-note:gone"])
        scores = cli.remember_feedback_scores(raw, ["graph-note:a", "graph-note:c", "graph-note:none"])
        self.assertEqual(scores, {"graph-note:a": 1.0, "graph-note:c": -1.0})
        events = self.events()
        self.assertEqual([event["key"] for event in events], ["graph-note:a", "graph-note:b", "graph-note:c"])
        self.assertTrue(all(event["session"] == "claude-session:me" and event["origin"] == "note" for event in events))
        self.assertEqual(events[2]["reason"], "stale")

    def test_recall_drops_a_report_when_the_workers_own_exchange_is_there(self):
        graph = self.client.select_graph("reports")
        cli.ensure_runtime_indexes(graph)
        body = "Released zebracorn 0.2: the zebracorn importer keeps reports apart."

        def exchange(entity_id, key, title, started, ended, role, text):
            cli.create_memory_node(graph, entity_id=entity_id, kind="timeline_event", stable_key=key, label=text.splitlines()[0][:100],
                                   summary=text[:200], detail_content=text, confidence=0.86, source_kind="claude-code",
                                   created_at=started, updated_at=ended, origin="unit", tags=[],
                                   metadata={"source": "claude-code", "session_title": title, "role": role, "started": started, "ended": ended})
            graph.query("MATCH (n:MemoryNode {stable_key: $key}) SET n.session_role = $role", params={"key": key, "role": role})

        exchange(1, "claude-session:worker#1", "ContextOS · Zebracorn release", "2026-12-06T01:00:00Z", "2026-12-06T01:20:00Z",
                 "exchange", f"User: release zebracorn\n\nClaude: {body}")
        exchange(2, "claude-session:orchestrator#1", "ContextOS · Autopsy", "2026-12-06T01:21:00Z", "2026-12-06T01:21:00Z",
                 "report", f"Report from worker “Zebracorn release” (finished a turn):\n{body}")
        exchange(3, "claude-session:orchestrator#2", "ContextOS · Autopsy", "2026-12-07T09:00:00Z", "2026-12-07T09:00:00Z",
                 "report", f"Report from worker “Zebracorn release” (finished a turn):\nA later zebracorn turn: {body}")
        config = {"enabled": False, "reranker": {"enabled": False}}
        payload = cli.build_remember_payload(graph, tool=Tool(), workspace=WORKSPACE, config=config, query="zebracorn importer reports", limit=6)
        keys = [result["stable_key"] for result in payload["results"]]
        self.assertIn("claude-session:worker#1", keys)
        self.assertNotIn("claude-session:orchestrator#1", keys)  # the same turn, told twice
        self.assertIn("claude-session:orchestrator#2", keys)      # a turn the worker's exchange does not cover
        self.assertEqual(next(result for result in payload["results"] if result["stable_key"] == "claude-session:orchestrator#2")["role"], "report")
        self.assertNotIn("role", next(result for result in payload["results"] if result["stable_key"] == "claude-session:worker#1"))


class ReportRoleTests(unittest.TestCase):
    def test_exchange_roles(self):
        self.assertEqual(cli.claude_code_exchange_role({"kind": "summary"}), "recap")
        self.assertEqual(cli.claude_code_exchange_role({"kind": "report"}), "report")
        self.assertEqual(cli.claude_code_exchange_role({"kind": "exchange"}), "exchange")

    def test_a_report_only_duplicates_the_same_workers_turn(self):
        report = {"role": "report", "text_head": "Report from worker “Dock fix” (finished a turn):\nDone.", "started": "2026-12-06T10:00:00Z"}
        same_turn = {"role": "exchange", "session_title": "ContextOS · Dock fix", "ended": "2026-12-06T09:58:00Z"}
        other_worker = {"role": "exchange", "session_title": "ContextOS · Dock", "ended": "2026-12-06T09:58:00Z"}
        earlier_turn = {"role": "exchange", "session_title": "ContextOS · Dock fix", "ended": "2026-12-06T08:00:00Z"}
        self.assertTrue(cli.report_duplicates_worker_exchange(report, [report, same_turn]))
        self.assertFalse(cli.report_duplicates_worker_exchange(report, [report, other_worker, earlier_turn]))
        naive = dict(same_turn, ended="2026-12-06T09:58:00")
        self.assertTrue(cli.report_duplicates_worker_exchange(report, [naive]))
        self.assertEqual(usage.item_origin("timeline_event", "claude-code", "ContextOS · Autopsy", "report"), "contextos-report")


if __name__ == "__main__":
    unittest.main()
