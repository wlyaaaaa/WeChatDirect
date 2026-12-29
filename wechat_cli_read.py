"""Read-only search, context, timeline, reply, moments, sticker and media-open commands."""

from __future__ import annotations

import argparse
import base64
import binascii
import dataclasses
import heapq
import json
import os
import re
import sqlite3
import unicodedata
from contextlib import ExitStack, redirect_stdout
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator, Mapping, TYPE_CHECKING
from wechat_source import read_stage

if TYPE_CHECKING:
    from wechat_source import DirectWeChatReader


def _cli():
    import wechat_cli

    return wechat_cli


def _contact_match_fields(contact: Mapping[str, Any]) -> tuple[str, ...]:
    cli = _cli()
    builtin_names = (
        ("文件传输助手", "file transfer assistant", "file_transfer_assistant")
        if str(contact.get("nativeId") or "").casefold() == "filehelper"
        else ()
    )
    return tuple(
        item
        for item in (
            cli._normalize_name(contact.get("remark")),
            cli._normalize_name(contact.get("nickname")),
            cli._normalize_name(contact.get("alias")),
            cli._normalize_name(contact.get("nativeId")),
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

    cli = _cli()
    session_items = reader.list_sessions()
    label_directory_gap: str | None = None
    try:
        labels = {
            str(item["nativeId"]): dict(item)
            for item in reader.list_contacts(include_unregistered=True)
            if item.get("nativeId")
        }
    except cli.WeChatDirectError:
        labels = {}
        label_directory_gap = "contact_directory_unavailable"

    candidates: list[dict[str, Any]] = []
    excluded_before_since = 0
    for session in session_items:
        native_id = str(session.get("id") or session.get("username") or "")
        if not native_id:
            continue
        last_timestamp = cli._known_session_timestamp(session.get("lastTimestamp"))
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
            item = cli._safe_contact(contact, account)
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
    cli = _cli()
    try:
        import wechat_helper as helper
        with redirect_stdout(cli.sys.stderr):
            session = cli._paced_session(helper, SimpleNamespace(account=label, helper_config=None), config)
            return "logged_in" if session.login_ready() else "login_required"
    except Exception:
        # Optional helper unavailable: local session metadata is still useful.
        return "unknown"


def command_changes(args: argparse.Namespace) -> int:
    """Discover complete current session candidates for a bounded time window."""

    cli = _cli()
    cutoff_s = int(cli.time.time())
    since_s = cli._parse_time(args.since, default=cutoff_s)
    until_s = cli._parse_time(args.until, default=cutoff_s)
    if since_s > until_s:
        raise cli.ProductError("time_window_reversed")
    if until_s > cutoff_s:
        raise cli.ProductError("changes_until_after_snapshot_cutoff")

    config = cli._read_config(cli._resolve_config_path(getattr(args, "config", None)))
    check_login = getattr(args, "check_login", False)
    if check_login:
        cli._check_personal_access()
    selected_accounts = tuple(config) if args.account == "both" else (args.account,)
    accounts: dict[str, dict[str, Any]] = {}
    for label in selected_accounts:
        reader = cli._reader(cli._account_config(config, label), cutoff_s)
        try:
            accounts[label] = cli._changes_account_result(
                reader,
                account=label,
                since_s=since_s,
                until_s=until_s,
                cutoff_s=cutoff_s,
            )
            if check_login:
                accounts[label]["loginStatus"] = cli._changes_login_status(config, label)
        finally:
            reader.close()

    cli.sys.stdout.buffer.write(
        cli._canonical_bytes(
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
    cli = _cli()
    def matching(text):
        folded = unicodedata.normalize("NFKC", text).casefold()
        return folded, [words for words in terms if all(word in folded for word in words)]

    discovery = cli._changes_account_result(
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
        latestSessionTime=cli._paced_moment(latest) if latest else None,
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
                    native_id, since_s=since, end_s=until, limit=cli.MAX_SCAN_MESSAGES,
                    allow_unindexed_time_fallback=True, before_key=before,
                    self_only=args.self_only, search_match=lambda text: matching(text)[1],
                )
            except cli.SessionMessageDatabaseMissingError:
                counts["noLocalHistory"] += 1
                break
            except (cli.WeChatDirectError, cli.StorageError, OSError, sqlite3.Error) as exc:
                counts["failedChats"] += 1
                if len(counts["failures"]) < 8:
                    counts["failures"].append({"contact": native_id, "error": type(exc).__name__})
                break
            counts["scannedMessages"] += len(page["messages"])
            for message in reversed(page["messages"]):
                if message.get("contentGap"):
                    counts["unreadableContent"] += 1
                text = cli._search_text(message, group)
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
                        except (cli.WeChatDirectError, sqlite3.Error, OSError):
                            counts["labelGaps"] += 1
                sender = cli._sender_receipt(message, contacts=members, selected_contact=chat, account=label)
                position = min(folded.index(word) for words in matched for word in words)
                hit = {
                    "account": label, "chatType": "group" if group else "private",
                    "chat": chat["displayName"], "contact": native_id,
                    "time": cli._paced_moment(message["createTime"]),
                    "nativeId": cli._message_native_id(message),
                    "sender": sender["displayName"], "senderRole": sender["role"],
                    "senderId": sender["nativeId"], "type": message["type"],
                    "excerpt": cli._search_excerpt(text, position),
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
    cli = _cli()
    from threading import Lock

    terms = [tuple(cli._normalize_name(value).split()) for value in args.keyword]
    if not all(terms):
        raise cli.ProductError("search_keyword_empty")
    if not 1 <= args.limit <= cli.MAX_RETURN_MESSAGES or args.offset < 0:
        raise cli.ProductError("search_page_invalid")
    cutoff = int(cli.time.time())
    end = args.until
    if end and re.fullmatch(r"\d{4}-\d{2}-\d{2}", end.strip()):
        end = end.strip() + "T23:59:59"
    requested_end = cli._parse_time(end, default=cutoff)
    if args.offset and (not end or requested_end > cutoff):
        raise cli.ProductError("search_fixed_until_required", nextAction="reuse_first_page_since_and_until")
    until = min(cutoff, requested_end)
    since = cli._parse_time(args.since, default=until - 7 * 86400)
    if since > until:
        raise cli.ProductError("time_window_reversed")
    cli._check_personal_access()
    config = cli._read_config(cli._resolve_config_path(args.config))
    labels = tuple(config) if args.account == "both" else (args.account,)
    accounts = {label: {} for label in labels}
    login_lock = Lock()

    def account_hits(label):
        counts = accounts[label]
        try:
            with cli._reader(cli._account_config(config, label), cutoff) as reader:
                # The login probe redirects process-wide stdout. Never overlap probes.
                with login_lock:
                    counts["loginStatus"] = cli._changes_login_status(config, label)
                yield from cli._search_hits(reader, label, args, since, until, terms, counts)
            incomplete = (counts["failedChats"] or counts["unreadableContent"]
                          or (counts["candidateChats"] and not counts["searchedChats"]))
            counts["status"] = "partial" if incomplete else "success"
        except (cli.ProductError, cli.WeChatDirectError, cli.StorageError, OSError, sqlite3.Error) as exc:
            counts.update(status="failed", error=str(exc) if isinstance(exc, cli.ProductError) else type(exc).__name__)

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
        results = list(islice(merged, min(size, cli.sys.maxsize)))
    total = sum(item.get("matches", 0) for item in accounts.values())
    chats = sum(item.get("matchingChats", 0) for item in accounts.values())
    available = chats if args.by_chat else total
    statuses = {item["status"] for item in accounts.values()}
    status = "success" if statuses == {"success"} else "failed" if statuses == {"failed"} else "partial"
    result = {
        "format": "wechat-direct-search.v1", "status": status,
        "scope": "current_local_sessions_readable_text",
        "since": cli._paced_moment(since), "until": cli._paced_moment(until),
        "selfOnly": args.self_only, "accounts": accounts, "totalMatches": total,
        "byChat": args.by_chat, "matchingChats": chats,
        "offset": args.offset, "nextOffset": len(results) if len(results) < available else None,
        "hits": [hit for _, hit in results[args.offset:]],
    }
    cli.sys.stdout.buffer.write(cli._canonical_bytes(result))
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
    cli = _cli()
    normalized = cli._normalize_name(query)
    if not normalized:
        raise cli.ProductError("contact_name_required")
    labels = tuple(config) if account == "auto" else (account,)
    readers: dict[str, DirectWeChatReader] = {}
    contacts: list[tuple[str, dict[str, Any]]] = []
    all_contacts: list[tuple[str, dict[str, Any]]] = []
    entries = cli._read_aliases(aliases_path or cli._aliases_path()) if use_aliases else []
    loose_query = cli._loose_name(query)

    def names(contact: Mapping[str, Any]) -> tuple[str, ...]:
        return tuple(
            value for key in ("remark", "nickname", "alias")
            if (value := cli._loose_name(contact.get(key)))
        )

    def candidate(label: str, item: Mapping[str, Any]) -> dict[str, Any]:
        result = cli._safe_contact(item, label)
        resolution = result.pop("resolution", None) or item["resolution"]
        result["matchKind"] = resolution["matchKind"]
        if resolution["matchKind"] == "group_member":
            result["matchedMembers"] = resolution["matchedMembers"]
            result["memberCount"] = item["_memberCount"]
        return result

    try:
        for label in labels:
            reader = cli._reader(cli._account_config(config, label), cutoff_s)
            readers[label] = reader
            # Auto must still evaluate every account. Each continuation is
            # pinned to one slot and rechecks its native identity in _reader.
            if pages is not None and len(labels) == 1:
                key = (label, config[label], query, chat_type, entries,
                       reader.contact_directory_version())
                if pages.target_key == key and pages.target is not None:
                    cli.count_read("targetReuses")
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
        matches, stale = cli._alias_matches(entries, all_contacts, labels, query, chat_type)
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
                                  if normalized == cli._normalize_name(item.get("nativeId"))] or contacts
            for label, contact in layer_contacts:
                matched_members: list[str] = []
                if kind == "exact":
                    matched = normalized in cli._contact_match_fields(contact)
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
                        suggestions.append({**cli._safe_contact(item, label), "similarity": round(similarity, 4)})
                suggestions.sort(key=lambda item: (item["similarity"], cli._known_session_timestamp(item.get("lastTimestamp")) or 0), reverse=True)
                raise cli.ProductError("contact_not_found", suggestions=suggestions[:5], **details)
            matches.sort(key=lambda match: cli._known_session_timestamp(match[1].get("lastTimestamp")) or 0, reverse=True)
            candidates = [candidate(label, item) for label, item in matches[:20]]
            raise cli.ProductError(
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

    cli = _cli()
    if account not in cli.ACCOUNT_LABELS:
        raise cli.ProductError("moments_explicit_account_required")
    if self_requested and query:
        raise cli.ProductError("moments_subject_selector_conflict")
    selected = cli._account_config(config, account)
    reader = cli._reader(selected, cutoff_s)
    try:
        if self_requested:
            cli._verify_moments_self_identity(selected, reader)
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
        normalized = cli._normalize_name(query)
        if not normalized:
            return account, reader, None

        aliases, stale = cli._alias_matches(
            cli._read_aliases(aliases_path or cli._aliases_path()),
            [(account, dict(item)) for item in reader.list_contacts()],
            (account,), str(query), "private",
        )
        details = {"staleAliases": stale} if stale else {}
        if len(aliases) == 1:
            aliases[0][1]["resolution"].update(details)
            return account, reader, aliases[0][1]
        if aliases:
            raise cli.ProductError("contact_ambiguous:" + json.dumps([
                {**cli._safe_contact(item, account), "matchKind": "alias"} for _, item in aliases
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
                cli._contact_match_fields(item)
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
            fields.add(cli._normalize_name(native_id))
            if nickname:
                fields.add(cli._normalize_name(nickname))
                if item.get("displayName") == native_id:
                    item["displayName"] = nickname
                    item["nickname"] = nickname

        matches = [
            candidates[native_id]
            for native_id, fields in match_fields.items()
            if normalized in fields
        ]
        if len(matches) != 1:
            raise cli.ProductError(
                "contact_not_found"
                if not matches
                else "contact_ambiguous:"
                + json.dumps(
                    [cli._safe_contact(item, account) for item in matches],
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
    cli = _cli()
    if not value:
        return default
    normalized = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise cli.ProductError("time_value_invalid") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=cli.LOCAL_TIMEZONE)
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
    cli = _cli()
    result = dict(message)
    result.pop("_pageKey", None)
    if result.get("serverId") is not None:
        result["serverId"] = str(result["serverId"])
    result["senderIdentityVersion"] = cli.SENDER_IDENTITY_VERSION
    message_body = dict(result)
    message_body.pop("atUsers", None)  # optional display metadata must not change a message's digest
    result["nativeId"] = cli._message_native_id(message)
    result["messageSha256"] = cli._sha256(cli._canonical_bytes(message_body))
    result["sender"] = cli._sender_receipt(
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
    cli = _cli()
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
            raise cli.ProductError("message_text_anchor_not_found")
    elif around_s is not None:
        timed = [
            (abs(int(item.get("createTime") or 0) - around_s), index)
            for index, item in enumerate(messages)
            if item.get("createTime") is not None
        ]
        if not timed:
            raise cli.ProductError("message_time_anchor_not_found")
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
    cli = _cli()
    by_server = {
        str(item["serverId"]): item
        for item in scanned
        if item.get("serverId") not in (None, 0, "0")
    }
    targets: dict[str, dict[str, Any]] = {}
    target_gaps: dict[str, dict[str, str]] = {}
    gaps: list[dict[str, Any]] = []
    for message in selected:
        identity = cli._message_native_id(message)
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
            except cli.WeChatDirectError as exc:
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
        targets[target_id] = cli._message_receipt(
            target,
            contacts=contacts,
            selected_contact=selected_contact,
            account=account,
        )
    return list(targets.values()), gaps


def _read_context_cursor(value: str | None) -> dict[str, Any] | None:
    cli = _cli()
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
        if isinstance(decoded, dict) and cli._is_sha256(decoded.get("watchKey")):
            expected_fields.add("watchKey")
        if (
            not isinstance(decoded, dict)
            or set(decoded) != expected_fields
            or decoded["v"] not in (1, 2)
            or (decoded["v"] == 2 and type(decoded.get("selfOnly")) is not bool)
            or decoded["account"] not in cli.ACCOUNT_LABELS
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
        raise cli.ProductError("context_cursor_invalid") from exc


@read_stage("readFilter")
def _keyword_matches(scanned, contains):
    if not contains:
        return []
    wanted = contains.casefold()
    return [item for item in scanned if wanted in str(item.get("content") or "").casefold()]


def _watch_query(args):
    cli = _cli()
    names = [cli._normalize_name(s) for s in vars(args).get("watch_name") or []]
    topics = [cli._normalize_name(s) for s in vars(args).get("watch_topic") or []]
    me = bool(vars(args).get("watch_me"))
    if not (me or names or topics):
        return None
    if args.account not in cli.ACCOUNT_LABELS:
        raise cli.ProductError("watch_explicit_account_required")
    if any(getattr(args, key, None) for key in ("include_self", "self_only", "contains", "around")):
        raise cli.ProductError("watch_selector_conflict")
    if "" in names or "" in topics:
        raise cli.ProductError("watch_term_empty")
    return {"me": me, "names": names, "topics": topics}


def _context_result_raw(
    args: argparse.Namespace, *, part_cursor: Mapping[str, Any] | None = None,
    max_return: int = 80,
) -> dict[str, Any]:
    cli = _cli()
    if not 1 <= int(args.scan_limit) <= cli.MAX_SCAN_MESSAGES:
        raise cli.ProductError("scan_limit_invalid")
    if not 1 <= int(args.return_limit) <= max_return:
        raise cli.ProductError("return_limit_invalid")
    if int(args.lookback_days) < 0:
        raise cli.ProductError("lookback_days_invalid")
    cutoff_s = int(cli.time.time())
    cursor = cli._read_context_cursor(getattr(args, "cursor", None))
    watch = cli._watch_query(args)
    watch_key = cli._sha256(cli._canonical_bytes(watch)) if watch else None
    if cursor and cursor.get("watchKey") != watch_key:
        raise cli.ProductError("context_cursor_query_mismatch")
    reading = not getattr(args, "_materializing", False)
    until = args.until
    if reading and until and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", until.strip()):
        until = until.strip() + "T23:59:59"
    around_s = cli._parse_time(args.around, default=cutoff_s) if args.around else None
    contains = args.contains
    self_only = bool(getattr(args, "self_only", None))
    chat_type = getattr(args, "chat_type", None)
    if cursor is not None:
        if "chatType" in cursor:
            if chat_type is not None and chat_type != cursor["chatType"]:
                raise cli.ProductError("context_cursor_query_mismatch")
            chat_type = cursor["chatType"]
        cursor_self_only = cursor.get("selfOnly", False)
        if (
            getattr(args, "self_only", None) is not None
            and self_only != cursor_self_only
        ):
            raise cli.ProductError("context_cursor_query_mismatch")
        self_only = cursor_self_only
        for supplied, expected in (
            (contains, cursor["contains"]),
            (around_s, cursor["around"]),
        ):
            if supplied is not None and supplied != expected:
                raise cli.ProductError("context_cursor_query_mismatch")
        contains, around_s = cursor["contains"], cursor["around"]
        since_s, end_s = cursor["since"], cursor["until"]
        if (
            (args.since and cli._parse_time(args.since, default=since_s) != since_s)
            or (until and cli._parse_time(until, default=end_s) != end_s)
            or args.account not in ("auto", cursor["account"])
        ):
            raise cli.ProductError("context_cursor_query_mismatch")
    else:
        span = int(args.lookback_days) * 86_400
        end_default = (
            min(cutoff_s, around_s + span) if around_s is not None else cutoff_s
        )
        end_s = cli._parse_time(until, default=end_default)
        since_default = (around_s if around_s is not None else end_s) - span
        since_s = cli._parse_time(args.since, default=since_default)
    if since_s > end_s:
        raise cli.ProductError("time_window_reversed")
    if around_s is not None and not since_s <= around_s <= end_s:
        raise cli.ProductError("context_anchor_outside_requested_window")
    pages = getattr(args, "_context_pages", None)
    config = cli._read_config(cli._resolve_config_path(getattr(args, "config", None)))
    label, reader, contact = cli._resolve_contact(
        config,
        account=cursor["account"] if cursor is not None else args.account,
        query=args.contact,
        cutoff_s=cutoff_s,
        chat_type=chat_type,
        allow_partial=True,
        aliases_path=cli._aliases_path(cli._resolve_config_path(getattr(args, "config", None))),
        use_aliases=not getattr(args, "_watch_target", None),
        prefer_native_id=bool(getattr(args, "_watch_target", None)),
        pages=pages,
    )
    try:
        identity = "sha256:" + reader.account_identity_commitment
        if watch:
            if getattr(args, "_watch_target", None) and args._watch_target != contact["nativeId"]:
                raise cli.ProductError("watch_target_mismatch")
            reader.include_mentions = True
        contact_binding = cli._sha256(str(contact["nativeId"]).encode("utf-8"))
        if cursor is not None and (
            cursor["identity"] != identity or cursor["contact"] != contact_binding
        ):
            raise cli.ProductError("context_cursor_target_mismatch")
        if part_cursor is not None and (
            part_cursor["identity"] != identity
            or (part_cursor["v"] == 2 and part_cursor["contact"] != contact_binding)
        ):
            raise cli.ProductError("message_part_source_changed")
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
            directory = cli._contact_directory(
                reader, str(contact["nativeId"]),
                known_contacts=pages.known_contacts if pages is not None else None,
            )
            contacts = {str(item["nativeId"]): item for item in directory}
            if pages is not None:
                pages.directory = contacts
                pages.known_contacts = None
        sync = fetched.get("sync") or {}
        scan_has_more = bool(sync.get("hasMore"))
        matches = cli._keyword_matches(scanned, contains)
        match_count = len(matches) if contains else None
        content_gaps = sum(bool(item.get("contentGap")) for item in scanned)
        if watch:
            hits, watch_gaps = cli.match_page(reader, contact["nativeId"], scanned, contacts, watch, cli._normalize_name)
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
            selected, anchor_index = cli._select_window(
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
                cli._canonical_bytes(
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
        quote_targets, gaps = cli._attach_quote_targets(
            reader,
            session_native_id=str(contact["nativeId"]),
            selected=selected,
            scanned=scanned,
            contacts=contacts,
            selected_contact=contact,
            account=label,
        )
        messages = [
            cli._message_receipt(
                item,
                contacts=contacts,
                selected_contact=contact,
                account=label,
            )
            for item in selected
        ]
        scanned_role_counts = cli._sender_role_counts(scanned)
        returned_role_counts = cli._sender_role_counts(selected)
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
                            "message": cli._message_native_id(message),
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
            "contact": cli._safe_contact(contact, label),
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
        result["manifestSha256"] = cli._sha256(cli._canonical_bytes(result))
        return result
    finally:
        reader.close()


def _part_cursor(value: dict[str, Any]) -> str:
    cli = _cli()
    return base64.urlsafe_b64encode(cli._canonical_bytes(value)).decode("ascii")


def _context_result(args: argparse.Namespace) -> dict[str, Any]:
    cli = _cli()
    if not getattr(args, "timings", False):
        return cli._bounded_context_result(args)
    with cli.read_timings() as timings:
        result = cli._bounded_context_result(args)
    print(json.dumps({"contextTimings": timings}, separators=(",", ":")), file=cli.sys.stderr)
    return result


def iter_context_pages(args: argparse.Namespace, *, max_pages: int | None) -> Iterator[dict[str, Any]]:
    """Follow the original cursors within one query, including empty keyword pages."""
    cli = _cli()
    request = argparse.Namespace(**vars(args))
    if max_pages != 1:
        request._context_pages = cli._ContextPages()
    page = 0
    while max_pages is None or page < max_pages:
        result = cli._context_result(request)
        cursor = (result.get("continuation") or {}).get("cursor")
        yield result
        if not cursor:
            return
        request.cursor = cursor
        page += 1


def _bounded_context_result(args: argparse.Namespace) -> dict[str, Any]:
    cli = _cli()
    budget = int(getattr(args, "byte_limit", cli.MAX_OUTPUT_BYTES))
    if not 32 * 1024 <= budget <= cli.MAX_OUTPUT_BYTES:
        raise cli.ProductError("context_byte_limit_invalid")
    result = cli._context_result_raw(args)
    if getattr(args, "_materializing", False):
        return result

    def output_size() -> int:
        # Reserve display-only members without adding them to either hash.
        size = len(cli._canonical_bytes(result))
        for message in result["messages"]:
            value = (cli._paced_moment(message["createTime"])
                     if message.get("createTime") is not None else None)
            size += len(b',"time":') + len(cli._canonical_bytes(value))
        return size

    if output_size() <= budget:
        return result
    copied = argparse.Namespace()
    vars(copied).update(vars(args))
    if not hasattr(copied, "_context_pages"):
        copied._context_pages = cli._ContextPages()
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    copied.until = (
        epoch + timedelta(seconds=result["requestedWindow"]["untilS"])
    ).isoformat()
    copied.since = (
        epoch + timedelta(seconds=result["requestedWindow"]["sinceS"])
    ).isoformat()
    while output_size() > budget and copied.return_limit > 1:
        copied.return_limit = max(1, copied.return_limit // 2)
        result = cli._context_result_raw(copied)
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
                "contact": cli._sha256(result["contact"]["nativeId"].encode("utf-8")),
                "native": native,
                "path": path,
                "sha256": cli._sha256(value.encode("utf-8")),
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
                    "cursor": cli._part_cursor(continuation),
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
    result["manifestSha256"] = cli._sha256(cli._canonical_bytes(result))
    if output_size() > budget:
        raise cli.ProductError("context_metadata_too_large_use_export_context")
    return result


def command_message_part(args: argparse.Namespace) -> int:
    cli = _cli()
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
            or not cli._is_sha256(cursor["sha256"])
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
        raise cli.ProductError("message_part_cursor_invalid") from exc
    request = argparse.Namespace()
    vars(request).update(query)
    request.config = args.config
    result = cli._context_result_raw(request, part_cursor=cursor)
    matches = [
        m
        for m in [*result["messages"], *result.get("quotedMessages", [])]
        if m.get("nativeId") == cursor["native"]
    ]
    if len(matches) != 1:
        raise cli.ProductError("message_part_source_changed")
    value = matches[0]
    try:
        for key in cursor["path"]:
            value = value[key]
    except (KeyError, IndexError, TypeError) as exc:
        raise cli.ProductError("message_part_source_changed") from exc
    if (
        not isinstance(value, str)
        or cli._sha256(value.encode("utf-8")) != cursor["sha256"]
        or cursor["offset"] > len(value)
    ):
        raise cli.ProductError("message_part_source_changed")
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
        "partSha256": cli._sha256(part.encode("utf-8")),
        "continuation": cli._part_cursor({**cursor, "offset": end})
        if end < len(value)
        else None,
    }
    cli.sys.stdout.buffer.write(cli._canonical_bytes(receipt))
    return 0


def command_context(args: argparse.Namespace) -> int:
    cli = _cli()
    result = cli._context_result(args)
    # Display-only timestamps are added after both hashes have been sealed.
    for message in result["messages"]:
        message["time"] = (
            cli._paced_moment(message["createTime"])
            if message.get("createTime") is not None else None
        )
    cli.sys.stdout.buffer.write(cli._canonical_bytes(result))
    return 0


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
    cli = _cli()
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
        clues[i] = next((label for label, pattern in cli._TIMELINE_CLUES if re.search(pattern, text, re.I)), None)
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
            if clues[i] in ("改动", "取消", "确认") or m["createTime"] - previous <= cli._TIMELINE_NEARBY_SECONDS:
                selected[i] = "follow_up"
                expand_replies([i])
        if i in selected:
            previous = m["createTime"]
    return selected, clues


def _commitment_timeline(context, keyword):
    cli = _cli()
    rows = context["messages"]
    coverage = dict(context["coverage"])
    gaps = list(context["gaps"])
    if coverage["hasMore"]:
        gaps.append({"kind": "window_truncated", "reason": "limit"})
    if not rows:
        gaps.append({"kind": "empty_window"})
    last = cli._known_session_timestamp(context["contact"].get("lastTimestamp"))
    if last and last > context["requestedWindow"]["untilS"]:
        gaps.append({"kind": "newer_messages_outside_window", "latestKnownMessageTimeS": last})

    selected, clues = cli._timeline_selection(context, keyword, gaps)
    events, media = [], []
    for i, m in enumerate(rows):
        attachment = m["type"] in ("image", "voice", "file") or any(
            entry.get("kind") == "file" for entry in m.get("media_manifest") or [])
        if i not in selected and not attachment:
            continue
        item = {**m, "time": cli._paced_moment(m["createTime"])}
        if i in selected:
            item.update(basis=selected[i], clue=clues.get(i) or ("引用" if selected[i] == "quote" else "关键词"))
            events.append(item)
        else:
            nearest = min(selected, key=lambda j: abs(rows[j]["createTime"] - m["createTime"]), default=None)
            if nearest is None or abs(rows[nearest]["createTime"] - m["createTime"]) > cli._TIMELINE_NEARBY_SECONDS:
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
        "gaps": gaps, "summary": cli._timeline_summary(events, media, gaps),
    }


def command_commitment_timeline(args: argparse.Namespace) -> int:
    # Keep the whole bounded scan together. A keyword-centered context slice loses distant replies.
    cli = _cli()
    if args.keyword is not None and not args.keyword.strip():
        raise cli.ProductError("cli_arguments_invalid")
    args.return_limit = args.scan_limit
    context = cli._context_result_raw(args, max_return=cli.MAX_SCAN_MESSAGES)
    cli.sys.stdout.buffer.write(cli._canonical_bytes(cli._commitment_timeline(context, args.keyword)))
    return 0


def _reply_ancestors(reader, chat, anchor, by_server, gaps):
    """Follow only native references in this chat, including outside the nearby page."""
    cli = _cli()
    chain = []
    seen = {str(anchor["serverId"])}
    current = anchor
    while target := (current.get("quote") or {}).get("platformMessageId"):
        target = str(target)
        if current.get("quoteGap"):
            break
        problem = {"message": cli._message_native_id(current), "targetServerId": target}
        if target in seen or len(chain) == 8:
            gaps.append({**problem, "kind": "quote_cycle" if target in seen else "quote_depth_limit"})
            break
        if target not in by_server:
            try:
                by_server[target] = reader.fetch_message_by_server_id(chat, target, exact_media_lookup=True)
            except cli.WeChatDirectError as exc:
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
    cli = _cli()
    from wechat_focus import evidence

    reader.include_mentions = True
    chat = args.target
    contacts = {c["nativeId"]: c for c in cli._contact_directory(reader, chat)}
    if chat not in contacts:
        raise cli.ProductError("reply_native_chat_not_found")
    anchor = reader.fetch_message_by_server_id(chat, args.server_id, exact_media_lookup=True)
    if anchor is None:
        raise cli.ProductError("reply_message_not_found")
    gaps, page = [], {}
    stamp = anchor.get("createTime")
    if stamp is not None:
        try:
            page = reader.fetch_messages(
                chat, since_s=max(0, stamp - 86400), end_s=min(cutoff, stamp + 86400),
                around_s=stamp, limit=args.limit, exact_media_lookup=True, allow_unindexed_time_fallback=True,
            )
        except cli.WeChatDirectError as exc:
            gaps.append({"kind": "nearby_unavailable", "reason": type(exc).__name__})
    else:
        gaps.append({"kind": "anchor_time_unknown"})
    rows = page.get("messages", [])
    by_server = {str(m["serverId"]): m for m in rows if m.get("serverId") not in (None, 0, "0")}
    by_server[args.server_id] = anchor
    ancestors = cli._reply_ancestors(reader, chat, anchor, by_server, gaps)
    excluded = {args.server_id, *(str(m["serverId"]) for m in ancestors)}

    def receipt(message):
        item = cli._message_receipt(message, contacts=contacts, selected_contact=contacts[chat], account=args.account)
        item["time"] = cli._paced_moment(item["createTime"]) if item.get("createTime") is not None else None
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
    preview, reason = cli._mention_preview(chat, anchor, args.text, contacts)
    result = {
        "account": args.account, "contact": cli._safe_contact(contacts[chat], args.account),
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
    cli = _cli()
    if not re.fullmatch(r"-?[1-9][0-9]*", args.server_id):
        raise cli.ProductError("reply_server_id_required")
    if not 1 <= args.limit <= cli.MAX_RETURN_MESSAGES:
        raise cli.ProductError("return_limit_invalid")
    cli._check_personal_access()
    config = cli._read_config(cli._resolve_config_path(args.config))
    cutoff = int(cli.time.time())
    reader = cli._reader(cli._account_config(config, args.account), cutoff)
    try:
        cli.sys.stdout.buffer.write(cli._canonical_bytes(cli._reply_context(reader, args, cutoff)))
    finally:
        reader.close()
    return 0


def command_moments(args: argparse.Namespace) -> int:
    cli = _cli()
    cutoff_s = int(cli.time.time())
    config = cli._read_config(cli._resolve_config_path(getattr(args, "config", None)))
    label, reader, contact = cli._resolve_moments_subject(
        config,
        account=str(args.account),
        query=getattr(args, "contact", None),
        self_requested=bool(getattr(args, "self", False)),
        cutoff_s=cutoff_s,
        aliases_path=cli._aliases_path(cli._resolve_config_path(getattr(args, "config", None))),
    )
    try:
        end_s = cli._parse_time(args.until, default=cutoff_s)
        since_s = cli._parse_time(
            args.since,
            default=end_s - int(args.lookback_days) * 86_400,
        )
        if since_s > end_s:
            raise cli.ProductError("time_window_reversed")
        source = reader.list_moments(
            since_s=since_s,
            end_s=end_s,
            username=str(contact["nativeId"]) if contact else None,
            limit=int(args.limit),
        )
        contacts = {
            str(item["nativeId"]): cli._safe_contact(item, label)
            for item in reader.list_contacts()
            if item.get("nativeId")
        }
        if contact is not None:
            contacts[str(contact["nativeId"])] = cli._safe_contact(contact, label)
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
            "contact": cli._safe_contact(contact, label) if contact else None,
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
        result["manifestSha256"] = cli._sha256(cli._canonical_bytes(result))
        if len(cli._canonical_bytes(result)) > cli.MAX_OUTPUT_BYTES:
            raise cli.ProductError("moments_output_too_large")
        cli.sys.stdout.buffer.write(cli._canonical_bytes(result))
        return 0
    finally:
        reader.close()


def command_sticker(args: argparse.Namespace) -> int:
    cli = _cli()
    cli._check_personal_access()
    config = cli._resolve_config_path(args.config)
    account = cli._account_config(cli._read_config(config), args.account)
    identity = account["expected_source_identity_sha256"].removeprefix("sha256:")
    index = config.with_name(f"stickers-{args.account}-{identity}.sqlite3")

    reader = None
    def get_reader():
        nonlocal reader
        if reader is None:
            reader = stack.enter_context(cli._reader(account, int(cli.time.time())))
        return reader

    def read_emoji(kind, value, quality=None):
        reader = get_reader()
        if kind == "favorite":
            media = reader.open_favorite(value, allow_remote=not args.local_only, original_only=quality == "original")
            return media.payload, media.quality, media.source
        if reader.resolve_locator(value).get("kind") != "emoji":
            raise cli.ProductError("sticker_requires_emoji_locator")
        data = reader.open_locator(value, allow_remote=not args.local_only)
        resolved = reader.resolve_locator(value)
        quality = resolved.get("quality")
        if quality not in {"original", "standard"}:
            raise cli.ProductError("sticker_full_media_unavailable")
        return data, quality, resolved.get("materializationSource")

    try:
        with ExitStack() as stack:
            result = cli.stickers.run(args, index, read_emoji, cli._media_view,
                                  lambda *page: get_reader().list_favorites(*page))
    except cli.stickers.StickerError as exc:
        raise cli.ProductError(str(exc), **exc.details) from exc
    cli.sys.stdout.buffer.write(cli._canonical_bytes({"status": "success", "account": args.account, **result}))
    return 0


def command_media_open(args: argparse.Namespace) -> int:
    cli = _cli()
    started = cli.time.monotonic()
    output = Path(args.output)
    if output.exists():
        raise cli.ProductError("media_output_already_exists")
    if output.with_name(output.name + ".incomplete").exists():
        raise cli.ProductError("media_output_incomplete_exists")
    cutoff_s = int(cli.time.time())
    config = cli._read_config(cli._resolve_config_path(getattr(args, "config", None)))
    account = cli._account_config(config, args.account)
    with cli._reader(account, cutoff_s) as reader:
        resolved = reader.resolve_locator(args.locator)
        if args.voice_wav and resolved.get("kind") != "voice":
            raise cli.ProductError("media_is_not_voice")
        data, download, open_error = None, {}, None
        try:
            data = (
                reader.open_locator(args.locator, allow_remote=True)
                if resolved.get("materializable") and not getattr(args, "local_only", False)
                else reader.open_locator(args.locator)
            )
        except cli.MediaNotOpenableError as error:
            if resolved.get("kind") != "image":
                raise
            open_error = error
        resolved = reader.resolve_locator(args.locator)
        if resolved.get("kind") == "image" and (data is None or resolved.get("quality") == "thumbnail") and not getattr(args, "local_only", False):
            media, download = cli._download_image_for_open(account, reader, args.locator, deadline=started + 13.5)
            if media is not None:
                data = media.payload
                resolved.update(quality=media.quality, mimeType=media.mime_type, materializationSource=media.source)
        if data is None:
            raise open_error or cli.MediaNotOpenableError("image_not_stored_locally")
        video_thumbnail = resolved.get("kind") == "video" and resolved.get("quality") == "thumbnail"
        visual = resolved.get("kind") in {"image", "emoji"} or video_thumbnail
        if visual:
            output = cli._output_matching_content(output, data, resolved.get("kind"))
            if output.exists():
                raise cli.ProductError("media_output_already_exists")
        temporary = output.with_name(output.name + ".incomplete")
        if temporary.exists():
            raise cli.ProductError("media_output_incomplete_exists")
        output.parent.mkdir(parents=True, exist_ok=True)
        if args.voice_wav:
            if not cli._is_tencent_silk(data):
                raise cli.ProductError("wechat_voice_format_unsupported")
            with cli.ScratchDirectory(prefix="wechat-direct-voice-") as scratch:
                source = Path(scratch) / "voice.silk"
                source.write_bytes(data)
                cli._decode_voice_file(source, temporary)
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
            raise cli.ProductError("media_output_already_exists") from exc
        temporary.unlink(missing_ok=True)
        output_data = output.read_bytes()
        receipt = {
            "status": "success",
            "account": args.account,
            "accountIdentityCommitment": "sha256:" + reader.account_identity_commitment,
            "kind": resolved.get("kind"),
            "format": "wav" if args.voice_wav else "original",
            "sourceBytes": len(data),
            "sourceSha256": cli._sha256(data),
            "bytes": len(output_data),
            "sha256": cli._sha256(output_data),
            "output": os.fspath(output.resolve()),
            "mimeType": resolved.get("mimeType"),
            "quality": resolved.get("quality"),
            "materializationSource": resolved.get("materializationSource", "local"),
        }
        if visual:
            receipt.update(cli._media_view(output, data))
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
            receipt["elapsedSeconds"] = round(cli.time.monotonic() - started, 3)
        if video_thumbnail:
            receipt.update(status="partial", format="thumbnail", reason="only_video_thumbnail_local",
                warning="只有视频缩略图，无法判断动作、声音或完整内容。",
                nextAction="use_thumbnail_for_gist_and_tell_owner")
    cli.sys.stdout.buffer.write(cli._canonical_bytes(receipt))
    return 0


def _output_matching_content(output: Path, data: bytes, kind: object) -> Path:
    """Readers pick their decoder by file suffix, so the suffix must say what the bytes are."""
    cli = _cli()
    actual = cli._media_extension(data, kind)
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
