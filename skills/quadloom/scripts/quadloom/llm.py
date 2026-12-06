"""Minimal multimodal LLM layer over an OpenAI-compatible gateway (LiteLLM).

Agents only see `Msg` and `LLM`; any provider the gateway exposes (Gemini,
Claude, GPT, ...) is selected purely by model name. Standard library only.
"""

from __future__ import annotations

import base64
import http.client
import json
import logging
import re
import ssl
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path

_MIME = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}
_EXT = {v: k for k, v in _MIME.items() if k != ".jpeg"}


log = logging.getLogger(__name__)


@dataclass
class Msg:
    role: str                      # "user" | "model" | "tool"
    text: str = ""
    images: list[str] = field(default_factory=list)  # local image paths
    tool_calls: list["ToolCall"] = field(default_factory=list)  # role == "model"
    tool_call_id: str = ""         # role == "tool"


@dataclass
class ToolCall:
    id: str
    name: str
    args: dict | None              # None = the model sent unparsable arguments
    raw_args: str = ""


@dataclass
class ToolTurn:
    text: str                      # any prose the model wrote alongside (its reasoning)
    calls: list[ToolCall]
    finish_reason: str | None = None
    model: str = ""
    usage: dict | None = None      # the gateway's token / cost accounting for this turn, when it sends one


QUICK_RETRIES = 3  # per backoff cycle: immediate retries after a dropped connection (see OpenAICompatLLM._post)


class LLM:
    """What the agents need from a model provider. Subclass it to plug in another backend; override only the
    methods your agents use (a run uses all three). `model` is the name from Config, `system` the system prompt.

    - chat_json: return the model's answer parsed as a JSON object (`parse_json` helps). Raise EmptyReply when
      the model answered with nothing usable, LLMError on transport/HTTP failure.
    - chat_tools: one turn with native function calling over OpenAI-style `tools`; return a ToolTurn. The
      executor retries an EmptyReply once and then falls back to the next model in executor_fallbacks; an
      LLMError goes straight to the next fallback model; BudgetExceeded stops the run.
    - generate_image: return (path of the saved image, or None if the model returned none, any text).
    """

    def chat_json(self, model: str, system: str, messages: list[Msg], temperature: float = 0.2) -> dict:
        """One turn in JSON mode; returns the parsed object."""
        raise NotImplementedError

    def chat_tools(self, model: str, system: str, messages: list[Msg], tools: list[dict],
                   temperature: float = 0.2) -> ToolTurn:
        """One turn with native function calling (the model must call a tool)."""
        raise NotImplementedError

    def generate_image(self, model: str, prompt: str, images: list[str], out_stem: str) -> tuple[str | None, str]:
        """Returns (saved image path — extension follows the returned format — or None, text)."""
        raise NotImplementedError


class LLMError(RuntimeError):
    """The request failed: transport/HTTP error, error payload or a response without choices."""


class BudgetExceeded(LLMError):
    """The gateway refuses every request until the key's budget is raised (LiteLLM: 429 "budget exceeded";
    OpenRouter and others: 402 Payment Required / out of credits)."""


class EmptyReply(ValueError):
    """The model answered with no usable content (worth a plain retry)."""


