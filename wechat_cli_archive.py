"""Context packages, contact/moments archive sync, preservation and media repair."""

from __future__ import annotations

import argparse
import hashlib
import io
import mimetypes
import os
import re
import shutil
from collections import Counter
from datetime import datetime
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import Any, Mapping, TYPE_CHECKING
from wechat_cli_verify import _transactional_archive

if TYPE_CHECKING:
    from wechat_source import DirectWeChatReader


def _cli():
    import wechat_cli

    return wechat_cli


def _finalize_package_delivery(context: dict[str, Any]) -> None:
    """Separate successful package creation from missing selected content.

    Count every media occurrence, including references outside the message page.
    Source lookup hints are replaced by the actual materialization outcome.
    """
    cli = _cli()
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
                gaps.append({"kind": "media_thumbnail_only", **identity, "reason": cli._media_gap_reason(media)})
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

    cli = _cli()
    output = Path(args.output).resolve()
    incomplete = output.with_name(output.name + ".incomplete")
    if output.exists() or incomplete.exists():
        raise cli.ProductError("reading_output_already_exists")
    started = cli.time.perf_counter()
    context = cli._complete_context(args)
    incomplete.mkdir(parents=True)
    try:
        totals: dict[str, int] = {}
        config = cli._read_config(cli._resolve_config_path(getattr(args, "config", None)))
        with cli._reader(
            cli._account_config(config, context["account"]), context["sourceSnapshotCutoffS"]
        ) as reader:
            if (
                "sha256:" + reader.account_identity_commitment
                != context["accountIdentityCommitment"]
            ):
                raise cli.ProductError("reading_account_changed_during_export")
            for field in ("messages", "quotedMessages"):
                materialized = []
                for message in context.get(field) or []:
                    projected, counters = cli._sync_message_media(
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
        cli._finalize_package_delivery(context)
        context["format"] = "wechat-direct-reading-package.v1"
        context["mediaExport"] = totals
        if (
            totals.get("mediaUnavailable")
            or context["gaps"]
            or any(item.get("contentGap") for item in context["messages"])
        ):
            context["status"] = "partial"
        context.pop("manifestSha256", None)
        context["manifestSha256"] = cli._sha256(cli._canonical_bytes(context))
        cli._write_json_atomic(incomplete / "conversation.json", context)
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
            cli._write_text_atomic(incomplete / "conversation.html", html)
        ai_context, ai_count = cli._bounded_contact_ai_context(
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
        cli._write_text_atomic(incomplete / "ai-context.md", ai_context)
        files = []
        for path in sorted(incomplete.rglob("*")):
            if path.is_file():
                digest, size = cli._file_sha256_and_size(path)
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
        package_manifest["manifestSha256"] = cli._sha256(cli._canonical_bytes(package_manifest))
        cli._write_json_atomic(incomplete / "manifest.json", package_manifest)
        incomplete.replace(output)
    except Exception:
        shutil.rmtree(incomplete)
        raise
    cli.sys.stdout.buffer.write(
        cli._canonical_bytes(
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
                "elapsedMs": round((cli.time.perf_counter() - started) * 1000, 3),
            }
        )
    )
    return 0


def _media_extension(payload: bytes, kind: object) -> str:
    cli = _cli()
    if cli._is_tencent_silk(payload):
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
    cli = _cli()
    try:
        timestamp = int(value)
    except TypeError, ValueError, OverflowError:
        return "时间不确定", "??:??:??"
    current = datetime.fromtimestamp(timestamp, cli.LOCAL_TIMEZONE)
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
    cli = _cli()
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
    content = " ".join(cli._compact_message_text(target).split())
    if len(content) > 240:
        content = content[:239] + "…"
    line = f"  ↳ 回复 {speaker}：{content}"
    media = target.get("media_manifest") or []
    if not media:
        return line
    day, clock = cli._local_time_label(target.get("createTime"))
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
    cli = _cli()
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
            reason = cli._media_gap_reason(media)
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
    cli = _cli()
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
    first_date, first_time = cli._local_time_label(first)
    last_date, last_time = cli._local_time_label(last)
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
    targets = cli._quote_target_map(quote_messages or messages)
    current_day: str | None = None
    for message in messages:
        day, clock = cli._local_time_label(message.get("createTime"))
        if day != current_day:
            lines.extend((f"## {day}", ""))
            current_day = day
        sender = message.get("sender")
        speaker = (
            str(sender.get("displayName") or "身份未确定")
            if isinstance(sender, Mapping)
            else str(message.get("senderRole") or "身份未确定")
        )
        content = cli._compact_message_text(message)
        if not full_archive and len(content) > cli.MAX_AI_ITEM_CHARS:
            content = (
                content[:cli.MAX_AI_ITEM_CHARS]
                + "\n[本条正文为控制注意力已截断；完整内容见 context.md]"
            )
        if "\n" in content:
            lines.append(f"[{clock}] {speaker}：")
            lines.extend(content.splitlines())
        else:
            lines.append(f"[{clock}] {speaker}：{content}")
        media_limit = None if full_archive else cli.MAX_AI_MEDIA_OCCURRENCES_PER_MESSAGE
        quote_line = cli._quote_context_line(message, targets, limit=media_limit)
        if quote_line:
            lines.append(quote_line)
        lines.extend(cli._media_context_lines(message, limit=media_limit))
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
    cli = _cli()
    window = list(messages[-cli.DEFAULT_AI_CONTEXT_MESSAGES:])
    while True:
        rendered = cli._contact_ai_context(
            account=account,
            contact=contact,
            messages=window,
            quote_messages=quote_messages or messages,
            omitted_messages=max(0, len(messages) - len(window)),
            scope_note=scope_note,
        )
        if len(rendered.encode("utf-8")) <= cli.MAX_AI_CONTEXT_BYTES or not window:
            return rendered, len(window)
        window = window[1:]


def _message_export_key(message: Mapping[str, Any]) -> str:
    cli = _cli()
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
    return "sha256:" + hashlib.sha256(cli._canonical_bytes(message)).hexdigest()


def _remap_legacy_local_sender_keys(
    merged: dict[str, dict[str, Any]],
    candidates: list[dict[str, Any]],
) -> None:
    """Match old local-only records without using their incorrect sender names."""

    cli = _cli()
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
            and message.get("senderIdentityVersion") != cli.SENDER_IDENTITY_VERSION
        ):
            old_keys.setdefault(basis, []).append(key)
    for message in candidates:
        basis = local_basis(message)
        if basis is not None:
            new_keys.setdefault(basis, []).append(cli._message_export_key(message))
    for basis in old_keys.keys() & new_keys.keys():
        if len(old_keys[basis]) != 1 or len(new_keys[basis]) != 1:
            raise cli.ProductError("sync_local_message_identity_ambiguous")
        previous_key, current_key = old_keys[basis][0], new_keys[basis][0]
        if previous_key != current_key:
            if current_key in merged:
                raise cli.ProductError("sync_local_message_identity_ambiguous")
            merged[current_key] = merged.pop(previous_key)


