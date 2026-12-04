"""有范围的准/禁见证及其离线验签。

裁判（棋社）持签名密钥，对**单个候选复现局面**出具见证；见证绑定
练习题族与获准根局面，离开馆后只能在该范围内使用。演示用 HMAC-SHA256
（标准库即可）；生产部署应换成非对称签名（如 Ed25519），让收件席只持
公钥，无法自行伪造见证。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import time
from dataclasses import dataclass, field
from typing import Optional

ALLOWED = "allowed"
FORBIDDEN = "forbidden"
VERDICTS = (ALLOWED, FORBIDDEN)


class AttestationError(Exception):
    """见证缺失、越界或验签失败。"""


@dataclass(frozen=True)
class Attestation:
    """一条有范围的准/禁见证。"""

    family_id: str           # 教练离馆前宣布的练习题族
    root_id: str             # 获准根局面指纹（范围上界）
    subject_id: str          # 被查询的候选复现局面指纹
    verdict: str             # ALLOWED / FORBIDDEN
    issued_at: int
    nonce: str
    record_label: Optional[str] = None   # 私谱代号，不携带私史内容
    published_captures: Optional[dict] = None  # 仅合同允许公布的提子数
    tag: str = ""

    def _signing_body(self) -> bytes:
        payload = {
            "family_id": self.family_id,
            "root_id": self.root_id,
            "subject_id": self.subject_id,
            "verdict": self.verdict,
            "issued_at": self.issued_at,
            "nonce": self.nonce,
            "record_label": self.record_label,
            "published_captures": self.published_captures,
        }
        return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")

    def sign(self, key: bytes) -> "Attestation":
        tag = hmac.new(key, self._signing_body(), hashlib.sha256).hexdigest()
        return Attestation(
            family_id=self.family_id,
            root_id=self.root_id,
            subject_id=self.subject_id,
            verdict=self.verdict,
            issued_at=self.issued_at,
            nonce=self.nonce,
            record_label=self.record_label,
            published_captures=self.published_captures,
            tag=tag,
        )

    def verify(self, key: bytes) -> None:
        expected = hmac.new(key, self._signing_body(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, self.tag):
            raise AttestationError(
                f"见证验签失败：family={self.family_id} root={self.root_id[:12]} "
                f"subject={self.subject_id[:12]}"
            )

    def to_dict(self) -> dict:
        return {
            "family_id": self.family_id,
            "root_id": self.root_id,
            "subject_id": self.subject_id,
            "verdict": self.verdict,
            "issued_at": self.issued_at,
            "nonce": self.nonce,
            "record_label": self.record_label,
            "published_captures": self.published_captures,
            "tag": self.tag,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Attestation":
        return cls(
            family_id=data["family_id"],
            root_id=data["root_id"],
            subject_id=data["subject_id"],
            verdict=data["verdict"],
            issued_at=data["issued_at"],
            nonce=data["nonce"],
            record_label=data.get("record_label"),
            published_captures=data.get("published_captures"),
            tag=data.get("tag", ""),
        )


def fresh_nonce() -> str:
    return hashlib.sha1(f"{time.time_ns()}".encode()).hexdigest()[:16]
