"""An account's private references to selected stickers. Never send or store media."""

from contextlib import closing
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import unicodedata

EXTENSIONS = {"GIF": ".gif", "PNG": ".png", "JPEG": ".jpg", "WEBP": ".webp"}
FILE_SUFFIXES = {*EXTENSIONS.values(), ".jpeg"}
# Reserved by wechat_cli._media_view for its two derived views.
PREVIEW_SUFFIXES = (".frames.png", ".still.png")


class StickerError(Exception):
    def __init__(self, message, **details):
        super().__init__(message)
        self.details = details


def register(commands, handler, accounts):
    root = commands.add_parser("sticker", help="index and open selected personal stickers locally")
    actions = root.add_subparsers(dest="sticker_action", required=True)
    for name in ("favorites", "add", "find", "tag", "open", "remove"):
        cmd = actions.add_parser(name)
        cmd.set_defaults(handler=handler)
        cmd.add_argument("--config")
        cmd.add_argument("--account", choices=accounts, required=True)
        if name == "add":
            source = cmd.add_mutually_exclusive_group(required=True)
            source.add_argument("--path", help="one file or the pictures directly in one directory")
            source.add_argument("--locator", action="append", help="repeat for more messages in this account")
            source.add_argument("--from-favorites", action="store_true")
            cmd.add_argument("--md5", help="one favorite instead of a page")
        if name in {"add", "open"}:
            cmd.add_argument("--local-only", action="store_true", help="never fetch from the native CDN")
        if name == "find":
            cmd.add_argument("--query", default="", help="search tags, notes and file names")
            cmd.add_argument("--locator", help="match this exact message reference")
            cmd.add_argument("--untagged", action="store_true")
        if name in {"favorites", "add", "find"}:
            cmd.add_argument("--limit", type=int)
            cmd.add_argument("--offset", type=int)
        if name in {"tag", "open", "remove"}:
            cmd.add_argument("--id", required=True)
        if name in {"add", "tag"}:
            cmd.add_argument("--note")
            cmd.add_argument("--tag", action="append", default=[],
                             help="repeat to add tags" if name == "add" else "replace all tags")
        if name == "tag":
            cmd.add_argument("--add-tag", action="append", default=[])
            cmd.add_argument("--remove-tag", action="append", default=[])
        if name == "open":
            cmd.add_argument("--output", required=True, type=Path, help="new temporary file outside the source folder")


def _normalize(value):
    return unicodedata.normalize("NFKC", value).casefold()


def _tags(values):
    tags = {}
    for value in values:
        if value.strip():
            tags.setdefault(_normalize(value.strip()), value.strip())
    return list(tags.values())


def _inspect(data):
    from PIL import Image

    try:
        with Image.open(io.BytesIO(data), formats=list(EXTENSIONS)) as image:
            count = getattr(image, "n_frames", 1)
            for frame in range(count):
                image.seek(frame)
                image.load()
            return image.format, count
    except Exception as exc:
        raise StickerError("sticker_invalid_or_unsupported_image") from exc


def _index(db, args, source, data, quality, caption=None):
    digest = hashlib.sha256(data).hexdigest()
    row = db.execute("SELECT tags FROM items WHERE id=?", (digest,)).fetchone()
    if not row:
        fmt, count = _inspect(data)
        db.execute("INSERT INTO items(id,format,frames,tags) VALUES(?,?,?,?)", (digest, fmt, count, "[]"))
    if args.tag:
        tags = _tags((json.loads(row[0]) if row else []) + args.tag)
        db.execute("UPDATE items SET tags=? WHERE id=?", (json.dumps(tags, ensure_ascii=False), digest))
    kind = "favorite" if args.from_favorites else "locator" if args.locator else "path"
    note = " ".join(filter(None, (caption, args.note))) if caption else args.note
    db.execute("""
        INSERT INTO sources VALUES(?,?,?,?,?)
        ON CONFLICT(kind, value) DO UPDATE SET id=excluded.id, quality=excluded.quality,
          note=CASE WHEN sources.id=excluded.id AND ? IS NULL
                    THEN coalesce(sources.note,excluded.note) ELSE excluded.note END
    """, (kind, source, digest, note, quality, args.note))
    return digest


def _gap(exc):
    if isinstance(exc, StickerError) or str(exc) in {
        "local_wxgf_conversion_unavailable", "favorite_full_media_unavailable",
        "favorite_not_found_or_ambiguous", "helper_emoticon_cache_key_unavailable",
        "sticker_requires_emoji_locator", "sticker_full_media_unavailable",
    }:
        return str(exc)
    return type(exc).__name__