def _promote_local_text_keys(
    merged: dict[str, dict[str, Any]], candidates: list[dict[str, Any]], catalog: str
) -> None:
    # A retained row may predate the latest source catalog in state.json.
    cli = _cli()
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
        key = cli._message_export_key(row)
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
    cli = _cli()
    identity = hashlib.sha256(native_id.encode("utf-8")).hexdigest()[:16]
    return cli._default_export_root() / "contacts" / account / ("contact-" + identity)


def _resolve_contact_export_path(args: argparse.Namespace) -> tuple[Path, bool]:
    cli = _cli()
    config_path = cli._resolve_config_path(getattr(args, "config", None))
    label, reader, contact = cli._resolve_contact(
        cli._read_config(config_path), account=args.account, query=args.contact,
        cutoff_s=int(cli.time.time()), chat_type=getattr(args, "chat_type", None),
        aliases_path=cli._aliases_path(config_path),
    )
    reader.close()
    native_id = str(contact["nativeId"])
    output = cli._default_contact_export_path(label, native_id)
    if output.exists():
        return output, False
    candidates = []
    legacy_roots = (output.parent, output.parent.parent / "auto")
    for path in sorted(path for root in legacy_roots for path in root.glob("*/manifest.json")):
        try:
            manifest = cli._read_json(path) or {}
        except (cli.ProductError, UnicodeError):
            continue
        count = cli._nonnegative_int(manifest.get("messageCount"))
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
    cli = _cli()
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
            media["exportGap"] = cli._media_failure_reason(exc)
            projected_media.append(media)
            continue
        if saved and (
            (media.get("quality") == "thumbnail" and saved.get("quality") != "thumbnail")
            or (media.get("quality") == "standard" and saved.get("quality") == "original")
        ):
            reuse_saved(saved)
            continue
        digest = hashlib.sha256(payload).hexdigest()
        extension = cli._media_extension(payload, media.get("kind"))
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
                raise cli.ProductError("sync_media_hash_conflict")
            counters["mediaReused"] += 1
        else:
            cli._write_bytes_atomic(target, payload)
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
        if media.get("kind") == "voice" and cli._is_tencent_silk(payload):
            wav_relative = Path("media") / digest[:2] / (digest + ".wav")
            wav_target = output / wav_relative
            if not wav_target.is_file():
                temporary = wav_target.with_name(wav_target.name + ".incomplete")
                wav_target.parent.mkdir(parents=True, exist_ok=True)
                if temporary.exists():
                    media["voiceWavGap"] = "voice_decode_output_already_exists"
                else:
                    try:
                        cli._decode_voice_file(target, temporary)
                        temporary.replace(wav_target)
                    except cli.ProductError as exc:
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
                    "sha256": cli._sha256(wav),
                    "derivedFromSha256": "sha256:" + digest,
                }
        projected_media.append(media)
    if projected_media:
        result["media_manifest"] = projected_media
    return result, counters


