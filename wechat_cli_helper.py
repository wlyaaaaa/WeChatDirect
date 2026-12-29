"""On-demand native helper, paced sending and background wait-new commands."""

from __future__ import annotations

import argparse
import hmac
import importlib.util
import os
from collections import Counter
from contextlib import redirect_stdout
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping


def _cli():
    import wechat_cli

    return wechat_cli


def _helper_config_path(explicit=None) -> Path:
    cli = _cli()
    value = explicit or os.environ.get("WECHAT_DIRECT_HELPER_CONFIG") or cli._local_settings().get("helper_config")
    if not value:
        raise cli.ProductError("helper_config_not_configured")
    return Path(value)


def _helper_expected_identity(account: Mapping[str, str]) -> str:
    cli = _cli()
    _root, _key, identity = cli.load_direct_source_identity(account["config_path"], account["local_state_path"])
    if not hmac.compare_digest(cli._sha256(identity.encode("utf-8")), account["expected_source_identity_sha256"]):
        raise cli.ProductError("wechat_account_identity_binding_mismatch")
    wxid = cli.moments_author_identity(identity)
    if not hmac.compare_digest(cli._sha256(wxid.encode("utf-8")), account["expected_moments_author_sha256"]):
        raise cli.ProductError("wechat_moments_identity_binding_mismatch")
    return wxid


def _helper_emoji_cache_key(account: Mapping[str, str]) -> bytes:
    cli = _cli()
    import wechat_helper as helper

    try:
        settings = helper.load_settings(cli._helper_config_path())
        return helper.read_emoticon_cache_key(
            settings, expected_wxid=cli._helper_expected_identity(account),
            expected_sha256=account["expected_moments_author_sha256"],
        )
    except helper.HelperError as exc:
        raise cli.ProductError(str(exc), **exc.details) from exc


def _helper_cached_image(account, payload):
    cli = _cli()
    import wechat_helper as helper

    try:
        return helper.read_cached_image(helper.load_settings(cli._helper_config_path()),
            account=account.get("label"), account_sha256=account["expected_moments_author_sha256"],
            chat_hash=str(payload.get("message_table", ""))[4:].lower(), server_id=payload.get("server_id"))
    except (helper.HelperError, cli.ProductError, OSError, ValueError):
        return None


def _download_image_for_open(account, reader, locator, *, deadline):
    cli = _cli()
    import wechat_helper as helper

    started = cli.time.monotonic()
    try:
        attributes, chat, server = reader.image_download_request(locator)
        return helper.download_image_for_open(helper.load_settings(cli._helper_config_path()), deadline=deadline, account=account["label"],
            expected_wxid=reader.moments_self_native_id, expected_sha256=account["expected_moments_author_sha256"],
            chat_id=chat, server_id=server, attributes=attributes)
    except Exception as error:
        code = str(error) if isinstance(error, (helper.HelperError, cli.ProductError, cli.WeChatDirectError)) else "native_image_download_unavailable"
        return None, {"attempted": False, "reason": code, "downloadElapsedSeconds": round(cli.time.monotonic() - started, 3)}


def _helper_target(args, config, config_path):
    cli = _cli()
    if getattr(args, "target", None):
        return args.target
    if not getattr(args, "contact", None):
        return None
    _label, reader, contact = cli._resolve_contact(
        config, account=args.account, query=args.contact, cutoff_s=int(cli.time.time()),
        aliases_path=cli._aliases_path(config_path), allow_partial=False,
        chat_type=getattr(args, "chat_type", None))
    try:
        resolution = contact.get("resolution", {})
        if resolution.get("staleAliases") and resolution.get("matchKind") != "alias":
            raise cli.ProductError(
                "helper_stale_alias_requires_resolution", staleAliases=resolution["staleAliases"],
                nextAction="verify_explicit_target_or_repair_alias_before_sending")
        if resolution.get("matchKind") not in {"exact", "alias"}:
            raise cli.ProductError("helper_exact_contact_required")
        return str(contact["nativeId"])
    finally:
        reader.close()


