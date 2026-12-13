import base64
import json
import stat
import time
from types import SimpleNamespace as NS
from urllib.parse import parse_qs, urlsplit

import pytest

from pi_con.ai.chatgpt import ISSUER, PLAN_SCOPE, ChatGPTPlan
from pi_con.ai.conversation import make_provider
from pi_con.ai.providers import ProviderError
from pi_con.ai.state import AiState
from pi_con.events import EventBus
from pi_con.secrets import SecretStore


def reply(body, status=200):
    return NS(status_code=status, json=lambda: body, raise_for_status=lambda: None)


def id_token(**claims):
    return "x." + base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=") + ".y"


class OpenAI:
    def __init__(self):
        self.sent, self.nonce, self.scope = [], "", f"openid {PLAN_SCOPE}"

    def post(self, url, data, timeout):
        self.sent.append(data)
        number = len(self.sent)
        return reply({
            "access_token": f"access-{number}", "refresh_token": f"refresh-{number}", "expires_in": 3600, "scope": self.scope,
            "id_token": id_token(iss=ISSUER, aud="oaiapp_1", exp=time.time() + 60, nonce=self.nonce, sub="me"),
        })

    def get(self, url, headers=None, timeout=0):
        return reply({"models": [{"slug": "gpt-plan", "visibility": "list"}, {"slug": "hidden", "visibility": "hide"}]})


def sign_in(plan, server, **changes):
    url, attempt = plan.begin()
    query = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
    server.nonce = attempt["nonce"]
    plan.complete(attempt, {"state": attempt["state"], "code": "c", "client_id": "oaiapp_1", **changes})
    return query


def test_sign_in_stores_private_tokens_and_reuses_the_client_id(tmp_path):
    server = OpenAI()
    plan = ChatGPTPlan(tmp_path / "chatgpt.json", post=server.post, get=server.get)
    first = sign_in(plan, server)
    assert first["client_id"] == "dynamic_agent_client" and first["agent_name_hint"] == "Pi-Con"
    assert first["redirect_uri"].startswith("http://127.0.0.1:") and PLAN_SCOPE in first["scope"]
    assert plan.signed_in() and plan.fetch_models() == ["gpt-plan"]
    assert stat.S_IMODE(plan.path.stat().st_mode) == 0o600
    second = sign_in(plan, server)
    assert second["client_id"] == "oaiapp_1" and "agent_name_hint" not in second
    assert second["ext_agent_host_id"] == first["ext_agent_host_id"]


def test_expired_access_token_is_refreshed_and_the_refresh_token_replaced(tmp_path):
    server = OpenAI()
    plan = ChatGPTPlan(tmp_path / "chatgpt.json", post=server.post, get=server.get)
    sign_in(plan, server)
    assert plan.access_token() == "access-1"
    plan.path.write_text(json.dumps({**json.loads(plan.path.read_text()), "expires_at": 0}))
    assert plan.access_token() == "access-2"
    assert server.sent[-1]["refresh_token"] == "refresh-1" and json.loads(plan.path.read_text())["refresh_token"] == "refresh-2"


def test_bad_answers_are_refused(tmp_path):
    server = OpenAI()
    plan = ChatGPTPlan(tmp_path / "chatgpt.json", post=server.post, get=server.get)
    for changes in ({"state": "other"}, {"error": "access_denied"}, {"client_id": ""}):
        with pytest.raises(ProviderError):
            sign_in(plan, server, **changes)
    server.scope = "openid"  # plan usage not allowed
    with pytest.raises(ProviderError, match="did not allow"):
        sign_in(plan, server)
    assert not plan.signed_in()


def test_the_plan_replaces_the_key_until_sign_out(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    server = OpenAI()
    plan = ChatGPTPlan(tmp_path / "chatgpt.json", post=server.post, get=server.get)
    settings = {"providers": {"openai": {"model": "gpt-api"}}}
    state = AiState(EventBus(), settings, tmp_path / "ai.json", store=SecretStore(None), plan=plan)
    assert state.configured() == []
    sign_in(plan, server)
    plan.fetch_models()
    assert state.configured() == ["openai"]
    provider = make_provider("openai", state)
    assert provider.plan and provider.model == "gpt-plan"
    plan.sign_out()
    assert state.configured() == [] and "refresh_token" not in plan.path.read_text()
