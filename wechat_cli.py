"""Thin per-call CLI for direct local WeChat reads.

The CLI has no daemon, queue, background sync, event model or user profile.
A caller can search local sessions, read a bounded window of one
chat and explicitly materialize its bound media or a preservation bundle.
"""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import ExitStack, redirect_stdout
from copy import deepcopy
import dataclasses
from functools import wraps
from types import SimpleNamespace
import base64
import binascii
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
import hashlib
import heapq
import hmac
import importlib.util
import io
import json
import mimetypes
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import unicodedata
from typing import Any, Iterator, Mapping
from zoneinfo import ZoneInfo

import wechat_paced as paced
import wechat_stickers as stickers
from wechat_focus import match_page, message_text as _search_text

from wechat_source import (
    DirectWeChatReader,
    MediaNotOpenableError,
    SessionMessageDatabaseMissingError,
    WeChatDirectError,
    count_read,
    load_direct_source_identity,
    moments_author_identity,
    read_stage,
    read_timings,
)
from wechat_storage import (
    StorageError,
    ScratchDirectory,
    archive_transaction,
    recover_archive,
    scratch_status,
)


LOCAL_TIMEZONE = ZoneInfo("Asia/Shanghai")
ACCOUNT_LABELS = ("primary", "secondary")
LOCAL_SETTINGS_PATH = Path(__file__).with_name(".wechatdirect.local.json")
LOCAL_SETTINGS_KEYS = frozenset({"config", "export_root", "aliases", "plaintextCacheRoot", "helper_config", "personal_data_access"})
DEFAULT_APP_DIRECTORY = "WeChatDirect"
MAX_SCAN_MESSAGES = 500
MAX_RETURN_MESSAGES = 80
MAX_OUTPUT_BYTES = 512 * 1024
DEFAULT_INCREMENT_OVERLAP_SECONDS = 86_400
DEFAULT_AI_CONTEXT_MESSAGES = 80
MAX_AI_CONTEXT_BYTES = 128 * 1024
MAX_AI_ITEM_CHARS = 32 * 1024
MAX_AI_MEDIA_OCCURRENCES_PER_MESSAGE = 32
VOICE_DECODER = Path(__file__).with_name("voice_decode.py")
SENDER_IDENTITY_VERSION = "message-shard-name2id-v1"


class ProductError(RuntimeError):
    """A bounded, user-actionable product failure."""

    def __init__(self, message: str, **details: Any):
        super().__init__(message)
        self.details = details


class _ArchiveNeedsTransaction(Exception):
    """A read-only probe found work that needs a staged archive."""


class ReceiptArgumentParser(argparse.ArgumentParser):
    def error(self, _message: str) -> None:
        raise ProductError("cli_arguments_invalid")


def _local_appdata_directory() -> Path:
    value = os.environ.get("LOCALAPPDATA")
    if not value:
        raise ProductError("wechat_localappdata_unavailable")
    return Path(value) / DEFAULT_APP_DIRECTORY