class _HelperJsonOutput:
    def write(self, value):
        cli = _cli()
        cli.sys.stdout.buffer.write(value.encode("utf-8"))

    def flush(self):
        cli = _cli()
        cli.sys.stdout.buffer.flush()


def _helper_received_voice(account, event):
    cli = _cli()
    chat, sender = event.get("chat_id"), event.get("sender_id")
    server = str(event.get("native_message_id") or "")
    is_self = event.get("is_self")
    if (not isinstance(chat, str) or not chat or not isinstance(sender, str) or not sender
            or not server.isdigit() or int(server) <= 0 or type(is_self) is not bool):
        return None
    for attempt in range(3):
        with cli._reader(account, int(cli.time.time())) as reader:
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
            cli.time.sleep(0.15)
    return None


def command_helper(args: argparse.Namespace) -> int:
    # All ordinary reading/doctor paths stay independent of this optional module.
    cli = _cli()
    import wechat_helper as helper

    try:
        if args.helper_action in helper.UNAVAILABLE:
            raise helper.HelperError("helper_capability_unavailable", capability=args.helper_action,
                                     wechatVersion="4.1.15.13")
        if args.helper_action in helper.LIVE_SESSION_ACTIONS:
            raise helper.HelperError("helper_live_session_required",
                                     nextAction="use_friend_requests_and_accept_friend_in_the_same_live_helper_session")
        settings = helper.load_settings(cli._helper_config_path(args.helper_config))
        if args.helper_action in {"status", "capabilities"}:
            receipt = helper.environment_status(settings)
        else:
            config_path = cli._resolve_config_path(args.config)
            config = cli._read_config(config_path)
            account = cli._account_config(config, args.account)
            expected_wxid = cli._helper_expected_identity(account)
            session = helper.HelperSession(
                settings, account=args.account, expected_wxid=expected_wxid,
                expected_sha256=account["expected_moments_author_sha256"],
                event_targets=getattr(args, "event_target", None) or ("filehelper",),
                voice_reader=lambda event: cli._helper_received_voice(account, event))
            if args.helper_action == "session":
                if args.realtime:
                    if not args.asr_root:
                        raise cli.ProductError("realtime_asr_root_required")
                    from wechat_realtime import RealtimeContextSession
                    session = RealtimeContextSession(session, asr_root=args.asr_root, account=account,
                        reader_factory=lambda: cli._reader(account, int(cli.time.time())))
                    try:
                        ready = session.prepare()
                    except Exception as exc:
                        session.close()
                        raise cli.ProductError("realtime_local_prepare_failed", diagnostic=str(exc)) from exc
                    helper._emit(cli._HelperJsonOutput(), ready)
                # JSONL input is always UTF-8, independent of the Windows console code page.
                source = (line.decode("utf-8") for line in cli.sys.stdin.buffer)
                return helper.run_session(session, source, cli._HelperJsonOutput())
            request = {"action": args.helper_action}
            target = cli._helper_target(args, config, config_path)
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
                    raise cli.ProductError("helper_text_file_unavailable") from exc
            if getattr(args, "member", None):
                request["members"] = args.member
            with redirect_stdout(cli.sys.stderr):
                deadline = cli.time.monotonic() + helper.BRIDGE_WAIT_SECONDS
                turn = helper.take_send_turn(args.account)
                try:
                    receipt = helper.run_once(session, request, seconds=deadline - cli.time.monotonic())
                finally:
                    turn.close()
        cli.sys.stdout.buffer.write(cli._canonical_bytes(receipt))
        return 0 if receipt["status"] == "success" else 2
    except helper.HelperError as exc:
        raise cli.ProductError(str(exc), **exc.details) from exc


def _paced_moment(timestamp) -> str:
    cli = _cli()
    return datetime.fromtimestamp(timestamp, cli.LOCAL_TIMEZONE).isoformat(timespec="seconds")


