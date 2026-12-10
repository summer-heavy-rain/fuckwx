"""Recursive parser for WeCom KF messages (especially nested `merged_msg`)."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

CST = timezone(timedelta(hours=8))


def _fmt_ts(ts: int | float | None) -> str:
    if not ts:
        return "--:--"
    dt = datetime.fromtimestamp(int(ts), tz=CST)
    return dt.strftime("%Y-%m-%d %H:%M:%S")


@dataclass
class MediaItem:
    media_id: str
    kind: str  # "image" | "file" | "voice" | "video"
    filename_hint: str = ""
    saved_filename: str = ""  # populated after downloading


@dataclass
class ParsedEntry:
    lines: list[str] = field(default_factory=list)
    media_items: list[MediaItem] = field(default_factory=list)
    message_count: int = 0
    senders: list[str] = field(default_factory=list)

    def add_sender(self, name: str) -> None:
        cleaned = (name or "").strip()
        if cleaned and cleaned not in self.senders:
            self.senders.append(cleaned)


def _decode_sub_content(raw_content: Any) -> dict[str, Any]:
    if isinstance(raw_content, dict):
        return raw_content
    if isinstance(raw_content, str):
        raw_str = raw_content.strip()
        if not raw_str:
            return {}
        try:
            decoded = json.loads(raw_str)
            if isinstance(decoded, dict):
                return decoded
        except json.JSONDecodeError:
            return {"msgtype": "text", "text": {"content": raw_str}}
    return {}


def _parse_payload_node(
    msgtype: str,
    payload: dict[str, Any],
    sender_name: str,
    send_time: int | None,
    out: ParsedEntry,
    depth: int = 0,
) -> None:
    indent = "  " * depth
    ts_str = _fmt_ts(send_time)
    header_prefix = f"{indent}[{ts_str}] {sender_name}: " if sender_name else f"{indent}[{ts_str}] "

    if msgtype == "merged_msg":
        merged = payload.get("merged_msg") or {}
        title = merged.get("title") or "合并转发的聊天记录"
        items = merged.get("item") or []
        out.lines.append(f"{indent}╭── 📂 {title}（共 {len(items)} 条）")
        for sub in items:
            sub_sender = sub.get("sender_name") or "未知成员"
            sub_time = sub.get("send_time")
            sub_type = str(sub.get("msgtype") or "")
            sub_body = _decode_sub_content(sub.get("msg_content"))
            effective_type = str(sub_body.get("msgtype") or sub_type or "unknown")
            _parse_payload_node(
                msgtype=effective_type,
                payload=sub_body,
                sender_name=sub_sender,
                send_time=sub_time,
                out=out,
                depth=depth + 1,
            )
        out.lines.append(f"{indent}╰──")
        return

    out.message_count += 1
    if sender_name:
        out.add_sender(sender_name)

    if msgtype == "text":
        content = (payload.get("text") or {}).get("content", "")
        if "\n" in content:
            indented_body = f"\n{indent}  ".join(content.splitlines())
            out.lines.append(f"{header_prefix}\n{indent}  {indented_body}")
        else:
            out.lines.append(f"{header_prefix}{content}")

    elif msgtype == "image":
        media_id = (payload.get("image") or {}).get("media_id", "")
        if media_id:
            m = MediaItem(media_id=media_id, kind="image", filename_hint="image.jpg")
            out.media_items.append(m)
            out.lines.append(f"{header_prefix}🖼️ [图片 {{media:{media_id}}}]")
        else:
            out.lines.append(f"{header_prefix}🖼️ [图片(无media_id)]")

    elif msgtype == "file":
        f_obj = payload.get("file") or {}
        media_id = f_obj.get("media_id", "")
        fname = f_obj.get("filename") or f_obj.get("title") or "attachment"
        if media_id:
            m = MediaItem(media_id=media_id, kind="file", filename_hint=fname)
            out.media_items.append(m)
            out.lines.append(f"{header_prefix}📎 [文件 {fname} {{media:{media_id}}}]")
        else:
            out.lines.append(f"{header_prefix}📎 [文件 {fname}]")

    elif msgtype == "voice":
        media_id = (payload.get("voice") or {}).get("media_id", "")
        if media_id:
            m = MediaItem(media_id=media_id, kind="voice", filename_hint="voice.amr")
            out.media_items.append(m)
            out.lines.append(f"{header_prefix}🎤 [语音 {{media:{media_id}}}]")
        else:
            out.lines.append(f"{header_prefix}🎤 [语音]")

    elif msgtype == "video":
        media_id = (payload.get("video") or {}).get("media_id", "")
        if media_id:
            m = MediaItem(media_id=media_id, kind="video", filename_hint="video.mp4")
            out.media_items.append(m)
            out.lines.append(f"{header_prefix}🎬 [视频 {{media:{media_id}}}]")
        else:
            out.lines.append(f"{header_prefix}🎬 [视频]")

    elif msgtype == "link":
        l_obj = payload.get("link") or {}
        title = l_obj.get("title", "")
        desc = l_obj.get("desc", "")
        url = l_obj.get("url") or l_obj.get("link_url") or ""
        parts = [p for p in (title, desc, url) if p]
        out.lines.append(f"{header_prefix}🔗 [链接] {' | '.join(parts)}")

    elif msgtype == "location":
        loc = payload.get("location") or {}
        name = loc.get("name", "")
        addr = loc.get("address", "")
        out.lines.append(f"{header_prefix}📍 [位置] {name} ({addr})")

    elif msgtype == "miniprogram":
        mp = payload.get("miniprogram") or {}
        title = mp.get("title", "小程序")
        appid = mp.get("appid", "")
        pagepath = mp.get("pagepath", "")
        out.lines.append(f"{header_prefix}🧩 [小程序] {title} (appid={appid} path={pagepath})")

    else:
        snippet = json.dumps(payload, ensure_ascii=False)[:300]
        out.lines.append(f"{header_prefix}[{msgtype}] {snippet}")


def parse_kf_message(msg: dict[str, Any]) -> ParsedEntry:
    """Parse a single top-level item from `kf/sync_msg` (`origin == 3`)."""
    entry = ParsedEntry()
    msgtype = str(msg.get("msgtype") or "unknown")
    send_time = msg.get("send_time")
    sender_label = "" if msgtype == "merged_msg" else "我(补充)"
    _parse_payload_node(
        msgtype=msgtype,
        payload=msg,
        sender_name=sender_label,
        send_time=send_time,
        out=entry,
        depth=0,
    )
    return entry


def bind_downloaded_media(markdown_text: str, media_map: dict[str, str]) -> str:
    """Replace `{media:<media_id>}` tokens with saved filename references."""
    result = markdown_text
    for media_id, saved_name in media_map.items():
        result = result.replace(f"{{media:{media_id}}}", f"-> {saved_name}")
    return result
