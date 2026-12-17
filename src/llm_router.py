"""Swappable LLM router supporting external-agent-only mode, local llama-server GGUF, Ollama, and OpenAI API."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

import httpx

from .config import HarnessConfig


@dataclass
class AnalysisResult:
    topic: str
    summary: str
    quality_tier: str
    quality_warning: str


class LLMRouter:
    """Routes optional classification/summarization/chat to the configured LLM profile."""

    def __init__(self, cfg: HarnessConfig) -> None:
        self.cfg = cfg

    @property
    def profile_name(self) -> str:
        return self.cfg.active_llm_profile_name

    @property
    def profile(self) -> dict[str, Any]:
        return self.cfg.active_llm_profile

    @property
    def is_llm_active(self) -> bool:
        return self.profile.get("kind", "none") != "none"

    def quality_metadata(self) -> tuple[str, str]:
        """Return (quality_tier, quality_warning) reflecting model capability."""
        pname = self.profile_name
        prof = self.profile
        if prof.get("kind", "none") == "none":
            return (
                "raw:no_llm",
                "Обработано без локальной LLM (только OCRia-nano + Regex + индексы). Ожидает анализа внешним агентом по MCP.",
            )
        if pname == "local_gguf":
            warn = prof.get(
                "quality_warning",
                "Упрощённая локальная модель (Qwen2.5-3B) — возможны неточности, рекомендуется перепроверка внешним агентом.",
            )
            return ("draft:local_llm", warn)
        return (f"auto:{pname}", str(prof.get("quality_warning", "")))

    def chat(self, messages: list[dict[str, str]], temperature: float = 0.2, max_tokens: int = 1200) -> str:
        prof = self.profile
        if prof.get("kind", "none") == "none":
            raise RuntimeError(
                "Активный профиль LLM = 'external_agent' (без локальной LLM). "
                "Используйте внешнего агента по MCP или переключите профиль в config.toml / setup.py."
            )
        base_url = str(prof["base_url"]).rstrip("/")
        model = str(prof["model"])
        api_key = self.cfg.resolve_api_key(prof)
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        payload = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        with httpx.Client(timeout=120.0) as client:
            resp = client.post(f"{base_url}/chat/completions", headers=headers, json=payload)
            resp.raise_for_status()
            data = resp.json()
        return str(data["choices"][0]["message"]["content"]).strip()

    def classify_and_summarize(self, filename: str, preview_text: str) -> AnalysisResult:
        """Optionally classify topic & summarize. Falls back cleanly if no local LLM is configured/running."""
        categories = self.cfg.topic_categories
        default_topic = self.cfg.default_topic
        tier, warning = self.quality_metadata()

        if not self.is_llm_active:
            return AnalysisResult(
                topic=default_topic,
                summary="Ожидает анализа внешним агентом по MCP (индексирован текст, таблицы, сущности и векторы).",
                quality_tier=tier,
                quality_warning=warning,
            )

        if self.profile_name == "local_gguf" and self.cfg.local_gguf_read_only:
            return AnalysisResult(
                topic=default_topic,
                summary="Индексирован для поиска (локальная LLM в режиме read-only; анализ ожидает сильного внешнего агента по MCP).",
                quality_tier="raw:no_llm",
                quality_warning="Обработано без автозаписи от локальной LLM (read-only режим). Для точной раскладки подключите внешнего агента по MCP.",
            )

        prompt = (
            "Ты анализируешь документ для архива. Ответь СТРОГО в JSON без markdown-обёрток:\n"
            '{"topic": "<одна категория из списка>", "summary": "<кратко 2-3 предложения на русском: что за документ, стороны, суть, ключевые суммы/даты>"}\n'
            f"Допустимые категории: {', '.join(categories)}\n"
            f"Имя файла: {filename}\n"
            f"Начало документа:\n{preview_text[:5000]}"
        )
        try:
            raw = self.chat([{"role": "user", "content": prompt}], temperature=0.1, max_tokens=400)
            match = re.search(r"\{.*\}", raw, re.DOTALL)
            parsed = json.loads(match.group(0) if match else raw)
            topic = str(parsed.get("topic", default_topic)).strip()
            if topic not in categories:
                topic = default_topic
            summary = str(parsed.get("summary", "")).strip() or "Черновое описание не сформировано."
            return AnalysisResult(topic=topic, summary=summary, quality_tier=tier, quality_warning=warning)
        except Exception as exc:
            return AnalysisResult(
                topic=default_topic,
                summary=f"Не удалось вызвать LLM ({self.profile_name}: {exc}). Требуется разбор внешним агентом.",
                quality_tier="raw:no_llm",
                quality_warning="Локальная/удалённая LLM недоступна при загрузке; требуется анализ внешним агентом по MCP.",
            )
