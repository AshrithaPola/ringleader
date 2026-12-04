"""Temporal payload encryption (D49): every workflow input, output and failure message is
AES-256-GCM encrypted before it leaves the process, so Temporal's history never holds readable
transcript text.

Used by every Temporal client: the voice runtime (starts workflows), the post-call worker and
the crew's worker (D34). All three must share the key. Install with the `temporal` extra.

Settings:
    TEMPORAL_PAYLOAD_KEY        base64 of 32 random bytes (openssl rand -base64 32). Required.
    TEMPORAL_PAYLOAD_KEY_ID     a name for that key, stored with each payload (default "k1").
    TEMPORAL_PAYLOAD_OLD_KEYS   keys being rotated out, "id:base64,id:base64": still decrypt,
                                never encrypt.
    RINGLEADER_ENV              "development" allows the dev key from .env.example. Anything
                                else, or unset, is production: a missing key, or the dev key,
                                stops the process at startup.
"""

import base64
import binascii
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Final

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from temporalio.api.common.v1 import Payload
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.converter import (
    DataConverter,
    DefaultFailureConverterWithEncodedAttributes,
    PayloadCodec,
)

ENCODING: Final = b"binary/encrypted"
KEY_SETTING: Final = "TEMPORAL_PAYLOAD_KEY"
KEY_ID_SETTING: Final = "TEMPORAL_PAYLOAD_KEY_ID"
OLD_KEYS_SETTING: Final = "TEMPORAL_PAYLOAD_OLD_KEYS"
ENV_SETTING: Final = "RINGLEADER_ENV"
# In .env.example on purpose, so `make up` works with no setup. Public, so refused in production.
DEV_KEY: Final = "cmluZ2xlYWRlci1sb2NhbC1kZXYta2V5LW5vdC1zZWM="
_NONCE: Final = 12


class CodecConfigError(RuntimeError):
    pass


def _key(name: str, b64: str) -> bytes:
    try:
        raw = base64.b64decode(b64, validate=True)
    except binascii.Error as e:
        raise CodecConfigError(f"{name}: not valid base64") from e
    if len(raw) != 32:
        raise CodecConfigError(f"{name}: must be 32 bytes (AES-256), got {len(raw)}")
    return raw


@dataclass(frozen=True)
class EncryptionCodec(PayloadCodec):
    """AES-GCM per payload: a fresh 12-byte nonce, the key id in the payload's metadata, and
    the original payload (metadata and data) as the encrypted body. A payload that isn't ours
    (no encryption marker) is passed through on decode, so a history written before
    encryption was turned on can still be read."""

    key_id: str
    key: bytes
    old_keys: Mapping[str, bytes] = field(default_factory=dict)

    def _cipher(self, key_id: str) -> AESGCM:
        key = self.key if key_id == self.key_id else self.old_keys.get(key_id)
        if key is None:
            raise ValueError(f"payload encrypted with unknown key {key_id!r}")
        return AESGCM(key)

    async def encode(self, payloads: Sequence[Payload]) -> list[Payload]:
        return [self.encrypt(p) for p in payloads]

    async def decode(self, payloads: Sequence[Payload]) -> list[Payload]:
        return [self.decrypt(p) for p in payloads]

    def encrypt(self, p: Payload) -> Payload:
        nonce = os.urandom(_NONCE)
        body = AESGCM(self.key).encrypt(nonce, p.SerializeToString(), self.key_id.encode())
        return Payload(
            metadata={"encoding": ENCODING, "encryption-key-id": self.key_id.encode()},
            data=nonce + body,
        )

    def decrypt(self, p: Payload) -> Payload:
        if p.metadata.get("encoding") != ENCODING:
            return p
        key_id = p.metadata["encryption-key-id"].decode()
        nonce, body = p.data[:_NONCE], p.data[_NONCE:]
        out = Payload()
        # The key id is authenticated too: a payload relabelled with another key fails here.
        out.ParseFromString(self._cipher(key_id).decrypt(nonce, body, key_id.encode()))
        return out


def is_production(env: Mapping[str, str]) -> bool:
    return env.get(ENV_SETTING, "production").strip().lower() != "development"


def codec_from_env(env: Mapping[str, str] = os.environ) -> EncryptionCodec:
    """The codec, or CodecConfigError explaining what to set. Called at startup."""
    b64 = (env.get(KEY_SETTING) or "").strip()
    if not b64:
        raise CodecConfigError(
            f"{KEY_SETTING} is not set: Temporal payloads must be encrypted. Generate one with"
            " `openssl rand -base64 32` (the same key on every worker and the voice runtime)."
        )
    if b64 == DEV_KEY and is_production(env):
        raise CodecConfigError(
            f"{KEY_SETTING} is the public development key from .env.example. Set a real key, or"
            f" {ENV_SETTING}=development on a developer machine."
        )
    old: dict[str, bytes] = {}
    for item in filter(None, (s.strip() for s in env.get(OLD_KEYS_SETTING, "").split(","))):
        kid, sep, k = item.partition(":")
        if not sep or not kid:
            raise CodecConfigError(f"{OLD_KEYS_SETTING}: expected id:base64, got {item[:8]}...")
        old[kid] = _key(f"{OLD_KEYS_SETTING} ({kid})", k)
    key_id = (env.get(KEY_ID_SETTING) or "k1").strip()
    if key_id in old:
        raise CodecConfigError(f"{OLD_KEYS_SETTING}: {key_id!r} is the current key's id")
    return EncryptionCodec(key_id=key_id, key=_key(KEY_SETTING, b64), old_keys=old)


def data_converter(codec: PayloadCodec) -> DataConverter:
    """Pydantic payloads (D37), encrypted, with failure messages and stack traces encrypted
    too (an exception message could quote text)."""
    return DataConverter(
        payload_converter_class=pydantic_data_converter.payload_converter_class,
        payload_codec=codec,
        failure_converter_class=DefaultFailureConverterWithEncodedAttributes,
    )


def encrypted_data_converter(env: Mapping[str, str] = os.environ) -> DataConverter:
    return data_converter(codec_from_env(env))


__all__ = [
    "DEV_KEY",
    "CodecConfigError",
    "EncryptionCodec",
    "codec_from_env",
    "data_converter",
    "encrypted_data_converter",
    "is_production",
]
