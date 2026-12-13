"""Use the owner's ChatGPT plan instead of an API key: OpenAI's "Sign in with ChatGPT" flow for locally hosted apps (preview).

https://developers.openai.com/siwc/token-sharing-open-source
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import secrets
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

try:  # whichever the installed openai package brought: no dependency of our own
    import httpx2 as httpx
except ImportError:
    import httpx

from .providers import ProviderError

logger = logging.getLogger(__name__)

TOKEN_FILE = ".state/chatgpt.json"
ISSUER = "https://auth.openai.com"
AUTHORIZE_URL = f"{ISSUER}/api/accounts/authorize"
TOKEN_URL = f"{ISSUER}/api/accounts/oauth/token"
API = "https://api.openai.com/v1"
PLAN_SCOPE = "chatgpt.tokens.use.direct"
SCOPES = f"openid profile email offline_access resource.invoke {PLAN_SCOPE}"
PORT = 1455  # the callback must be on 127.0.0.1; deploy the sign-in to the Pi through `ssh -L`
SIGN_IN_AGAIN = "sign in again with scripts/chatgpt-login.sh"


def _claims(id_token: str) -> dict:
    """The ID token comes straight from OpenAI's token endpoint over TLS, which OpenID Connect (3.1.3.7) accepts in place of
    checking its signature; the claims are still checked."""
    try:
        payload = id_token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (IndexError, ValueError):
        raise ProviderError("OpenAI returned an unreadable ID token") from None


class ChatGPTPlan:
    def __init__(self, path: str | Path = TOKEN_FILE, post: Callable = httpx.post, get: Callable = httpx.get) -> None:
        self.path = Path(path)
        self._post, self._get = post, get
        self._lock = threading.Lock()

    # --- storage ---

    def _load(self) -> dict:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _save(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(self.path.name + ".tmp")
        temporary.touch(mode=0o600)
        temporary.write_text(json.dumps(data), encoding="utf-8")
        os.replace(temporary, self.path)

    @contextmanager
    def _exclusive(self):
        """One refresh at a time, also between processes: the refresh token changes at each use."""
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path.with_name(self.path.name + ".lock"), "w") as lock:
                try:
                    import fcntl
                    fcntl.flock(lock, fcntl.LOCK_EX)
                except ImportError:  # Windows
                    pass
                yield

    def signed_in(self) -> bool:
        data = self._load()
        return bool(data.get("refresh_token")) and PLAN_SCOPE in str(data.get("scope", "")).split()

    def account(self) -> str:
        """Changes when another account signs in, or on sign-out."""
        return str(self._load().get("subject", "")) if self.signed_in() else ""

    def models(self) -> list[str]:
        return list(self._load().get("models", []))

    # --- tokens ---

    def _token_request(self, fields: dict) -> dict:
        try:
            reply = self._post(TOKEN_URL, data={**fields, "resource": API}, timeout=20)
        except httpx.HTTPError as error:
            raise ProviderError("Cannot reach OpenAI to sign in (network)") from error
        if reply.status_code != 200:
            try:
                error = reply.json().get("error")
            except ValueError:
                error = None
            code = error.get("code") if isinstance(error, dict) else error
            raise ProviderError(f"ChatGPT sign-in refused ({code or reply.status_code}): {SIGN_IN_AGAIN}")
        return reply.json()

    def access_token(self) -> str:
        with self._exclusive():
            data = self._load()
            if not data.get("refresh_token"):
                raise ProviderError(f"not signed in with ChatGPT: {SIGN_IN_AGAIN}")
            if data.get("expires_at", 0) - time.time() > 120:
                return data["access_token"]
            fresh = self._token_request({"grant_type": "refresh_token", "client_id": data["client_id"], "refresh_token": data["refresh_token"]})
            data.update(
                access_token=fresh["access_token"], refresh_token=fresh.get("refresh_token", data["refresh_token"]),
                expires_at=time.time() + int(fresh.get("expires_in", 3600)), scope=fresh.get("scope", data.get("scope", "")),
            )
            self._save(data)
            return data["access_token"]

    # --- sign in and out ---

    def begin(self, port: int = PORT) -> tuple[str, dict]:
        """The address the owner opens in a browser, and what is needed to check the answer."""
        data = self._load()
        if "host_id" not in data:
            data["host_id"] = f"urn:uuid:{uuid.uuid4()}"
            self._save(data)
        attempt = {
            "state": secrets.token_urlsafe(24), "nonce": secrets.token_urlsafe(24), "verifier": secrets.token_urlsafe(64),
            "redirect_uri": f"http://127.0.0.1:{port}/auth/callback",
        }
        challenge = base64.urlsafe_b64encode(hashlib.sha256(attempt["verifier"].encode()).digest()).decode().rstrip("=")
        query = {
            "client_id": data.get("client_id") or "dynamic_agent_client", "ext_agent_host_id": data["host_id"], "response_type": "code",
            "redirect_uri": attempt["redirect_uri"], "scope": SCOPES, "resource": API, "state": attempt["state"], "nonce": attempt["nonce"],
            "code_challenge_method": "S256", "code_challenge": challenge,
        }
        if not data.get("client_id"):
            query["agent_name_hint"] = "Pi-Con"
        return f"{AUTHORIZE_URL}?{urlencode(query)}", attempt

    def complete(self, attempt: dict, callback: dict[str, str]) -> None:
        if callback.get("state") != attempt["state"]:
            raise ProviderError("the sign-in answer does not match this attempt: start again")
        if callback.get("error"):
            raise ProviderError(f"sign-in refused: {callback['error']}")
        data = self._load()
        saved, issued = data.get("client_id"), callback.get("client_id")
        client_id = saved or issued
        if not client_id or client_id == "dynamic_agent_client" or (saved and issued and saved != issued) or not callback.get("code"):
            raise ProviderError("OpenAI's sign-in answer is incomplete: start again")
        tokens = self._token_request({
            "grant_type": "authorization_code", "client_id": client_id, "code": callback["code"],
            "code_verifier": attempt["verifier"], "redirect_uri": attempt["redirect_uri"],
        })
        claims = _claims(tokens.get("id_token", ""))
        audience = claims.get("aud")
        if (claims.get("iss") != ISSUER or client_id not in (audience if isinstance(audience, list) else [audience])
                or claims.get("exp", 0) < time.time() or claims.get("nonce") != attempt["nonce"]):
            raise ProviderError("OpenAI's ID token does not match this sign-in")
        if PLAN_SCOPE not in str(tokens.get("scope", "")).split():
            raise ProviderError("you signed in but did not allow this app to use your ChatGPT plan: run the sign-in again and allow it")
        data.update(
            client_id=client_id, access_token=tokens["access_token"], refresh_token=tokens["refresh_token"],
            expires_at=time.time() + int(tokens.get("expires_in", 3600)), scope=tokens["scope"], subject=claims.get("sub", ""),
        )
        self._save(data)

    def fetch_models(self) -> list[str]:
        """The models this account may use with its plan."""
        try:
            reply = self._get(f"{API}/models", headers={"Authorization": f"Bearer {self.access_token()}"}, timeout=20)
            reply.raise_for_status()
            listed = reply.json()
        except (httpx.HTTPError, ValueError) as error:
            raise ProviderError(f"cannot list the models of your plan: {error}") from error
        entries = listed.get("models") or listed.get("data") or []
        names = [m.get("slug") or m.get("id") for m in entries if m.get("visibility") == "list"]
        with self._exclusive():
            self._save({**self._load(), "models": [n for n in names if n]})
        return self.models()

    def sign_out(self) -> None:
        with self._exclusive():
            data = self._load()
            if data.get("refresh_token"):
                try:
                    endpoint = self._get(f"{ISSUER}/.well-known/openid-configuration", timeout=20).json()["revocation_endpoint"]
                    self._post(endpoint, data={"token": data["refresh_token"], "token_type_hint": "refresh_token", "client_id": data["client_id"]}, timeout=20)
                except (httpx.HTTPError, ValueError, KeyError):
                    logger.warning("Could not revoke the token at OpenAI: also remove Pi-Con in your ChatGPT settings")
            self._save({key: data[key] for key in ("host_id", "client_id") if key in data})

    def login(self, port: int = PORT, timeout: float = 600.0, show: Callable[[str], None] = print) -> None:
        url, attempt = self.begin(port)
        answer: dict[str, str] = {}

        class Callback(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 (stdlib naming)
                parts = urlsplit(self.path)
                query = {k: v[0] for k, v in parse_qs(parts.query).items()}
                ours = parts.path == "/auth/callback" and query.get("state") == attempt["state"]
                if ours:
                    answer.update(query)
                self.send_response(200 if ours else 404)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.end_headers()
                self.wfile.write("Pi-Con a reçu la réponse : retournez au terminal.".encode() if ours else b"not found")

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - the address holds the code
                pass

        with HTTPServer(("127.0.0.1", port), Callback) as server:
            server.timeout = 1
            show(f"\nOpen this address in your browser and sign in with ChatGPT:\n\n{url}\n")
            deadline = time.monotonic() + timeout
            while not answer and time.monotonic() < deadline:
                server.handle_request()
        if not answer:
            raise ProviderError("no sign-in received in time")
        self.complete(attempt, answer)
