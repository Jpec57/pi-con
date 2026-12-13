from __future__ import annotations

import json
import logging
from collections.abc import Callable

from ..tools import Tool

logger = logging.getLogger(__name__)

PLAN_LIMIT_CODE = "subscription_sharing_usage_limit_exceeded"
PLAN_LIMIT = "your ChatGPT plan's usage limit is reached: see https://chatgpt.com/settings/usage"
MAX_STEPS = 4  # model <-> tool round trips for one spoken sentence


class ProviderError(Exception):
    """A failure worth showing the owner in the chat (bad key, no credit, wrong model name, network)."""


Execute = Callable[[str, dict], str]


class AnthropicProvider:
    name = "anthropic"

    def __init__(self, api_key: str, model: str, max_tokens: int = 1024) -> None:
        import anthropic

        self._anthropic = anthropic
        self.client = anthropic.Anthropic(api_key=api_key)
        self.model, self.max_tokens = model, max_tokens

    def run(self, system: str, past: list[tuple[str, str]], text: str, tools: list[Tool], execute: Execute, on_text: Callable[[str], None]) -> str:
        a = self._anthropic
        self.last_usage = {"input": 0, "output": 0}  # tokens billed for this sentence, all tool round trips included
        messages: list[dict] = [m for user, reply in past for m in ({"role": "user", "content": user}, {"role": "assistant", "content": reply})]
        messages.append({"role": "user", "content": text})
        specs = [{"name": t.name, "description": t.description, "input_schema": t.schema} for t in tools]
        spoken: list[str] = []
        try:
            for _ in range(MAX_STEPS):
                with self.client.messages.stream(
                    model=self.model, max_tokens=self.max_tokens, system=system, messages=messages, tools=specs or a.NOT_GIVEN,
                    output_config={"effort": "low"},  # a spoken answer: speed over deliberation
                ) as stream:
                    for chunk in stream.text_stream:
                        on_text(chunk)
                    final = stream.get_final_message()
                usage = getattr(final, "usage", None)
                if usage is not None:  # cached prompt tokens are input too (billed at another rate, but they were sent)
                    self.last_usage["input"] += sum(int(getattr(usage, f, 0) or 0) for f in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
                    self.last_usage["output"] += int(getattr(usage, "output_tokens", 0) or 0)
                spoken += [block.text for block in final.content if block.type == "text"]
                if final.stop_reason == "refusal":
                    return "Je ne peux pas répondre à ça."
                uses = [block for block in final.content if block.type == "tool_use"]
                if final.stop_reason != "tool_use" or not uses:
                    break
                messages.append({"role": "assistant", "content": final.content})
                messages.append({"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": use.id, "content": execute(use.name, use.input)} for use in uses
                ]})
        except a.AuthenticationError as error:
            raise ProviderError("Anthropic refused the API key (ANTHROPIC_API_KEY)") from error
        except a.NotFoundError as error:
            raise ProviderError(f"Anthropic model '{self.model}' not found: change it in config/settings.json") from error
        except a.RateLimitError as error:
            raise ProviderError("Anthropic rate limit or no credit left") from error
        except a.APIStatusError as error:
            raise ProviderError(f"Anthropic error {error.status_code}: {error.message}") from error
        except a.APIConnectionError as error:
            raise ProviderError("Cannot reach Anthropic (network)") from error
        return " ".join(spoken).strip()


