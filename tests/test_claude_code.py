import io
import json
import unittest
from unittest import mock

from autopsy_memory import claude_code, cli, mcp_bridge, recall


def entry(kind, **fields):
    return json.dumps({"type": kind, "sessionId": "s-1", **fields})


TRANSCRIPT = [
    entry("custom-title", customTitle="Dock work"),
    entry("user", uuid="u1", timestamp="2026-11-16T23:40:00.000Z", cwd="/home/me/proj",
          message={"role": "user", "content": "<canvas-thread>\nAttached to: nothing\n</canvas-thread>\n\nMake the dock smaller"}),
    entry("assistant", uuid="a1", timestamp="2026-11-16T23:40:05.000Z", message={"role": "assistant", "content": [
        {"type": "thinking", "thinking": "private"},
        {"type": "text", "text": "Shrinking it."},
        {"type": "tool_use", "id": "t1", "name": "Edit", "input": {"file_path": "/home/me/proj/Dock.qml"}},
    ]}),
    entry("user", uuid="r1", timestamp="2026-11-16T23:40:06.000Z", message={"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t1", "content": "ok"},
    ]}),
    entry("attachment", attachment={"type": "queued_command", "prompt": "and no bounce please"}),
    entry("attachment", attachment={"type": "queued_command", "prompt": "<task-notification>x</task-notification>"}),
    entry("assistant", uuid="a2", timestamp="2026-11-16T23:41:00.000Z", message={"role": "assistant", "content": [
        {"type": "text", "text": "Done: smaller icons, no bounce."},
    ]}),
    entry("user", uuid="m1", isMeta=True, message={"role": "user", "content": "[Image: original 10x10]"}),
    entry("user", uuid="c1", timestamp="2026-11-16T23:50:00.000Z", isCompactSummary=True,
          message={"role": "user", "content": "This session is being continued...\n\nSummary:\nWe shrank the dock."}),
    entry("assistant", uuid="a3", timestamp="2026-11-16T23:51:00.000Z", message={"role": "assistant", "content": [
        {"type": "text", "text": "Continuing after the recap."},
    ]}),
    entry("user", uuid="u2", timestamp="2026-11-17T00:00:00.000Z",
          message={"role": "user", "content": [{"type": "text", "text": "<local-command-stdout>x</local-command-stdout>"}]}),
    "not json",
]


class ClaudeCodeTranscriptTests(unittest.TestCase):
    def setUp(self):
        self.parsed = claude_code.parse_transcript(TRANSCRIPT)

    def test_session_fields(self):
        self.assertEqual(self.parsed["session_id"], "s-1")
        self.assertEqual(self.parsed["title"], "Dock work")
        self.assertEqual(self.parsed["cwd"], "/home/me/proj")
        self.assertEqual(self.parsed["parse_errors"], 1)

    def test_one_exchange_per_human_prompt_plus_recap(self):
        kinds = [(e["uuid"], e["kind"]) for e in self.parsed["exchanges"]]
        self.assertEqual(kinds, [("u1", "exchange"), ("c1", "summary")])

    def test_exchange_keeps_conversation_and_drops_machinery(self):
        exchange = self.parsed["exchanges"][0]
        self.assertEqual(exchange["prompt"], "Make the dock smaller")
        self.assertIn("<canvas-thread>", exchange["context"])
        self.assertIn("User (while Claude worked): and no bounce please", exchange["text"])
        self.assertIn("Done: smaller icons, no bounce.", exchange["text"])   # a short last message takes earlier ones along
        self.assertIn("Continuing after the recap.", exchange["text"])   # compaction is mid-turn
        self.assertNotIn("private", exchange["text"])
        self.assertNotIn("task-notification", exchange["text"])
        self.assertEqual(exchange["files"], ["/home/me/proj/Dock.qml"])
        self.assertEqual(exchange["tools"], {"Edit": 1})
        self.assertEqual(exchange["ended"], "2026-11-16T23:51:00.000Z")

    def test_recap_keeps_summary_text(self):
        self.assertEqual(self.parsed["exchanges"][1]["prompt"], "We shrank the dock.")

    def test_keys_are_stable_as_transcript_grows(self):
        grown = claude_code.parse_transcript(TRANSCRIPT + [entry("assistant", uuid="a9", timestamp="2026-11-17T00:01:00.000Z",
                                                                  message={"role": "assistant", "content": [{"type": "text", "text": "More."}]})])
        before = {e["uuid"]: e["sha"] for e in self.parsed["exchanges"]}
        after = {e["uuid"]: e["sha"] for e in grown["exchanges"]}
        self.assertEqual(set(before), set(after))
        self.assertNotEqual(before["u1"], after["u1"])     # the live exchange changed
        self.assertEqual(before["c1"], after["c1"])        # the recap did not
        self.assertEqual(claude_code.exchange_stable_key("s-1", "u1"), "claude-session:s-1#u1")

    def test_split_passages_respects_size_and_keeps_text(self):
        text = "\n\n".join(f"Paragraph {n} " + "word " * 60 for n in range(10))
        passages = claude_code.split_passages(text, size=400)
        self.assertGreater(len(passages), 3)
        self.assertTrue(all(len(p) <= 800 for p in passages))
        self.assertEqual("".join(passages).replace("\n", "").replace(" ", ""), text.replace("\n", "").replace(" ", ""))


