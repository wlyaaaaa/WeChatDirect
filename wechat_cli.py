"""Thin per-call CLI for direct local WeChat reads.

The CLI has no daemon, queue, background sync, event model or user profile.
A caller can search local sessions, read a bounded window of one
chat and explicitly materialize its bound media or a preservation bundle.
"""

from __future__ import annotations

import argparse as argparse
from collections import Counter as Counter
from contextlib import ExitStack as ExitStack, redirect_stdout as redirect_stdout
from copy import deepcopy as deepcopy
import dataclasses as dataclasses
from functools import wraps as wraps
from types import SimpleNamespace as SimpleNamespace
import base64 as base64
import binascii as binascii
from datetime import datetime as datetime, timedelta as timedelta, timezone as timezone
from difflib import SequenceMatcher as SequenceMatcher
import hashlib as hashlib
import heapq as heapq
import hmac as hmac
import importlib.util
import io as io
import json as json
import mimetypes as mimetypes
import os as os
from pathlib import Path as Path, PurePosixPath as PurePosixPath
import re as re
import shutil as shutil
import sqlite3 as sqlite3
import subprocess as subprocess
import sys as sys
import time as time
import unicodedata as unicodedata
from typing import Any as Any, Iterator as Iterator, Mapping as Mapping
from zoneinfo import ZoneInfo as ZoneInfo

import wechat_paced as paced
import wechat_stickers as stickers
from wechat_focus import match_page as match_page, message_text as _search_text  # noqa: F401

from wechat_source import (
    DirectWeChatReader as DirectWeChatReader,
    MediaNotOpenableError as MediaNotOpenableError,
    SessionMessageDatabaseMissingError as SessionMessageDatabaseMissingError,
    WeChatDirectError as WeChatDirectError,
    count_read as count_read,
    load_direct_source_identity as load_direct_source_identity,
    moments_author_identity as moments_author_identity,
    read_stage as read_stage,
    read_timings as read_timings,
)
from wechat_storage import (
    StorageError as StorageError,
    ScratchDirectory as ScratchDirectory,
    archive_transaction as archive_transaction,
    recover_archive as recover_archive,
    scratch_status as scratch_status,
)