def _sync_lock(output: Path) -> Path:
    cli = _cli()
    output.mkdir(parents=True, exist_ok=True)
    lock = output / ".sync.lock"
    try:
        with lock.open("x", encoding="utf-8") as stream:
            stream.write(str(os.getpid()))
    except FileExistsError as exc:
        raise cli.ProductError("sync_already_running_or_stale_lock") from exc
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

    cli = _cli()
    if (
        manifest.get("format") != "wechat-direct-contact-export.v1"
        or state.get("format") != "wechat-direct-contact-sync.v1"
    ):
        raise cli.ProductError("sync_manifest_invalid")

    manifest_copy = dict(manifest)
    manifest_hash = manifest_copy.pop("manifestSha256", None)
    if (
        not cli._is_sha256(manifest_hash)
        or cli._sha256(cli._canonical_bytes(manifest_copy)) != manifest_hash
    ):
        raise cli.ProductError("sync_manifest_sha256_mismatch")

    if any(
        key not in state
        or key not in manifest
        or cli._canonical_bytes(state[key]) != cli._canonical_bytes(manifest[key])
        for key in (
            "account",
            "accountIdentityCommitment",
            "contact",
            "sourceFingerprint",
        )
    ):
        raise cli.ProductError("sync_manifest_state_mismatch")

    if (
        manifest.get("archivePath") != "context.md"
        or manifest.get("aiDefaultPath") != "ai-context.md"
        or manifest.get("messagesPath") != "messages.jsonl"
    ):
        raise cli.ProductError("sync_manifest_layout_mismatch")

    manifest_count = cli._nonnegative_int(manifest.get("messageCount"))
    state_count = cli._nonnegative_int(state.get("messageCount"))
    if manifest_count is None or state_count is None or manifest_count != state_count:
        raise cli.ProductError("sync_manifest_state_mismatch")

    records_path = output / "messages.jsonl"
    records_file = cli._file_sha256_and_size(records_path)
    if records_file is None:
        raise cli.ProductError("sync_records_unavailable")
    records_hash = manifest.get("messagesSha256")
    if not cli._is_sha256(records_hash) or records_file[0] != records_hash:
        raise cli.ProductError("sync_records_sha256_mismatch")
    if len(cli._read_jsonl(records_path)) != manifest_count:
        raise cli.ProductError("sync_records_count_mismatch")
    media_errors: set[str] = set()
    cli._verify_export_records(
        output,
        records_path,
        media_errors,
        {"recordCount": 0, "mediaFilesChecked": 0},
    )
    if media_errors:
        raise cli.ProductError(sorted(media_errors)[0])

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
        declared_size = cli._nonnegative_int(manifest.get(size_key))
        if not cli._is_sha256(declared_hash) or declared_size is None:
            raise cli.ProductError("sync_manifest_invalid")
        actual = cli._file_sha256_and_size(output / relative_path)
        if actual is None:
            raise cli.ProductError(error_prefix + "_unavailable")
        if actual[0] != declared_hash:
            raise cli.ProductError(error_prefix + "_sha256_mismatch")
        if actual[1] != declared_size:
            raise cli.ProductError(error_prefix + "_size_mismatch")


