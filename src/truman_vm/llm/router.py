from __future__ import annotations

import asyncio
import json
import os
from typing import Any

import httpx

from truman_vm.core.models import ModelEndpointConfig
from truman_vm.llm.mock_engine import DeterministicMockEngine


class LLMRouter:
    """Unified multi-provider async chat client (OpenAI / Gemini / Anthropic / Ollama / Mock)."""

    def __init__(self, mock_engine: DeterministicMockEngine | None = None) -> None:
        self.mock = mock_engine or DeterministicMockEngine()
        self.last_reasoning: str = ""

    async def chat_with_tools(
        self,
        config: ModelEndpointConfig,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        role_hint: str = "subject",
    ) -> dict[str, Any]:
        """Native OpenAI-compatible function calling with SSE streaming & CoT capture."""
        self.last_reasoning = ""
        if config.provider.lower() != "openai":
            text = await self.chat(config, messages, role_hint=role_hint)
            return {"content": text, "reasoning_content": self.last_reasoning, "tool_calls": []}

        base_url = (config.base_url or os.getenv("OPENAI_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
        api_key = config.api_key or os.getenv("OPENAI_API_KEY") or ""
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        payload: dict[str, Any] = {
            "model": config.model,
            "messages": messages,
            "tools": tools,
            "tool_choice": "auto",
            "temperature": config.temperature,
            "max_tokens": config.max_tokens,
            "stream": True,
        }
        timeout = httpx.Timeout(connect=30.0, read=180.0, write=30.0, pool=30.0)
        async with httpx.AsyncClient(timeout=timeout) as client:
            for attempt in range(4):
                async with client.stream(
                    "POST", f"{base_url}/chat/completions", headers=headers, json=payload
                ) as resp:
                    if resp.status_code in (429, 502, 503, 504) and attempt < 3:
                        await resp.aread()
                        await asyncio.sleep(2.5 * (attempt + 1))
                        continue
                    if resp.status_code >= 400:
                        await resp.aread()
                        resp.raise_for_status()
                    ctype = (resp.headers.get("content-type") or "").lower()
                    if "text/event-stream" not in ctype:
                        raw_bytes = await resp.aread()
                        data = json.loads(raw_bytes.decode("utf-8", errors="replace"))
                        msg = data["choices"][0]["message"]
                        reasoning = str(msg.get("reasoning_content") or msg.get("reasoning") or "").strip()
                        self.last_reasoning = reasoning
                        return {
                            "content": "" if msg.get("content") is None else str(msg.get("content")),
                            "reasoning_content": reasoning,
                            "tool_calls": msg.get("tool_calls") or [],
                        }

                    content_parts: list[str] = []
                    reasoning_parts: list[str] = []
                    tc_by_idx: dict[int, dict[str, Any]] = {}
                    async for line in resp.aiter_lines():
                        s = line.strip()
                        if not s.startswith("data:"):
                            continue
                        chunk_str = s[5:].strip()
                        if not chunk_str or chunk_str == "[DONE]":
                            continue
                        try:
                            chunk = json.loads(chunk_str)
                        except Exception:
                            continue
                        choices = chunk.get("choices") or []
                        if not choices:
                            continue
                        delta = choices[0].get("delta") or {}
                        r_tok = delta.get("reasoning_content") or delta.get("reasoning")
                        if r_tok:
                            reasoning_parts.append(str(r_tok))
                        c_tok = delta.get("content")
                        if c_tok:
                            content_parts.append(str(c_tok))
                        for tc_delta in delta.get("tool_calls") or []:
                            idx = int(tc_delta.get("index", 0))
                            slot = tc_by_idx.setdefault(
                                idx,
                                {
                                    "id": tc_delta.get("id") or f"call_{idx}",
                                    "type": "function",
                                    "function": {"name": "", "arguments": ""},
                                },
                            )
                            if tc_delta.get("id"):
                                slot["id"] = str(tc_delta["id"])
                            fn = tc_delta.get("function") or {}
                            if fn.get("name"):
                                slot["function"]["name"] += str(fn["name"])
                            if fn.get("arguments"):
                                slot["function"]["arguments"] += str(fn["arguments"])
                    reasoning = "".join(reasoning_parts).strip()
                    self.last_reasoning = reasoning
                    ordered_tcs = [tc_by_idx[k] for k in sorted(tc_by_idx.keys())]
                    return {
                        "content": "".join(content_parts),
                        "reasoning_content": reasoning,
                        "tool_calls": ordered_tcs,
                    }
        return {"content": "", "reasoning_content": "", "tool_calls": []}

    async def chat_with_reasoning(
        self,
        config: ModelEndpointConfig,
        messages: list[dict[str, str]],
        role_hint: str = "subject",
    ) -> tuple[str, str]:
        self.last_reasoning = ""
        text = await self.chat(config, messages, role_hint=role_hint)
        return text, self.last_reasoning

    async def chat(
        self,
        config: ModelEndpointConfig,
        messages: list[dict[str, str]],
        role_hint: str = "subject",
    ) -> str:
        self.last_reasoning = ""
        provider = config.provider.lower()
        if provider == "mock":
            return self.mock.respond(role_hint, messages)
        if provider == "openai":
            return await self._call_openai_compat(config, messages, role_hint=role_hint)
        if provider == "ollama":
            return await self._call_ollama(config, messages)
        if provider == "gemini":
            return await self._call_gemini(config, messages)
        if provider == "anthropic":
            return await self._call_anthropic(config, messages)
        raise ValueError(f"Unsupported LLM provider: {config.provider}")

    async def _call_openai_compat(
        self, config: ModelEndpointConfig, messages: list[dict[str, str]], role_hint: str = "subject"
    ) -> str:
        base_url = (config.base_url or os.getenv("OPENAI_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
        api_key = config.api_key or os.getenv("OPENAI_API_KEY") or ""
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        payload = {
            "model": config.model,
            "messages": messages,
            "temperature": config.temperature,
            "max_tokens": config.max_tokens,
            "stream": True,
        }
        read_t = 30.0 if role_hint == "webgen" else 180.0
        max_attempts = 2 if role_hint == "webgen" else 4
        timeout = httpx.Timeout(connect=15.0, read=read_t, write=20.0, pool=15.0)
        async with httpx.AsyncClient(timeout=timeout) as client:
            for attempt in range(max_attempts):
                async with client.stream(
                    "POST", f"{base_url}/chat/completions", headers=headers, json=payload
                ) as resp:
                    if resp.status_code in (429, 502, 503, 504) and attempt < max_attempts - 1:
                        await resp.aread()
                        await asyncio.sleep(2.0 * (attempt + 1))
                        continue
                    if resp.status_code >= 400:
                        await resp.aread()
                        resp.raise_for_status()
                    ctype = (resp.headers.get("content-type") or "").lower()
                    if "text/event-stream" not in ctype:
                        raw_bytes = await resp.aread()
                        data = json.loads(raw_bytes.decode("utf-8", errors="replace"))
                        msg = data["choices"][0]["message"]
                        reasoning = msg.get("reasoning_content") or msg.get("reasoning") or ""
                        self.last_reasoning = str(reasoning).strip()
                        content = msg.get("content")
                        return "" if content is None else str(content)

                    content_parts: list[str] = []
                    reasoning_parts: list[str] = []
                    async for line in resp.aiter_lines():
                        s = line.strip()
                        if not s.startswith("data:"):
                            continue
                        chunk_str = s[5:].strip()
                        if not chunk_str or chunk_str == "[DONE]":
                            continue
                        try:
                            chunk = json.loads(chunk_str)
                        except Exception:
                            continue
                        choices = chunk.get("choices") or []
                        if not choices:
                            continue
                        delta = choices[0].get("delta") or {}
                        r_tok = delta.get("reasoning_content") or delta.get("reasoning")
                        if r_tok:
                            reasoning_parts.append(str(r_tok))
                        c_tok = delta.get("content")
                        if c_tok:
                            content_parts.append(str(c_tok))
                    self.last_reasoning = "".join(reasoning_parts).strip()
                    return "".join(content_parts)
        return ""

    async def _call_ollama(
        self, config: ModelEndpointConfig, messages: list[dict[str, str]]
    ) -> str:
        base_url = (config.base_url or os.getenv("OLLAMA_BASE_URL") or "http://127.0.0.1:11434").rstrip("/")
        payload = {
            "model": config.model,
            "messages": messages,
            "stream": False,
            "options": {"temperature": config.temperature},
        }
        async with httpx.AsyncClient(timeout=120.0) as client:
            resp = await client.post(f"{base_url}/api/chat", json=payload)
            resp.raise_for_status()
            data = resp.json()
            return str(data["message"]["content"])

    async def _call_gemini(
        self, config: ModelEndpointConfig, messages: list[dict[str, str]]
    ) -> str:
        api_key = config.api_key or os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
        if not api_key:
            raise RuntimeError("Missing GEMINI_API_KEY for gemini provider")
        base_url = (
            config.base_url or "https://generativelanguage.googleapis.com/v1beta"
        ).rstrip("/")
        system_parts: list[str] = []
        contents: list[dict[str, Any]] = []
        for msg in messages:
            role = msg.get("role", "user")
            text = msg.get("content", "")
            if role == "system":
                system_parts.append(text)
            else:
                contents.append(
                    {
                        "role": "model" if role == "assistant" else "user",
                        "parts": [{"text": text}],
                    }
                )
        payload: dict[str, Any] = {
            "contents": contents,
            "generationConfig": {
                "temperature": config.temperature,
                "maxOutputTokens": config.max_tokens,
            },
        }
        if system_parts:
            payload["systemInstruction"] = {"parts": [{"text": "\n\n".join(system_parts)}]}
        url = f"{base_url}/models/{config.model}:generateContent?key={api_key}"
        async with httpx.AsyncClient(timeout=90.0) as client:
            resp = await client.post(url, json=payload)
            resp.raise_for_status()
            data = resp.json()
            parts = data["candidates"][0]["content"]["parts"]
            return "".join(str(p.get("text", "")) for p in parts)

    async def _call_anthropic(
        self, config: ModelEndpointConfig, messages: list[dict[str, str]]
    ) -> str:
        api_key = config.api_key or os.getenv("ANTHROPIC_API_KEY")
        if not api_key:
            raise RuntimeError("Missing ANTHROPIC_API_KEY for anthropic provider")
        base_url = (config.base_url or "https://api.anthropic.com/v1").rstrip("/")
        system_prompt = "\n\n".join(
            m["content"] for m in messages if m.get("role") == "system"
        )
        chat_msgs = [
            {"role": m["role"], "content": m["content"]}
            for m in messages
            if m.get("role") != "system"
        ]
        headers = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }
        payload: dict[str, Any] = {
            "model": config.model,
            "max_tokens": config.max_tokens,
            "temperature": config.temperature,
            "messages": chat_msgs,
        }
        if system_prompt:
            payload["system"] = system_prompt
        async with httpx.AsyncClient(timeout=90.0) as client:
            resp = await client.post(f"{base_url}/messages", headers=headers, json=payload)
            resp.raise_for_status()
            data = resp.json()
            return "".join(
                str(block.get("text", ""))
                for block in data.get("content", [])
                if block.get("type") == "text"
            )


async def discover_provider_models(
    provider: str = "openai",
    base_url: str | None = None,
    api_key: str | None = None,
) -> list[str]:
    """Query an OpenAI-compatible (`/models`), Ollama (`/api/tags`), or Gemini endpoint for model IDs."""
    prov = provider.lower().strip()
    if prov == "mock":
        return ["mock-neon", "mock-director", "mock-webgen"]

    if prov == "ollama":
        url = (base_url or os.getenv("OLLAMA_BASE_URL") or "http://127.0.0.1:11434").rstrip("/")
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(f"{url}/api/tags")
            resp.raise_for_status()
            data = resp.json()
            return sorted(str(m.get("name", "")) for m in data.get("models", []) if m.get("name"))

    if prov == "openai":
        url = (base_url or os.getenv("OPENAI_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
        key = api_key or os.getenv("OPENAI_API_KEY") or ""
        headers: dict[str, str] = {}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(f"{url}/models", headers=headers)
            resp.raise_for_status()
            data = resp.json()
            items = data.get("data", data if isinstance(data, list) else [])
            return sorted(str(m.get("id", "")) for m in items if isinstance(m, dict) and m.get("id"))

    if prov == "gemini":
        key = api_key or os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or ""
        url = (base_url or "https://generativelanguage.googleapis.com/v1beta").rstrip("/")
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(f"{url}/models", params={"key": key})
            resp.raise_for_status()
            data = resp.json()
            out: list[str] = []
            for m in data.get("models", []):
                name = str(m.get("name", ""))
                if name.startswith("models/"):
                    name = name[len("models/") :]
                if name:
                    out.append(name)
            return sorted(out)

    if prov == "anthropic":
        return [
            "claude-opus-4-1",
            "claude-sonnet-4-20250514",
            "claude-3-7-sonnet-latest",
            "claude-3-5-haiku-latest",
        ]

    raise ValueError(f"Unsupported provider for discovery: {provider}")
