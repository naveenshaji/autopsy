import contextlib
from datetime import datetime, timedelta, timezone
import fcntl
import io
import json
import multiprocessing
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from autopsy_memory import backup_retention as retention
from autopsy_memory import backups, cli

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
# Old enough not to count as just written by another process.
SETTLED = NOW - timedelta(minutes=5)


def payload(graph="memory", size=10):
    return {
        "schema_version": 1, "exported_at": "x", "workspace": {"id": "/root"}, "graph_name": graph,
        "include_operational": True,
        "items": [{"stable_key": "test:one", "kind": "decision", "content": "x" * size}],
        "relations": [], "structural_edges": [],
    }


def write(support, at, *, graph="memory", size=10, origin="automatic", mtime=None):
    name = f"autopsy-memory-{at:%Y%m%dT%H%M%S%f}Z-{uuid.uuid4().hex}.json"
    path = Path(support) / "Backups" / name
    backups.write_backup_snapshot(payload(graph, size), app_support=support, output=path, origin=origin)
    stamp = (mtime or at).timestamp()
    os.utime(path, (stamp, stamp))
    return path


def write_and_prune(arguments):
    support, worker = arguments
    for index in range(6):
        backups.write_backup_snapshot(
            payload(), app_support=support, output=backups.unique_backup_path(app_support=support), origin="automatic")
        retention.prune_after_write(app_support=support, validate=cli.backup_is_restorable)
    return worker


class RetentionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.support = Path(self.temp.name) / "Support"
        self.checked = []
        clean = {k: v for k, v in os.environ.items() if not k.startswith("AUTOPSY_BACKUP_")}
        for patch in (
            mock.patch.dict(os.environ, clean, clear=True),
            mock.patch.object(backups.os, "fsync"),  # thousands of small files; durability is tested elsewhere
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def validate(self, path):
        self.checked.append(path.name)
        return True

    def prune(self, **kwargs):
        kwargs.setdefault("validate", self.validate)
        kwargs.setdefault("now", NOW)
        return retention.prune_backups(app_support=self.support, **kwargs)

    def names(self):
        return {path.name for path in (self.support / "Backups").glob("autopsy-memory-*.json")}

    def half_hourly(self, days):
        return [write(self.support, SETTLED - timedelta(minutes=30 * index)) for index in range(days * 48)]

    def test_months_of_half_hourly_backups_become_a_bounded_spread(self):
        paths = self.half_hourly(60)
        report = self.prune()
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["removed"], len(paths) - report["kept"])
        self.assertLessEqual(report["kept"], 5 + 6 + 14 + 8 + 6)
        left = self.names()
        self.assertTrue({path.name for path in paths[:5]} <= left)
        days = {name[15:23] for name in left}
        self.assertTrue({f"{NOW - timedelta(days=index):%Y%m%d}" for index in range(14)} <= days)
        self.assertLess(min(days), f"{NOW - timedelta(days=45):%Y%m%d}")
        # Every kept snapshot was checked, and no sidecar was left behind or lost.
        self.assertTrue(left <= set(self.checked))
        sidecars = {path.name for path in (self.support / "Backups").glob("*.sha256")}
        self.assertEqual(sidecars, {name + ".sha256" for name in left})
        self.assertEqual(self.prune()["removed"], 0)

    def test_a_dry_run_deletes_nothing(self):
        paths = self.half_hourly(3)
        report = self.prune(dry_run=True)
        self.assertGreater(report["would_remove"], 0)
        self.assertEqual(report["would_remove"], len(report["would_remove_files"]))
        self.assertEqual(self.names(), {path.name for path in paths})

    def test_old_backups_survive_when_they_are_all_there_is(self):
        paths = [write(self.support, NOW - timedelta(days=800 + index)) for index in range(5)]
        self.prune()
        self.assertEqual(self.names(), {path.name for path in paths[:3]})

    def test_age_limit_removes_old_backups_but_a_gap_does_not(self):
        old = write(self.support, NOW - timedelta(days=200))
        within = [write(self.support, NOW - timedelta(days=100 + index)) for index in range(3)]
        new = [write(self.support, NOW - timedelta(minutes=index)) for index in range(3)]
        self.prune()
        self.assertEqual(self.names(), {path.name for path in within + new})
        self.assertNotIn(old.name, self.names())

    def test_size_limit_thins_but_keeps_reach_and_the_newest(self):
        paths = [write(self.support, SETTLED - timedelta(days=index), size=10_000) for index in range(14)]
        with mock.patch.dict(os.environ, {"AUTOPSY_BACKUP_MAX_TOTAL_MB": str(6 * 10_500 / 1024 / 1024)}):
            report = self.prune()
        self.assertEqual(report["kept"], 6)
        left = self.names()
        self.assertTrue({path.name for path in paths[:3]} <= left)
        self.assertIn(paths[-1].name, left)

    def test_size_limit_never_goes_below_the_minimum(self):
        paths = [write(self.support, SETTLED - timedelta(days=index), size=10_000) for index in range(6)]
        with mock.patch.dict(os.environ, {"AUTOPSY_BACKUP_MAX_TOTAL_MB": "0.0001"}):
            self.prune()
        self.assertEqual(self.names(), {path.name for path in paths[:3]})

    def test_manual_backups_outlive_automatic_ones_and_are_bounded(self):
        manual = [write(self.support, NOW - timedelta(hours=3, minutes=index), origin="manual") for index in range(14)]
        automatic = self.half_hourly(2)
        self.prune()
        left = self.names()
        self.assertTrue({path.name for path in manual[:10]} <= left)
        self.assertFalse({path.name for path in manual[10:]} & left)
        self.assertIn(automatic[0].name, left)

    def test_an_aged_out_manual_backup_under_a_size_limit_is_not_an_error(self):
        write(self.support, NOW - timedelta(days=400), origin="manual")
        for index in range(6):
            write(self.support, NOW - timedelta(days=index), size=10_000)
        with mock.patch.dict(os.environ, {"AUTOPSY_BACKUP_MAX_TOTAL_MB": "0.04"}):
            self.assertEqual(self.prune()["status"], "ok")

    def test_unrestorable_backups_never_stand_in_for_good_ones(self):
        good = [write(self.support, NOW - timedelta(days=2, minutes=index)) for index in range(4)]
        bad = [write(self.support, NOW - timedelta(minutes=5 + index)) for index in range(12)]
        broken = {path.name for path in bad}
        report = self.prune(validate=lambda path: path.name not in broken)
        left = self.names()
        self.assertTrue({path.name for path in good} <= left)
        self.assertEqual(left & broken, {path.name for path in bad[:3]})
        self.assertEqual(report["unrestorable"], 3)

    def test_nothing_is_deleted_when_no_backup_can_be_restored(self):
        paths = self.half_hourly(2)
        self.assertEqual(self.prune(validate=lambda path: False)["removed"], 0)
        self.assertEqual(self.names(), {path.name for path in paths})

    def test_changed_bytes_are_caught_even_if_the_size_matches(self):
        paths = [write(self.support, SETTLED - timedelta(minutes=10 * index)) for index in range(60)]
        newest = paths[0]
        data = newest.read_bytes()
        written = newest.stat().st_mtime
        newest.write_bytes(data.replace(b"xxx", b"yyy", 1))
        # Keep the old mtime: a file changed after the test's fixed NOW would count as just written.
        os.utime(newest, (written, written))
        report = self.prune()
        self.assertEqual(report["unrestorable"], 1)
        self.assertTrue({path.name for path in paths[:4]} <= self.names())

    def test_a_short_time_budget_deletes_nothing_until_all_checks_are_done(self):
        paths = self.half_hourly(3)
        runs = 0
        while True:
            report = self.prune(check_seconds=0)
            runs += 1
            if report["status"] != "checking":
                break
            self.assertEqual(self.names(), {path.name for path in paths})
            self.assertLess(runs, 100)
        self.assertGreater(runs, 1)
        self.assertGreater(report["removed"], 0)
        self.assertEqual(len(self.checked), len(set(self.checked)))

    def test_a_sudden_shrink_holds_on_to_the_larger_backups(self):
        large = [write(self.support, NOW - timedelta(days=1, minutes=index), size=50_000) for index in range(6)]
        for index in range(40):
            write(self.support, SETTLED - timedelta(minutes=index), size=100)
        with mock.patch.dict(os.environ, {"AUTOPSY_BACKUP_MAX_TOTAL_MB": "0.0001"}):
            self.prune()
        self.assertTrue({path.name for path in large[:3]} <= self.names())

    def test_backups_of_different_memories_do_not_push_each_other_out(self):
        other = [write(self.support, NOW - timedelta(days=30, minutes=index), graph="other") for index in range(3)]
        self.half_hourly(3)
        self.prune()
        self.assertTrue({path.name for path in other} <= self.names())

    def test_files_retention_does_not_own_are_left_alone(self):
        self.half_hourly(2)
        folder = self.support / "Backups"
        kept = write(self.support, NOW - timedelta(days=1, minutes=7))
        retention.keep_marker_path(kept).write_text("before a repair")
        no_sidecar = write(self.support, NOW - timedelta(days=1, minutes=8))
        backups.backup_manifest_path(no_sidecar).unlink()
        wrong_size = write(self.support, NOW - timedelta(days=1, minutes=9))
        with wrong_size.open("ab") as stream:
            stream.write(b" ")
        future = write(self.support, NOW + timedelta(days=2))
        named = folder / "autopsy-memory-before-upgrade.json"
        backups.write_backup_snapshot(payload(), app_support=self.support, output=named)
        target = self.support / "elsewhere.json"
        target.write_text("{}")
        link = folder / f"autopsy-memory-20261201T000000000000Z-{'a' * 32}.json"
        link.symlink_to(target)
        (folder / "embedded-rollback-1").mkdir()
        report = self.prune()
        self.assertGreater(report["removed"], 0)
        for path in (kept, no_sidecar, wrong_size, future, named, target, folder / "embedded-rollback-1"):
            self.assertTrue(path.exists(), path)
        self.assertTrue(link.is_symlink())
        self.assertEqual(report["not_managed"], 6)

    def test_a_fresh_unchecked_backup_is_kept_but_replaces_nothing(self):
        good = [write(self.support, NOW - timedelta(minutes=30 * index)) for index in range(1, 80)]
        before = self.prune()["kept"]
        fresh = [write(self.support, NOW - timedelta(seconds=index)) for index in range(6)]
        report = self.prune(validate=lambda path: self.fail("a fresh file was checked"))
        self.assertEqual(report["removed"], 0)
        self.assertEqual(report["kept"], before + len(fresh))
        self.assertIn(good[0].name, self.names())

    def test_the_caller_can_vouch_for_the_snapshot_it_just_checked(self):
        newest = self.half_hourly(1)[0]
        self.prune(verified=newest)
        self.assertNotIn(newest.name, self.checked)

    def test_it_can_be_turned_off_and_bad_settings_fall_back(self):
        paths = self.half_hourly(2)
        with mock.patch.dict(os.environ, {"AUTOPSY_BACKUP_RETENTION": "off"}):
            self.assertEqual(self.prune()["status"], "disabled")
        self.assertEqual(len(self.names()), len(paths))
        for value in ("", "abc", "-1", "nan", "inf"):
            with mock.patch.dict(os.environ, {"AUTOPSY_BACKUP_MAX_TOTAL_MB": value, "AUTOPSY_BACKUP_MAX_AGE_DAYS": value}):
                limits = retention.retention_limits()
                self.assertEqual(limits.max_total_bytes, 2048 * 1024 * 1024, value)
                self.assertEqual(limits.max_age, timedelta(days=180), value)
        with mock.patch.dict(os.environ, {"AUTOPSY_BACKUP_MAX_TOTAL_MB": "0", "AUTOPSY_BACKUP_MAX_AGE_DAYS": "0"}):
            self.assertEqual(retention.retention_limits(), retention.Limits(0, None))

    def test_a_marker_keeps_a_whole_folder(self):
        paths = self.half_hourly(2)
        (self.support / "Backups" / ".keep").touch()
        self.assertEqual(self.prune()["status"], "disabled")
        self.assertEqual(self.names(), {path.name for path in paths})

    def test_a_second_process_steps_aside(self):
        paths = self.half_hourly(2)
        (self.support / "Config").mkdir(exist_ok=True)
        with open(self.support / "Config" / "backup-prune.lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(self.prune()["status"], "busy")
        self.assertEqual(len(self.names()), len(paths))

    def test_a_backup_that_arrives_during_the_checks_is_not_lost(self):
        self.half_hourly(2)
        arrived = []

        def validate(path):
            if not arrived:
                arrived.append(write(self.support, NOW - timedelta(seconds=1)))
            return True

        self.assertGreater(self.prune(validate=validate)["removed"], 0)
        self.assertIn(arrived[0].name, self.names())

    def test_a_file_that_cannot_be_deleted_is_reported(self):
        self.half_hourly(2)
        unlink = Path.unlink

        def refuse(path, *args, **kwargs):
            if path.name.startswith("autopsy-memory-"):
                raise PermissionError("read-only")
            return unlink(path, *args, **kwargs)

        with mock.patch.object(Path, "unlink", refuse):
            report = self.prune()
        self.assertEqual(report["status"], "error")
        self.assertEqual(report["removed"], 0)

    def test_old_half_written_files_go_and_new_ones_stay(self):
        write(self.support, NOW)
        folder = self.support / "Backups"
        old, new = folder / ".autopsy-backup-old.tmp", folder / ".autopsy-backup-new.tmp"
        for path, age in ((old, 2 * 86400), (new, 60)):
            path.write_text("partial")
            os.utime(path, (NOW.timestamp() - age,) * 2)
        self.prune()
        self.assertFalse(old.exists())
        self.assertTrue(new.exists())

    def test_several_processes_writing_and_pruning_at_once(self):
        for index in range(60):
            write(self.support, datetime.now(timezone.utc) - timedelta(hours=1 + index))
        context = multiprocessing.get_context("spawn")
        with context.Pool(4) as pool:
            pool.map(write_and_prune, [(str(self.support), index) for index in range(4)])
        report = retention.prune_backups(app_support=self.support, validate=cli.backup_is_restorable)
        self.assertIn(report["status"], {"ok", "checking"})
        left = list((self.support / "Backups").glob("autopsy-memory-*.json"))
        self.assertGreaterEqual(len(left), 24)  # the 24 new ones are too young to delete
        self.assertLess(len(left), 60 + 24)
        for path in left:
            self.assertTrue(backups.verify_backup_snapshot(path, require_manifest=True)["valid"])
        sidecars = {path.name for path in (self.support / "Backups").glob("*.sha256")}
        self.assertEqual(sidecars, {path.name + ".sha256" for path in left})


class RetentionCLITests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.support = Path(self.temp.name) / "Support"
        for patch in (
            mock.patch.object(cli, "APP_SUPPORT_DIR_DEFAULT", self.support),
            mock.patch.object(cli, "export_memory_payload", side_effect=lambda *a, **k: payload()),
            mock.patch.dict(os.environ, {"AUTOPSY_AUTO_BACKUP_MIN_INTERVAL_SECONDS": "", "AUTOPSY_AUTO_BACKUP_AFTER_WRITE": ""}),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        os.environ.pop("AUTOPSY_BACKUP_RETENTION", None)

    def run_backup(self, *arguments):
        args = cli.build_parser().parse_args(["backup", *arguments])
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            args.func(args)
        return json.loads(output.getvalue())

    def test_automatic_backups_prune_and_say_what_they_are(self):
        now = datetime.now(timezone.utc)
        for index in range(1, 100):
            write(self.support, now - timedelta(minutes=30 * index))
        result = cli.maybe_auto_backup_after_write(object(), {}, reason="test")
        self.assertEqual(result["status"], "created")
        for _ in range(50):
            if result["retention"]["status"] == "ok":
                break
            result = cli.maybe_auto_backup_after_write(object(), {}, reason="test")
        self.assertGreater(result["retention"]["removed"], 0)
        manifest = json.loads(backups.backup_manifest_path(result["written"]).read_text())
        self.assertEqual(manifest["origin"], "automatic")
        self.assertTrue(Path(result["written"]).exists())

    def test_a_prune_failure_does_not_fail_the_write(self):
        with mock.patch.object(cli.backup_retention, "prune_backups", side_effect=OSError("disk trouble")):
            result = cli.maybe_auto_backup_after_write(object(), {}, reason="test")
        self.assertEqual(result["status"], "created")
        self.assertEqual(result["retention"]["status"], "error")

    def test_the_interval_sees_backups_made_by_other_processes(self):
        with mock.patch.dict(os.environ, {"AUTOPSY_AUTO_BACKUP_MIN_INTERVAL_SECONDS": "1800"}):
            old = write(self.support, datetime.now(timezone.utc) - timedelta(hours=2))
            self.assertEqual(cli.maybe_auto_backup_after_write(object(), {}, reason="test")["status"], "created")
            for path in (self.support / "Backups").glob("autopsy-memory-*.json"):
                os.utime(path, (old.stat().st_mtime,) * 2)
            write(self.support, datetime.now(timezone.utc))
            self.assertEqual(cli.maybe_auto_backup_after_write(object(), {}, reason="test")["status"], "skipped")

    def test_prune_command_needs_no_runtime(self):
        now = datetime.now(timezone.utc)
        for index in range(100):
            write(self.support, now - timedelta(minutes=30 * index + 5))
        with mock.patch.object(cli, "open_workspace_graph", side_effect=AssertionError("runtime opened")):
            plan = self.run_backup("--prune", "--dry-run")
            done = self.run_backup("--prune")
            status = self.run_backup("--status")
        self.assertEqual(plan["retention"]["would_remove"], done["retention"]["removed"])
        self.assertEqual(status["backup"]["count"], done["retention"]["kept"])
        self.assertEqual(status["limits"]["max_total_bytes"], 2048 * 1024 * 1024)

    def test_manual_backup_is_marked_and_pruning_skips_custom_outputs(self):
        with mock.patch.object(cli, "open_workspace_graph", return_value=(None, {}, None, object())):
            receipt = self.run_backup()
            custom = self.run_backup("--output", str(Path(self.temp.name) / "mine.json"))
        self.assertEqual(json.loads(Path(receipt["manifest"]).read_text())["origin"], "manual")
        self.assertIn("retention", receipt)
        self.assertNotIn("retention", custom)

    def test_a_restorable_check_says_no_without_printing(self):
        path = write(self.support, datetime.now(timezone.utc))
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.assertTrue(cli.backup_is_restorable(path))
            data = payload()
            data["items"] *= 2  # a duplicate key: the checksum is fine but restore refuses it
            broken = self.support / "Backups" / f"autopsy-memory-20261126T000000000000Z-{'b' * 32}.json"
            backups.write_backup_snapshot(data, app_support=self.support, output=broken)
            self.assertFalse(cli.backup_is_restorable(broken))
        self.assertEqual(stderr.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
