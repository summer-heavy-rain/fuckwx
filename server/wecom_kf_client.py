"""WeCom Customer Service (微信客服 KF) async HTTP client."""

from __future__ import annotations

import logging
import mimetypes
import re
import time
from typing import Any

import httpx

logger = logging.getLogger("fuckwx.wecom_kf")


class WeComKfClient:
    def __init__(self, corp_id: str, secret: str, api_base: str = "https://qyapi.weixin.qq.com") -> None:
        self.corp_id = corp_id.split(",")[0].strip()
        self.secret = secret
        self.api_base = api_base.rstrip("/")
        self._access_token: str = ""
        self._token_expires_at: float = 0.0
        self._http = httpx.AsyncClient(timeout=30.0)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def get_access_token(self, force_refresh: bool = False) -> str:
        now = time.time()
        if not force_refresh and self._access_token and now < self._token_expires_at - 120:
            return self._access_token

        resp = await self._http.get(
            f"{self.api_base}/cgi-bin/gettoken",
            params={"corpid": self.corp_id, "corpsecret": self.secret},
        )
        resp.raise_for_status()
        data = resp.json()
        if data.get("errcode", 0) != 0:
            raise RuntimeError(f"WeCom gettoken failed: {data}")
        self._access_token = data["access_token"]
        self._token_expires_at = now + int(data.get("expires_in", 7200))
        return self._access_token

    async def _post_json(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        token = await self.get_access_token()
        resp = await self._http.post(
            f"{self.api_base}{path}",
            params={"access_token": token},
            json=payload,
        )
        resp.raise_for_status()
        data = resp.json()
        # Token expired/invalidated -> retry once
        if data.get("errcode") in (40014, 42001):
            token = await self.get_access_token(force_refresh=True)
            resp = await self._http.post(
                f"{self.api_base}{path}",
                params={"access_token": token},
                json=payload,
            )
            resp.raise_for_status()
            data = resp.json()
        return data

    async def sync_messages(
        self,
        open_kfid: str,
        cursor: str = "",
        callback_token: str = "",
        limit: int = 1000,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "open_kfid": open_kfid,
            "limit": limit,
        }
        if cursor:
            payload["cursor"] = cursor
        if callback_token:
            payload["token"] = callback_token
        data = await self._post_json("/cgi-bin/kf/sync_msg", payload)
        if data.get("errcode", 0) != 0:
            raise RuntimeError(f"kf/sync_msg failed: {data}")
        return data

    async def ensure_bot_service_state(self, open_kfid: str, external_userid: str) -> None:
        """Ensure session is in state 0 or 1 so send_msg is always allowed."""
        try:
            state_res = await self._post_json(
                "/cgi-bin/kf/service_state/get",
                {"open_kfid": open_kfid, "external_userid": external_userid},
            )
            state = state_res.get("service_state")
            # State 0 (未处理) -> transition to 1 (由智能助手接待); state 4 (已结束) cannot transition until user speaks
            if state == 0:
                await self._post_json(
                    "/cgi-bin/kf/service_state/trans",
                    {
                        "open_kfid": open_kfid,
                        "external_userid": external_userid,
                        "service_state": 1,
                    },
                )
        except Exception as exc:
            logger.debug("ensure_bot_service_state skipped: %s", exc)

    async def send_welcome_on_event(self, welcome_code: str, text: str) -> dict[str, Any]:
        """Reply to `enter_session` event using `welcome_code` (valid within 20s of scan)."""
        payload = {
            "code": welcome_code,
            "msgtype": "text",
            "text": {"content": text[:2000]},
        }
        data = await self._post_json("/cgi-bin/kf/send_msg_on_event", payload)
        if data.get("errcode", 0) != 0:
            logger.debug("kf/send_msg_on_event skipped: %s", data)
        return data

    async def send_text_reply(self, open_kfid: str, external_userid: str, text: str) -> dict[str, Any]:
        await self.ensure_bot_service_state(open_kfid, external_userid)
        payload = {
            "touser": external_userid,
            "open_kfid": open_kfid,
            "msgtype": "text",
            "text": {"content": text[:2000]},
        }
        data = await self._post_json("/cgi-bin/kf/send_msg", payload)
        if data.get("errcode", 0) == 95003:
            # Unverified personal WeCom orgs allow full inbound sync_msg/media, with 0 outbound reply quota
            logger.debug("kf/send_msg outbound quota 0 on unverified org (inbound unaffected)")
        elif data.get("errcode", 0) != 0:
            logger.warning("kf/send_msg warning: %s", data)
        return data

    async def list_kf_accounts(self) -> list[dict[str, Any]]:
        data = await self._post_json("/cgi-bin/kf/account/list", {"offset": 0, "limit": 100})
        if data.get("errcode", 0) != 0:
            raise RuntimeError(f"kf/account/list failed: {data}")
        return data.get("account_list", [])

    async def download_media(self, media_id: str, fallback_ext: str = ".bin") -> tuple[bytes, str]:
        """Download temporary media via /cgi-bin/media/get and infer file extension."""
        token = await self.get_access_token()
        resp = await self._http.get(
            f"{self.api_base}/cgi-bin/media/get",
            params={"access_token": token, "media_id": media_id},
        )
        resp.raise_for_status()
        content_type = resp.headers.get("content-type", "").lower()
        if "application/json" in content_type or "text/plain" in content_type:
            try:
                err = resp.json()
                if isinstance(err, dict) and err.get("errcode", 0) != 0:
                    raise RuntimeError(f"media/get failed for {media_id}: {err}")
            except ValueError:
                pass

        disposition = resp.headers.get("content-disposition", "")
        ext = ""
        match = re.search(r'filename="?([^";]+)"?', disposition)
        if match:
            fname = match.group(1)
            dot_idx = fname.rfind(".")
            if dot_idx != -1:
                ext = fname[dot_idx:].lower()

        if not ext:
            guessed = mimetypes.guess_extension(content_type.split(";")[0].strip()) or ""
            ext = ".jpg" if guessed == ".jpe" else (guessed or fallback_ext)

        return resp.content, ext