class OpenAIProvider:
    """OpenAI Responses API: our tools plus, when enabled, the built-in web search."""

    name = "openai"
    plan = False  # True when paid by the ChatGPT plan

    def __init__(self, api_key: str | Callable[[], str], model: str, max_tokens: int = 1024, web_search: bool = True, plan: bool = False) -> None:
        import openai

        self.plan = plan  # paid by the owner's ChatGPT plan (api_key then returns a fresh access token), not by an API key

        self._openai = openai
        self.client = openai.OpenAI(api_key=api_key)
        self.model, self.max_tokens, self.web_search = model, max_tokens, web_search

    def run(self, system: str, past: list[tuple[str, str]], text: str, tools: list[Tool], execute: Execute, on_text: Callable[[str], None]) -> str:
        o = self._openai
        self.last_usage = {"input": 0, "output": 0}
        self.last_sources: list[dict] = []  # web pages the answer was built from
        items: list[dict] = [m for user, reply in past for m in ({"role": "user", "content": user}, {"role": "assistant", "content": reply})]
        items.append({"role": "user", "content": text})
        specs: list[dict] = [{"type": "function", "name": t.name, "description": t.description, "parameters": t.schema, "strict": False} for t in tools]
        if self.web_search:
            specs.append({"type": "web_search", "search_context_size": "low"})
        spoken: list[str] = []
        try:
            for _ in range(MAX_STEPS):
                stream = self.client.responses.create(
                    model=self.model, instructions=system, input=items, stream=True, store=False,
                    **({} if self.plan else {"max_output_tokens": self.max_tokens}),  # refused on plan usage
                    reasoning={"effort": "none"},  # a spoken answer: speed over deliberation
                    **({"tools": specs} if specs else {}),
                    **({"include": ["web_search_call.action.sources"]} if self.web_search else {}),
                )
                final, done = None, []
                for event in stream:
                    if event.type == "response.output_text.delta":
                        spoken.append(event.delta)
                        on_text(event.delta)
                    elif event.type == "response.output_item.done":
                        done.append(event.item)
                    elif event.type in ("response.completed", "response.incomplete", "response.failed"):
                        final = event.response
                    elif event.type == "error":
                        raise ProviderError(f"OpenAI error: {event.message}")
                if final is None or final.status == "failed":
                    error = getattr(final, "error", None)
                    if getattr(error, "code", None) == PLAN_LIMIT_CODE:
                        raise ProviderError(PLAN_LIMIT)
                    raise ProviderError(f"OpenAI error: {getattr(error, 'message', 'the answer was cut off')}")
                if final.usage is not None:
                    self.last_usage["input"] += int(final.usage.input_tokens or 0)
                    self.last_usage["output"] += int(final.usage.output_tokens or 0)
                output = done or final.output  # on ChatGPT plan usage the completed response comes with an empty output
                for item in output:
                    if item.type == "web_search_call":  # pages consulted, for answers that cite none inline
                        for source in getattr(getattr(item, "action", None), "sources", None) or []:
                            if url := getattr(source, "url", None):
                                self.last_sources.append({"title": "", "url": url})
                    if item.type == "message":
                        for part in item.content:
                            for note in getattr(part, "annotations", None) or []:
                                if note.type == "url_citation":
                                    self.last_sources.append({"title": note.title, "url": note.url})
                calls = [item for item in output if item.type == "function_call"]
                if not calls:
                    break
                for call in calls:
                    try:
                        args = json.loads(call.arguments or "{}")
                    except ValueError:
                        args = {}
                    items.append({"type": "function_call", "call_id": call.call_id, "name": call.name, "arguments": call.arguments or "{}"})
                    items.append({"type": "function_call_output", "call_id": call.call_id, "output": execute(call.name, args)})
        except o.AuthenticationError as error:
            raise ProviderError("OpenAI refused the API key (OPENAI_API_KEY)") from error
        except o.NotFoundError as error:
            raise ProviderError(f"OpenAI model '{self.model}' not found: change it in config/settings.json") from error
        except o.RateLimitError as error:
            if getattr(error, "code", None) == PLAN_LIMIT_CODE:
                raise ProviderError(PLAN_LIMIT) from error
            raise ProviderError("OpenAI rate limit or no credit left") from error
        except o.APIStatusError as error:
            raise ProviderError(f"OpenAI error {error.status_code}: {error.message}") from error
        except o.APIConnectionError as error:
            raise ProviderError("Cannot reach OpenAI (network)") from error
        return "".join(spoken).strip()