def _local_settings() -> dict[str, str]:
    """Read the optional local discovery settings without exposing their values."""

    if not LOCAL_SETTINGS_PATH.is_file():
        return {}
    try:
        value = json.loads(LOCAL_SETTINGS_PATH.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ProductError("wechat_local_settings_invalid") from exc
    if not isinstance(value, Mapping) or set(value) - LOCAL_SETTINGS_KEYS:
        raise ProductError("wechat_local_settings_invalid")
    result: dict[str, str] = {}
    for key, item in value.items():
        if not isinstance(item, str) or not item.strip() or (key == "personal_data_access" and not Path(item).is_absolute()):
            raise ProductError("wechat_local_settings_invalid")
        result[key] = item
    return result


def _resolve_config_path(explicit: object | None) -> Path:
    if explicit is not None:
        value = os.fspath(explicit)
        if not value:
            raise ProductError("wechat_config_path_invalid")
        return Path(value)
    value = os.environ.get("WECHAT_DIRECT_CONFIG")
    if value:
        return Path(value)
    configured = _local_settings().get("config")
    if configured:
        return Path(configured)
    return _local_appdata_directory() / "accounts.json"


def _default_export_root() -> Path:
    value = os.environ.get("WECHAT_DIRECT_EXPORT_ROOT")
    if value:
        return Path(value)
    configured = _local_settings().get("export_root")
    if configured:
        return Path(configured)
    return _local_appdata_directory() / "exports"


def _plaintext_cache_setting() -> str | None:
    """Local cache-root setting, read only when the environment leaves it open."""

    if os.environ.get("WECHAT_DIRECT_CACHE", "").strip() == "0" or os.environ.get(
        "WECHAT_DIRECT_CACHE_ROOT", ""
    ).strip():
        return None
    return _local_settings().get("plaintextCacheRoot")


def _canonical_bytes(value: object) -> bytes:
    text = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    # JSON Lines has one physical LF-delimited record.  Escape the two Unicode
    # line separators so readers that use ``splitlines()`` cannot split a body.
    return (
        text.replace("\u2028", "\\u2028").replace("\u2029", "\\u2029").encode("utf-8")
    )


def _sha256(value: bytes) -> str:
    return "sha256:" + hashlib.sha256(value).hexdigest()


@read_stage("accountContact")
def _read_config(path: Path) -> dict[str, dict[str, str]]:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ProductError("wechat_account_config_unavailable") from exc
    if (
        not isinstance(value, Mapping)
        or not value
        or not set(value).issubset(ACCOUNT_LABELS)
    ):
        raise ProductError("wechat_account_config_invalid")
    result: dict[str, dict[str, str]] = {}
    for label, item in value.items():
        if not isinstance(item, Mapping):
            raise ProductError("wechat_account_config_invalid")
        config_path = str(item.get("config_path") or "")
        local_state_path = str(item.get("local_state_path") or "")
        expected_source = str(item.get("expected_source_identity_sha256") or "")
        expected_moments = str(item.get("expected_moments_author_sha256") or "")
        commitments = (expected_source, expected_moments)
        if (
            not config_path
            or not local_state_path
            or any(
                len(commitment) != 71
                or not commitment.startswith("sha256:")
                or any(
                    character not in "0123456789abcdef" for character in commitment[7:]
                )
                for commitment in commitments
            )
        ):
            raise ProductError("wechat_account_config_invalid")
        result[label] = {
            "config_path": config_path,
            "local_state_path": local_state_path,
            "expected_source_identity_sha256": expected_source,
            "expected_moments_author_sha256": expected_moments,
        }
    return result


def _account_config(config: Mapping[str, dict[str, str]], label: str) -> dict[str, str]:
    try:
        return {**config[label], "label": label}
    except KeyError as exc:
        raise ProductError("wechat_account_not_configured") from exc


def command_identity_commitments(args: argparse.Namespace) -> int:
    """Print only commitments from one existing protected source carrier."""

    _root, _key, identity = load_direct_source_identity(
        args.config_path, args.local_state_path
    )
    moments_author = moments_author_identity(identity)
    sys.stdout.buffer.write(
        _canonical_bytes(
            {
                "status": "success",
                "expected_source_identity_sha256": _sha256(identity.encode("utf-8")),
                "expected_moments_author_sha256": _sha256(
                    moments_author.encode("utf-8")
                ),
            }
        )
    )
    return 0


def _reader(account: Mapping[str, str], cutoff_s: int) -> DirectWeChatReader:
    reader = DirectWeChatReader(
        config_path=account["config_path"],
        local_state_path=account["local_state_path"],
        snapshot_cutoff_s=cutoff_s,
        expected_self_username_sha256=account["expected_moments_author_sha256"],
        plaintext_cache_root=_plaintext_cache_setting(),
        emoticon_cache_key_provider=lambda: _helper_emoji_cache_key(account),
    )
    actual = "sha256:" + reader.account_identity_commitment
    expected = str(account["expected_source_identity_sha256"])
    if not hmac.compare_digest(actual, expected):
        reader.close()
        raise ProductError("wechat_account_identity_binding_mismatch")
    reader._helper_image_provider = lambda payload: _helper_cached_image(account, payload)
    return reader


def _verify_moments_self_identity(
    account: Mapping[str, str], reader: DirectWeChatReader
) -> None:
    actual = _sha256(reader.moments_self_native_id.encode("utf-8"))
    expected = str(account["expected_moments_author_sha256"])
    if not hmac.compare_digest(actual, expected):
        raise ProductError("wechat_moments_identity_binding_mismatch")


def _normalize_name(value: object) -> str:
    return " ".join(unicodedata.normalize("NFKC", str(value or "")).casefold().split())


def _loose_name(value: object) -> str:
    return "".join(
        character
        for character in _normalize_name(value)
        if not character.isspace() and unicodedata.category(character)[0] not in "PSZ"
    )


def _aliases_path(config_path: Path | None = None) -> Path:
    configured = _local_settings().get("aliases")
    if configured:
        return Path(configured)
    if config_path is None:
        config_path = _resolve_config_path(None)
    return config_path.with_name("aliases.json")


def _read_aliases(path: Path) -> list[dict[str, str]]:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        raise ProductError("aliases_file_invalid") from exc
    if (
        not isinstance(value, dict)
        or value.get("schema") != "wechat-direct.aliases.v1"
        or not isinstance(value.get("aliases"), list)
    ):
        raise ProductError("aliases_file_invalid")
    entries = value["aliases"]
    for entry in entries:
        if (
            not isinstance(entry, dict)
            or any(
                not isinstance(entry.get(key), str) or not entry[key].strip()
                for key in ("name", "account", "nativeId", "chatType", "label", "addedAt")
            )
            or entry["account"] not in ACCOUNT_LABELS
            or entry["chatType"] not in ("private", "group")
            or not _loose_name(entry["name"])
        ):
            raise ProductError("aliases_file_invalid")
    return entries


def _alias_matches(
    entries: list[dict[str, str]],
    contacts: list[tuple[str, dict[str, Any]]],
    labels: tuple[str, ...],
    query: str,
    chat_type: str | None = None,
) -> tuple[list[tuple[str, dict[str, Any]]], list[dict[str, str]]]:
    directory = {(label, str(item.get("nativeId"))): item for label, item in contacts}
    matches: dict[tuple[str, str], tuple[str, dict[str, Any]]] = {}
    stale = []
    loose_query = _loose_name(query)
    for entry in entries:
        if (
            entry["account"] not in labels
            or _loose_name(entry["name"]) != loose_query
            or (chat_type and entry["chatType"] != chat_type)
        ):
            continue
        key = (entry["account"], entry["nativeId"])
        contact = directory.get(key)
        if contact is None:
            stale.append({key: entry[key] for key in ("name", "account", "label")})
        else:
            item = dict(contact)
            item["resolution"] = {
                "matchKind": "alias", "query": query, "aliasName": entry["name"],
            }
            matches[key] = (entry["account"], item)
    return list(matches.values()), stale


def command_alias(args: argparse.Namespace) -> int:
    config_path = _resolve_config_path(getattr(args, "config", None))
    config = _read_config(config_path)
    path = _aliases_path(config_path)
    entries = _read_aliases(path)
    labels = tuple(config) if args.account == "auto" else (args.account,)
    for label in labels:
        _account_config(config, label)
    name = getattr(args, "name", None)
    if name is not None and not _loose_name(name):
        raise ProductError("alias_name_required")
    selected = [
        entry for entry in entries if entry["account"] in labels
        and (name is None or _loose_name(entry["name"]) == _loose_name(name))
    ]
    result: dict[str, Any] = {"status": "success"}
    if args.alias_action == "list":
        directory = {}
        for label in labels:
            with _reader(_account_config(config, label), int(time.time())) as reader:
                directory.update({
                    (label, str(item["nativeId"])): item for item in reader.list_contacts()
                })
        result["aliases"] = [
            {
                **entry,
                "current": directory.get((entry["account"], entry["nativeId"]), {}).get("displayName"),
                "stale": (entry["account"], entry["nativeId"]) not in directory,
            }
            for entry in selected
        ]
    else:
        if args.alias_action == "remove":
            removed = [
                entry for entry in selected
                if not args.native_id or entry["nativeId"] == args.native_id
            ]
            if not removed:
                raise ProductError("alias_not_found")
            entries = [entry for entry in entries if entry not in removed]
            result["removed"] = len(removed)
        else:
            label, reader, contact = _resolve_contact(
                config, account=args.account, query=args.contact,
                cutoff_s=int(time.time()), chat_type=args.chat_type,
                allow_partial=True, use_aliases=False, prefer_native_id=True,
            )
            reader.close()
            previous = next((
                entry for entry in selected
                if entry["account"] == label and entry["nativeId"] == contact["nativeId"]
            ), None)
            native_id = str(contact["nativeId"])
            record = {
                "name": previous["name"] if previous else name,
                "account": label,
                "nativeId": native_id,
                "chatType": "group" if native_id.casefold().endswith("@chatroom") else "private",
                "label": str(contact.get("displayName") or contact["nativeId"]),
                "addedAt": datetime.now(LOCAL_TIMEZONE).isoformat(),
            }
            entries = [
                entry for entry in entries if not (
                    _loose_name(entry["name"]) == _loose_name(name)
                    and entry["account"] == label and entry["nativeId"] == native_id
                )
            ]
            entries.append(record)
            result["alias"] = record
        entries.sort(key=lambda entry: (entry["name"], entry["account"], entry["nativeId"]))
        payload = {"schema": "wechat-direct.aliases.v1", "aliases": entries}
        encoded = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        _write_bytes_atomic(path, encoded)
    sys.stdout.buffer.write(_canonical_bytes(result))
    return 0


def _contact_match_fields(contact: Mapping[str, Any]) -> tuple[str, ...]:
    builtin_names = (
        ("文件传输助手", "file transfer assistant", "file_transfer_assistant")
        if str(contact.get("nativeId") or "").casefold() == "filehelper"
        else ()
    )
    return tuple(
        item
        for item in (
            _normalize_name(contact.get("remark")),
            _normalize_name(contact.get("nickname")),
            _normalize_name(contact.get("alias")),
            _normalize_name(contact.get("nativeId")),
            *builtin_names,
        )
        if item
    )


def _safe_contact(contact: Mapping[str, Any], account: str) -> dict[str, Any]:
    result = {
        "account": account,
        "nativeId": contact.get("nativeId"),
        "displayName": contact.get("displayName"),
        "remark": contact.get("remark"),
        "nickname": contact.get("nickname"),
        "alias": contact.get("alias"),
        "sessionType": contact.get("sessionType"),
        "lastTimestamp": contact.get("lastTimestamp"),
    }
    if contact.get("isSelf") is not None:
        result["isSelf"] = bool(contact.get("isSelf"))
    if contact.get("labelScope"):
        result["labelScope"] = contact.get("labelScope")
    for gap in ("labelGap", "sessionGap"):
        if contact.get(gap):
            result[gap] = contact[gap]
    if str(contact.get("nativeId") or "").casefold() == "filehelper":
        result["conversationKind"] = "file_transfer_assistant"
    resolution = contact.get("resolution")
    if resolution and (resolution.get("matchKind") != "exact" or resolution.get("staleAliases")):
        result["resolution"] = resolution
    return result


def _known_session_timestamp(value: object) -> int | None:
    try:
        timestamp = int(value)
    except TypeError, ValueError, OverflowError:
        return None
    return timestamp if timestamp > 0 else None


def _changes_account_result(
    reader: DirectWeChatReader,
    *,
    account: str,
    since_s: int,
    until_s: int,
    cutoff_s: int,
) -> dict[str, Any]:
    """Return every current session that can be a candidate since ``since_s``.

    This is deliberately session-table discovery rather than message-history
    reconciliation. A row whose current timestamp raced beyond ``until_s``
    remains a candidate: excluding it would hide a conversation that may also
    contain messages in the requested window.
    """

    session_items = reader.list_sessions()
    label_directory_gap: str | None = None
    try:
        labels = {
            str(item["nativeId"]): dict(item)
            for item in reader.list_contacts(include_unregistered=True)
            if item.get("nativeId")
        }
    except WeChatDirectError:
        labels = {}
        label_directory_gap = "contact_directory_unavailable"

    candidates: list[dict[str, Any]] = []
    excluded_before_since = 0
    for session in session_items:
        native_id = str(session.get("id") or session.get("username") or "")
        if not native_id:
            continue
        last_timestamp = _known_session_timestamp(session.get("lastTimestamp"))
        if last_timestamp is not None and last_timestamp < since_s:
            excluded_before_since += 1
            continue

        contact = labels.get(native_id)
        if contact is None:
            item: dict[str, Any] = {
                "account": account,
                "nativeId": native_id,
                "displayName": native_id,
                "remark": None,
                "nickname": None,
                "alias": None,
                "labelScope": "session_table_fallback",
                "labelGap": label_directory_gap or "contact_row_unavailable",
            }
        else:
            item = _safe_contact(contact, account)
            if label_directory_gap:
                item["labelGap"] = label_directory_gap

        item["sessionType"] = str(session.get("type") or "unknown")
        item["isHidden"] = bool(session.get("isHidden"))
        item["lastTimestamp"] = last_timestamp
        if last_timestamp is None:
            item["timestampState"] = "unknown"
            item["candidateReason"] = "unknown_last_timestamp_included"
            item["timestampGap"] = "last_timestamp_unavailable"
        elif last_timestamp > until_s:
            item["timestampState"] = "observed_after_until"
            item["candidateReason"] = "last_timestamp_at_or_after_since"
        else:
            item["timestampState"] = "within_requested_window"
            item["candidateReason"] = "last_timestamp_at_or_after_since"
        candidates.append(item)

    gaps: list[dict[str, str]] = []
    if label_directory_gap:
        gaps.append(
            {
                "kind": "contact_directory_unavailable",
                "scope": "current_session_labels",
            }
        )
    return {
        "status": "success",
        "account": account,
        "accountIdentityCommitment": "sha256:" + reader.account_identity_commitment,
        "sourceSnapshotCutoffS": cutoff_s,
        "complete": True,
        "completeScope": "current_session_table_candidate_discovery",
        "candidateDiscovery": {
            "status": "complete",
            "scope": "all_current_local_session_rows",
            "candidateSelection": "last_timestamp_at_or_after_since_or_unknown",
            "returnedAllCandidates": True,
            "pagination": "none",
            "includesHiddenSessions": True,
            "unknownLastTimestampIncluded": True,
            "sessionRowsScanned": len(session_items),
            "candidateSessionsReturned": len(candidates),
            "excludedBeforeSince": excluded_before_since,
        },
        "sessions": candidates,
        "gaps": gaps,
    }


def _changes_login_status(config, label: str) -> str:
    """Check the bound account without starting a helper service or a bridge."""
    try:
        import wechat_helper as helper
        with redirect_stdout(sys.stderr):
            session = _paced_session(helper, SimpleNamespace(account=label, helper_config=None), config)
            return "logged_in" if session.login_ready() else "login_required"
    except Exception:
        # Optional helper unavailable: local session metadata is still useful.
        return "unknown"


def command_changes(args: argparse.Namespace) -> int:
    """Discover complete current session candidates for a bounded time window."""

    cutoff_s = int(time.time())
    since_s = _parse_time(args.since, default=cutoff_s)
    until_s = _parse_time(args.until, default=cutoff_s)
    if since_s > until_s:
        raise ProductError("time_window_reversed")
    if until_s > cutoff_s:
        raise ProductError("changes_until_after_snapshot_cutoff")

    config = _read_config(_resolve_config_path(getattr(args, "config", None)))
    check_login = getattr(args, "check_login", False)
    if check_login:
        _check_personal_access()
    selected_accounts = tuple(config) if args.account == "both" else (args.account,)
    accounts: dict[str, dict[str, Any]] = {}
    for label in selected_accounts:
        reader = _reader(_account_config(config, label), cutoff_s)
        try:
            accounts[label] = _changes_account_result(
                reader,
                account=label,
                since_s=since_s,
                until_s=until_s,
                cutoff_s=cutoff_s,
            )
            if check_login:
                accounts[label]["loginStatus"] = _changes_login_status(config, label)
        finally:
            reader.close()

    sys.stdout.buffer.write(
        _canonical_bytes(
            {
                "format": "wechat-direct-session-changes.v1",
                "status": "success",
                "discovery": {
                    "requestedWindow": {"sinceS": since_s, "untilS": until_s},
                    "complete": True,
                    "completeScope": "current_session_table_candidate_discovery",
                    "historicalChangeDetection": {
                        "status": "not_provided",
                        "scope": "not_a_message_history_scan",
                        "limitations": [
                            "sessions_absent_from_current_session_table_are_not_discoverable",
                            "old_message_insertion_withdrawal_or_body_change_is_not_detected",
                            "current_labels_do_not_establish_label_history",
                        ],
                    },
                },
                "accounts": accounts,
            }
        )
    )
    return 0


def _search_excerpt(text, position):
    # Keep the original spelling and include a hit even in a very long message.
    start = max(0, min(position - 80, len(text) - 320))
    end = start + 320
    return ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")


def _search_hits(reader, label, args, since, until, terms, counts):
    """Scan one account with a single reader. Page keys never cross chat boundaries."""
    def matching(text):
        folded = unicodedata.normalize("NFKC", text).casefold()
        return folded, [words for words in terms if all(word in folded for word in words)]

    discovery = _changes_account_result(
        reader, account=label, since_s=since, until_s=until,
        cutoff_s=reader.snapshot_cutoff_s,
    )
    sessions = [
        chat for chat in discovery["sessions"]
        if chat["sessionType"] in ("group", "contact")
        and (not args.chat_type or (chat["sessionType"] == "group") == (args.chat_type == "group"))
    ]
    latest = max((chat["lastTimestamp"] or 0 for chat in sessions), default=0)
    counts.update(
        accountIdentityCommitment=discovery["accountIdentityCommitment"],
        latestSessionTime=_paced_moment(latest) if latest else None,
        candidateChats=len(sessions), searchedChats=0, noLocalHistory=0,
        scannedMessages=0, unreadableContent=0, withoutText=0, matches=0, matchingChats=0,
        labelGaps=len(discovery["gaps"]), failedChats=0, failures=[],
    )
    reader.prepare_text_search(chat["nativeId"] for chat in sessions)
    for chat in sessions:
        group = chat["sessionType"] == "group"
        native_id = chat["nativeId"]
        before = members = newest = None
        while True:
            try:
                page = reader._fetch_message_page(
                    native_id, since_s=since, end_s=until, limit=MAX_SCAN_MESSAGES,
                    allow_unindexed_time_fallback=True, before_key=before,
                    self_only=args.self_only, search_match=lambda text: matching(text)[1],
                )
            except SessionMessageDatabaseMissingError:
                counts["noLocalHistory"] += 1
                break
            except (WeChatDirectError, StorageError, OSError, sqlite3.Error) as exc:
                counts["failedChats"] += 1
                if len(counts["failures"]) < 8:
                    counts["failures"].append({"contact": native_id, "error": type(exc).__name__})
                break
            counts["scannedMessages"] += len(page["messages"])
            for message in reversed(page["messages"]):
                if message.get("contentGap"):
                    counts["unreadableContent"] += 1
                text = _search_text(message, group)
                if not text:
                    counts["withoutText"] += 1
                    continue
                if message.get("_miss"):
                    continue
                folded, matched = matching(text)
                if not matched:
                    continue
                counts["matches"] += 1
                if newest is not None:
                    # Newest first across pages. Older hits only change the chat count.
                    newest[1]["chatMatches"] += 1
                    continue
                if members is None:
                    counts["matchingChats"] += 1
                    members = {}
                    if group:
                        try:
                            members = {m["nativeId"]: m for m in reader.list_group_member_labels(native_id)}
                        except (WeChatDirectError, sqlite3.Error, OSError):
                            counts["labelGaps"] += 1
                sender = _sender_receipt(message, contacts=members, selected_contact=chat, account=label)
                position = min(folded.index(word) for words in matched for word in words)
                hit = {
                    "account": label, "chatType": "group" if group else "private",
                    "chat": chat["displayName"], "contact": native_id,
                    "time": _paced_moment(message["createTime"]),
                    "nativeId": _message_native_id(message),
                    "sender": sender["displayName"], "senderRole": sender["role"],
                    "senderId": sender["nativeId"], "type": message["type"],
                    "excerpt": _search_excerpt(text, position),
                    "matched": [" ".join(words) for words in matched],
                }
                for field in ("quote", "contentSource", "shardLocalIdentity"):
                    if field in message:
                        hit[field] = message[field]
                key = (tuple(message["_pageKey"]), label, native_id)
                if args.by_chat:
                    hit["chatMatches"] = 1
                    newest = (key, hit)
                else:
                    yield key, hit
            if not page["sync"]["hasMore"]:
                counts["searchedChats"] += 1
                break
            before = page["sync"]["nextBeforeKey"]
        if newest is not None:
            yield newest


def command_search(args: argparse.Namespace) -> int:
    from threading import Lock

    terms = [tuple(_normalize_name(value).split()) for value in args.keyword]
    if not all(terms):
        raise ProductError("search_keyword_empty")
    if not 1 <= args.limit <= MAX_RETURN_MESSAGES or args.offset < 0:
        raise ProductError("search_page_invalid")
    cutoff = int(time.time())
    end = args.until
    if end and re.fullmatch(r"\d{4}-\d{2}-\d{2}", end.strip()):
        end = end.strip() + "T23:59:59"
    requested_end = _parse_time(end, default=cutoff)
    if args.offset and (not end or requested_end > cutoff):
        raise ProductError("search_fixed_until_required", nextAction="reuse_first_page_since_and_until")
    until = min(cutoff, requested_end)
    since = _parse_time(args.since, default=until - 7 * 86400)
    if since > until:
        raise ProductError("time_window_reversed")
    _check_personal_access()
    config = _read_config(_resolve_config_path(args.config))
    labels = tuple(config) if args.account == "both" else (args.account,)
    accounts = {label: {} for label in labels}
    login_lock = Lock()

    def account_hits(label):
        counts = accounts[label]
        try:
            with _reader(_account_config(config, label), cutoff) as reader:
                # The login probe redirects process-wide stdout. Never overlap probes.
                with login_lock:
                    counts["loginStatus"] = _changes_login_status(config, label)
                yield from _search_hits(reader, label, args, since, until, terms, counts)
            incomplete = (counts["failedChats"] or counts["unreadableContent"]
                          or (counts["candidateChats"] and not counts["searchedChats"]))
            counts["status"] = "partial" if incomplete else "success"
        except (ProductError, WeChatDirectError, StorageError, OSError, sqlite3.Error) as exc:
            counts.update(status="failed", error=str(exc) if isinstance(exc, ProductError) else type(exc).__name__)

    size = args.offset + args.limit

    def prefix(label):
        return heapq.nlargest(size, account_hits(label), key=lambda pair: pair[0])

    if len(labels) == 1:
        results = prefix(labels[0])
    else:
        from concurrent.futures import ThreadPoolExecutor
        from itertools import islice

        # Readers and their SQLite connections stay in their own threads.
        # A global top N can only contain hits in each account's top N.
        # Two slots bound to the same source share a cache lock. Read them in turn.
        sources = {config[label]["expected_source_identity_sha256"] for label in labels}
        with ThreadPoolExecutor(max_workers=len(sources)) as pool:
            pages = list(pool.map(prefix, labels))
        merged = heapq.merge(*pages, key=lambda pair: pair[0], reverse=True)
        results = list(islice(merged, min(size, sys.maxsize)))
    total = sum(item.get("matches", 0) for item in accounts.values())
    chats = sum(item.get("matchingChats", 0) for item in accounts.values())
    available = chats if args.by_chat else total
    statuses = {item["status"] for item in accounts.values()}
    status = "success" if statuses == {"success"} else "failed" if statuses == {"failed"} else "partial"
    result = {
        "format": "wechat-direct-search.v1", "status": status,
        "scope": "current_local_sessions_readable_text",
        "since": _paced_moment(since), "until": _paced_moment(until),
        "selfOnly": args.self_only, "accounts": accounts, "totalMatches": total,
        "byChat": args.by_chat, "matchingChats": chats,
        "offset": args.offset, "nextOffset": len(results) if len(results) < available else None,
        "hits": [hit for _, hit in results[args.offset:]],
    }
    sys.stdout.buffer.write(_canonical_bytes(result))
    return 2 if status == "failed" else 0


def _sender_role_counts(messages: list[Mapping[str, Any]]) -> dict[str, int]:
    counts = {"self": 0, "other": 0, "system": 0, "unknown": 0}
    for message in messages:
        role = str(message.get("senderRole") or "unknown")
        counts[role if role in counts else "unknown"] += 1
    return counts


@read_stage("accountContact")
def _contact_directory(
    reader: DirectWeChatReader, session_native_id: str, *, known_contacts=None
) -> list[dict[str, Any]]:
    directory = {
        str(item["nativeId"]): dict(item)
        for item in (reader.list_contacts() if known_contacts is None else known_contacts)
        if item.get("nativeId")
    }
    if session_native_id.casefold().endswith("@chatroom"):
        for item in reader.list_group_member_labels(session_native_id):
            if item.get("nativeId"):
                directory[str(item["nativeId"])] = dict(item)
    return list(directory.values())


@dataclasses.dataclass
class _ContextPages:
    """One fixed query only. Do not hold readers or cache locks between pages."""
    target_key: tuple | None = None
    target: dict | None = None
    known_contacts: list[dict] | None = None
    directory: dict | None = None
    catalog: dict = dataclasses.field(default_factory=dict)


@read_stage("accountContact")
def _resolve_contact(
    config: Mapping[str, Mapping[str, str]],
    *,
    account: str,
    query: str,
    cutoff_s: int,
    chat_type: str | None = None,
    allow_partial: bool = False,
    aliases_path: Path | None = None,
    use_aliases: bool = True,
    prefer_native_id: bool = False,
    pages: _ContextPages | None = None,
) -> tuple[str, DirectWeChatReader, dict[str, Any]]:
    normalized = _normalize_name(query)
    if not normalized:
        raise ProductError("contact_name_required")
    labels = tuple(config) if account == "auto" else (account,)
    readers: dict[str, DirectWeChatReader] = {}
    contacts: list[tuple[str, dict[str, Any]]] = []
    all_contacts: list[tuple[str, dict[str, Any]]] = []
    entries = _read_aliases(aliases_path or _aliases_path()) if use_aliases else []
    loose_query = _loose_name(query)

    def names(contact: Mapping[str, Any]) -> tuple[str, ...]:
        return tuple(
            value for key in ("remark", "nickname", "alias")
            if (value := _loose_name(contact.get(key)))
        )

    def candidate(label: str, item: Mapping[str, Any]) -> dict[str, Any]:
        result = _safe_contact(item, label)
        resolution = result.pop("resolution", None) or item["resolution"]
        result["matchKind"] = resolution["matchKind"]
        if resolution["matchKind"] == "group_member":
            result["matchedMembers"] = resolution["matchedMembers"]
            result["memberCount"] = item["_memberCount"]
        return result

    try:
        for label in labels:
            reader = _reader(_account_config(config, label), cutoff_s)
            readers[label] = reader
            # Auto must still evaluate every account. Each continuation is
            # pinned to one slot and rechecks its native identity in _reader.
            if pages is not None and len(labels) == 1:
                key = (label, config[label], query, chat_type, entries,
                       reader.contact_directory_version())
                if pages.target_key == key and pages.target is not None:
                    count_read("targetReuses")
                    return label, readers.pop(label), deepcopy(pages.target)
                pages.target_key = key
            for contact in reader.list_contacts():
                all_contacts.append((label, dict(contact)))
                native_id = str(contact.get("nativeId") or "").casefold()
                group = native_id.endswith("@chatroom")
                if chat_type == "group" and not group:
                    continue
                if chat_type == "private" and (group or native_id.startswith("gh_")):
                    continue
                contacts.append((label, dict(contact)))
        matches, stale = _alias_matches(entries, all_contacts, labels, query, chat_type)
        if len(matches) > 1 and chat_type is None:
            private = [match for match in matches if not str(match[1]["nativeId"]).casefold().endswith("@chatroom")]
            if len(private) == 1:
                matches = private
        details = {"staleAliases": stale} if stale else {}
        for kind in (() if matches else ("exact", "loose", "partial_name", "group_member")):
            if kind in ("partial_name", "group_member") and (
                not allow_partial or len(loose_query) < 2
            ):
                continue
            if kind == "group_member" and chat_type == "private":
                continue
            group_accounts = {
                label for label, item in contacts
                if str(item.get("nativeId") or "").casefold().endswith("@chatroom")
            } if kind == "group_member" else set()
            members_by_account = {
                label: readers[label].list_group_member_contact_labels()
                for label in labels if label in group_accounts
            }
            layer_contacts = contacts
            if kind == "exact" and prefer_native_id:
                layer_contacts = [(label, item) for label, item in contacts
                                  if normalized == _normalize_name(item.get("nativeId"))] or contacts
            for label, contact in layer_contacts:
                matched_members: list[str] = []
                if kind == "exact":
                    matched = normalized in _contact_match_fields(contact)
                elif kind == "loose":
                    matched = bool(loose_query) and loose_query in names(contact)
                elif kind == "partial_name":
                    matched = any(loose_query in name for name in names(contact))
                else:
                    if not str(contact.get("nativeId") or "").casefold().endswith("@chatroom"):
                        continue
                    members = members_by_account[label].get(str(contact["nativeId"]), [])
                    for member in members:
                        if any(loose_query in name for name in names(member)):
                            display_name = next(
                                (str(member[key]) for key in ("displayName", "remark", "nickname", "alias", "nativeId")
                                 if member.get(key)), ""
                            )
                            if display_name not in matched_members:
                                matched_members.append(display_name)
                    matched = bool(matched_members)
                if matched:
                    item = dict(contact)
                    item["resolution"] = {"matchKind": kind, "query": query}
                    if kind == "group_member":
                        item["resolution"]["matchedMembers"] = matched_members
                        item["_memberCount"] = len(members)
                    matches.append((label, item))
            if matches:
                break
        if len(matches) != 1:
            if not matches:
                suggestions = []
                for label, item in contacts:
                    similarity = max(
                        (SequenceMatcher(None, loose_query, name).ratio() for name in names(item)),
                        default=0.0,
                    ) if loose_query else 0.0
                    if similarity >= 0.5:
                        suggestions.append({**_safe_contact(item, label), "similarity": round(similarity, 4)})
                suggestions.sort(key=lambda item: (item["similarity"], _known_session_timestamp(item.get("lastTimestamp")) or 0), reverse=True)
                raise ProductError("contact_not_found", suggestions=suggestions[:5], **details)
            matches.sort(key=lambda match: _known_session_timestamp(match[1].get("lastTimestamp")) or 0, reverse=True)
            candidates = [candidate(label, item) for label, item in matches[:20]]
            raise ProductError(
                "contact_ambiguous:" + json.dumps(candidates, ensure_ascii=False, separators=(",", ":")),
                **({"candidateTotal": len(matches)} if len(matches) > 20 else {}),
                **details,
            )
        selected_label, selected_contact = matches[0]
        selected_contact["resolution"].update(details)
        if pages is not None:
            pages.directory = None
            pages.catalog.clear()
            pages.known_contacts = [item for slot, item in all_contacts if slot == selected_label]
            pages.target = deepcopy(selected_contact) if len(labels) == 1 else None
        selected_reader = readers.pop(selected_label)
        return selected_label, selected_reader, selected_contact
    finally:
        for reader in readers.values():
            reader.close()


def _resolve_moments_subject(
    config: Mapping[str, Mapping[str, str]],
    *,
    account: str,
    query: str | None,
    self_requested: bool,
    cutoff_s: int,
    aliases_path: Path | None = None,
) -> tuple[str, DirectWeChatReader, dict[str, Any] | None]:
    """Resolve one exact Moments author inside one explicit account.

    Chat sessions are not a complete Moments author directory: the account
    itself is not its own chat session, and a cached publisher may have no
    current session.  This resolver therefore combines the source-proven self
    identity, the full local contact directory, and one bounded pass over the
    current local Moments cache.  It never persists a people index.
    """

    if account not in ACCOUNT_LABELS:
        raise ProductError("moments_explicit_account_required")
    if self_requested and query:
        raise ProductError("moments_subject_selector_conflict")
    selected = _account_config(config, account)
    reader = _reader(selected, cutoff_s)
    try:
        if self_requested:
            _verify_moments_self_identity(selected, reader)
            return (
                account,
                reader,
                {
                    "nativeId": reader.moments_self_native_id,
                    "sessionType": "self",
                    "displayName": "我",
                    "remark": None,
                    "nickname": None,
                    "alias": None,
                    "lastTimestamp": None,
                    "isSelf": True,
                    "labelScope": "source_account_moments_identity",
                },
            )
        normalized = _normalize_name(query)
        if not normalized:
            return account, reader, None

        aliases, stale = _alias_matches(
            _read_aliases(aliases_path or _aliases_path()),
            [(account, dict(item)) for item in reader.list_contacts()],
            (account,), str(query), "private",
        )
        details = {"staleAliases": stale} if stale else {}
        if len(aliases) == 1:
            aliases[0][1]["resolution"].update(details)
            return account, reader, aliases[0][1]
        if aliases:
            raise ProductError("contact_ambiguous:" + json.dumps([
                {**_safe_contact(item, account), "matchKind": "alias"} for _, item in aliases
            ], ensure_ascii=False, separators=(",", ":")), **details)

        candidates: dict[str, dict[str, Any]] = {}
        match_fields: dict[str, set[str]] = {}
        for item in reader.list_contacts(include_unregistered=True):
            native_id = str(item.get("nativeId") or "")
            folded_native_id = native_id.casefold()
            if (
                not native_id
                or folded_native_id.endswith("@chatroom")
                or folded_native_id.startswith("gh_")
            ):
                continue
            candidates[native_id] = dict(item)
            match_fields.setdefault(native_id, set()).update(
                _contact_match_fields(item)
            )

        current = reader.list_moments(
            since_s=0,
            end_s=cutoff_s,
            username=None,
            limit=None,
        )
        for moment in current.get("moments") or []:
            native_id = str(moment.get("username") or "")
            if not native_id:
                continue
            nickname = str(moment.get("nickname") or "").strip() or None
            item = candidates.setdefault(
                native_id,
                {
                    "nativeId": native_id,
                    "sessionType": "moments_publisher",
                    "displayName": nickname or native_id,
                    "remark": None,
                    "nickname": nickname,
                    "alias": None,
                    "lastTimestamp": None,
                    "labelScope": "current_local_moments_cache",
                },
            )
            fields = match_fields.setdefault(native_id, set())
            fields.add(_normalize_name(native_id))
            if nickname:
                fields.add(_normalize_name(nickname))
                if item.get("displayName") == native_id:
                    item["displayName"] = nickname
                    item["nickname"] = nickname

        matches = [
            candidates[native_id]
            for native_id, fields in match_fields.items()
            if normalized in fields
        ]
        if len(matches) != 1:
            raise ProductError(
                "contact_not_found"
                if not matches
                else "contact_ambiguous:"
                + json.dumps(
                    [_safe_contact(item, account) for item in matches],
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
                **details,
            )
        if stale:
            matches[0]["resolution"] = {"matchKind": "exact", "query": query, **details}
        return account, reader, matches[0]
    except Exception:
        reader.close()
        raise


def _parse_time(value: str | None, *, default: int) -> int:
    if not value:
        return default
    normalized = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ProductError("time_value_invalid") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=LOCAL_TIMEZONE)
    return int(parsed.timestamp())


def _message_native_id(message: Mapping[str, Any]) -> dict[str, str] | None:
    server_id = message.get("serverId")
    if server_id not in (None, 0, "0"):
        return {"kind": "server", "value": str(server_id)}
    local_id = message.get("localId")
    if local_id not in (None, ""):
        return {"kind": "local", "value": str(local_id)}
    return None


def _sender_receipt(
    message: Mapping[str, Any],
    *,
    contacts: Mapping[str, Mapping[str, Any]] | None = None,
    selected_contact: Mapping[str, Any] | None = None,
    account: str | None = None,
) -> dict[str, Any]:
    role = str(message.get("senderRole") or "unknown")
    username = str(message.get("senderUsername") or "") or None
    contact: Mapping[str, Any] | None = None
    if username and contacts:
        contact = contacts.get(username)
    selected_native_id = str(
        selected_contact.get("nativeId") if selected_contact else ""
    ).casefold()
    selected_is_group = selected_native_id.endswith(
        "@chatroom"
    ) or selected_native_id.startswith("gh_")
    if contact is None and role == "other" and not selected_is_group:
        contact = selected_contact
    if role == "self":
        display_name = "我"
    elif role == "system":
        display_name = "系统"
    elif contact is not None:
        display_name = str(contact.get("displayName") or username or "对方")
    else:
        display_name = (
            "群成员（昵称未取到）"
            if role == "other" and selected_is_group
            else username or "身份未确定"
        )
    return {
        "account": account,
        "role": role,
        "nativeId": username,
        "displayName": display_name,
        "remark": contact.get("remark") if contact else None,
        "nickname": contact.get("nickname") if contact else None,
        "alias": contact.get("alias") if contact else None,
        "labelScope": (
            contact.get("labelScope") or "current_contact_directory"
            if contact
            else None
        ),
        "labelGap": (
            contact.get("labelGap")
            if contact
            else "group_member_label_unavailable"
            if role == "other" and selected_is_group
            else None
        ),
    }


def _message_receipt(
    message: Mapping[str, Any],
    *,
    contacts: Mapping[str, Mapping[str, Any]] | None = None,
    selected_contact: Mapping[str, Any] | None = None,
    account: str | None = None,
) -> dict[str, Any]:
    result = dict(message)
    result.pop("_pageKey", None)
    if result.get("serverId") is not None:
        result["serverId"] = str(result["serverId"])
    result["senderIdentityVersion"] = SENDER_IDENTITY_VERSION
    message_body = dict(result)
    message_body.pop("atUsers", None)  # optional display metadata must not change a message's digest
    result["nativeId"] = _message_native_id(message)
    result["messageSha256"] = _sha256(_canonical_bytes(message_body))
    result["sender"] = _sender_receipt(
        message,
        contacts=contacts,
        selected_contact=selected_contact,
        account=account,
    )
    return result


@read_stage("readFilter")
def _select_window(
    messages: list[dict[str, Any]],
    *,
    contains: str | None,
    around_s: int | None,
    return_limit: int,
) -> tuple[list[dict[str, Any]], int | None]:
    if not messages:
        return [], None
    anchor: int | None = None
    if contains:
        wanted = contains.casefold()
        matches = []
        for index, message in enumerate(messages):
            if wanted in str(message.get("content") or "").casefold():
                matches.append(index)
        if matches:
            anchor = (
                min(
                    matches,
                    key=lambda index: abs(
                        int(messages[index].get("createTime") or 0) - around_s
                    ),
                )
                if around_s is not None
                else matches[-1]
            )
        if anchor is None:
            raise ProductError("message_text_anchor_not_found")
    elif around_s is not None:
        timed = [
            (abs(int(item.get("createTime") or 0) - around_s), index)
            for index, item in enumerate(messages)
            if item.get("createTime") is not None
        ]
        if not timed:
            raise ProductError("message_time_anchor_not_found")
        anchor = min(timed)[1]
    else:
        selected = messages[-return_limit:]
        return selected, len(selected) - 1

    before = min(return_limit - 1, return_limit * 3 // 5)
    start = max(0, anchor - before)
    end = min(len(messages), start + return_limit)
    start = max(0, end - return_limit)
    return messages[start:end], anchor - start


@read_stage("readFilter")
def _attach_quote_targets(
    reader: DirectWeChatReader,
    *,
    session_native_id: str,
    selected: list[dict[str, Any]],
    scanned: list[dict[str, Any]],
    contacts: Mapping[str, Mapping[str, Any]] | None = None,
    selected_contact: Mapping[str, Any] | None = None,
    account: str | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    by_server = {
        str(item["serverId"]): item
        for item in scanned
        if item.get("serverId") not in (None, 0, "0")
    }
    targets: dict[str, dict[str, Any]] = {}
    target_gaps: dict[str, dict[str, str]] = {}
    gaps: list[dict[str, Any]] = []
    for message in selected:
        identity = _message_native_id(message)
        if message.get("quoteGap"):
            gaps.append(
                {
                    "kind": str(message["quoteGap"]),
                    "message": identity,
                }
            )
            continue
        quote = message.get("quote")
        if not isinstance(quote, Mapping) or not quote.get("platformMessageId"):
            continue
        target_id = str(quote["platformMessageId"])
        if target_id in targets:
            continue
        target = by_server.get(target_id)
        if target is None and target_id not in target_gaps:
            try:
                target = reader.fetch_message_by_server_id(
                    session_native_id,
                    target_id,
                    exact_media_lookup=True,
                )
            except WeChatDirectError as exc:
                target_gaps[target_id] = {
                    "kind": "quote_target_unavailable",
                    "reason": type(exc).__name__,
                }
            else:
                if target is None:
                    target_gaps[target_id] = {
                        "kind": "quote_target_missing",
                        "targetServerId": target_id,
                    }
        if target is None:
            gaps.append({**target_gaps[target_id], "message": identity})
            continue
        targets[target_id] = _message_receipt(
            target,
            contacts=contacts,
            selected_contact=selected_contact,
            account=account,
        )
    return list(targets.values()), gaps


def _read_context_cursor(value: str | None) -> dict[str, Any] | None:
    if not value:
        return None
    try:
        if len(value) > 4096:
            raise ValueError
        decoded = json.loads(base64.b64decode(value, altchars=b"-_", validate=True))
        expected_fields = {
            "v",
            "account",
            "identity",
            "contact",
            "since",
            "until",
            "contains",
            "around",
            "before",
        }
        if isinstance(decoded, dict) and decoded.get("v") == 2:
            expected_fields.add("selfOnly")
        if isinstance(decoded, dict) and decoded.get("chatType") in ("group", "private"):
            expected_fields.add("chatType")
        if isinstance(decoded, dict) and _is_sha256(decoded.get("watchKey")):
            expected_fields.add("watchKey")
        if (
            not isinstance(decoded, dict)
            or set(decoded) != expected_fields
            or decoded["v"] not in (1, 2)
            or (decoded["v"] == 2 and type(decoded.get("selfOnly")) is not bool)
            or decoded["account"] not in ACCOUNT_LABELS
            or any(not isinstance(decoded[key], str) for key in ("identity", "contact"))
            or any(type(decoded[key]) is not int for key in ("since", "until"))
            or decoded["since"] > decoded["until"]
            or (
                decoded["contains"] is not None
                and not isinstance(decoded["contains"], str)
            )
            or (decoded["around"] is not None and type(decoded["around"]) is not int)
            or not isinstance(decoded["before"], list)
        ):
            raise ValueError
        return decoded
    except (ValueError, TypeError, UnicodeError, binascii.Error) as exc:
        raise ProductError("context_cursor_invalid") from exc


@read_stage("readFilter")
def _keyword_matches(scanned, contains):
    if not contains:
        return []
    wanted = contains.casefold()
    return [item for item in scanned if wanted in str(item.get("content") or "").casefold()]


def _watch_query(args):
    names = [_normalize_name(s) for s in vars(args).get("watch_name") or []]
    topics = [_normalize_name(s) for s in vars(args).get("watch_topic") or []]
    me = bool(vars(args).get("watch_me"))
    if not (me or names or topics):
        return None
    if args.account not in ACCOUNT_LABELS:
        raise ProductError("watch_explicit_account_required")
    if any(getattr(args, key, None) for key in ("include_self", "self_only", "contains", "around")):
        raise ProductError("watch_selector_conflict")
    if "" in names or "" in topics:
        raise ProductError("watch_term_empty")
    return {"me": me, "names": names, "topics": topics}


def _context_result_raw(
    args: argparse.Namespace, *, part_cursor: Mapping[str, Any] | None = None,
    max_return: int = MAX_RETURN_MESSAGES,
) -> dict[str, Any]:
    if not 1 <= int(args.scan_limit) <= MAX_SCAN_MESSAGES:
        raise ProductError("scan_limit_invalid")
    if not 1 <= int(args.return_limit) <= max_return:
        raise ProductError("return_limit_invalid")
    if int(args.lookback_days) < 0:
        raise ProductError("lookback_days_invalid")
    cutoff_s = int(time.time())
    cursor = _read_context_cursor(getattr(args, "cursor", None))
    watch = _watch_query(args)
    watch_key = _sha256(_canonical_bytes(watch)) if watch else None
    if cursor and cursor.get("watchKey") != watch_key:
        raise ProductError("context_cursor_query_mismatch")
    reading = not getattr(args, "_materializing", False)
    until = args.until
    if reading and until and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", until.strip()):
        until = until.strip() + "T23:59:59"
    around_s = _parse_time(args.around, default=cutoff_s) if args.around else None
    contains = args.contains
    self_only = bool(getattr(args, "self_only", None))
    chat_type = getattr(args, "chat_type", None)
    if cursor is not None:
        if "chatType" in cursor:
            if chat_type is not None and chat_type != cursor["chatType"]:
                raise ProductError("context_cursor_query_mismatch")
            chat_type = cursor["chatType"]
        cursor_self_only = cursor.get("selfOnly", False)
        if (
            getattr(args, "self_only", None) is not None
            and self_only != cursor_self_only
        ):
            raise ProductError("context_cursor_query_mismatch")
        self_only = cursor_self_only
        for supplied, expected in (
            (contains, cursor["contains"]),
            (around_s, cursor["around"]),
        ):
            if supplied is not None and supplied != expected:
                raise ProductError("context_cursor_query_mismatch")
        contains, around_s = cursor["contains"], cursor["around"]
        since_s, end_s = cursor["since"], cursor["until"]
        if (
            (args.since and _parse_time(args.since, default=since_s) != since_s)
            or (until and _parse_time(until, default=end_s) != end_s)
            or args.account not in ("auto", cursor["account"])
        ):
            raise ProductError("context_cursor_query_mismatch")
    else:
        span = int(args.lookback_days) * 86_400
        end_default = (
            min(cutoff_s, around_s + span) if around_s is not None else cutoff_s
        )
        end_s = _parse_time(until, default=end_default)
        since_default = (around_s if around_s is not None else end_s) - span
        since_s = _parse_time(args.since, default=since_default)
    if since_s > end_s:
        raise ProductError("time_window_reversed")
    if around_s is not None and not since_s <= around_s <= end_s:
        raise ProductError("context_anchor_outside_requested_window")
    pages = getattr(args, "_context_pages", None)
    config = _read_config(_resolve_config_path(getattr(args, "config", None)))
    label, reader, contact = _resolve_contact(
        config,
        account=cursor["account"] if cursor is not None else args.account,
        query=args.contact,
        cutoff_s=cutoff_s,
        chat_type=chat_type,
        allow_partial=True,
        aliases_path=_aliases_path(_resolve_config_path(getattr(args, "config", None))),
        use_aliases=not getattr(args, "_watch_target", None),
        prefer_native_id=bool(getattr(args, "_watch_target", None)),
        pages=pages,
    )
    try:
        identity = "sha256:" + reader.account_identity_commitment
        if watch:
            if getattr(args, "_watch_target", None) and args._watch_target != contact["nativeId"]:
                raise ProductError("watch_target_mismatch")
            reader.include_mentions = True
        contact_binding = _sha256(str(contact["nativeId"]).encode("utf-8"))
        if cursor is not None and (
            cursor["identity"] != identity or cursor["contact"] != contact_binding
        ):
            raise ProductError("context_cursor_target_mismatch")
        if part_cursor is not None and (
            part_cursor["identity"] != identity
            or (part_cursor["v"] == 2 and part_cursor["contact"] != contact_binding)
        ):
            raise ProductError("message_part_source_changed")
        fetch_options: dict[str, Any] = {}
        if cursor is not None:
            fetch_options["before_key"] = cursor["before"]
        if around_s is not None:
            fetch_options["around_s"] = around_s
        if self_only:
            fetch_options["self_only"] = True
        return_limit = int(args.return_limit)
        fetch_limit = int(args.scan_limit)
        if around_s is not None and not (reading and contains):
            fetch_limit = min(fetch_limit, return_limit)
        if pages is not None:
            reader._context_catalog = pages.catalog
        fetched = reader.fetch_messages(
            str(contact["nativeId"]),
            since_s=since_s,
            end_s=end_s,
            limit=fetch_limit,
            exact_media_lookup=True,
            allow_unindexed_time_fallback=True,
            **fetch_options,
        )
        scanned = list(fetched.get("messages") or [])
        contacts = pages.directory if pages is not None else None
        if contacts is None:
            directory = _contact_directory(
                reader, str(contact["nativeId"]),
                known_contacts=pages.known_contacts if pages is not None else None,
            )
            contacts = {str(item["nativeId"]): item for item in directory}
            if pages is not None:
                pages.directory = contacts
                pages.known_contacts = None
        sync = fetched.get("sync") or {}
        scan_has_more = bool(sync.get("hasMore"))
        matches = _keyword_matches(scanned, contains)
        match_count = len(matches) if contains else None
        content_gaps = sum(bool(item.get("contentGap")) for item in scanned)
        if watch:
            hits, watch_gaps = match_page(reader, contact["nativeId"], scanned, contacts, watch, _normalize_name)
            chosen = hits[-return_limit:]
            selected, anchor_index = [item for item, _ in chosen], None
        elif contains and not match_count:
            selected, anchor_index = [], None
        else:
            window = scanned
            if matches and around_s is not None and len(scanned) > return_limit:
                # A chronological slice can jump over hits on the other side of
                # the anchor. Keep a complete distance-ordered page, then display it in time order.
                nearest = max(item["_pageKey"] for item in matches)
                rank = sum(item["_pageKey"] > nearest for item in scanned)
                start = rank - rank % return_limit
                ranked = sorted(scanned, key=lambda item: item["_pageKey"], reverse=True)
                window = sorted(ranked[start:start + return_limit], key=lambda item: item["_pageKey"][1:])
            selected, anchor_index = _select_window(
                window,
                contains=contains,
                around_s=around_s,
                return_limit=return_limit,
            )
        scanned_keys = [
            tuple(item["_pageKey"]) for item in scanned if item.get("_pageKey")
        ]
        selected_keys = [
            tuple(item["_pageKey"]) for item in selected if item.get("_pageKey")
        ]
        next_key = min(selected_keys) if selected_keys else sync.get("nextBeforeKey")
        omitted_older = bool(
            selected_keys and scanned_keys and min(selected_keys) > min(scanned_keys)
        )
        if watch:
            omitted_older = len(hits) > len(selected)
            if not omitted_older:
                next_key = sync.get("nextBeforeKey")
        if reading and around_s is not None and matches and selected_keys:
            omitted_older = any(tuple(item["_pageKey"]) < next_key for item in matches)
            if not omitted_older:
                next_key = sync.get("nextBeforeKey")
        has_more = scan_has_more or omitted_older
        next_cursor = None
        if has_more and next_key is not None:
            next_cursor = base64.urlsafe_b64encode(
                _canonical_bytes(
                    {
                        "v": 2 if self_only else 1,
                        "account": label,
                        "identity": identity,
                        "contact": contact_binding,
                        "since": since_s,
                        "until": end_s,
                        "contains": contains,
                        "around": around_s,
                        "before": list(next_key),
                        **({"watchKey": watch_key} if watch else {}),
                        **({"chatType": chat_type} if chat_type else {}),
                        **({"selfOnly": True} if self_only else {}),
                    }
                )
            ).decode("ascii")
        quote_targets, gaps = _attach_quote_targets(
            reader,
            session_native_id=str(contact["nativeId"]),
            selected=selected,
            scanned=scanned,
            contacts=contacts,
            selected_contact=contact,
            account=label,
        )
        messages = [
            _message_receipt(
                item,
                contacts=contacts,
                selected_contact=contact,
                account=label,
            )
            for item in selected
        ]
        scanned_role_counts = _sender_role_counts(scanned)
        returned_role_counts = _sender_role_counts(selected)
        latest_known_session_time: int | None = None
        try:
            candidate_time = int(contact.get("lastTimestamp") or 0)
            latest_known_session_time = candidate_time or None
        except TypeError, ValueError, OverflowError:
            pass
        history_hint = None
        if not scanned and latest_known_session_time is not None:
            history_hint = {
                "latestKnownMessageTimeS": latest_known_session_time,
                "status": (
                    "older_local_messages_exist"
                    if latest_known_session_time < since_s
                    else "newer_local_messages_exist"
                    if latest_known_session_time > end_s
                    else "selected_window_has_no_readable_messages"
                ),
            }
        actual_cutoff = max(
            (int(item.get("createTime") or 0) for item in scanned),
            default=None,
        )
        media_counts: dict[str, int] = {}
        for message in selected:
            for media in message.get("media_manifest") or []:
                key = str(media.get("kind") or "unknown")
                media_counts[key] = media_counts.get(key, 0) + 1
                if not media.get("openable"):
                    gaps.append(
                        {
                            "kind": "media_not_opened"
                            if media.get("materializable")
                            else "media_not_openable",
                            "message": _message_native_id(message),
                            "mediaKind": key,
                            "reason": media.get("resolution_gap")
                            or media.get("open_status")
                            or "not_openable",
                        }
                    )
        result: dict[str, Any] = {
            "status": "partial"
            if contains and not match_count and (scan_has_more or content_gaps)
            else "success",
            "account": label,
            "accountIdentityCommitment": "sha256:" + reader.account_identity_commitment,
            "contact": _safe_contact(contact, label),
            "sourceSnapshotCutoffS": cutoff_s,
            "requestedWindow": {"sinceS": since_s, "untilS": end_s},
            "historyScope": "bounded_requested_window",
            "selectionScope": "self_messages_and_unresolved_senders"
            if self_only
            else "all_senders",
            "actualVisibleCutoffS": actual_cutoff,
            "scannedMessages": len(scanned),
            "returnedMessages": len(messages),
            "scannedSenderRoleCounts": scanned_role_counts,
            "returnedSenderRoleCounts": returned_role_counts,
            "selfObservation": {
                "status": (
                    "observed"
                    if returned_role_counts["self"]
                    else "not_observed_with_unresolved_senders"
                    if returned_role_counts["unknown"]
                    else "not_observed_in_returned_window"
                ),
                "unknownSenderCount": returned_role_counts["unknown"],
            },
            "availableHistoryHint": history_hint,
            "anchorIndex": anchor_index,
            "coverage": {
                "hasMore": has_more,
                "scanHasMore": scan_has_more,
                "returnedAllScanned": len(selected) == len(scanned),
                "unreadableContentCount": content_gaps,
                "snapshotScope": "per_call_local_snapshot",
                "senderScope": "self_messages_and_unresolved_senders"
                if self_only
                else "all_senders",
            },
            "search": (
                {
                    "contains": contains,
                    "matchedInScan": match_count,
                    "status": "matched"
                    if match_count
                    else "not_found_in_page"
                    if scan_has_more
                    else "indeterminate_content_gaps"
                    if content_gaps
                    else "not_found_in_remaining_window"
                    if cursor
                    else "not_found_in_requested_window",
                    "searchableContent": "decoded_message_text",
                }
                if contains
                else None
            ),
            "continuation": (
                {
                    "purpose": "continue_matching_contexts"
                    if contains
                    else "next_context_page",
                    "command": "context",
                    "account": label,
                    "contact": args.contact,
                    "cursor": next_cursor,
                }
                if next_cursor
                else None
            ),
            "messages": messages,
            "quotedMessages": quote_targets,
            "mediaCounts": dict(sorted(media_counts.items())),
            "gaps": gaps,
        }
        if watch:
            result["selectionScope"] = "matching_incoming_messages"
            result["watch"] = {"query": watch, "matchedInScan": len(hits), "gaps": watch_gaps}
            if has_more or content_gaps or any(watch_gaps.values()):
                result["status"] = "partial"
            for message, (_, facts) in zip(messages, chosen):
                message["watch"] = facts
        result["manifestSha256"] = _sha256(_canonical_bytes(result))
        return result
    finally:
        reader.close()


def _part_cursor(value: dict[str, Any]) -> str:
    return base64.urlsafe_b64encode(_canonical_bytes(value)).decode("ascii")


def _context_result(args: argparse.Namespace) -> dict[str, Any]:
    if not getattr(args, "timings", False):
        return _bounded_context_result(args)
    with read_timings() as timings:
        result = _bounded_context_result(args)
    print(json.dumps({"contextTimings": timings}, separators=(",", ":")), file=sys.stderr)
    return result


def iter_context_pages(args: argparse.Namespace, *, max_pages: int | None) -> Iterator[dict[str, Any]]:
    """Follow the original cursors within one query, including empty keyword pages."""
    request = argparse.Namespace(**vars(args))
    if max_pages != 1:
        request._context_pages = _ContextPages()
    page = 0
    while max_pages is None or page < max_pages:
        result = _context_result(request)
        cursor = (result.get("continuation") or {}).get("cursor")
        yield result
        if not cursor:
            return
        request.cursor = cursor
        page += 1


def _bounded_context_result(args: argparse.Namespace) -> dict[str, Any]:
    budget = int(getattr(args, "byte_limit", MAX_OUTPUT_BYTES))
    if not 32 * 1024 <= budget <= MAX_OUTPUT_BYTES:
        raise ProductError("context_byte_limit_invalid")
    result = _context_result_raw(args)
    if getattr(args, "_materializing", False):
        return result

    def output_size() -> int:
        # Reserve display-only members without adding them to either hash.
        size = len(_canonical_bytes(result))
        for message in result["messages"]:
            value = (_paced_moment(message["createTime"])
                     if message.get("createTime") is not None else None)
            size += len(b',"time":') + len(_canonical_bytes(value))
        return size

    if output_size() <= budget:
        return result
    copied = argparse.Namespace()
    vars(copied).update(vars(args))
    if not hasattr(copied, "_context_pages"):
        copied._context_pages = _ContextPages()
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    copied.until = (
        epoch + timedelta(seconds=result["requestedWindow"]["untilS"])
    ).isoformat()
    copied.since = (
        epoch + timedelta(seconds=result["requestedWindow"]["sinceS"])
    ).isoformat()
    while output_size() > budget and copied.return_limit > 1:
        copied.return_limit = max(1, copied.return_limit // 2)
        result = _context_result_raw(copied)
    if output_size() <= budget:
        return result
    query = {
        key: getattr(copied, key, None)
        for key in (
            "account",
            "contact",
            "since",
            "until",
            "around",
            "contains",
            "cursor",
            "lookback_days",
            "scan_limit",
            "return_limit",
            "self_only",
        )
    }
    query["account"] = result["account"]
    query["chat_type"] = getattr(copied, "chat_type", None)
    if result.get("watch"):
        query.update(watch_me=copied.watch_me, watch_topic=copied.watch_topic, watch_name=copied.watch_name)

    def segment(value, path, descriptors, native):
        if isinstance(value, dict):
            return {
                k: segment(v, [*path, k], descriptors, native) for k, v in value.items()
            }
        if isinstance(value, list):
            return [
                segment(v, [*path, i], descriptors, native) for i, v in enumerate(value)
            ]
        if isinstance(value, str) and len(value.encode("utf-8")) > budget // 8:
            preview = value[:2048]
            continuation = {
                "v": 2,
                "identity": result["accountIdentityCommitment"],
                "contact": _sha256(result["contact"]["nativeId"].encode("utf-8")),
                "native": native,
                "path": path,
                "sha256": _sha256(value.encode("utf-8")),
                "query": query,
                "offset": len(preview),
            }
            descriptors.append(
                {
                    "path": path,
                    "characters": len(value),
                    "utf8Bytes": len(value.encode("utf-8")),
                    "sha256": continuation["sha256"],
                    "previewCharacters": len(preview),
                    "command": "message-part",
                    "cursor": _part_cursor(continuation),
                }
            )
            return preview
        return value

    for field in ("messages", "quotedMessages"):
        projected = []
        for message in result.get(field) or []:
            descriptors = []
            item = segment(message, [], descriptors, message.get("nativeId"))
            if descriptors:
                item["segmentedFields"] = descriptors
                result["status"] = "partial"
            projected.append(item)
        result[field] = projected
    result["coverage"]["textDelivery"] = "explicit_segments_with_lossless_continuation"
    result.pop("manifestSha256", None)
    result["manifestSha256"] = _sha256(_canonical_bytes(result))
    if output_size() > budget:
        raise ProductError("context_metadata_too_large_use_export_context")
    return result


def command_message_part(args: argparse.Namespace) -> int:
    try:
        if len(args.cursor) > 32 * 1024:
            raise ValueError
        cursor = json.loads(
            base64.b64decode(args.cursor, altchars=b"-_", validate=True)
        )
        fields = {"v", "identity", "native", "path", "sha256", "query", "offset"}
        if isinstance(cursor, dict) and cursor.get("v") == 2:
            fields.add("contact")
        if (
            not isinstance(cursor, dict)
            or set(cursor) != fields
            or cursor["v"] not in (1, 2)
            or type(cursor["offset"]) is not int
            or cursor["offset"] < 0
            or not isinstance(cursor["path"], list)
            or len(cursor["path"]) > 16
            or any(type(key) not in (str, int) for key in cursor["path"])
            or not _is_sha256(cursor["sha256"])
        ):
            raise ValueError
        query = cursor["query"]
        allowed = {
            "account",
            "contact",
            "since",
            "until",
            "around",
            "contains",
            "cursor",
            "lookback_days",
            "scan_limit",
            "return_limit",
            "self_only",
        }
        if cursor["v"] == 2:
            allowed.add("chat_type")
            if isinstance(query, dict) and "watch_me" in query:
                allowed.update(("watch_me", "watch_topic", "watch_name"))
        if (
            not isinstance(query, dict)
            or set(query) != allowed
            or query.get("chat_type") not in (None, "group", "private")
            or query["account"] != args.account
            or query["contact"] != args.contact
        ):
            raise ValueError
        if not 1 <= args.limit <= 32768:
            raise ValueError
    except (ValueError, TypeError, KeyError, UnicodeError, binascii.Error) as exc:
        raise ProductError("message_part_cursor_invalid") from exc
    request = argparse.Namespace()
    vars(request).update(query)
    request.config = args.config
    result = _context_result_raw(request, part_cursor=cursor)
    matches = [
        m
        for m in [*result["messages"], *result.get("quotedMessages", [])]
        if m.get("nativeId") == cursor["native"]
    ]
    if len(matches) != 1:
        raise ProductError("message_part_source_changed")
    value = matches[0]
    try:
        for key in cursor["path"]:
            value = value[key]
    except (KeyError, IndexError, TypeError) as exc:
        raise ProductError("message_part_source_changed") from exc
    if (
        not isinstance(value, str)
        or _sha256(value.encode("utf-8")) != cursor["sha256"]
        or cursor["offset"] > len(value)
    ):
        raise ProductError("message_part_source_changed")
    start = cursor["offset"]
    end = min(len(value), start + args.limit)
    part = value[start:end]
    receipt = {
        "status": "success",
        "nativeId": cursor["native"],
        "path": cursor["path"],
        "offset": start,
        "nextOffset": end,
        "characters": len(value),
        "wholeSha256": cursor["sha256"],
        "content": part,
        "partSha256": _sha256(part.encode("utf-8")),
        "continuation": _part_cursor({**cursor, "offset": end})
        if end < len(value)
        else None,
    }
    sys.stdout.buffer.write(_canonical_bytes(receipt))
    return 0


def command_context(args: argparse.Namespace) -> int:
    result = _context_result(args)
    # Display-only timestamps are added after both hashes have been sealed.
    for message in result["messages"]:
        message["time"] = (
            _paced_moment(message["createTime"])
            if message.get("createTime") is not None else None
        )
    sys.stdout.buffer.write(_canonical_bytes(result))
    return 0


_TIMELINE_NEARBY_SECONDS = 600
_TIMELINE_CLUES = (
    ("取消", r"取消|作废|不[去来约办见]了|不用来了|先算了|改天再约|先不约"),
    ("改动", r"改[到了成为在期约价]|换[到成在]|[改换](?:一下|个)?(?:时间|地址|地点|地方|价格)|"
             r"推迟|延期|延后|提前|顺延|调整[到为]|变更|涨到|降到|挪到|推到"),
    ("确认", r"就这[么样][定办]|说定了|敲定|最[终后]定|一言为定|按这个|定下来|确认|准时到|不见不散"),
    ("约定", r"约[定好在了个到的]|定[在于好]|见面|碰头|集合|开会|面谈|报价|价格|价钱|费用|地址|地点|位置分享|几点|"
             r"(?:星期|周|礼拜)[一二三四五六日天]|[今明后]天|[零一二两三四五六七八九十\d]{1,3}点|"
             r"\d{1,2}[:：]\d{2}|[一二两三四五六七八九十百千万\d]\s*[元块]|[￥¥]\s*\d"),
    ("答复", r"^\s*(?:好[的啊呀嘞]?|行|可以|没问题|收到|同意|OK|确定)[\s。！!，,~～]*$"),
)


def _timeline_summary(events, media, gaps):
    if not events:
        return "本次扫描未找到匹配的约定线索。" + ("读取有缺口。" if gaps else "")
    lines = []
    labels = {"voice": "语音", "image": "图片", "file": "文件", "app": "应用消息"}
    for i, event in enumerate(events):
        if len(events) > 6 and 0 < i < len(events) - 5:
            if i == 1:
                lines.append(f"中间另有 {len(events) - 6} 条，见 changes")
            continue
        stage = "最初" if i == 0 else "最新" if i == len(events) - 1 else "后续"
        body = " ".join((event.get("content") or f"[{labels.get(event['type'], '缺少正文')}]").split())
        preview = body[:72] + ("…" if len(body) > 72 else "")
        reply = (event.get("quote") or {}).get("platformMessageId")
        source = f" 回复 #{reply}" if reply else ""
        if event.get("voiceTranscription"):
            source += " 语音转写"
        lines.append(f"{stage} {event['time']} {event['sender']['displayName']}{source}「{preview}」")
    note = f"另见 {len(media)} 条媒体线索。" if media else ""
    if gaps:
        note += "读取有缺口。"
    return "窗口内线索（北京时间），请核对是否同一件事。\n" + "\n→ ".join(lines) + ("\n" + note if note else "")


def _timeline_selection(context, keyword, gaps):
    rows = context["messages"]
    window = context["requestedWindow"]
    # Only native server IDs link replies. Never join on local IDs or quoted text.
    servers = {m["serverId"]: i for i, m in enumerate(rows) if m.get("serverId") not in (None, "0")}
    targets = {m["serverId"]: m for m in context["quotedMessages"] if m.get("serverId") not in (None, 0, "0")}
    links = [[] for _ in rows]
    clues, selected = {}, {}
    wanted = keyword.casefold() if keyword else None
    for i, m in enumerate(rows):
        text = m.get("content") or ""
        if m.get("contentGap"):
            gaps.append({"kind": m["contentGap"], "message": m["nativeId"]})
        if m["type"] == "voice" and not m.get("voiceTranscription"):
            gaps.append({"kind": "voice_transcript_missing", "message": m["nativeId"]})
        target = (m.get("quote") or {}).get("platformMessageId")
        if target in servers:
            links[i].append(servers[target])
            links[servers[target]].append(i)
        elif target in targets:
            stamp = targets[target].get("createTime")
            if stamp is None:
                kind = "quote_target_time_unknown"
            elif window["sinceS"] <= stamp <= window["untilS"]:
                kind = "quote_outside_limit"
            else:
                kind = "quote_outside_window"
            gaps.append({"kind": kind, "message": m["nativeId"], "targetServerId": target})
        if m.get("isSystem"):
            continue
        clues[i] = next((label for label, pattern in _TIMELINE_CLUES if re.search(pattern, text, re.I)), None)
        if wanted:
            if wanted in text.casefold():
                selected[i] = "keyword"
        elif clues[i] and clues[i] != "答复":
            selected[i] = "clue"

    def expand_replies(stack):
        while stack:
            for neighbor in links[stack.pop()]:
                if neighbor not in selected:
                    selected[neighbor] = "quote"
                    stack.append(neighbor)

    expand_replies(list(selected))
    # Without a native reply, short answers are only candidates near another clue.
    previous = None
    for i, m in enumerate(rows):
        if (i not in selected and previous is not None and clues.get(i)
                and not m.get("quote") and not m.get("quoteGap")):
            if clues[i] in ("改动", "取消", "确认") or m["createTime"] - previous <= _TIMELINE_NEARBY_SECONDS:
                selected[i] = "follow_up"
                expand_replies([i])
        if i in selected:
            previous = m["createTime"]
    return selected, clues


def _commitment_timeline(context, keyword):
    rows = context["messages"]
    coverage = dict(context["coverage"])
    gaps = list(context["gaps"])
    if coverage["hasMore"]:
        gaps.append({"kind": "window_truncated", "reason": "limit"})
    if not rows:
        gaps.append({"kind": "empty_window"})
    last = _known_session_timestamp(context["contact"].get("lastTimestamp"))
    if last and last > context["requestedWindow"]["untilS"]:
        gaps.append({"kind": "newer_messages_outside_window", "latestKnownMessageTimeS": last})

    selected, clues = _timeline_selection(context, keyword, gaps)
    events, media = [], []
    for i, m in enumerate(rows):
        attachment = m["type"] in ("image", "voice", "file") or any(
            entry.get("kind") == "file" for entry in m.get("media_manifest") or [])
        if i not in selected and not attachment:
            continue
        item = {**m, "time": _paced_moment(m["createTime"])}
        if i in selected:
            item.update(basis=selected[i], clue=clues.get(i) or ("引用" if selected[i] == "quote" else "关键词"))
            events.append(item)
        else:
            nearest = min(selected, key=lambda j: abs(rows[j]["createTime"] - m["createTime"]), default=None)
            if nearest is None or abs(rows[nearest]["createTime"] - m["createTime"]) > _TIMELINE_NEARBY_SECONDS:
                continue
            item.update(basis="nearby", relatedTo=rows[nearest]["nativeId"])
        if attachment:
            media.append(item)
            if not m.get("media_manifest"):
                gaps.append({"kind": "media_reference_missing", "message": m["nativeId"]})

    coverage["returnedAllScanned"] = len(events) + sum(m["basis"] == "nearby" for m in media) == len(rows)
    return {
        **{key: context[key] for key in ("account", "accountIdentityCommitment", "contact", "requestedWindow",
                                         "sourceSnapshotCutoffS", "scannedMessages", "continuation", "availableHistoryHint")},
        "status": "partial" if gaps else "success", "coverage": coverage, "keyword": keyword,
        "initial": events[0] if events else None, "changes": events[1:],
        "latest": events[-1] if events else None, "linked_media": media,
        "gaps": gaps, "summary": _timeline_summary(events, media, gaps),
    }


def command_commitment_timeline(args: argparse.Namespace) -> int:
    # Keep the whole bounded scan together. A keyword-centered context slice loses distant replies.
    if args.keyword is not None and not args.keyword.strip():
        raise ProductError("cli_arguments_invalid")
    args.return_limit = args.scan_limit
    context = _context_result_raw(args, max_return=MAX_SCAN_MESSAGES)
    sys.stdout.buffer.write(_canonical_bytes(_commitment_timeline(context, args.keyword)))
    return 0


def _reply_ancestors(reader, chat, anchor, by_server, gaps):
    """Follow only native references in this chat, including outside the nearby page."""
    chain = []
    seen = {str(anchor["serverId"])}
    current = anchor
    while target := (current.get("quote") or {}).get("platformMessageId"):
        target = str(target)
        if current.get("quoteGap"):
            break
        problem = {"message": _message_native_id(current), "targetServerId": target}
        if target in seen or len(chain) == 8:
            gaps.append({**problem, "kind": "quote_cycle" if target in seen else "quote_depth_limit"})
            break
        if target not in by_server:
            try:
                by_server[target] = reader.fetch_message_by_server_id(chat, target, exact_media_lookup=True)
            except WeChatDirectError as exc:
                by_server[target] = None
                gaps.append({**problem, "kind": "quote_target_unavailable", "reason": type(exc).__name__})
                break
        current = by_server[target]
        if current is None:
            gaps.append({**problem, "kind": "quote_target_missing"})
            break
        seen.add(target)
        chain.append(current)
    return chain


def _mention_preview(chat, anchor, text, contacts):
    import wechat_helper as helper

    if not chat.endswith("@chatroom"):
        return None, "not_a_group"
    member = anchor.get("senderUsername")
    if anchor.get("senderRole") != "other" or not member:
        return None, "no_verified_other_sender"
    try:
        helper._target(chat)
        helper._members([member])
        if text is not None:
            helper._text(text)
    except helper.HelperError as exc:
        return None, str(exc)
    label = contacts.get(member, {})
    name = label.get("displayName") if not label.get("labelGap") else None
    suggested = None
    if name and text is not None:
        suggested = text if text.startswith("@" + name) else f"@{name}\u2005{text}"
    return {"target": chat, "member": member, "text": text,
            "memberDisplayName": name, "suggestedText": suggested,
            "capability": helper.CAPABILITIES["send-at-text"]}, None


def _reply_context(reader, args, cutoff):
    from wechat_focus import evidence

    reader.include_mentions = True
    chat = args.target
    contacts = {c["nativeId"]: c for c in _contact_directory(reader, chat)}
    if chat not in contacts:
        raise ProductError("reply_native_chat_not_found")
    anchor = reader.fetch_message_by_server_id(chat, args.server_id, exact_media_lookup=True)
    if anchor is None:
        raise ProductError("reply_message_not_found")
    gaps, page = [], {}
    stamp = anchor.get("createTime")
    if stamp is not None:
        try:
            page = reader.fetch_messages(
                chat, since_s=max(0, stamp - 86400), end_s=min(cutoff, stamp + 86400),
                around_s=stamp, limit=args.limit, exact_media_lookup=True, allow_unindexed_time_fallback=True,
            )
        except WeChatDirectError as exc:
            gaps.append({"kind": "nearby_unavailable", "reason": type(exc).__name__})
    else:
        gaps.append({"kind": "anchor_time_unknown"})
    rows = page.get("messages", [])
    by_server = {str(m["serverId"]): m for m in rows if m.get("serverId") not in (None, 0, "0")}
    by_server[args.server_id] = anchor
    ancestors = _reply_ancestors(reader, chat, anchor, by_server, gaps)
    excluded = {args.server_id, *(str(m["serverId"]) for m in ancestors)}

    def receipt(message):
        item = _message_receipt(message, contacts=contacts, selected_contact=contacts[chat], account=args.account)
        item["time"] = _paced_moment(item["createTime"]) if item.get("createTime") is not None else None
        for key in ("quoteGap", "contentGap", "senderGap", "directionGap"):
            if item.get(key):
                gaps.append({"kind": item[key], "message": item["nativeId"]})
        for medium in item.get("media_manifest") or []:
            if not medium.get("openable"):
                gaps.append({"kind": "media_not_opened", "message": item["nativeId"], "mediaKind": medium.get("kind")})
        return item

    # Traverse the page by ID, not by timestamp. Concurrent replies can share a second.
    def relation(message):
        seen = set()
        while message and not message.get("quoteGap"):
            target = (message.get("quote") or {}).get("platformMessageId")
            if not target or str(target) in seen:
                break
            if str(target) == args.server_id:
                return "follow_up" if seen else "direct_reply"
            seen.add(str(target))
            message = by_server.get(str(target))
        return "nearby"

    nearby = [{**receipt(m), "relation": relation(m)} for m in rows if str(m.get("serverId")) not in excluded]
    preview, reason = _mention_preview(chat, anchor, args.text, contacts)
    result = {
        "account": args.account, "contact": _safe_contact(contacts[chat], args.account),
        "anchor": receipt(anchor), "evidence": evidence(reader, chat, anchor, by_server),
        "quotedMessages": [receipt(m) for m in ancestors], "messages": nearby,
        "coverage": {"scannedMessages": len(rows), "nearbyHasMore": page.get("sync", {}).get("hasMore"),
                     "sourceSnapshotCutoffS": cutoff, "radiusSeconds": 86400},
        "mentionPreview": preview, "mentionUnavailable": reason,
        "nativeQuoteSupported": False, "sent": False, "gaps": gaps,
    }
    result["status"] = "partial" if gaps or (args.text is not None and reason) else "success"
    return result


def command_reply_context(args: argparse.Namespace) -> int:
    if not re.fullmatch(r"-?[1-9][0-9]*", args.server_id):
        raise ProductError("reply_server_id_required")
    if not 1 <= args.limit <= MAX_RETURN_MESSAGES:
        raise ProductError("return_limit_invalid")
    _check_personal_access()
    config = _read_config(_resolve_config_path(args.config))
    cutoff = int(time.time())
    reader = _reader(_account_config(config, args.account), cutoff)
    try:
        sys.stdout.buffer.write(_canonical_bytes(_reply_context(reader, args, cutoff)))
    finally:
        reader.close()
    return 0


def _finalize_package_delivery(context: dict[str, Any]) -> None:
    """Separate successful package creation from missing selected content.

    Count every media occurrence, including references outside the message page.
    Source lookup hints are replaced by the actual materialization outcome.
    """
    messages = [*context.get("messages", []), *context.get("quotedMessages", [])]
    media_items = [
        media for message in messages for media in message.get("media_manifest") or []
    ]
    gaps = [
        gap
        for gap in context.get("gaps", [])
        if gap.get("kind")
        not in {
            "media_not_opened",
            "media_not_openable",
            "media_unavailable",
            "media_thumbnail_only",
            "voice_decode_failed",
        }
    ]
    for message in messages:
        for media in message.get("media_manifest") or []:
            identity = {
                "message": message.get("nativeId"),
                "mediaId": media.get("mediaId"),
                "mediaKind": media.get("kind"),
            }
            if media.get("exportStatus") != "available_local":
                gaps.append(
                    {
                        "kind": "media_unavailable",
                        **identity,
                        "reason": media.get("exportGap")
                        or media.get("resolution_gap")
                        or "not_available",
                    }
                )
            elif media.get("quality") == "thumbnail":
                gaps.append({"kind": "media_thumbnail_only", **identity, "reason": _media_gap_reason(media)})
            if media.get("voiceWavGap"):
                gaps.append(
                    {
                        "kind": "voice_decode_failed",
                        **identity,
                        "reason": media["voiceWavGap"],
                    }
                )
    context["gaps"] = gaps
    context["status"] = (
        "partial"
        if context.get("status") == "partial"
        or gaps
        or any(message.get("contentGap") for message in messages)
        else "success"
    )
    gap_kinds: dict[str, int] = {}
    for gap in gaps:
        kind = str(gap.get("kind") or "unspecified")
        gap_kinds[kind] = gap_kinds.get(kind, 0) + 1
    available = sum(
        media.get("exportStatus") == "available_local" for media in media_items
    )
    context["delivery"] = {
        "messageCount": len(context.get("messages", [])),
        "quotedMessageCount": len(context.get("quotedMessages", [])),
        "mediaOccurrences": len(media_items),
        "mediaAvailable": available,
        "mediaUnavailable": len(media_items) - available,
        "voiceWavUnavailable": sum(
            bool(media.get("voiceWavGap")) for media in media_items
        ),
        "hasMore": bool(context.get("coverage", {}).get("hasMore")),
        "gapKinds": dict(sorted(gap_kinds.items())),
    }


def command_export_context(args: argparse.Namespace) -> int:
    """Materialize one selected page as a portable, ordered reading package."""

    output = Path(args.output).resolve()
    incomplete = output.with_name(output.name + ".incomplete")
    if output.exists() or incomplete.exists():
        raise ProductError("reading_output_already_exists")
    started = time.perf_counter()
    context = _complete_context(args)
    incomplete.mkdir(parents=True)
    try:
        totals: dict[str, int] = {}
        config = _read_config(_resolve_config_path(getattr(args, "config", None)))
        with _reader(
            _account_config(config, context["account"]), context["sourceSnapshotCutoffS"]
        ) as reader:
            if (
                "sha256:" + reader.account_identity_commitment
                != context["accountIdentityCommitment"]
            ):
                raise ProductError("reading_account_changed_during_export")
            for field in ("messages", "quotedMessages"):
                materialized = []
                for message in context.get(field) or []:
                    projected, counters = _sync_message_media(
                        reader,
                        message,
                        incomplete,
                        allow_remote=not getattr(args, "local_only", False),
                    )
                    materialized.append(projected)
                    for key, value in counters.items():
                        totals[key] = totals.get(key, 0) + value
                    for media in projected.get("media_manifest") or []:
                        media.pop("locator", None)
                        if media.get("exportStatus") == "open_failed":
                            context["gaps"].append(
                                {
                                    "kind": "media_export_failed",
                                    "message": projected.get("nativeId"),
                                    "mediaKind": media.get("kind"),
                                    "reason": media.get("exportGap"),
                                }
                            )
                context[field] = materialized
        _finalize_package_delivery(context)
        context["format"] = "wechat-direct-reading-package.v1"
        context["mediaExport"] = totals
        if (
            totals.get("mediaUnavailable")
            or context["gaps"]
            or any(item.get("contentGap") for item in context["messages"])
        ):
            context["status"] = "partial"
        context.pop("manifestSha256", None)
        context["manifestSha256"] = _sha256(_canonical_bytes(context))
        _write_json_atomic(incomplete / "conversation.json", context)
        if getattr(args, "html", False):
            from wechat_render import render_conversation_html

            html = render_conversation_html(
                account=context["account"],
                contact=context["contact"],
                messages=context["messages"],
                quoted_messages=context["quotedMessages"],
                metadata={
                    "requestedWindow": context["requestedWindow"],
                    "coverage": context["coverage"],
                    "status": context["status"],
                    "sourceSnapshotCutoffS": context["sourceSnapshotCutoffS"],
                },
            )
            _write_text_atomic(incomplete / "conversation.html", html)
        ai_context, ai_count = _bounded_contact_ai_context(
            account=context["account"],
            contact=context["contact"],
            messages=context["messages"],
            quote_messages=[*context["messages"], *context["quotedMessages"]],
            scope_note=(
                f"本次窗口共 {len(context['messages'])} 条消息，下面是阅读摘要。"
                "按消息顺序实际查看图片和表情包，不要仅凭文件名推断画面。"
                "完整文字、媒体对应关系和续查游标见 conversation.json；"
                "媒体路径相对于本目录，可直接交给视觉或其他媒体读取能力。"
            ),
        )
        _write_text_atomic(incomplete / "ai-context.md", ai_context)
        files = []
        for path in sorted(incomplete.rglob("*")):
            if path.is_file():
                digest, size = _file_sha256_and_size(path)
                files.append(
                    {
                        "path": path.relative_to(incomplete).as_posix(),
                        "sha256": digest,
                        "bytes": size,
                    }
                )
        package_manifest = {
            "format": "wechat-direct-reading-package.v1",
            "account": context["account"],
            "accountIdentityCommitment": context["accountIdentityCommitment"],
            "contact": context["contact"],
            "contextManifestSha256": context["manifestSha256"],
            "messageCount": len(context["messages"]),
            "files": files,
        }
        package_manifest["manifestSha256"] = _sha256(_canonical_bytes(package_manifest))
        _write_json_atomic(incomplete / "manifest.json", package_manifest)
        incomplete.replace(output)
    except Exception:
        shutil.rmtree(incomplete)
        raise
    sys.stdout.buffer.write(
        _canonical_bytes(
            {
                "status": context["status"],
                "packageCreated": True,
                "delivery": context["delivery"],
                "format": context["format"],
                "output": str(output),
                **(
                    {"htmlPath": str(output / "conversation.html")}
                    if getattr(args, "html", False)
                    else {}
                ),
                "dataPath": str(output / "conversation.json"),
                "aiPath": str(output / "ai-context.md"),
                "aiContextMessages": ai_count,
                "messageCount": len(context["messages"]),
                "mediaExport": totals,
                "hasMore": context["coverage"]["hasMore"],
                "elapsedMs": round((time.perf_counter() - started) * 1000, 3),
            }
        )
    )
    return 0


def command_moments(args: argparse.Namespace) -> int:
    cutoff_s = int(time.time())
    config = _read_config(_resolve_config_path(getattr(args, "config", None)))
    label, reader, contact = _resolve_moments_subject(
        config,
        account=str(args.account),
        query=getattr(args, "contact", None),
        self_requested=bool(getattr(args, "self", False)),
        cutoff_s=cutoff_s,
        aliases_path=_aliases_path(_resolve_config_path(getattr(args, "config", None))),
    )
    try:
        end_s = _parse_time(args.until, default=cutoff_s)
        since_s = _parse_time(
            args.since,
            default=end_s - int(args.lookback_days) * 86_400,
        )
        if since_s > end_s:
            raise ProductError("time_window_reversed")
        source = reader.list_moments(
            since_s=since_s,
            end_s=end_s,
            username=str(contact["nativeId"]) if contact else None,
            limit=int(args.limit),
        )
        contacts = {
            str(item["nativeId"]): _safe_contact(item, label)
            for item in reader.list_contacts()
            if item.get("nativeId")
        }
        if contact is not None:
            contacts[str(contact["nativeId"])] = _safe_contact(contact, label)
        gaps = list(source.get("gaps") or [])
        moments: list[dict[str, Any]] = []
        for item in source.get("moments") or []:
            projected = dict(item)
            projected["contact"] = contacts.get(
                str(item.get("username") or ""),
                {
                    "account": label,
                    "nativeId": item.get("username"),
                    "displayName": item.get("nickname"),
                },
            )
            for media in projected.get("media_manifest") or []:
                if not media.get("openable"):
                    gaps.append(
                        {
                            "kind": "moment_media_not_opened",
                            "momentNativeId": projected.get("nativeId"),
                            "reason": media.get("open_status") or "not_openable",
                        }
                    )
            moments.append(projected)
        target_cached_rows = int(source.get("targetCachedRows") or len(moments))
        target_cache_status = (
            "target_cached"
            if contact is not None and moments
            else "target_cached_outside_requested_window"
            if contact is not None and target_cached_rows
            else "target_cache_unreadable"
            if contact is not None and source.get("gaps")
            else "target_not_in_current_local_cache"
            if contact is not None
            else "account_cache_read"
        )
        if target_cache_status == "target_not_in_current_local_cache":
            gaps.append(
                {
                    "kind": "target_moments_not_in_current_local_cache",
                    "target": "self" if contact.get("isSelf") else "contact",
                    "nextAction": (
                        "open_the_target_moments_profile_in_this_exact_account_then_retry"
                    ),
                }
            )
        result: dict[str, Any] = {
            "status": "success",
            "account": label,
            "accountIdentityCommitment": "sha256:" + reader.account_identity_commitment,
            "contact": _safe_contact(contact, label) if contact else None,
            "sourceSnapshotCutoffS": cutoff_s,
            "actualVisibleCutoffS": source.get("sourceVisibleCutoffS"),
            "requestedWindow": {"sinceS": since_s, "untilS": end_s},
            "historyScope": source.get("historyScope"),
            "scannedRows": source.get("scannedRows"),
            "matchedRows": source.get("matchedRows"),
            "returnedMoments": len(moments),
            "targetCacheStatus": target_cache_status,
            "targetCachedRows": target_cached_rows if contact is not None else None,
            "targetCachedWindow": {
                "sinceS": source.get("targetEarliestTimeS"),
                "untilS": source.get("targetLatestTimeS"),
            }
            if contact is not None
            else None,
            "hasMoreCurrentCache": source.get("hasMoreCurrentCache"),
            "moments": moments,
            "gaps": gaps,
        }
        result["manifestSha256"] = _sha256(_canonical_bytes(result))
        if len(_canonical_bytes(result)) > MAX_OUTPUT_BYTES:
            raise ProductError("moments_output_too_large")
        sys.stdout.buffer.write(_canonical_bytes(result))
        return 0
    finally:
        reader.close()


def command_sticker(args: argparse.Namespace) -> int:
    _check_personal_access()
    config = _resolve_config_path(args.config)
    account = _account_config(_read_config(config), args.account)
    identity = account["expected_source_identity_sha256"].removeprefix("sha256:")
    index = config.with_name(f"stickers-{args.account}-{identity}.sqlite3")

    reader = None
    def get_reader():
        nonlocal reader
        if reader is None:
            reader = stack.enter_context(_reader(account, int(time.time())))
        return reader

    def read_emoji(kind, value, quality=None):
        reader = get_reader()
        if kind == "favorite":
            media = reader.open_favorite(value, allow_remote=not args.local_only, original_only=quality == "original")
            return media.payload, media.quality, media.source
        if reader.resolve_locator(value).get("kind") != "emoji":
            raise ProductError("sticker_requires_emoji_locator")
        data = reader.open_locator(value, allow_remote=not args.local_only)
        resolved = reader.resolve_locator(value)
        quality = resolved.get("quality")
        if quality not in {"original", "standard"}:
            raise ProductError("sticker_full_media_unavailable")
        return data, quality, resolved.get("materializationSource")

    try:
        with ExitStack() as stack:
            result = stickers.run(args, index, read_emoji, _media_view,
                                  lambda *page: get_reader().list_favorites(*page))
    except stickers.StickerError as exc:
        raise ProductError(str(exc), **exc.details) from exc
    sys.stdout.buffer.write(_canonical_bytes({"status": "success", "account": args.account, **result}))
    return 0


def command_media_open(args: argparse.Namespace) -> int:
    started = time.monotonic()
    output = Path(args.output)
    if output.exists():
        raise ProductError("media_output_already_exists")
    if output.with_name(output.name + ".incomplete").exists():
        raise ProductError("media_output_incomplete_exists")
    cutoff_s = int(time.time())
    config = _read_config(_resolve_config_path(getattr(args, "config", None)))
    account = _account_config(config, args.account)
    with _reader(account, cutoff_s) as reader:
        resolved = reader.resolve_locator(args.locator)
        if args.voice_wav and resolved.get("kind") != "voice":
            raise ProductError("media_is_not_voice")
        data, download, open_error = None, {}, None
        try:
            data = (
                reader.open_locator(args.locator, allow_remote=True)
                if resolved.get("materializable") and not getattr(args, "local_only", False)
                else reader.open_locator(args.locator)
            )
        except MediaNotOpenableError as error:
            if resolved.get("kind") != "image":
                raise
            open_error = error
        resolved = reader.resolve_locator(args.locator)
        if resolved.get("kind") == "image" and (data is None or resolved.get("quality") == "thumbnail") and not getattr(args, "local_only", False):
            media, download = _download_image_for_open(account, reader, args.locator, deadline=started + 13.5)
            if media is not None:
                data = media.payload
                resolved.update(quality=media.quality, mimeType=media.mime_type, materializationSource=media.source)
        if data is None:
            raise open_error or MediaNotOpenableError("image_not_stored_locally")
        video_thumbnail = resolved.get("kind") == "video" and resolved.get("quality") == "thumbnail"
        visual = resolved.get("kind") in {"image", "emoji"} or video_thumbnail
        if visual:
            output = _output_matching_content(output, data, resolved.get("kind"))
            if output.exists():
                raise ProductError("media_output_already_exists")
        temporary = output.with_name(output.name + ".incomplete")
        if temporary.exists():
            raise ProductError("media_output_incomplete_exists")
        output.parent.mkdir(parents=True, exist_ok=True)
        if args.voice_wav:
            if not _is_tencent_silk(data):
                raise ProductError("wechat_voice_format_unsupported")
            with ScratchDirectory(prefix="wechat-direct-voice-") as scratch:
                source = Path(scratch) / "voice.silk"
                source.write_bytes(data)
                _decode_voice_file(source, temporary)
        else:
            with temporary.open("xb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
        try:
            if os.name == "nt":
                # Windows rename is exclusive, including on FAT/exFAT targets.
                temporary.rename(output)
            else:
                os.link(temporary, output)
        except FileExistsError as exc:
            temporary.unlink(missing_ok=True)
            raise ProductError("media_output_already_exists") from exc
        temporary.unlink(missing_ok=True)
        output_data = output.read_bytes()
        receipt = {
            "status": "success",
            "account": args.account,
            "accountIdentityCommitment": "sha256:" + reader.account_identity_commitment,
            "kind": resolved.get("kind"),
            "format": "wav" if args.voice_wav else "original",
            "sourceBytes": len(data),
            "sourceSha256": _sha256(data),
            "bytes": len(output_data),
            "sha256": _sha256(output_data),
            "output": os.fspath(output.resolve()),
            "mimeType": resolved.get("mimeType"),
            "quality": resolved.get("quality"),
            "materializationSource": resolved.get("materializationSource", "local"),
        }
        if visual:
            receipt.update(_media_view(output, data))
        if download:
            receipt["imageDownload"] = download
            if download.get("cleanup", {}).get("status") not in {None, "success", "not_needed"}:
                receipt["status"] = "partial"
        if resolved.get("kind") == "image" and resolved.get("quality") == "thumbnail":
            receipt.update(status="partial", reason=download.get("reason") or "standard_image_download_disabled_local_only",
                warning="只有缩略图，能看出大致内容，看不清小字和细节；AI 回复时要告诉本人这次看的是缩略图。",
                nextAction="use_thumbnail_for_gist_and_tell_owner")
            if download.get("backgroundPending"):
                receipt["warning"] += "正常图还在后台下载，下完后再读这张图就是正常图。"
        if resolved.get("kind") == "image":
            receipt["elapsedSeconds"] = round(time.monotonic() - started, 3)
        if video_thumbnail:
            receipt.update(status="partial", format="thumbnail", reason="only_video_thumbnail_local",
                warning="只有视频缩略图，无法判断动作、声音或完整内容。",
                nextAction="use_thumbnail_for_gist_and_tell_owner")
    sys.stdout.buffer.write(_canonical_bytes(receipt))
    return 0


def _output_matching_content(output: Path, data: bytes, kind: object) -> Path:
    """Readers pick their decoder by file suffix, so the suffix must say what the bytes are."""
    actual = _media_extension(data, kind)
    current = output.suffix.lower()
    if actual == ".bin" or current == actual or {current, actual} == {".jpg", ".jpeg"}:
        return output
    return output.with_suffix(actual) if current else output.with_name(output.name + actual)


def _media_view(output: Path, data: bytes) -> dict[str, Any]:
    """The one file to open, so a still is never cut into frames. Failure here keeps the delivered original."""
    from wechat_view import build_view

    try:
        facts, view, view_kind = build_view(data)
        path = output
        if view is not None:
            path = output.with_name(f"{output.stem}.{view_kind}.png")
            with path.open("xb") as stream:
                stream.write(view)
    except Exception as exc:
        return {"view": None, "viewError": type(exc).__name__}
    return {"view": {"path": os.fspath(path.resolve()), **facts}}


def _module_available(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except ImportError, AttributeError, ValueError:
        return False


def _voice_interpreter_command() -> list[str]:
    python = os.environ.get("WECHAT_DIRECT_VOICE_PYTHON")
    return [python] if python else ["py", "-3.11"]


def _voice_interpreter_available() -> bool:
    try:
        completed = subprocess.run(
            [*_voice_interpreter_command(), "-c", "import pilk"],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError, subprocess.TimeoutExpired:
        return False
    return completed.returncode == 0


def command_doctor(args: argparse.Namespace) -> int:
    """Report local readiness without opening a source database or exposing paths."""

    errors: list[str] = []
    warnings: list[str] = []
    windows_supported = sys.platform == "win32"
    if not windows_supported:
        errors.append("doctor_windows_required")
    environment_only = bool(getattr(args, "environment_only", False))
    if not environment_only:
        try:
            _local_settings()
        except ProductError:
            errors.append("doctor_local_settings_invalid")

    dependencies = {
        "cryptography": "available"
        if _module_available("cryptography")
        else "unavailable",
        "compression": "available"
        if _module_available("compression.zstd")
        else "unavailable",
        "pillow": "available" if _module_available("PIL") else "unavailable",
    }
    for name, status in dependencies.items():
        if status != "available":
            errors.append("doctor_dependency_" + name + "_unavailable")

    configuration: dict[str, Any] = {
        "status": "unavailable",
        "configuredAccounts": 0,
        "sourceConfigFilesPresent": 0,
        "localStateFilesPresent": 0,
    }
    if environment_only:
        configuration["status"] = "not_checked"
    else:
        try:
            config = _read_config(_resolve_config_path(getattr(args, "config", None)))
        except ProductError as exc:
            error = str(exc)
            configuration["status"] = (
                "unavailable"
                if error
                in {
                    "wechat_account_config_unavailable",
                    "wechat_localappdata_unavailable",
                }
                else "invalid"
            )
            errors.append("doctor_configuration_" + configuration["status"])
        else:
            files = {
                label: {
                    "sourceConfig": Path(item["config_path"]).is_file(),
                    "localState": Path(item["local_state_path"]).is_file(),
                }
                for label, item in config.items()
            }
            source_present = sum(pair["sourceConfig"] for pair in files.values())
            state_present = sum(pair["localState"] for pair in files.values())
            configuration.update(
                {
                    "status": "valid",
                    "configuredAccounts": len(config),
                    "filesPresentByAccount": files,
                    "sourceConfigFilesPresent": source_present,
                    "localStateFilesPresent": state_present,
                }
            )
            if source_present != len(config):
                errors.append("doctor_source_config_files_missing")
            if state_present != len(config):
                errors.append("doctor_local_state_files_missing")

    voice_status = "available" if _voice_interpreter_available() else "unavailable"
    if voice_status != "available":
        warnings.append("doctor_voice_decoder_unavailable")
    ffmpeg = shutil.which("ffmpeg") is not None
    ffprobe = shutil.which("ffprobe") is not None
    if not (ffmpeg and ffprobe):
        warnings.append("doctor_wxgf_transcoder_unavailable")
    capabilities = {
        "text": dependencies["cryptography"] == "available"
        and dependencies["compression"] == "available",
        "images": dependencies["pillow"] == "available",
        "wxgf": ffmpeg and ffprobe and dependencies["pillow"] == "available",
        "voiceWav": voice_status == "available",
        "offlineVerification": True,
    }
    result = {
        "status": "success" if not errors else "failed",
        "format": "wechat-direct-doctor.v1",
        "python": {
            "major": sys.version_info.major,
            "minor": sys.version_info.minor,
        },
        "platform": {"windowsSupported": windows_supported},
        "dependencies": dependencies,
        "configuration": configuration,
        "capabilities": {
            key: "available" if value else "unavailable"
            for key, value in capabilities.items()
        },
        "externalTools": {"ffmpeg": ffmpeg, "ffprobe": ffprobe},
        "execution": {
            "isSystem": os.environ.get("USERNAME", "").casefold() == "system",
            "sourceAccess": "not_tested",
            "environmentOnly": environment_only,
        },
        "temporaryStorage": {
            "policy": "scoped_disposable_with_os_lease",
            "explicitRoot": bool(os.environ.get("WECHAT_DIRECT_TEMP_ROOT")),
            "bodyFreeInspection": True,
        },
        "voiceDecoder": {"status": voice_status},
        "errors": sorted(set(errors)),
        "warnings": warnings,
    }
    sys.stdout.buffer.write(_canonical_bytes(result))
    return 0 if result["status"] == "success" else 2


def _write_json(path: Path, value: object) -> None:
    data = _canonical_bytes(value)
    with path.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def _safe_filename(value: object) -> str:
    cleaned = "".join(
        character if character.isalnum() or character in {"-", "_"} else "_"
        for character in str(value or "")
    ).strip("_")
    return cleaned[:80] or "media"


def _is_tencent_silk(value: bytes) -> bool:
    return value.startswith(b"\x02#!SILK_V3")


def _decode_voice_file(source: Path, output: Path) -> None:
    """An optional decoder failure never discards the original SILK asset."""
    if output.exists():
        raise ProductError("voice_decode_output_already_exists")
    # The subprocess can only leave partial files in its own disposable scratch,
    # never at the caller's output or an existing recovery sidecar.
    with ScratchDirectory(prefix="wechat-direct-decode-") as scratch:
        decoded = Path(scratch) / "decoded.wav"
        try:
            completed = subprocess.run(
                [
                    *_voice_interpreter_command(),
                    os.fspath(VOICE_DECODER),
                    "--input",
                    os.fspath(source),
                    "--output",
                    os.fspath(decoded),
                ],
                check=False,
                capture_output=True,
                timeout=120,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except subprocess.TimeoutExpired as exc:
            raise ProductError("wechat_voice_decode_timeout") from exc
        except OSError as exc:
            raise ProductError("wechat_voice_decoder_unavailable") from exc
        if completed.returncode != 0 or not decoded.is_file():
            raise ProductError("wechat_voice_decode_failed")
        created_output = False
        try:
            import wave

            with wave.open(os.fspath(decoded), "rb") as wav:
                frames = wav.getnframes()
                expected = frames * wav.getnchannels() * wav.getsampwidth()
                if (
                    frames <= 0
                    or wav.getcomptype() != "NONE"
                    or len(wav.readframes(frames)) != expected
                ):
                    raise ValueError("invalid PCM WAV")
            output.parent.mkdir(parents=True, exist_ok=True)
            with output.open("xb") as destination, decoded.open("rb") as source_wav:
                created_output = True
                shutil.copyfileobj(source_wav, destination)
                destination.flush()
                os.fsync(destination.fileno())
        except FileExistsError as exc:
            raise ProductError("voice_decode_output_already_exists") from exc
        except (OSError, EOFError, ValueError, wave.Error) as exc:
            if created_output:
                output.unlink(missing_ok=True)
            raise ProductError("wechat_voice_decode_failed") from exc


def _write_bytes_atomic(path: Path, value: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".incomplete")
    created = False
    try:
        with temporary.open("xb") as stream:
            created = True
            stream.write(value)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    except Exception:
        if created:
            temporary.unlink(missing_ok=True)
        raise


def _write_json_atomic(path: Path, value: object) -> None:
    _write_bytes_atomic(path, _canonical_bytes(value))


def _read_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ProductError("sync_state_invalid") from exc
    if not isinstance(value, dict):
        raise ProductError("sync_state_invalid")
    return value


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    result: list[dict[str, Any]] = []
    try:
        with path.open("r", encoding="utf-8") as stream:
            for line in stream:
                if not line.strip():
                    continue
                value = json.loads(line)
                if not isinstance(value, dict):
                    raise ValueError
                result.append(value)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise ProductError("sync_records_invalid") from exc
    return result


def _write_jsonl_atomic(path: Path, values: list[Mapping[str, Any]]) -> None:
    data = b"".join(_canonical_bytes(value) + b"\n" for value in values)
    _write_bytes_atomic(path, data)


def _write_text_atomic(path: Path, value: str) -> None:
    _write_bytes_atomic(path, value.encode("utf-8"))


def _is_sha256(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 71
        and value.startswith("sha256:")
        and all(character in "0123456789abcdef" for character in value[7:])
    )


def _file_sha256_and_size(path: Path) -> tuple[str, int] | None:
    digest = hashlib.sha256()
    total = 0
    try:
        with path.open("rb") as stream:
            while block := stream.read(1024 * 1024):
                digest.update(block)
                total += len(block)
    except OSError:
        return None
    return "sha256:" + digest.hexdigest(), total


def _verification_object(
    path: Path | None, errors: set[str], prefix: str
) -> dict[str, Any] | None:
    if path is None:
        errors.add(prefix + "_path_invalid")
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        errors.add(prefix + "_unavailable")
    except OSError, json.JSONDecodeError:
        errors.add(prefix + "_invalid")
    else:
        if isinstance(value, dict):
            return value
        errors.add(prefix + "_invalid")
    return None


def _nonnegative_int(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _canonical_export_root(value: object) -> Path | None:
    try:
        root = Path(value)
        if not root.is_dir():
            return None
        resolved = root.resolve(strict=True)
    except OSError, RuntimeError, TypeError, ValueError:
        return None
    return resolved if resolved.is_dir() else None


def _contained_export_path(root: Path, value: object) -> Path | None:
    if not isinstance(value, str) or not value or "\\" in value or ":" in value:
        return None
    relative = PurePosixPath(value)
    if (
        relative.is_absolute()
        or not relative.parts
        or any(part in {"", ".", ".."} for part in relative.parts)
    ):
        return None
    try:
        root = root.resolve()
        resolved = root.joinpath(*relative.parts).resolve(strict=False)
        resolved.relative_to(root)
    except OSError, RuntimeError, ValueError:
        return None
    return resolved


def _verify_exported_media(
    root: Path,
    value: Mapping[str, Any],
    *,
    path_key: str,
    errors: set[str],
) -> tuple[bool, str | None]:
    candidate = _contained_export_path(root, value.get(path_key))
    if candidate is None:
        errors.add("export_media_path_invalid")
        return False, None
    if not candidate.is_file():
        errors.add("export_media_unavailable")
        return False, None
    declared = value.get("sha256")
    if not _is_sha256(declared):
        errors.add("export_media_sha256_invalid")
        return False, None
    declared_size = _nonnegative_int(value.get("bytes"))
    if declared_size is None:
        errors.add("export_media_bytes_invalid")
        return False, None
    actual = _file_sha256_and_size(candidate)
    if actual is None:
        errors.add("export_media_unavailable")
        return False, None
    if actual[0] != declared:
        errors.add("export_media_sha256_mismatch")
        return False, None
    if actual[1] != declared_size:
        errors.add("export_media_bytes_mismatch")
        return False, None
    return True, declared


def _verify_export_records(
    root: Path,
    path: Path | None,
    errors: set[str],
    counters: dict[str, int],
) -> str | None:
    if path is None:
        errors.add("export_records_path_invalid")
        return None
    digest = hashlib.sha256()
    try:
        with path.open("rb") as stream:
            for line in stream:
                digest.update(line)
                if not line.strip():
                    continue
                try:
                    record = json.loads(line.decode("utf-8"))
                except UnicodeDecodeError, json.JSONDecodeError:
                    errors.add("export_records_jsonl_invalid")
                    continue
                if not isinstance(record, Mapping):
                    errors.add("export_records_jsonl_invalid")
                    continue
                counters["recordCount"] += 1
                media_items = record.get("media_manifest") or []
                if not isinstance(media_items, list):
                    errors.add("export_media_metadata_invalid")
                    continue
                for media in media_items:
                    if not isinstance(media, Mapping):
                        errors.add("export_media_metadata_invalid")
                        continue
                    media_valid = False
                    media_sha256: str | None = None
                    if "exportedPath" in media:
                        media_valid, media_sha256 = _verify_exported_media(
                            root,
                            media,
                            path_key="exportedPath",
                            errors=errors,
                        )
                    derived = media.get("derivedVoiceWav")
                    if derived is None:
                        if media_valid:
                            counters["mediaFilesChecked"] += 1
                        continue
                    if not isinstance(derived, Mapping):
                        errors.add("export_media_metadata_invalid")
                        continue
                    derived_valid, _ = _verify_exported_media(
                        root,
                        derived,
                        path_key="path",
                        errors=errors,
                    )
                    relation = derived.get("derivedFromSha256")
                    # File availability and the declared derivation link are
                    # independent: a missing original may still be repairable.
                    declared_source = media_sha256 or media.get("sha256")
                    relation_valid = (
                        _is_sha256(declared_source)
                        and _is_sha256(relation)
                        and relation == declared_source
                    )
                    if not relation_valid:
                        errors.add("export_derived_media_relation_mismatch")
                    if media_valid and derived_valid and relation_valid:
                        counters["mediaFilesChecked"] += 2
    except FileNotFoundError:
        errors.add("export_records_unavailable")
        return None
    except OSError:
        errors.add("export_records_invalid")
        return None
    return "sha256:" + digest.hexdigest()


def _verify_declared_file(
    root: Path,
    *,
    relative_path: str,
    declared_hash: object,
    declared_size: object,
    path_error: str,
    unavailable_error: str,
    hash_error: str,
    size_error: str,
    errors: set[str],
) -> None:
    path = _contained_export_path(root, relative_path)
    if path is None:
        errors.add(path_error)
        return
    actual = _file_sha256_and_size(path)
    if actual is None:
        errors.add(unavailable_error)
        return
    if not _is_sha256(declared_hash) or actual[0] != declared_hash:
        errors.add(hash_error)
    if _nonnegative_int(declared_size) is None or actual[1] != declared_size:
        errors.add(size_error)


def _verify_portable_package(root: Path, manifest: dict | None) -> dict[str, Any]:
    errors: set[str] = set()
    counters = {"recordCount": 0, "mediaFilesChecked": 0}
    kind = manifest.get("format") if manifest else "wechat-direct-reading-package.v1"
    context_name = (
        "messages.json"
        if kind == "wechat-direct-preservation.v1"
        else "conversation.json"
    )
    context = _verification_object(
        _contained_export_path(root, context_name), errors, "export_context"
    )
    declared: dict[str, dict] = {}
    if manifest is not None:
        body = dict(manifest)
        digest = body.pop("manifestSha256", None)
        if digest != _sha256(_canonical_bytes(body)):
            errors.add("export_manifest_sha256_mismatch")
        if not isinstance(manifest.get("files"), list):
            errors.add("export_files_invalid")
        for item in manifest.get("files") or []:
            if not isinstance(item, dict):
                errors.add("export_file_invalid")
                continue
            name = item.get("path")
            if not isinstance(name, str) or name in declared:
                errors.add("export_file_duplicate_or_invalid")
                continue
            declared[name] = item
            _verify_declared_file(
                root,
                relative_path=name,
                declared_hash=item.get("sha256"),
                declared_size=item.get("bytes"),
                path_error="export_file_path_invalid",
                unavailable_error="export_file_unavailable",
                hash_error="export_file_sha256_mismatch",
                size_error="export_file_size_mismatch",
                errors=errors,
            )
        if context_name not in declared or (
            kind == "wechat-direct-reading-package.v1"
            and "ai-context.md" not in declared
        ):
            errors.add("export_required_file_undeclared")
    if context is not None:
        body = dict(context)
        digest = body.pop("manifestSha256", None)
        if not _is_sha256(digest) or digest != _sha256(_canonical_bytes(body)):
            errors.add("export_context_sha256_mismatch")
        if manifest is not None:
            if any(
                manifest.get(k) != context.get(k)
                for k in ("account", "accountIdentityCommitment", "contact")
            ):
                errors.add("export_context_binding_mismatch")
            if manifest.get("contextManifestSha256") != digest:
                errors.add("export_context_manifest_mismatch")
        messages = context.get("messages")
        quotes = context.get("quotedMessages", [])
        if not isinstance(messages, list) or not isinstance(quotes, list):
            errors.add("export_messages_invalid")
            messages, quotes = [], []
        counters["recordCount"] = len(messages)
        if context.get("returnedMessages") != len(messages) or (
            manifest and manifest.get("messageCount") != len(messages)
        ):
            errors.add("export_record_count_mismatch")
        all_messages = messages + quotes
        for message in all_messages:
            if not isinstance(message, dict):
                errors.add("export_message_invalid")
                continue
            for media in message.get("media_manifest") or []:
                if not isinstance(media, dict):
                    errors.add("export_media_invalid")
                    continue
                if media.get("exportedPath"):
                    _verify_exported_media(
                        root, media, errors=errors, path_key="exportedPath"
                    )
                    counters["mediaFilesChecked"] += 1
                    if manifest and media["exportedPath"] not in declared:
                        errors.add("export_media_undeclared")
                    wav = media.get("derivedVoiceWav")
                    if wav:
                        _verify_exported_media(
                            root, wav, errors=errors, path_key="path"
                        )
                        counters["mediaFilesChecked"] += 1
                        if wav.get("derivedFromSha256") != media.get("sha256"):
                            errors.add("export_voice_source_mismatch")
                        if manifest and wav.get("path") not in declared:
                            errors.add("export_media_undeclared")
        if kind == "wechat-direct-preservation.v1" and manifest:
            originals = []
            for item in manifest.get("mediaFiles") or []:
                if not isinstance(item, dict):
                    errors.add("export_media_relation_invalid")
                    continue
                if item.get("path") not in declared or any(
                    item.get(k) != declared.get(item.get("path"), {}).get(k)
                    for k in ("bytes", "sha256")
                ):
                    errors.add("export_media_relation_invalid")
                candidates = [
                    m
                    for m in all_messages
                    if isinstance(m, dict)
                    and m.get("nativeId") == item.get("messageNativeId")
                ]
                if not any(
                    any(
                        x.get("kind") == item.get("kind")
                        and x.get("mediaId") == item.get("mediaId")
                        for x in m.get("media_manifest", [])
                    )
                    for m in candidates
                ):
                    errors.add("export_media_message_mismatch")
                originals.append(item)
                counters["mediaFilesChecked"] += 1
            for item in manifest.get("derivedFiles") or []:
                if not isinstance(item, dict):
                    errors.add("export_media_relation_invalid")
                    continue
                sources = [
                    original
                    for original in originals
                    if original.get("sha256") == item.get("derivedFromSha256")
                    and original.get("messageNativeId") == item.get("messageNativeId")
                    and item.get("path") in original.get("derivedPaths", [])
                ]
                if item.get("path") not in declared or not sources:
                    errors.add("export_voice_source_mismatch")
                if any(
                    item.get(k) != declared.get(item.get("path"), {}).get(k)
                    for k in ("bytes", "sha256")
                ):
                    errors.add("export_media_relation_invalid")
                counters["mediaFilesChecked"] += 1
    return {
        "status": "failed" if errors else "success",
        "format": kind,
        **counters,
        "verificationScope": "declared_files_and_relations"
        if manifest
        else "legacy_conversation_and_declared_media_only",
        "errors": sorted(errors),
    }


def _verify_export_result(output: object) -> dict[str, Any]:
    """Verify one existing v1 export without opening config or source data."""

    root = _canonical_export_root(output)
    if root is not None:
        candidate_path = _contained_export_path(root, "manifest.json")
        try:
            candidate = (
                _read_json(candidate_path) if candidate_path is not None else None
            )
        except ProductError:
            candidate = None
        if candidate and candidate.get("format") in {
            "wechat-direct-reading-package.v1",
            "wechat-direct-preservation.v1",
        }:
            return _verify_portable_package(root, candidate)
        if (
            candidate_path is not None
            and candidate is None
            and not (root / "manifest.json").exists()
            and (root / "conversation.json").is_file()
        ):
            return _verify_portable_package(root, None)
    counters = {"recordCount": 0, "mediaFilesChecked": 0}
    errors: set[str] = set()
    result: dict[str, Any] = {
        "status": "failed",
        "format": "unknown",
        **counters,
        "errors": [],
    }
    if root is None:
        errors.add("export_directory_unavailable")
    else:
        manifest = _verification_object(
            _contained_export_path(root, "manifest.json"),
            errors,
            "export_manifest",
        )
        if manifest is not None:
            format_value = manifest.get("format")
            specifications = {
                "wechat-direct-contact-export.v1": {
                    "stateFormat": "wechat-direct-contact-sync.v1",
                    "recordsPath": "messages.jsonl",
                    "recordsSha256": "messagesSha256",
                    "count": "messageCount",
                },
                "wechat-direct-moments-export.v1": {
                    "stateFormat": "wechat-direct-moments-sync.v1",
                    "recordsPath": "moments.jsonl",
                    "recordsSha256": "momentsSha256",
                    "count": "preservedMomentCount",
                },
            }
            specification = (
                specifications.get(format_value)
                if isinstance(format_value, str)
                else None
            )
            if specification is None:
                errors.add("export_format_unsupported")
            else:
                result["format"] = format_value
                manifest_copy = dict(manifest)
                manifest_hash = manifest_copy.pop("manifestSha256", None)
                if (
                    not _is_sha256(manifest_hash)
                    or _sha256(_canonical_bytes(manifest_copy)) != manifest_hash
                ):
                    errors.add("export_manifest_sha256_mismatch")
                state = _verification_object(
                    _contained_export_path(root, "state.json"),
                    errors,
                    "export_state",
                )
                if state is not None:
                    if state.get("format") != specification["stateFormat"]:
                        errors.add("export_state_format_mismatch")
                    if any(
                        key not in state
                        or key not in manifest
                        or _canonical_bytes(state[key])
                        != _canonical_bytes(manifest[key])
                        for key in (
                            "account",
                            "accountIdentityCommitment",
                            "contact",
                            "sourceFingerprint",
                        )
                    ):
                        errors.add("export_state_binding_mismatch")
                archive_path = manifest.get("archivePath")
                ai_path = manifest.get("aiDefaultPath")
                records_path = manifest.get(
                    "messagesPath"
                    if format_value == "wechat-direct-contact-export.v1"
                    else "momentsPath"
                )
                if (
                    archive_path != "context.md"
                    or ai_path != "ai-context.md"
                    or records_path != specification["recordsPath"]
                ):
                    errors.add("export_layout_invalid")
                _verify_declared_file(
                    root,
                    relative_path="context.md",
                    declared_hash=manifest.get("archiveSha256"),
                    declared_size=manifest.get("archiveBytes"),
                    path_error="export_context_path_invalid",
                    unavailable_error="export_context_unavailable",
                    hash_error="export_context_sha256_mismatch",
                    size_error="export_context_size_mismatch",
                    errors=errors,
                )
                _verify_declared_file(
                    root,
                    relative_path="ai-context.md",
                    declared_hash=manifest.get("aiDefaultSha256"),
                    declared_size=manifest.get("aiDefaultBytes"),
                    path_error="export_ai_context_path_invalid",
                    unavailable_error="export_ai_context_unavailable",
                    hash_error="export_ai_context_sha256_mismatch",
                    size_error="export_ai_context_size_mismatch",
                    errors=errors,
                )
                records_digest = _verify_export_records(
                    root,
                    _contained_export_path(root, specification["recordsPath"]),
                    errors,
                    counters,
                )
                if (
                    records_digest is None
                    or not _is_sha256(manifest.get(specification["recordsSha256"]))
                    or records_digest != manifest.get(specification["recordsSha256"])
                ):
                    errors.add("export_records_sha256_mismatch")
                declared_count = _nonnegative_int(manifest.get(specification["count"]))
                if declared_count is None or declared_count != counters["recordCount"]:
                    errors.add("export_record_count_mismatch")
                if state is not None:
                    state_count = _nonnegative_int(state.get(specification["count"]))
                    if state_count is None or state_count != counters["recordCount"]:
                        errors.add("export_state_count_mismatch")
    result.update(counters)
    result["errors"] = sorted(errors)
    result["status"] = "success" if not errors else "failed"
    return result


def command_verify_export(args: argparse.Namespace) -> int:
    result = _verify_export_result(args.output)
    sys.stdout.buffer.write(_canonical_bytes(result))
    return 0 if result["status"] == "success" else 2


def _verified_archive(output: Path) -> None:
    result = _verify_export_result(output)
    if result["status"] != "success":
        raise ProductError("archive_verification_failed:" + ",".join(result["errors"]))


def _transactional_archive(function):
    @wraps(function)
    def invoke(args):
        existing_archive_reused = False
        if not args.output and function.__name__ == "command_sync_contact":
            output, existing_archive_reused = _resolve_contact_export_path(args)
        else:
            output = (
                Path(args.output)
                if args.output
                else _default_moments_export_path(
                    str(args.account), args.contact,
                    self_requested=bool(getattr(args, "self", False)),
                )
            )
        output = output.absolute()
        stream = SimpleNamespace(buffer=io.BytesIO())
        copied = argparse.Namespace()
        vars(copied).update(vars(args))
        can_probe = function.__name__ in {
            "command_sync_contact",
            "command_sync_moments",
        }

        def probe(_existing: Path) -> dict[str, Any] | None:
            if not (output / "state.json").is_file():
                return None
            probe_args = argparse.Namespace()
            vars(probe_args).update(vars(args))
            probe_args.output = str(output)
            probe_args._fast_path_only = True
            probe_stream = SimpleNamespace(buffer=io.BytesIO())
            try:
                with redirect_stdout(probe_stream):
                    code = function(probe_args)
            except _ArchiveNeedsTransaction:
                return None
            if code not in (0, None):
                raise ProductError("archive_operation_failed")
            try:
                receipt = json.loads(probe_stream.buffer.getvalue())
            except (ValueError, UnicodeError) as exc:
                raise ProductError("archive_result_invalid") from exc
            if receipt.get("noChange") is not True:
                raise ProductError("archive_result_invalid")
            return receipt

        try:
            with archive_transaction(
                output, _verified_archive, probe=probe if can_probe else None
            ) as stage:
                if isinstance(stage, dict):
                    receipt = stage
                    receipt["output"] = str(output)
                    receipt["publication"] = "verified_existing_directory"
                    if existing_archive_reused:
                        receipt["existingArchiveReused"] = True
                    _write_json_atomic(output / "last-run.json", receipt)
                else:
                    copied.output = str(stage)
                    with redirect_stdout(stream):
                        code = function(copied)
                    if code not in (0, None):
                        raise ProductError("archive_operation_failed")
                    try:
                        receipt = json.loads(stream.buffer.getvalue())
                    except (ValueError, UnicodeError) as exc:
                        raise ProductError("archive_result_invalid") from exc
                    receipt["output"] = str(output)
                    receipt["publication"] = "verified_staged_directory"
                    if existing_archive_reused:
                        receipt["existingArchiveReused"] = True
                    _write_json_atomic(stage / "last-run.json", receipt)
            from wechat_live import refresh
            live = refresh(_default_export_root())
            if live["status"] != "not_enabled":
                receipt["liveSnapshot"] = live
            sys.stdout.buffer.write(_canonical_bytes(receipt))
            return 0
        except StorageError as exc:
            raise ProductError(str(exc)) from exc

    return invoke


def command_recover_export(args: argparse.Namespace) -> int:
    try:
        result = recover_archive(Path(args.output), args.action, _verified_archive)
    except StorageError as exc:
        raise ProductError(str(exc)) from exc
    sys.stdout.buffer.write(_canonical_bytes(result))
    return 0


def command_scratch(args: argparse.Namespace) -> int:
    try:
        result = scratch_status(Path(args.root), session=args.session, clean=args.clean)
    except StorageError as exc:
        raise ProductError(str(exc)) from exc
    sys.stdout.buffer.write(_canonical_bytes(result))
    return 0


def _media_extension(payload: bytes, kind: object) -> str:
    if _is_tencent_silk(payload):
        return ".silk"
    signatures = (
        (b"\xff\xd8\xff", ".jpg"),
        (b"\x89PNG\r\n\x1a\n", ".png"),
        (b"GIF87a", ".gif"),
        (b"GIF89a", ".gif"),
        (b"RIFF", ".webp" if payload[8:12] == b"WEBP" else ".wav"),
        (b"ID3", ".mp3"),
        (b"OggS", ".ogg"),
        (b"%PDF-", ".pdf"),
    )
    for signature, extension in signatures:
        if payload.startswith(signature):
            return extension
    if len(payload) >= 12 and payload[4:8] == b"ftyp":
        return ".mp4"
    return ".bin" if str(kind or "") != "voice" else ".audio"


def _local_time_label(value: object) -> tuple[str, str]:
    try:
        timestamp = int(value)
    except TypeError, ValueError, OverflowError:
        return "时间不确定", "??:??:??"
    current = datetime.fromtimestamp(timestamp, LOCAL_TIMEZONE)
    return current.strftime("%Y-%m-%d"), current.strftime("%H:%M:%S")


def _compact_message_text(message: Mapping[str, Any]) -> str:
    content = str(message.get("content") or "").replace("\x00", "").strip()
    if content:
        return content.replace("\r\n", "\n").replace("\r", "\n")
    media = list(message.get("media_manifest") or [])
    if media:
        kinds = "、".join(
            dict.fromkeys(str(item.get("kind") or "媒体") for item in media)
        )
        return f"[{kinds}]"
    gap = message.get("contentGap")
    return "[正文当前不可解析]" if gap else "[无文字正文]"


def _quote_target_map(
    messages: list[Mapping[str, Any]],
) -> dict[str, Mapping[str, Any]]:
    result: dict[str, Mapping[str, Any]] = {}
    for message in messages:
        identity = message.get("nativeId")
        if (
            isinstance(identity, Mapping)
            and str(identity.get("kind") or "") == "server"
            and identity.get("value") is not None
        ):
            result[str(identity["value"])] = message
    return result


def _quote_context_line(
    message: Mapping[str, Any],
    targets: Mapping[str, Mapping[str, Any]],
    *, limit: int | None = None,
) -> str | None:
    if message.get("quoteGap"):
        return "  ↳ 回复：[未能确定被引用消息]"
    quote = message.get("quote")
    if not isinstance(quote, Mapping) or not quote.get("platformMessageId"):
        return None
    target = targets.get(str(quote["platformMessageId"]))
    if target is None:
        return "  ↳ 回复：[被引用消息不在当前本地范围]"
    sender = target.get("sender")
    speaker = (
        str(sender.get("displayName") or "身份未确定")
        if isinstance(sender, Mapping)
        else "身份未确定"
    )
    content = " ".join(_compact_message_text(target).split())
    if len(content) > 240:
        content = content[:239] + "…"
    line = f"  ↳ 回复 {speaker}：{content}"
    media = target.get("media_manifest") or []
    if not media:
        return line
    day, clock = _local_time_label(target.get("createTime"))
    line += f"（{day} {clock}，消息 {quote['platformMessageId']}）"
    for item in media[:limit]:
        path = item.get("exportedPath")
        if (item.get("exportStatus") != "available_local" or not isinstance(path, str)
                or not re.fullmatch(r"media/[a-f0-9]{2}/[a-f0-9]{64}\.\w+", path)):
            line += "\n    引用附件未保存或位置不明"
            continue
        quality = {"thumbnail": "仅缩略图", "standard": "正常图", "original": "原件"}.get(item.get("quality"))
        if not quality:
            quality = "画质未标明" if item.get("kind") in {"image", "video"} else "已导出"
        line += f"\n    引用附件（{quality}） `{path}`"
    if limit is not None and len(media) > limit:
        line += f"\n    另有 {len(media) - limit} 个引用附件，见完整清单"
    return line


def _media_gap_reason(media: Mapping[str, Any]) -> str | None:
    if media.get("exportStatus") == "available_local":
        if media.get("quality") != "thumbnail":
            return None
        return "only_video_thumbnail_local" if media.get("kind") == "video" else "only_thumbnail_local"
    if media.get("exportGap"):
        return str(media["exportGap"])
    if media.get("requiresNetwork"):
        return "remote_not_requested"
    return str(media.get("resolution_gap") or "local_media_unavailable")


def _media_failure_reason(exc: Exception) -> str:
    reason = str(exc)
    return reason if len(reason) < 100 and reason.isascii() and reason.replace("_", "").isalnum() else type(exc).__name__


def _media_context_lines(
    message: Mapping[str, Any], *, limit: int | None = None
) -> list[str]:
    lines: list[str] = []
    labels = {
        "image": "图片",
        "emoji": "表情包",
        "voice": "语音",
        "video": "视频",
        "file": "文件",
    }
    media_items = list(message.get("media_manifest") or [])
    visible_items = media_items if limit is None else media_items[:limit]
    for media in visible_items:
        kind = str(media.get("kind") or "media")
        label = labels.get(kind, "媒体")
        path = media.get("exportedPath")
        derived = media.get("derivedVoiceWav")
        if kind == "voice" and isinstance(derived, Mapping) and derived.get("path"):
            path = derived["path"]
        if path:
            normalized = str(path).replace("\\", "/")
            if kind in {"image", "emoji"}:
                lines.append(f"  ![{label}]({normalized})")
                if int(media.get("frameCount") or 1) > 1:
                    lines.append(
                        f"  [动图，共 {media['frameCount']} 帧；判断动作时需查看连续帧，不能只看首帧。]"
                    )
            elif kind == "voice":
                lines.append(f"  [语音（可播放，按需转写）]({normalized})")
            else:
                lines.append(f"  [{label}]({normalized})")
            if media.get("quality") == "thumbnail":
                lines.append("  [仅保留视频缩略图，缺少可播放原件。]" if kind == "video"
                             else "  [仅保留缩略图，正常图片尚未保留；细节不完整。]")
        else:
            reason = _media_gap_reason(media)
            detail = {
                "remote_not_requested": "本机无可用副本，未请求远端；不代表服务器已过期",
                "image_not_stored_locally": "本机未找到图片；不能区分未下载与已清理",
                "local_wxgf_conversion_unavailable": "本机已有缓存，当前程序尚不能完整解码",
            }.get(reason, "本机缺失或暂不可读，具体原因见媒体清单")
            lines.append(f"  [{label}未保存：{detail}]")
    if limit is not None and len(media_items) > len(visible_items):
        lines.append(
            f"  [本条另有 {len(media_items) - len(visible_items)} 个媒体项；"
            "完整清单见 context.md]"
        )
    return lines


def _contact_ai_context(
    *,
    account: str,
    contact: Mapping[str, Any],
    messages: list[Mapping[str, Any]],
    quote_messages: list[Mapping[str, Any]] | None = None,
    full_archive: bool = False,
    omitted_messages: int = 0,
    scope_note: str | None = None,
) -> str:
    name = str(contact.get("displayName") or contact.get("nickname") or "联系人")
    first = next(
        (item.get("createTime") for item in messages if item.get("createTime")), None
    )
    last = next(
        (
            item.get("createTime")
            for item in reversed(messages)
            if item.get("createTime")
        ),
        None,
    )
    first_date, first_time = _local_time_label(first)
    last_date, last_time = _local_time_label(last)
    lines = [
        f"# 微信对话：{name}",
        "",
        f"账号：{'主号' if account == 'primary' else '副号'}｜消息：{len(messages)}｜可见范围：{first_date} {first_time} — {last_date} {last_time}",
        scope_note
        or (
            "这是全量本地档案；不要整份送入模型。日常先读 ai-context.md，"
            "需要更早内容时只搜索并读取本文件的命中附近。"
            if full_archive
            else (
                f"这是给 AI 的最近小上下文；为控制注意力已省略更早 {omitted_messages} 条。"
                "需要更早内容时只搜索 context.md 的命中附近。"
            )
        ),
        "",
    ]
    targets = _quote_target_map(quote_messages or messages)
    current_day: str | None = None
    for message in messages:
        day, clock = _local_time_label(message.get("createTime"))
        if day != current_day:
            lines.extend((f"## {day}", ""))
            current_day = day
        sender = message.get("sender")
        speaker = (
            str(sender.get("displayName") or "身份未确定")
            if isinstance(sender, Mapping)
            else str(message.get("senderRole") or "身份未确定")
        )
        content = _compact_message_text(message)
        if not full_archive and len(content) > MAX_AI_ITEM_CHARS:
            content = (
                content[:MAX_AI_ITEM_CHARS]
                + "\n[本条正文为控制注意力已截断；完整内容见 context.md]"
            )
        if "\n" in content:
            lines.append(f"[{clock}] {speaker}：")
            lines.extend(content.splitlines())
        else:
            lines.append(f"[{clock}] {speaker}：{content}")
        media_limit = None if full_archive else MAX_AI_MEDIA_OCCURRENCES_PER_MESSAGE
        quote_line = _quote_context_line(message, targets, limit=media_limit)
        if quote_line:
            lines.append(quote_line)
        lines.extend(_media_context_lines(message, limit=media_limit))
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _bounded_contact_ai_context(
    *,
    account: str,
    contact: Mapping[str, Any],
    messages: list[Mapping[str, Any]],
    scope_note: str | None = None,
    quote_messages: list[Mapping[str, Any]] | None = None,
) -> tuple[str, int]:
    window = list(messages[-DEFAULT_AI_CONTEXT_MESSAGES:])
    while True:
        rendered = _contact_ai_context(
            account=account,
            contact=contact,
            messages=window,
            quote_messages=quote_messages or messages,
            omitted_messages=max(0, len(messages) - len(window)),
            scope_note=scope_note,
        )
        if len(rendered.encode("utf-8")) <= MAX_AI_CONTEXT_BYTES or not window:
            return rendered, len(window)
        window = window[1:]


def _message_export_key(message: Mapping[str, Any]) -> str:
    identity = message.get("nativeId")
    if isinstance(identity, Mapping) and identity.get("kind") and identity.get("value"):
        if str(identity["kind"]) == "server":
            return "server:" + str(identity["value"])
        if message.get("shardLocalIdentity"):
            return "local:" + str(message["shardLocalIdentity"])
        local_basis = "\0".join(
            (
                str(identity["value"]),
                str(message.get("createTime") or ""),
                str(message.get("sortSeq") or ""),
                str(message.get("senderUsername") or ""),
            )
        )
        return "local:" + hashlib.sha256(local_basis.encode("utf-8")).hexdigest()
    return "sha256:" + hashlib.sha256(_canonical_bytes(message)).hexdigest()


def _remap_legacy_local_sender_keys(
    merged: dict[str, dict[str, Any]],
    candidates: list[dict[str, Any]],
) -> None:
    """Match old local-only records without using their incorrect sender names."""

    def local_basis(message: Mapping[str, Any]) -> tuple[str, str, str] | None:
        identity = message.get("nativeId") or {}
        if identity.get("kind") != "local" or not identity.get("value"):
            return None
        return (
            str(identity["value"]),
            str(message.get("createTime")),
            str(message.get("sortSeq")),
        )

    old_keys: dict[tuple[str, str, str], list[str]] = {}
    new_keys: dict[tuple[str, str, str], list[str]] = {}
    for key, message in merged.items():
        basis = local_basis(message)
        if (
            basis is not None
            and message.get("senderIdentityVersion") != SENDER_IDENTITY_VERSION
        ):
            old_keys.setdefault(basis, []).append(key)
    for message in candidates:
        basis = local_basis(message)
        if basis is not None:
            new_keys.setdefault(basis, []).append(_message_export_key(message))
    for basis in old_keys.keys() & new_keys.keys():
        if len(old_keys[basis]) != 1 or len(new_keys[basis]) != 1:
            raise ProductError("sync_local_message_identity_ambiguous")
        previous_key, current_key = old_keys[basis][0], new_keys[basis][0]
        if previous_key != current_key:
            if current_key in merged:
                raise ProductError("sync_local_message_identity_ambiguous")
            merged[current_key] = merged.pop(previous_key)


def _promote_local_text_keys(
    merged: dict[str, dict[str, Any]], candidates: list[dict[str, Any]], catalog: str
) -> None:
    # A retained row may predate the latest source catalog in state.json.
    pending = {
        row["localId"]: key for key, row in merged.items()
        if key.startswith("local:") and row.get("localId") and row.get("messageSourceCatalogSha256") == catalog
    }
    if not pending:
        return
    counts = Counter(row.get("localId") for rows in (merged.values(), candidates) for row in rows)
    for row in candidates:
        local_id = row.get("localId")
        if local_id not in pending or counts[local_id] != 2:
            continue
        key = _message_export_key(row)
        if not key.startswith("server:") or key in merged:
            continue
        old = merged[pending[local_id]]
        if "shardLocalIdentity" in row and row["shardLocalIdentity"] != old.get("shardLocalIdentity"):
            continue
        if old.get("media_manifest") or row.get("media_manifest") or row.get("type") != "text":
            continue
        if not (row.get("content") and row.get("createTime") and row.get("sortSeq") is not None
                and row.get("senderUsername") and row.get("senderRole") in {"self", "other"}):
            continue
        if all(row.get(k) == old.get(k) for k in (
                "senderIdentityVersion", "senderUsername", "senderRole", "direction", "createTime",
                "sortSeq", "type", "localType", "content", "quote", "quoteGap")):
            merged[key] = merged.pop(pending[local_id])


def _ordered_messages(values: Mapping[str, Mapping[str, Any]]) -> list[dict[str, Any]]:
    return [
        dict(item)
        for _, item in sorted(
            values.items(),
            key=lambda pair: (
                pair[1].get("createTime") is None,
                int(pair[1].get("createTime") or 0),
                int(pair[1].get("sortSeq") or 0),
                pair[0],
            ),
        )
    ]


def _default_contact_export_path(account: str, native_id: str) -> Path:
    identity = hashlib.sha256(native_id.encode("utf-8")).hexdigest()[:16]
    return _default_export_root() / "contacts" / account / ("contact-" + identity)


def _resolve_contact_export_path(args: argparse.Namespace) -> tuple[Path, bool]:
    config_path = _resolve_config_path(getattr(args, "config", None))
    label, reader, contact = _resolve_contact(
        _read_config(config_path), account=args.account, query=args.contact,
        cutoff_s=int(time.time()), chat_type=getattr(args, "chat_type", None),
        aliases_path=_aliases_path(config_path),
    )
    reader.close()
    native_id = str(contact["nativeId"])
    output = _default_contact_export_path(label, native_id)
    if output.exists():
        return output, False
    candidates = []
    legacy_roots = (output.parent, output.parent.parent / "auto")
    for path in sorted(path for root in legacy_roots for path in root.glob("*/manifest.json")):
        try:
            manifest = _read_json(path) or {}
        except (ProductError, UnicodeError):
            continue
        count = _nonnegative_int(manifest.get("messageCount"))
        if (
            manifest.get("format") == "wechat-direct-contact-export.v1"
            and manifest.get("account") == label
            and isinstance(manifest.get("contact"), Mapping)
            and manifest["contact"].get("nativeId") == native_id
            and (path.parent / "state.json").is_file()
            and count is not None
        ):
            candidates.append((count, path.parent))
    if candidates:
        return max(candidates, key=lambda item: item[0])[1], True
    return output, False


def _sync_message_media(
    reader: DirectWeChatReader,
    message: Mapping[str, Any],
    output: Path,
    *,
    allow_remote: bool = False,
    previous: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, int]]:
    result = dict(message)
    projected_media: list[dict[str, Any]] = []
    counters = {
        "mediaOccurrences": 0,
        "mediaCopied": 0,
        "mediaReused": 0,
        "mediaBytes": 0,
        "mediaUnavailable": 0,
        "voiceWavCreated": 0,
    }
    # Only sync-contact passes a record from the already verified archive.
    # A correction or withdrawal must not inherit the previous attachment.
    archived = {}
    if previous and all(
        previous.get(field) == message.get(field)
        for field in ("nativeId", "createTime", "type", "localType", "content", "quote")
    ):
        archived = {
            (item.get("kind"), item.get("mediaId"), item["locator"]): item
            for item in previous.get("media_manifest") or []
            if item.get("locator") and item.get("exportedPath")
            and item.get("exportStatus") == "available_local"
        }

    def reuse_saved(saved):
        if not saved:
            return False
        projected_media.append(saved)
        counters["mediaReused"] += 1
        return True

    for source_media in message.get("media_manifest") or []:
        media = dict(source_media)
        counters["mediaOccurrences"] += 1
        locator = media.get("locator")
        saved = archived.get((media.get("kind"), media.get("mediaId"), locator)) if archived else None
        can_materialize = media.get("materializable") and (
            allow_remote or not media.get("requiresNetwork")
        )
        if not locator or not (media.get("openable") or can_materialize):
            if reuse_saved(saved):
                continue
            counters["mediaUnavailable"] += 1
            projected_media.append(media)
            continue
        try:
            payload = (
                reader.open_locator(str(locator), allow_remote=True)
                if allow_remote and media.get("materializable")
                else reader.open_locator(str(locator))
            )
            if hasattr(reader, "resolve_locator"):
                resolved = reader.resolve_locator(str(locator))
                for field in (
                    "fileName",
                    "mimeType",
                    "quality",
                    "materializationSource",
                ):
                    if resolved.get(field) is not None:
                        media[field] = resolved[field]
            if media.get("kind") in {"image", "emoji"}:
                from PIL import Image

                with Image.open(io.BytesIO(payload)) as visual:
                    media.update(
                        width=visual.width,
                        height=visual.height,
                        frameCount=getattr(visual, "n_frames", 1),
                    )
        except Exception as exc:
            if reuse_saved(saved):
                continue
            counters["mediaUnavailable"] += 1
            media["exportStatus"] = "open_failed"
            media["exportGap"] = _media_failure_reason(exc)
            projected_media.append(media)
            continue
        if saved and (
            (media.get("quality") == "thumbnail" and saved.get("quality") != "thumbnail")
            or (media.get("quality") == "standard" and saved.get("quality") == "original")
        ):
            reuse_saved(saved)
            continue
        digest = hashlib.sha256(payload).hexdigest()
        extension = _media_extension(payload, media.get("kind"))
        if extension == ".bin" and media.get("kind") == "file":
            filename = str(media.get("fileName") or "").replace("\\", "/")
            declared_extension = PurePosixPath(filename).suffix
            if (
                declared_extension
                and len(declared_extension) <= 20
                and declared_extension[1:].isalnum()
            ):
                extension = declared_extension.lower()
        relative = Path("media") / digest[:2] / (digest + extension)
        target = output / relative
        if target.is_file():
            if hashlib.sha256(target.read_bytes()).hexdigest() != digest:
                raise ProductError("sync_media_hash_conflict")
            counters["mediaReused"] += 1
        else:
            _write_bytes_atomic(target, payload)
            counters["mediaCopied"] += 1
            counters["mediaBytes"] += len(payload)
        media.update(
            {
                "exportStatus": "available_local",
                "openable": True,
                "open_status": "openable",
                "processing_state": "available",
                "exportedPath": relative.as_posix(),
                "bytes": len(payload),
                "sha256": "sha256:" + digest,
                "mimeType": media.get("mimeType")
                or mimetypes.guess_type(relative.as_posix())[0]
                or "application/octet-stream",
            }
        )
        media.pop("materializable", None)
        media.pop("requiresNetwork", None)
        media.pop("resolution_gap", None)
        media.pop("exportGap", None)
        if media.get("kind") == "voice" and _is_tencent_silk(payload):
            wav_relative = Path("media") / digest[:2] / (digest + ".wav")
            wav_target = output / wav_relative
            if not wav_target.is_file():
                temporary = wav_target.with_name(wav_target.name + ".incomplete")
                wav_target.parent.mkdir(parents=True, exist_ok=True)
                if temporary.exists():
                    media["voiceWavGap"] = "voice_decode_output_already_exists"
                else:
                    try:
                        _decode_voice_file(target, temporary)
                        temporary.replace(wav_target)
                    except ProductError as exc:
                        media["voiceWavGap"] = str(exc)
                        temporary.unlink(missing_ok=True)
                    else:
                        counters["voiceWavCreated"] += 1
            if wav_target.is_file():
                media.pop("voiceWavGap", None)
                wav = wav_target.read_bytes()
                media["derivedVoiceWav"] = {
                    "path": wav_relative.as_posix(),
                    "bytes": len(wav),
                    "sha256": _sha256(wav),
                    "derivedFromSha256": "sha256:" + digest,
                }
        projected_media.append(media)
    if projected_media:
        result["media_manifest"] = projected_media
    return result, counters


def _sync_lock(output: Path) -> Path:
    output.mkdir(parents=True, exist_ok=True)
    lock = output / ".sync.lock"
    try:
        with lock.open("x", encoding="utf-8") as stream:
            stream.write(str(os.getpid()))
    except FileExistsError as exc:
        raise ProductError("sync_already_running_or_stale_lock") from exc
    return lock


def _verify_contact_fast_path_archive(
    output: Path,
    manifest: Mapping[str, Any],
    state: Mapping[str, Any],
) -> None:
    """Validate committed contact-export bindings before an incremental refresh.

    Any drift fails precisely.  The command cannot prove that differing bytes
    are disposable generated residue, so it must not overwrite them silently.
    """

    if (
        manifest.get("format") != "wechat-direct-contact-export.v1"
        or state.get("format") != "wechat-direct-contact-sync.v1"
    ):
        raise ProductError("sync_manifest_invalid")

    manifest_copy = dict(manifest)
    manifest_hash = manifest_copy.pop("manifestSha256", None)
    if (
        not _is_sha256(manifest_hash)
        or _sha256(_canonical_bytes(manifest_copy)) != manifest_hash
    ):
        raise ProductError("sync_manifest_sha256_mismatch")

    if any(
        key not in state
        or key not in manifest
        or _canonical_bytes(state[key]) != _canonical_bytes(manifest[key])
        for key in (
            "account",
            "accountIdentityCommitment",
            "contact",
            "sourceFingerprint",
        )
    ):
        raise ProductError("sync_manifest_state_mismatch")

    if (
        manifest.get("archivePath") != "context.md"
        or manifest.get("aiDefaultPath") != "ai-context.md"
        or manifest.get("messagesPath") != "messages.jsonl"
    ):
        raise ProductError("sync_manifest_layout_mismatch")

    manifest_count = _nonnegative_int(manifest.get("messageCount"))
    state_count = _nonnegative_int(state.get("messageCount"))
    if manifest_count is None or state_count is None or manifest_count != state_count:
        raise ProductError("sync_manifest_state_mismatch")

    records_path = output / "messages.jsonl"
    records_file = _file_sha256_and_size(records_path)
    if records_file is None:
        raise ProductError("sync_records_unavailable")
    records_hash = manifest.get("messagesSha256")
    if not _is_sha256(records_hash) or records_file[0] != records_hash:
        raise ProductError("sync_records_sha256_mismatch")
    if len(_read_jsonl(records_path)) != manifest_count:
        raise ProductError("sync_records_count_mismatch")
    media_errors: set[str] = set()
    _verify_export_records(
        output,
        records_path,
        media_errors,
        {"recordCount": 0, "mediaFilesChecked": 0},
    )
    if media_errors:
        raise ProductError(sorted(media_errors)[0])

    for relative_path, hash_key, size_key, error_prefix in (
        ("context.md", "archiveSha256", "archiveBytes", "sync_context"),
        (
            "ai-context.md",
            "aiDefaultSha256",
            "aiDefaultBytes",
            "sync_ai_context",
        ),
    ):
        declared_hash = manifest.get(hash_key)
        declared_size = _nonnegative_int(manifest.get(size_key))
        if not _is_sha256(declared_hash) or declared_size is None:
            raise ProductError("sync_manifest_invalid")
        actual = _file_sha256_and_size(output / relative_path)
        if actual is None:
            raise ProductError(error_prefix + "_unavailable")
        if actual[0] != declared_hash:
            raise ProductError(error_prefix + "_sha256_mismatch")
        if actual[1] != declared_size:
            raise ProductError(error_prefix + "_size_mismatch")


@_transactional_archive
def command_sync_contact(args: argparse.Namespace) -> int:
    started = time.perf_counter()
    cutoff_s = int(time.time())
    if getattr(args, "since", None) or getattr(args, "until", None):
        raise ProductError("sync_contact_first_run_must_be_full")
    if not 0 <= int(args.overlap_seconds) <= 31 * 86_400:
        raise ProductError("sync_overlap_seconds_invalid")
    config = _read_config(_resolve_config_path(getattr(args, "config", None)))
    aliases_path = _aliases_path(_resolve_config_path(getattr(args, "config", None)))
    aliases = _read_aliases(aliases_path)
    output = Path(args.output).resolve()
    if output.exists() and not output.is_dir():
        raise ProductError("sync_output_is_not_directory")
    state_path = output / "state.json"
    records_path = output / "messages.jsonl"
    context_path = output / "context.md"
    ai_context_path = output / "ai-context.md"
    existing_state = _read_json(state_path)
    if existing_state is None and output.exists() and any(output.iterdir()):
        raise ProductError("sync_output_not_initialized")
    if existing_state is None:
        label, reader, contact = _resolve_contact(
            config,
            account=args.account,
            query=args.contact,
            cutoff_s=cutoff_s,
            chat_type=getattr(args, "chat_type", None),
            aliases_path=aliases_path,
        )
    else:
        label = str(existing_state.get("account") or "")
        if label not in ACCOUNT_LABELS or args.account not in ("auto", label):
            raise ProductError("sync_identity_mismatch")
        reader = _reader(_account_config(config, label), cutoff_s)
        stored_contact = existing_state.get("contact")
        if not isinstance(stored_contact, Mapping):
            reader.close()
            raise ProductError("sync_state_invalid")
        contact = dict(stored_contact)
        if any(
            entry["account"] == label
            and _loose_name(entry["name"]) == _loose_name(args.contact)
            and (not getattr(args, "chat_type", None) or entry["chatType"] == args.chat_type)
            for entry in aliases
        ):
            reader.close()
            label, reader, contact = _resolve_contact(
                config, account=label, query=args.contact, cutoff_s=cutoff_s,
                chat_type=getattr(args, "chat_type", None), aliases_path=aliases_path,
            )
            if str(contact.get("nativeId")) != str(existing_state.get("contactNativeId")):
                reader.close()
                raise ProductError("sync_identity_mismatch")
        elif _normalize_name(args.contact) not in _contact_match_fields(contact):
            reader.close()
            raise ProductError("sync_identity_mismatch")
    lock: Path | None = None
    try:
        lock = _sync_lock(output)
        commitment = "sha256:" + reader.account_identity_commitment
        raw_contact_native_id = (
            existing_state.get("contactNativeId")
            if existing_state is not None
            else contact.get("nativeId")
        )
        contact_native_id = str(raw_contact_native_id or "")
        if not contact_native_id:
            raise ProductError("sync_state_invalid")
        source_fingerprint = reader.contact_source_fingerprint(contact_native_id)
        if existing_state is not None:
            if (
                existing_state.get("format") != "wechat-direct-contact-sync.v1"
                or existing_state.get("account") != label
                or existing_state.get("accountIdentityCommitment") != commitment
                or existing_state.get("contactNativeId") != contact_native_id
            ):
                raise ProductError("sync_identity_mismatch")
            mode = (
                "full_reconcile"
                if getattr(args, "full_reconcile", False)
                else "incremental"
            )
            manifest_path = output / "manifest.json"
            state_has_legacy_senders = (
                existing_state.get("senderIdentityVersion") != SENDER_IDENTITY_VERSION
            )
            try:
                manifest = _read_json(manifest_path)
            except ProductError as exc:
                raise ProductError("sync_manifest_invalid") from exc
            if manifest is None:
                raise ProductError("sync_manifest_invalid")
            legacy_senders = state_has_legacy_senders or (
                manifest.get("senderIdentityVersion") != SENDER_IDENTITY_VERSION
            )
            # Full recheck is not permission to trust damaged old records or to
            # recertify their stored hashes. Recovery uses a separate destination.
            _verify_contact_fast_path_archive(output, manifest, existing_state)
            if legacy_senders and mode != "full_reconcile":
                mode = "sender_identity_reconcile"
            prior_sort = existing_state.get("sortSeqWatermark")
            prior_time = int(existing_state.get("lastCreateTimeS") or 0)
            replay_floor = existing_state.get("sortSeqReplayFloor")
            source_catalog_unchanged = existing_state.get(
                "messageSourceCatalogSha256"
            ) == source_fingerprint.get("messageSourceCatalogSha256")
            if mode in {"full_reconcile", "sender_identity_reconcile"}:
                since_s = None
                fetch_sort_cursor = None
            elif (
                replay_floor is not None
                and bool(existing_state.get("sortCursorEligible"))
                and source_catalog_unchanged
                and int(source_fingerprint.get("messageSourceCount") or 0) == 1
            ):
                since_s = None
                fetch_sort_cursor = max(0, int(replay_floor) - 1)
            else:
                since_s = max(0, prior_time - int(args.overlap_seconds))
                fetch_sort_cursor = None
        else:
            mode = "full"
            manifest = None
            prior_sort = None
            fetch_sort_cursor = None
            source_catalog_unchanged = False
            since_s = None
        if (
            existing_state is not None
            and mode == "incremental"
            and existing_state.get("sourceFingerprint")
            == source_fingerprint.get("sha256")
        ):
            verified_fingerprint = reader.contact_source_fingerprint(contact_native_id)
            if verified_fingerprint.get("sha256") != source_fingerprint.get("sha256"):
                source_fingerprint = verified_fingerprint
            else:
                if manifest is None:
                    raise ProductError("sync_manifest_invalid")
                receipt = {
                    "status": "success",
                    "mode": "incremental",
                    "noChange": True,
                    "sourceMetadataFastPath": True,
                    "senderIdentityVersion": SENDER_IDENTITY_VERSION,
                    "senderIdentityUnrecheckedRetainedCount": int(
                        manifest.get("senderIdentityUnrecheckedRetainedCount") or 0
                    ),
                    "account": label,
                    "accountIdentityCommitment": commitment,
                    "contact": contact,
                    "output": os.fspath(output),
                    "elapsedMs": round((time.perf_counter() - started) * 1000, 3),
                    "sourceCandidateMessages": 0,
                    "newMessages": 0,
                    "updatedMessages": 0,
                    "totalMessages": int(existing_state.get("messageCount") or 0),
                    "aiDefaultPath": "ai-context.md",
                    "aiDefaultBytes": int(manifest.get("aiDefaultBytes") or 0),
                    "mediaOccurrences": 0,
                    "mediaCopied": 0,
                    "mediaReused": 0,
                    "mediaBytes": 0,
                    "mediaUnavailable": 0,
                    "voiceWavCreated": 0,
                    "senderRoleCounts": manifest.get("senderRoleCounts"),
                    "unknownSenderCount": int(manifest.get("unknownSenderCount") or 0),
                    "unlabeledGroupMemberCount": int(
                        manifest.get("unlabeledGroupMemberCount") or 0
                    ),
                    "unavailableMediaCount": int(
                        manifest.get("unavailableMediaCount") or 0
                    ),
                    "sourceFingerprint": source_fingerprint.get("sha256"),
                    "sourceFingerprintFiles": source_fingerprint.get("fileCount"),
                    "manifestSha256": manifest.get("manifestSha256"),
                    "historicalMutationCoverage": manifest.get(
                        "historicalMutationCoverage"
                    ),
                    "incrementalCursorMode": manifest.get("incrementalCursorMode"),
                    "undatedIncrementalCoverage": manifest.get(
                        "undatedIncrementalCoverage"
                    ),
                    "historicalMediaRefreshCoverage": manifest.get(
                        "historicalMediaRefreshCoverage"
                    ),
                }
                if not getattr(args, "_fast_path_only", False):
                    _write_json_atomic(output / "last-run.json", receipt)
                sys.stdout.buffer.write(_canonical_bytes(receipt))
                return 0
        if getattr(args, "_fast_path_only", False):
            raise _ArchiveNeedsTransaction()
        end_s = cutoff_s
        if since_s is not None and since_s > end_s:
            raise ProductError("time_window_reversed")
        contact_directory = _contact_directory(reader, contact_native_id)
        refreshed = next(
            (
                item
                for item in contact_directory
                if str(item.get("nativeId")) == contact_native_id
            ),
            None,
        )
        if refreshed is not None:
            resolution = contact.get("resolution")
            contact = dict(refreshed)
            if resolution:
                contact["resolution"] = resolution
        fetched = reader.fetch_messages(
            contact_native_id,
            since_s=since_s,
            end_s=end_s,
            since_sort_seq=fetch_sort_cursor,
            limit=None,
            exact_media_lookup=True,
        )
        if reader.contact_source_fingerprint(contact_native_id).get(
            "sha256"
        ) != source_fingerprint.get("sha256"):
            raise ProductError("source_changed_during_sync_retry")
        contacts = {str(item["nativeId"]): item for item in contact_directory}
        catalog = source_fingerprint.get("messageSourceCatalogSha256")
        single_source = source_fingerprint.get("messageSourceCount") == 1 and _is_sha256(catalog)
        candidates = [
            _message_receipt(
                dict(item, messageSourceCatalogSha256=catalog)
                if single_source and item.get("shardLocalIdentity") and item.get("type") == "text"
                and item.get("serverId") in (None, 0, "0") else item,
                contacts=contacts,
                selected_contact=contact,
                account=label,
            )
            for item in fetched.get("messages") or []
        ]
        existing_rows = _read_jsonl(records_path)
        merged = {_message_export_key(item): item for item in existing_rows}
        _remap_legacy_local_sender_keys(merged, candidates)
        if single_source:
            _promote_local_text_keys(merged, candidates, catalog)
        new_count = 0
        updated_count = 0
        media_totals = {
            "mediaOccurrences": 0,
            "mediaCopied": 0,
            "mediaReused": 0,
            "mediaBytes": 0,
            "mediaUnavailable": 0,
            "voiceWavCreated": 0,
        }
        for candidate in candidates:
            key = _message_export_key(candidate)
            previous = merged.get(key)
            needs_media_retry = previous is not None and any(
                (media.get("openable") or media.get("materializable"))
                and (
                    media.get("exportStatus") != "available_local"
                    or (
                        media.get("kind") == "voice"
                        and not media.get("derivedVoiceWav")
                    )
                )
                for media in previous.get("media_manifest") or []
            )
            if (
                mode not in {"full_reconcile", "sender_identity_reconcile"}
                and previous is not None
                and previous.get("messageSha256") == candidate.get("messageSha256")
                and not needs_media_retry
            ):
                continue
            projected, media_counts = _sync_message_media(reader, candidate, output, previous=previous)
            for name, value in media_counts.items():
                media_totals[name] += value
            if previous is None:
                new_count += 1
            else:
                updated_count += 1
            merged[key] = projected
        for previous in merged.values():
            if previous.get(
                "senderIdentityVersion"
            ) != SENDER_IDENTITY_VERSION and not previous.get(
                "senderIdentityRecheckGap"
            ):
                # Preserve the archived body and old attribution as evidence;
                # an unavailable source cannot certify that old attribution.
                previous["previousSenderAttribution"] = {
                    key: previous.get(key)
                    for key in (
                        "senderRole",
                        "senderUsername",
                        "direction",
                        "isSend",
                        "sender",
                    )
                }
                previous.pop("senderUsername", None)
                if previous.get("serverId") is not None:
                    previous["serverId"] = str(previous["serverId"])
                previous.update(senderRole="unknown", direction="unknown", isSend=None)
                previous["sender"] = {
                    "role": "unknown",
                    "nativeId": None,
                    "displayName": "身份未重核",
                }
                previous["senderIdentityRecheckGap"] = "source_message_unavailable"
                previous["messageSha256"] = _sha256(
                    _canonical_bytes(
                        {
                            key: value
                            for key, value in previous.items()
                            if key
                            not in {"nativeId", "messageSha256", "sender", "_pageKey"}
                        }
                    )
                )
                updated_count += 1
        ordered = _ordered_messages(merged)
        unrechecked_senders = sum(
            bool(item.get("senderIdentityRecheckGap")) for item in ordered
        )
        metadata_changed = existing_state is not None and existing_state.get(
            "contact"
        ) != _safe_contact(contact, label)
        changed = (
            existing_state is None
            or new_count > 0
            or updated_count > 0
            or metadata_changed
            or not records_path.is_file()
            or not context_path.is_file()
            or not ai_context_path.is_file()
        )
        ai_context, ai_message_count = _bounded_contact_ai_context(
            account=label,
            contact=contact,
            messages=ordered,
        )
        if changed:
            _write_jsonl_atomic(records_path, ordered)
            _write_text_atomic(
                context_path,
                _contact_ai_context(
                    account=label,
                    contact=contact,
                    messages=ordered,
                    full_archive=True,
                ),
            )
            _write_text_atomic(ai_context_path, ai_context)
        sort_values = [
            int(item["sortSeq"]) for item in ordered if item.get("sortSeq") is not None
        ]
        time_values = [
            int(item["createTime"])
            for item in ordered
            if item.get("createTime") is not None
        ]
        overlap_start = max(time_values, default=0) - int(args.overlap_seconds)
        replay_sort_values = [
            int(item["sortSeq"])
            for item in ordered
            if item.get("sortSeq") is not None
            and (
                item.get("createTime") is None
                or int(item.get("createTime") or 0) >= overlap_start
            )
        ]
        sort_cursor_eligible = int(
            source_fingerprint.get("messageSourceCount") or 0
        ) == 1 and (
            mode in {"full", "full_reconcile", "sender_identity_reconcile"}
            or (
                bool(existing_state and existing_state.get("sortCursorEligible"))
                and source_catalog_unchanged
            )
        )
        unknown_senders = sum(
            1 for item in ordered if item.get("senderRole") == "unknown"
        )
        sender_role_counts = _sender_role_counts(ordered)
        unlabeled_group_members = sum(
            1
            for item in ordered
            if isinstance(item.get("sender"), Mapping)
            and item["sender"].get("labelGap") is not None
        )
        unavailable_media = sum(
            1
            for item in ordered
            for media in item.get("media_manifest") or []
            if media.get("exportStatus") != "available_local"
        )
        state = {
            "format": "wechat-direct-contact-sync.v1",
            "senderIdentityVersion": SENDER_IDENTITY_VERSION,
            "senderIdentityUnrecheckedRetainedCount": unrechecked_senders,
            "account": label,
            "accountIdentityCommitment": commitment,
            "contactNativeId": contact_native_id,
            "contact": _safe_contact(contact, label),
            "lastSourceSnapshotCutoffS": cutoff_s,
            "lastRequestedUntilS": end_s,
            "lastCreateTimeS": max(time_values, default=0),
            "sortSeqWatermark": max(sort_values, default=prior_sort),
            "sortSeqReplayFloor": min(
                replay_sort_values,
                default=max(sort_values, default=prior_sort),
            ),
            "messageCount": len(ordered),
            "overlapSeconds": int(args.overlap_seconds),
            "sourceFingerprint": source_fingerprint.get("sha256"),
            "messageSourceCount": int(
                source_fingerprint.get("messageSourceCount") or 0
            ),
            "messageSourceCatalogSha256": source_fingerprint.get(
                "messageSourceCatalogSha256"
            ),
            "sortCursorEligible": sort_cursor_eligible,
        }
        messages_sha = _sha256(records_path.read_bytes())
        context_bytes = context_path.read_bytes()
        ai_context_bytes = ai_context_path.read_bytes()
        manifest = {
            "format": "wechat-direct-contact-export.v1",
            "completedAt": datetime.now(LOCAL_TIMEZONE).isoformat(),
            "senderIdentityVersion": SENDER_IDENTITY_VERSION,
            "senderIdentityUnrecheckedRetainedCount": unrechecked_senders,
            "account": label,
            "accountIdentityCommitment": commitment,
            "contact": _safe_contact(contact, label),
            "historyScope": "full_local_history_then_indexed_cursor_overlap_increment",
            "historicalMutationCoverage": (
                "sender_identity_reconcile_current_local_history"
                if mode == "sender_identity_reconcile"
                else "explicit_full_reconcile"
                if mode == "full_reconcile"
                else "first_full_snapshot"
                if mode == "full"
                else "recent_cursor_overlap_only"
                if sort_cursor_eligible
                else "recent_time_overlap_cursor_unavailable"
            ),
            "incrementalCursorMode": (
                "single_source_indexed_sort_seq"
                if sort_cursor_eligible
                else "bounded_create_time_overlap_requires_full_reconcile_for_cursor_reset"
            ),
            "undatedIncrementalCoverage": (
                "included_by_single_source_sort_cursor"
                if sort_cursor_eligible
                else "first_full_or_explicit_full_reconcile_only"
            ),
            "historicalMediaRefreshCoverage": (
                "increment_window_or_explicit_full_reconcile"
            ),
            "messageCount": len(ordered),
            "senderRoleCounts": sender_role_counts,
            "aiDefaultPath": "ai-context.md",
            "aiDefaultBytes": len(ai_context_bytes),
            "aiDefaultSha256": _sha256(ai_context_bytes),
            "aiDefaultMessageCount": ai_message_count,
            "archivePath": "context.md",
            "archiveBytes": len(context_bytes),
            "archiveSha256": _sha256(context_bytes),
            "messagesPath": "messages.jsonl",
            "messagesSha256": messages_sha,
            "lastCreateTimeS": state["lastCreateTimeS"],
            "unknownSenderCount": unknown_senders,
            "unlabeledGroupMemberCount": unlabeled_group_members,
            "unavailableMediaCount": unavailable_media,
            "mediaGapCounts": dict(Counter(reason for item in ordered for media in item.get("media_manifest", [])
                if (reason := _media_gap_reason(media)))),
            "sourceFingerprint": source_fingerprint.get("sha256"),
            "sourceFingerprintFiles": source_fingerprint.get("fileCount"),
        }
        manifest["manifestSha256"] = _sha256(_canonical_bytes(manifest))
        _write_json_atomic(output / "manifest.json", manifest)
        _write_json_atomic(state_path, state)
        elapsed_ms = round((time.perf_counter() - started) * 1000, 3)
        receipt = {
            "status": "success",
            "mode": mode,
            "noChange": not changed,
            "senderIdentityVersion": SENDER_IDENTITY_VERSION,
            "senderIdentityUnrecheckedRetainedCount": unrechecked_senders,
            "account": label,
            "accountIdentityCommitment": commitment,
            "contact": _safe_contact(contact, label),
            "output": os.fspath(output),
            "elapsedMs": elapsed_ms,
            "sourceCandidateMessages": len(candidates),
            "newMessages": new_count,
            "updatedMessages": updated_count,
            "totalMessages": len(ordered),
            "aiDefaultPath": "ai-context.md",
            "aiDefaultBytes": len(ai_context_bytes),
            **media_totals,
            "senderRoleCounts": sender_role_counts,
            "unknownSenderCount": unknown_senders,
            "unlabeledGroupMemberCount": unlabeled_group_members,
            "unavailableMediaCount": unavailable_media,
            "manifestSha256": manifest["manifestSha256"],
            "historicalMutationCoverage": manifest["historicalMutationCoverage"],
            "incrementalCursorMode": manifest["incrementalCursorMode"],
            "undatedIncrementalCoverage": manifest["undatedIncrementalCoverage"],
            "historicalMediaRefreshCoverage": manifest[
                "historicalMediaRefreshCoverage"
            ],
        }
        _write_json_atomic(output / "last-run.json", receipt)
        sys.stdout.buffer.write(_canonical_bytes(receipt))
        return 0
    finally:
        reader.close()
        if lock is not None:
            lock.unlink(missing_ok=True)


def _moment_export_key(moment: Mapping[str, Any]) -> str:
    native_id = str(moment.get("nativeId") or "")
    if native_id:
        return "native:" + native_id
    return "sha256:" + hashlib.sha256(_canonical_bytes(moment)).hexdigest()


def _moments_ai_context(
    *,
    account: str,
    contact: Mapping[str, Any] | None,
    moments: list[Mapping[str, Any]],
    full_archive: bool = False,
    omitted_moments: int = 0,
) -> str:
    subject = (
        str(contact.get("displayName") or contact.get("nickname") or "联系人")
        if contact is not None
        else "本机当前可见缓存"
    )
    lines = [
        f"# 微信朋友圈：{subject}",
        "",
        f"账号：{'主号' if account == 'primary' else '副号'}｜当前本机可见条目：{len(moments)}｜范围不是朋友圈全历史",
        (
            "这是当前本机缓存的全量档案；不要整份送入模型。日常先读 ai-context.md，"
            "需要更早内容时只搜索并读取本文件的命中附近。"
            if full_archive
            else (
                f"这是给 AI 的最近小上下文；为控制注意力已省略更早 {omitted_moments} 条。"
                "需要更早内容时只搜索 context.md 的命中附近。"
            )
        ),
        "",
    ]
    current_day: str | None = None
    for moment in moments:
        day, clock = _local_time_label(moment.get("createTime"))
        if day != current_day:
            lines.extend((f"## {day}", ""))
            current_day = day
        current_contact = moment.get("contact")
        speaker = (
            str(
                current_contact.get("displayName")
                or moment.get("nickname")
                or "身份未确定"
            )
            if isinstance(current_contact, Mapping)
            else str(moment.get("nickname") or "身份未确定")
        )
        parts = []
        for key in ("content", "title", "description"):
            value = " ".join(str(moment.get(key) or "").split())
            if value and value not in parts:
                parts.append(value)
        body = "｜".join(parts) or "[无文字正文]"
        if not full_archive and len(body) > MAX_AI_ITEM_CHARS:
            body = (
                body[:MAX_AI_ITEM_CHARS]
                + "[本条正文为控制注意力已截断；完整内容见 context.md]"
            )
        lines.append(f"[{clock}] {speaker}：{body}")
        lines.extend(_media_context_lines(moment))
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _bounded_moments_ai_context(
    *,
    account: str,
    contact: Mapping[str, Any] | None,
    moments: list[Mapping[str, Any]],
) -> tuple[str, int]:
    window = list(moments[-DEFAULT_AI_CONTEXT_MESSAGES:])
    while True:
        rendered = _moments_ai_context(
            account=account,
            contact=contact,
            moments=window,
            omitted_moments=max(0, len(moments) - len(window)),
        )
        if len(rendered.encode("utf-8")) <= MAX_AI_CONTEXT_BYTES or not window:
            return rendered, len(window)
        window = window[1:]


def _default_moments_export_path(
    account: str,
    contact_query: str | None,
    *,
    self_requested: bool = False,
) -> Path:
    if self_requested:
        leaf = "self"
    elif not contact_query:
        leaf = "all-current-cache"
    else:
        identity = hashlib.sha256(
            _normalize_name(contact_query).encode("utf-8")
        ).hexdigest()[:16]
        leaf = "contact-" + identity
    return _default_export_root() / "moments" / account / leaf


@_transactional_archive
def command_sync_moments(args: argparse.Namespace) -> int:
    started = time.perf_counter()
    cutoff_s = int(time.time())
    config = _read_config(_resolve_config_path(getattr(args, "config", None)))
    self_requested = bool(getattr(args, "self", False))
    if str(args.account) not in ACCOUNT_LABELS:
        raise ProductError("moments_explicit_account_required")
    if self_requested and args.contact:
        raise ProductError("moments_subject_selector_conflict")
    output = (
        Path(args.output)
        if args.output
        else _default_moments_export_path(
            str(args.account),
            args.contact,
            self_requested=self_requested,
        )
    ).resolve()
    if output.exists() and not output.is_dir():
        raise ProductError("sync_output_is_not_directory")
    state_path = output / "state.json"
    records_path = output / "moments.jsonl"
    context_path = output / "context.md"
    ai_context_path = output / "ai-context.md"
    existing_state = _read_json(state_path)
    if existing_state is None and output.exists() and any(output.iterdir()):
        raise ProductError("sync_output_not_initialized")
    if existing_state is not None:
        _verified_archive(output)
    contact: dict[str, Any] | None = None
    if existing_state is not None:
        label = str(existing_state.get("account") or "")
        if label not in ACCOUNT_LABELS or args.account != label:
            raise ProductError("sync_identity_mismatch")
        selected = _account_config(config, label)
        reader = _reader(selected, cutoff_s)
        stored_contact = existing_state.get("contact")
        if stored_contact is not None and not isinstance(stored_contact, Mapping):
            reader.close()
            raise ProductError("sync_state_invalid")
        contact = dict(stored_contact) if isinstance(stored_contact, Mapping) else None
        if self_requested:
            _verify_moments_self_identity(selected, reader)
            if (
                contact is None
                or not contact.get("isSelf")
                or str(contact.get("nativeId") or "") != reader.moments_self_native_id
            ):
                reader.close()
                raise ProductError("sync_identity_mismatch")
        elif args.contact and (
            contact is None
            or _normalize_name(args.contact) not in _contact_match_fields(contact)
        ):
            reader.close()
            raise ProductError("sync_identity_mismatch")
        elif not args.contact and contact is not None:
            reader.close()
            raise ProductError("sync_identity_mismatch")
    elif args.contact or self_requested:
        label, reader, contact = _resolve_moments_subject(
            config,
            account=str(args.account),
            query=args.contact,
            self_requested=self_requested,
            cutoff_s=cutoff_s,
            aliases_path=_aliases_path(_resolve_config_path(getattr(args, "config", None))),
        )
    else:
        label = str(args.account)
        reader = _reader(_account_config(config, label), cutoff_s)
    lock: Path | None = None
    try:
        lock = _sync_lock(output)
        commitment = "sha256:" + reader.account_identity_commitment
        contact_native_id = (
            str(existing_state.get("contactNativeId"))
            if existing_state is not None
            and existing_state.get("contactNativeId") is not None
            else str(contact["nativeId"])
            if contact
            else None
        )
        if existing_state is not None and (
            existing_state.get("format") != "wechat-direct-moments-sync.v1"
            or existing_state.get("account") != label
            or existing_state.get("accountIdentityCommitment") != commitment
            or existing_state.get("contactNativeId") != contact_native_id
        ):
            raise ProductError("sync_identity_mismatch")
        source_fingerprint = reader.moments_source_fingerprint()
        manifest_path = output / "manifest.json"
        if (
            existing_state is not None
            and existing_state.get("sourceFingerprint")
            == source_fingerprint.get("sha256")
            and records_path.is_file()
            and context_path.is_file()
            and ai_context_path.is_file()
            and manifest_path.is_file()
            and reader.moments_source_fingerprint().get("sha256")
            == source_fingerprint.get("sha256")
        ):
            manifest = _read_json(manifest_path)
            if manifest is None:
                raise ProductError("sync_manifest_invalid")
            if manifest.get("sourceFingerprint") != existing_state.get(
                "sourceFingerprint"
            ) or int(manifest.get("preservedMomentCount") or 0) != int(
                existing_state.get("preservedMomentCount") or 0
            ):
                raise ProductError("sync_manifest_state_mismatch")
            receipt = {
                "status": "success",
                "mode": "incremental",
                "noChange": True,
                "sourceMetadataFastPath": True,
                "account": label,
                "accountIdentityCommitment": commitment,
                "contact": contact,
                "output": os.fspath(output),
                "elapsedMs": round((time.perf_counter() - started) * 1000, 3),
                "scannedRows": 0,
                "currentCacheRows": int(manifest.get("currentCacheRows") or 0),
                "newMoments": 0,
                "updatedMoments": 0,
                "removedMoments": 0,
                "preservedMoments": int(
                    existing_state.get("preservedMomentCount") or 0
                ),
                "targetCacheStatus": manifest.get("targetCacheStatus"),
                "unopenedMediaCount": int(manifest.get("unopenedMediaCount") or 0),
                "historyScope": "current_local_cache_only",
                "aiDefaultPath": "ai-context.md",
                "aiDefaultBytes": int(manifest.get("aiDefaultBytes") or 0),
                "sourceFingerprint": source_fingerprint.get("sha256"),
                "sourceFingerprintFiles": source_fingerprint.get("fileCount"),
                "manifestSha256": manifest.get("manifestSha256"),
            }
            if not getattr(args, "_fast_path_only", False):
                _write_json_atomic(output / "last-run.json", receipt)
            sys.stdout.buffer.write(_canonical_bytes(receipt))
            return 0
        if getattr(args, "_fast_path_only", False):
            raise _ArchiveNeedsTransaction()
        contact_directory = [
            item
            for item in reader.list_contacts(include_unregistered=True)
            if item.get("nativeId")
        ]
        if contact_native_id and not self_requested:
            refreshed = next(
                (
                    item
                    for item in contact_directory
                    if str(item.get("nativeId")) == contact_native_id
                ),
                None,
            )
            if refreshed is not None:
                resolution = contact.get("resolution")
                contact = dict(refreshed)
                if resolution:
                    contact["resolution"] = resolution
        source = reader.list_moments(
            since_s=0,
            end_s=cutoff_s,
            username=contact_native_id,
            limit=None,
        )
        if reader.moments_source_fingerprint().get("sha256") != source_fingerprint.get(
            "sha256"
        ):
            raise ProductError("source_changed_during_sync_retry")
        contacts = {
            str(item["nativeId"]): _safe_contact(item, label)
            for item in contact_directory
        }
        if contact is not None and contact_native_id:
            contacts[contact_native_id] = _safe_contact(contact, label)
        current: list[dict[str, Any]] = []
        for item in source.get("moments") or []:
            projected = dict(item)
            projected["contact"] = contacts.get(
                str(item.get("username") or ""),
                {
                    "account": label,
                    "nativeId": item.get("username"),
                    "displayName": item.get("nickname"),
                },
            )
            current.append(projected)
        target_cache_status = (
            "target_cached"
            if contact is not None and current
            else "target_not_in_current_local_cache"
            if contact is not None
            else "account_cache_read"
        )
        source_gaps = list(source.get("gaps") or [])
        if contact is not None and not current:
            source_gaps.append(
                {
                    "kind": "target_moments_not_in_current_local_cache",
                    "target": "self" if contact.get("isSelf") else "contact",
                    "nextAction": (
                        "open_the_target_moments_profile_in_this_exact_account_then_retry"
                    ),
                }
            )
        existing_rows = _read_jsonl(records_path)
        previous_by_key = {_moment_export_key(item): item for item in existing_rows}
        current_by_key = {_moment_export_key(item): item for item in current}
        new_count = len(current_by_key.keys() - previous_by_key.keys())
        removed_count = len(previous_by_key.keys() - current_by_key.keys())
        updated_count = sum(
            1
            for key in current_by_key.keys() & previous_by_key.keys()
            if current_by_key[key] != previous_by_key[key]
        )
        ordered = sorted(
            (dict(item) for item in current_by_key.values()),
            key=lambda item: (
                int(item.get("createTime") or 0),
                str(item.get("nativeId") or ""),
            ),
        )
        metadata_changed = existing_state is not None and existing_state.get(
            "contact"
        ) != (_safe_contact(contact, label) if contact else None)
        changed = (
            existing_state is None
            or new_count > 0
            or updated_count > 0
            or removed_count > 0
            or metadata_changed
            or not records_path.is_file()
            or not context_path.is_file()
            or not ai_context_path.is_file()
        )
        ai_context, ai_moment_count = _bounded_moments_ai_context(
            account=label,
            contact=contact,
            moments=ordered,
        )
        if changed:
            _write_jsonl_atomic(records_path, ordered)
            _write_text_atomic(
                context_path,
                _moments_ai_context(
                    account=label,
                    contact=contact,
                    moments=ordered,
                    full_archive=True,
                ),
            )
            _write_text_atomic(ai_context_path, ai_context)
        state = {
            "format": "wechat-direct-moments-sync.v1",
            "account": label,
            "accountIdentityCommitment": commitment,
            "contactNativeId": contact_native_id,
            "contact": _safe_contact(contact, label) if contact else None,
            "historyScope": "current_local_cache_only",
            "lastSourceSnapshotCutoffS": cutoff_s,
            "actualVisibleCutoffS": source.get("sourceVisibleCutoffS"),
            "preservedMomentCount": len(ordered),
            "targetCacheStatus": target_cache_status,
            "sourceFingerprint": source_fingerprint.get("sha256"),
        }
        records_sha = _sha256(records_path.read_bytes())
        context_bytes = context_path.read_bytes()
        ai_context_bytes = ai_context_path.read_bytes()
        unopened_media = sum(
            1
            for item in ordered
            for media in item.get("media_manifest") or []
            if not media.get("openable")
        )
        manifest = {
            "format": "wechat-direct-moments-export.v1",
            "account": label,
            "accountIdentityCommitment": commitment,
            "contact": _safe_contact(contact, label) if contact else None,
            "historyScope": "current_local_cache_only",
            "currentCacheRows": len(current),
            "preservedMomentCount": len(ordered),
            "targetCacheStatus": target_cache_status,
            "aiDefaultPath": "ai-context.md",
            "aiDefaultBytes": len(ai_context_bytes),
            "aiDefaultSha256": _sha256(ai_context_bytes),
            "aiDefaultMomentCount": ai_moment_count,
            "archivePath": "context.md",
            "archiveBytes": len(context_bytes),
            "archiveSha256": _sha256(context_bytes),
            "momentsPath": "moments.jsonl",
            "momentsSha256": records_sha,
            "unopenedMediaCount": unopened_media,
            "gaps": source_gaps,
            "sourceFingerprint": source_fingerprint.get("sha256"),
            "sourceFingerprintFiles": source_fingerprint.get("fileCount"),
        }
        manifest["manifestSha256"] = _sha256(_canonical_bytes(manifest))
        _write_json_atomic(output / "manifest.json", manifest)
        _write_json_atomic(state_path, state)
        receipt = {
            "status": "success",
            "mode": "full" if existing_state is None else "incremental",
            "noChange": not changed,
            "account": label,
            "accountIdentityCommitment": commitment,
            "contact": _safe_contact(contact, label) if contact else None,
            "output": os.fspath(output),
            "elapsedMs": round((time.perf_counter() - started) * 1000, 3),
            "scannedRows": source.get("scannedRows"),
            "currentCacheRows": len(current),
            "newMoments": new_count,
            "updatedMoments": updated_count,
            "removedMoments": removed_count,
            "preservedMoments": len(ordered),
            "targetCacheStatus": target_cache_status,
            "unopenedMediaCount": unopened_media,
            "historyScope": "current_local_cache_only",
            "aiDefaultPath": "ai-context.md",
            "aiDefaultBytes": len(ai_context_bytes),
            "sourceFingerprint": source_fingerprint.get("sha256"),
            "sourceFingerprintFiles": source_fingerprint.get("fileCount"),
            "manifestSha256": manifest["manifestSha256"],
        }
        _write_json_atomic(output / "last-run.json", receipt)
        sys.stdout.buffer.write(_canonical_bytes(receipt))
        return 0
    finally:
        reader.close()
        if lock is not None:
            lock.unlink(missing_ok=True)


def command_preserve(args: argparse.Namespace) -> int:
    output = Path(args.output)
    if output.exists():
        raise ProductError("preservation_output_already_exists")
    context = _complete_context(args)
    incomplete = output.with_name(output.name + ".incomplete")
    if incomplete.exists():
        raise ProductError("preservation_incomplete_output_exists")
    incomplete.mkdir(parents=True)
    try:
        files: list[dict[str, Any]] = []
        media_files: list[dict[str, Any]] = []
        derived_files: list[dict[str, Any]] = []
        media_directory = incomplete / "media"
        config = _read_config(_resolve_config_path(getattr(args, "config", None)))
        with _reader(_account_config(config, str(context["account"])), int(time.time())) as reader:
            if (
                "sha256:" + reader.account_identity_commitment
                != context["accountIdentityCommitment"]
            ):
                raise ProductError("reading_account_changed_during_export")
            occurrence = 0
            for message in [*context["messages"], *context.get("quotedMessages", [])]:
                native_id = message.get("nativeId") or {}
                native_label = _safe_filename(
                    f"{native_id.get('kind')}-{native_id.get('value')}"
                )
                for media in message.get("media_manifest") or []:
                    can_materialize = media.get("materializable") and not media.get(
                        "requiresNetwork"
                    )
                    if not media.get("locator") or not (
                        media.get("openable") or can_materialize
                    ):
                        media["exportStatus"] = "unavailable"
                        continue
                    occurrence += 1
                    try:
                        payload = reader.open_locator(str(media["locator"]))
                    except Exception as exc:
                        media.update(
                            exportStatus="open_failed", exportGap=type(exc).__name__
                        )
                        context["gaps"].append(
                            {
                                "kind": "preservation_media_open_failed",
                                "message": native_id,
                                "mediaKind": media.get("kind"),
                                "reason": type(exc).__name__,
                            }
                        )
                        continue
                    media.update(
                        openable=True,
                        open_status="openable",
                        processing_state="available",
                    )
                    media.pop("materializable", None)
                    media.pop("requiresNetwork", None)
                    media.pop("resolution_gap", None)
                    context["gaps"] = [
                        gap
                        for gap in context["gaps"]
                        if not (
                            gap.get("kind") == "media_not_opened"
                            and gap.get("message") == native_id
                            and gap.get("mediaKind") == media.get("kind")
                        )
                    ]
                    media_directory.mkdir(exist_ok=True)
                    extension = _media_extension(payload, media.get("kind"))
                    filename = (
                        f"{native_label}-{occurrence:03d}-"
                        f"{_safe_filename(media.get('kind'))}{extension}"
                    )
                    relative = Path("media") / filename
                    target = incomplete / relative
                    with target.open("xb") as stream:
                        stream.write(payload)
                        stream.flush()
                        os.fsync(stream.fileno())
                    record = {
                        "path": relative.as_posix(),
                        "bytes": len(payload),
                        "sha256": _sha256(payload),
                        "messageNativeId": native_id,
                        "mediaId": media.get("mediaId"),
                        "kind": media.get("kind"),
                        "locatorSha256": _sha256(str(media["locator"]).encode("utf-8")),
                        "derivedPaths": [],
                    }
                    media.update(
                        exportStatus="available_local",
                        exportedPath=record["path"],
                        bytes=record["bytes"],
                        sha256=record["sha256"],
                    )
                    media_files.append(record)
                    files.append(
                        {
                            "path": record["path"],
                            "bytes": record["bytes"],
                            "sha256": record["sha256"],
                        }
                    )
                    if media.get("kind") == "voice" and _is_tencent_silk(payload):
                        decoded_relative = relative.with_suffix(".wav")
                        decoded_target = incomplete / decoded_relative
                        try:
                            _decode_voice_file(target, decoded_target)
                        except ProductError as exc:
                            media["voiceWavGap"] = str(exc)
                            context["gaps"].append(
                                {
                                    "kind": "voice_decode_failed",
                                    "message": native_id,
                                    "mediaKind": "voice",
                                    "reason": str(exc),
                                }
                            )
                        else:
                            decoded = decoded_target.read_bytes()
                            decoded_record = {
                                "path": decoded_relative.as_posix(),
                                "bytes": len(decoded),
                                "sha256": _sha256(decoded),
                                "derivedFromSha256": record["sha256"],
                                "messageNativeId": native_id,
                                "kind": "voice_wav",
                            }
                            record["derivedPaths"].append(decoded_relative.as_posix())
                            media.pop("voiceWavGap", None)
                            media["derivedVoiceWav"] = {
                                key: decoded_record[key]
                                for key in (
                                    "path",
                                    "bytes",
                                    "sha256",
                                    "derivedFromSha256",
                                )
                            }
                            derived_files.append(decoded_record)
                            files.append(
                                {
                                    "path": decoded_record["path"],
                                    "bytes": decoded_record["bytes"],
                                    "sha256": decoded_record["sha256"],
                                }
                            )

        _finalize_package_delivery(context)
        context.pop("manifestSha256", None)
        context["manifestSha256"] = _sha256(_canonical_bytes(context))
        _write_json(incomplete / "messages.json", context)
        files.insert(
            0,
            {
                "path": "messages.json",
                "bytes": (incomplete / "messages.json").stat().st_size,
                "sha256": _sha256((incomplete / "messages.json").read_bytes()),
            },
        )
        manifest = {
            "format": "wechat-direct-preservation.v1",
            "status": context["status"],
            "delivery": context["delivery"],
            "createdAtS": int(time.time()),
            "account": context["account"],
            "accountIdentityCommitment": context["accountIdentityCommitment"],
            "contact": context["contact"],
            "requestedWindow": context["requestedWindow"],
            "actualVisibleCutoffS": context["actualVisibleCutoffS"],
            "messageCount": context["returnedMessages"],
            "contextManifestSha256": context["manifestSha256"],
            "files": files,
            "mediaFiles": media_files,
            "derivedFiles": derived_files,
            "gaps": context["gaps"],
        }
        manifest["manifestSha256"] = _sha256(_canonical_bytes(manifest))
        _write_json(incomplete / "manifest.json", manifest)
        incomplete.replace(output)
    except Exception:
        shutil.rmtree(incomplete)
        raise
    sys.stdout.buffer.write(
        _canonical_bytes(
            {
                "status": context["status"],
                "format": "wechat-direct-preservation.v1",
                "packageCreated": True,
                "delivery": context["delivery"],
                "hasMore": context["delivery"]["hasMore"],
                "messageCount": context["delivery"]["messageCount"],
                "output": os.fspath(output.resolve()),
                "manifestSha256": manifest["manifestSha256"],
            }
        )
    )
    return 0


def _complete_context(args: argparse.Namespace) -> dict[str, Any]:
    copied = argparse.Namespace()
    vars(copied).update(vars(args))
    copied._materializing = True
    return _context_result(copied)


@_transactional_archive
def command_repair_media(args: argparse.Namespace) -> int:
    output = Path(args.output)
    manifest = _read_json(output / "manifest.json")
    state = _read_json(output / "state.json")
    if (
        not manifest
        or not state
        or manifest.get("format") != "wechat-direct-contact-export.v1"
    ):
        raise ProductError("repair_requires_contact_archive")
    old_check = _verify_export_result(output)
    allowed = {"export_media_unavailable"}
    if set(old_check["errors"]) - allowed:
        raise ProductError(
            "archive_verification_failed:" + ",".join(old_check["errors"])
        )
    if state.get("account") != args.account or _normalize_name(
        args.contact
    ) not in _contact_match_fields(state.get("contact") or {}):
        raise ProductError("sync_identity_mismatch")
    config = _read_config(_resolve_config_path(getattr(args, "config", None)))
    rows = _read_jsonl(output / "messages.jsonl")
    target_id = getattr(args, "message_id", None)
    selected = [
        row
        for row in rows
        if not target_id
        or str((row.get("nativeId") or {}).get("value")) == target_id
        or _message_export_key(row) == target_id
    ]
    if target_id and len(selected) != 1:
        raise ProductError("repair_message_not_unique")
    totals: dict[str, int] = {}
    attempted = 0
    with _reader(_account_config(config, args.account), int(time.time())) as reader:
        if "sha256:" + reader.account_identity_commitment != state.get(
            "accountIdentityCommitment"
        ):
            raise ProductError("sync_identity_mismatch")
        for row in selected:
            updated = []
            for media in row.get("media_manifest") or []:
                original = _contained_export_path(output, media.get("exportedPath"))
                original_valid = original is not None and _file_sha256_and_size(
                    original
                ) == (media.get("sha256"), media.get("bytes"))
                wav = media.get("derivedVoiceWav")
                wav_path = (
                    _contained_export_path(output, wav.get("path"))
                    if isinstance(wav, dict)
                    else None
                )
                wav_valid = wav_path is not None and _file_sha256_and_size(
                    wav_path
                ) == (wav.get("sha256"), wav.get("bytes"))
                thumbnail = media.get("kind") in {"image", "video"} and media.get("quality") == "thumbnail"
                needs_retry = thumbnail or not original_valid or (
                    media.get("kind") == "voice" and not wav_valid
                )
                if not needs_retry or (args.kind and media.get("kind") != args.kind):
                    updated.append(media)
                    continue
                attempted += 1
                pending = dict(media)
                if original_valid and not thumbnail:
                    payload = original.read_bytes()
                    local_reader = SimpleNamespace(
                        open_locator=lambda *_args, _payload=payload, **_kwargs: (
                            _payload
                        )
                    )
                    pending.update(
                        openable=True,
                        locator=pending.get("locator") or "verified-archived-original",
                    )
                else:
                    local_reader = reader
                    if thumbnail:
                        pending.pop("standardDownload", None)
                        pending.pop("cachedBytes", None)
                    if pending.get("locator"):
                        try:
                            current = reader.refresh_media_locator(pending["locator"])
                        except Exception as exc:
                            pending.update(openable=False, materializable=False,
                                           exportStatus="open_failed", exportGap=_media_failure_reason(exc))
                        else:
                            for field in ("openable", "materializable", "requiresNetwork", "requiresLiveAccount",
                                          "open_status", "processing_state", "resolution_gap", "exact_lookup_unavailable",
                                          "exportStatus", "exportGap"):
                                pending.pop(field, None)
                            pending.update(current)
                if not wav_valid:
                    pending.pop("derivedVoiceWav", None)
                projected, counts = _sync_message_media(
                    local_reader, {"media_manifest": [pending]}, output
                )
                candidate = projected["media_manifest"][0]
                # The local lookup can still fail or fall back to a thumbnail on open.
                if original_valid and thumbnail and (
                    _media_gap_reason(candidate) or candidate.get("quality") not in {"standard", "original"}
                ):
                    candidate = media
                updated.append(candidate)
                for key, value in counts.items():
                    totals[key] = totals.get(key, 0) + value
            if updated:
                row["media_manifest"] = updated
    _write_jsonl_atomic(output / "messages.jsonl", rows)
    full = _contact_ai_context(
        account=args.account, contact=state["contact"], messages=rows, full_archive=True
    )
    ai, count = _bounded_contact_ai_context(
        account=args.account, contact=state["contact"], messages=rows
    )
    _write_text_atomic(output / "context.md", full)
    _write_text_atomic(output / "ai-context.md", ai)
    manifest.update(
        completedAt=datetime.now(LOCAL_TIMEZONE).isoformat(),
        messagesSha256=_sha256((output / "messages.jsonl").read_bytes()),
        archiveSha256=_sha256(full.encode("utf-8")),
        archiveBytes=len(full.encode("utf-8")),
        aiDefaultSha256=_sha256(ai.encode("utf-8")),
        aiDefaultBytes=len(ai.encode("utf-8")),
        aiDefaultMessageCount=count,
        unavailableMediaCount=sum(
            m.get("exportStatus") != "available_local"
            for row in rows
            for m in row.get("media_manifest", [])
        ),
        mediaGapCounts=dict(Counter(
            reason for row in rows for m in row.get("media_manifest", [])
            if (reason := _media_gap_reason(m))
        )),
    )
    manifest.pop("manifestSha256", None)
    manifest["manifestSha256"] = _sha256(_canonical_bytes(manifest))
    _write_json_atomic(output / "manifest.json", manifest)
    gaps = sum(
        bool(m.get("voiceWavGap")) or _media_gap_reason(m) is not None
        for row in rows
        for m in row.get("media_manifest", [])
    )
    receipt = {
        "status": "partial" if gaps else "success",
        "mode": "media_repair",
        "attemptedMedia": attempted,
        "remainingGaps": gaps,
        "mediaGapCounts": manifest["mediaGapCounts"],
        "completenessScope": "local_media_only; missing_local_does_not_prove_remote_expiry",
        "historyRescanned": False,
        "networkUsed": False,
        "output": str(output),
        "manifestSha256": manifest["manifestSha256"],
        **totals,
    }
    _write_json_atomic(output / "last-run.json", receipt)
    sys.stdout.buffer.write(_canonical_bytes(receipt))
    return 0


def _add_config_argument(command: argparse.ArgumentParser) -> None:
    command.add_argument("--config")


def _helper_config_path(explicit=None) -> Path:
    value = explicit or os.environ.get("WECHAT_DIRECT_HELPER_CONFIG") or _local_settings().get("helper_config")
    if not value:
        raise ProductError("helper_config_not_configured")
    return Path(value)


def _helper_expected_identity(account: Mapping[str, str]) -> str:
    _root, _key, identity = load_direct_source_identity(account["config_path"], account["local_state_path"])
    if not hmac.compare_digest(_sha256(identity.encode("utf-8")), account["expected_source_identity_sha256"]):
        raise ProductError("wechat_account_identity_binding_mismatch")
    wxid = moments_author_identity(identity)
    if not hmac.compare_digest(_sha256(wxid.encode("utf-8")), account["expected_moments_author_sha256"]):
        raise ProductError("wechat_moments_identity_binding_mismatch")
    return wxid


def _helper_emoji_cache_key(account: Mapping[str, str]) -> bytes:
    import wechat_helper as helper

    try:
        settings = helper.load_settings(_helper_config_path())
        return helper.read_emoticon_cache_key(
            settings, expected_wxid=_helper_expected_identity(account),
            expected_sha256=account["expected_moments_author_sha256"],
        )
    except helper.HelperError as exc:
        raise ProductError(str(exc), **exc.details) from exc


def _helper_cached_image(account, payload):
    import wechat_helper as helper

    try:
        return helper.read_cached_image(helper.load_settings(_helper_config_path()),
            account=account.get("label"), account_sha256=account["expected_moments_author_sha256"],
            chat_hash=str(payload.get("message_table", ""))[4:].lower(), server_id=payload.get("server_id"))
    except (helper.HelperError, ProductError, OSError, ValueError):
        return None


def _download_image_for_open(account, reader, locator, *, deadline):
    import wechat_helper as helper

    started = time.monotonic()
    try:
        attributes, chat, server = reader.image_download_request(locator)
        return helper.download_image_for_open(helper.load_settings(_helper_config_path()), deadline=deadline, account=account["label"],
            expected_wxid=reader.moments_self_native_id, expected_sha256=account["expected_moments_author_sha256"],
            chat_id=chat, server_id=server, attributes=attributes)
    except Exception as error:
        code = str(error) if isinstance(error, (helper.HelperError, ProductError, WeChatDirectError)) else "native_image_download_unavailable"
        return None, {"attempted": False, "reason": code, "downloadElapsedSeconds": round(time.monotonic() - started, 3)}


def _helper_target(args, config, config_path):
    if getattr(args, "target", None):
        return args.target
    if not getattr(args, "contact", None):
        return None
    _label, reader, contact = _resolve_contact(
        config, account=args.account, query=args.contact, cutoff_s=int(time.time()),
        aliases_path=_aliases_path(config_path), allow_partial=False,
        chat_type=getattr(args, "chat_type", None))
    try:
        resolution = contact.get("resolution", {})
        if resolution.get("staleAliases") and resolution.get("matchKind") != "alias":
            raise ProductError(
                "helper_stale_alias_requires_resolution", staleAliases=resolution["staleAliases"],
                nextAction="verify_explicit_target_or_repair_alias_before_sending")
        if resolution.get("matchKind") not in {"exact", "alias"}:
            raise ProductError("helper_exact_contact_required")
        return str(contact["nativeId"])
    finally:
        reader.close()


class _HelperJsonOutput:
    def write(self, value):
        sys.stdout.buffer.write(value.encode("utf-8"))

    def flush(self):
        sys.stdout.buffer.flush()


def _helper_received_voice(account, event):
    chat, sender = event.get("chat_id"), event.get("sender_id")
    server = str(event.get("native_message_id") or "")
    is_self = event.get("is_self")
    if (not isinstance(chat, str) or not chat or not isinstance(sender, str) or not sender
            or not server.isdigit() or int(server) <= 0 or type(is_self) is not bool):
        return None
    for attempt in range(3):
        with _reader(account, int(time.time())) as reader:
            message = reader.fetch_message_by_server_id(chat, server, exact_media_lookup=True)
            if message is not None:
                if (message.get("type") != "voice" or str(message.get("serverId")) != server
                        or message.get("senderUsername") != sender or message.get("isSend") is not is_self):
                    return None
                voices = [media for media in message.get("media_manifest", []) if media.get("kind") == "voice"]
                if len(voices) > 1:
                    return None
                if len(voices) == 1 and voices[0].get("openable") is True:
                    return reader.open_locator(voices[0]["locator"])
        if attempt < 2:
            time.sleep(0.15)
    return None


def command_helper(args: argparse.Namespace) -> int:
    # All ordinary reading/doctor paths stay independent of this optional module.
    import wechat_helper as helper

    try:
        if args.helper_action in helper.UNAVAILABLE:
            raise helper.HelperError("helper_capability_unavailable", capability=args.helper_action,
                                     wechatVersion="4.1.15.13")
        if args.helper_action in helper.LIVE_SESSION_ACTIONS:
            raise helper.HelperError("helper_live_session_required",
                                     nextAction="use_friend_requests_and_accept_friend_in_the_same_live_helper_session")
        settings = helper.load_settings(_helper_config_path(args.helper_config))
        if args.helper_action in {"status", "capabilities"}:
            receipt = helper.environment_status(settings)
        else:
            config_path = _resolve_config_path(args.config)
            config = _read_config(config_path)
            account = _account_config(config, args.account)
            expected_wxid = _helper_expected_identity(account)
            session = helper.HelperSession(
                settings, account=args.account, expected_wxid=expected_wxid,
                expected_sha256=account["expected_moments_author_sha256"],
                event_targets=getattr(args, "event_target", None) or ("filehelper",),
                voice_reader=lambda event: _helper_received_voice(account, event))
            if args.helper_action == "session":
                if args.realtime:
                    if not args.asr_root:
                        raise ProductError("realtime_asr_root_required")
                    from wechat_realtime import RealtimeContextSession
                    session = RealtimeContextSession(session, asr_root=args.asr_root, account=account,
                        reader_factory=lambda: _reader(account, int(time.time())))
                    try:
                        ready = session.prepare()
                    except Exception as exc:
                        session.close()
                        raise ProductError("realtime_local_prepare_failed", diagnostic=str(exc)) from exc
                    helper._emit(_HelperJsonOutput(), ready)
                # JSONL input is always UTF-8, independent of the Windows console code page.
                source = (line.decode("utf-8") for line in sys.stdin.buffer)
                return helper.run_session(session, source, _HelperJsonOutput())
            request = {"action": args.helper_action}
            target = _helper_target(args, config, config_path)
            if target is not None:
                request["target"] = target
            for key in ("text", "path", "request_id", "seconds", "limit"):
                value = getattr(args, key, None)
                if value is not None:
                    request[key] = value
            if getattr(args, "text_file", None):
                try:
                    request["text"] = Path(args.text_file).read_text(encoding="utf-8-sig")
                except (OSError, UnicodeError) as exc:
                    raise ProductError("helper_text_file_unavailable") from exc
            if getattr(args, "member", None):
                request["members"] = args.member
            with redirect_stdout(sys.stderr):
                deadline = time.monotonic() + helper.BRIDGE_WAIT_SECONDS
                turn = helper.take_send_turn(args.account)
                try:
                    receipt = helper.run_once(session, request, seconds=deadline - time.monotonic())
                finally:
                    turn.close()
        sys.stdout.buffer.write(_canonical_bytes(receipt))
        return 0 if receipt["status"] == "success" else 2
    except helper.HelperError as exc:
        raise ProductError(str(exc), **exc.details) from exc


def _paced_moment(timestamp) -> str:
    return datetime.fromtimestamp(timestamp, LOCAL_TIMEZONE).isoformat(timespec="seconds")


def _check_personal_access():
    try:
        path = _local_settings().get("personal_data_access")
        if not path:
            return
        spec = importlib.util.spec_from_file_location("wechat_personal_access", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        result = module.check_access("factor")
        if isinstance(result, dict) and result.get("status") == "pass":
            return
    except Exception:
        result = {}
    raise ProductError("personal_data_locked", status="locked", required_action=(
        result.get("required_action") if isinstance(result, dict) else None) or "unlock_personal_data")


def _paced_read(args, query, *window) -> list[dict[str, Any]]:
    argv = ["context", "--account", args.account, "--contact", query, "--return-limit", "40",
            "--byte-limit", "65536", *window]
    if args.config:
        argv += ["--config", args.config]
    if args.chat_type:
        argv += ["--chat-type", args.chat_type]
    messages, request = [], parser().parse_args(argv)
    if _watch_query(args):
        # The reader already selected the exact inbound hits. Keep their full
        # text internally and use complete scan pages for the gap counts.
        request.watch_me, request.watch_name, request.watch_topic = args.watch_me, args.watch_name, args.watch_topic
        request._watch_target = query
        request._materializing = True
        request.scan_limit = request.return_limit = MAX_RETURN_MESSAGES
        gaps = Counter()
    for result in iter_context_pages(request, max_pages=None if "--since" in window else 1):
        if result.get("watch"):
            gaps.update(result["watch"]["gaps"])
            gaps["unreadableContent"] += result["coverage"]["unreadableContentCount"]
            targets = {m["serverId"]: m for m in result["quotedMessages"] if m.get("serverId") not in (None, 0, "0")}
            for message in result["messages"]:
                target = targets.get((message.get("quote") or {}).get("platformMessageId"))
                if target:
                    message["quotedMessage"] = {key: target[key] for key in (
                        "nativeId", "sender", "createTime", "content", "type", "contentGap", "contentSource"
                    ) if key in target}
        messages = result.get("messages", []) + messages
    if getattr(request, "_watch_target", None):
        args._watch_gaps = dict(gaps)
    return messages


def _paced_brief(message, now=None) -> dict[str, Any]:
    brief = {"time": _paced_moment(message["createTime"]), "role": message.get("senderRole"),
             "type": message.get("type"), "content": message.get("content")}
    if message.get("contentSource"):
        brief["contentSource"] = message["contentSource"]
    if "watch" in message:
        brief.update({key: message[key] for key in ("nativeId", "shardLocalIdentity", "sender", "quote", "quotedMessage",
                                                    "quoteGap", "contentGap", "watch") if key in message})
    # Everything media-open needs, so a woken reader goes straight to the media.
    media = [{key: item[key] for key in ("kind", "locator", "openable", "materializable") if key in item}
             for item in message.get("media_manifest") or [] if item.get("locator")]
    if media:
        brief["media"] = media
    if now is not None:
        brief["minutesAgo"] = round((now - message["createTime"]) / 60, 1)
    return brief


def _paced_timing(args, query, now) -> dict[str, Any]:
    recent = _paced_read(args, query, "--lookback-days", "30")
    other = [message for message in recent if message.get("senderRole") != "self"]
    mine = [message for message in recent if message.get("senderRole") == "self"]
    return {"now": _paced_moment(now),
            "lastFromOther": _paced_brief(other[-1], now) if other else None,
            "lastFromSelf": _paced_brief(mine[-1], now) if mine else None}


def _paced_session(helper, args, config, *, event_targets=("filehelper",)):
    account = _account_config(config, args.account)
    return helper.HelperSession(
        helper.load_settings(_helper_config_path(args.helper_config)), account=args.account,
        event_targets=event_targets,
        expected_wxid=_helper_expected_identity(account),
        expected_sha256=account["expected_moments_author_sha256"],
        voice_reader=lambda event: _helper_received_voice(account, event))


def _bubble_key(text) -> str:
    # The reader strips message ends, so compare bubbles the same way.
    return (text or "").strip()


def command_send_paced(args: argparse.Namespace) -> int:
    import wechat_helper as helper

    def finish(report, code=0):
        sys.stdout.buffer.write(_canonical_bytes(report))
        return code

    try:
        for bubble in args.bubble:
            helper._text(bubble)
        _check_personal_access()
        config_path = _resolve_config_path(args.config)
        config = _read_config(config_path)
        target = _helper_target(args, config, config_path)
        since = _parse_time(args.since, default=0)
        start_at = _parse_time(args.not_before, default=0)
        now = time.time()
        if args.wait_after and not all(0 < value < float("inf") for value in (args.settle_seconds, args.max_minutes)):
            raise ProductError("wait_intervals_must_be_positive_and_finite")

        def stop_requested():
            return bool(args.stop_file and args.stop_file.exists())

        def pause(seconds):
            # Short steps so the stop file can cancel a scheduled send.
            while seconds > 0 and not stop_requested():
                step = min(seconds, 1.0)
                time.sleep(step)
                seconds -= step

        def unplanned(index):
            remaining = [_bubble_key(text) for text in args.bubble[:index]]
            moved = []
            for message in sorted(_paced_read(args, target, "--since", _paced_moment(since)),
                                  key=lambda message: message["createTime"]):
                if message["createTime"] <= since:
                    continue
                if message.get("senderRole") == "self" and _bubble_key(message.get("content")) in remaining:
                    remaining.remove(_bubble_key(message.get("content")))
                else:
                    moved.append(message)
            return moved

        def newer(index):
            return [] if target == "filehelper" else [_paced_brief(message) for message in unplanned(index)]

        plan = paced.make_plan(args.bubble, chars_per_minute=args.cpm, next_think=args.think)
        first_at = max(now, start_at) + plan[0]["waitSeconds"]
        report = {"account": args.account, "target": target, **_paced_timing(args, target, now), "plan": plan,
                  "firstBubbleAt": _paced_moment(first_at),
                  "lastBubbleAt": _paced_moment(first_at + sum(step["waitSeconds"] for step in plan[1:]))}
        moved = newer(0)
        if moved:
            return finish({**report, "status": "chat_moved", "new": moved, "sent": [], "unsent": args.bubble}, 2)
        if not args.send:
            return finish({**report, "status": "plan_only"})

        if stop_requested():
            return finish({**report, "status": "stop_file_exists", "sent": [], "unsent": args.bubble}, 2)
        session = _paced_session(helper, args, config, event_targets=(target,) if args.wait_after else ("filehelper",))
        pause(max(0.0, start_at - time.time()))
        if stop_requested():
            return finish({**report, "status": "stopped", "sent": [], "unsent": args.bubble})
        started = time.time()
        waited, wait_info, turn, watched = None, {"pushAvailable": True}, None, False
        own_echoes = [_bubble_key(text) for text in args.bubble]

        def other_event(event):
            # Our own bubbles coming back must not read as the owner replying by hand.
            if event.get("is_self") and _bubble_key(event.get("text")) in own_echoes:
                own_echoes.remove(_bubble_key(event.get("text")))
                return False
            return True

        def read_after_send():
            return unplanned(len(args.bubble))

        with redirect_stdout(sys.stderr):
            try:
                # Any wait on this account sees the turn, disconnects, and reconnects once it is released.
                deadline = time.monotonic() + helper.BRIDGE_WAIT_SECONDS
                turn = helper.take_send_turn(args.account, stopped=stop_requested if args.stop_file else None)
                helper.start_when_free(session, seconds=deadline - time.monotonic(), stopped=stop_requested)
                result = paced.run_plan(
                    plan, started_at=started, newer_messages=newer, sleep=pause, stopped=stop_requested,
                    send=lambda text: session.execute({"action": "send-text", "target": target, "text": text}))
                watched = args.wait_after and helper.named_lock_exists(helper.waiter_name(args.account, target))
                if args.wait_after and result["status"] == "sent" and not watched:
                    # Same connection: nothing the other side sends after the last bubble falls in a gap.
                    try:
                        waited = _wait_on_session(args, session, target, since, read_after_send, wait_info,
                                                  keep_event=other_event, send_turn=turn)
                    except KeyboardInterrupt:
                        waited = {"status": "stopped", "since": since, "new": []}
                    except Exception as exc:  # the bubbles are out: keep that in the report
                        waited = {"status": "read_failed", "since": since, "new": [], "error": str(exc)}
            except helper.HelperError as exc:
                if exc.details.get("status") == "stopped":
                    result = {"status": "stopped", "sent": [], "unsent": args.bubble}
                elif exc.details.get("diagnosticCode") == helper.BRIDGE_BUSY:
                    result = {"status": "bridge_busy", "error": str(exc), **exc.details, "sent": [], "unsent": args.bubble}
                elif exc.details.get("requiredAction") == helper.OWNER_RELOGIN:
                    result = {"status": "login_required", "error": str(exc), **exc.details, "sent": [], "unsent": args.bubble}
                else:
                    raise
            finally:
                cleanup = session.close()
                if turn is not None:
                    turn.close()
        if watched and result["status"] == "sent":
            # The wait already hanging on this chat carries on, so this command does not wait as well.
            result["wait"] = {"status": "existing_waiter", "since": _paced_moment(since), "new": [],
                              "nextSince": _paced_moment(since)}
        locked = None
        if waited is not None:
            try:
                waited = _finish_wait(waited, read_after_send)
            except Exception as exc:
                # The bubbles are already out: never let this end as an error that reads like "not sent".
                details = getattr(exc, "details", {})
                if details.get("status") == "locked":
                    locked = waited = {"new": [], "error": str(exc), **details}
                else:
                    waited = {**waited, "status": "read_failed", "error": str(exc), **details}
            result["wait"] = _wait_report(waited, since, wait_info, started)
        if locked:
            result["readback"], result["readbackComplete"], result["newAfterSend"] = None, False, []
            return finish({**report, "lastFromOther": None, "lastFromSelf": None, **result, "cleanup": cleanup}, 2)
        for item in result["sent"]:
            item["acceptedAt"] = _paced_moment(item["acceptedAt"])
        sent_texts = [_bubble_key(item["text"]) for item in result["sent"]]
        try:
            back = _paced_read(args, target, "--since", _paced_moment(started - 5))
            found = [_paced_brief(message) for message in back
                     if message.get("senderRole") == "self" and message["createTime"] >= int(started) - 5
                     and _bubble_key(message.get("content")) in sent_texts]
            result["readback"] = found
            # A long --wait-after can also read back later identical messages from the owner.
            result["readbackComplete"] = [_bubble_key(item["content"]) for item in found][:len(sent_texts)] == sent_texts
            result["newAfterSend"] = [] if target == "filehelper" else [
                _paced_brief(message) for message in back
                if message["createTime"] > since and message.get("senderRole") != "self"]
            if "wait" in result:
                # Move past our own bubbles only: a later message not in wait.new must still come up next time.
                result["wait"]["nextSince"] = _paced_moment(max(
                    [_parse_time(result["wait"]["nextSince"], default=0)]
                    + [message["createTime"] for message in back if message.get("senderRole") == "self"
                       and _bubble_key(message.get("content")) in sent_texts]))
        except Exception as exc:  # whatever fails here, the send result above must still be reported
            result["readback"], result["readbackComplete"], result["readbackError"] = None, False, str(exc)
        ok = result["status"] in ("sent", "stopped") and result.get("wait", {}).get("status") in (None, *WAIT_OK_STATUSES)
        return finish({**report, **result, "cleanup": cleanup}, 0 if ok else 2)
    except ProductError as exc:
        if exc.details.get("status") == "locked":
            return finish(exc.details, 2)
        raise
    except helper.HelperError as exc:
        raise ProductError(str(exc), **exc.details) from exc


WAIT_OK_STATUSES = ("new_messages", "stopped", "timed_out", "login_restored", "existing_waiter")
SEND_TURN_POLL_SECONDS = 0.2


def _connect_after_send_turn(helper, session, args, deadline, *, watch_target=None):
    """Keep the original wait deadline while yielding to a sender and retrying a busy bridge."""
    def check_wait():
        if args.stop_file and args.stop_file.exists():
            raise ProductError("wait_stopped", status="stopped")
        if time.monotonic() >= deadline:
            raise ProductError("wait_timed_out", status="timed_out")

    while (helper.named_lock_exists(helper.send_turn_name(args.account))
           or (watch_target and helper.named_lock_exists(helper.waiter_name(args.account, watch_target)))):
        check_wait()
        time.sleep(min(SEND_TURN_POLL_SECONDS, max(0, deadline - time.monotonic())))
    helper.start_when_free(session, seconds=min(helper.BRIDGE_WAIT_SECONDS, deadline - time.monotonic()),
                           stopped=check_wait)
    check_wait()


def _wait_on_session(args, session, target, since, read, info, keep_event=lambda _event: True, *,
                     deadline=None, send_turn=None):
    import wechat_helper as helper
    import wechat_wait

    if deadline is None:
        deadline = time.monotonic() + args.max_minutes * 60
    matching_only = bool(_watch_query(args))

    def event(seconds):
        if args.stop_file and args.stop_file.exists():
            raise ProductError("wait_stopped", status="stopped")
        if helper.named_lock_exists(helper.send_turn_name(args.account)):
            # One connection per WeChat process: step aside, then let the record cover the gap.
            info["steppedAsideForSend"] = info.get("steppedAsideForSend", 0) + 1
            session.close()
            _connect_after_send_turn(helper, session, args, deadline, watch_target=target if matching_only else None)
            return [{"resync": True}]
        receipt = session.execute({"action": "receive", "seconds": seconds, "limit": 100})
        if receipt.get("dropped"):
            raise ProductError("event_buffer_overflow", status="connection_lost")
        events = [item for item in receipt.get("events", []) if keep_event(item)]
        if events and "firstEventReceivedAt" not in info:
            info["firstEventReceivedAt"], info["firstEventId"] = events[0]["received_at"], str(events[0].get("native_message_id") or "")
        return events
    # Only an unfiltered wait can take over delivery of arbitrary replies.
    presence = None if matching_only else helper.NamedLock(helper.waiter_name(args.account, target))
    try:
        if send_turn is not None:
            send_turn.close()  # publish the waiter before a yielding watch starts reconnecting
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {"status": "timed_out", "since": since, "new": []}
        return wechat_wait.wait_new(since=since, read=read, event=event, settle_seconds=args.settle_seconds,
                                    max_minutes=remaining / 60, include_self=args.include_self,
                                    matching_only=matching_only)
    finally:
        if presence is not None:
            presence.close()


def _finish_wait(result, read, *, matching_only=False):
    """After the connection closes: recheck access, then read what the wait ended on."""
    import wechat_wait

    _check_personal_access()
    since = result.get("since", 0)
    if matching_only and result["status"] in {"new_messages", "timed_out", "login_restored", "connection_lost", "login_required"}:
        try:
            result["new"] = wechat_wait.read_new(read, since)
            if result["status"] == "new_messages" and not result["new"]:
                result.update(status="read_failed", finalReadError="watch_match_no_longer_visible")
        except Exception as exc:
            if getattr(exc, "details", {}).get("status") == "locked":
                raise
            result["finalReadError"] = str(exc)
            if result["status"] in {"new_messages", "timed_out"}:
                result["status"] = "read_failed"
    elif result["status"] in {"new_messages", "timed_out", "login_restored"}:
        result["new"] = wechat_wait.read_new(read, since)
    elif result["status"] in {"connection_lost", "login_required"}:
        # The local record does not need the login, and the caller still needs what arrived.
        try:
            result["new"] = wechat_wait.read_new(read, since)
        except Exception as exc:
            result["finalReadError"] = str(exc)
    return result


def _wait_report(result, since, info, started):
    finished, messages = time.time(), result.get("new", [])
    first = next((m for m in messages if str(m.get("serverId")) == info.get("firstEventId")), None)
    if "firstEventReceivedAt" in info:
        info["firstEventDelaySeconds"] = info["firstEventReceivedAt"] - first["createTime"] if first else None
        info["firstEventReceivedAt"] = _paced_moment(info["firstEventReceivedAt"])
    return {**result, **info, "now": _paced_moment(finished), "since": _paced_moment(since),
            "waitedSeconds": round(finished - started, 3), "new": [_paced_brief(m, finished) for m in messages],
            "nextSince": _paced_moment(max((m["createTime"] for m in messages), default=since))}


def command_wait_new(args):
    import wechat_helper as helper
    import wechat_wait
    watch = _watch_query(args)
    started, since = time.time(), _parse_time(args.since, default=0)
    info, session, result = {"pushAvailable": False}, None, {}
    def read():
        if watch and since >= int(time.time()):
            return []
        start = since + 1 if watch else since
        return [m for m in _paced_read(args, target, "--since", _paced_moment(start)) if m["createTime"] > since]
    try:
        if not all(0 < value < float("inf") for value in (args.settle_seconds, args.max_minutes)):
            raise ProductError("wait_intervals_must_be_positive_and_finite")
        _check_personal_access()
        config_path = _resolve_config_path(args.config)
        config = _read_config(config_path)
        target = _helper_target(args, config, config_path)
        session = _paced_session(helper, args, config, event_targets=(target,))
        with redirect_stdout(sys.stderr):
            try:
                login = "logged_in"
                if args.wait_login:
                    login = wechat_wait.wait_login(
                        ready=session.login_ready, max_minutes=args.max_minutes,
                        stopped=lambda: bool(args.stop_file and args.stop_file.exists()))
                if login == "logged_in":
                    deadline = time.monotonic() + args.max_minutes * 60
                    try:
                        _connect_after_send_turn(helper, session, args, deadline, watch_target=target if watch else None)
                    except ProductError as exc:
                        if exc.details.get("status") not in ("timed_out", "stopped"):
                            raise
                        result = {"status": exc.details["status"], "since": since, "new": []}
                    else:
                        info.update(pushAvailable=True, connectedSeconds=round(time.time() - started, 3))
                        result = _wait_on_session(args, session, target, since, read, info, deadline=deadline)
                elif login == "timed_out":
                    result = {"status": "login_required", "since": since, "new": [],
                              "error": "helper_account_logged_out", "requiredAction": helper.OWNER_RELOGIN}
                else:
                    result = {"status": login, "since": since, "new": []}
            finally:
                info["cleanup"] = session.close()
        result = _finish_wait(result, read, matching_only=bool(watch))
        if watch and result["status"] != "locked":
            info.update(account=args.account, target=target,
                        watch={"query": watch, "gaps": getattr(args, "_watch_gaps", {})})
    except (Exception, KeyboardInterrupt) as exc:
        details = getattr(exc, "details", {})
        failed = "login_required" if details.get("requiredAction") == helper.OWNER_RELOGIN else (
            "read_failed" if info["pushAvailable"] else "connection_lost")
        result = {"status": "stopped" if isinstance(exc, KeyboardInterrupt) else failed, "error": str(exc), **details}
    result = _wait_report(result, since, info, started)
    sys.stdout.buffer.write(_canonical_bytes(result))
    return 0 if result["status"] in WAIT_OK_STATUSES else 2


def _add_wait_arguments(command):
    command.add_argument("--settle-seconds", type=float, default=15)
    command.add_argument("--max-minutes", type=float, default=1440)
    command.add_argument("--include-self", action="store_true")
    command.add_argument("--stop-file", type=Path, help="exit cleanly when this file exists")


def _add_watch_arguments(command):
    command.add_argument("--watch-me", action="store_true", help="check native @ or quotes of me and marked @ text clues")
    command.add_argument("--watch-name", action="append", help="match a name in the incoming text (repeatable)")
    command.add_argument("--watch-topic", action="append", help="all words in one message, repeat for alternatives")


def _add_helper_commands(commands):
    helper = commands.add_parser("helper", help="on-demand native sends and scoped live sessions")
    actions = helper.add_subparsers(dest="helper_action", required=True, parser_class=ReceiptArgumentParser)
    action_names = ("status", "capabilities", "session", "send-text", "send-paced", "send-at-text", "send-image",
                    "send-file", "send-emoticon", "send-voice", "receive", "friend-requests", "accept-friend",
                    "group-members", "invite-group-members", "create-group", "add-friend", "contacts",
                    "read-moments", "publish-moments", "interact-moments")
    for action in action_names:
        command = actions.add_parser(action)
        command.add_argument("--helper-config")
        command.set_defaults(handler=command_helper)
        if action in {"status", "capabilities"}:
            continue
        _add_config_argument(command)
        command.add_argument("--account", choices=ACCOUNT_LABELS, required=True)
        if action == "session" or action == "receive":
            command.add_argument("--event-target", action="append", help="explicit native event target; default filehelper")
        if action == "session":
            command.add_argument("--realtime", action="store_true", help="prepare task-scoped ASR and enable exact read-context")
            command.add_argument("--asr-root", type=Path, help="explicit ChineseASR project root for realtime mode")
        if action.startswith("send-") or action in {"group-members", "invite-group-members"}:
            target = command.add_mutually_exclusive_group(required=True)
            target.add_argument("--target", help="explicit native WeChat ID or filehelper")
            target.add_argument("--contact", help="exact existing contact name or personal alias")
            command.add_argument("--chat-type", choices=("group", "private"))
        if action == "send-paced":
            command.set_defaults(handler=command_send_paced)
            command.add_argument("--since", required=True, help="last message already read (ISO; naive values use Asia/Shanghai); anything newer stops the send")
            command.add_argument("--bubble", action="append", required=True, help="one message bubble; repeat in order")
            command.add_argument("--cpm", type=float, default=paced.CHARS_PER_MINUTE, help="typing speed in characters per minute")
            command.add_argument("--think", type=float, nargs=2, default=paced.NEXT_THINK_SECONDS, help="seconds of thinking before each later bubble (min max)")
            command.add_argument("--not-before", help="send the first bubble at this ISO time; naive values use Asia/Shanghai")
            command.add_argument("--send", action="store_true", help="actually send; without it only print the plan")
            command.add_argument("--wait-after", action="store_true", help="after sending, keep the same connection and wait for the reply like wait-new")
            _add_wait_arguments(command)
        if action in {"send-text", "send-at-text"}:
            text = command.add_mutually_exclusive_group(required=True)
            text.add_argument("--text")
            text.add_argument("--text-file", help="UTF-8 text file, at most 1023 encoded bytes")
        if action in {"send-image", "send-file", "send-emoticon", "send-voice"}:
            command.add_argument("--path", required=True)
        if action in {"send-at-text", "invite-group-members", "create-group"}:
            command.add_argument("--member", action="append", required=True, help="explicit native member ID; repeat")
        if action == "accept-friend":
            command.add_argument("--request-id", required=True)
        if action == "receive":
            command.add_argument("--seconds", type=float, default=1)
            command.add_argument("--limit", type=int, default=40)


def _add_chat_window_arguments(command: argparse.ArgumentParser, *, reading: bool) -> None:
    _add_config_argument(command)
    command.add_argument("--account", choices=("auto", *ACCOUNT_LABELS), default="auto")
    command.add_argument("--contact", required=True)
    command.add_argument("--chat-type", choices=("group", "private"))
    command.add_argument(
        "--since", help="inclusive ISO date/time; naive values use Asia/Shanghai"
    )
    command.add_argument(
        "--until", help="inclusive ISO date/time; fixed across continuation pages"
        + ("; YYYY-MM-DD includes the entire Beijing date" if reading else "")
    )


def _add_context_arguments(command: argparse.ArgumentParser, *, reading: bool = False) -> None:
    _add_chat_window_arguments(command, reading=reading)
    command.add_argument(
        "--around",
        help="select messages nearest this ISO date/time within the requested window",
    )
    command.add_argument(
        "--contains",
        help="match decoded text in this page; follow continuation while status is partial",
    )
    command.add_argument(
        "--self-only",
        action="store_true",
        default=None,
        help="page through native self messages and unresolved senders; quoted targets remain available, use ordinary --around context for other replies",
    )
    command.add_argument(
        "--cursor",
        help="opaque continuation.cursor from the same account, contact and query",
    )
    command.add_argument(
        "--byte-limit",
        type=int,
        default=MAX_OUTPUT_BYTES,
        help="stdout JSON budget, 32768-524288 bytes; files retain full selected text",
    )
    command.add_argument("--lookback-days", type=int, default=7)
    command.add_argument(
        "--scan-limit",
        type=int,
        default=120,
        help="maximum messages examined per page, 1-500 (default: 120)",
    )
    command.add_argument(
        "--return-limit",
        type=int,
        default=24,
        help="maximum context messages returned, 1-80 (default: 24)",
    )


def parser() -> argparse.ArgumentParser:
    root = ReceiptArgumentParser(
        description=(
            "Read ordered local WeChat context and materialize precisely bound "
            "media for downstream AI and other projects."
        )
    )
    commands = root.add_subparsers(
        dest="command", required=True, parser_class=ReceiptArgumentParser
    )
    _add_helper_commands(commands)
    wait = commands.add_parser("wait-new", help="wait for scoped native events, then return local message context")
    _add_config_argument(wait)
    wait.add_argument("--account", choices=ACCOUNT_LABELS, required=True)
    target = wait.add_mutually_exclusive_group(required=True)
    target.add_argument("--target")
    target.add_argument("--contact")
    wait.add_argument("--chat-type", choices=("group", "private"))
    wait.add_argument("--since", required=True)
    _add_wait_arguments(wait)
    _add_watch_arguments(wait)
    wait.add_argument("--wait-login", action="store_true", help="if the account is logged out, hold without connecting and return login_restored once it is back")
    wait.set_defaults(handler=command_wait_new, helper_config=None)
    commitments = commands.add_parser(
        "identity-commitments",
        help="derive account and Moments SHA-256 commitments from one existing protected source carrier",
    )
    commitments.add_argument("--config-path", required=True)
    commitments.add_argument("--local-state-path", required=True)
    commitments.set_defaults(handler=command_identity_commitments)

    stickers.register(commands, command_sticker, ACCOUNT_LABELS)
    alias = commands.add_parser("alias", help="manage local personal names bound to native chats")
    actions = alias.add_subparsers(dest="alias_action", required=True, parser_class=ReceiptArgumentParser)
    for action in ("add", "list", "remove"):
        command = actions.add_parser(action)
        _add_config_argument(command)
        command.add_argument("--account", choices=("auto", *ACCOUNT_LABELS), default="auto")
        command.add_argument("--name", required=action != "list")
        if action == "add":
            command.add_argument("--contact", required=True)
            command.add_argument("--chat-type", choices=("group", "private"))
        if action == "remove":
            command.add_argument("--native-id")
        command.set_defaults(handler=command_alias)

    context = commands.add_parser("context", help="read one bounded chat context")
    _add_context_arguments(context, reading=True)
    _add_watch_arguments(context)
    context.add_argument("--timings", action="store_true",
                         help="write read stage timings and cache counts as JSON to stderr")
    context.set_defaults(handler=command_context)

    search = commands.add_parser("search", help="find text across local group and private chats")
    _add_config_argument(search)
    search.add_argument("--account", choices=(*ACCOUNT_LABELS, "both"), default="both")
    search.add_argument("--chat-type", choices=("group", "private"), help="default: both")
    search.add_argument("--keyword", required=True, action="append",
                        help="match all words in one message, in any order; repeat for alternatives")
    search.add_argument("--since", help="inclusive ISO date/time, defaults to seven days before --until")
    search.add_argument("--until", help="inclusive ISO date/time, date includes the full day")
    search.add_argument("--self-only", action="store_true", help="retain self and unresolved senders")
    search.add_argument("--by-chat", action="store_true", help="show the newest hit and count per chat")
    search.add_argument("--limit", type=int, default=20, help="newest hits first, 1-80")
    search.add_argument("--offset", type=int, default=0, help="skip hits; repeat the first page's --since and --until")
    search.set_defaults(handler=command_search)

    timeline = commands.add_parser("commitment-timeline", help="trace agreement clues and quoted replies in one local chat")
    _add_chat_window_arguments(timeline, reading=True)
    timeline.add_argument("--limit", dest="scan_limit", type=int, default=120,
                          help="most recent messages to scan in the window, 1-500 (default: 120)")
    timeline.add_argument("--keyword", help="anchor on this text, retaining quoted replies and follow-up clues")
    timeline.set_defaults(handler=command_commitment_timeline, lookback_days=7, around=None, contains=None)

    reply = commands.add_parser("reply-context", help="inspect an exact local message, its replies and a mention preview")
    _add_config_argument(reply)
    reply.add_argument("--account", choices=ACCOUNT_LABELS, required=True)
    reply.add_argument("--target", required=True, help="native chat ID, no alias or name matching")
    reply.add_argument("--server-id", required=True, help="native server message ID in this chat")
    reply.add_argument("--limit", type=int, default=30, help="nearby messages to scan, 1-80 (default: 30)")
    reply.add_argument("--text", help="optional @ preview for the original group sender, never sent")
    reply.set_defaults(handler=command_reply_context)

    changes = commands.add_parser(
        "changes",
        help="discover complete current local session candidates since a time",
    )
    _add_config_argument(changes)
    changes.add_argument("--account", choices=(*ACCOUNT_LABELS, "both"), required=True)
    changes.add_argument("--check-login", action="store_true", help="read the bound account's login state without connecting")
    changes.add_argument("--since", required=True, help="inclusive ISO date/time")
    changes.add_argument(
        "--until", help="inclusive ISO date/time; defaults to this call's fixed cutoff"
    )
    changes.set_defaults(handler=command_changes)

    reading = commands.add_parser(
        "export-context",
        help="materialize one ordered conversation page and its local media for AI or other projects",
    )
    _add_context_arguments(reading)
    reading.add_argument(
        "--output",
        required=True,
        help="new reading-package directory; existing content is preserved",
    )
    reading.add_argument(
        "--html",
        action="store_true",
        help="also create an optional offline HTML view; not required for AI consumption",
    )
    reading.add_argument(
        "--local-only",
        action="store_true",
        help="materialize only existing local media; never request native emoji CDN bytes",
    )
    reading.set_defaults(handler=command_export_context)

    doctor = commands.add_parser(
        "doctor", help="check local readiness without reading WeChat message bodies"
    )
    _add_config_argument(doctor)
    doctor.add_argument(
        "--environment-only",
        action="store_true",
        help="do not open settings or account configuration",
    )
    doctor.set_defaults(handler=command_doctor)

    verify_export = commands.add_parser(
        "verify-export",
        help="verify one existing export offline; report only, never repair it",
    )
    verify_export.add_argument("--output", required=True)
    verify_export.set_defaults(handler=command_verify_export)

    live = commands.add_parser("live-snapshot", help="summarize existing offline archives without opening WeChat")
    live.add_argument("--exports", required=True)
    live.add_argument("--verify", action="store_true")
    live.add_argument("--public-copy")
    live.add_argument("--companion-doc")
    live.add_argument("--owner-output")
    from wechat_live import command as live_command
    live.set_defaults(handler=live_command)

    moments = commands.add_parser(
        "moments", help="read a bounded view of Moments cached on this device"
    )
    _add_config_argument(moments)
    moments.add_argument("--account", choices=ACCOUNT_LABELS, required=True)
    moments_subject = moments.add_mutually_exclusive_group()
    moments_subject.add_argument("--contact")
    moments_subject.add_argument(
        "--self", action="store_true", help="read this account's own cached Moments"
    )
    moments.add_argument("--since")
    moments.add_argument("--until")
    moments.add_argument("--lookback-days", type=int, default=30)
    moments.add_argument("--limit", type=int, default=20)
    moments.set_defaults(handler=command_moments)

    sync_contact = commands.add_parser(
        "sync-contact",
        help=(
            "create or incrementally refresh one completed contact export; "
            "not a crash resume"
        ),
    )
    _add_config_argument(sync_contact)
    sync_contact.add_argument(
        "--account", choices=("auto", *ACCOUNT_LABELS), default="auto"
    )
    sync_contact.add_argument("--contact", required=True)
    sync_contact.add_argument("--chat-type", choices=("group", "private"))
    sync_contact.add_argument("--output")
    sync_contact.add_argument(
        "--overlap-seconds",
        type=int,
        default=DEFAULT_INCREMENT_OVERLAP_SECONDS,
        help="bounded overlap used after the first run",
    )
    sync_contact.add_argument(
        "--full-reconcile",
        action="store_true",
        help=(
            "rescan all currently local history for a completed export; "
            "not restore or import"
        ),
    )
    sync_contact.set_defaults(handler=command_sync_contact)

    sync_moments = commands.add_parser(
        "sync-moments",
        help="create or refresh one completed current-cache snapshot; not crash resume",
    )
    _add_config_argument(sync_moments)
    sync_moments.add_argument("--account", choices=ACCOUNT_LABELS, required=True)
    sync_moments_subject = sync_moments.add_mutually_exclusive_group()
    sync_moments_subject.add_argument("--contact")
    sync_moments_subject.add_argument(
        "--self", action="store_true", help="export this account's own cached Moments"
    )
    sync_moments.add_argument("--output")
    sync_moments.set_defaults(handler=command_sync_moments)

    media = commands.add_parser(
        "media-open", help="open one exact media locator as a readable local file"
    )
    _add_config_argument(media)
    media.add_argument("--account", choices=ACCOUNT_LABELS, required=True)
    media.add_argument("--locator", required=True)
    media.add_argument("--output", required=True)
    media.add_argument(
        "--local-only",
        action="store_true",
        help="do not request an exact native emoji CDN item when local bytes are unavailable",
    )
    media.add_argument(
        "--voice-wav",
        action="store_true",
        help="decode an exact Tencent/WeChat SILK voice payload to WAV",
    )
    media.set_defaults(handler=command_media_open)

    preserve = commands.add_parser(
        "preserve",
        help=(
            "create one explicit preservation bundle with precisely bound local media"
        ),
    )
    _add_context_arguments(preserve)
    preserve.add_argument("--output", required=True)
    preserve.set_defaults(handler=command_preserve)
    part = commands.add_parser(
        "message-part",
        help="continue one long text field without silently dropping bytes",
    )
    _add_config_argument(part)
    part.add_argument("--account", choices=ACCOUNT_LABELS, required=True)
    part.add_argument("--contact", required=True)
    part.add_argument("--cursor", required=True)
    part.add_argument(
        "--limit", type=int, default=16384, help="Unicode characters, maximum 32768"
    )
    part.set_defaults(handler=command_message_part)
    repair = commands.add_parser(
        "repair-media",
        help="retry missing local media and WAVs in one named archive, without rescanning history",
    )
    _add_config_argument(repair)
    repair.add_argument("--account", choices=ACCOUNT_LABELS, required=True)
    repair.add_argument("--contact", required=True)
    repair.add_argument("--output", required=True)
    repair.add_argument("--message-id")
    repair.add_argument("--kind", choices=("image", "emoji", "voice", "video", "file"))
    repair.set_defaults(handler=command_repair_media)
    recovery = commands.add_parser(
        "recover-export",
        help="inspect or recover one interrupted archive publication, offline",
    )
    recovery.add_argument("--output", required=True)
    recovery.add_argument(
        "--action", choices=("inspect", "rollback", "complete"), default="inspect"
    )
    recovery.set_defaults(handler=command_recover_export)
    scratch = commands.add_parser(
        "temp-status",
        help="inspect disposable scratch metadata or clean one exact inactive session",
    )
    scratch.add_argument(
        "--root",
        required=True,
        help="parent configured as WECHAT_DIRECT_TEMP_ROOT or task TEMP",
    )
    scratch.add_argument("--session")
    scratch.add_argument("--clean", action="store_true")
    scratch.set_defaults(handler=command_scratch)
    return root


def _failure_details(exc: Exception) -> dict[str, Any]:
    """Give callers a bounded recovery hint without exposing exception payloads."""

    reason = str(exc)
    retryable = False
    if (
        reason == "source_changed_during_sync_retry"
        or type(exc).__name__ == "SnapshotCopyError"
    ):
        action = "retry_same_command"
        retryable = True
    elif (
        reason.startswith("context_cursor_") or reason == "message_page_cursor_invalid"
    ):
        action = "restart_context_without_cursor"
    elif reason in {
        "time_value_invalid",
        "time_window_reversed",
        "search_keyword_empty",
        "watch_explicit_account_required",
        "watch_selector_conflict",
        "watch_term_empty",
        "search_page_invalid",
        "search_fixed_until_required",
        "scan_limit_invalid",
        "return_limit_invalid",
        "lookback_days_invalid",
        "context_anchor_outside_requested_window",
        "moments_limit_invalid",
        "moments_time_window_reversed",
        "changes_until_after_snapshot_cutoff",
    }:
        action = "correct_query_arguments"
    elif reason in {
        "archive_recovery_required",
        "archive_staged_not_ready",
        "archive_recovery_state_ambiguous",
    }:
        action = "inspect_recover_export_for_this_exact_output"
    elif reason == "archive_already_published_use_complete":
        action = "verify_output_then_recover_export_complete"
    elif reason in {"archive_operation_running", "archive_changed_during_transaction"}:
        action = "wait_for_existing_operation_then_retry_same_output"
        retryable = True
    elif reason == "archive_output_in_use":
        action = "close_archive_readers_and_retry_same_output"
        retryable = True
    elif reason.startswith("message_part_"):
        action = "reread_context_and_use_new_segment_cursor"
    elif reason in {
        "cli_arguments_invalid",
        "context_byte_limit_invalid",
        "scratch_exact_session_required",
        "scratch_session_invalid",
    }:
        action = "correct_query_arguments"
    elif reason == "context_metadata_too_large_use_export_context":
        action = "export_context_to_an_explicit_new_directory"
    elif reason.startswith("archive_verification_failed"):
        action = "verify_existing_export_before_rebuilding"
    elif reason.startswith("repair_"):
        action = "check_exact_contact_archive_and_media_selection"
    elif reason == "contact_not_found":
        action = "check_exact_contact_and_account"
    elif reason == "wechat_account_not_configured":
        action = "choose_configured_account_or_add_requested_slot"
    elif reason in {
        "media_output_already_exists",
        "media_output_incomplete_exists",
        "voice_decode_output_already_exists",
        "reading_output_already_exists",
    }:
        action = "inspect_existing_output_or_choose_new_output"
    elif reason == "reading_account_changed_during_export":
        action = "check_configured_local_reader"
    elif reason == "sync_output_not_initialized":
        action = "inspect_incomplete_export_or_choose_empty_output"
    elif reason == "sync_already_running_or_stale_lock":
        action = "inspect_export_lock_and_running_process"
    elif (reason.startswith("sync_") and "mismatch" in reason) or reason.startswith(
        "export_"
    ):
        action = "verify_existing_export_before_rebuilding"
    elif reason in {"session_database_unavailable", "contact_database_unavailable", "message_database_unavailable"}:
        action = "check_selected_account_local_database"
    elif type(exc).__name__ == "SessionMessageDatabaseMissingError":
        action = "check_selected_chat_local_history"
    elif reason == "image_not_stored_locally":
        action = "open_this_chat_in_desktop_wechat_to_load_image_or_retry_later"
        retryable = True
    elif isinstance(exc, WeChatDirectError):
        action = "check_configured_local_reader"
    elif isinstance(exc, ProductError) and reason.startswith("wechat_"):
        action = "run_doctor"
    else:
        action = "inspect_error_before_retrying"
    result: dict[str, Any] = {"retryable": retryable, "nextAction": action}
    if isinstance(exc, WeChatDirectError) and reason in {
        "image_not_stored_locally",
        "session_database_unavailable",
        "contact_database_unavailable",
        "message_database_unavailable",
        "message_identity_is_conflicting",
        "incremental_time_index_unavailable",
        "incremental_sort_seq_index_unavailable",
        "bounded_context_sort_index_unavailable",
        "sort_seq_cursor_regressed_requires_full_reconcile",
    }:
        result["reason"] = reason
    return result


def main(argv: list[str] | None = None) -> int:
    try:
        args = parser().parse_args(argv)
        return int(args.handler(args))
    except KeyboardInterrupt:
        sys.stdout.buffer.write(
            _canonical_bytes(
                {
                    "status": "failed",
                    "error": "operation_interrupted",
                    "retryable": False,
                    "nextAction": "inspect_interrupted_operation_and_output",
                }
            )
        )
        return 130
    except Exception as exc:
        message = str(exc)
        if message.startswith("contact_ambiguous:"):
            candidates = json.loads(message.split(":", 1)[1])
            payload = {
                "status": "needs_choice",
                "error": "contact_ambiguous",
                "candidates": candidates,
            }
        else:
            payload = {
                "status": "failed",
                "error": message
                if isinstance(exc, (ProductError, StorageError))
                or (
                    isinstance(exc, ValueError)
                    and message
                    in {
                        "message_page_cursor_invalid",
                        "moments_limit_invalid",
                        "moments_time_window_reversed",
                    }
                )
                else type(exc).__name__,
            }
            payload.update(_failure_details(exc))
        payload.update(getattr(exc, "details", {}))
        sys.stdout.buffer.write(_canonical_bytes(payload))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
