from __future__ import annotations

import isolation  # noqa: F401

import argparse
from contextlib import closing, redirect_stderr
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import wechat_cli
from wechat_source import DirectWeChatReader, MESSAGE_FETCH_PAGE_SIZE, read_timings


SESSION_ID = "wxid-synthetic-contact"
OTHER_SESSION_ID = "wxid-other-contact"
MESSAGE_TABLE = "Msg_" + hashlib.md5(
    SESSION_ID.encode("utf-8"), usedforsecurity=False
).hexdigest()


def _message_row(
    *,
    local_id: int,
    server_id: int,
    create_time: int,
    sort_seq: int,
    content: str,
    status: int = 4,
) -> tuple[object, ...]:
    return (
        local_id,
        1,
        server_id,
        1,
        create_time,
        content,
        "",
        "",
        "",
        sort_seq,
        status,
        "",
    )


def _make_shard(name: str, rows: list[tuple[object, ...]]) -> tuple[Path, sqlite3.Connection]:
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.execute(
        f"CREATE TABLE {MESSAGE_TABLE}("
        "local_id INTEGER, local_type INTEGER, server_id INTEGER, "
        "real_sender_id INTEGER, create_time INTEGER, message_content TEXT, "
        "source TEXT, packed_info_data TEXT, compress_content TEXT, "
        "sort_seq INTEGER, status INTEGER, origin_source TEXT)"
    )
    connection.execute(f"CREATE INDEX idx_{name}_time ON {MESSAGE_TABLE}(create_time)")
    connection.execute(f"CREATE INDEX idx_{name}_sort ON {MESSAGE_TABLE}(sort_seq)")
    connection.execute(f"CREATE INDEX idx_{name}_server ON {MESSAGE_TABLE}(server_id)")
    connection.executemany(
        f"INSERT INTO {MESSAGE_TABLE} VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    connection.commit()
    return Path.cwd() / f"synthetic-{name}.db", connection


class SyntheticReader:
    def __init__(
        self,
        shard_rows: list[list[tuple[object, ...]]],
        contacts: list[dict[str, object]] | None = None,
        *,
        unreadable_content: bool = False,
    ) -> None:
        self.shards = [
            _make_shard(str(index), rows) for index, rows in enumerate(shard_rows)
        ]
        self.contacts = contacts or [
            {
                "nativeId": SESSION_ID,
                "sessionType": "contact",
                "displayName": "合成联系人",
                "remark": "合成联系人",
                "nickname": None,
                "alias": None,
                "lastTimestamp": 10_000,
            }
        ]
        self.reader = object.__new__(DirectWeChatReader)
        self.reader._storage = Path.cwd()
        self.reader.account_identity_commitment = "a" * 64
        self.reader._message_connections = lambda _table=None: list(self.shards)
        self.reader._session_is_registered = lambda session_id: session_id in {
            SESSION_ID,
            OTHER_SESSION_ID,
        }
        self.reader._sender_index_for_message_source = lambda _source: {}
        self.reader._message_from_row = self._project_row
        self.reader.list_contacts = self._list_contacts
        self.reader.list_group_member_labels = lambda _session_id: []
        self.reader.close = lambda: None
        self.unreadable_content = unreadable_content

    def _list_contacts(self, *, include_unregistered: bool = False):
        del include_unregistered
        return [dict(item) for item in self.contacts]

    def _project_row(self, **kwargs):
        row = kwargs["row"]
        content = row["message_content"]
        message = {
            "serverId": row["server_id"],
            "localId": row["local_id"],
            "localType": row["local_type"],
            "sortSeq": row["sort_seq"],
            "createTime": row["create_time"],
            "content": None if self.unreadable_content else content,
            "status": row["status"],
            "isSend": True if row["status"] == 2 else False if row["status"] == 4 else None,
            "isSystem": False,
            "senderRole": "self" if row["status"] == 2 else "other" if row["status"] == 4 else "unknown",
            "direction": "outgoing" if row["status"] == 2 else "incoming" if row["status"] == 4 else "unknown",
            "type": "text",
        }
        if self.unreadable_content:
            message["contentGap"] = "message_content_unparsed"
        return message

    def close(self) -> None:
        for _path, connection in self.shards:
            connection.close()


def _message_key(message: dict[str, object]) -> tuple[object, ...]:
    return tuple(message["_pageKey"])


def _public_identity(message: dict[str, object]) -> tuple[str, str] | None:
    server_id = message.get("serverId")
    if server_id not in (None, 0, "0"):
        return "server", str(server_id)
    local_id = message.get("localId")
    if local_id not in (None, 0, "0"):
        return "local", str(local_id)
    return None


class ContextPagingTests(unittest.TestCase):
    def test_search_prefilter_preserves_decoded_text_and_conflicts_beyond_window(self):
        from compression import zstd
        from wechat_source import DirectSchemaError

        def row(i, kind, content, packed=b"", stamp=10):
            return (i, kind, i, 1, stamp, content, "", packed, "", i, 4, "")
        packed = b"\x08\x9e\x02\x10\x02\x2a\x08\x08\x02\x12\x04meet\x58\x00"
        source = SyntheticReader([[row(1, 1, zstd.compress(b"meet")), row(2, 34, "", packed),
                                   row(3, 49, "<msg><appmsg><title>meet</title></appmsg></msg>"),
                                   row(4, 1, "other"), row(5, 1, "")], []])
        self.addCleanup(source.close)
        reader = source.reader
        del reader._message_from_row
        reader.include_media = False
        opts = dict(since_s=1, end_s=20, limit=10)
        normal = reader.fetch_messages(SESSION_ID, **opts)["messages"]
        def fast():
            return reader._fetch_message_page(SESSION_ID, **opts, search_match=lambda s: "meet" in s)["messages"]
        hits = fast()
        self.assertEqual([m for m in hits if not m.get("_miss")], normal[:3])
        self.assertEqual([m["content"] for m in hits[:3]], ["meet"] * 3)
        self.assertTrue(hits[-1]["contentGap"])
        source.shards[1][1].execute(f"INSERT INTO {MESSAGE_TABLE} VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                                    row(4, 1, "edited", stamp=30))
        with self.assertRaisesRegex(DirectSchemaError, "message_identity_is_conflicting"):
            fast()

    def test_indexed_window_streams_first_batch_in_full_legacy_order(self):
        source = SyntheticReader([[
            _message_row(local_id=i if i % 11 else 0, server_id=i if i % 5 else 0,
                         create_time=i // 600 if i % 71 else None,
                         sort_seq=i % 3 if i % 7 else None, content=str(i))
            for i in range(50_000)
        ]])
        self.addCleanup(source.close)
        db = source.shards[0][1]
        queries = []
        db.set_trace_callback(queries.append)
        source.reader.fetch_messages(SESSION_ID, since_s=0, end_s=83, limit=3)
        db.set_trace_callback(None)
        sql = next(q for q in queries if "AS _rowid" in q and "ORDER BY" in q)
        legacy = sql.replace("ORDER BY create_time DESC,",
                             "ORDER BY (create_time IS NOT NULL) DESC, coalesce(create_time, -1) DESC,")

        # Compare SQLite work, independent of machine load and clock resolution.
        def first_batch_steps(query):
            steps = 0
            def tick():
                nonlocal steps
                steps += 1
                return 0
            db.set_progress_handler(tick, 1000)
            try:
                with closing(db.execute(query)) as cursor:
                    self.assertEqual(len(cursor.fetchmany(MESSAGE_FETCH_PAGE_SIZE)), MESSAGE_FETCH_PAGE_SIZE)
            finally:
                db.set_progress_handler(None, 0)
            return steps

        self.assertLess(first_batch_steps(sql) * 10, first_batch_steps(legacy))
        actual = [r["_rowid"] for r in db.execute(sql)]
        self.assertEqual(len(actual), sum(i % 71 != 0 for i in range(50_000)))
        self.assertEqual(actual, [r["_rowid"] for r in db.execute(legacy)])

    def test_every_boundary_against_unsliced_merge_with_ties_and_untimed_rows(self):
        rows = [_message_row(local_id=i if i % 11 else 0, server_id=i if i % 5 else 0,
                             create_time=i // 7 if i > 4 else None, sort_seq=i % 2,
                             content=str(i)) for i in range(1, 112)]
        source = SyntheticReader([rows, [r for r in rows if r[2] and r[2] % 3 == 0]])
        self.addCleanup(source.close)
        queries = []
        source.shards[0][1].set_trace_callback(queries.append)
        for since, around, fallback in ((0, None, False), (0, 8, False),
                                        (None, None, False), (0, None, True)):
            if fallback:
                for i, (_, connection) in enumerate(source.shards):
                    connection.execute(f"DROP INDEX idx_{i}_time")
            options = dict(since_s=since, end_s=80, around_s=around,
                           allow_unindexed_time_fallback=fallback)
            full = source.reader.fetch_messages(SESSION_ID, limit=500, **options)["messages"]
            remaining = sorted(full, key=_message_key)
            before = None
            while remaining:
                queries.clear()
                page = source.reader.fetch_messages(SESSION_ID, limit=3, before_key=before, **options)
                expected, remaining = remaining[-3:], remaining[:-3]
                self.assertEqual(page["messages"], [item for item in full if item in expected])
                self.assertEqual(page["sync"]["hasMore"], bool(remaining))
                upper = before[1] if before and before[0] and around is None else 80
                sql = next(q for q in queries if "ORDER BY" in q and "AS _rowid" in q)
                self.assertIn(f"create_time <= {upper} ", sql)
                before = expected[0]["_pageKey"] if remaining else None
                self.assertEqual(page["sync"]["nextBeforeKey"], before)

    def test_self_group_page_resolves_other_sender_quote_outside_selection(self):
        group = 'synthetic-group@chatroom'
        group_table = 'Msg_' + hashlib.md5(group.encode(), usedforsecurity=False).hexdigest()
        original_project = SyntheticReader._project_row
        def project(reader, **kwargs):
            result = original_project(reader, **kwargs)
            if result['serverId'] == 2:
                result['quote'] = {'platformMessageId': '1'}
            return result
        rows = [
            _message_row(local_id=1, server_id=1, create_time=100, sort_seq=1, content='other context'),
            _message_row(local_id=2, server_id=2, create_time=200, sort_seq=2, content='own response', status=2),
        ]
        with patch.dict(globals(), {'SESSION_ID': group, 'MESSAGE_TABLE': group_table}), patch.object(SyntheticReader, '_project_row', project):
            args = self._fetch_args(contact=group, scan_limit=1, return_limit=1)
            args.self_only = True
            result = self._run_context([rows], args)
        self.assertEqual([m['content'] for m in result['messages']], ['own response'])
        self.assertEqual([m['content'] for m in result['quotedMessages']], ['other context'])
        self.assertEqual(result['quotedMessages'][0]['senderRole'], 'other')
        self.assertFalse(result['gaps'])

    def test_self_selection_skips_other_bodies_and_pages_all_native_candidates(self):
        rows = [
            _message_row(local_id=i, server_id=i, create_time=i, sort_seq=i,
                         content=str(i), status=2 if i in {1, 101, 501} else 4)
            for i in range(1, 601)
        ]
        args = self._fetch_args(scan_limit=2, return_limit=2)
        args.self_only = True
        first = self._run_context([rows], args)
        self.assertEqual(first['selectionScope'], 'self_messages_and_unresolved_senders')
        self.assertEqual([m['content'] for m in first['messages']], ['101', '501'])
        self.assertTrue(first['coverage']['hasMore'])
        self.assertTrue(first['coverage']['returnedAllScanned'])
        second_args = self._fetch_args(scan_limit=2, return_limit=2, cursor=first['continuation']['cursor'])
        second = self._run_context([rows], second_args)
        self.assertEqual([m['content'] for m in second['messages']], ['1'])
        self.assertFalse(second['coverage']['hasMore'])
        self.assertEqual(second['selectionScope'], first['selectionScope'])

    def test_self_selection_retains_unknown_senders_and_deduplicates_shards(self):
        own = _message_row(local_id=2, server_id=2, create_time=200, sort_seq=2, content='own', status=2)
        unknown = _message_row(local_id=1, server_id=1, create_time=100, sort_seq=1, content='unknown', status=99)
        args = self._fetch_args(scan_limit=80, return_limit=80)
        args.self_only = True
        result = self._run_context([[own, unknown], [own]], args)
        self.assertEqual([m['content'] for m in result['messages']], ['unknown', 'own'])
        self.assertEqual(result['returnedSenderRoleCounts']['self'], 1)
        self.assertEqual(result['returnedSenderRoleCounts']['unknown'], 1)

    def test_self_filter_cannot_be_added_to_an_all_sender_cursor(self):
        rows = [_message_row(local_id=i, server_id=i, create_time=i, sort_seq=i, content=str(i)) for i in (1, 2)]
        first = self._run_context([rows], self._fetch_args(scan_limit=1, return_limit=1))
        args = self._fetch_args(scan_limit=1, return_limit=1, cursor=first['continuation']['cursor'])
        args.self_only = True
        with self.assertRaises(wechat_cli.ProductError) as error:
            self._run_context([rows], args)
        self.assertEqual(str(error.exception), 'context_cursor_query_mismatch')

    def test_self_selection_reports_empty_for_a_window_with_only_other_senders(self):
        rows = [_message_row(local_id=i, server_id=i, create_time=i, sort_seq=i, content=str(i)) for i in range(1, 601)]
        args = self._fetch_args(scan_limit=1, return_limit=1)
        args.self_only = True
        result = self._run_context([rows], args)
        self.assertEqual(result['messages'], [])
        self.assertFalse(result['coverage']['hasMore'])
        self.assertEqual(result['coverage']['senderScope'], 'self_messages_and_unresolved_senders')

    @staticmethod
    def _fetch_args(
        *,
        account: str = "primary",
        contact: str = "合成联系人",
        contains: str | None = None,
        around: str | None = None,
        cursor: str | None = None,
        since: str | None = "1970-01-01T00:00:00+00:00",
        until: str | None = "1970-01-01T00:10:00+00:00",
        scan_limit: int = 120,
        return_limit: int = 24,
        lookback_days: int = 1,
    ) -> argparse.Namespace:
        return argparse.Namespace(
            config="synthetic-config.json",
            account=account,
            contact=contact,
            since=since,
            until=until,
            around=around,
            contains=contains,
            cursor=cursor,
            lookback_days=lookback_days,
            scan_limit=scan_limit,
            return_limit=return_limit,
        )

    @staticmethod
    def _run_context(
        shard_rows: list[list[tuple[object, ...]]],
        args: argparse.Namespace,
        *,
        contacts: list[dict[str, object]] | None = None,
        unreadable_content: bool = False,
        now: int = 1_000,
    ) -> dict[str, object]:
        created: list[SyntheticReader] = []

        def reader_factory(_account, _cutoff):
            reader = SyntheticReader(
                shard_rows,
                contacts=contacts,
                unreadable_content=unreadable_content,
            )
            created.append(reader)
            return reader.reader

        config = {"primary": {}, "secondary": {}}
        try:
            with (
                patch.object(wechat_cli, "_read_config", return_value=config),
                patch.object(wechat_cli, "_reader", side_effect=reader_factory),
                patch.object(wechat_cli.time, "time", return_value=now),
            ):
                return wechat_cli._context_result(args)
        finally:
            for reader in created:
                reader.close()

    def test_actual_fetch_pages_are_complete_across_duplicate_server_local_and_row_ids(self):
        duplicate = _message_row(
            local_id=50, server_id=500, create_time=100, sort_seq=1, content="server"
        )
        source = SyntheticReader(
            [
                [
                    duplicate,
                    _message_row(
                        local_id=40, server_id=0, create_time=100, sort_seq=1, content="local"
                    ),
                    _message_row(
                        local_id=0, server_id=0, create_time=90, sort_seq=1, content="row"
                    ),
                    _message_row(
                        local_id=10, server_id=100, create_time=80, sort_seq=1, content="other"
                    ),
                ],
                [
                    duplicate,
                    _message_row(
                        local_id=30, server_id=0, create_time=100, sort_seq=1, content="local-2"
                    ),
                    _message_row(
                        local_id=0, server_id=0, create_time=70, sort_seq=1, content="row-2"
                    ),
                ],
            ]
        )
        try:
            complete = source.reader.fetch_messages(
                SESSION_ID, since_s=None, end_s=1_000, limit=100
            )["messages"]
            expected = {_message_key(item) for item in complete}
            seen: list[tuple[object, ...]] = []
            before_key = None
            for _ in range(10):
                fetched = source.reader.fetch_messages(
                    SESSION_ID,
                    since_s=None,
                    end_s=1_000,
                    limit=2,
                    before_key=before_key,
                )
                page = fetched["messages"]
                page_keys = [_message_key(item) for item in page]
                seen.extend(page_keys)
                sync = fetched["sync"]
                if not sync["hasMore"]:
                    break
                before_key = sync["nextBeforeKey"]
                self.assertIsNotNone(before_key)
            else:
                self.fail("pagination did not terminate")
            self.assertEqual(len(seen), len(set(seen)))
            self.assertEqual(set(seen), expected)
        finally:
            source.close()

    def test_context_keyword_on_next_page_is_partial_then_matched(self):
        rows = [
            _message_row(local_id=3, server_id=3, create_time=300, sort_seq=3, content="new"),
            _message_row(local_id=2, server_id=2, create_time=200, sort_seq=2, content="middle"),
            _message_row(local_id=1, server_id=1, create_time=100, sort_seq=1, content="needle"),
        ]
        first = self._run_context(
            [rows],
            self._fetch_args(contains="needle", scan_limit=2, return_limit=1),
        )
        self.assertEqual(first["status"], "partial")
        self.assertEqual(first["search"]["status"], "not_found_in_page")
        continuation = first["continuation"]
        self.assertIsNotNone(continuation)
        second_args = self._fetch_args(
            contains="needle",
            scan_limit=2,
            return_limit=1,
            cursor=continuation["cursor"],
            since=None,
            until=None,
        )
        second = self._run_context([rows], second_args)
        self.assertEqual(second["status"], "success")
        self.assertEqual(second["search"]["status"], "matched")
        self.assertEqual([item["content"] for item in second["messages"]], ["needle"])

    def test_context_scan_limit_larger_than_return_limit_does_not_skip_older_messages(self):
        rows = [
            _message_row(
                local_id=value,
                server_id=value if value % 2 else 0,
                create_time=100 if value <= 6 else 90,
                sort_seq=1,
                content=str(value),
            )
            for value in range(1, 9)
        ]
        args = self._fetch_args(scan_limit=5, return_limit=2)
        collected: list[tuple[str, str]] = []
        for _ in range(10):
            result = self._run_context([rows], args)
            collected.extend(
                identity
                for item in result["messages"]
                if (identity := _public_identity(item)) is not None
            )
            continuation = result["continuation"]
            if continuation is None:
                break
            args = self._fetch_args(
                scan_limit=5,
                return_limit=2,
                cursor=continuation["cursor"],
                since=None,
                until=None,
            )
        else:
            self.fail("context pagination did not terminate")
        self.assertEqual(len(collected), len(set(collected)))
        self.assertEqual(
            set(collected),
            {
                ("server", str(value)) if value % 2 else ("local", str(value))
                for value in range(1, 9)
            },
        )

    def test_actual_context_around_finds_target_with_more_than_512_newer_rows(self):
        rows = [
            _message_row(
                local_id=20,
                server_id=20,
                create_time=20,
                sort_seq=20,
                content="around-target",
            )
        ] + [
            _message_row(
                local_id=value,
                server_id=value,
                create_time=value,
                sort_seq=value,
                content="newer",
            )
            for value in range(1_000, 1_600)
        ]
        result = self._run_context(
            [rows],
            self._fetch_args(
                around="1970-01-01T00:00:20+00:00",
                since="1970-01-01T00:00:00+00:00",
                until="1970-01-01T00:33:20+00:00",
                scan_limit=24,
                return_limit=1,
            ),
            now=2_000,
        )
        self.assertEqual([item["content"] for item in result["messages"]], ["around-target"])

    def test_context_cursor_rejects_account_contact_keyword_and_time_changes(self):
        rows = [
            _message_row(local_id=3, server_id=3, create_time=300, sort_seq=3, content="new"),
            _message_row(local_id=2, server_id=2, create_time=200, sort_seq=2, content="middle"),
            _message_row(local_id=1, server_id=1, create_time=100, sort_seq=1, content="needle"),
        ]
        contacts = [
            {
                "nativeId": SESSION_ID,
                "sessionType": "contact",
                "displayName": "合成联系人",
                "remark": "合成联系人",
                "nickname": None,
                "alias": None,
                "lastTimestamp": 10_000,
            },
            {
                "nativeId": OTHER_SESSION_ID,
                "sessionType": "contact",
                "displayName": "其他联系人",
                "remark": "其他联系人",
                "nickname": None,
                "alias": None,
                "lastTimestamp": 10_000,
            },
        ]
        first = self._run_context(
            [rows],
            self._fetch_args(contains="needle", scan_limit=2, return_limit=1),
            contacts=contacts,
        )
        cursor = first["continuation"]["cursor"]

        cases = (
            (self._fetch_args(account="secondary", contains="needle", cursor=cursor, since=None, until=None), "context_cursor_query_mismatch"),
            (self._fetch_args(contact="其他联系人", contains="needle", cursor=cursor, since=None, until=None), "context_cursor_target_mismatch"),
            (self._fetch_args(contains="different", cursor=cursor, since=None, until=None), "context_cursor_query_mismatch"),
            (self._fetch_args(contains="needle", cursor=cursor, since="1970-01-01T00:01:00+00:00", until=None), "context_cursor_query_mismatch"),
        )
        for args, expected in cases:
            with self.subTest(expected=expected):
                with self.assertRaisesRegex(wechat_cli.ProductError, expected):
                    self._run_context([rows], args, contacts=contacts)

    def test_return_limit_one_returns_keyword_hit_instead_of_preceding_message(self):
        rows = [
            _message_row(local_id=1, server_id=1, create_time=1, sort_seq=1, content="before"),
            _message_row(local_id=2, server_id=2, create_time=2, sort_seq=2, content="needle"),
            _message_row(local_id=3, server_id=3, create_time=3, sort_seq=3, content="after"),
        ]
        result = self._run_context(
            [rows],
            self._fetch_args(contains="needle", scan_limit=3, return_limit=1),
        )
        self.assertEqual([item["content"] for item in result["messages"]], ["needle"])

    def test_single_unreadable_message_is_indeterminate_instead_of_not_found(self):
        row = _message_row(
            local_id=1,
            server_id=1,
            create_time=1,
            sort_seq=1,
            content="opaque",
        )
        result = self._run_context(
            [[row]],
            self._fetch_args(contains="needle", scan_limit=1, return_limit=1),
            unreadable_content=True,
        )
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["search"]["status"], "indeterminate_content_gaps")


class PagedSearchTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = self.root / "accounts.json"
        accounts = {}
        for slot in ("primary", "secondary"):
            storage = self.root / slot / "db_storage"
            (storage / "message").mkdir(parents=True)
            digest = wechat_cli._sha256(slot.encode())
            accounts[slot] = dict(config_path=slot, local_state_path="unused",
                                  expected_source_identity_sha256=digest,
                                  expected_moments_author_sha256=digest)
            with closing(sqlite3.connect(storage / "contact.db")) as db:
                db.execute("CREATE TABLE contact(username, alias, remark, nick_name)")
                db.execute("INSERT INTO contact VALUES(?, '', '同名', '')", (SESSION_ID,))
                db.commit()
            with closing(sqlite3.connect(storage / "session.db")) as db:
                db.execute("CREATE TABLE SessionTable(username, last_timestamp)")
                db.execute("INSERT INTO SessionTable VALUES(?, 50)", (SESSION_ID,))
                db.commit()
            rows = [_message_row(local_id=i, server_id=i, create_time=i, sort_seq=i,
                                 status=99 if i == 1 else 2,
                                 content=slot + (" needle" if i == 1 else str(i)))
                    for i in range(1, 11)]
            self.shard(slot, 0, rows)
            self.shard(slot, 1, rows[::2])
        self.config.write_text(json.dumps(accounts), encoding="utf-8")
        self.enterContext(patch("wechat_source.load_direct_source_identity",
                                side_effect=lambda slot, _: (self.root / slot, "0" * 64, slot)))
        self.enterContext(patch.object(wechat_cli.time, "time", return_value=1000))

    def shard(self, slot, index, rows):
        path = self.root / slot / "db_storage" / "message" / f"message_{index}.db"
        with closing(_make_shard(str(index), rows)[1]) as src, closing(sqlite3.connect(path)) as db:
            src.backup(db)

    def request(self, slot):
        return wechat_cli.parser().parse_args([
            "context", "--config", str(self.config), "--account", slot, "--contact", "同名",
            "--since", "1970-01-01T00:00:00Z", "--until", "1970-01-01T00:01:00Z",
            "--contains", "needle", "--scan-limit", "2", "--return-limit", "1", "--self-only",
        ])

    def test_each_slot_matches_separate_calls_through_four_empty_pages(self):
        for slot in ("primary", "secondary"):
            args = self.request(slot)
            with read_timings() as profile:
                pages = list(wechat_cli.iter_context_pages(args, max_pages=5))
            self.assertEqual(profile["counts"]["targetReuses"], 4)
            self.assertEqual(profile["counts"]["shardsProbed"], 2)
            self.assertEqual(profile["counts"]["catalogReuses"], 4)
            self.assertEqual([p["search"]["status"] for p in pages], ["not_found_in_page"] * 4 + ["matched"])
            self.assertEqual(pages[-1]["messages"][0]["content"], slot + " needle")
            self.assertEqual(pages[-1]["messages"][0]["senderRole"], "unknown")
            for page in pages:
                self.assertEqual(page, wechat_cli._context_result(args))
                args.cursor = (page["continuation"] or {}).get("cursor")
        with self.assertRaisesRegex(wechat_cli.ProductError, "contact_ambiguous"):
            next(wechat_cli.iter_context_pages(self.request("auto"), max_pages=5))

    def test_new_shard_and_changed_contacts_are_not_hidden(self):
        pages = wechat_cli.iter_context_pages(self.request("primary"), max_pages=5)
        self.assertFalse(next(pages)["messages"])
        self.shard("primary", 2, [_message_row(local_id=51, server_id=51, create_time=8,
                                               sort_seq=51, content="needle new", status=2)])
        self.assertEqual(next(pages)["messages"][0]["content"], "needle new")
        storage = self.root / "primary" / "db_storage"
        with closing(sqlite3.connect(storage / "contact.db")) as db:
            db.execute("UPDATE contact SET remark='改名'")
            db.commit()
        with self.assertRaisesRegex(wechat_cli.ProductError, "contact_not_found"):
            next(pages)

    def test_alias_change_must_not_rebind_a_live_cursor(self):
        storage = self.root / "primary" / "db_storage"
        with closing(sqlite3.connect(storage / "session.db")) as db:
            db.execute("INSERT INTO SessionTable VALUES(?, 50)", (OTHER_SESSION_ID,))
            db.commit()
        pages = wechat_cli.iter_context_pages(self.request("primary"), max_pages=5)
        self.assertFalse(next(pages)["messages"])
        alias = dict(name="同名", account="primary", nativeId=OTHER_SESSION_ID,
                     chatType="private", label="其他", addedAt="2026-01-01")
        (self.root / "aliases.json").write_text(json.dumps(
            dict(schema="wechat-direct.aliases.v1", aliases=[alias])), encoding="utf-8")
        with self.assertRaisesRegex(wechat_cli.ProductError, "context_cursor_target_mismatch"):
            next(pages)

    def test_timings_preserve_stdout_and_manifest(self):
        args = self.request("primary")
        outputs = []
        for args.timings in (False, True):
            output, debug = SimpleNamespace(buffer=io.BytesIO()), io.StringIO()
            with patch.object(wechat_cli.sys, "stdout", output), redirect_stderr(debug):
                self.assertEqual(wechat_cli.command_context(args), 0)
            outputs.append(output.buffer.getvalue())
            if not args.timings:
                self.assertFalse(debug.getvalue())
        self.assertEqual(*outputs)
        profile = json.loads(debug.getvalue())["contextTimings"]
        self.assertEqual(profile["counts"]["scratchFallbacks"], 4)
        self.assertEqual(profile["counts"]["shardsProbed"], 2)
        self.assertTrue(all(value >= 0 for value in profile["stagesMs"].values()))
        self.assertAlmostEqual(sum(profile["stagesMs"].values()), profile["elapsedMs"], delta=0.01)


if __name__ == "__main__":
    unittest.main()
