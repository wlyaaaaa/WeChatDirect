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


def message_text(message, group):
    text = str(message.get("content") or "")
    if group and message.get("type", "text") == "text" and "\n" in text:
        header, _, body = text.partition("\n")
        header = header.removesuffix("\r")
        sender = message.get("senderUsername")
        # A group row can lack both a Name2Id entry and a proven direction.
        # Keep ordinary headings and the untouched receipt, ignoring only a native envelope.
        if sender and header == sender + ":":
            return body
        if not sender and message.get("senderRole") in ("other", "unknown") and re.fullmatch(r"wxid_[A-Za-z0-9_-]+:", header):
            return body
    return text


def match_page(reader, chat, scanned, contacts, query, normalize):
    group = chat.casefold().endswith("@chatroom")
    aliases = set()
    if group and query["me"]:
        for native, member in contacts.items():
            if member.get("sessionType") == "group_member" and reader._is_self_username(native):
                aliases.add(normalize(native))
                if not member.get("labelGap"):
                    aliases.update(normalize(member.get(key)) for key in ("nickname", "alias", "remark", "displayName")
                                   if member.get(key))
    mentions = [re.compile(r"(?<![a-z0-9._%+-])@" + re.escape(alias)
                           + (r"(?![a-z0-9_])" if re.search(r"[a-z0-9_]$", alias) else ""))
                for alias in aliases if alias]
    by_server = {str(m["serverId"]): m for m in scanned if m.get("serverId") not in (None, 0, "0")}
    hits, gaps = [], {"unknownSender": 0, "unknownQuote": 0, "unverifiedAtText": 0}
    for message in scanned:
        role = message.get("senderRole")
        if role != "other":
            gaps["unknownSender"] += role not in ("self", "system")
            continue
        text = normalize(message_text(message, group))
        names = [name for name in query["names"] if name in text]
        topics = [words for words in query["topics"] if all(word in text for word in words.split())]
        if not (names or topics or query["me"]):
            continue
        facts = evidence(reader, chat, message, by_server)
        if facts["quoteRole"] == "unknown":
            gaps["unknownQuote"] += 1
        reasons = []
        if query["me"]:
            if facts["atSelf"] is True:
                reasons.append("native_at_self")
            elif group and facts["atSelf"] is None and "@" in text:
                gaps["unverifiedAtText"] += 1
                if any(pattern.search(text) for pattern in mentions):
                    reasons.append("at_text_clue")
            if facts["quoteRole"] == "self":
                reasons.append("quoted_self")
        if names:
            reasons.append("name_text")
        if topics:
            reasons.append("topic_clue")
        if reasons:
            hits.append((message, {**facts, "reasons": reasons, "names": names, "topics": topics}))
    return hits, gaps
