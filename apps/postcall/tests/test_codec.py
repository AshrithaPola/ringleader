"""Temporal payload encryption (D49): the codec, its settings, the codec server, and startup
refusing to run without a key. The workflow end to end, encrypted, is in test_activities.py."""

import asyncio
import base64
import os

import pytest
from cryptography.exceptions import InvalidTag
from fastapi.testclient import TestClient
from google.protobuf import json_format
from temporalio.api.common.v1 import Payload, Payloads
from temporalio.converter import DefaultFailureConverterWithEncodedAttributes

from postcall import codec_server
from postcall_models.codec import (
    DEV_KEY,
    ENCODING,
    CodecConfigError,
    EncryptionCodec,
    codec_from_env,
    encrypted_data_converter,
)

KEY = base64.b64encode(os.urandom(32)).decode()
TOKEN = "codec-test-token-not-a-secret-0123456789"
TEXT = b'{"turns": [{"text": "[NAME] here, I would like to book a checkup."}]}'


def plain(data: bytes = TEXT) -> Payload:
    return Payload(metadata={"encoding": b"json/plain"}, data=data)


def codec(env: dict[str, str] | None = None) -> EncryptionCodec:
    return codec_from_env({"TEMPORAL_PAYLOAD_KEY": KEY, **(env or {})})


# -- the codec -------------------------------------------------------------------------------


def test_round_trip_and_nothing_readable_in_between() -> None:
    c = codec()
    [enc] = asyncio.run(c.encode([plain()]))
    assert enc.metadata["encoding"] == ENCODING and enc.metadata["encryption-key-id"] == b"k1"
    assert b"checkup" not in enc.SerializeToString() and b"json/plain" not in enc.data
    [dec] = asyncio.run(c.decode([enc]))
    assert dec == plain()


def test_a_fresh_nonce_every_time() -> None:
    c = codec()
    a, b = c.encrypt(plain()), c.encrypt(plain())
    assert a.data[:12] != b.data[:12] and a.data != b.data


def test_tampering_or_another_key_is_refused() -> None:
    enc = codec().encrypt(plain())
    flipped = Payload(metadata=enc.metadata, data=enc.data[:-1] + bytes([enc.data[-1] ^ 1]))
    with pytest.raises(InvalidTag):
        codec().decrypt(flipped)
    other = EncryptionCodec(key_id="k1", key=os.urandom(32))
    with pytest.raises(InvalidTag):
        other.decrypt(enc)


def test_the_key_id_is_authenticated() -> None:
    old = base64.b64encode(os.urandom(32)).decode()
    c = codec({"TEMPORAL_PAYLOAD_OLD_KEYS": f"k0:{old}"})
    enc = c.encrypt(plain())
    relabelled = Payload(metadata={"encoding": ENCODING, "encryption-key-id": b"k0"}, data=enc.data)
    with pytest.raises(InvalidTag):
        c.decrypt(relabelled)


def test_rotation_old_keys_decrypt_but_never_encrypt() -> None:
    old_b64 = base64.b64encode(os.urandom(32)).decode()
    before = codec_from_env({"TEMPORAL_PAYLOAD_KEY": old_b64, "TEMPORAL_PAYLOAD_KEY_ID": "k0"})
    written = before.encrypt(plain())
    after = codec({"TEMPORAL_PAYLOAD_KEY_ID": "k1", "TEMPORAL_PAYLOAD_OLD_KEYS": f"k0:{old_b64}"})
    assert after.decrypt(written) == plain()
    assert after.encrypt(plain()).metadata["encryption-key-id"] == b"k1"
    with pytest.raises(ValueError, match="unknown key 'k0'"):
        codec().decrypt(written)  # k0 dropped from the old keys


def test_unencrypted_payloads_pass_through_on_decode() -> None:
    # A history written before encryption was turned on can still be read.
    assert codec().decrypt(plain()) == plain()


def test_the_data_converter_encrypts_values_and_failures() -> None:
    conv = encrypted_data_converter({"TEMPORAL_PAYLOAD_KEY": KEY})
    assert conv.payload_codec is not None
    [p] = asyncio.run(conv.encode(["[NAME] here"]))
    assert p.metadata["encoding"] == ENCODING and b"NAME" not in p.data
    assert asyncio.run(conv.decode([p], [str])) == ["[NAME] here"]
    # Failure messages and stack traces are moved into an encoded (so encrypted) payload.
    assert isinstance(conv.failure_converter, DefaultFailureConverterWithEncodedAttributes)


