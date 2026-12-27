#!/usr/bin/env python3
import datetime as dt
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import sys
import tempfile
from pathlib import Path


IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
MIME_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
}
MAX_MEDIA_BYTES = 64 * 1024 * 1024


def slug(text):
    return re.sub(r"[^a-zA-Z0-9_-]+", "_", text.strip()).strip("_")[:80] or "alert"


def short_caption(title, message, limit=900):
    lines = [line.strip("# ").strip() for line in message.splitlines() if line.strip()]
    selected = [title]
    for line in lines:
        if line == title:
            continue
        candidate = "\n".join(selected + [line])
        if len(candidate) > limit:
            break
        selected.append(line)
        if len(selected) >= 8:
            break
    caption = "\n".join(selected).strip()
    return caption[:limit].rstrip()


def dedupe_key_for(title, message, channel, media_sources):
    body = json.dumps(
        {
            "title": title,
            "message": message,
            "channel": channel,
            "media_sources": sorted(str(path or "") for path in media_sources if path),
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def parse_created_at(value):
    if not value:
        return None
    try:
        return dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def split_env(name):
    value = os.environ.get(name) or ""
    parts = value.replace(",", os.pathsep).split(os.pathsep)
    return [part.strip() for part in parts if part.strip()]


def _inside(path, root):
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _lexical(value):
    path = Path(str(value))
    if not path.is_absolute():
        path = Path.cwd() / path
    return Path(os.path.normpath(str(path)))


def _has_symlink(path, anchor):
    path = Path(path)
    anchor = Path(anchor)
    if not (path == anchor or anchor in path.parents):
        return True
    current = path
    while True:
        if os.path.islink(current):
            return True
        if current == anchor or current.parent == current:
            break
        current = current.parent
    return False


def _has_root_symlink(path):
    path = Path(path)
    current = Path("/")
    for index, part in enumerate(path.parts[1:], start=1):
        current = current / part
        if os.path.islink(current):
            if index == 1:
                continue
            return True
    return False


def _system_temp_link(path):
    path = Path(path)
    allowed = {Path("/tmp"), Path("/private/tmp")}
    if path not in allowed:
        return False
    return os.path.realpath(path) in {str(item) for item in allowed}


def _usable_directory(path):
    path = Path(path)
    if not path.is_dir():
        return False
    if not os.path.islink(path):
        return True
    return _system_temp_link(path)


def _broad_paths():
    paths = ["/", "/tmp", tempfile.gettempdir(), "/root/.picoclaw/workspace"]
    for raw in split_env("PICOCLAW_HOME"):
        paths.append(str(Path(raw) / "workspace"))
    paths.extend(split_env("NORA_STATE_DIR"))
    home = os.environ.get("HOME")
    if home:
        paths.append(home)
    return paths


def _broad_roots():
    roots = set()
    for raw in _broad_paths():
        if not raw:
            continue
        try:
            lexical = _lexical(raw)
        except Exception:
            continue
        roots.add(str(lexical))
        roots.add(str(lexical.resolve(strict=False)))
    return roots


def _sensitive_roots():
    roots = []

    def add(raw):
        if not raw:
            return
        try:
            lexical = _lexical(raw)
        except Exception:
            return
        for variant in (lexical, lexical.resolve(strict=False)):
            if variant not in roots:
                roots.append(variant)

    add("/root/.picoclaw/workspace")
    for raw in split_env("PICOCLAW_HOME"):
        add(Path(raw) / "workspace")
    for raw in split_env("NORA_STATE_DIR"):
        add(raw)
    for raw in split_env("NORA_SKILLS_DIR"):
        add(raw)
    add(Path(__file__).resolve().parents[1])
    return roots


def outbox_roots():
    """Return (root, anchor, allow_equal, state_root) for dedicated outbox roots."""
    roots = []
    broad = _broad_roots()
    sensitive = _sensitive_roots()

    def add(raw, anchor=None, allow_equal=True, state_root=False):
        if not raw or not str(raw).strip():
            return
        try:
            root = _lexical(raw)
            anchor_path = _lexical(anchor if anchor else raw)
        except Exception:
            return
        if root == Path("/") or anchor_path == Path("/"):
            return
        if not (root == anchor_path or anchor_path in root.parents):
            return
        if _has_root_symlink(root) or _has_symlink(root, anchor_path):
            return
        if not state_root:
            if str(root) in broad or str(root.resolve(strict=False)) in broad:
                return
            for blocked in sensitive:
                if root == blocked or blocked in root.parents:
                    return
        record = (str(root), str(anchor_path), allow_equal, state_root)
        if record not in roots:
            roots.append(record)

    for var in ("PICOCLAW_OUTBOX", "NORA_OUTBOX_DIR"):
        for raw in split_env(var):
            add(raw)
    add("/tmp/picoclaw_outbox")
    for raw in split_env("NORA_STATE_DIR"):
        add(raw, anchor=raw, allow_equal=True, state_root=True)
    return roots


def trusted_roots(extra=()):
    roots = []
    seen = set()

    def add(raw, anchor=None):
        if not raw or not str(raw).strip():
            return
        try:
            root = _lexical(raw)
            anchor_path = _lexical(anchor if anchor else raw)
        except Exception:
            return
        if root == Path("/") or anchor_path == Path("/"):
            return
        if not (root == anchor_path or anchor_path in root.parents):
            return
        if _has_root_symlink(root) or _has_symlink(root, anchor_path):
            return
        if str(root) not in seen:
            seen.add(str(root))
            roots.append(str(root))

    for var in (
        "NORA_TRUSTED_ROOTS",
        "NORA_MEDIA_DIR",
        "NORA_MEDIA_DIRS",
        "NORA_CAPTURE_DIR",
        "NORA_STATE_DIR",
        "PICOCLAW_OUTBOX",
        "NORA_OUTBOX_DIR",
    ):
        for raw in split_env(var):
            add(raw)
    add("/tmp/picoclaw_outbox")
    add("/tmp/nora")
    for item in extra:
        if item:
            add(str(item))
    return roots


def resolve_outbox(raw):
    if not isinstance(raw, str) or not raw.strip() or "\x00" in raw or "\n" in raw or "\r" in raw:
        raise ValueError("outbox_dir is required")
    candidate_raw = Path(raw)
    if not candidate_raw.is_absolute():
        candidate_raw = Path.cwd() / candidate_raw
    if ".." in candidate_raw.parts:
        raise ValueError("outbox_dir must not contain '..'")
    candidate = Path(os.path.normpath(str(candidate_raw)))
    if candidate == Path("/"):
        raise ValueError("outbox_dir must not be a shared root directory")
    if os.path.islink(candidate) or _has_root_symlink(candidate):
        raise ValueError("outbox_dir must not contain symlinks")
    broad = _broad_roots()
    if str(candidate) in broad or str(candidate.resolve(strict=False)) in broad:
        raise ValueError("outbox_dir must not be a shared root directory")
    matched = None
    for record in outbox_roots():
        root_s, anchor_s, allow_equal, state_root = record
        root = Path(root_s)
        if not _inside(candidate, root):
            continue
        if candidate == root and not allow_equal:
            continue
        if state_root:
            if candidate == root:
                continue
            relative = candidate.relative_to(root)
            if not relative.parts or relative.parts[0] not in {"delivery", "outbox"}:
                continue
        matched = record
        break
    if matched is None:
        raise ValueError("outbox_dir is outside the dedicated outbox roots")
    root_s, anchor_s, allow_equal, state_root = matched
    root = Path(root_s)
    anchor = Path(anchor_s)
    if _has_symlink(candidate, anchor) or _has_symlink(root, anchor):
        raise ValueError("outbox_dir must not contain symlinks")
    return candidate, matched


def resolve_trusted(raw, roots, label):
    if not isinstance(raw, str) or not raw.strip() or "\x00" in raw or "\n" in raw or "\r" in raw:
        raise ValueError(f"{label} is required")
    candidate_raw = Path(raw)
    if not candidate_raw.is_absolute():
        candidate_raw = Path.cwd() / candidate_raw
    if ".." in candidate_raw.parts:
        raise ValueError(f"{label} must not contain '..'")
    candidate = Path(os.path.normpath(str(candidate_raw)))
    if candidate == Path("/"):
        raise ValueError(f"{label} is outside the trusted directories")
    if os.path.islink(candidate) or _has_root_symlink(candidate):
        raise ValueError(f"{label} must not contain symlinks")
    matched = None
    for root in roots:
        root_path = Path(str(root))
        if candidate == root_path or root_path in candidate.parents:
            matched = root_path
            if _has_symlink(candidate, root_path):
                raise ValueError(f"{label} must not contain symlinks")
            break
    if matched is None:
        raise ValueError(f"{label} is outside the trusted directories")
    return candidate


def prepare_outbox(raw):
    outbox, matched = resolve_outbox(raw)
    root_s, anchor_s, allow_equal, state_root = matched
    anchor = Path(anchor_s)
    if _has_symlink(outbox, anchor):
        raise ValueError("outbox_dir must not contain symlinks")
    start = anchor
    missing = []
    while not os.path.lexists(start) and start.parent != start:
        missing.append(start)
        start = start.parent
    if not _usable_directory(start):
        raise ValueError("outbox_dir parent must be a real directory")
    directories = list(reversed(missing))
    if anchor not in directories:
        directories.append(anchor)
    if outbox != anchor:
        current = anchor
        for part in outbox.relative_to(anchor).parts:
            current = current / part
            directories.append(current)
    for directory in directories:
        if os.path.lexists(directory):
            info = os.lstat(directory)
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                raise ValueError("outbox_dir must be a real directory")
            continue
        if not _usable_directory(directory.parent):
            raise ValueError("outbox_dir parent must be a real directory")
        try:
            os.mkdir(directory, 0o700)
            os.chmod(directory, 0o700)
        except FileExistsError:
            pass
        info = os.lstat(directory)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise ValueError("outbox_dir must be a real directory")
    final_info = os.lstat(outbox)
    if stat.S_ISLNK(final_info.st_mode) or not stat.S_ISDIR(final_info.st_mode):
        raise ValueError("outbox_dir must be a real directory")
    if final_info.st_uid != os.geteuid():
        raise ValueError("outbox_dir must be owned by the current user")
    if final_info.st_mode & 0o022:
        raise ValueError("outbox_dir must not be group/world writable")
    roots = trusted_roots(extra=(str(outbox),))
    return outbox, roots


def resolve_media_source(raw, outbox, roots):
    if not raw:
        return None
    source = resolve_trusted(raw, roots, "media path")
    if not os.path.lexists(source):
        raise ValueError(f"media file does not exist: {raw}")
    info = os.lstat(source)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise ValueError(f"media path must be a regular file: {raw}")
    if info.st_size <= 0:
        raise ValueError(f"media file is empty: {raw}")
    if info.st_size > MAX_MEDIA_BYTES:
        raise ValueError(f"media file is too large: {raw}")
    ext = Path(source).suffix.lower()
    if ext not in IMAGE_EXTENSIONS:
        raise ValueError(f"unsupported media extension: {ext or '(none)'}")
    return source


def find_recent_duplicate(outbox, dedupe_key, window_minutes):
    if not dedupe_key or window_minutes <= 0 or not os.path.isdir(outbox):
        return None
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=window_minutes)
    for name in sorted(os.listdir(outbox), reverse=True):
        if not name.endswith(".json"):
            continue
        path = os.path.join(outbox, name)
        try:
            info = os.lstat(path)
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                continue
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(fd, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except Exception:
            continue
        if not isinstance(payload, dict):
            continue
        if payload.get("dedupe_key") != dedupe_key:
            continue
        if payload.get("status") not in {"pending", "sent"}:
            continue
        created_at = parse_created_at(payload.get("created_at"))
        if created_at and created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=dt.timezone.utc)
        if created_at and created_at < cutoff:
            continue
        return path, payload
    return None


def create_outbox_file(path, data):
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except Exception:
        try:
            os.unlink(path)
        except OSError:
            pass
        raise
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def copy_media_file(source, destination):
    source_fd = os.open(source, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        source_info = os.fstat(source_fd)
        if not stat.S_ISREG(source_info.st_mode):
            raise ValueError(f"media path must be a regular file: {source}")
        dest_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        dest_fd = os.open(destination, dest_flags, 0o600)
        try:
            with os.fdopen(dest_fd, "wb") as dest_handle, os.fdopen(source_fd, "rb") as src_handle:
                source_fd = None
                shutil.copyfileobj(src_handle, dest_handle, 1024 * 1024)
                dest_handle.flush()
                os.fsync(dest_handle.fileno())
        except Exception:
            try:
                os.unlink(destination)
            except OSError:
                pass
            raise
        try:
            os.chmod(destination, 0o600)
        except OSError:
            pass
    finally:
        if source_fd is not None:
            os.close(source_fd)


def main():
    try:
        text = sys.stdin.read()
        params = json.loads(text) if text.strip() else {}
        if not isinstance(params, dict):
            raise ValueError("parameters must be a JSON object")

        outbox_raw = params.get("outbox_dir") or os.environ.get("PICOCLAW_OUTBOX") or "/tmp/picoclaw_outbox"
        roots = trusted_roots()
        title = str(params.get("title") or "Vineyard alert")
        message = str(params.get("message") or "")
        caption = str(params.get("caption") or short_caption(title, message))
        text_after_photo = str(params.get("text_after_photo") or "")
        input_media = params.get("media") or params.get("attachments") or []
        if not isinstance(input_media, list):
            raise ValueError("media must be a list")
        for item in input_media:
            if not isinstance(item, dict):
                raise ValueError("media entries must be JSON objects")
        plot_path = str(params.get("plot_path") or "")
        image_path = str(params.get("image_path") or plot_path)
        channel = str(params.get("channel") or "picoclaw_telegram")
        meta_keys = (
            "delivery_group",
            "dispatch_role",
            # "person": only the own chat of the person this device works for.
            "audience",
            # ["08:00", "21:00"]: the local hours in which it may be sent.
            "send_window",
            "field",
            "field_scope",
            "disease",
            "has_alert",
            "alert_diseases",
            "alert_fields",
            "ok_fields",
            "notify_mode",
            "language",
        )
        meta = params.get("meta") if isinstance(params.get("meta"), dict) else {}
        meta = dict(meta)
        audience_values = []
        for candidate in (params.get("audience"), meta.get("audience")):
            if candidate is None:
                continue
            if not isinstance(candidate, str):
                raise ValueError("audience must be 'person' or 'broadcast'")
            norm = candidate.strip().lower()
            if not norm:
                continue
            if norm not in {"person", "broadcast"}:
                raise ValueError(f"unsupported audience: {norm!r}")
            audience_values.append(norm)
        if len(set(audience_values)) > 1:
            raise ValueError("conflicting audience markers")
        if audience_values:
            meta["audience"] = audience_values[0]
        for key in meta_keys:
            if key == "audience":
                continue
            if key in params:
                meta[key] = params.get(key)

        validated_image = resolve_media_source(image_path, None, roots) if image_path else None
        if plot_path:
            resolve_media_source(plot_path, None, roots)

        validated_media = []
        for item in input_media:
            source_raw = item.get("path") or item.get("source_path")
            source = resolve_media_source(source_raw, None, roots)
            if source:
                validated_media.append((source, item))

        outbox, _ = prepare_outbox(outbox_raw)
        display_outbox = Path(outbox_raw)
        if not display_outbox.is_absolute():
            display_outbox = Path.cwd() / display_outbox
        display_outbox = Path(os.path.normpath(str(display_outbox)))
        media_sources = [str(source) for source, _ in validated_media]
        if validated_image:
            media_sources.append(str(validated_image))
        dedupe_key = dedupe_key_for(title, message, channel, media_sources)
        raw_dedupe = params.get("dedupe_minutes")
        if raw_dedupe is None or raw_dedupe == "":
            raw_dedupe = os.environ.get("PICOCLAW_NOTIFY_DEDUPE_MINUTES", "360")
        if raw_dedupe is None or raw_dedupe == "":
            raw_dedupe = "360"
        if isinstance(raw_dedupe, bool):
            raise ValueError("dedupe_minutes must be a non-negative integer")
        try:
            dedupe_minutes = int(raw_dedupe)
        except (TypeError, ValueError):
            raise ValueError("dedupe_minutes must be a non-negative integer")
        if dedupe_minutes < 0:
            raise ValueError("dedupe_minutes must be a non-negative integer")
        duplicate = find_recent_duplicate(str(outbox), dedupe_key, dedupe_minutes)
        if duplicate:
            duplicate_path, duplicate_payload = duplicate
            duplicate_display = str(display_outbox / Path(duplicate_path).name)
            print(json.dumps({
                "status": "skipped_duplicate",
                "reason": "matching notification already exists in outbox",
                "outbox_json": duplicate_display,
                "channel": duplicate_payload.get("channel", channel),
                "plot_path": duplicate_payload.get("plot_path", plot_path),
                "image_path": duplicate_payload.get("image_path") or duplicate_payload.get("photo_path"),
                "source_image_path": duplicate_payload.get("source_image_path", image_path),
                "photo_path": duplicate_payload.get("photo_path"),
                "attachment_path": duplicate_payload.get("attachment_path"),
                "attachments": duplicate_payload.get("attachments") or [],
                "media": duplicate_payload.get("media") or [],
                "telegram": duplicate_payload.get("telegram") or {},
                "must_attach_image": bool(duplicate_payload.get("must_attach_image")),
                "must_send_text": bool(duplicate_payload.get("must_send_text")),
                "send_text": duplicate_payload.get("send_text") or duplicate_payload.get("message") or "",
                "caption": duplicate_payload.get("caption") or "",
                "dedupe_key": dedupe_key,
                "meta": duplicate_payload.get("meta") or {},
                **{key: duplicate_payload.get(key) for key in meta_keys if key in duplicate_payload},
            }))
            return 0

        json_path = md_path = None
        created_files = []
        payload = None
        for _ in range(8):
            now = dt.datetime.now()
            timestamp = now.strftime("%Y%m%d_%H%M%S") + f"_{now.microsecond // 1000:03d}"
            base = f"{timestamp}_{secrets.token_hex(4)}_{slug(title)}"
            candidate_json = outbox / (base + ".json")
            candidate_md = outbox / (base + ".md")
            if os.path.lexists(candidate_json) or os.path.lexists(candidate_md):
                continue
            # Reserve the JSON name exclusively before copying media.
            try:
                fd = os.open(
                    candidate_json,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                    0o600,
                )
            except FileExistsError:
                continue
            json_path, md_path = candidate_json, candidate_md
            created_files.append(candidate_json)
            try:
                media = []

                def copy_media_item(source_path, item_caption, index=0, item=None):
                    if not source_path:
                        return None
                    source = Path(source_path)
                    ext = source.suffix.lower() or ".png"
                    suffix = "" if index == 0 else f"_{index + 1}"
                    attached_path = outbox / (base + suffix + ext)
                    attached_display = display_outbox / (base + suffix + ext)
                    copy_media_file(str(source), str(attached_path))
                    created_files.append(attached_path)
                    return {
                        "type": "photo",
                        "path": str(attached_display),
                        "source_path": str(source),
                        "caption": item_caption,
                        "mime_type": MIME_TYPES.get(ext, "application/octet-stream"),
                        "exists": os.path.exists(attached_path),
                        **(
                            {"disease": item.get("disease")}
                            if isinstance(item, dict) and item.get("disease")
                            else {}
                        ),
                    }

                if validated_media:
                    for index, (source, item) in enumerate(validated_media):
                        copied = copy_media_item(
                            source,
                            item.get("caption") or (caption if index == 0 else ""),
                            index,
                            item,
                        )
                        if copied:
                            media.append(copied)
                elif validated_image:
                    copied = copy_media_item(validated_image, caption, 0, {})
                    if copied:
                        media.append(copied)

                attached_image_path = media[0]["path"] if media else image_path
                display_json = display_outbox / candidate_json.name
                display_md = display_outbox / candidate_md.name
                method = "sendMediaGroup" if len(media) > 1 else "sendPhoto" if media else "sendMessage"
                payload = {
                    "status": "pending",
                    "channel": channel,
                    "title": title,
                    "message": message,
                    "send_text": message,
                    "caption": caption,
                    "text_after_photo": text_after_photo,
                    "plot_path": plot_path,
                    "image_path": attached_image_path,
                    "source_image_path": image_path,
                    "photo_path": attached_image_path,
                    "attachment_path": attached_image_path,
                    "attachments": media,
                    "media": media,
                    "telegram": {
                        "method": method,
                        "photo": attached_image_path,
                        "caption": caption,
                        "text_after_photo": text_after_photo if media else "",
                        "media": media,
                    },
                    "must_attach_image": bool(attached_image_path),
                    "must_send_text": bool(message),
                    "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                    "dedupe_key": dedupe_key,
                    "meta": meta,
                    **{key: meta.get(key) for key in meta_keys if key in meta},
                }
                data = (json.dumps(payload, indent=2, ensure_ascii=False)).encode("utf-8")
                with os.fdopen(fd, "wb") as handle:
                    fd = None
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
                md_data = f"# {title}\n\n{message}\n".encode("utf-8")
                if attached_image_path:
                    md_data += f"\nImage attachment: {attached_image_path}\n".encode("utf-8")
                    if image_path != attached_image_path:
                        md_data += f"Source image: {image_path}\n".encode("utf-8")
                create_outbox_file(str(md_path), md_data)
                created_files.append(md_path)
                break
            except Exception:
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                for path in created_files:
                    try:
                        os.unlink(path)
                    except OSError:
                        pass
                created_files = []
                json_path = md_path = None
                payload = None
                if isinstance(sys.exc_info()[1], FileExistsError):
                    continue
                raise
        if payload is None:
            raise ValueError("could not allocate a unique outbox file name")

        print(json.dumps({
            "status": "success",
            "outbox_json": str(display_outbox / json_path.name),
            "outbox_md": str(display_outbox / md_path.name),
            "channel": channel,
            "plot_path": plot_path,
            "image_path": payload["image_path"],
            "source_image_path": image_path,
            "photo_path": payload["photo_path"],
            "attachment_path": payload["attachment_path"],
            "attachments": payload["attachments"],
            "media": payload["media"],
            "telegram": payload["telegram"],
            "must_attach_image": bool(payload["image_path"]),
            "must_send_text": bool(message),
            "send_text": message,
            "caption": caption,
            "text_after_photo": text_after_photo,
            "meta": meta,
            **{key: meta.get(key) for key in meta_keys if key in meta},
        }))
        return 0
    except Exception as exc:
        print(json.dumps({"status": "error", "error": str(exc)}))
        return 1


if __name__ == "__main__":
    sys.exit(main())