class OpenAICompatLLM(LLM):
    """`proxy`: "auto" (system proxy, switching to a direct connection when the
    proxy drops connections — and sticking with whichever route works),
    "system", "none" (always direct), or an explicit proxy URL."""

    def __init__(self, base_url: str, api_key: str, timeout: float = 300, retries: int = 6,
                 proxy: str = "auto", prompt_cache: bool = True):
        if not base_url or not api_key:
            raise LLMError("RETOPO_LLM_BASE_URL / RETOPO_LLM_API_KEY not set (see .env.example)")
        self.base, self.key = base_url.rstrip("/"), api_key
        self.timeout, self.retries, self.prompt_cache = timeout, retries, prompt_cache
        system = urllib.request.build_opener()
        direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        if proxy == "auto":
            self._openers = [("system", system), ("direct", direct)]
        elif proxy == "system":
            self._openers = [("system", system)]
            if "https" not in urllib.request.getproxies():  # e.g. a process started outside a shell
                log.warning('RETOPO_LLM_PROXY=system, but this process sees no proxy settings: requests go out '
                            'directly. Set RETOPO_LLM_PROXY to the proxy URL instead (e.g. http://127.0.0.1:7897).')
        elif proxy == "none":
            self._openers = [("direct", direct)]
        else:
            self._openers = [("custom", urllib.request.build_opener(
                urllib.request.ProxyHandler({"http": proxy, "https": proxy})))]
        self._route = 0
        self._auto_tool_choice: set[str] = set()  # models that reject tool_choice "required" (see chat_tools)

    # -- public --------------------------------------------------------------
    def chat_json(self, model, system, messages, temperature=0.2):
        body = {
            "model": model,
            "messages": [{"role": "system", "content": system}] + [self._msg(m) for m in messages],
            "temperature": temperature,
            "response_format": {"type": "json_object"},
        }
        r = self._post("/v1/chat/completions", body)
        msg = self._message(r, model)
        content = self._text(msg.get("content"))
        if not content.strip():
            # JSON mode can come back as a forced tool call instead of text.
            for tc in msg.get("tool_calls") or []:
                args = ((tc or {}).get("function") or {}).get("arguments")
                if args:
                    return parse_json(args) if isinstance(args, str) else args
            reason = (r.get("choices") or [{}])[0].get("finish_reason")
            raise EmptyReply(f"{model} returned empty content (finish_reason={reason}, "
                             f"message keys={sorted(msg)})")
        return parse_json(content)

    def chat_tools(self, model, system, messages, tools, temperature=0.2):
        msgs = [{"role": "system", "content": system}] + [m for x in messages for m in self._msgs(x)]
        if self.prompt_cache and caches_by_marker(model):
            mark_cache(msgs)
        body = {
            "model": model,
            "messages": msgs,
            "tools": tools,
            "tool_choice": "auto" if model in self._auto_tool_choice else "required",
            "parallel_tool_calls": False,  # one tool per turn: later calls can't see earlier results
            "temperature": temperature,
        }
        try:
            r = self._post("/v1/chat/completions", body)
        except LLMError as e:
            # Some models refuse a forced tool call (e.g. Claude with extended thinking via OpenRouter: "tool_choice:
            # type any is not supported"). Ask with "auto" instead, from now on for this model; a prose-only reply
            # is handled by the executor (it nudges the model to call a tool).
            if body["tool_choice"] != "required" or "tool_choice" not in str(e) or isinstance(e, BudgetExceeded):
                raise
            self._auto_tool_choice.add(model)
            body["tool_choice"] = "auto"
            r = self._post("/v1/chat/completions", body)
        msg = self._message(r, model)
        reason = (r.get("choices") or [{}])[0].get("finish_reason")
        text = self._text(msg.get("content"))
        calls = []
        for tc in msg.get("tool_calls") or []:
            fn = (tc or {}).get("function") or {}
            raw = fn.get("arguments")
            if isinstance(raw, dict):
                args, raw = raw, json.dumps(raw)
            else:
                try:
                    args = json.loads(raw) if raw else {}
                except json.JSONDecodeError:
                    args = None
            # Unique across turns: repeated "call_0" ids break Anthropic-format backends (duplicate tool_use).
            call_id = tc.get("id") or f"call_{uuid.uuid4().hex[:12]}"
            calls.append(ToolCall(call_id, fn.get("name") or "", args, raw or ""))
        if not calls and not text.strip():
            raise EmptyReply(f"{model} returned nothing (finish_reason={reason})")
        return ToolTurn(text, calls, reason, model, r.get("usage") if isinstance(r.get("usage"), dict) else None)

    def generate_image(self, model, prompt, images, out_stem):
        body = {"model": model, "modalities": ["image", "text"],
                "messages": [self._msg(Msg("user", prompt, images))]}
        msg = self._message(self._post("/v1/chat/completions", body), model)
        text = msg.get("content") if isinstance(msg.get("content"), str) else ""
        for im in msg.get("images") or []:
            url = (im.get("image_url") or {}).get("url", "") if isinstance(im, dict) else ""
            if url.startswith("data:"):
                head, data = url.split(",", 1)
                mime = head[5:].split(";")[0]
                path = out_stem + _EXT.get(mime, ".png")
                Path(path).write_bytes(base64.b64decode(data))
                return path, text
            if url.startswith(("http://", "https://")):
                with self._openers[self._route][1].open(url, timeout=self.timeout) as resp:
                    mime = resp.headers.get_content_type()
                    path = out_stem + _EXT.get(mime, ".png")
                    Path(path).write_bytes(resp.read())
                return path, text
        return None, text

    def list_models(self) -> list[dict]:
        """The gateway's models (`GET <base>/v1/models`, OpenAI format: entries with an `id`; OpenRouter adds
        `architecture` and `supported_parameters`). One quick try per route; LLMError when it can't list them."""
        last: Exception | None = None
        routes = self._openers[self._route:] + self._openers[:self._route]
        for name, opener in [r for r in routes for _ in range(1 + QUICK_RETRIES)]:  # dropped handshakes: retry
            req = urllib.request.Request(self.base + "/v1/models", headers={"Authorization": f"Bearer {self.key}"})
            try:
                with opener.open(req, timeout=min(self.timeout, 20)) as resp:
                    data = json.load(resp)
                return [m for m in (data.get("data") if isinstance(data, dict) else None) or []
                        if isinstance(m, dict) and m.get("id")]
            except Exception as e:  # noqa: BLE001 — any failure: try again / the other route, then report
                last = LLMError(f"{name}: {e!r}")
                time.sleep(0.3)
        raise LLMError(f"listing models failed: {last}")

    # -- internals -----------------------------------------------------------
    @staticmethod
    def _message(r: dict, model: str) -> dict:
        """First choice's message, or LLMError for error payloads / empty choices."""
        choices = r.get("choices") if isinstance(r, dict) else None
        if not choices or not isinstance(choices, list) or not isinstance(choices[0], dict):
            err = r.get("error") if isinstance(r, dict) else r
            raise LLMError(f"{model}: response without choices: {str(err)[:300]}")
        return choices[0].get("message") or {}

    @staticmethod
    def _text(content) -> str:
        """Message content as plain text (some providers return a list of content parts)."""
        if isinstance(content, list):
            return "".join(p.get("text", "") for p in content if isinstance(p, dict))
        return content or ""

    @classmethod
    def _msgs(cls, m: Msg) -> list[dict]:
        """Msg -> OpenAI-format messages (tool results carrying images are
        followed by a user message with those images)."""
        if m.role == "tool":
            out = [{"role": "tool", "tool_call_id": m.tool_call_id, "content": m.text or "(no output)"}]
            if m.images:
                out.append(cls._msg(Msg("user", "Images returned by the tool call above.", m.images)))
            return out
        if m.role == "model" and m.tool_calls:
            # Send back only well-formed calls: providers re-parse history
            # arguments, and one truncated/garbled call would break every later
            # request. The tool result message already explains what was wrong.
            return [{"role": "assistant", "content": m.text or None, "tool_calls": [
                {"id": c.id, "type": "function", "function": {
                    "name": c.name if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", c.name or "") else "invalid_tool_call",
                    "arguments": json.dumps(c.args) if isinstance(c.args, dict) else "{}"}}
                for c in m.tool_calls]}]
        return [cls._msg(m)]

    @staticmethod
    def _msg(m: Msg) -> dict:
        role = "assistant" if m.role == "model" else m.role
        if not m.images:
            return {"role": role, "content": m.text}
        parts = [{"type": "text", "text": m.text}] if m.text else []
        for p in m.images:
            mime = _MIME.get(Path(p).suffix.lower(), "image/png")
            b64 = base64.b64encode(Path(p).read_bytes()).decode()
            parts.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})
        return {"role": role, "content": parts}

    def _post(self, path: str, body: dict) -> dict:
        """POST with retries. `retries` counts backoff cycles; within a cycle a
        connection-level failure first tries the other route (proxy/direct)
        immediately, then the same route again right away (QUICK_RETRIES times:
        a flaky local proxy drops TLS handshakes at random), and only then do we
        back off."""
        data = json.dumps(body).encode()
        last: Exception | None = None
        routes_left = len(self._openers)  # untried routes in the current cycle
        quick_left = QUICK_RETRIES  # immediate retries left in the current cycle
        cycle = 0
        while True:
            name, opener = self._openers[self._route]
            req = urllib.request.Request(self.base + path, data=data, headers={
                "Authorization": f"Bearer {self.key}", "Content-Type": "application/json"})
            try:
                with opener.open(req, timeout=self.timeout) as resp:
                    return json.load(resp)
            except urllib.error.HTTPError as e:  # (an URLError subclass: must come first)
                try:
                    detail = e.read()[:500].decode(errors="replace")
                except Exception:  # noqa: BLE001 — body read can fail on a dropped connection
                    detail = "(no body)"
                if e.code == 402:  # out of credits (OpenRouter): every retry and fallback would fail the same way
                    raise BudgetExceeded(f"API key out of credits (HTTP 402): {detail}") from None
                geo_blocked = e.code == 403 and "region" in detail.lower() and len(self._openers) > 1
                if geo_blocked:
                    # Blocked on this route only (e.g. direct, while the proxy exits in another country): treat it
                    # like a dropped connection — the other route right away, then the usual backoff cycles.
                    last = LLMError(f"HTTP 403 for {body.get('model')} via {name}: {detail}")
                    routes_left -= 1
                    self._route = (self._route + 1) % len(self._openers)
                    if routes_left > 0:
                        continue
                elif e.code not in (408, 429, 500, 502, 503, 504):
                    raise LLMError(f"HTTP {e.code} for {body.get('model')}: {detail}") from None
                elif e.code == 429 and "budget" in detail.lower():  # spend cap reached: retrying can't help
                    raise BudgetExceeded(f"API key budget exhausted: {detail}") from None
                else:
                    last = LLMError(f"HTTP {e.code}: {detail}")
            except (urllib.error.URLError, ssl.SSLError, TimeoutError, ConnectionError) as e:
                # Connection-level (incl. RemoteDisconnected: a proxy closing
                # without a response): switch route, retry at once if untried.
                last = LLMError(f"{name}: {e!r}")
                routes_left -= 1
                if len(self._openers) > 1:
                    self._route = (self._route + 1) % len(self._openers)
                    if routes_left > 0:
                        time.sleep(0.2)
                        continue
                if quick_left > 0:  # nothing was sent: just try again
                    quick_left -= 1
                    routes_left = len(self._openers)
                    time.sleep(0.3)
                    continue
            except (http.client.HTTPException, json.JSONDecodeError) as e:
                last = LLMError(f"{name}: bad response body: {e!r}")  # truncated / garbled
            cycle += 1
            routes_left, quick_left = len(self._openers), QUICK_RETRIES
            if cycle > self.retries:
                raise LLMError(f"request failed after {cycle} attempt cycle(s): {last}")
            time.sleep(min(2 ** (cycle - 1), 20))


