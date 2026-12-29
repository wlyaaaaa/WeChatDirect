import isolation  # noqa: F401

import io
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import wechat_cli
from test_context_paging import SyntheticReader, _message_row
import test_wechat_source


def row(number, text="", *, kind=1, reply=None, sent=False, stamp=..., packed=b"", server=None):
    if reply is not None:
        kind = 49
        text = (f"<msg><appmsg><title>{text}</title><type>57</type>"
                f"<refermsg><svrid>{reply}</svrid></refermsg></appmsg></msg>")
    values = list(_message_row(local_id=number, server_id=number if server is None else server,
                               create_time=number if stamp is ... else stamp, sort_seq=number,
                               content=text, status=2 if sent else 4))
    values[1], values[7] = kind, packed
    return tuple(values)


class CommitmentTimelineTests(unittest.TestCase):
    def read(self, rows, *options, since="1970-01-01", until="1970-01-01", account="primary"):
        source = SyntheticReader([rows])
        self.addCleanup(source.close)
        source.shards[0][1].execute("PRAGMA query_only=ON")
        source.contacts[0]["lastTimestamp"] = max((r[4] for r in rows if r[4] is not None), default=None)
        reader = source.reader
        # Use native projection, including refermsg, packed voice text and the file subtype.
        del reader._message_from_row
        reader._identity = "synthetic-me"
        reader._expected_self_username_sha256 = None
        reader._exact_media_entries = lambda **kw: [
            {"kind": kw["kind"], "openable": kw["kind"] != "image",
             "locator": f"synthetic-{kw['row']['local_id']}"}
        ]
        out = io.BytesIO()
        with (
            patch.object(wechat_cli, "_read_config", return_value={account: {}}),
            patch.object(wechat_cli, "_reader", return_value=reader),
            patch.object(wechat_cli.sys, "stdout", SimpleNamespace(buffer=out)),
        ):
            code = wechat_cli.main(["commitment-timeline", "--contact", "合成联系人",
                                    "--account", account, "--chat-type", "private",
                                    "--since", since, "--until", until, *options])
        receipt = json.loads(out.getvalue())
        self.assertEqual(code, 0, str(receipt)[:400])
        return receipt

    def test_keyword_reaches_ancestors_and_distant_replies_in_both_directions(self):
        rows = [row(1, "东门见"), row(2, "Project-A", reply=1, sent=True)]
        rows += [row(i, "路上随手拍") for i in range(3, 98)]
        rows += [row(98, "那边在施工", reply=2, stamp=4000),
                 row(99, "那就西门吧", reply=98, stamp=4100),
                 row(100, "其他话题", stamp=4200), row(101, "好的", reply=100, stamp=4210)]
        result = self.read(rows, "--keyword", "project-a", "--limit", "101", account="secondary")
        self.assertEqual(result["account"], "secondary")
        self.assertEqual(result["scannedMessages"], 101)
        self.assertEqual(result["initial"]["nativeId"], {"kind": "server", "value": "1"})
        self.assertEqual([m["serverId"] for m in result["changes"]], ["2", "98", "99"])
        self.assertEqual(result["changes"][0]["sender"]["displayName"], "我")
        self.assertEqual(result["latest"]["quote"]["platformMessageId"], "98")
        self.assertEqual(result["latest"]["time"], "1970-01-01T09:08:20+08:00")
        self.assertEqual(result["latest"]["basis"], "quote")
        self.assertIn("回复 #98", result["summary"])
        self.assertFalse(result["gaps"])

    def test_rescheduling_price_address_confirmation_then_cancellation(self):
        rows = [row(1, "好的"), row(2, "周三三点见，报价 100 元"), row(3, "改到周四下午"),
                row(4, "推迟到周五 18:30", sent=True), row(5, "地址换到南门"),
                row(6, "价格改为 120 元"), row(7, "可以"), row(8, "今天取消了", stamp=8000),
                row(9, "天气不错", stamp=8001)]
        for options in ((), ("--keyword", "报价")):
            with self.subTest(options=options):
                result = self.read(rows, *options)
                self.assertEqual(result["initial"]["serverId"], "2")
                self.assertEqual([m["clue"] for m in result["changes"]],
                                 ["改动", "改动", "改动", "改动", "答复", "取消"])
                self.assertEqual(result["latest"]["content"], "今天取消了")
                self.assertEqual(result["latest"], result["changes"][-1])
                self.assertIn("南门", result["summary"])
                self.assertIn("120 元", result["summary"])
                self.assertIn("今天取消了", result["summary"])

    def test_nearby_media_and_native_voice_clue_preserve_bound_references(self):
        packed = test_wechat_source.ExactIdentityAndMediaTests._packed_voice("改到四点")
        rows = [row(1, kind=3), row(2, "约在门口"), row(3, kind=34, packed=packed),
                row(4, kind=34), row(5, "<appmsg><title>路线.pdf</title><type>6</type></appmsg>", kind=49),
                row(6, kind=3, stamp=3000)]
        result = self.read(rows, "--keyword", "门口")
        media = result["linked_media"]
        self.assertEqual([m["serverId"] for m in media], ["1", "3", "4", "5"])
        self.assertEqual(media[0]["relatedTo"], result["initial"]["nativeId"])
        self.assertEqual(media[0]["time"], "1970-01-01T08:00:01+08:00")
        self.assertEqual(media[1]["content"], "改到四点")
        self.assertFalse(media[1]["voiceTranscription"]["verbatimVerified"])
        self.assertEqual(media[3]["media_manifest"][0]["locator"], "synthetic-5")
        self.assertEqual(result["latest"]["contentSource"], "wechat_native_cache")
        self.assertIn("语音转写", result["summary"])
        self.assertEqual(result["status"], "partial")
        self.assertIn("voice_transcript_missing", {g["kind"] for g in result["gaps"]})
        self.assertIn("media_not_openable", {g["kind"] for g in result["gaps"]})

    def test_directly_quoted_image_is_kept_even_when_not_nearby(self):
        rows = [row(1, kind=3), row(2, "就在这里集合", reply=1, stamp=7200)]
        result = self.read(rows, "--keyword", "集合")
        self.assertEqual(result["linked_media"][0]["basis"], "quote")
        self.assertEqual(result["linked_media"][0]["nativeId"], result["initial"]["nativeId"])
        self.assertEqual(result["latest"]["quote"]["platformMessageId"], "1")

    def test_missing_voice_text_is_a_gap_even_when_no_keyword_matches(self):
        rows = [row(1, "周三见"), row(2, kind=34), row(3, "改到周四")]
        result = self.read(rows, "--keyword", "采购")
        self.assertIsNone(result["initial"])
        self.assertIsNone(result["latest"])
        self.assertEqual(result["linked_media"], [])
        self.assertEqual(result["status"], "partial")
        self.assertIn("voice_transcript_missing", {g["kind"] for g in result["gaps"]})

    def test_time_bounds_limit_and_no_hit_never_claim_full_history(self):
        rows = [row(1, "约在公园"), row(2, "好", reply=1), row(3, "改到明天", stamp=57600)]
        result = self.read(rows, since="1970-01-01T08:00:02")
        self.assertIn("quote_outside_window", {g["kind"] for g in result["gaps"]})
        self.assertIn("newer_messages_outside_window", {g["kind"] for g in result["gaps"]})
        self.assertIsNone(result["initial"])
        self.assertEqual(result["requestedWindow"]["untilS"], 57599)
        truncated = self.read(rows, "--limit", "1", "--keyword", "公园")
        self.assertTrue(truncated["coverage"]["hasMore"])
        self.assertEqual(truncated["continuation"]["command"], "context")
        self.assertIsNone(truncated["latest"])
        self.assertIn("window_truncated", {g["kind"] for g in truncated["gaps"]})
        self.assertIn("quote_outside_limit", {g["kind"] for g in truncated["gaps"]})
        empty = self.read(rows, since="1970-01-03", until="1970-01-03")
        self.assertEqual(empty["availableHistoryHint"]["status"], "older_local_messages_exist")
        self.assertIn("empty_window", {g["kind"] for g in empty["gaps"]})

    def test_missing_target_cannot_bind_to_same_number_local_id(self):
        rows = [row(1, "话题甲", server=0), row(2, "另一个话题", reply=1)]
        result = self.read(rows, "--keyword", "话题甲")
        self.assertEqual(result["initial"]["nativeId"], {"kind": "local", "value": "1"})
        self.assertEqual(result["changes"], [])
        self.assertEqual(result["gaps"][0]["kind"], "quote_target_missing")

    def test_untimed_quote_target_is_a_gap_and_later_replies_are_kept(self):
        rows = [row(1, "约在东门", stamp=None), row(2, "改到三点", reply=1),
                row(3, "那就南门吧", reply=2)]
        result = self.read(rows, "--keyword", "三点")
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["gaps"], [{"kind": "quote_target_time_unknown",
                                          "message": {"kind": "server", "value": "2"}, "targetServerId": "1"}])
        self.assertEqual(result["initial"]["quote"]["platformMessageId"], "1")
        self.assertEqual(result["initial"]["content"], "改到三点")
        self.assertEqual(result["latest"]["content"], "那就南门吧")
        self.assertEqual(result["latest"]["basis"], "quote")

    def test_repeated_quotes_look_up_each_target_once_per_page_and_keep_every_gap(self):
        reader = wechat_cli.DirectWeChatReader
        lookup = reader.fetch_message_by_server_id
        for size in (120, 500):
            replies = [row(i, "改到三点", reply=1) for i in range(2, size + 2)]
            for targets, effect, gap in (
                ([row(1, "原约定")], lookup, {"kind": "quote_outside_window", "targetServerId": "1"}),
                ([], lookup, {"kind": "quote_target_missing", "targetServerId": "1"}),
                ([], wechat_cli.WeChatDirectError("synthetic"),
                 {"kind": "quote_target_unavailable", "reason": "WeChatDirectError"}),
            ):
                with self.subTest(size=size, kind=gap["kind"]), patch.object(
                    reader, "fetch_message_by_server_id", autospec=True, side_effect=effect
                ) as fetch:
                    result = self.read(targets + replies, "--limit", str(size), since="1970-01-01T08:00:02")
                    self.assertEqual(fetch.call_count, 1)
                    events = [result["initial"], *result["changes"]]
                    ids = [str(i) for i in range(2, size + 2)]
                    self.assertEqual([m["serverId"] for m in events], ids)
                    self.assertEqual([m["quote"]["platformMessageId"] for m in events], ["1"] * size)
                    self.assertEqual(result["gaps"], [
                        {**gap, "message": {"kind": "server", "value": i}} for i in ids
                    ])

    def test_empty_keyword_and_over_limit_fail_before_any_read(self):
        for command, flag, value, reason in (
            ("commitment-timeline", "--keyword", " ", "cli_arguments_invalid"),
            ("commitment-timeline", "--limit", "501", "scan_limit_invalid"),
            ("context", "--return-limit", "81", "return_limit_invalid"),
        ):
            out = io.BytesIO()
            with (
                self.subTest(command=command, flag=flag),
                patch.object(wechat_cli, "_read_config") as config,
                patch.object(wechat_cli.sys, "stdout", SimpleNamespace(buffer=out)),
            ):
                self.assertNotEqual(wechat_cli.main([command, "--contact", "合成联系人", flag, value]), 0)
                self.assertEqual(json.loads(out.getvalue())["error"], reason)
                config.assert_not_called()
