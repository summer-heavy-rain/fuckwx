"""FastAPI relay server for `fuckwx`: WeCom KF webhook -> parsed Inbox + Media + Long-Poll."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from server.config import Settings
from server.crypto_seal import TEXT_PREFIX, seal_bytes, seal_text, verify_action_signature
from server.parser import MediaItem, bind_downloaded_media, parse_kf_message
from server.store import InboxStore
from server.wecom_crypto import (
    decrypt_payload,
    extract_encrypted_tag,
    parse_callback_xml,
    verify_signature,
)
from server.wecom_kf_client import WeComKfClient

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("fuckwx.server")

bearer_scheme = HTTPBearer(auto_error=False)


class RelayRuntime:
    def __init__(self, settings: Settings, kf_client: WeComKfClient | None = None) -> None:
        self.settings = settings
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        self.media_dir = settings.data_dir / "media"
        self.media_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(settings.data_dir, 0o700)
            os.chmod(self.media_dir, 0o700)
        except OSError:
            pass
        self.store = InboxStore(
            db_path=settings.data_dir / "inbox.db",
            merge_window_seconds=settings.batch_merge_window_seconds,
        )
        try:
            os.chmod(settings.data_dir / "inbox.db", 0o600)
        except OSError:
            pass
        self.kf_client = kf_client or WeComKfClient(
            corp_id=settings.wecom_corp_id,
            secret=settings.wecom_secret,
            api_base=settings.wecom_api_base,
        )
        self._sync_locks: dict[str, asyncio.Lock] = {}
        self._new_batch_event = asyncio.Event()

    def notify_new_batch(self) -> None:
        self._new_batch_event.set()
        self._new_batch_event = asyncio.Event()

    async def wait_for_new_batch(self, since_id: int, timeout: float = 60.0) -> list[dict[str, Any]]:
        if self.store.latest_batch_id() > since_id:
            return [b for b in self.store.list_batches(unread_only=True, limit=50) if b["id"] > since_id]
        evt = self._new_batch_event
        try:
            await asyncio.wait_for(evt.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            return []
        return [b for b in self.store.list_batches(unread_only=True, limit=50) if b["id"] > since_id]

    async def _save_media_items(self, items: list[MediaItem]) -> tuple[dict[str, str], list[dict[str, str]]]:
        media_map: dict[str, str] = {}
        saved_meta: list[dict[str, str]] = []
        for idx, item in enumerate(items, start=1):
            if item.media_id in media_map:
                continue
            fallback_ext = {
                "image": ".jpg",
                "voice": ".amr",
                "video": ".mp4",
                "file": ".bin",
            }.get(item.kind, ".bin")
            try:
                raw_bytes, ext = await self.kf_client.download_media(item.media_id, fallback_ext=fallback_ext)
                orig_size = len(raw_bytes)
                if self.settings.e2ee_public_key:
                    raw_bytes = seal_bytes(raw_bytes, self.settings.e2ee_public_key)
                short_hash = hashlib.sha1(item.media_id.encode("utf-8")).hexdigest()[:10]
                safe_hint = re.sub(r"[^A-Za-z0-9._-\u4e00-\u9fff]", "_", Path(item.filename_hint).stem)[:32]
                prefix = safe_hint if (item.kind == "file" and safe_hint) else f"{item.kind}_{idx:02d}"
                filename = f"{int(time.time())}_{prefix}_{short_hash}{ext}"
                out_file = self.media_dir / filename
                out_file.write_bytes(raw_bytes)
                try:
                    os.chmod(out_file, 0o600)
                except OSError:
                    pass
                media_map[item.media_id] = filename
                saved_meta.append(
                    {
                        "filename": filename,
                        "kind": item.kind,
                        "size": str(orig_size),
                        "encrypted": "true" if self.settings.e2ee_public_key else "false",
                    }
                )
            except Exception as exc:
                logger.warning("Failed downloading media %s: %s", item.media_id, exc)
        return media_map, saved_meta

    async def _handle_slash_command(self, cmd_text: str, open_kfid: str, external_userid: str) -> bool:
        stripped = cmd_text.strip()
        lower = stripped.lower()
        if lower in ("/help", "/帮助"):
            msg = (
                "⚡ fuckwx Prompt 投喂箱 (测试demo)\n"
                "──────────────\n"
                "1️⃣ 直接在微信多选聊天 ->「合并转发」给我，自动拆包并下载里面的截图\n"
                "2️⃣ 20秒内连发的转发/截图/补充文字会自动归入同一 #编号\n"
                "3️⃣ 在 IDE 对话里直接说「看微信」或「看 #001」即可注入\n\n"
                "快捷指令：\n"
                "/inbox — 查看待拉取的未读批次\n"
                "/new — 下一次转发强制开启新编号\n"
                "/drop — 撤回刚发的上一包"
            )
            await self.kf_client.send_text_reply(open_kfid, external_userid, msg)
            return True

        if lower in ("/new", "/新建"):
            self.store.force_close_active_batch(external_userid)
            await self.kf_client.send_text_reply(open_kfid, external_userid, "✂️ 已封存上一包，你接下来的转发将开启全新 #编号。")
            return True

        if lower in ("/drop", "/撤回"):
            if self.settings.owner_sign_public_key:
                await self.kf_client.send_text_reply(
                    open_kfid,
                    external_userid,
                    "🔒 服务端已开启私钥防删锁：无本机私钥签名禁止删除任何消息（请在电脑端通过 MCP 工具 wx_delete_batch 删除）。",
                )
                return True
            dropped = self.store.drop_latest_batch(external_userid)
            if dropped:
                await self.kf_client.send_text_reply(
                    open_kfid,
                    external_userid,
                    f"🗑️ 已删除批次 {dropped['code']}（{dropped['message_count']}条消息）。",
                )
            else:
                await self.kf_client.send_text_reply(open_kfid, external_userid, "当前队列为空，没有可撤回的批次。")
            return True

        if lower in ("/inbox", "/list", "/状态"):
            unread = self.store.list_batches(unread_only=True, limit=10)
            if not unread:
                await self.kf_client.send_text_reply(open_kfid, external_userid, "📭 当前没有未读投喂批次。")
            else:
                lines = [f"📬 待拉取批次（共 {len(unread)} 包）："]
                for b in unread:
                    visible_senders = [s for s in b["senders"] if not str(s).startswith(TEXT_PREFIX)]
                    who = "、".join(visible_senders[:3]) if visible_senders else ("🔒已公钥加密" if b["senders"] else "补充消息")
                    lines.append(f"• {b['code']}: {b['message_count']}条对话 / {b['image_count']}张图 ({who})")
                await self.kf_client.send_text_reply(open_kfid, external_userid, "\n".join(lines))
            return True

        return False

    async def sync_kf_events(self, open_kfid: str, callback_token: str) -> int:
        if self.settings.allowed_open_kfids and open_kfid not in self.settings.allowed_open_kfids:
            logger.info("Ignoring open_kfid=%s (not in ALLOWED_OPEN_KFIDS)", open_kfid)
            return 0

        lock = self._sync_locks.setdefault(open_kfid, asyncio.Lock())
        ingested = 0
        async with lock:
            cursor = self.store.get_cursor(open_kfid)
            has_more = 1
            while has_more:
                res = await self.kf_client.sync_messages(
                    open_kfid=open_kfid,
                    cursor=cursor,
                    callback_token=callback_token,
                )
                next_cursor = res.get("next_cursor", "")
                if next_cursor:
                    cursor = next_cursor
                    self.store.save_cursor(open_kfid, cursor)
                has_more = int(res.get("has_more", 0))

                for msg in res.get("msg_list", []):
                    msgid = str(msg.get("msgid", ""))
                    if not self.store.mark_message_seen(msgid, open_kfid):
                        continue

                    origin = int(msg.get("origin", 0))
                    ext_uid = str(msg.get("external_userid", ""))

                    if self.settings.allowed_external_userids and ext_uid and ext_uid not in self.settings.allowed_external_userids:
                        logger.warning("Blocked unauthorized external_userid=%s", ext_uid)
                        continue

                    # Welcome prompt on enter_session event (requires welcome_code via send_msg_on_event)
                    if origin == 4 and msg.get("msgtype") == "event":
                        ev = msg.get("event") or {}
                        welcome_code = str(ev.get("welcome_code") or "")
                        welcome_uid = str(ev.get("external_userid") or "")
                        if ev.get("event_type") == "enter_session" and welcome_code:
                            if not self.settings.allowed_external_userids or welcome_uid in self.settings.allowed_external_userids:
                                await self.kf_client.send_welcome_on_event(
                                    welcome_code,
                                    "👋 测试demo 投喂桥已就绪！\n把同事聊天记录「合并转发」到这里，对 AI 说「看微信」即可直接注入当前对话（发送 /help 查看快捷命令）。",
                                )
                        continue

                    # Only ingest customer->KF messages (origin == 3)
                    if origin != 3:
                        continue

                    if msg.get("msgtype") == "text":
                        txt = ((msg.get("text") or {}).get("content") or "").strip()
                        if txt.startswith("/") and await self._handle_slash_command(txt, open_kfid, ext_uid):
                            continue

                    parsed = parse_kf_message(msg)
                    media_map, saved_meta = await self._save_media_items(parsed.media_items)
                    final_md = bind_downloaded_media("\n".join(parsed.lines), media_map)
                    img_count = sum(1 for m in saved_meta if m["kind"] == "image")

                    plain_senders = list(parsed.senders)
                    stored_md = seal_text(final_md, self.settings.e2ee_public_key) if self.settings.e2ee_public_key else final_md
                    stored_senders = (
                        [seal_text(s, self.settings.e2ee_public_key) for s in plain_senders]
                        if self.settings.e2ee_public_key
                        else plain_senders
                    )

                    batch, is_appended = self.store.ingest_entry(
                        open_kfid=open_kfid,
                        external_userid=ext_uid,
                        markdown_chunk=stored_md,
                        media_files=saved_meta,
                        senders=stored_senders,
                        message_count=parsed.message_count,
                        image_count=img_count,
                    )
                    ingested += 1
                    self.notify_new_batch()

                    if self.settings.enable_wechat_receipt and ext_uid:
                        action_word = "追加至" if is_appended else "已入列"
                        lock_tag = "🔒" if self.settings.e2ee_public_key else ""
                        who_hint = f" · {'/'.join(plain_senders[:3])}" if plain_senders else ""
                        receipt = (
                            f"📥{lock_tag} {action_word} {batch['code']}"
                            f"（{batch['message_count']}条消息·{batch['image_count']}张图{who_hint}）"
                        )
                        await self.kf_client.send_text_reply(open_kfid, ext_uid, receipt)

        return ingested


def create_app(settings: Settings | None = None, runtime: RelayRuntime | None = None) -> FastAPI:
    cfg = settings or Settings.from_env()
    rt = runtime or RelayRuntime(cfg)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        yield
        await rt.kf_client.aclose()

    app = FastAPI(title="fuckwx Prompt Bridge", version="0.1.0", lifespan=lifespan)
    app.state.runtime = rt

    def require_auth(
        creds: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    ) -> None:
        if not cfg.bridge_api_token:
            raise HTTPException(status_code=503, detail="BRIDGE_API_TOKEN is not configured")
        if not creds or creds.credentials != cfg.bridge_api_token:
            raise HTTPException(status_code=401, detail="Invalid bearer token")

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "service": "fuckwx-relay",
            "e2ee_locked": bool(cfg.e2ee_public_key),
            "delete_guard_locked": bool(cfg.owner_sign_public_key),
            "latest_batch_id": rt.store.latest_batch_id(),
            "allowed_kfids": sorted(cfg.allowed_open_kfids),
        }

    @app.get("/wecom/callback")
    async def wecom_verify_url(
        msg_signature: str = Query(...),
        timestamp: str = Query(...),
        nonce: str = Query(...),
        echostr: str = Query(...),
    ) -> PlainTextResponse:
        if not verify_signature(cfg.wecom_token, timestamp, nonce, echostr, msg_signature):
            raise HTTPException(status_code=403, detail="Signature mismatch")
        try:
            plain = decrypt_payload(cfg.wecom_aes_key, echostr, expected_receive_id=cfg.wecom_corp_id)
        except Exception as exc:
            logger.error("echostr decrypt error: %s", exc)
            raise HTTPException(status_code=400, detail="Decrypt failed") from exc
        return PlainTextResponse(content=plain)

    @app.post("/wecom/callback")
    async def wecom_callback_event(
        request: Request,
        msg_signature: str = Query(...),
        timestamp: str = Query(...),
        nonce: str = Query(...),
    ) -> PlainTextResponse:
        raw_xml = (await request.body()).decode("utf-8")
        try:
            encrypted = extract_encrypted_tag(raw_xml)
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Malformed XML") from exc

        if not verify_signature(cfg.wecom_token, timestamp, nonce, encrypted, msg_signature):
            raise HTTPException(status_code=403, detail="Signature mismatch")

        try:
            decrypted_xml = decrypt_payload(cfg.wecom_aes_key, encrypted, expected_receive_id=cfg.wecom_corp_id)
            event_data = parse_callback_xml(decrypted_xml)
        except Exception as exc:
            logger.error("Callback decrypt failed: %s", exc)
            raise HTTPException(status_code=400, detail="Decrypt failed") from exc

        if event_data.get("Event") == "kf_msg_or_event":
            open_kfid = event_data.get("OpenKfId", "")
            cb_token = event_data.get("Token", "")
            if open_kfid:
                asyncio.create_task(_safe_bg_sync(rt, open_kfid, cb_token))

        return PlainTextResponse(content="success")

    @app.get("/api/batches", dependencies=[Depends(require_auth)])
    async def api_list_batches(
        unread_only: bool = Query(False),
        limit: int = Query(20, ge=1, le=100),
    ) -> dict[str, Any]:
        return {"batches": rt.store.list_batches(unread_only=unread_only, limit=limit)}

    @app.post("/api/batches/pull-unread", dependencies=[Depends(require_auth)])
    async def api_pull_unread(limit: int = Query(20, ge=1, le=100)) -> dict[str, Any]:
        return {"batches": rt.store.pull_unread_batches(limit=limit)}

    @app.get("/api/batches/{batch_ref}", dependencies=[Depends(require_auth)])
    async def api_get_batch(batch_ref: str, mark_read: bool = Query(True)) -> dict[str, Any]:
        cleaned = batch_ref.strip().lstrip("#")
        if not cleaned.isdigit():
            raise HTTPException(status_code=400, detail="batch_ref must be numeric or #NNN")
        batch = rt.store.get_batch(int(cleaned), mark_read=mark_read)
        if not batch:
            raise HTTPException(status_code=404, detail=f"Batch #{int(cleaned):03d} not found")
        return {"batch": batch}

    @app.delete("/api/batches/{batch_ref}", dependencies=[Depends(require_auth)])
    async def api_delete_batch(
        batch_ref: str,
        x_owner_timestamp: str = Header(default=""),
        x_owner_signature: str = Header(default=""),
    ) -> dict[str, Any]:
        cleaned = batch_ref.strip().lstrip("#")
        if not cleaned.isdigit():
            raise HTTPException(status_code=400, detail="batch_ref must be numeric or #NNN")
        batch_id = int(cleaned)

        if cfg.owner_sign_public_key:
            if not x_owner_timestamp.isdigit() or abs(time.time() - int(x_owner_timestamp)) > 60:
                raise HTTPException(status_code=403, detail="Expired or missing X-Owner-Timestamp")
            payload = f"DELETE:{batch_id}:{x_owner_timestamp}"
            if not verify_action_signature(payload, x_owner_signature, cfg.owner_sign_public_key):
                raise HTTPException(status_code=403, detail="Invalid owner Ed25519 private-key signature")

        deleted = rt.store.delete_batch_by_id(batch_id)
        if not deleted:
            raise HTTPException(status_code=404, detail=f"Batch #{batch_id:03d} not found")

        removed_files = 0
        for m in deleted.get("media_files") or []:
            fname = Path(m.get("filename", "")).name
            if fname:
                fpath = (rt.media_dir / fname).resolve()
                if fpath.is_file() and fpath.parent == rt.media_dir.resolve():
                    fpath.unlink(missing_ok=True)
                    removed_files += 1

        return {"deleted": deleted["code"], "removed_media_files": removed_files}

    @app.post("/api/admin/wipe-all", dependencies=[Depends(require_auth)])
    async def api_wipe_all(
        x_owner_timestamp: str = Header(default=""),
        x_owner_signature: str = Header(default=""),
    ) -> dict[str, Any]:
        if cfg.owner_sign_public_key:
            if not x_owner_timestamp.isdigit() or abs(time.time() - int(x_owner_timestamp)) > 60:
                raise HTTPException(status_code=403, detail="Expired or missing X-Owner-Timestamp")
            if not verify_action_signature(f"WIPE_ALL:{x_owner_timestamp}", x_owner_signature, cfg.owner_sign_public_key):
                raise HTTPException(status_code=403, detail="Invalid owner Ed25519 signature")

        removed_files = 0
        for fpath in rt.media_dir.iterdir():
            if fpath.is_file():
                fpath.unlink(missing_ok=True)
                removed_files += 1
        wiped_batches = rt.store.wipe_all_data()
        return {"status": "wiped", "wiped_batches": wiped_batches, "removed_media_files": removed_files}

    @app.get("/api/wait", dependencies=[Depends(require_auth)])
    async def api_wait_next(
        since_id: int | None = Query(None),
        timeout: float = Query(45.0, ge=1.0, le=120.0),
        mark_read: bool = Query(True),
    ) -> dict[str, Any]:
        baseline = since_id if since_id is not None else rt.store.latest_batch_id()
        batches = await rt.wait_for_new_batch(since_id=baseline, timeout=timeout)
        if mark_read and batches:
            refreshed = []
            for b in batches:
                got = rt.store.get_batch(b["id"], mark_read=True)
                if got:
                    refreshed.append(got)
            batches = refreshed
        return {"since_id": baseline, "batches": batches}

    @app.get("/api/media/{filename}", dependencies=[Depends(require_auth)])
    async def api_get_media(filename: str) -> FileResponse:
        safe_name = Path(filename).name
        target = (rt.media_dir / safe_name).resolve()
        if not target.is_file() or target.parent != rt.media_dir.resolve():
            raise HTTPException(status_code=404, detail="Media file not found")
        return FileResponse(path=str(target), filename=safe_name)

    return app


async def _safe_bg_sync(rt: RelayRuntime, open_kfid: str, cb_token: str) -> None:
    try:
        count = await rt.sync_kf_events(open_kfid=open_kfid, callback_token=cb_token)
        logger.info("Synced open_kfid=%s -> %d ingested messages", open_kfid, count)
    except Exception:
        logger.exception("Background sync failed for open_kfid=%s", open_kfid)


app = create_app()