def _add(db, args, read_emoji, favorites):
    ids, gaps = [], []
    skipped = 0
    if args.locator or args.from_favorites:
        if args.from_favorites:
            page = favorites(args.limit, args.offset, args.md5)
            if args.md5 and page["total"] != 1:
                raise StickerError("favorite_not_found_or_ambiguous")
            entries = [("favorite", item["md5"], item["caption"]) for item in page["items"]]
        else:
            entries = [("locator", value, None) for value in args.locator]
        for kind, value, caption in entries:
            try:
                data, quality, _ = read_emoji(kind, value)
                ids.append(_index(db, args, value, data, quality, caption))
            except (OSError, RuntimeError, ValueError, StickerError) as exc:
                if len(entries) == 1:
                    if isinstance(exc, ValueError) and str(exc) == "local_wxgf_conversion_unavailable":
                        raise StickerError(str(exc)) from exc
                    raise
                gaps.append({kind: value, "error": _gap(exc)})
        if gaps and not ids:
            raise StickerError("sticker_no_readable_files", gapCount=len(gaps), gaps=gaps[:20])
    else:
        path = Path(args.path).resolve(strict=True)
        if not path.is_dir():
            if path.name.casefold().endswith(PREVIEW_SUFFIXES):
                raise StickerError("sticker_preview_not_original")
            ids.append(_index(db, args, str(path), path.read_bytes(), "original"))
        else:
            for file in sorted(path.iterdir()):
                if file.suffix.lower() not in FILE_SUFFIXES or file.is_symlink() or not file.is_file():
                    continue
                if file.name.casefold().endswith(PREVIEW_SUFFIXES):
                    skipped += 1
                    continue
                try:
                    ids.append(_index(db, args, str(file), file.read_bytes(), "original"))
                except (OSError, StickerError) as exc:
                    gaps.append({"path": str(file), "error": str(exc) if isinstance(exc, StickerError) else type(exc).__name__})
            if not ids:
                raise StickerError("sticker_no_readable_files", skippedPreviews=skipped, gapCount=len(gaps), gaps=gaps[:20])
    db.execute("DELETE FROM items WHERE id NOT IN (SELECT id FROM sources)")
    unique = list(dict.fromkeys(ids))
    return {"status": "partial" if gaps else "success", "indexedSources": len(ids), "skippedPreviews": skipped,
            **({"nextOffset": page["nextOffset"], "total": page["total"]} if args.from_favorites else {}),
            "distinctItems": len(unique), "ids": unique[:20], "gapCount": len(gaps), "gaps": gaps[:20]}


def _sources(db, digest):
    return [{kind: value, "note": note, "quality": quality} for kind, value, note, quality in db.execute(
        "SELECT kind,value,note,quality FROM sources WHERE id=? ORDER BY kind DESC, rowid", (digest,))]


def _find(db, args):
    terms = _normalize(args.query).split()
    hits, total = [], 0
    for digest, fmt, frames, raw_tags, *annotation in db.execute("SELECT * FROM items ORDER BY rowid DESC"):
        tags = json.loads(raw_tags)
        if args.untagged and tags:
            continue
        sources = _sources(db, digest)
        if args.locator is not None and not any(s.get("locator") == args.locator for s in sources):
            continue
        names = [Path(s["path"]).name for s in sources if "path" in s]
        notes = [s["note"] for s in sources if s["note"]] + list(filter(None, annotation))
        text = _normalize(" ".join(tags + notes + names))
        if not all(term in text for term in terms):
            continue
        if args.offset <= total < args.offset + args.limit:
            hits.append({"id": digest, "format": fmt, "frameCount": frames, "tags": tags,
                         "sourceKinds": sorted({k for s in sources for k in ("path", "locator", "favorite") if k in s}),
                         "fileNames": names, "notes": list(dict.fromkeys(notes)), "sourceCount": len(sources)})
        total += 1
    end = args.offset + len(hits)
    return {"items": hits, "total": total, "nextOffset": end if end < total else None}