@_transactional_archive
def command_sync_contact(args: argparse.Namespace) -> int:
    cli = _cli()
    started = cli.time.perf_counter()
    cutoff_s = int(cli.time.time())
    if getattr(args, "since", None) or getattr(args, "until", None):
        raise cli.ProductError("sync_contact_first_run_must_be_full")
    if not 0 <= int(args.overlap_seconds) <= 31 * 86_400:
        raise cli.ProductError("sync_overlap_seconds_invalid")
    config = cli._read_config(cli._resolve_config_path(getattr(args, "config", None)))
    aliases_path = cli._aliases_path(cli._resolve_config_path(getattr(args, "config", None)))
    aliases = cli._read_aliases(aliases_path)
    output = Path(args.output).resolve()
    if output.exists() and not output.is_dir():
        raise cli.ProductError("sync_output_is_not_directory")
    state_path = output / "state.json"
    records_path = output / "messages.jsonl"
    context_path = output / "context.md"
    ai_context_path = output / "ai-context.md"
    existing_state = cli._read_json(state_path)
    if existing_state is None and output.exists() and any(output.iterdir()):
        raise cli.ProductError("sync_output_not_initialized")
    if existing_state is None:
        label, reader, contact = cli._resolve_contact(
            config,
            account=args.account,
            query=args.contact,
            cutoff_s=cutoff_s,
            chat_type=getattr(args, "chat_type", None),
            aliases_path=aliases_path,
        )
    else:
        label = str(existing_state.get("account") or "")
        if label not in cli.ACCOUNT_LABELS or args.account not in ("auto", label):
            raise cli.ProductError("sync_identity_mismatch")
        reader = cli._reader(cli._account_config(config, label), cutoff_s)
        stored_contact = existing_state.get("contact")
        if not isinstance(stored_contact, Mapping):
            reader.close()
            raise cli.ProductError("sync_state_invalid")
        contact = dict(stored_contact)
        if any(
            entry["account"] == label
            and cli._loose_name(entry["name"]) == cli._loose_name(args.contact)
            and (not getattr(args, "chat_type", None) or entry["chatType"] == args.chat_type)
            for entry in aliases
        ):
            reader.close()
            label, reader, contact = cli._resolve_contact(
                config, account=label, query=args.contact, cutoff_s=cutoff_s,
                chat_type=getattr(args, "chat_type", None), aliases_path=aliases_path,
            )
            if str(contact.get("nativeId")) != str(existing_state.get("contactNativeId")):
                reader.close()
                raise cli.ProductError("sync_identity_mismatch")
        elif cli._normalize_name(args.contact) not in cli._contact_match_fields(contact):
            reader.close()
            raise cli.ProductError("sync_identity_mismatch")
    lock: Path | None = None
    try:
        lock = cli._sync_lock(output)
        commitment = "sha256:" + reader.account_identity_commitment
        raw_contact_native_id = (
            existing_state.get("contactNativeId")
            if existing_state is not None
            else contact.get("nativeId")
        )
        contact_native_id = str(raw_contact_native_id or "")
        if not contact_native_id:
            raise cli.ProductError("sync_state_invalid")
        source_fingerprint = reader.contact_source_fingerprint(contact_native_id)
        if existing_state is not None:
            if (
                existing_state.get("format") != "wechat-direct-contact-sync.v1"
                or existing_state.get("account") != label
                or existing_state.get("accountIdentityCommitment") != commitment
                or existing_state.get("contactNativeId") != contact_native_id
            ):
                raise cli.ProductError("sync_identity_mismatch")
            mode = (
                "full_reconcile"
                if getattr(args, "full_reconcile", False)
                else "incremental"
            )
            manifest_path = output / "manifest.json"
            state_has_legacy_senders = (
                existing_state.get("senderIdentityVersion") != cli.SENDER_IDENTITY_VERSION
            )
            try:
                manifest = cli._read_json(manifest_path)
            except cli.ProductError as exc:
                raise cli.ProductError("sync_manifest_invalid") from exc
            if manifest is None:
                raise cli.ProductError("sync_manifest_invalid")
            legacy_senders = state_has_legacy_senders or (
                manifest.get("senderIdentityVersion") != cli.SENDER_IDENTITY_VERSION
            )
            # Full recheck is not permission to trust damaged old records or to
            # recertify their stored hashes. Recovery uses a separate destination.
            cli._verify_contact_fast_path_archive(output, manifest, existing_state)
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
                    raise cli.ProductError("sync_manifest_invalid")
                receipt = {
                    "status": "success",
                    "mode": "incremental",
                    "noChange": True,
                    "sourceMetadataFastPath": True,
                    "senderIdentityVersion": cli.SENDER_IDENTITY_VERSION,
                    "senderIdentityUnrecheckedRetainedCount": int(
                        manifest.get("senderIdentityUnrecheckedRetainedCount") or 0
                    ),
                    "account": label,
                    "accountIdentityCommitment": commitment,
                    "contact": contact,
                    "output": os.fspath(output),
                    "elapsedMs": round((cli.time.perf_counter() - started) * 1000, 3),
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
                    cli._write_json_atomic(output / "last-run.json", receipt)
                cli.sys.stdout.buffer.write(cli._canonical_bytes(receipt))
                return 0
        if getattr(args, "_fast_path_only", False):
            raise cli._ArchiveNeedsTransaction()
        end_s = cutoff_s
        if since_s is not None and since_s > end_s:
            raise cli.ProductError("time_window_reversed")
        contact_directory = cli._contact_directory(reader, contact_native_id)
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
            raise cli.ProductError("source_changed_during_sync_retry")
        contacts = {str(item["nativeId"]): item for item in contact_directory}
        catalog = source_fingerprint.get("messageSourceCatalogSha256")
        single_source = source_fingerprint.get("messageSourceCount") == 1 and cli._is_sha256(catalog)
        candidates = [
            cli._message_receipt(
                dict(item, messageSourceCatalogSha256=catalog)
                if single_source and item.get("shardLocalIdentity") and item.get("type") == "text"
                and item.get("serverId") in (None, 0, "0") else item,
                contacts=contacts,
                selected_contact=contact,
                account=label,
            )
            for item in fetched.get("messages") or []
        ]
        existing_rows = cli._read_jsonl(records_path)
        merged = {cli._message_export_key(item): item for item in existing_rows}
        cli._remap_legacy_local_sender_keys(merged, candidates)
        if single_source:
            cli._promote_local_text_keys(merged, candidates, catalog)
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
            key = cli._message_export_key(candidate)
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
            projected, media_counts = cli._sync_message_media(reader, candidate, output, previous=previous)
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
            ) != cli.SENDER_IDENTITY_VERSION and not previous.get(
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
                previous["messageSha256"] = cli._sha256(
                    cli._canonical_bytes(
                        {
                            key: value
                            for key, value in previous.items()
                            if key
                            not in {"nativeId", "messageSha256", "sender", "_pageKey"}
                        }
                    )
                )
                updated_count += 1
        ordered = cli._ordered_messages(merged)
        unrechecked_senders = sum(
            bool(item.get("senderIdentityRecheckGap")) for item in ordered
        )
        metadata_changed = existing_state is not None and existing_state.get(
            "contact"
        ) != cli._safe_contact(contact, label)
        changed = (
            existing_state is None
            or new_count > 0
            or updated_count > 0
            or metadata_changed
            or not records_path.is_file()
            or not context_path.is_file()
            or not ai_context_path.is_file()
        )
        ai_context, ai_message_count = cli._bounded_contact_ai_context(
            account=label,
            contact=contact,
            messages=ordered,
        )
        if changed:
            cli._write_jsonl_atomic(records_path, ordered)
            cli._write_text_atomic(
                context_path,
                cli._contact_ai_context(
                    account=label,
                    contact=contact,
                    messages=ordered,
                    full_archive=True,
                ),
            )
            cli._write_text_atomic(ai_context_path, ai_context)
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
        sender_role_counts = cli._sender_role_counts(ordered)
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
            "senderIdentityVersion": cli.SENDER_IDENTITY_VERSION,
            "senderIdentityUnrecheckedRetainedCount": unrechecked_senders,
            "account": label,
            "accountIdentityCommitment": commitment,
            "contactNativeId": contact_native_id,
            "contact": cli._safe_contact(contact, label),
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
        messages_sha = cli._sha256(records_path.read_bytes())
        context_bytes = context_path.read_bytes()
        ai_context_bytes = ai_context_path.read_bytes()
        manifest = {
            "format": "wechat-direct-contact-export.v1",
            "completedAt": datetime.now(cli.LOCAL_TIMEZONE).isoformat(),
            "senderIdentityVersion": cli.SENDER_IDENTITY_VERSION,
            "senderIdentityUnrecheckedRetainedCount": unrechecked_senders,
            "account": label,
            "accountIdentityCommitment": commitment,
            "contact": cli._safe_contact(contact, label),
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
            "aiDefaultSha256": cli._sha256(ai_context_bytes),
            "aiDefaultMessageCount": ai_message_count,
            "archivePath": "context.md",
            "archiveBytes": len(context_bytes),
            "archiveSha256": cli._sha256(context_bytes),
            "messagesPath": "messages.jsonl",
            "messagesSha256": messages_sha,
            "lastCreateTimeS": state["lastCreateTimeS"],
            "unknownSenderCount": unknown_senders,
            "unlabeledGroupMemberCount": unlabeled_group_members,
            "unavailableMediaCount": unavailable_media,
            "mediaGapCounts": dict(Counter(reason for item in ordered for media in item.get("media_manifest", [])
                if (reason := cli._media_gap_reason(media)))),
            "sourceFingerprint": source_fingerprint.get("sha256"),
            "sourceFingerprintFiles": source_fingerprint.get("fileCount"),
        }
        manifest["manifestSha256"] = cli._sha256(cli._canonical_bytes(manifest))
        cli._write_json_atomic(output / "manifest.json", manifest)
        cli._write_json_atomic(state_path, state)
        elapsed_ms = round((cli.time.perf_counter() - started) * 1000, 3)
        receipt = {
            "status": "success",
            "mode": mode,
            "noChange": not changed,
            "senderIdentityVersion": cli.SENDER_IDENTITY_VERSION,
            "senderIdentityUnrecheckedRetainedCount": unrechecked_senders,
            "account": label,
            "accountIdentityCommitment": commitment,
            "contact": cli._safe_contact(contact, label),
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
        cli._write_json_atomic(output / "last-run.json", receipt)
        cli.sys.stdout.buffer.write(cli._canonical_bytes(receipt))
        return 0
    finally:
        reader.close()
        if lock is not None:
            lock.unlink(missing_ok=True)


def _moment_export_key(moment: Mapping[str, Any]) -> str:
    cli = _cli()
    native_id = str(moment.get("nativeId") or "")
    if native_id:
        return "native:" + native_id
    return "sha256:" + hashlib.sha256(cli._canonical_bytes(moment)).hexdigest()


def _moments_ai_context(
    *,
    account: str,
    contact: Mapping[str, Any] | None,
    moments: list[Mapping[str, Any]],
    full_archive: bool = False,
    omitted_moments: int = 0,
) -> str:
    cli = _cli()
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
        day, clock = cli._local_time_label(moment.get("createTime"))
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
        if not full_archive and len(body) > cli.MAX_AI_ITEM_CHARS:
            body = (
                body[:cli.MAX_AI_ITEM_CHARS]
                + "[本条正文为控制注意力已截断；完整内容见 context.md]"
            )
        lines.append(f"[{clock}] {speaker}：{body}")
        lines.extend(cli._media_context_lines(moment))
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _bounded_moments_ai_context(
    *,
    account: str,
    contact: Mapping[str, Any] | None,
    moments: list[Mapping[str, Any]],
) -> tuple[str, int]:
    cli = _cli()
    window = list(moments[-cli.DEFAULT_AI_CONTEXT_MESSAGES:])
    while True:
        rendered = cli._moments_ai_context(
            account=account,
            contact=contact,
            moments=window,
            omitted_moments=max(0, len(moments) - len(window)),
        )
        if len(rendered.encode("utf-8")) <= cli.MAX_AI_CONTEXT_BYTES or not window:
            return rendered, len(window)
        window = window[1:]


def _default_moments_export_path(
    account: str,
    contact_query: str | None,
    *,
    self_requested: bool = False,
) -> Path:
    cli = _cli()
    if self_requested:
        leaf = "self"
    elif not contact_query:
        leaf = "all-current-cache"
    else:
        identity = hashlib.sha256(
            cli._normalize_name(contact_query).encode("utf-8")
        ).hexdigest()[:16]
        leaf = "contact-" + identity
    return cli._default_export_root() / "moments" / account / leaf


@_transactional_archive
def command_sync_moments(args: argparse.Namespace) -> int:
    cli = _cli()
    started = cli.time.perf_counter()
    cutoff_s = int(cli.time.time())
    config = cli._read_config(cli._resolve_config_path(getattr(args, "config", None)))
    self_requested = bool(getattr(args, "self", False))
    if str(args.account) not in cli.ACCOUNT_LABELS:
        raise cli.ProductError("moments_explicit_account_required")
    if self_requested and args.contact:
        raise cli.ProductError("moments_subject_selector_conflict")
    output = (
        Path(args.output)
        if args.output
        else cli._default_moments_export_path(
            str(args.account),
            args.contact,
            self_requested=self_requested,
        )
    ).resolve()
    if output.exists() and not output.is_dir():
        raise cli.ProductError("sync_output_is_not_directory")
    state_path = output / "state.json"
    records_path = output / "moments.jsonl"
    context_path = output / "context.md"
    ai_context_path = output / "ai-context.md"
    existing_state = cli._read_json(state_path)
    if existing_state is None and output.exists() and any(output.iterdir()):
        raise cli.ProductError("sync_output_not_initialized")
    if existing_state is not None:
        cli._verified_archive(output)
    contact: dict[str, Any] | None = None
    if existing_state is not None:
        label = str(existing_state.get("account") or "")
        if label not in cli.ACCOUNT_LABELS or args.account != label:
            raise cli.ProductError("sync_identity_mismatch")
        selected = cli._account_config(config, label)
        reader = cli._reader(selected, cutoff_s)
        stored_contact = existing_state.get("contact")
        if stored_contact is not None and not isinstance(stored_contact, Mapping):
            reader.close()
            raise cli.ProductError("sync_state_invalid")
        contact = dict(stored_contact) if isinstance(stored_contact, Mapping) else None
        if self_requested:
            cli._verify_moments_self_identity(selected, reader)
            if (
                contact is None
                or not contact.get("isSelf")
                or str(contact.get("nativeId") or "") != reader.moments_self_native_id
            ):
                reader.close()
                raise cli.ProductError("sync_identity_mismatch")
        elif args.contact and (
            contact is None
            or cli._normalize_name(args.contact) not in cli._contact_match_fields(contact)
        ):
            reader.close()
            raise cli.ProductError("sync_identity_mismatch")
        elif not args.contact and contact is not None:
            reader.close()
            raise cli.ProductError("sync_identity_mismatch")
    elif args.contact or self_requested:
        label, reader, contact = cli._resolve_moments_subject(
            config,
            account=str(args.account),
            query=args.contact,
            self_requested=self_requested,
            cutoff_s=cutoff_s,
            aliases_path=cli._aliases_path(cli._resolve_config_path(getattr(args, "config", None))),
        )
    else:
        label = str(args.account)
        reader = cli._reader(cli._account_config(config, label), cutoff_s)
    lock: Path | None = None
    try:
        lock = cli._sync_lock(output)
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
            raise cli.ProductError("sync_identity_mismatch")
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
            manifest = cli._read_json(manifest_path)
            if manifest is None:
                raise cli.ProductError("sync_manifest_invalid")
            if manifest.get("sourceFingerprint") != existing_state.get(
                "sourceFingerprint"
            ) or int(manifest.get("preservedMomentCount") or 0) != int(
                existing_state.get("preservedMomentCount") or 0
            ):
                raise cli.ProductError("sync_manifest_state_mismatch")
            receipt = {
                "status": "success",
                "mode": "incremental",
                "noChange": True,
                "sourceMetadataFastPath": True,
                "account": label,
                "accountIdentityCommitment": commitment,
                "contact": contact,
                "output": os.fspath(output),
                "elapsedMs": round((cli.time.perf_counter() - started) * 1000, 3),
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
                cli._write_json_atomic(output / "last-run.json", receipt)
            cli.sys.stdout.buffer.write(cli._canonical_bytes(receipt))
            return 0
        if getattr(args, "_fast_path_only", False):
            raise cli._ArchiveNeedsTransaction()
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
            raise cli.ProductError("source_changed_during_sync_retry")
        contacts = {
            str(item["nativeId"]): cli._safe_contact(item, label)
            for item in contact_directory
        }
        if contact is not None and contact_native_id:
            contacts[contact_native_id] = cli._safe_contact(contact, label)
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
        existing_rows = cli._read_jsonl(records_path)
        previous_by_key = {cli._moment_export_key(item): item for item in existing_rows}
        current_by_key = {cli._moment_export_key(item): item for item in current}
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
        ) != (cli._safe_contact(contact, label) if contact else None)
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
        ai_context, ai_moment_count = cli._bounded_moments_ai_context(
            account=label,
            contact=contact,
            moments=ordered,
        )
        if changed:
            cli._write_jsonl_atomic(records_path, ordered)
            cli._write_text_atomic(
                context_path,
                cli._moments_ai_context(
                    account=label,
                    contact=contact,
                    moments=ordered,
                    full_archive=True,
                ),
            )
            cli._write_text_atomic(ai_context_path, ai_context)
        state = {
            "format": "wechat-direct-moments-sync.v1",
            "account": label,
            "accountIdentityCommitment": commitment,
            "contactNativeId": contact_native_id,
            "contact": cli._safe_contact(contact, label) if contact else None,
            "historyScope": "current_local_cache_only",
            "lastSourceSnapshotCutoffS": cutoff_s,
            "actualVisibleCutoffS": source.get("sourceVisibleCutoffS"),
            "preservedMomentCount": len(ordered),
            "targetCacheStatus": target_cache_status,
            "sourceFingerprint": source_fingerprint.get("sha256"),
        }
        records_sha = cli._sha256(records_path.read_bytes())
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
            "contact": cli._safe_contact(contact, label) if contact else None,
            "historyScope": "current_local_cache_only",
            "currentCacheRows": len(current),
            "preservedMomentCount": len(ordered),
            "targetCacheStatus": target_cache_status,
            "aiDefaultPath": "ai-context.md",
            "aiDefaultBytes": len(ai_context_bytes),
            "aiDefaultSha256": cli._sha256(ai_context_bytes),
            "aiDefaultMomentCount": ai_moment_count,
            "archivePath": "context.md",
            "archiveBytes": len(context_bytes),
            "archiveSha256": cli._sha256(context_bytes),
            "momentsPath": "moments.jsonl",
            "momentsSha256": records_sha,
            "unopenedMediaCount": unopened_media,
            "gaps": source_gaps,
            "sourceFingerprint": source_fingerprint.get("sha256"),
            "sourceFingerprintFiles": source_fingerprint.get("fileCount"),
        }
        manifest["manifestSha256"] = cli._sha256(cli._canonical_bytes(manifest))
        cli._write_json_atomic(output / "manifest.json", manifest)
        cli._write_json_atomic(state_path, state)
        receipt = {
            "status": "success",
            "mode": "full" if existing_state is None else "incremental",
            "noChange": not changed,
            "account": label,
            "accountIdentityCommitment": commitment,
            "contact": cli._safe_contact(contact, label) if contact else None,
            "output": os.fspath(output),
            "elapsedMs": round((cli.time.perf_counter() - started) * 1000, 3),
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
        cli._write_json_atomic(output / "last-run.json", receipt)
        cli.sys.stdout.buffer.write(cli._canonical_bytes(receipt))
        return 0
    finally:
        reader.close()
        if lock is not None:
            lock.unlink(missing_ok=True)


def command_preserve(args: argparse.Namespace) -> int:
    cli = _cli()
    output = Path(args.output)
    if output.exists():
        raise cli.ProductError("preservation_output_already_exists")
    context = cli._complete_context(args)
    incomplete = output.with_name(output.name + ".incomplete")
    if incomplete.exists():
        raise cli.ProductError("preservation_incomplete_output_exists")
    incomplete.mkdir(parents=True)
    try:
        files: list[dict[str, Any]] = []
        media_files: list[dict[str, Any]] = []
        derived_files: list[dict[str, Any]] = []
        media_directory = incomplete / "media"
        config = cli._read_config(cli._resolve_config_path(getattr(args, "config", None)))
        with cli._reader(cli._account_config(config, str(context["account"])), int(cli.time.time())) as reader:
            if (
                "sha256:" + reader.account_identity_commitment
                != context["accountIdentityCommitment"]
            ):
                raise cli.ProductError("reading_account_changed_during_export")
            occurrence = 0
            for message in [*context["messages"], *context.get("quotedMessages", [])]:
                native_id = message.get("nativeId") or {}
                native_label = cli._safe_filename(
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
                    extension = cli._media_extension(payload, media.get("kind"))
                    filename = (
                        f"{native_label}-{occurrence:03d}-"
                        f"{cli._safe_filename(media.get('kind'))}{extension}"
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
                        "sha256": cli._sha256(payload),
                        "messageNativeId": native_id,
                        "mediaId": media.get("mediaId"),
                        "kind": media.get("kind"),
                        "locatorSha256": cli._sha256(str(media["locator"]).encode("utf-8")),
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
                    if media.get("kind") == "voice" and cli._is_tencent_silk(payload):
                        decoded_relative = relative.with_suffix(".wav")
                        decoded_target = incomplete / decoded_relative
                        try:
                            cli._decode_voice_file(target, decoded_target)
                        except cli.ProductError as exc:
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
                                "sha256": cli._sha256(decoded),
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

        cli._finalize_package_delivery(context)
        context.pop("manifestSha256", None)
        context["manifestSha256"] = cli._sha256(cli._canonical_bytes(context))
        cli._write_json(incomplete / "messages.json", context)
        files.insert(
            0,
            {
                "path": "messages.json",
                "bytes": (incomplete / "messages.json").stat().st_size,
                "sha256": cli._sha256((incomplete / "messages.json").read_bytes()),
            },
        )
        manifest = {
            "format": "wechat-direct-preservation.v1",
            "status": context["status"],
            "delivery": context["delivery"],
            "createdAtS": int(cli.time.time()),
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
        manifest["manifestSha256"] = cli._sha256(cli._canonical_bytes(manifest))
        cli._write_json(incomplete / "manifest.json", manifest)
        incomplete.replace(output)
    except Exception:
        shutil.rmtree(incomplete)
        raise
    cli.sys.stdout.buffer.write(
        cli._canonical_bytes(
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
    cli = _cli()
    copied = argparse.Namespace()
    vars(copied).update(vars(args))
    copied._materializing = True
    return cli._context_result(copied)


@_transactional_archive
def command_repair_media(args: argparse.Namespace) -> int:
    cli = _cli()
    output = Path(args.output)
    manifest = cli._read_json(output / "manifest.json")
    state = cli._read_json(output / "state.json")
    if (
        not manifest
        or not state
        or manifest.get("format") != "wechat-direct-contact-export.v1"
    ):
        raise cli.ProductError("repair_requires_contact_archive")
    old_check = cli._verify_export_result(output)
    allowed = {"export_media_unavailable"}
    if set(old_check["errors"]) - allowed:
        raise cli.ProductError(
            "archive_verification_failed:" + ",".join(old_check["errors"])
        )
    if state.get("account") != args.account or cli._normalize_name(
        args.contact
    ) not in cli._contact_match_fields(state.get("contact") or {}):
        raise cli.ProductError("sync_identity_mismatch")
    config = cli._read_config(cli._resolve_config_path(getattr(args, "config", None)))
    rows = cli._read_jsonl(output / "messages.jsonl")
    target_id = getattr(args, "message_id", None)
    selected = [
        row
        for row in rows
        if not target_id
        or str((row.get("nativeId") or {}).get("value")) == target_id
        or cli._message_export_key(row) == target_id
    ]
    if target_id and len(selected) != 1:
        raise cli.ProductError("repair_message_not_unique")
    totals: dict[str, int] = {}
    attempted = 0
    with cli._reader(cli._account_config(config, args.account), int(cli.time.time())) as reader:
        if "sha256:" + reader.account_identity_commitment != state.get(
            "accountIdentityCommitment"
        ):
            raise cli.ProductError("sync_identity_mismatch")
        for row in selected:
            updated = []
            for media in row.get("media_manifest") or []:
                original = cli._contained_export_path(output, media.get("exportedPath"))
                original_valid = original is not None and cli._file_sha256_and_size(
                    original
                ) == (media.get("sha256"), media.get("bytes"))
                wav = media.get("derivedVoiceWav")
                wav_path = (
                    cli._contained_export_path(output, wav.get("path"))
                    if isinstance(wav, dict)
                    else None
                )
                wav_valid = wav_path is not None and cli._file_sha256_and_size(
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
                                           exportStatus="open_failed", exportGap=cli._media_failure_reason(exc))
                        else:
                            for field in ("openable", "materializable", "requiresNetwork", "requiresLiveAccount",
                                          "open_status", "processing_state", "resolution_gap", "exact_lookup_unavailable",
                                          "exportStatus", "exportGap"):
                                pending.pop(field, None)
                            pending.update(current)
                if not wav_valid:
                    pending.pop("derivedVoiceWav", None)
                projected, counts = cli._sync_message_media(
                    local_reader, {"media_manifest": [pending]}, output
                )
                candidate = projected["media_manifest"][0]
                # The local lookup can still fail or fall back to a thumbnail on open.
                if original_valid and thumbnail and (
                    cli._media_gap_reason(candidate) or candidate.get("quality") not in {"standard", "original"}
                ):
                    candidate = media
                updated.append(candidate)
                for key, value in counts.items():
                    totals[key] = totals.get(key, 0) + value
            if updated:
                row["media_manifest"] = updated
    cli._write_jsonl_atomic(output / "messages.jsonl", rows)
    full = cli._contact_ai_context(
        account=args.account, contact=state["contact"], messages=rows, full_archive=True
    )
    ai, count = cli._bounded_contact_ai_context(
        account=args.account, contact=state["contact"], messages=rows
    )
    cli._write_text_atomic(output / "context.md", full)
    cli._write_text_atomic(output / "ai-context.md", ai)
    manifest.update(
        completedAt=datetime.now(cli.LOCAL_TIMEZONE).isoformat(),
        messagesSha256=cli._sha256((output / "messages.jsonl").read_bytes()),
        archiveSha256=cli._sha256(full.encode("utf-8")),
        archiveBytes=len(full.encode("utf-8")),
        aiDefaultSha256=cli._sha256(ai.encode("utf-8")),
        aiDefaultBytes=len(ai.encode("utf-8")),
        aiDefaultMessageCount=count,
        unavailableMediaCount=sum(
            m.get("exportStatus") != "available_local"
            for row in rows
            for m in row.get("media_manifest", [])
        ),
        mediaGapCounts=dict(Counter(
            reason for row in rows for m in row.get("media_manifest", [])
            if (reason := cli._media_gap_reason(m))
        )),
    )
    manifest.pop("manifestSha256", None)
    manifest["manifestSha256"] = cli._sha256(cli._canonical_bytes(manifest))
    cli._write_json_atomic(output / "manifest.json", manifest)
    gaps = sum(
        bool(m.get("voiceWavGap")) or cli._media_gap_reason(m) is not None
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
    cli._write_json_atomic(output / "last-run.json", receipt)
    cli.sys.stdout.buffer.write(cli._canonical_bytes(receipt))
    return 0