# -- settings --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("env", "error"),
    [
        ({}, "TEMPORAL_PAYLOAD_KEY is not set"),
        ({"TEMPORAL_PAYLOAD_KEY": "  "}, "TEMPORAL_PAYLOAD_KEY is not set"),
        ({"TEMPORAL_PAYLOAD_KEY": DEV_KEY}, "public development key"),
        ({"TEMPORAL_PAYLOAD_KEY": DEV_KEY, "RINGLEADER_ENV": "production"}, "public development"),
        ({"TEMPORAL_PAYLOAD_KEY": "not base64!"}, "not valid base64"),
        ({"TEMPORAL_PAYLOAD_KEY": base64.b64encode(b"short").decode()}, "must be 32 bytes"),
        ({"TEMPORAL_PAYLOAD_KEY": KEY, "TEMPORAL_PAYLOAD_OLD_KEYS": "nocolon"}, "id:base64"),
        (
            {"TEMPORAL_PAYLOAD_KEY": KEY, "TEMPORAL_PAYLOAD_OLD_KEYS": f"k1:{KEY}"},
            "is the current key's id",
        ),
    ],
    ids=[
        "missing",
        "blank",
        "dev-key-default-env",
        "dev-key-prod",
        "base64",
        "length",
        "old-format",
        "old-is-current",
    ],
)
def test_bad_settings_fail_at_startup(env: dict[str, str], error: str) -> None:
    with pytest.raises(CodecConfigError, match=error):
        codec_from_env(env)


def test_the_dev_key_works_only_in_development() -> None:
    c = codec_from_env({"TEMPORAL_PAYLOAD_KEY": DEV_KEY, "RINGLEADER_ENV": "development"})
    assert c.decrypt(c.encrypt(plain())) == plain()


def test_env_example_ships_the_dev_key_for_development_only() -> None:
    from pathlib import Path

    lines = (Path(__file__).parents[3] / ".env.example").read_text().splitlines()
    assert f"TEMPORAL_PAYLOAD_KEY={DEV_KEY}" in lines and "RINGLEADER_ENV=development" in lines


# -- startup ----------------------------------------------------------------------------------


def test_the_post_call_worker_refuses_to_start_without_a_key() -> None:
    from postcall import worker

    with pytest.raises(SystemExit, match="TEMPORAL_PAYLOAD_KEY is not set"):
        asyncio.run(worker.main({"DATABASE_URL": "postgresql://unused"}))


def test_the_voice_runtime_refuses_to_start_without_a_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from voice_runtime import server

    for k in ("TEMPORAL_PAYLOAD_KEY", "RINGLEADER_ENV"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("TEMPORAL_ADDRESS", "localhost:7233")
    monkeypatch.setenv("TOOL_GATEWAY_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("TOOL_GATEWAY_TOKEN", "unused-token-for-a-startup-test-0123456789")
    monkeypatch.setattr(server, "load_dotenv", lambda *a, **k: None)
    monkeypatch.setattr(server, "require", lambda *a, **k: None)
    with pytest.raises(SystemExit, match="TEMPORAL_PAYLOAD_KEY is not set"):
        server.main(["--browser"])


def test_codec_server_refuses_to_start_in_production_without_a_token() -> None:
    with pytest.raises(SystemExit, match="CODEC_SERVER_TOKEN is required"):
        codec_server.main({"TEMPORAL_PAYLOAD_KEY": KEY})
    with pytest.raises(SystemExit, match="TEMPORAL_PAYLOAD_KEY is not set"):
        codec_server.main({"CODEC_SERVER_TOKEN": TOKEN})


# -- the codec server for the Temporal UI -----------------------------------------------------


def client(token: str = TOKEN) -> TestClient:
    return TestClient(codec_server.create_app(codec(), token, ["http://localhost:8233"]))


def body(*ps: Payload) -> str:
    return json_format.MessageToJson(Payloads(payloads=list(ps)))


def parse(text: str) -> list[Payload]:
    return list(json_format.Parse(text, Payloads()).payloads)


AUTH = {"Authorization": f"Bearer {TOKEN}"}


def test_decode_shows_the_ui_what_the_workflow_stored() -> None:
    enc = codec().encrypt(plain())
    r = client().post("/decode", content=body(enc), headers=AUTH)
    assert r.status_code == 200
    assert parse(r.text) == [plain()]


def test_encode_then_decode() -> None:
    c = client()
    enc = parse(c.post("/encode", content=body(plain()), headers=AUTH).text)
    assert enc[0].metadata["encoding"] == ENCODING
    assert parse(c.post("/decode", content=body(*enc), headers=AUTH).text) == [plain()]


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"}])
def test_the_codec_server_needs_its_token(headers: dict[str, str]) -> None:
    enc = codec().encrypt(plain())
    for path in ("/decode", "/encode"):
        assert client().post(path, content=body(enc), headers=headers).status_code == 401


def test_a_payload_from_another_key_is_a_clear_error_not_a_crash() -> None:
    other = EncryptionCodec(key_id="k1", key=os.urandom(32)).encrypt(plain())
    r = client().post("/decode", content=body(other), headers=AUTH)
    assert r.status_code == 422 and "checkup" not in r.text


def test_garbage_is_a_400() -> None:
    assert client().post("/decode", content="nope", headers=AUTH).status_code == 400


def test_cors_answers_the_temporal_ui_only() -> None:
    preflight = {
        "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "content-type,x-namespace,authorization",
    }
    ok = client().options("/decode", headers={**preflight, "Origin": "http://localhost:8233"})
    assert ok.status_code == 200
    assert ok.headers["access-control-allow-origin"] == "http://localhost:8233"
    bad = client().options("/decode", headers={**preflight, "Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in bad.headers


def test_a_short_token_is_refused() -> None:
    with pytest.raises(ValueError, match="at least 32"):
        codec_server.create_app(codec(), "short", [])
