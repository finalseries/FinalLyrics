"""Stateless asynchronous transports for the common SemanticPatch protocol."""

from __future__ import annotations

import asyncio
import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Protocol

import httpx

from .prompt_protocol import build_semantic_prompts, unpack_response


class LLMProvider(Protocol):
    name: str

    @property
    def source_tag(self) -> str: ...

    async def generate_patches(self, inputs: list[dict]) -> list[dict]: ...


class _Provider:
    name: str

    def __init__(self, model: str):
        self.model = model

    @property
    def source_tag(self) -> str:
        return f"llm:{self.model}"

    async def generate_patches(self, inputs: list[dict]) -> list[dict]:
        system, user = build_semantic_prompts(inputs)
        result = unpack_response(await self._generate(system, user))
        return [item for item in result if isinstance(item, dict)]

    async def _generate(self, system: str, user: str) -> str:
        raise NotImplementedError


async def _post(url: str, headers: dict, payload: dict) -> dict:
    async with httpx.AsyncClient(timeout=180) as client:
        response = await client.post(url, headers=headers, json=payload)
        response.raise_for_status()
        return response.json()


class OpenAICompatProvider(_Provider):
    name = "openai"

    def __init__(self, model: str, api_key: str | None = None,
                 base_url: str = "https://api.openai.com/v1"):
        super().__init__(model)
        self.base_url = base_url.rstrip("/")
        # Don't send a default cloud credential to a custom endpoint.
        key_name = {
            "api.openai.com": "OPENAI_API_KEY", "api.deepseek.com": "DEEPSEEK_API_KEY",
            "openrouter.ai": "OPENROUTER_API_KEY", "api.groq.com": "GROQ_API_KEY",
        }.get(httpx.URL(base_url).host, "OPENAI_COMPAT_API_KEY")
        self.api_key = os.getenv(key_name) if api_key is None else api_key

    async def _generate(self, system: str, user: str) -> str:
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        data = await _post(self.base_url + "/chat/completions", headers, {
            "model": self.model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        })
        return data["choices"][0]["message"]["content"]


class AnthropicProvider(_Provider):
    name = "anthropic"

    def __init__(self, model: str, api_key: str | None = None,
                 base_url: str = "https://api.anthropic.com"):
        super().__init__(model)
        self.base_url = base_url.rstrip("/")
        self.key_name = ("ANTHROPIC_API_KEY" if httpx.URL(base_url).host == "api.anthropic.com"
                         else "ANTHROPIC_COMPAT_API_KEY")
        self.api_key = api_key or os.getenv(self.key_name)

    async def _generate(self, system: str, user: str) -> str:
        if not self.api_key:
            raise ValueError(f"Set {self.key_name}")
        data = await _post(self.base_url + "/v1/messages", {
            "x-api-key": self.api_key, "anthropic-version": "2023-06-01",
        }, {
            "model": self.model, "max_tokens": 16384, "system": system,
            "messages": [{"role": "user", "content": user}],
        })
        return "".join(block["text"] for block in data["content"] if block.get("type") == "text")


class GeminiProvider(_Provider):
    name = "gemini"

    def __init__(self, model: str, api_key: str | None = None):
        super().__init__(model)
        self.api_key = api_key or os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")

    async def _generate(self, system: str, user: str) -> str:
        if not self.api_key:
            raise ValueError("Set GEMINI_API_KEY or GOOGLE_API_KEY")
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent"
        data = await _post(url, {"x-goog-api-key": self.api_key}, {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": {"responseMimeType": "application/json"},
        })
        return "".join(p.get("text", "") for p in data["candidates"][0]["content"]["parts"])


def _launcher(name: str) -> list[str]:
    if os.name == "nt":
        for ext in (".exe", ".cmd", ".ps1"):
            path = shutil.which(name + ext)
            if path:
                if ext == ".ps1":
                    return [shutil.which("pwsh") or "powershell.exe", "-NoProfile", "-File", path]
                return [path]
    return [name]


async def _run_cli(name: str, args: list[str], prompt: str, cwd: str) -> str:
    # Both commands read untrusted lyrics exclusively from stdin in an empty directory.
    process = await asyncio.create_subprocess_exec(
        *_launcher(name), *args, cwd=cwd, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(prompt.encode("utf-8")), 600)
    except (TimeoutError, asyncio.CancelledError):
        if process.returncode is None:
            process.kill()
        await process.wait()
        raise
    if process.returncode:
        raise RuntimeError(f"{name} exited {process.returncode}: {stderr.decode('utf-8', 'replace')[-600:]}")
    return stdout.decode("utf-8-sig")


class CodexCliProvider(_Provider):
    name = "codex-cli"

    def __init__(self, model: str = "gpt-6.3-astra", reasoning_effort: str = "high"):
        super().__init__(model)
        self.reasoning_effort = reasoning_effort

    async def _generate(self, system: str, user: str) -> str:
        with TemporaryDirectory() as tmp:
            output = Path(tmp) / "last.txt"
            stdout = await _run_cli("codex", [
                "exec", "--skip-git-repo-check", "--sandbox", "read-only", "--ephemeral",
                "--model", self.model, "-c", f'model_reasoning_effort="{self.reasoning_effort}"',
                "--output-last-message", str(output), "-",
            ], system + "\n" + user, tmp)
            return output.read_text(encoding="utf-8-sig") if output.exists() else stdout


class ClaudeCliProvider(_Provider):
    name = "claude-cli"

    def __init__(self, model: str = "claude-sonnet-5-6"):
        super().__init__(model)

    async def _generate(self, system: str, user: str) -> str:
        with TemporaryDirectory() as tmp:
            return await _run_cli("claude", [
                "-p", "--model", self.model, "--output-format", "text", "--tools", "",
                "--no-session-persistence",
            ], system + "\n" + user, tmp)
