"""Shared task board state, channels, @mention routing, and filtering."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
from typing import Any

DEFAULT_CHANNEL = "main"

CHANNEL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
MENTION_TOKEN_RE = re.compile(r"@(#?[a-zA-Z0-9][a-zA-Z0-9_-]*)")
EMAIL_PREV_RE = re.compile(r"[a-zA-Z0-9._+-]")
GROUP_SUFFIX_RE = re.compile(r"^(.+)-(\d+)$")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def create_board_state() -> dict[str, Any]:
    return {
        "headSeq": 0,
        "posts": [],
        "channels": {
            DEFAULT_CHANNEL: {
                "name": DEFAULT_CHANNEL,
                "topic": "Cross-area decisions, shared interfaces, and final results",
                "creator": "coordinator",
                "createdAt": _now_iso(),
                "archived": False,
                "subscribers": [],
            }
        },
    }


def is_valid_channel_name(name: Any) -> bool:
    return isinstance(name, str) and bool(CHANNEL_NAME_RE.match(name))


def parse_mentions(
    text: str,
    worker_names: Iterable[str] = (),
    channels: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Parse @mentions in ``text`` relative to known workers and channels.

    Rules:
    - ``@all`` sets ``all = True``
    - ``@#channel`` adds to ``channels`` (rejects ``@#main``, ignores unknown/archived)
    - ``@name`` matches exact worker name or base group name (``<name>-1..k``)
    - ``@coordinator`` sets ``coordinator = True``
    - Email addresses (word char immediately before ``@``) are skipped
    """
    result: dict[str, Any] = {
        "all": False,
        "coordinator": False,
        "users": [],
        "groups": [],
        "channels": [],
        "rejectedChannels": [],
    }
    if not isinstance(text, str) or "@" not in text:
        return result

    names = [str(w).lower() for w in worker_names]
    worker_set = set(names)
    channel_map = channels or {}

    group_bases: set[str] = set()
    for name in names:
        m = GROUP_SUFFIX_RE.match(name)
        if m:
            group_bases.add(m.group(1))

    users: list[str] = []
    users_seen: set[str] = set()
    groups: list[str] = []
    groups_seen: set[str] = set()
    ch_list: list[str] = []
    ch_seen: set[str] = set()
    rejected: list[str] = []
    rejected_seen: set[str] = set()

    for match in MENTION_TOKEN_RE.finditer(text):
        idx = match.start()
        if idx > 0 and EMAIL_PREV_RE.match(text[idx - 1]):
            continue

        raw = match.group(1)
        if raw.startswith("#"):
            ch = raw[1:].lower()
            if ch == DEFAULT_CHANNEL:
                if ch not in rejected_seen:
                    rejected_seen.add(ch)
                    rejected.append(ch)
                continue
            meta = channel_map.get(ch)
            if isinstance(meta, Mapping) and not meta.get("archived"):
                if ch not in ch_seen:
                    ch_seen.add(ch)
                    ch_list.append(ch)
            continue

        token = raw.lower()
        if token == "all":
            result["all"] = True
        elif token == "coordinator":
            result["coordinator"] = True
        elif token in worker_set:
            if token not in users_seen:
                users_seen.add(token)
                users.append(token)
        elif token in group_bases:
            if token not in groups_seen:
                groups_seen.add(token)
                groups.append(token)

    result["users"] = users
    result["groups"] = groups
    result["channels"] = ch_list
    result["rejectedChannels"] = rejected
    return result


def resolve_mention_targets(
    mentions: Mapping[str, Any],
    workers: Mapping[str, Mapping[str, Any]],
    channels: Mapping[str, Mapping[str, Any]],
) -> list[str]:
    targets: list[str] = []
    seen: set[str] = set()

    def _add(name: str) -> None:
        if name not in seen:
            seen.add(name)
            targets.append(name)

    active = [w for w in workers.values() if w.get("state") != "killed"]

    if mentions.get("all"):
        for w in active:
            _add(str(w["name"]))
        return targets

    for u in mentions.get("users") or ():
        w = workers.get(u)
        if w and w.get("state") != "killed":
            _add(str(u))

    for g in mentions.get("groups") or ():
        prefix = f"{g}-"
        for w in active:
            wname = str(w["name"])
            if wname.startswith(prefix) and wname[len(prefix) :].isdigit():
                _add(wname)

    for ch in mentions.get("channels") or ():
        meta = channels.get(ch)
        if not meta or meta.get("archived"):
            continue
        for sub in meta.get("subscribers") or ():
            w = workers.get(sub)
            if w and w.get("state") != "killed":
                _add(str(sub))

    return targets


