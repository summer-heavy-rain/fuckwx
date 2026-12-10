from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from mcp_server.server import BridgeClient, handle_jsonrpc_message
from server.config import Settings
from server.main import RelayRuntime, create_app


class FakeKfClient:
    def __init__(self) -> None:
        self.replies: list[tuple[str, str, str]] = []
        self.queued_msgs: list[dict[str, Any]] = []

    async def aclose(self) -> None:
        return None

    async def sync_messages(self, open_kfid: str, cursor: str = "", callback_token: str = "", limit: int = 1000) -> dict[str, Any]:
        msgs = list(self.queued_msgs)
        self.queued_msgs.clear()
        return {"errcode": 0, "next_cursor": "cur_next_1", "has_more": 0, "msg_list": msgs}

    async def download_media(self, media_id: str, fallback_ext: str = ".bin") -> tuple[bytes, str]:
        return b"\x89PNG\r\n\x1a\nFAKEIMAGE", ".png"

    async def send_text_reply(self, open_kfid: str, external_userid: str, text: str) -> dict[str, Any]:
        self.replies.append((open_kfid, external_userid, text))
        return {"errcode": 0}


async def test_relay_sync_sliding_window_and_api(tmp_path: Path) -> None:
    cfg = Settings(
        wecom_corp_id="ww84be806dfc553f72",
        wecom_secret="sec",
        wecom_token="tok",
        wecom_aes_key="abcdefghijklmnopqrstuvwxyz0123456789ABCDEFG",
        allowed_open_kfids={"wk_test_demo"},
        bridge_api_token="secret_bridge_token",
        batch_merge_window_seconds=20,
        enable_wechat_receipt=True,
        data_dir=tmp_path,
    )
    fake_kf = FakeKfClient()
    rt = RelayRuntime(cfg, kf_client=fake_kf)  # type: ignore[arg-type]

    # Ignore non-whitelisted open_kfid
    assert await rt.sync_kf_events("wk_other_prod_kf", "cb_tok") == 0

    # Queue a merged_msg + a follow-up text note + a /inbox command
    fake_kf.queued_msgs = [
        {
            "msgid": "msg_1",
            "origin": 3,
            "external_userid": "wm_user_me",
            "send_time": 1700001000,
            "msgtype": "merged_msg",
            "merged_msg": {
                "title": "项目讨论的聊天记录",
                "item": [
                    {
                        "send_time": 1700000900,
                        "msgtype": "text",
                        "sender_name": "同事甲",
                        "msg_content": json.dumps({"msgtype": "text", "text": {"content": "订单接口要加幂等校验"}}),
                    },
                    {
                        "send_time": 1700000910,
                        "msgtype": "image",
                        "sender_name": "同事甲",
                        "msg_content": json.dumps({"msgtype": "image", "image": {"media_id": "m_pic_1"}}),
                    },
                ],
            },
        },
        {
            "msgid": "msg_2",
            "origin": 3,
            "external_userid": "wm_user_me",
            "send_time": 1700001005,
            "msgtype": "text",
            "text": {"content": "上面这张图里的报错重点看一下"},
        },
    ]

    count = await rt.sync_kf_events("wk_test_demo", "cb_tok")
    assert count == 2
    assert len(fake_kf.replies) == 2
    assert "已入列 #001" in fake_kf.replies[0][2]
    assert "追加至 #001" in fake_kf.replies[1][2]

    app = create_app(cfg, rt)
    client = TestClient(app)

    # Unauthorized check
    assert client.get("/api/batches").status_code == 401

    headers = {"Authorization": "Bearer secret_bridge_token"}
    pull_res = client.post("/api/batches/pull-unread", headers=headers)
    assert pull_res.status_code == 200
    batches = pull_res.json()["batches"]
    assert len(batches) == 1
    assert batches[0]["code"] == "#001"
    assert batches[0]["message_count"] == 3
    assert batches[0]["image_count"] == 1
    assert "订单接口要加幂等校验" in batches[0]["markdown"]
    assert "上面这张图里的报错重点看一下" in batches[0]["markdown"]

    media_fname = batches[0]["media_files"][0]["filename"]
    media_res = client.get(f"/api/media/{media_fname}", headers=headers)
    assert media_res.status_code == 200
    assert media_res.content.startswith(b"\x89PNG")


def test_mcp_jsonrpc_handlers() -> None:
    dummy_client = BridgeClient()
    init_resp = handle_jsonrpc_message(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
        dummy_client,
    )
    assert init_resp is not None
    assert init_resp["result"]["serverInfo"]["name"] == "fuckwx-mcp"

    tools_resp = handle_jsonrpc_message(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        dummy_client,
    )
    assert tools_resp is not None
    names = [t["name"] for t in tools_resp["result"]["tools"]]
    assert "wx_pull_unread" in names
    assert "wx_get_batch" in names
    assert "wx_wait_next" in names
