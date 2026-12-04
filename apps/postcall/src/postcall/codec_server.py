"""Codec server for the Temporal UI (D49): decrypts workflow payloads for a person looking at a
workflow, in their browser, without the Temporal server ever holding the key.

    make codec-server    # http://127.0.0.1:8888; the dev Temporal UI (:8233) is set to use it

The Temporal UI (and `temporal workflow show --codec-endpoint`) POSTs payloads to /decode and
/encode in protobuf JSON form and shows the result. The UI calls it from the browser, so it
answers CORS preflights for CODEC_CORS_ORIGINS only (default the dev UI, http://localhost:8233).

What it decrypts is the redacted crew input and the crew's result (never raw text, D37), still
PHI-adjacent, so:
- It needs the same TEMPORAL_PAYLOAD_KEY as the workers.
- CODEC_SERVER_TOKEN: callers send `Authorization: Bearer <token>`. Required in production
  (startup fails without one); on a developer machine (RINGLEADER_ENV=development) it may be
  empty, and the server then listens on 127.0.0.1 only.
"""

import hmac
import os
import sys
from collections.abc import Mapping
from typing import Annotated, Any

from cryptography.exceptions import InvalidTag
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from google.protobuf import json_format
from temporalio.api.common.v1 import Payloads

from postcall_models.codec import CodecConfigError, EncryptionCodec, codec_from_env, is_production

MIN_TOKEN = 32
DEFAULT_PORT = 8888
DEFAULT_ORIGINS = "http://localhost:8233"


def create_app(codec: EncryptionCodec, token: str, origins: list[str]) -> FastAPI:
    if token and len(token) < MIN_TOKEN:
        raise ValueError(f"CODEC_SERVER_TOKEN must be at least {MIN_TOKEN} characters")
    app = FastAPI(title="Ring Leader Temporal codec server", docs_url=None, redoc_url=None)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_methods=["POST"],
        allow_headers=["content-type", "x-namespace", "authorization"],
        allow_credentials=True,
    )

    def authorized(authorization: Annotated[str, Header()] = "") -> None:
        if not token:
            return
        given = authorization.removeprefix("Bearer ")
        if not hmac.compare_digest(given.encode(), token.encode()):
            raise HTTPException(401, "Missing or wrong codec server token.")

    async def payloads(request: Request) -> Payloads:
        try:
            return json_format.Parse(await request.body(), Payloads())
        except json_format.ParseError as e:
            raise HTTPException(400, 'Expected {"payloads": [...]} in protobuf JSON.') from e

    def reply(ps: list[Any]) -> dict[str, Any]:
        out: dict[str, Any] = json_format.MessageToDict(Payloads(payloads=ps))
        return out

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/decode", dependencies=[Depends(authorized)])
    async def decode(request: Request) -> dict[str, Any]:
        ps = (await payloads(request)).payloads
        try:
            return reply(await codec.decode(ps))
        except (ValueError, KeyError, InvalidTag) as e:  # unknown key id, wrong key, tampered
            raise HTTPException(422, "A payload could not be decrypted with this key.") from e

    @app.post("/encode", dependencies=[Depends(authorized)])
    async def encode(request: Request) -> dict[str, Any]:
        return reply(await codec.encode((await payloads(request)).payloads))

    return app


def main(env: Mapping[str, str] = os.environ) -> None:
    import uvicorn

    try:
        codec = codec_from_env(env)
    except CodecConfigError as e:
        sys.exit(f"codec server: {e}")
    token = env.get("CODEC_SERVER_TOKEN", "").strip()
    production = is_production(env)
    if production and not token:
        sys.exit("codec server: CODEC_SERVER_TOKEN is required in production")
    origins = [o.strip() for o in env.get("CODEC_CORS_ORIGINS", DEFAULT_ORIGINS).split(",")]
    # Without a token, only this machine may call it.
    host = env.get("HOST", "0.0.0.0") if token else "127.0.0.1"
    port = int(env.get("CODEC_SERVER_PORT", DEFAULT_PORT))
    uvicorn.run(create_app(codec, token, [o for o in origins if o]), host=host, port=port)


if __name__ == "__main__":
    main()