def _open(db, args, fmt, frames, read_emoji, media_view):
    output = args.output.with_suffix(EXTENSIONS[fmt])
    if args.output.exists() or output.exists():
        raise StickerError("media_output_already_exists")
    sources = _sources(db, args.id)
    gaps = []
    for source in sources:
        try:
            if "path" in source:
                data, quality, origin = Path(source["path"]).read_bytes(), "original", "local"
            else:
                kind = "favorite" if "favorite" in source else "locator"
                data, quality, origin = read_emoji(kind, source[kind], source["quality"])
        except (OSError, RuntimeError, ValueError) as exc:
            gaps.append(_gap(exc))
            continue
        if hashlib.sha256(data).hexdigest() != args.id:
            gaps.append("sticker_source_changed")
            continue
        break
    else:
        raise StickerError("sticker_sources_unavailable", gaps=gaps, sources=sources)

    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("xb") as stream:
        stream.write(data)
    path = str(output.resolve())
    action = "send-image" if frames == 1 else None
    unavailable = None
    if fmt == "GIF":
        from PIL import Image
        with Image.open(io.BytesIO(data)) as gif:
            if len(data) > 1048576:
                unavailable = "gif_exceeds_1_mib"
            elif max(gif.size) > 1024:
                unavailable = "gif_exceeds_1024_px"
            else:
                action = "send-emoticon"
    return {"id": args.id, "output": path, "format": fmt, "frameCount": frames, "quality": quality,
            "materializationSource": origin,
            "source": source, "sources": sources, "gaps": gaps, **media_view(output, data),
            **({"sendUnavailable": unavailable} if unavailable else {}),
            "send": {"action": action, "account": args.account, "path": path} if action else None}


def run(args, index, read_emoji, media_view, favorites):
    action = args.sticker_action
    if action == "add":
        if not args.from_favorites and not (args.locator or (args.path or "").strip()):
            raise StickerError("sticker_source_required")
        paged = args.limit is not None or args.offset is not None
        if (not args.from_favorites and (args.md5 is not None or paged)) or (args.md5 is not None and paged):
            raise StickerError("sticker_invalid_favorite_selection")
        if args.md5 is not None:
            from wechat_media import _normalize_md5
            if not _normalize_md5(args.md5):
                raise StickerError("favorite_md5_invalid")
    if action in {"add", "find", "favorites"}:
        args.limit = 20 if args.limit is None else args.limit
        args.offset = args.offset or 0
        if not 1 <= args.limit <= 80 or args.offset < 0:
            raise StickerError("sticker_invalid_page")
    if action == "favorites":
        return favorites(args.limit, args.offset)
    if action != "add" and not index.exists():
        if action == "find":
            return {"items": [], "total": 0, "nextOffset": None}
        raise StickerError("sticker_not_found")
    with closing(sqlite3.connect(index)) as db, db:
        if action == "add":
            db.execute("CREATE TABLE IF NOT EXISTS items(id TEXT PRIMARY KEY,format TEXT,frames INTEGER,tags TEXT)")
            db.execute("""CREATE TABLE IF NOT EXISTS sources(
                kind TEXT,value TEXT,id TEXT,note TEXT,quality TEXT,PRIMARY KEY(kind,value))""")
            db.execute("CREATE INDEX IF NOT EXISTS by_item ON sources(id)")
            return _add(db, args, read_emoji, favorites)
        if action == "find":
            return _find(db, args)
        row = db.execute("SELECT format,frames,tags FROM items WHERE id=?", (args.id,)).fetchone()
        if not row:
            raise StickerError("sticker_not_found")
        if action == "open":
            return _open(db, args, *row[:2], read_emoji, media_view)
        if action == "tag":
            if args.tag and (args.add_tag or args.remove_tag):
                raise StickerError("sticker_tag_mode_conflict")
            tags = _tags(args.tag)
            if args.note is not None:
                if not any(col[1] == "note" for col in db.execute("PRAGMA table_info(items)")):
                    db.execute("ALTER TABLE items ADD COLUMN note TEXT")
                db.execute("UPDATE items SET note=? WHERE id=?", (args.note, args.id))
            if not args.tag and (args.note is not None or args.add_tag or args.remove_tag):
                removed = {_normalize(tag) for tag in _tags(args.remove_tag)}
                tags = [tag for tag in _tags(json.loads(row[2]) + args.add_tag) if _normalize(tag) not in removed]
            db.execute("UPDATE items SET tags=? WHERE id=?", (json.dumps(tags, ensure_ascii=False), args.id))
            return {"id": args.id, "tags": tags, **({"note": args.note} if args.note is not None else {})}
        db.execute("DELETE FROM sources WHERE id=?", (args.id,))
        db.execute("DELETE FROM items WHERE id=?", (args.id,))
        return {"removed": args.id}
