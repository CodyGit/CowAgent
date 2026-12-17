# date: 2026-12-16 22:06
# author: cody
# description: 流程锁定参数的本机加密存储与解密

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
from typing import Any, Dict


class FlowCryptoError(ValueError):
    pass


def _key() -> bytes:
    try:
        from agent.guest.store import secret_key

        return secret_key()
    except Exception as e:
        raise FlowCryptoError(f"无法读取流程加密密钥: {e}") from e


def _keystream(key: bytes, nonce: bytes, length: int) -> bytes:
    chunks = []
    counter = 0
    while sum(len(c) for c in chunks) < length:
        chunks.append(hmac.new(key, nonce + counter.to_bytes(4, "big"), hashlib.sha256).digest())
        counter += 1
    return b"".join(chunks)[:length]


def encrypt_params(params: Dict[str, Any]) -> str:
    raw = json.dumps(params, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    key = _key()
    nonce = os.urandom(16)
    stream = _keystream(key, nonce, len(raw))
    cipher = bytes(a ^ b for a, b in zip(raw, stream))
    tag = hmac.new(key, nonce + cipher, hashlib.sha256).digest()
    return "v1:" + base64.urlsafe_b64encode(nonce + tag + cipher).decode("ascii")


def decrypt_params(token: str) -> Dict[str, Any]:
    value = str(token or "")
    if not value:
        return {}
    if not value.startswith("v1:"):
        raise FlowCryptoError("不支持的参数密文格式")
    try:
        blob = base64.urlsafe_b64decode(value[3:].encode("ascii"))
    except Exception as e:
        raise FlowCryptoError("参数密文损坏") from e
    if len(blob) < 48:
        raise FlowCryptoError("参数密文损坏")
    nonce, tag, cipher = blob[:16], blob[16:48], blob[48:]
    key = _key()
    expected = hmac.new(key, nonce + cipher, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, expected):
        raise FlowCryptoError("参数密文校验失败")
    stream = _keystream(key, nonce, len(cipher))
    raw = bytes(a ^ b for a, b in zip(cipher, stream))
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception as e:
        raise FlowCryptoError("参数明文解析失败") from e
    return data if isinstance(data, dict) else {}
