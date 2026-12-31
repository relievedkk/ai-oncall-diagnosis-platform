"""Confidential OpenID Connect code flow with explicit trusted endpoints."""

import asyncio
import secrets
import time

import httpx
from authlib.integrations.httpx_client import AsyncOAuth2Client
from authlib.oidc.core import CodeIDToken
from fastapi import Request
from joserfc import jwt
from joserfc.jwk import KeySet, OctKey

from app.config import config
from app.core.credentials import secrets_equal

FLOW_COOKIE = "__Host-oncall_oidc"
FLOW_SECONDS = 300
CLIENT_AUTH_METHOD = "client_secret_basic"


def _client() -> AsyncOAuth2Client:
    return AsyncOAuth2Client(
        client_id=config.oidc_client_id,
        client_secret=config.oidc_client_secret,
        token_endpoint_auth_method=CLIENT_AUTH_METHOD,
        redirect_uri=config.oidc_redirect_uri,
        scope="openid",
        code_challenge_method="S256",
        timeout=5.0,
        follow_redirects=False,
        trust_env=False,
    )


def _flow_key() -> OctKey:
    return OctKey.import_key(config.oidc_flow_secret.encode("utf-8"))


async def begin() -> tuple[str, str]:
    """Pin the authorization request to a signed, short-lived HttpOnly browser cookie."""
    now = int(time.time())
    state, nonce, verifier = (secrets.token_urlsafe(48) for _ in range(3))
    async with _client() as client:
        url, _ = client.create_authorization_url(
            config.oidc_authorize_url, state=state, nonce=nonce, code_verifier=verifier
        )
    flow = jwt.encode(
        {"alg": "HS256"},
        {
            "state": state,
            "nonce": nonce,
            "verifier": verifier,
            "iss": config.oidc_redirect_uri,
            "aud": config.oidc_client_id,
            "iat": now,
            "exp": now + FLOW_SECONDS,
        },
        _flow_key(),
        algorithms=["HS256"],
    )
    return url, flow


def _flow(request: Request) -> dict:
    params = request.query_params
    if (
        "error" in params
        or len(params.getlist("state")) != 1
        or len(params.getlist("code")) != 1
        or not 1 <= len(params["code"]) <= 4096
        or len(params["state"]) != 64
        or ("iss" in params and params.getlist("iss") != [config.oidc_issuer])
    ):
        raise ValueError("Invalid authorization response")
    compact = request.cookies.get(FLOW_COOKIE, "")
    if not compact or len(compact) > 3000:
        raise ValueError("Missing flow")
    flow = jwt.decode(compact, _flow_key(), algorithms=["HS256"]).claims
    jwt.JWTClaimsRegistry(
        iss={"essential": True, "value": config.oidc_redirect_uri},
        aud={"essential": True, "value": config.oidc_client_id},
        iat={"essential": True},
        exp={"essential": True},
    ).validate(flow)
    if not secrets_equal(params["state"], flow["state"]):
        raise ValueError("Invalid flow")
    return flow


def _verified_subject(token: dict, jwks: dict, nonce: str) -> str:
    id_token = jwt.decode(token["id_token"], KeySet.import_key_set(jwks), algorithms=["RS256"])
    claims = CodeIDToken(
        id_token.claims,
        id_token.header,
        options={"iss": {"value": config.oidc_issuer}, "aud": {"value": config.oidc_client_id}},
        params={
            "nonce": nonce,
            "client_id": config.oidc_client_id,
            "access_token": token["access_token"],
        },
    )
    claims.validate(leeway=30)
    return claims["sub"]


async def authenticate(request: Request) -> str:
    flow = _flow(request)
    async with asyncio.timeout(10):
        async with _client() as client:
            token = await client.fetch_token(
                config.oidc_token_url,
                grant_type="authorization_code",
                code=request.query_params["code"],
                code_verifier=flow["verifier"],
            )
        # Use a separate client so no access token is sent to the key endpoint.
        async with httpx.AsyncClient(timeout=5, follow_redirects=False, trust_env=False) as public:
            response = await public.get(config.oidc_jwks_url)
            response.raise_for_status()
            return _verified_subject(token, response.json(), flow["nonce"])
