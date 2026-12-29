"""Offline export verification, archive transactions, recovery and scratch status."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
from contextlib import redirect_stdout
from functools import wraps
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import Any, Mapping


def _cli():
    import wechat_cli

    return wechat_cli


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
    cli = _cli()
    candidate = cli._contained_export_path(root, value.get(path_key))
    if candidate is None:
        errors.add("export_media_path_invalid")
        return False, None
    if not candidate.is_file():
        errors.add("export_media_unavailable")
        return False, None
    declared = value.get("sha256")
    if not cli._is_sha256(declared):
        errors.add("export_media_sha256_invalid")
        return False, None
    declared_size = cli._nonnegative_int(value.get("bytes"))
    if declared_size is None:
        errors.add("export_media_bytes_invalid")
        return False, None
    actual = cli._file_sha256_and_size(candidate)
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
    cli = _cli()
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
                        media_valid, media_sha256 = cli._verify_exported_media(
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
                    derived_valid, _ = cli._verify_exported_media(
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
                        cli._is_sha256(declared_source)
                        and cli._is_sha256(relation)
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
    cli = _cli()
    path = cli._contained_export_path(root, relative_path)
    if path is None:
        errors.add(path_error)
        return
    actual = cli._file_sha256_and_size(path)
    if actual is None:
        errors.add(unavailable_error)
        return
    if not cli._is_sha256(declared_hash) or actual[0] != declared_hash:
        errors.add(hash_error)
    if cli._nonnegative_int(declared_size) is None or actual[1] != declared_size:
        errors.add(size_error)


def _verify_portable_package(root: Path, manifest: dict | None) -> dict[str, Any]:
    cli = _cli()
    errors: set[str] = set()
    counters = {"recordCount": 0, "mediaFilesChecked": 0}
    kind = manifest.get("format") if manifest else "wechat-direct-reading-package.v1"
    context_name = (
        "messages.json"
        if kind == "wechat-direct-preservation.v1"
        else "conversation.json"
    )
    context = cli._verification_object(
        cli._contained_export_path(root, context_name), errors, "export_context"
    )
    declared: dict[str, dict] = {}
    if manifest is not None:
        body = dict(manifest)
        digest = body.pop("manifestSha256", None)
        if digest != cli._sha256(cli._canonical_bytes(body)):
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
            cli._verify_declared_file(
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
        if not cli._is_sha256(digest) or digest != cli._sha256(cli._canonical_bytes(body)):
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
                    cli._verify_exported_media(
                        root, media, errors=errors, path_key="exportedPath"
                    )
                    counters["mediaFilesChecked"] += 1
                    if manifest and media["exportedPath"] not in declared:
                        errors.add("export_media_undeclared")
                    wav = media.get("derivedVoiceWav")
                    if wav:
                        cli._verify_exported_media(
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

    cli = _cli()
    root = cli._canonical_export_root(output)
    if root is not None:
        candidate_path = cli._contained_export_path(root, "manifest.json")
        try:
            candidate = (
                cli._read_json(candidate_path) if candidate_path is not None else None
            )
        except cli.ProductError:
            candidate = None
        if candidate and candidate.get("format") in {
            "wechat-direct-reading-package.v1",
            "wechat-direct-preservation.v1",
        }:
            return cli._verify_portable_package(root, candidate)
        if (
            candidate_path is not None
            and candidate is None
            and not (root / "manifest.json").exists()
            and (root / "conversation.json").is_file()
        ):
            return cli._verify_portable_package(root, None)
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
        manifest = cli._verification_object(
            cli._contained_export_path(root, "manifest.json"),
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
                    not cli._is_sha256(manifest_hash)
                    or cli._sha256(cli._canonical_bytes(manifest_copy)) != manifest_hash
                ):
                    errors.add("export_manifest_sha256_mismatch")
                state = cli._verification_object(
                    cli._contained_export_path(root, "state.json"),
                    errors,
                    "export_state",
                )
                if state is not None:
                    if state.get("format") != specification["stateFormat"]:
                        errors.add("export_state_format_mismatch")
                    if any(
                        key not in state
                        or key not in manifest
                        or cli._canonical_bytes(state[key])
                        != cli._canonical_bytes(manifest[key])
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
                cli._verify_declared_file(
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
                cli._verify_declared_file(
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
                records_digest = cli._verify_export_records(
                    root,
                    cli._contained_export_path(root, specification["recordsPath"]),
                    errors,
                    counters,
                )
                if (
                    records_digest is None
                    or not cli._is_sha256(manifest.get(specification["recordsSha256"]))
                    or records_digest != manifest.get(specification["recordsSha256"])
                ):
                    errors.add("export_records_sha256_mismatch")
                declared_count = cli._nonnegative_int(manifest.get(specification["count"]))
                if declared_count is None or declared_count != counters["recordCount"]:
                    errors.add("export_record_count_mismatch")
                if state is not None:
                    state_count = cli._nonnegative_int(state.get(specification["count"]))
                    if state_count is None or state_count != counters["recordCount"]:
                        errors.add("export_state_count_mismatch")
    result.update(counters)
    result["errors"] = sorted(errors)
    result["status"] = "success" if not errors else "failed"
    return result


def command_verify_export(args: argparse.Namespace) -> int:
    cli = _cli()
    result = cli._verify_export_result(args.output)
    cli.sys.stdout.buffer.write(cli._canonical_bytes(result))
    return 0 if result["status"] == "success" else 2


def _verified_archive(output: Path) -> None:
    cli = _cli()
    result = cli._verify_export_result(output)
    if result["status"] != "success":
        raise cli.ProductError("archive_verification_failed:" + ",".join(result["errors"]))


def _transactional_archive(function):
    @wraps(function)
    def invoke(args):
        cli = _cli()
        existing_archive_reused = False
        if not args.output and function.__name__ == "command_sync_contact":
            output, existing_archive_reused = cli._resolve_contact_export_path(args)
        else:
            output = (
                Path(args.output)
                if args.output
                else cli._default_moments_export_path(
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
            except cli._ArchiveNeedsTransaction:
                return None
            if code not in (0, None):
                raise cli.ProductError("archive_operation_failed")
            try:
                receipt = json.loads(probe_stream.buffer.getvalue())
            except (ValueError, UnicodeError) as exc:
                raise cli.ProductError("archive_result_invalid") from exc
            if receipt.get("noChange") is not True:
                raise cli.ProductError("archive_result_invalid")
            return receipt

        try:
            with cli.archive_transaction(
                output, cli._verified_archive, probe=probe if can_probe else None
            ) as stage:
                if isinstance(stage, dict):
                    receipt = stage
                    receipt["output"] = str(output)
                    receipt["publication"] = "verified_existing_directory"
                    if existing_archive_reused:
                        receipt["existingArchiveReused"] = True
                    cli._write_json_atomic(output / "last-run.json", receipt)
                else:
                    copied.output = str(stage)
                    with redirect_stdout(stream):
                        code = function(copied)
                    if code not in (0, None):
                        raise cli.ProductError("archive_operation_failed")
                    try:
                        receipt = json.loads(stream.buffer.getvalue())
                    except (ValueError, UnicodeError) as exc:
                        raise cli.ProductError("archive_result_invalid") from exc
                    receipt["output"] = str(output)
                    receipt["publication"] = "verified_staged_directory"
                    if existing_archive_reused:
                        receipt["existingArchiveReused"] = True
                    cli._write_json_atomic(stage / "last-run.json", receipt)
            from wechat_live import refresh
            live = refresh(cli._default_export_root())
            if live["status"] != "not_enabled":
                receipt["liveSnapshot"] = live
            cli.sys.stdout.buffer.write(cli._canonical_bytes(receipt))
            return 0
        except cli.StorageError as exc:
            raise cli.ProductError(str(exc)) from exc

    return invoke


def command_recover_export(args: argparse.Namespace) -> int:
    cli = _cli()
    try:
        result = cli.recover_archive(Path(args.output), args.action, cli._verified_archive)
    except cli.StorageError as exc:
        raise cli.ProductError(str(exc)) from exc
    cli.sys.stdout.buffer.write(cli._canonical_bytes(result))
    return 0


def command_scratch(args: argparse.Namespace) -> int:
    cli = _cli()
    try:
        result = cli.scratch_status(Path(args.root), session=args.session, clean=args.clean)
    except cli.StorageError as exc:
        raise cli.ProductError(str(exc)) from exc
    cli.sys.stdout.buffer.write(cli._canonical_bytes(result))
    return 0