from wechat_cli_read import (
    _contact_match_fields as _contact_match_fields,
    _safe_contact as _safe_contact,
    _known_session_timestamp as _known_session_timestamp,
    _changes_account_result as _changes_account_result,
    _changes_login_status as _changes_login_status,
    command_changes as command_changes,
    _search_excerpt as _search_excerpt,
    _search_hits as _search_hits,
    command_search as command_search,
    _sender_role_counts as _sender_role_counts,
    _contact_directory as _contact_directory,
    _ContextPages as _ContextPages,
    _resolve_contact as _resolve_contact,
    _resolve_moments_subject as _resolve_moments_subject,
    _parse_time as _parse_time,
    _message_native_id as _message_native_id,
    _sender_receipt as _sender_receipt,
    _message_receipt as _message_receipt,
    _select_window as _select_window,
    _attach_quote_targets as _attach_quote_targets,
    _read_context_cursor as _read_context_cursor,
    _keyword_matches as _keyword_matches,
    _watch_query as _watch_query,
    _context_result_raw as _context_result_raw,
    _part_cursor as _part_cursor,
    _context_result as _context_result,
    iter_context_pages as iter_context_pages,
    _bounded_context_result as _bounded_context_result,
    command_message_part as command_message_part,
    command_context as command_context,
    _TIMELINE_CLUES as _TIMELINE_CLUES,
    _timeline_summary as _timeline_summary,
    _timeline_selection as _timeline_selection,
    _commitment_timeline as _commitment_timeline,
    command_commitment_timeline as command_commitment_timeline,
    _reply_ancestors as _reply_ancestors,
    _mention_preview as _mention_preview,
    _reply_context as _reply_context,
    command_reply_context as command_reply_context,
    command_moments as command_moments,
    command_sticker as command_sticker,
    command_media_open as command_media_open,
    _output_matching_content as _output_matching_content,
    _media_view as _media_view,
)
from wechat_cli_verify import (
    _is_sha256 as _is_sha256,
    _file_sha256_and_size as _file_sha256_and_size,
    _verification_object as _verification_object,
    _nonnegative_int as _nonnegative_int,
    _canonical_export_root as _canonical_export_root,
    _contained_export_path as _contained_export_path,
    _verify_exported_media as _verify_exported_media,
    _verify_export_records as _verify_export_records,
    _verify_declared_file as _verify_declared_file,
    _verify_portable_package as _verify_portable_package,
    _verify_export_result as _verify_export_result,
    command_verify_export as command_verify_export,
    _verified_archive as _verified_archive,
    _transactional_archive as _transactional_archive,
    command_recover_export as command_recover_export,
    command_scratch as command_scratch,
)
from wechat_cli_archive import (
    _finalize_package_delivery as _finalize_package_delivery,
    command_export_context as command_export_context,
    _media_extension as _media_extension,
    _local_time_label as _local_time_label,
    _compact_message_text as _compact_message_text,
    _quote_target_map as _quote_target_map,
    _quote_context_line as _quote_context_line,
    _media_gap_reason as _media_gap_reason,
    _media_failure_reason as _media_failure_reason,
    _media_context_lines as _media_context_lines,
    _contact_ai_context as _contact_ai_context,
    _bounded_contact_ai_context as _bounded_contact_ai_context,
    _message_export_key as _message_export_key,
    _remap_legacy_local_sender_keys as _remap_legacy_local_sender_keys,
    _promote_local_text_keys as _promote_local_text_keys,
    _ordered_messages as _ordered_messages,
    _default_contact_export_path as _default_contact_export_path,
    _resolve_contact_export_path as _resolve_contact_export_path,
    _sync_message_media as _sync_message_media,
    _sync_lock as _sync_lock,
    _verify_contact_fast_path_archive as _verify_contact_fast_path_archive,
    command_sync_contact as command_sync_contact,
    _moment_export_key as _moment_export_key,
    _moments_ai_context as _moments_ai_context,
    _bounded_moments_ai_context as _bounded_moments_ai_context,
    _default_moments_export_path as _default_moments_export_path,
    command_sync_moments as command_sync_moments,
    command_preserve as command_preserve,
    _complete_context as _complete_context,
    command_repair_media as command_repair_media,
)
from wechat_cli_helper import (
    _helper_config_path as _helper_config_path,
    _helper_expected_identity as _helper_expected_identity,
    _helper_emoji_cache_key as _helper_emoji_cache_key,
    _helper_cached_image as _helper_cached_image,
    _download_image_for_open as _download_image_for_open,
    _helper_target as _helper_target,
    _HelperJsonOutput as _HelperJsonOutput,
    _helper_received_voice as _helper_received_voice,
    command_helper as command_helper,
    _paced_moment as _paced_moment,
    _check_personal_access as _check_personal_access,
    _paced_read as _paced_read,
    _paced_brief as _paced_brief,
    _paced_timing as _paced_timing,
    _paced_session as _paced_session,
    _bubble_key as _bubble_key,
    command_send_paced as command_send_paced,
    _connect_after_send_turn as _connect_after_send_turn,
    _wait_on_session as _wait_on_session,
    _finish_wait as _finish_wait,
    _wait_report as _wait_report,
    command_wait_new as command_wait_new,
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


_TIMELINE_NEARBY_SECONDS = 600


WAIT_OK_STATUSES = ("new_messages", "stopped", "timed_out", "login_restored", "existing_waiter")


SEND_TURN_POLL_SECONDS = 0.2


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


def _add_config_argument(command: argparse.ArgumentParser) -> None:
    command.add_argument("--config")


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
    sys.modules.setdefault("wechat_cli", sys.modules[__name__])
    raise SystemExit(main())