_EPHEMERAL = {"type": "ephemeral"}


def caches_by_marker(model: str) -> bool:
    """Claude only caches what a request marks (cache_control); OpenAI and Gemini cache repeated prefixes on
    their own, so their requests are left as they are."""
    m = model.lower()
    return "claude" in m or m.startswith("anthropic/")


def mark_cache(msgs: list[dict]) -> None:
    """Cache breakpoints (Anthropic allows 4) for an executor turn: the system prompt (with the tools before it),
    the round's first message (plan text + plan images: the same on every turn of the round) and the newest
    message, so the next turn reads the whole conversation so far from the cache instead of paying for it again.
    A breakpoint caches everything up to and including its block."""
    targets = [msgs[0]]
    if len(msgs) > 1:
        targets.append(msgs[1])
    last = next((m for m in reversed(msgs[2:]) if m.get("content")), None)
    if last is not None:
        targets.append(last)
    for m in targets:
        content = m["content"]
        if isinstance(content, str):
            m["content"] = [{"type": "text", "text": content, "cache_control": _EPHEMERAL}]
        elif isinstance(content, list) and content:
            content[-1] = {**content[-1], "cache_control": _EPHEMERAL}


def parse_json(text: str) -> dict:
    """Tolerant JSON extraction: handles ```json fences, leading prose and
    several concatenated objects (returns the FIRST complete object)."""
    text = text.strip()
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    dec = json.JSONDecoder()
    for m in re.finditer(r"\{", text):
        try:
            obj, _ = dec.raw_decode(text, m.start())
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            return obj
    raise ValueError(f"model did not return a JSON object: {text[:300]!r}")
