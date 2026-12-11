#!/usr/bin/env python3
"""
Stdio MCP Server for `fuckwx` with transparent local X25519+AES-256-GCM decryption
and Ed25519-signed batch deletion.

Reads `~/.fuckwx/config.json`:
  {
    "server_url": "https://api.union-youlian.com/im-bridge",
    "api_token": "...",
    "master_private_key": "..."
  }
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from server.crypto_seal import TEXT_PREFIX, sign_action, unseal_bytes, unseal_text

CST = timezone(timedelta(hours=8))


def _load_client_config() -> tuple[str, str, str, Path]:
    cfg_file = Path.home() / ".fuckwx" / "config.json"
    file_cfg: dict[str, Any] = {}
    if cfg_file.is_file():
        try:
            file_cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
        except Exception:
            file_cfg = {}

    server_url = (
        os.getenv("FUCKWX_SERVER_URL")
        or file_cfg.get("server_url")
        or "http://127.0.0.1:18019"
    ).rstrip("/")
    api_token = (
        os.getenv("FUCKWX_API_TOKEN")
        or file_cfg.get("api_token")
        or ""
    ).strip()
    master_priv = (
        os.getenv("FUCKWX_MASTER_PRIVATE_KEY")
        or file_cfg.get("master_private_key")
        or ""
    ).strip()
    media_dir = Path(
        os.getenv("FUCKWX_MEDIA_DIR")
        or file_cfg.get("media_dir")
        or (Path.home() / ".fuckwx" / "media")
    ).resolve()
    media_dir.mkdir(parents=True, exist_ok=True)
    return server_url, api_token, master_priv, media_dir


def _decrypt_multi_chunk_text(raw_text: str, master_priv: str) -> str:
    if TEXT_PREFIX not in raw_text:
        return raw_text
    decrypted_parts: list[str] = []
    for block in raw_text.splitlines():
        s = block.strip()
        if not s:
            continue
        if s.startswith(TEXT_PREFIX):
            decrypted_parts.append(unseal_text(s, master_priv))
        else:
            decrypted_parts.append(s)
    return "\n\n".join(decrypted_parts)


def _decrypt_senders(raw_senders: list[str], master_priv: str) -> list[str]:
    out: list[str] = []
    for item in raw_senders:
        val = unseal_text(str(item), master_priv) if str(item).startswith(TEXT_PREFIX) else str(item)
        if val and val not in out:
            out.append(val)
    return out


class BridgeClient:
    def __init__(self) -> None:
        self.server_url, self.api_token, self.master_priv, self.media_dir = _load_client_config()

    def _request_json(
        self,
        method: str,
        path: str,
        timeout: float = 20.0,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        self.server_url, self.api_token, self.master_priv, self.media_dir = _load_client_config()
        url = f"{self.server_url}{path}"
        req = urllib.request.Request(url, method=method)
        req.add_header("Accept", "application/json")
        req.add_header("User-Agent", "fuckwx-mcp/0.2.0")
        if self.api_token:
            req.add_header("Authorization", f"Bearer {self.api_token}")
        for hk, hv in (extra_headers or {}).items():
            req.add_header(hk, hv)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Bridge HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"Cannot reach fuckwx server ({url}): {exc}") from exc

    def _ensure_local_media(self, filename: str) -> Path | None:
        safe_name = Path(filename).name
        local_path = self.media_dir / safe_name
        if local_path.is_file() and local_path.stat().st_size > 0:
            return local_path

        url = f"{self.server_url}/api/media/{urllib.parse.quote(safe_name)}"
        req = urllib.request.Request(url, method="GET")
        req.add_header("User-Agent", "fuckwx-mcp/0.2.0")
        if self.api_token:
            req.add_header("Authorization", f"Bearer {self.api_token}")
        try:
            with urllib.request.urlopen(req, timeout=30.0) as resp:
                blob = resp.read()
                plain_bytes = unseal_bytes(blob, self.master_priv) if self.master_priv else blob
                local_path.write_bytes(plain_bytes)
                return local_path
        except Exception:
            return None

    def format_batch(self, batch: dict[str, Any]) -> str:
        created = datetime.fromtimestamp(float(batch.get("created_at", 0)), tz=CST).strftime("%Y-%m-%d %H:%M:%S")
        senders_list = _decrypt_senders(batch.get("senders") or [], self.master_priv)
        senders = "、".join(senders_list) or "微信转发"
        md = _decrypt_multi_chunk_text(str(batch.get("markdown") or ""), self.master_priv)

        local_attachments: list[str] = []
        for m in batch.get("media_files") or []:
            fname = m.get("filename", "")
            if not fname:
                continue
            saved = self._ensure_local_media(fname)
            if saved:
                posix_path = saved.as_posix()
                md = md.replace(f"-> {fname}", f"-> {posix_path}")
                local_attachments.append(f"  - [{m.get('kind', 'file')}] {posix_path}")

        header = (
            f"=== 微信投喂批次 {batch.get('code')} (🔒本机私钥已解密) ===\n"
            f"时间: {created} | 参与者: {senders} | 消息数: {batch.get('message_count')} | 图片数: {batch.get('image_count')}\n"
        )
        body = f"{header}\n{md}"
        if local_attachments:
            body += "\n\n📎 已解密同步到本地的附件/截图（可直接用 read_file 查看）：\n" + "\n".join(local_attachments)
        return body

    def pull_unread(self, limit: int = 10) -> str:
        res = self._request_json("POST", f"/api/batches/pull-unread?limit={int(limit)}")
        batches = res.get("batches") or []
        if not batches:
            recent = (self._request_json("GET", "/api/batches?limit=3").get("batches")) or []
            if not recent:
                return "📭 当前微信投喂箱为空（尚未收到任何转发记录）。"
            hint_lines = ["📭 当前没有新的【未读】微信转发。最近已读批次如下（如需重读可调用 wx_get_batch）："]
            for b in recent:
                who = "、".join(_decrypt_senders(b.get("senders") or [], self.master_priv)[:3]) or "补充消息"
                hint_lines.append(f"- {b['code']}: {b['message_count']}条消息 / {b['image_count']}张图 ({who})")
            return "\n".join(hint_lines)

        rendered = [self.format_batch(b) for b in batches]
        return "\n\n" + ("\n\n" + ("─" * 40) + "\n\n").join(rendered)

    def get_batch(self, batch_ref: str, mark_read: bool = True) -> str:
        clean_ref = urllib.parse.quote(str(batch_ref).strip().lstrip("#"))
        flag = "true" if mark_read else "false"
        res = self._request_json("GET", f"/api/batches/{clean_ref}?mark_read={flag}")
        batch = res.get("batch")
        if not batch:
            return f"未找到批次 {batch_ref}"
        return self.format_batch(batch)

    def list_recent(self, unread_only: bool = False, limit: int = 15) -> str:
        flag = "true" if unread_only else "false"
        res = self._request_json("GET", f"/api/batches?unread_only={flag}&limit={int(limit)}")
        batches = res.get("batches") or []
        if not batches:
            return "📭 暂无匹配的微信投喂批次。"
        lines = [f"微信投喂箱列表（共 {len(batches)} 包）："]
        for b in batches:
            status = "🟢未读" if not b.get("is_read") else "⚪已读"
            ts = datetime.fromtimestamp(float(b.get("created_at", 0)), tz=CST).strftime("%m-%d %H:%M")
            who = "、".join(_decrypt_senders(b.get("senders") or [], self.master_priv)[:3]) or "补充消息"
            lines.append(f"- {b['code']} [{status}] ({ts}) {b['message_count']}条对话 / {b['image_count']}张图 — {who}")
        return "\n".join(lines)

    def wait_next(self, timeout_seconds: int = 60) -> str:
        clamped = max(5, min(int(timeout_seconds), 110))
        res = self._request_json("GET", f"/api/wait?timeout={clamped}&mark_read=true", timeout=clamped + 10.0)
        batches = res.get("batches") or []
        if not batches:
            return f"⏳ 等待 {clamped} 秒内未收到新的微信转发。"
        return "\n\n".join(self.format_batch(b) for b in batches)

    def delete_batch(self, batch_ref: str) -> str:
        self.server_url, self.api_token, self.master_priv, self.media_dir = _load_client_config()
        cleaned = str(batch_ref).strip().lstrip("#")
        if not cleaned.isdigit():
            raise ValueError("batch_ref 必须是数字或 #编号")
        batch_id = int(cleaned)
        headers: dict[str, str] = {}
        if self.master_priv:
            ts = str(int(time.time()))
            sig = sign_action(f"DELETE:{batch_id}:{ts}", self.master_priv)
            headers["X-Owner-Timestamp"] = ts
            headers["X-Owner-Signature"] = sig
        res = self._request_json("DELETE", f"/api/batches/{batch_id}", extra_headers=headers)
        return f"🗑️ 已凭本机私钥签名删除云端批次 {res.get('deleted')}（同步清理云端加密附件 {res.get('removed_media_files')} 个）。"

    def wipe_all_server_data(self, confirm: str) -> str:
        if confirm != "WIPE":
            return "⚠️ 未执行：如需远程自毁清空云服务器全部数据，请传入 confirm='WIPE'。"
        self.server_url, self.api_token, self.master_priv, self.media_dir = _load_client_config()
        headers: dict[str, str] = {}
        if self.master_priv:
            ts = str(int(time.time()))
            headers["X-Owner-Timestamp"] = ts
            headers["X-Owner-Signature"] = sign_action(f"WIPE_ALL:{ts}", self.master_priv)
        res = self._request_json("POST", "/api/admin/wipe-all", extra_headers=headers)
        return (
            f"💥 云端数据远程自毁完成：已彻底清空并 VACUUM 覆写 {res.get('wiped_batches')} 个批次、"
            f"物理删除 {res.get('removed_media_files')} 个加密附件。"
        )


TOOLS_SCHEMA: list[dict[str, Any]] = [
    {
        "name": "wx_pull_unread",
        "description": (
            "拉取用户在微信投喂箱最新合并转发或发送的所有【未读】聊天记录与报错截图（本机私钥自动解密）。"
            "当用户说「看微信」「拉一下微信记录」「看看我刚转的对话」时优先调用此工具。"
            "返回格式化对话与已解密下载到本机的图片路径（可直接用 read_file 查看截图）。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "description": "最多拉取的未读批次数，默认 10",
                    "default": 10,
                }
            },
        },
    },
    {
        "name": "wx_get_batch",
        "description": "按微信回执编号（例如 '#001' 或 '1'）精准获取并用本机私钥解密指定批次的聊天记录与本地图片路径。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "batch_ref": {
                    "type": "string",
                    "description": "批次编号，如 '#001'、'001' 或 '1'",
                },
                "mark_read": {
                    "type": "boolean",
                    "description": "是否同时标记为已读，默认 true",
                    "default": True,
                },
            },
            "required": ["batch_ref"],
        },
    },
    {
        "name": "wx_list_recent",
        "description": "列出最近转发到微信投喂箱的聊天批次摘要（编号、未读/已读状态、参与者、消息与图片数量）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "unread_only": {
                    "type": "boolean",
                    "description": "是否仅列出未读批次，默认 false",
                    "default": False,
                },
                "limit": {
                    "type": "integer",
                    "description": "返回条数上限，默认 15",
                    "default": 15,
                },
            },
        },
    },
    {
        "name": "wx_wait_next",
        "description": "阻塞挂起等待用户在微信上的下一次合并转发（最高 110 秒），用户在手机/电脑微信一转发立即解密返回上下文！",
        "inputSchema": {
            "type": "object",
            "properties": {
                "timeout_seconds": {
                    "type": "integer",
                    "description": "最长等待秒数（5~110），默认 60",
                    "default": 60,
                }
            },
        },
    },
    {
        "name": "wx_delete_batch",
        "description": "使用本机专属 Ed25519 私钥签名，安全删除云端加密存储的指定批次及附件（无本机私钥任何人无法删除）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "batch_ref": {
                    "type": "string",
                    "description": "要删除的批次编号，如 '#001' 或 '1'",
                }
            },
            "required": ["batch_ref"],
        },
    },
    {
        "name": "wx_wipe_server_data",
        "description": "远程一键自毁清空云端服务器上的所有加密消息批次与附件（无需 SSH，仅凭本机 Ed25519 私钥签名生效；仅在用户明确要求清空/销毁云端数据时调用）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "confirm": {
                    "type": "string",
                    "description": "必须传入大写 'WIPE' 以确认执行远程清空",
                }
            },
            "required": ["confirm"],
        },
    },
]


def handle_jsonrpc_message(msg: dict[str, Any], client: BridgeClient) -> dict[str, Any] | None:
    method = msg.get("method", "")
    req_id = msg.get("id")
    if req_id is None:
        return None

    params = msg.get("params") or {}

    if method == "initialize":
        client_proto = params.get("protocolVersion") or "2024-11-05"
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": client_proto,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fuckwx-mcp", "version": "0.2.0"},
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS_SCHEMA}}

    if method == "tools/call":
        tool_name = params.get("name", "")
        args = params.get("arguments") or {}
        try:
            if tool_name == "wx_pull_unread":
                text = client.pull_unread(limit=int(args.get("limit", 10)))
            elif tool_name == "wx_get_batch":
                text = client.get_batch(
                    batch_ref=str(args.get("batch_ref", "")),
                    mark_read=bool(args.get("mark_read", True)),
                )
            elif tool_name == "wx_list_recent":
                text = client.list_recent(
                    unread_only=bool(args.get("unread_only", False)),
                    limit=int(args.get("limit", 15)),
                )
            elif tool_name == "wx_wait_next":
                text = client.wait_next(timeout_seconds=int(args.get("timeout_seconds", 60)))
            elif tool_name == "wx_delete_batch":
                text = client.delete_batch(batch_ref=str(args.get("batch_ref", "")))
            elif tool_name == "wx_wipe_server_data":
                text = client.wipe_all_server_data(confirm=str(args.get("confirm", "")))
            else:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Unknown tool: {tool_name}"},
                }
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": text}], "isError": False},
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": f"❌ fuckwx 操作失败: {exc}"}], "isError": True},
            }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def serve_stdio() -> None:
    client = BridgeClient()
    stdin_buf = sys.stdin.buffer
    stdout_buf = sys.stdout.buffer

    while True:
        first_line = stdin_buf.readline()
        if not first_line:
            break
        stripped = first_line.strip()
        if not stripped:
            continue

        use_content_length = False
        if stripped.lower().startswith(b"content-length:"):
            use_content_length = True
            length = int(stripped.split(b":", 1)[1].strip())
            while True:
                hdr_line = stdin_buf.readline()
                if not hdr_line or hdr_line.strip() == b"":
                    break
            body_bytes = stdin_buf.read(length)
        else:
            body_bytes = stripped

        try:
            payload = json.loads(body_bytes.decode("utf-8"))
        except Exception:
            continue

        resp = handle_jsonrpc_message(payload, client)
        if resp is None:
            continue

        out_bytes = json.dumps(resp, ensure_ascii=False).encode("utf-8")
        if use_content_length:
            header = f"Content-Length: {len(out_bytes)}\r\n\r\n".encode("ascii")
            stdout_buf.write(header + out_bytes)
        else:
            stdout_buf.write(out_bytes + b"\n")
        stdout_buf.flush()


if __name__ == "__main__":
    serve_stdio()
