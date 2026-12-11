"""Environment-driven configuration (zero hardcoded company tie-in)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _load_dotenv_file(dotenv_path: Path) -> None:
    if not dotenv_path.is_file():
        return
    for raw_line in dotenv_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


def _parse_csv_set(raw: str) -> set[str]:
    return {item.strip() for item in raw.split(",") if item.strip()}


@dataclass
class Settings:
    wecom_corp_id: str = ""
    wecom_secret: str = ""
    wecom_token: str = ""
    wecom_aes_key: str = ""
    wecom_api_base: str = "https://qyapi.weixin.qq.com"

    allowed_open_kfids: set[str] = field(default_factory=set)
    allowed_external_userids: set[str] = field(default_factory=set)

    bridge_api_token: str = ""
    e2ee_public_key: str = ""
    owner_sign_public_key: str = ""
    batch_merge_window_seconds: int = 20
    enable_wechat_receipt: bool = True

    data_dir: Path = Path("./data")
    host: str = "127.0.0.1"
    port: int = 18019

    @classmethod
    def from_env(cls, dotenv_path: Path | None = None) -> "Settings":
        _load_dotenv_file(dotenv_path or Path(".env"))
        data_dir = Path(os.getenv("DATA_DIR", "./data")).resolve()
        return cls(
            wecom_corp_id=os.getenv("WECOM_CORP_ID", "").strip(),
            wecom_secret=os.getenv("WECOM_SECRET", "").strip(),
            wecom_token=os.getenv("WECOM_TOKEN", "").strip(),
            wecom_aes_key=os.getenv("WECOM_AES_KEY", "").strip(),
            wecom_api_base=os.getenv("WECOM_API_BASE", "https://qyapi.weixin.qq.com").rstrip("/"),
            allowed_open_kfids=_parse_csv_set(os.getenv("ALLOWED_OPEN_KFIDS", "")),
            allowed_external_userids=_parse_csv_set(os.getenv("ALLOWED_EXTERNAL_USERIDS", "")),
            bridge_api_token=os.getenv("BRIDGE_API_TOKEN", "").strip(),
            e2ee_public_key=os.getenv("E2EE_PUBLIC_KEY", "").strip(),
            owner_sign_public_key=os.getenv("OWNER_SIGN_PUBLIC_KEY", "").strip(),
            batch_merge_window_seconds=int(os.getenv("BATCH_MERGE_WINDOW_SECONDS", "20")),
            enable_wechat_receipt=os.getenv("ENABLE_WECHAT_RECEIPT", "true").lower() in ("1", "true", "yes", "on"),
            data_dir=data_dir,
            host=os.getenv("HOST", "127.0.0.1").strip(),
            port=int(os.getenv("PORT", "18019")),
        )
