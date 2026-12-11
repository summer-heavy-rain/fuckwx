"""WeCom WXBizMsgCrypt implementation using `cryptography` (supports kf_msg_or_event)."""

from __future__ import annotations

import base64
import hashlib
import os
import struct
import xml.etree.ElementTree as ET

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes


def _pkcs7_pad(data: bytes, block_size: int = 32) -> bytes:
    pad_len = block_size - (len(data) % block_size)
    return data + bytes([pad_len] * pad_len)


def _pkcs7_unpad(data: bytes) -> bytes:
    if not data:
        raise ValueError("Empty decrypted payload")
    pad_len = data[-1]
    if pad_len < 1 or pad_len > 32:
        raise ValueError(f"Invalid PKCS#7 padding length: {pad_len}")
    return data[:-pad_len]


def _derive_aes_key(encoding_aes_key: str) -> bytes:
    cleaned = encoding_aes_key.strip()
    if len(cleaned) != 43:
        raise ValueError("EncodingAESKey must be 43 characters")
    return base64.b64decode(cleaned + "=")


def compute_signature(token: str, timestamp: str, nonce: str, encrypted: str) -> str:
    parts = sorted([token, timestamp, nonce, encrypted])
    return hashlib.sha1("".join(parts).encode("utf-8")).hexdigest()


def verify_signature(token: str, timestamp: str, nonce: str, encrypted: str, expected_sig: str) -> bool:
    actual = compute_signature(token, timestamp, nonce, encrypted)
    return actual == expected_sig


def decrypt_payload(encoding_aes_key: str, encrypted_b64: str, expected_receive_id: str | None = None) -> str:
    aes_key = _derive_aes_key(encoding_aes_key)
    iv = aes_key[:16]
    cipher = Cipher(algorithms.AES(aes_key), modes.CBC(iv))
    decryptor = cipher.decryptor()
    raw_padded = decryptor.update(base64.b64decode(encrypted_b64)) + decryptor.finalize()
    plain = _pkcs7_unpad(raw_padded)

    msg_len = struct.unpack("!I", plain[16:20])[0]
    msg_bytes = plain[20 : 20 + msg_len]
    receive_id = plain[20 + msg_len :].decode("utf-8")
    allowed_ids = {x.strip() for x in (expected_receive_id or "").split(",") if x.strip()}
    if allowed_ids and receive_id not in allowed_ids:
        raise ValueError(f"ReceiveId mismatch: expected {allowed_ids}, got {receive_id}")
    return msg_bytes.decode("utf-8")


def encrypt_payload(encoding_aes_key: str, plaintext: str, receive_id: str) -> str:
    aes_key = _derive_aes_key(encoding_aes_key)
    iv = aes_key[:16]
    random_16 = os.urandom(16)
    msg_bytes = plaintext.encode("utf-8")
    rid_bytes = receive_id.encode("utf-8")
    raw = random_16 + struct.pack("!I", len(msg_bytes)) + msg_bytes + rid_bytes
    padded = _pkcs7_pad(raw, 32)
    cipher = Cipher(algorithms.AES(aes_key), modes.CBC(iv))
    encryptor = cipher.encryptor()
    encrypted = encryptor.update(padded) + encryptor.finalize()
    return base64.b64encode(encrypted).decode("utf-8")


def extract_encrypted_tag(xml_body: str) -> str:
    root = ET.fromstring(xml_body)
    enc = root.findtext("Encrypt")
    if not enc:
        raise ValueError("Missing <Encrypt> tag in callback XML")
    return enc.strip()


def parse_callback_xml(xml_text: str) -> dict[str, str]:
    root = ET.fromstring(xml_text)
    parsed: dict[str, str] = {}
    for child in root:
        if child.text is not None:
            parsed[child.tag] = child.text.strip()
    return parsed