def turn(*replies, prompt="Why is it slow?", uuid="t1"):
    lines = [entry("user", uuid=uuid, timestamp="2026-12-01T00:00:00.000Z", message={"role": "user", "content": prompt})]
    for number, reply in enumerate(replies):
        lines.append(entry("assistant", uuid=f"{uuid}-{number}", timestamp=f"2026-12-01T00:0{number + 1}:00.000Z",
                           message={"role": "assistant", "content": [{"type": "text", "text": reply}]}))
    return lines


class StoredTextTests(unittest.TestCase):
    def test_only_the_answer_is_kept_of_a_long_turn(self):
        answer = "It saved the whole database after every write. " * 10
        exchange = claude_code.parse_transcript(turn("Let me look at the logs.", "Now the profiler.", answer))["exchanges"][0]
        self.assertEqual(exchange["text"], f"User: Why is it slow?\n\nClaude: {answer.strip()}")

    def test_files_are_kept_beside_the_text_and_still_count_as_a_change(self):
        def with_file(name):
            use = {"type": "tool_use", "name": "Edit", "input": {"file_path": name}}
            return claude_code.parse_transcript(turn("Done.") + [entry("assistant", uuid="x", timestamp="2026-12-01T00:01:00.000Z",
                                                 message={"role": "assistant", "content": [use]})])["exchanges"][0]
        first, second = with_file("/p/a.py"), with_file("/p/b.py")
        self.assertEqual(first["files"], ["/p/a.py"])
        self.assertNotIn("a.py", first["text"])
        self.assertNotEqual(first["sha"], second["sha"])

    def test_repeats_are_left_out(self):
        exchanges = [
            {"uuid": "1", "kind": "exchange", "prompt": "a"}, {"uuid": "2", "kind": "summary", "prompt": "recap 1"},
            {"uuid": "3", "kind": "report", "prompt": "Report from worker “X” (finished a turn):\nDone."},
            {"uuid": "4", "kind": "report", "prompt": "Report from goal “Y” (escalation):\nStuck."},
            {"uuid": "5", "kind": "summary", "prompt": "recap 2"},
        ]
        keep, left_out = claude_code.stored_exchanges(exchanges)
        self.assertEqual([exchange["uuid"] for exchange in keep], ["1", "4", "5"])
        self.assertEqual([exchange["uuid"] for exchange in left_out], ["2", "3"])

    def test_old_stored_text_becomes_todays_shape_and_stays_put(self):
        commentary = "\n\n".join(f"Step {number}: looking around." for number in range(200))
        answer = "It saved the whole database after every write."
        old = ('User: <from-agent thread="o" title="Boss">\nWhy is it slow?\n</from-agent>\n\n'
               f"User (while Claude worked): and fix it\n\nClaude: {commentary}\n\n{answer}\n\nFiles: /p/a.py, /p/b.py")
        slim = claude_code.slim_stored_text(old)
        self.assertTrue(slim.startswith("Agent “Boss”: Why is it slow?\n\nUser (while Claude worked): and fix it\n\nClaude: Step "))
        self.assertTrue(slim.endswith(answer))
        self.assertLess(len(slim), 2600)
        self.assertEqual(claude_code.slim_stored_text(slim), slim)
        self.assertEqual(claude_code.slim_stored_text("Summary of the conversation so far:\n\nx\n\nClaude: y", "recap"),
                         "Summary of the conversation so far:\n\nx\n\nClaude: y")


