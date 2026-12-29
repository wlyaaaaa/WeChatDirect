"""Match one chat's inbound messages using the selected account's reader."""
import re
import xml.etree.ElementTree as ET

from wechat_source import WeChatDirectError


def native_mentions(source):
    """Only the outer native msgsource field can attest an @ target."""
    if not source or "atuserlist" not in source:
        return None
    try:
        root = ET.fromstring(source)
    except (ET.ParseError, ValueError):
        return None
    nodes = root.findall("atuserlist")
    if root.tag != "msgsource" or len(nodes) != 1 or len(nodes[0]):
        return None
    users = [part.strip() for part in (nodes[0].text or "").split(",") if part.strip()]
    return users or None


def evidence(reader, chat, message, by_server):
    users = message.get("atUsers") if chat.casefold().endswith("@chatroom") else None
    identities = [reader._is_self_username(user) for user in users or ()]
    at_self = True if True in identities else False if identities and None not in identities else None
    quote_role = "unknown" if message.get("quoteGap") else None
    server = (message.get("quote") or {}).get("platformMessageId")
    if server and not quote_role:
        server = str(server)
        if server not in by_server:
            try:
                by_server[server] = reader.fetch_message_by_server_id(chat, server, exact_media_lookup=True)
            except WeChatDirectError:
                by_server[server] = None
        target = by_server[server] or {}
        quote_role = target.get("senderRole") or "unknown"
    return {"atSelf": at_self, "atUsers": users or [], "quoteRole": quote_role}


def match_page(reader, chat, scanned, contacts, query, normalize):
    group = chat.casefold().endswith("@chatroom")
    aliases = set()
    if group and query["me"]:
        for native, member in contacts.items():
            if member.get("sessionType") == "group_member" and reader._is_self_username(native):
                aliases.update(normalize(word) for word in (native, member.get("nickname"), member.get("alias")) if word)
    by_server = {str(m["serverId"]): m for m in scanned if m.get("serverId") not in (None, 0, "0")}
    hits, gaps = [], {"unknownSender": 0, "unknownQuote": 0, "unverifiedAtText": 0}
    for message in scanned:
        role = message.get("senderRole")
        if role != "other":
            gaps["unknownSender"] += role not in ("self", "system")
            continue
        text = str(message.get("content") or "")
        if group and message.get("senderUsername"):
            text = text.removeprefix(message["senderUsername"] + ":\n")
        text = normalize(text)
        names = [name for name in query["names"] if name in text]
        topics = [words for words in query["topics"] if all(word in text for word in words.split())]
        if not (names or topics or query["me"]):
            continue
        facts = evidence(reader, chat, message, by_server)
        reasons = []
        if query["me"]:
            if facts["atSelf"] is True:
                reasons.append("native_at_self")
            elif group and facts["atSelf"] is None and "@" in text:
                gaps["unverifiedAtText"] += 1
                if any(re.search(r"(?<!\w)@" + re.escape(alias) + r"(?!\w)", text) for alias in aliases):
                    reasons.append("at_text_clue")
            if facts["quoteRole"] == "self":
                reasons.append("quoted_self")
            elif facts["quoteRole"] == "unknown":
                gaps["unknownQuote"] += 1
        if names:
            reasons.append("name_text")
        if topics:
            reasons.append("topic_clue")
        if reasons:
            hits.append((message, {**facts, "reasons": reasons, "names": names, "topics": topics}))
    return hits, gaps
