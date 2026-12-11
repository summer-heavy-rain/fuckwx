"""
Zero-trust asymmetric storage encryption & deletion guard (`X25519 + AES-256-GCM` & `Ed25519`).

- The cloud server ONLY stores `E2EE_PUBLIC_KEY` (X25519) and `OWNER_SIGN_PUBLIC_KEY` (Ed25519).
- Every incoming WeChat batch (text, sender list, and media files) is encrypted in RAM before
  touching SQLite or the filesystem. Even `root` on the server reading `.env` + `inbox.db` + `media/`
  cannot decrypt a single character or image pixel.
- Only the holder of the 32-byte `master_key` on the local machine can decrypt messages or sign
  administrative delete requests.
"""

from __future__ import annotations

import base64
import hashlib
import os

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.asymmetric.x25519 import (
    X25519PrivateKey,
    X25519PublicKey,
)
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

MAGIC_BYTES = b"FWX1"
TEXT_PREFIX = "ENCv1:"


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _b64d(txt: str) -> bytes:
    cleaned = txt.strip()
    pad = "=" * ((4 - len(cleaned) % 4) % 4)
    return base64.urlsafe_b64decode(cleaned + pad)


def generate_master_keypair() -> dict[str, str]:
    """Generate a single 32-byte master seed and derive X25519 + Ed25519 public keys."""
    master_seed = os.urandom(32)
    return derive_public_keys_from_master(_b64e(master_seed))


def derive_public_keys_from_master(master_seed_b64: str) -> dict[str, str]:
    seed = _b64d(master_seed_b64)
    if len(seed) != 32:
        raise ValueError("Master key seed must decode to 32 bytes")
    enc_seed = hashlib.sha256(b"fuckwx-x25519:" + seed).digest()
    sign_seed = hashlib.sha256(b"fuckwx-ed25519:" + seed).digest()

    x_priv = X25519PrivateKey.from_private_bytes(enc_seed)
    ed_priv = Ed25519PrivateKey.from_private_bytes(sign_seed)

    return {
        "master_private_key": _b64e(seed),
        "e2ee_public_key": _b64e(x_priv.public_key().public_bytes_raw()),
        "owner_sign_public_key": _b64e(ed_priv.public_key().public_bytes_raw()),
    }


def _derive_aes_key(shared_secret: bytes, nonce: bytes) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=nonce,
        info=b"fuckwx-e2ee-v1",
    ).derive(shared_secret)


def seal_bytes(plaintext: bytes, e2ee_public_key_b64: str) -> bytes:
    """Encrypt bytes using ephemeral X25519 ECDH + HKDF-SHA256 + AES-256-GCM."""
    recipient_pub = X25519PublicKey.from_public_bytes(_b64d(e2ee_public_key_b64))
    eph_priv = X25519PrivateKey.generate()
    eph_pub_raw = eph_priv.public_key().public_bytes_raw()
    nonce = os.urandom(12)

    shared = eph_priv.exchange(recipient_pub)
    aes_key = _derive_aes_key(shared, nonce)
    ct = AESGCM(aes_key).encrypt(nonce, plaintext, eph_pub_raw)
    return MAGIC_BYTES + eph_pub_raw + nonce + ct


def unseal_bytes(blob: bytes, master_private_key_b64: str) -> bytes:
    """Decrypt bytes sealed with `seal_bytes` using the local 32-byte master private key."""
    if not blob.startswith(MAGIC_BYTES):
        return blob
    if len(blob) < 4 + 32 + 12 + 16:
        raise ValueError("Truncated FWX1 encrypted blob")

    eph_pub_raw = blob[4:36]
    nonce = blob[36:48]
    ct = blob[48:]

    seed = _b64d(master_private_key_b64)
    enc_seed = hashlib.sha256(b"fuckwx-x25519:" + seed).digest()
    x_priv = X25519PrivateKey.from_private_bytes(enc_seed)
    eph_pub = X25519PublicKey.from_public_bytes(eph_pub_raw)

    shared = x_priv.exchange(eph_pub)
    aes_key = _derive_aes_key(shared, nonce)
    return AESGCM(aes_key).decrypt(nonce, ct, eph_pub_raw)


def seal_text(text: str, e2ee_public_key_b64: str) -> str:
    sealed = seal_bytes(text.encode("utf-8"), e2ee_public_key_b64)
    return TEXT_PREFIX + _b64e(sealed)


def unseal_text(value: str, master_private_key_b64: str) -> str:
    if not value.startswith(TEXT_PREFIX):
        return value
    if not master_private_key_b64:
        raise RuntimeError("Batch is E2EE-locked (`ENCv1:`), but local `master_private_key` is missing!")
    raw = _b64d(value[len(TEXT_PREFIX) :])
    return unseal_bytes(raw, master_private_key_b64).decode("utf-8")


def sign_action(action_payload: str, master_private_key_b64: str) -> str:
    seed = _b64d(master_private_key_b64)
    sign_seed = hashlib.sha256(b"fuckwx-ed25519:" + seed).digest()
    ed_priv = Ed25519PrivateKey.from_private_bytes(sign_seed)
    sig = ed_priv.sign(action_payload.encode("utf-8"))
    return _b64e(sig)


def verify_action_signature(action_payload: str, signature_b64: str, owner_sign_public_key_b64: str) -> bool:
    if not owner_sign_public_key_b64 or not signature_b64:
        return False
    try:
        ed_pub = Ed25519PublicKey.from_public_bytes(_b64d(owner_sign_public_key_b64))
        ed_pub.verify(_b64d(signature_b64), action_payload.encode("utf-8"))
        return True
    except Exception:
        return False