class RememberHelperTests(unittest.TestCase):
    def test_fulltext_query_drops_stopwords(self):
        self.assertEqual(recall.fulltext_query("What did we decide about the dock?"), "decide|dock")

    def test_embedding_text_skips_summary_that_repeats_body(self):
        text = cli.embedding_text_for_item("Title", "Body starts here…", "Body starts here and goes on")
        self.assertEqual(text, "Title\nBody starts here and goes on")
        self.assertEqual(cli.embedding_text_for_item("Title", "1 Dec · shop — Title → Fixed", "Body"), "Title\nBody")


class McpFramingTests(unittest.TestCase):
    def test_newline_json_is_answered_in_kind(self):
        stdin = io.BytesIO(b'{"jsonrpc":"2.0","id":1,"method":"ping"}\n')
        stdout = io.BytesIO()
        with mock.patch.object(mcp_bridge.sys, "stdin", mock.Mock(buffer=stdin)), \
                mock.patch.object(mcp_bridge.sys, "stdout", mock.Mock(buffer=stdout)):
            message = mcp_bridge.read_message()
            mcp_bridge.write_message({"jsonrpc": "2.0", "id": message["id"], "result": {}})
        self.assertEqual(stdout.getvalue(), b'{"jsonrpc":"2.0","id":1,"result":{}}\n')

    def test_content_length_framing_still_works(self):
        body = b'{"jsonrpc":"2.0","id":2,"method":"ping"}'
        stdin = io.BytesIO(b"Content-Length: %d\r\n\r\n" % len(body) + body)
        stdout = io.BytesIO()
        with mock.patch.object(mcp_bridge.sys, "stdin", mock.Mock(buffer=stdin)), \
                mock.patch.object(mcp_bridge.sys, "stdout", mock.Mock(buffer=stdout)):
            message = mcp_bridge.read_message()
            mcp_bridge.write_message({"id": message["id"]})
        self.assertTrue(stdout.getvalue().startswith(b"Content-Length: "))

    def test_compact_response_is_defined(self):
        self.assertEqual(mcp_bridge.compact_response({"a": [1, "é"]}), '{"a":[1,"é"]}')
        self.assertEqual(mcp_bridge.compact_response("1. A memory"), "1. A memory")


def codex(kind, payload, ts="2026-11-18T23:11:49.000Z"):
    return json.dumps({"timestamp": ts, "type": kind, "payload": payload})


