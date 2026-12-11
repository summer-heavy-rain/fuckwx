from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from mcp_server.server import _decrypt_multi_chunk_text, _decrypt_senders
from server.config import Settings
from server.crypto_seal import (
    MAGIC_BYTES,
    generate_master_keypair,
    sign_action,
    unseal_bytes,
)
from server.main import RelayRuntime, create_app


class FakeKfClient:
    def __init__(self) -> None:
        self.replies: list[str] = []
        self.queued_msgs: list[dict[str, Any]] = []

    async def aclose(self) -> None:
        return None

    async def sync_messages(self, open_kfid: str, cursor: str = "", callback_token: str = "", limit: int = 1000) -> dict[str, Any]:
        msgs = list(self.queued_msgs)
        self.queued_msgs.clear()
        return {"errcode": 0, "next_cursor": "c2", "has_more": 0, "msg_list": msgs}

    async def download_media(self, media_id: str, fallback_ext: str = ".bin") -> tuple[bytes, str]:
        return b"\x89PNG\r\n\x1a\nSUPER_SECRET_SCREENSHOT_PIXELS", ".png"

    async def send_text_reply(self, open_kfid: str, external_userid: str, text: str) -> dict[str, Any]:
        self.replies.append(text)
        return {"errcode": 0}


async def test_zero_plaintext_on_disk_and_signed_delete_guard(tmp_path: Path) -> None:
    keys = generate_master_keypair()
    master_priv = keys["master_private_key"]
    attacker_keys = generate_master_keypair()

    cfg = Settings(
        wecom_corp_id="ww7b903d1515327a34",
        wecom_secret="sec",
        wecom_token="tok",
        wecom_aes_key="abcdefghijklmnopqrstuvwxyz0123456789ABCDEFG",
        allowed_open_kfids={"wk_personal"},
        bridge_api_token="bridge_tok",
        e2ee_public_key=keys["e2ee_public_key"],
        owner_sign_public_key=keys["owner_sign_public_key"],
        data_dir=tmp_path,
    )
    fake_kf = FakeKfClient()
    rt = RelayRuntime(cfg, kf_client=fake_kf)  # type: ignore[arg-type]

    secret_phrase = "绝密核心报价单_998877"
    fake_kf.queued_msgs = [
        {
            "msgid": "e1",
            "origin": 3,
            "external_userid": "wm_owner",
            "send_time": 1700010000,
            "msgtype": "merged_msg",
            "merged_msg": {
                "title": "私密讨论",
                "item": [
                    {
                        "send_time": 1700009990,
                        "msgtype": "text",
                        "sender_name": "神秘合伙人",
                        "msg_content": json.dumps({"msgtype": "text", "text": {"content": secret_phrase}}, ensure_ascii=False),
                    },
                    {
                        "send_time": 1700009995,
                        "msgtype": "image",
                        "sender_name": "神秘合伙人",
                        "msg_content": json.dumps({"msgtype": "image", "image": {"media_id": "img_sec"}}),
                    },
                ],
            },
        },
        {
            "msgid": "e2",
            "origin": 3,
            "external_userid": "wm_owner",
            "send_time": 1700010005,
            "msgtype": "text",
            "text": {"content": "第二段追加绝密备注"},
        },
    ]

    await rt.sync_kf_events("wk_personal", "tok")

    # 1. Verify raw SQLite DB file and media files on server disk contain ZERO plaintext!
    db_bytes = (tmp_path / "inbox.db").read_bytes()
    wal_path = tmp_path / "inbox.db-wal"
    if wal_path.is_file():
        db_bytes += wal_path.read_bytes()
    assert secret_phrase.encode("utf-8") not in db_bytes
    assert "神秘合伙人".encode("utf-8") not in db_bytes
    assert "第二段追加绝密备注".encode("utf-8") not in db_bytes

    saved_files = list((tmp_path / "media").iterdir())
    assert len(saved_files) == 1
    disk_img_bytes = saved_files[0].read_bytes()
    assert disk_img_bytes.startswith(MAGIC_BYTES)
    assert b"SUPER_SECRET_SCREENSHOT_PIXELS" not in disk_img_bytes
    assert b"\x89PNG" not in disk_img_bytes

    # 2. Verify client with master_private_key decrypts multi-chunk batch & media cleanly
    app = create_app(cfg, rt)
    client = TestClient(app)
    headers = {"Authorization": "Bearer bridge_tok"}
    batch = client.get("/api/batches/1?mark_read=false", headers=headers).json()["batch"]
    dec_md = _decrypt_multi_chunk_text(batch["markdown"], master_priv)
    dec_senders = _decrypt_senders(batch["senders"], master_priv)
    assert secret_phrase in dec_md
    assert "第二段追加绝密备注" in dec_md
    assert dec_senders == ["神秘合伙人", "我(补充)"]

    dl_blob = client.get(f"/api/media/{saved_files[0].name}", headers=headers).content
    assert unseal_bytes(dl_blob, master_priv) == b"\x89PNG\r\n\x1a\nSUPER_SECRET_SCREENSHOT_PIXELS"

    # 3. Verify deletion WITHOUT valid owner private-key signature is strictly blocked (403)!
    assert client.delete("/api/batches/1", headers=headers).status_code == 403
    ts = str(int(time.time()))
    forged_sig = sign_action(f"DELETE:1:{ts}", attacker_keys["master_private_key"])
    assert (
        client.delete(
            "/api/batches/1",
            headers={**headers, "X-Owner-Timestamp": ts, "X-Owner-Signature": forged_sig},
        ).status_code
        == 403
    )

    # 4. Verify deletion WITH valid owner Ed25519 signature succeeds!
    valid_sig = sign_action(f"DELETE:1:{ts}", master_priv)
    del_resp = client.delete(
        "/api/batches/1",
        headers={**headers, "X-Owner-Timestamp": ts, "X-Owner-Signature": valid_sig},
    )
    assert del_resp.status_code == 200
    assert not saved_files[0].exists()

    # 5. Verify remote wipe-all self-destruct requires valid owner Ed25519 signature
    assert client.post("/api/admin/wipe-all", headers=headers).status_code == 403
    wipe_sig = sign_action(f"WIPE_ALL:{ts}", master_priv)
    wipe_resp = client.post(
        "/api/admin/wipe-all",
        headers={**headers, "X-Owner-Timestamp": ts, "X-Owner-Signature": wipe_sig},
    )
    assert wipe_resp.status_code == 200
    assert wipe_resp.json()["status"] == "wiped"
