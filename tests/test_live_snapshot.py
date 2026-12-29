import isolation  # noqa: F401
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import MagicMock, patch
import test_completion_reliability as fixture
from test_archive_reliability import SyntheticContactReader
import wechat_live as live
import wechat_cli as cli
class LiveSnapshotTests(unittest.TestCase):
    def test_count_timings_keep_interrupted_shard_across_retry_without_content(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        table = "Msg_" + "a" * 32
        db.execute(f"CREATE TABLE {table}(message_content TEXT)")
        db.execute(f"INSERT INTO {table} VALUES ('private-body')")
        db.execute("CREATE TABLE Msg_other(message_content TEXT)")
        db.execute("INSERT INTO Msg_other VALUES ('ignore')")
        folder = Path("private-name/message")
        chat, business = folder / "message_7.db", folder / "biz_message_7.db"
        reader = MagicMock()
        reader.__enter__.return_value = reader
        reader._message_database_sources.return_value = [chat]
        reader._database_files.return_value = [chat, business]
        reader._open.side_effect = [db, db, TimeoutError, db, db, db, db]
        config = {slot: dict(config_path="private-name", local_state_path="private-path")
                  for slot in cli.ACCOUNT_LABELS}
        with (tempfile.TemporaryDirectory() as td, patch.dict(os.environ),
              patch.object(cli, "_read_config", return_value=config),
              patch.object(cli, "_reader", return_value=reader)):
            output = Path(td) / "wechat-count.json"
            trace = output.with_suffix(".timings.jsonl")
            with self.assertRaises(TimeoutError):
                live.write_local_message_count(output)
            self.assertFalse(output.exists())
            first = trace.read_bytes()
            self.assertEqual(json.loads(first.splitlines()[-1]),
                             dict(stage="chat.open.start", slot="secondary", shard=7, elapsedMs=0))
            live.write_local_message_count(output)
            self.assertEqual(first, output.with_suffix(".previous.timings.jsonl").read_bytes())
            counts = live.load(output)
            self.assertEqual(set(counts), {"v", "at", "messages"})
            self.assertEqual(counts["messages"], dict(primary=2, secondary=2, total=4))
            events = [json.loads(line) for line in trace.read_bytes().splitlines()]
            self.assertEqual([e["stage"] for e in events if e["slot"] == "primary" and e["shard"] == 7],
                             [f"{kind}.{operation}{suffix}" for kind in ("chat", "business")
                              for operation in ("open", "count") for suffix in (".start", "")])
            for line in (first + trace.read_bytes()).splitlines():
                event = json.loads(line)
                self.assertEqual(set(event), {"stage", "slot", "shard", "elapsedMs"})
                self.assertIn(event["slot"], (None, "primary", "secondary"))
                self.assertIn(event["shard"], (None, 7))
                self.assertGreaterEqual(event["elapsedMs"], 0)
                self.assertNotIn(b"private", line)
                self.assertNotIn(table.encode(), line)

    def test_archive_completion_time_is_separate_from_snapshot_time(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            archive = root / "contacts" / "primary" / "contact-synthetic"
            case = fixture.CompletionReliabilityTests()
            case.sync(case.args(archive), SyntheticContactReader)
            manifest = live.load(archive / "manifest.json")
            self.assertEqual(datetime.fromisoformat(manifest["completedAt"]).utcoffset(), timedelta(hours=8))
            messages = (archive / "messages.jsonl").read_bytes()
            for expected in (manifest["completedAt"], None):
                if expected is None:
                    manifest.pop("completedAt")
                    manifest.pop("manifestSha256")
                    manifest["manifestSha256"] = cli._sha256(cli._canonical_bytes(manifest))
                    cli._write_json_atomic(archive / "manifest.json", manifest)
                    os.utime(archive / "last-run.json", (4_102_444_800,) * 2)  # Sync later than the check.
                os.utime(archive / "manifest.json", (1, 1))
                live.write_snapshot(root, verify=True)
                snapshot = live.load(root / "live.snapshot.json")
                owner = live.load(root / "live.owner.json")
                self.assertEqual(snapshot["at"], live.stamp(4_102_444_800) if expected is None else snapshot["verification_at"])
                self.assertEqual(snapshot["metrics"]["archive_records"][0]["at"], expected)
                self.assertEqual(owner["metrics"]["archives"][0]["at"], expected)
                self.assertEqual(next(a for a in owner["artifacts"] if a["kind"] == "archive")["at"], expected or snapshot["verification_at"])
                checked = datetime.fromisoformat(snapshot["verification_at"])
                for row in (snapshot["metrics"]["archive_records"][0], owner["metrics"]["archives"][0]):
                    self.assertEqual(row.get("checked_at"), snapshot["verification_at"] if expected is None else None)
                    self.assertEqual(row.get("at_gap"), f"{checked.month}月{checked.day}日 {checked:%H:%M} 核对" if expected is None else None)
                self.assertEqual(snapshot["metrics"]["latest"], live.stamp(manifest["lastCreateTimeS"])[:10])
            self.assertEqual((archive / "messages.jsonl").read_bytes(), messages)

    def test_counts_scope_cached_verification_and_mutation(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            archive = root / "contacts" / "primary" / "contact-synthetic"
            case = fixture.CompletionReliabilityTests()
            case.sync(case.args(archive), SyntheticContactReader)
            stage = root / "other.wechat-transaction" / "staged"
            stage.mkdir(parents=True)
            (stage / "manifest.json").write_bytes((archive / "manifest.json").read_bytes())
            live.write_snapshot(root, verify=True)
            first = live.load(root / "live.snapshot.json")
            artifact = next(a for a in live.load(root / "live.owner.json")["artifacts"] if a["kind"] == "archive")
            self.assertEqual(artifact["open"], dict(source="wechat.contacts", path="primary/contact-synthetic/context.md"))
            self.assertEqual(artifact["public"], "owner")
            self.assertNotIn("contact-synthetic", json.dumps(first))
            m = first["metrics"]
            self.assertEqual((m["archives"], m["integrity"]), (1, "1/1 份"))
            self.assertEqual(m["saved"] + m["missing"], m["media"])
            self.assertEqual(m["messages"], live.load(archive / "manifest.json")["messageCount"])
            self.assertNotIn('"account"', json.dumps(first))
            live.write_snapshot(root)
            self.assertEqual(first, live.load(root / "live.snapshot.json"))
            live.write_snapshot(root, public_copy=root / "public.json")
            before = (root / "public.json").stat().st_mtime_ns
            live.write_snapshot(root, public_copy=root / "public.json")
            self.assertEqual((before, False), ((root / "public.json").stat().st_mtime_ns, "archives" in live.load(root / "public.json")["metrics"]))
            with patch.object(cli, "_default_export_root", return_value=root):
                _, receipt = case.sync(case.args(archive), SyntheticContactReader)
            self.assertEqual(receipt["liveSnapshot"]["status"], "success")
            (archive / "context.md").write_text("changed", encoding="utf-8")
            live.write_snapshot(root)
            self.assertIsNone(live.load(root / "live.snapshot.json")["metrics"]["integrity"])
            self.assertIsNone(live.load(root / "live.snapshot.json")["verification_at"])
            new_archive = root / "contacts" / "secondary" / "contact-next"
            case.sync(case.args(new_archive), SyntheticContactReader)
            live.write_snapshot(root, verify=True)
            opens = [a["open"] for a in live.load(root / "live.owner.json")["artifacts"] if a["kind"] == "archive"]
            self.assertEqual(opens, [dict(source="wechat.contacts", path="secondary/contact-next/context.md")])
            legacy = live.load(new_archive / "manifest.json")
            for key in ("senderIdentityVersion", "senderIdentityUnrecheckedRetainedCount", "manifestSha256"):
                del legacy[key]
            legacy["manifestSha256"] = cli._sha256(cli._canonical_bytes(legacy))
            cli._write_json_atomic(new_archive / "manifest.json", legacy)
            live.write_snapshot(root)
            self.assertEqual(live.load(root / "live.snapshot.json")["metrics"]["identity_coverage"],
                "2 份档案里 1 份按新版核对过说话人，另 1 份等下次点名同步再核；没核对就保留的消息 0 条")

    def test_write_local_message_count_cache_policy(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        table = "Msg_" + "b" * 32
        db.execute(f"CREATE TABLE {table}(message_content TEXT)")
        db.execute(f"INSERT INTO {table} VALUES ('row')")
        chat = Path("private-name/message/message_0.db")
        config = {slot: dict(config_path="private-name", local_state_path="private-path")
                  for slot in cli.ACCOUNT_LABELS}
        for setting, initial_env, mapper, expected_in_reader in (
            ("E:/Cache/WeChatDirect/plain-cache", {}, Path, (None, None)),
            (None, {}, Path, ("0", None)),
            (None, {"WECHAT_DIRECT_CACHE": ""}, Path, ("0", None)),
            (None, {"WECHAT_DIRECT_CACHE": "1"}, Path, ("1", None)),
            (None, {"WECHAT_DIRECT_CACHE_ROOT": "E:/Custom/cache"}, Path, (None, "E:/Custom/cache")),
            ("E:/Cache/WeChatDirect/plain-cache", {"WECHAT_DIRECT_CACHE": "0"}, Path, ("0", None)),
            ("E:/Gated/cache", {}, lambda p: Path("E:/Real/cache") if str(p) == "E:/Gated/cache" else Path(p),
             (None, str(Path("E:/Real/cache")))),
        ):
            observed = []
            reader = MagicMock()
            reader.__enter__.return_value = reader
            reader._message_database_sources.return_value = [chat]
            reader._database_files.return_value = [chat]
            reader._open.return_value = db

            def fake_reader(account, cutoff):
                observed.append((os.environ.get("WECHAT_DIRECT_CACHE"), os.environ.get("WECHAT_DIRECT_CACHE_ROOT")))
                return reader

            with (self.subTest(setting=setting, initial_env=initial_env),
                  tempfile.TemporaryDirectory() as td,
                  patch.dict(os.environ, {}, clear=False),
                  patch.object(cli, "_plaintext_cache_setting", return_value=setting),
                  patch.object(cli, "_read_config", return_value=config),
                  patch.object(cli, "_reader", side_effect=fake_reader)):
                os.environ.pop("WECHAT_DIRECT_CACHE", None)
                os.environ.pop("WECHAT_DIRECT_CACHE_ROOT", None)
                os.environ.update(initial_env)
                live.write_local_message_count(Path(td) / "count.json", path_for_read=mapper)
                self.assertEqual(observed, [expected_in_reader, expected_in_reader])
                self.assertEqual(os.environ.get("WECHAT_DIRECT_CACHE"), initial_env.get("WECHAT_DIRECT_CACHE"))
                self.assertEqual(os.environ.get("WECHAT_DIRECT_CACHE_ROOT"), initial_env.get("WECHAT_DIRECT_CACHE_ROOT"))
        # Verify environment restoration even when reader raises midway.
        with (tempfile.TemporaryDirectory() as td,
              patch.dict(os.environ, {}, clear=False),
              patch.object(cli, "_plaintext_cache_setting", return_value="E:/Gated/cache"),
              patch.object(cli, "_read_config", return_value=config),
              patch.object(cli, "_reader", side_effect=RuntimeError("boom"))):
            os.environ.pop("WECHAT_DIRECT_CACHE", None)
            os.environ.pop("WECHAT_DIRECT_CACHE_ROOT", None)
            with self.assertRaises(RuntimeError):
                live.write_local_message_count(
                    Path(td) / "count.json",
                    path_for_read=lambda p: Path("E:/Real/cache") if str(p) == "E:/Gated/cache" else Path(p),
                )
            self.assertIsNone(os.environ.get("WECHAT_DIRECT_CACHE"))
            self.assertIsNone(os.environ.get("WECHAT_DIRECT_CACHE_ROOT"))