def _check_personal_access():
    cli = _cli()
    try:
        path = cli._local_settings().get("personal_data_access")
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
    raise cli.ProductError("personal_data_locked", status="locked", required_action=(
        result.get("required_action") if isinstance(result, dict) else None) or "unlock_personal_data")


def _paced_read(args, query, *window) -> list[dict[str, Any]]:
    cli = _cli()
    argv = ["context", "--account", args.account, "--contact", query, "--return-limit", "40",
            "--byte-limit", "65536", *window]
    if args.config:
        argv += ["--config", args.config]
    if args.chat_type:
        argv += ["--chat-type", args.chat_type]
    messages, request = [], cli.parser().parse_args(argv)
    if cli._watch_query(args):
        # The reader already selected the exact inbound hits. Keep their full
        # text internally and use complete scan pages for the gap counts.
        request.watch_me, request.watch_name, request.watch_topic = args.watch_me, args.watch_name, args.watch_topic
        request._watch_target = query
        request._materializing = True
        request.scan_limit = request.return_limit = cli.MAX_RETURN_MESSAGES
        gaps = Counter()
    for result in cli.iter_context_pages(request, max_pages=None if "--since" in window else 1):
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
    cli = _cli()
    brief = {"time": cli._paced_moment(message["createTime"]), "role": message.get("senderRole"),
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
    cli = _cli()
    recent = cli._paced_read(args, query, "--lookback-days", "30")
    other = [message for message in recent if message.get("senderRole") != "self"]
    mine = [message for message in recent if message.get("senderRole") == "self"]
    return {"now": cli._paced_moment(now),
            "lastFromOther": cli._paced_brief(other[-1], now) if other else None,
            "lastFromSelf": cli._paced_brief(mine[-1], now) if mine else None}


def _paced_session(helper, args, config, *, event_targets=("filehelper",)):
    cli = _cli()
    account = cli._account_config(config, args.account)
    return helper.HelperSession(
        helper.load_settings(cli._helper_config_path(args.helper_config)), account=args.account,
        event_targets=event_targets,
        expected_wxid=cli._helper_expected_identity(account),
        expected_sha256=account["expected_moments_author_sha256"],
        voice_reader=lambda event: cli._helper_received_voice(account, event))


def _bubble_key(text) -> str:
    # The reader strips message ends, so compare bubbles the same way.
    return (text or "").strip()


def command_send_paced(args: argparse.Namespace) -> int:
    cli = _cli()
    import wechat_helper as helper

    def finish(report, code=0):
        cli.sys.stdout.buffer.write(cli._canonical_bytes(report))
        return code

    try:
        for bubble in args.bubble:
            helper._text(bubble)
        cli._check_personal_access()
        config_path = cli._resolve_config_path(args.config)
        config = cli._read_config(config_path)
        target = cli._helper_target(args, config, config_path)
        since = cli._parse_time(args.since, default=0)
        start_at = cli._parse_time(args.not_before, default=0)
        now = cli.time.time()
        if args.wait_after and not all(0 < value < float("inf") for value in (args.settle_seconds, args.max_minutes)):
            raise cli.ProductError("wait_intervals_must_be_positive_and_finite")

        def stop_requested():
            return bool(args.stop_file and args.stop_file.exists())

        def pause(seconds):
            # Short steps so the stop file can cancel a scheduled send.
            while seconds > 0 and not stop_requested():
                step = min(seconds, 1.0)
                cli.time.sleep(step)
                seconds -= step

        def unplanned(index):
            remaining = [cli._bubble_key(text) for text in args.bubble[:index]]
            moved = []
            for message in sorted(cli._paced_read(args, target, "--since", cli._paced_moment(since)),
                                  key=lambda message: message["createTime"]):
                if message["createTime"] <= since:
                    continue
                if message.get("senderRole") == "self" and cli._bubble_key(message.get("content")) in remaining:
                    remaining.remove(cli._bubble_key(message.get("content")))
                else:
                    moved.append(message)
            return moved

        def newer(index):
            return [] if target == "filehelper" else [cli._paced_brief(message) for message in unplanned(index)]

        plan = cli.paced.make_plan(args.bubble, chars_per_minute=args.cpm, next_think=args.think)
        first_at = max(now, start_at) + plan[0]["waitSeconds"]
        report = {"account": args.account, "target": target, **cli._paced_timing(args, target, now), "plan": plan,
                  "firstBubbleAt": cli._paced_moment(first_at),
                  "lastBubbleAt": cli._paced_moment(first_at + sum(step["waitSeconds"] for step in plan[1:]))}
        moved = newer(0)
        if moved:
            return finish({**report, "status": "chat_moved", "new": moved, "sent": [], "unsent": args.bubble}, 2)
        if not args.send:
            return finish({**report, "status": "plan_only"})

        if stop_requested():
            return finish({**report, "status": "stop_file_exists", "sent": [], "unsent": args.bubble}, 2)
        session = cli._paced_session(helper, args, config, event_targets=(target,) if args.wait_after else ("filehelper",))
        pause(max(0.0, start_at - cli.time.time()))
        if stop_requested():
            return finish({**report, "status": "stopped", "sent": [], "unsent": args.bubble})
        started = cli.time.time()
        waited, wait_info, turn, watched = None, {"pushAvailable": True}, None, False
        own_echoes = [cli._bubble_key(text) for text in args.bubble]

        def other_event(event):
            # Our own bubbles coming back must not read as the owner replying by hand.
            if event.get("is_self") and cli._bubble_key(event.get("text")) in own_echoes:
                own_echoes.remove(cli._bubble_key(event.get("text")))
                return False
            return True

        def read_after_send():
            return unplanned(len(args.bubble))

        with redirect_stdout(cli.sys.stderr):
            try:
                # Any wait on this account sees the turn, disconnects, and reconnects once it is released.
                deadline = cli.time.monotonic() + helper.BRIDGE_WAIT_SECONDS
                turn = helper.take_send_turn(args.account, stopped=stop_requested if args.stop_file else None)
                helper.start_when_free(session, seconds=deadline - cli.time.monotonic(), stopped=stop_requested)
                result = cli.paced.run_plan(
                    plan, started_at=started, newer_messages=newer, sleep=pause, stopped=stop_requested,
                    send=lambda text: session.execute({"action": "send-text", "target": target, "text": text}))
                watched = args.wait_after and helper.named_lock_exists(helper.waiter_name(args.account, target))
                if args.wait_after and result["status"] == "sent" and not watched:
                    # Same connection: nothing the other side sends after the last bubble falls in a gap.
                    try:
                        waited = cli._wait_on_session(args, session, target, since, read_after_send, wait_info,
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
            result["wait"] = {"status": "existing_waiter", "since": cli._paced_moment(since), "new": [],
                              "nextSince": cli._paced_moment(since)}
        locked = None
        if waited is not None:
            try:
                waited = cli._finish_wait(waited, read_after_send)
            except Exception as exc:
                # The bubbles are already out: never let this end as an error that reads like "not sent".
                details = getattr(exc, "details", {})
                if details.get("status") == "locked":
                    locked = waited = {"new": [], "error": str(exc), **details}
                else:
                    waited = {**waited, "status": "read_failed", "error": str(exc), **details}
            result["wait"] = cli._wait_report(waited, since, wait_info, started)
        if locked:
            result["readback"], result["readbackComplete"], result["newAfterSend"] = None, False, []
            return finish({**report, "lastFromOther": None, "lastFromSelf": None, **result, "cleanup": cleanup}, 2)
        for item in result["sent"]:
            item["acceptedAt"] = cli._paced_moment(item["acceptedAt"])
        sent_texts = [cli._bubble_key(item["text"]) for item in result["sent"]]
        try:
            back = cli._paced_read(args, target, "--since", cli._paced_moment(started - 5))
            found = [cli._paced_brief(message) for message in back
                     if message.get("senderRole") == "self" and message["createTime"] >= int(started) - 5
                     and cli._bubble_key(message.get("content")) in sent_texts]
            result["readback"] = found
            # A long --wait-after can also read back later identical messages from the owner.
            result["readbackComplete"] = [cli._bubble_key(item["content"]) for item in found][:len(sent_texts)] == sent_texts
            result["newAfterSend"] = [] if target == "filehelper" else [
                cli._paced_brief(message) for message in back
                if message["createTime"] > since and message.get("senderRole") != "self"]
            if "wait" in result:
                # Move past our own bubbles only: a later message not in wait.new must still come up next time.
                result["wait"]["nextSince"] = cli._paced_moment(max(
                    [cli._parse_time(result["wait"]["nextSince"], default=0)]
                    + [message["createTime"] for message in back if message.get("senderRole") == "self"
                       and cli._bubble_key(message.get("content")) in sent_texts]))
        except Exception as exc:  # whatever fails here, the send result above must still be reported
            result["readback"], result["readbackComplete"], result["readbackError"] = None, False, str(exc)
        ok = result["status"] in ("sent", "stopped") and result.get("wait", {}).get("status") in (None, *cli.WAIT_OK_STATUSES)
        return finish({**report, **result, "cleanup": cleanup}, 0 if ok else 2)
    except cli.ProductError as exc:
        if exc.details.get("status") == "locked":
            return finish(exc.details, 2)
        raise
    except helper.HelperError as exc:
        raise cli.ProductError(str(exc), **exc.details) from exc


def _connect_after_send_turn(helper, session, args, deadline, *, watch_target=None):
    """Keep the original wait deadline while yielding to a sender and retrying a busy bridge."""
    cli = _cli()
    def check_wait():
        if args.stop_file and args.stop_file.exists():
            raise cli.ProductError("wait_stopped", status="stopped")
        if cli.time.monotonic() >= deadline:
            raise cli.ProductError("wait_timed_out", status="timed_out")

    while (helper.named_lock_exists(helper.send_turn_name(args.account))
           or (watch_target and helper.named_lock_exists(helper.waiter_name(args.account, watch_target)))):
        check_wait()
        cli.time.sleep(min(cli.SEND_TURN_POLL_SECONDS, max(0, deadline - cli.time.monotonic())))
    helper.start_when_free(session, seconds=min(helper.BRIDGE_WAIT_SECONDS, deadline - cli.time.monotonic()),
                           stopped=check_wait)
    check_wait()


def _wait_on_session(args, session, target, since, read, info, keep_event=lambda _event: True, *,
                     deadline=None, send_turn=None):
    cli = _cli()
    import wechat_helper as helper
    import wechat_wait

    if deadline is None:
        deadline = cli.time.monotonic() + args.max_minutes * 60
    matching_only = bool(cli._watch_query(args))

    def event(seconds):
        if args.stop_file and args.stop_file.exists():
            raise cli.ProductError("wait_stopped", status="stopped")
        if helper.named_lock_exists(helper.send_turn_name(args.account)):
            # One connection per WeChat process: step aside, then let the record cover the gap.
            info["steppedAsideForSend"] = info.get("steppedAsideForSend", 0) + 1
            session.close()
            cli._connect_after_send_turn(helper, session, args, deadline, watch_target=target if matching_only else None)
            return [{"resync": True}]
        receipt = session.execute({"action": "receive", "seconds": seconds, "limit": 100})
        if receipt.get("dropped"):
            raise cli.ProductError("event_buffer_overflow", status="connection_lost")
        events = [item for item in receipt.get("events", []) if keep_event(item)]
        if events and "firstEventReceivedAt" not in info:
            info["firstEventReceivedAt"], info["firstEventId"] = events[0]["received_at"], str(events[0].get("native_message_id") or "")
        return events
    # Only an unfiltered wait can take over delivery of arbitrary replies.
    presence = None if matching_only else helper.NamedLock(helper.waiter_name(args.account, target))
    try:
        if send_turn is not None:
            send_turn.close()  # publish the waiter before a yielding watch starts reconnecting
        remaining = deadline - cli.time.monotonic()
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
    cli = _cli()
    import wechat_wait

    cli._check_personal_access()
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
    cli = _cli()
    finished, messages = cli.time.time(), result.get("new", [])
    first = next((m for m in messages if str(m.get("serverId")) == info.get("firstEventId")), None)
    if "firstEventReceivedAt" in info:
        info["firstEventDelaySeconds"] = info["firstEventReceivedAt"] - first["createTime"] if first else None
        info["firstEventReceivedAt"] = cli._paced_moment(info["firstEventReceivedAt"])
    return {**result, **info, "now": cli._paced_moment(finished), "since": cli._paced_moment(since),
            "waitedSeconds": round(finished - started, 3), "new": [cli._paced_brief(m, finished) for m in messages],
            "nextSince": cli._paced_moment(max((m["createTime"] for m in messages), default=since))}


def command_wait_new(args):
    cli = _cli()
    import wechat_helper as helper
    import wechat_wait
    watch = cli._watch_query(args)
    started, since = cli.time.time(), cli._parse_time(args.since, default=0)
    info, session, result = {"pushAvailable": False}, None, {}
    def read():
        if watch and since >= int(cli.time.time()):
            return []
        start = since + 1 if watch else since
        return [m for m in cli._paced_read(args, target, "--since", cli._paced_moment(start)) if m["createTime"] > since]
    try:
        if not all(0 < value < float("inf") for value in (args.settle_seconds, args.max_minutes)):
            raise cli.ProductError("wait_intervals_must_be_positive_and_finite")
        cli._check_personal_access()
        config_path = cli._resolve_config_path(args.config)
        config = cli._read_config(config_path)
        target = cli._helper_target(args, config, config_path)
        session = cli._paced_session(helper, args, config, event_targets=(target,))
        with redirect_stdout(cli.sys.stderr):
            try:
                login = "logged_in"
                if args.wait_login:
                    login = wechat_wait.wait_login(
                        ready=session.login_ready, max_minutes=args.max_minutes,
                        stopped=lambda: bool(args.stop_file and args.stop_file.exists()))
                if login == "logged_in":
                    deadline = cli.time.monotonic() + args.max_minutes * 60
                    try:
                        cli._connect_after_send_turn(helper, session, args, deadline, watch_target=target if watch else None)
                    except cli.ProductError as exc:
                        if exc.details.get("status") not in ("timed_out", "stopped"):
                            raise
                        result = {"status": exc.details["status"], "since": since, "new": []}
                    else:
                        info.update(pushAvailable=True, connectedSeconds=round(cli.time.time() - started, 3))
                        result = cli._wait_on_session(args, session, target, since, read, info, deadline=deadline)
                elif login == "timed_out":
                    result = {"status": "login_required", "since": since, "new": [],
                              "error": "helper_account_logged_out", "requiredAction": helper.OWNER_RELOGIN}
                else:
                    result = {"status": login, "since": since, "new": []}
            finally:
                info["cleanup"] = session.close()
        result = cli._finish_wait(result, read, matching_only=bool(watch))
        if watch and result["status"] != "locked":
            info.update(account=args.account, target=target,
                        watch={"query": watch, "gaps": getattr(args, "_watch_gaps", {})})
    except (Exception, KeyboardInterrupt) as exc:
        details = getattr(exc, "details", {})
        failed = "login_required" if details.get("requiredAction") == helper.OWNER_RELOGIN else (
            "read_failed" if info["pushAvailable"] else "connection_lost")
        result = {"status": "stopped" if isinstance(exc, KeyboardInterrupt) else failed, "error": str(exc), **details}
    result = cli._wait_report(result, since, info, started)
    cli.sys.stdout.buffer.write(cli._canonical_bytes(result))
    return 0 if result["status"] in cli.WAIT_OK_STATUSES else 2