class CodexRolloutTests(unittest.TestCase):
    ROLLOUT = [
        codex("session_meta", {"id": "c-1", "cwd": "/home/me/proj", "git": {"branch": "main"}}),
        codex("response_item", {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "rules"}]}),
        codex("response_item", {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "<environment_context>x</environment_context>"}]}),
        codex("response_item", {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Fix the dock"}]}),
        codex("response_item", {"type": "reasoning", "summary": []}),
        codex("response_item", {"type": "custom_tool_call", "name": "apply_patch", "call_id": "1",
                                "input": "*** Begin Patch\n*** Update File: shell/Dock.qml\n@@\n*** End Patch"}),
        codex("response_item", {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Fixed it."}]},
              ts="2026-11-18T23:12:00.000Z"),
    ]

    def test_rollout_becomes_exchanges(self):
        parsed = claude_code.parse_codex_rollout(self.ROLLOUT)
        self.assertEqual(parsed["harness"], "codex")
        self.assertEqual(parsed["session_id"], "c-1")
        self.assertEqual(len(parsed["exchanges"]), 1)
        exchange = parsed["exchanges"][0]
        self.assertIn("User: Fix the dock", exchange["text"])
        self.assertIn("Codex: Fixed it.", exchange["text"])
        self.assertEqual(exchange["files"], ["/home/me/proj/shell/Dock.qml"])
        self.assertEqual(exchange["tools"], {"apply_patch": 1})
        again = claude_code.parse_codex_rollout(self.ROLLOUT)["exchanges"][0]
        self.assertEqual(again["uuid"], exchange["uuid"])   # stable across re-reads

    def test_keys_do_not_collide_with_claude(self):
        self.assertEqual(claude_code.session_stable_key("x", "codex"), "codex-session:x")
        self.assertEqual(claude_code.session_stable_key("x"), "claude-session:x")


if __name__ == "__main__":
    unittest.main()


def contextos_prompt(words, memory=True):
    """What ContextOS sends a thread: its context blocks, a recall block, then the message."""
    recalled = ('<memory>\nRecalled automatically from the user\'s past conversations.\n'
                '- today 02:25 · a ContextOS thread — "old" [claude-session:x#y]\n'
                '  Context given with the prompt: <memory> Recalled automatically… older recall, clipped\n</memory>\n\n') if memory else ""
    return ('<canvas-thread>\nNot attached to any window or workspace (free-standing work).\n</canvas-thread>\n\n'
            '<preferences>\nThe user\'s standing preferences:\n- Zen is the only browser.\n</preferences>\n\n'
            + recalled + words)


HOST_TRANSCRIPT = [
    entry("custom-title", customTitle="ContextOS · Areas"),
    entry("user", uuid="h1", timestamp="2026-12-06T01:00:00.000Z", cwd="/home/me/proj",
          message={"role": "user", "content": contextos_prompt(
              '<from-agent thread="o" title="Orchestrator">\nFix the dock bounce.\n</from-agent>')}),
    entry("attachment", attachment={"type": "queued_command", "prompt": [
        {"type": "text", "text": contextos_prompt("<person-said>\nalso make it smaller\n</person-said>")}]}),
    entry("attachment", attachment={"type": "queued_command", "prompt": contextos_prompt(
        '<thread-update id="c-2" title="Old work" state="interrupted: restart">\nIts turn was cut off.\n</thread-update>', memory=False)}),
    entry("assistant", uuid="ha1", timestamp="2026-12-06T01:01:00.000Z", message={"role": "assistant", "content": [
        {"type": "text", "text": "Bounce removed; the dock is 10% smaller."}]}),
    entry("user", uuid="h2", timestamp="2026-12-06T01:10:00.000Z", message={"role": "user", "content":
        '<areas>\n- a-1 "Dock"\n</areas>\n<archived-areas>Archived areas: a-2 "Old".</archived-areas>\n\n'
        '<thread-update id="c-1" title="Dock fix" state="finished a turn">\nThe bounce came from a stale animation.\n'
        'Files it changed this turn: /home/me/proj/Dock.qml\n</thread-update>'}),
    entry("assistant", uuid="ha2", timestamp="2026-12-06T01:10:05.000Z", message={"role": "assistant", "content": [
        {"type": "text", "text": "Noted."}]}),
    entry("user", uuid="h3", timestamp="2026-12-06T01:20:00.000Z", message={"role": "user", "content":
        '<digest id="d" items="1">\nThe person is back. Write the summary.\n</digest>'}),
    entry("assistant", uuid="ha3", timestamp="2026-12-06T01:20:05.000Z", message={"role": "assistant", "content": [
        {"type": "text", "text": "The dock fix is done."}]}),
    entry("user", uuid="h4", timestamp="2026-12-06T01:30:00.000Z", message={"role": "user", "content":
        '<goal-update id="g" title="Outreach" worker="c-9" why="escalation">\nRun 4 (daily) done.\nIt escalates: needs a login.\n</goal-update>'}),
    entry("user", uuid="h5", timestamp="2026-12-06T01:40:00.000Z", message={"role": "user", "content":
        '<thread-update id="c-1" title="Dock fix" state="interrupted: restart">\nIts turn was cut off.\n</thread-update>\n\n'
        '<thread-update id="c-3" title="Other" state="interrupted: restart">\nIts turn was cut off.\n</thread-update>'}),
    entry("assistant", uuid="ha5", timestamp="2026-12-06T01:40:05.000Z", message={"role": "assistant", "content": [
        {"type": "text", "text": "Resuming the dock fix."}]}),
]


class HostContextTests(unittest.TestCase):
    def setUp(self):
        self.parsed = claude_code.parse_transcript(HOST_TRANSCRIPT)
        self.by_uuid = {e["uuid"]: e for e in self.parsed["exchanges"]}

    def test_machinery_is_left_out_with_its_replies(self):
        self.assertEqual([(e["uuid"], e["kind"]) for e in self.parsed["exchanges"]],
                         [("h1", "exchange"), ("h2", "report"), ("h4", "report")])
        everything = "\n".join(e["text"] for e in self.parsed["exchanges"])
        self.assertNotIn("The dock fix is done.", everything)        # the digest's answer
        self.assertNotIn("Resuming the dock fix.", everything)       # answer to a cut-off notice
        self.assertNotIn("cut off", everything)

    def test_context_and_recall_never_become_text(self):
        for exchange in self.parsed["exchanges"]:
            for junk in ("canvas-thread", "standing preferences", "Recalled automatically", "older recall",
                         "Context given with the prompt", "Archived areas", "<memory"):
                self.assertNotIn(junk, exchange["text"])
                self.assertNotIn(junk, " ".join(passage for passage in claude_code.split_passages(exchange["text"])))
        first = self.by_uuid["h1"]
        self.assertIn("<preferences>", first["context"])
        self.assertNotIn("Recalled automatically", first["context"])
        self.assertTrue(first["prompt"].startswith('<from-agent thread="o"'))
        self.assertEqual(claude_code.exchange_label("ContextOS · Areas", first), "Fix the dock bounce.")

    def test_followup_blocks_are_read_like_prompts(self):
        text = self.by_uuid["h1"]["text"]
        self.assertIn("User (while Claude worked): also make it smaller", text)   # the person's words, unwrapped
        self.assertNotIn("[{'type'", text)
        self.assertEqual(text.count("User (while Claude worked)"), 1)   # the cut-off notice is dropped
        self.assertIn("Claude: Bounce removed; the dock is 10% smaller.", text)

    def test_reports_keep_who_and_what(self):
        report = self.by_uuid["h2"]
        self.assertTrue(report["text"].startswith("Report from worker “Dock fix” (finished a turn):\nThe bounce came"))
        self.assertIn("Claude: Noted.", report["text"])
        self.assertNotIn("User:", report["text"])
        self.assertEqual(claude_code.exchange_label("ContextOS · Areas", report),
                         "Report from worker “Dock fix”: The bounce came from a stale animation.")
        goal = self.by_uuid["h4"]
        self.assertTrue(goal["text"].startswith("Report from goal “Outreach” (escalation):\nRun 4 (daily) done."))

    def test_another_agents_words_are_not_the_users(self):
        self.assertTrue(self.by_uuid["h1"]["text"].startswith("Agent “Orchestrator”: Fix the dock bounce.\n\n"))

    def test_legacy_archived_areas_line_is_context(self):
        legacy = ('<areas>\n- a-1 "Dock"\n</areas>\nArchived areas: a-2 "Old". Never route to them or make a new area in '
                  'their place: offer to restore one (restore_area) when work belongs there.\n\n<goals>\ng\n</goals>\n\n'
                  '<person-message id="p1">\nmove the dock work to Old\n</person-message>')
        words, context = claude_code._split_context(legacy)
        self.assertEqual(words, "move the dock work to Old")
        self.assertIn("Archived areas", context)

    def test_title_comes_from_a_real_prompt(self):
        self.assertEqual(self.parsed["first_prompt"].splitlines()[0], '<from-agent thread="o" title="Orchestrator">')

    def test_drop_recall_ends_at_the_blocks_own_closing_line(self):
        # recalled excerpts quote older blocks, clipped: an opening tag with no closing one
        block = ("<canvas-thread>\nx\n</canvas-thread>\n\n<memory>\nRecalled automatically.\n"
                 "- today · \"old\" [k]\n  User: [{'text': '<memory>\\nRecalled automatically… clipped\n"
                 "  Context given with the prompt: <memory> - a <memory>y</memory> z\n</memory>\n\n"
                 "<from-agent thread=\"o\" title=\"O\">\nThe brief.\n</from-agent>")
        self.assertEqual(claude_code._drop_recall(block),
                         "<canvas-thread>\nx\n</canvas-thread>\n\n\n<from-agent thread=\"o\" title=\"O\">\nThe brief.\n</from-agent>")
        self.assertEqual(claude_code._drop_recall("a <memory-hint>h</memory-hint>b"), "a b")
        self.assertEqual(claude_code._drop_recall("keep <memoryless> and a `<memory>` block"), "keep <memoryless> and a `<memory>` block")
        self.assertEqual(claude_code._drop_recall("a <memory>one line</memory> b"), "a  b")
