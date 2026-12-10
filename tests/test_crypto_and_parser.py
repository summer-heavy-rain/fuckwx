from __future__ import annotations

import json

from server.parser import bind_downloaded_media, parse_kf_message
from server.wecom_crypto import (
    compute_signature,
    decrypt_payload,
    encrypt_payload,
    parse_callback_xml,
    verify_signature,
)


def test_wecom_crypto_roundtrip() -> None:
    aes_key = "abcdefghijklmnopqrstuvwxyz0123456789ABCDEFG"  # 43 chars
    token = "test_token_123"
    corp_id = "ww84be806dfc553f72"
    xml_plain = (
        "<xml>"
        "<ToUserName><![CDATA[ww84be806dfc553f72]]></ToUserName>"
        "<MsgType><![CDATA[event]]></MsgType>"
        "<Event><![CDATA[kf_msg_or_event]]></Event>"
        "<Token><![CDATA[ENC_TOKEN_ABC]]></Token>"
        "<OpenKfId><![CDATA[wk_demo_001]]></OpenKfId>"
        "</xml>"
    )
    encrypted = encrypt_payload(aes_key, xml_plain, corp_id)
    sig = compute_signature(token, "1700000000", "nonce99", encrypted)
    assert verify_signature(token, "1700000000", "nonce99", encrypted, sig)

    decrypted = decrypt_payload(aes_key, encrypted, expected_receive_id=corp_id)
    parsed = parse_callback_xml(decrypted)
    assert parsed["Event"] == "kf_msg_or_event"
    assert parsed["OpenKfId"] == "wk_demo_001"
    assert parsed["Token"] == "ENC_TOKEN_ABC"


def test_nested_merged_msg_parser() -> None:
    inner_merged = {
        "msgtype": "merged_msg",
        "merged_msg": {
            "title": "后端内部小群的聊天记录",
            "item": [
                {
                    "send_time": 1700000100,
                    "msgtype": "text",
                    "sender_name": "李工",
                    "msg_content": json.dumps(
                        {"msgtype": "text", "text": {"content": "金蝶物料字段 FSpecification 必须非空"}},
                        ensure_ascii=False,
                    ),
                }
            ],
        },
    }

    top_msg = {
        "msgid": "m_001",
        "origin": 3,
        "send_time": 1700000200,
        "msgtype": "merged_msg",
        "merged_msg": {
            "title": "产品与研发群的聊天记录",
            "item": [
                {
                    "send_time": 1700000150,
                    "msgtype": "text",
                    "sender_name": "老王",
                    "msg_content": json.dumps(
                        {"msgtype": "text", "text": {"content": "看下刚才的报错截图和内层记录"}},
                        ensure_ascii=False,
                    ),
                },
                {
                    "send_time": 1700000160,
                    "msgtype": "image",
                    "sender_name": "老王",
                    "msg_content": json.dumps(
                        {"msgtype": "image", "image": {"media_id": "MEDIA_IMG_888"}},
                        ensure_ascii=False,
                    ),
                },
                {
                    "send_time": 1700000170,
                    "msgtype": "merged_msg",
                    "sender_name": "老王",
                    "msg_content": json.dumps(inner_merged, ensure_ascii=False),
                },
            ],
        },
    }

    parsed = parse_kf_message(top_msg)
    assert parsed.message_count == 3
    assert parsed.senders == ["老王", "李工"]
    assert len(parsed.media_items) == 1
    assert parsed.media_items[0].media_id == "MEDIA_IMG_888"

    rendered = bind_downloaded_media("\n".join(parsed.lines), {"MEDIA_IMG_888": "1700_image_01.png"})
    assert "产品与研发群的聊天记录" in rendered
    assert "后端内部小群的聊天记录" in rendered
    assert "FSpecification 必须非空" in rendered
    assert "-> 1700_image_01.png" in rendered