def append_post(
    board: dict[str, Any],
    *,
    from_name: str,
    text: str,
    channel: str = DEFAULT_CHANNEL,
    worker_names: Iterable[str] = (),
    hop: int = 0,
    attachments: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    target_channel = channel or DEFAULT_CHANNEL
    channels = board.setdefault("channels", {})
    ch_meta = channels.get(target_channel)
    if not ch_meta:
        raise ValueError(f'Unknown channel "{target_channel}"')
    if ch_meta.get("archived"):
        raise ValueError(f'Channel "{target_channel}" is archived')

    mentions = parse_mentions(text, worker_names=worker_names, channels=channels)
    if from_name == "coordinator" and DEFAULT_CHANNEL in mentions["rejectedChannels"]:
        raise ValueError("Cannot mention @#main; use @all to address everyone.")

    seq = int(board.get("headSeq", 0)) + 1
    board["headSeq"] = seq
    post = {
        "seq": seq,
        "timestamp": _now_iso(),
        "from": from_name,
        "channel": target_channel,
        "text": text,
        "hop": int(hop),
        "mentions": {
            "all": mentions["all"],
            "coordinator": mentions["coordinator"],
            "users": mentions["users"],
            "groups": mentions["groups"],
            "channels": mentions["channels"],
        },
    }
    if attachments:
        post["attachments"] = [dict(a) for a in attachments if isinstance(a, Mapping)]
    board.setdefault("posts", []).append(post)
    return post


def create_channel(
    board: dict[str, Any],
    *,
    name: str,
    topic: str = "",
    creator: str = "coordinator",
) -> dict[str, Any]:
    ch = str(name or "").strip().lower()
    if not is_valid_channel_name(ch):
        raise ValueError(
            f'Invalid channel name "{name}". Use lowercase a-z, 0-9, -, _ (1-32 chars).'
        )
    channels = board.setdefault("channels", {})
    if ch in channels:
        raise ValueError(f'Channel "{ch}" already exists')
    meta = {
        "name": ch,
        "topic": str(topic or ""),
        "creator": creator,
        "createdAt": _now_iso(),
        "archived": False,
        "subscribers": [],
    }
    channels[ch] = meta
    return meta


def subscribe_channel(
    board: dict[str, Any], channel_name: str, worker_name: str
) -> dict[str, Any]:
    ch = str(channel_name or "").strip().lower()
    meta = board.get("channels", {}).get(ch)
    if not meta:
        raise ValueError(f'Unknown channel "{ch}"')
    if ch == DEFAULT_CHANNEL:
        return meta
    subs = meta.setdefault("subscribers", [])
    if worker_name not in subs:
        subs.append(worker_name)
    return meta


def unsubscribe_channel(
    board: dict[str, Any], channel_name: str, worker_name: str
) -> dict[str, Any]:
    ch = str(channel_name or "").strip().lower()
    meta = board.get("channels", {}).get(ch)
    if not meta:
        raise ValueError(f'Unknown channel "{ch}"')
    if ch == DEFAULT_CHANNEL:
        raise ValueError('Cannot unsubscribe from "main"')
    meta["subscribers"] = [s for s in meta.get("subscribers", []) if s != worker_name]
    return meta


def archive_channel(board: dict[str, Any], channel_name: str) -> dict[str, Any]:
    ch = str(channel_name or "").strip().lower()
    if ch == DEFAULT_CHANNEL:
        raise ValueError('Cannot archive "main"')
    meta = board.get("channels", {}).get(ch)
    if not meta:
        raise ValueError(f'Unknown channel "{ch}"')
    meta["archived"] = True
    meta["archivedAt"] = _now_iso()
    return meta


def list_channels(board: Mapping[str, Any]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for ch in board.get("channels", {}).values():
        name = ch["name"]
        subs = [] if name == DEFAULT_CHANNEL else list(ch.get("subscribers", []))
        result.append(
            {
                "name": name,
                "topic": ch.get("topic", ""),
                "creator": ch.get("creator", "coordinator"),
                "archived": bool(ch.get("archived", False)),
                "subscriberCount": "all" if name == DEFAULT_CHANNEL else len(subs),
                "subscribers": subs,
            }
        )
    return result


def read_board(
    board: Mapping[str, Any],
    *,
    since: int = 0,
    channel: str | None = None,
    viewer: str | None = None,
    worker_channels: Iterable[str] = (),
    limit: int = 100,
) -> dict[str, Any]:
    since_num = int(since) if isinstance(since, (int, float)) else 0
    max_items = max(1, min(int(limit) if isinstance(limit, (int, float)) else 100, 500))
    visible = {DEFAULT_CHANNEL, *worker_channels}

    filtered: list[dict[str, Any]] = []
    for p in board.get("posts", []):
        if int(p.get("seq", 0)) <= since_num:
            continue
        if channel == "*":
            filtered.append(p)
        elif isinstance(channel, str) and channel:
            if p.get("channel") == channel:
                filtered.append(p)
        elif viewer and viewer != "coordinator":
            if p.get("channel") in visible:
                filtered.append(p)
        else:
            filtered.append(p)

    posts = filtered[-max_items:]
    return {
        "headSeq": int(board.get("headSeq", 0)),
        "truncated": len(filtered) > len(posts),
        "posts": posts,
    }


RESOURCE_DIRECTIVE_RE = re.compile(
    r"\[(REQ|RELEASE|CANCEL):([a-z0-9][a-z0-9_-]{0,23})\](?:[ \t]*\((high|normal|low)\))?(?:[ \t]+([^\n\r]*))?",
    re.IGNORECASE,
)


def is_post_targeted_to_worker(
    post: Mapping[str, Any],
    worker_name: str,
    worker_channels: Iterable[str] = (),
) -> bool:
    if not post or not worker_name or post.get("from") == worker_name:
        return False
    mentions = post.get("mentions")
    if not isinstance(mentions, Mapping):
        return False
    if mentions.get("all"):
        return True
    if worker_name in (mentions.get("users") or ()):
        return True
    for g in mentions.get("groups") or ():
        prefix = f"{g}-"
        if worker_name.startswith(prefix) and worker_name[len(prefix) :].isdigit():
            return True
    subs = set(worker_channels)
    if subs:
        for ch in mentions.get("channels") or ():
            if ch in subs:
                return True
    return False


def read_worker_inbox(
    board: Mapping[str, Any],
    *,
    since: int = 0,
    worker_name: str,
    worker_channels: Iterable[str] = (),
    limit: int = 50,
) -> dict[str, Any]:
    since_num = int(since) if isinstance(since, (int, float)) else 0
    max_items = max(1, min(int(limit) if isinstance(limit, (int, float)) else 50, 500))
    filtered = [
        p
        for p in board.get("posts", [])
        if int(p.get("seq", 0)) > since_num
        and is_post_targeted_to_worker(p, worker_name, worker_channels)
    ]
    posts = filtered[-max_items:]
    return {
        "headSeq": int(board.get("headSeq", 0)),
        "truncated": len(filtered) > len(posts),
        "posts": posts,
    }


def parse_resource_directives(text: str) -> list[dict[str, str]]:
    if not isinstance(text, str) or "[" not in text:
        return []
    directives: list[dict[str, str]] = []
    for m in RESOURCE_DIRECTIVE_RE.finditer(text):
        raw_op = m.group(1).upper()
        slot = m.group(2).lower()
        if raw_op == "REQ":
            directives.append(
                {
                    "op": "request",
                    "slot": slot,
                    "priority": m.group(3).lower() if m.group(3) else "normal",
                    "task": (m.group(4) or "").strip()[:160],
                }
            )
        elif raw_op == "RELEASE":
            directives.append({"op": "release", "slot": slot})
        elif raw_op == "CANCEL":
            directives.append({"op": "cancel", "slot": slot})
    return directives


def format_post_line(post: Mapping[str, Any]) -> str:
    line = f"#{post['seq']} [{post['channel']}] {post['from']}: {post['text']}"
    attachments = post.get("attachments")
    if isinstance(attachments, list) and attachments:
        refs = []
        for att in attachments:
            if not isinstance(att, Mapping):
                continue
            att_id = str(att.get("id") or "")
            if not att_id:
                continue
            media = str(att.get("mediaType") or "image")
            size = att.get("size")
            url = str(att.get("url") or f"/api/attachments/{att_id}")
            refs.append(f"{att_id} ({media}, {size}B, {url})")
        if refs:
            line += " [attachments: " + ", ".join(refs) + "]"
    return line
