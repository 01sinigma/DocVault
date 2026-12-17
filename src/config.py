"""Configuration loader and portable path resolver."""

from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

import tomli_w

ROOT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = ROOT_DIR / "config.toml"


def resolve_path(rel_or_abs: str | Path, root: Path = ROOT_DIR) -> Path:
    """Resolve a path relative to the harness root unless already absolute."""
    p = Path(rel_or_abs)
    return p if p.is_absolute() else (root / p).resolve()


@dataclass
class HarnessConfig:
    """Runtime configuration backed by config.toml."""

    raw: dict[str, Any]
    config_path: Path = DEFAULT_CONFIG_PATH
    root_dir: Path = ROOT_DIR

    @classmethod
    def load(cls, path: Path | None = None) -> "HarnessConfig":
        cfg_path = path or DEFAULT_CONFIG_PATH
        with cfg_path.open("rb") as fh:
            raw = tomllib.load(fh)
        return cls(raw=raw, config_path=cfg_path, root_dir=cfg_path.resolve().parent)

    def save(self) -> None:
        with self.config_path.open("wb") as fh:
            tomli_w.dump(self.raw, fh)

    def path(self, key: str) -> Path:
        return resolve_path(self.raw["paths"][key], self.root_dir)

    @property
    def inbox_dir(self) -> Path:
        return self.path("inbox_dir")

    @property
    def archive_dir(self) -> Path:
        return self.path("archive_dir")

    @property
    def originals_dir(self) -> Path:
        return resolve_path(self.raw.get("paths", {}).get("originals_dir", "data/originals"), self.root_dir)

    @property
    def parsed_dir(self) -> Path:
        return self.path("parsed_dir")

    @property
    def db_path(self) -> Path:
        return self.path("db_path")

    @property
    def ocria_cache_dir(self) -> Path:
        return self.path("ocria_cache_dir")

    @property
    def embedder_cache_dir(self) -> Path:
        return self.path("embedder_cache_dir")

    @property
    def reranker_cache_dir(self) -> Path:
        return resolve_path(self.raw.get("paths", {}).get("reranker_cache_dir", "models/reranker"), self.root_dir)

    @property
    def llm_dir(self) -> Path:
        return self.path("llm_dir")

    @property
    def mcp_configs_dir(self) -> Path:
        return self.path("mcp_configs_dir")

    @property
    def quarantine_dir(self) -> Path:
        return resolve_path(self.raw.get("paths", {}).get("quarantine_dir", "data/quarantine"), self.root_dir)

    @property
    def backups_dir(self) -> Path:
        return resolve_path(self.raw.get("paths", {}).get("backups_dir", "data/backups"), self.root_dir)

    @property
    def logs_dir(self) -> Path:
        return resolve_path(self.raw.get("paths", {}).get("logs_dir", "data/logs"), self.root_dir)

    @property
    def wheelhouse_dir(self) -> Path:
        return resolve_path(self.raw.get("paths", {}).get("wheelhouse_dir", "wheelhouse"), self.root_dir)

    @property
    def extra_inbox_dirs(self) -> list[Path]:
        items = self.raw.get("paths", {}).get("extra_inbox_dirs", ["INBOX_DROP_HERE"])
        out: list[Path] = []
        for item in items:
            s = str(item or "").strip()
            if s:
                out.append(resolve_path(s, self.root_dir))
        return out

    @property
    def all_inbox_dirs(self) -> list[Path]:
        seen: set[Path] = set()
        out: list[Path] = []
        for p in [self.inbox_dir, *self.extra_inbox_dirs]:
            rp = p.resolve()
            if rp not in seen:
                seen.add(rp)
                out.append(p)
        return out

    @property
    def obsidian_export_dir(self) -> Path:
        return resolve_path(self.raw.get("paths", {}).get("obsidian_export_dir", "data/obsidian_vault"), self.root_dir)

    @property
    def auto_sort_by_keywords(self) -> bool:
        return bool(self.raw.get("sorting", {}).get("auto_sort_by_keywords", True))

    @property
    def create_topic_subfolders_in_drop(self) -> bool:
        return bool(self.raw.get("sorting", {}).get("create_topic_subfolders_in_drop", True))

    @property
    def keep_original_copy(self) -> bool:
        return bool(self.raw.get("sorting", {}).get("keep_original_copy", True))

    @property
    def canonical_rename(self) -> bool:
        return bool(self.raw.get("sorting", {}).get("canonical_rename", True))

    @property
    def auto_export_obsidian(self) -> bool:
        return bool(self.raw.get("sorting", {}).get("auto_export_obsidian", True))

    @property
    def semantic_link_threshold(self) -> float:
        return float(self.raw.get("sorting", {}).get("semantic_link_threshold", 0.78))

    @property
    def semantic_link_top_k(self) -> int:
        return int(self.raw.get("sorting", {}).get("semantic_link_top_k", 3))

    @property
    def sorting_rules(self) -> dict[str, list[str]]:
        raw_rules = self.raw.get("sorting", {}).get("rules", {})
        if not isinstance(raw_rules, dict):
            return {}
        return {str(k): [str(p) for p in v if str(p).strip()] for k, v in raw_rules.items() if isinstance(v, list)}

    def classify_topic_by_rules(self, filename: str, text: str) -> str | None:
        """Score filename and text preview against keyword/regex sorting rules and pick the strongest match."""
        fn_lower = filename.lower()
        body_lower = text[:6000].lower()
        allowed = set(self.topic_categories)
        best_topic: str | None = None
        best_score = 0
        for topic, patterns in self.sorting_rules.items():
            if topic not in allowed:
                continue
            score = 0
            for pat in patterns:
                try:
                    if re.search(pat, fn_lower, re.IGNORECASE):
                        score += 2
                    if re.search(pat, body_lower, re.IGNORECASE):
                        score += 1
                except re.error:
                    continue
            if score > best_score:
                best_score = score
                best_topic = topic
        return best_topic

    @property
    def ocr_backend(self) -> str:
        return str(self.raw.get("ocr", {}).get("backend", "ocria-nano"))

    @property
    def max_pages(self) -> int:
        return int(self.raw.get("ocr", {}).get("max_pages", 100))

    @property
    def enable_vlm_page_screenshots(self) -> bool:
        return bool(self.raw.get("ocr", {}).get("enable_vlm_page_screenshots", True))

    @property
    def min_chars_per_page(self) -> int:
        return int(self.raw.get("ocr", {}).get("min_chars_per_page", 30))

    @property
    def enforce_local_only_in_mcp(self) -> bool:
        return bool(self.raw.get("security", {}).get("enforce_local_only_in_mcp", True))

    @property
    def allow_offline_mcp_override(self) -> bool:
        return bool(self.raw.get("security", {}).get("allow_offline_mcp_override", True))

    @property
    def export_local_only_to_obsidian(self) -> bool:
        return bool(self.raw.get("security", {}).get("export_local_only_to_obsidian", False))

    @property
    def restrict_ingest_sensitive_paths(self) -> bool:
        return bool(self.raw.get("security", {}).get("restrict_ingest_sensitive_paths", True))

    def set_security_option(self, key: str, value: Any) -> None:
        self.raw.setdefault("security", {})[key] = value
        self.save()

    @property
    def encrypt_vault(self) -> bool:
        return bool(self.raw.get("security", {}).get("encrypt_vault", False))

    @property
    def master_key_env(self) -> str:
        return str(self.raw.get("security", {}).get("master_key_env", "HARNESS_MASTER_KEY"))

    def resolve_master_key(self) -> str:
        return os.environ.get(self.master_key_env, "")

    @property
    def local_gguf_read_only(self) -> bool:
        return bool(self.raw.get("llm", {}).get("local_gguf_read_only", True))

    @property
    def reranker_enabled(self) -> bool:
        return bool(self.raw.get("reranker", {}).get("enabled", False))

    @property
    def reranker_backend(self) -> str:
        return str(self.raw.get("reranker", {}).get("backend", "fastembed"))

    @property
    def reranker_model_name(self) -> str:
        return str(self.raw.get("reranker", {}).get("model_name", "BAAI/bge-reranker-v2-m3-int8"))

    @property
    def reranker_llama_url(self) -> str:
        return str(self.raw.get("reranker", {}).get("llama_rerank_url", "http://127.0.0.1:8080/v1/rerank"))

    @property
    def reranker_candidate_pool(self) -> int:
        return int(self.raw.get("reranker", {}).get("candidate_pool", 25))

    @property
    def ner_enabled(self) -> bool:
        return bool(self.raw.get("ner", {}).get("enabled", False))

    @property
    def ner_model_name(self) -> str:
        return str(self.raw.get("ner", {}).get("model_name", "fastino/gliner2.5-multi-v1"))

    @property
    def ner_threshold(self) -> float:
        return float(self.raw.get("ner", {}).get("threshold", 0.4))

    @property
    def ner_labels(self) -> list[str]:
        raw = self.raw.get("ner", {}).get("labels", ["organization", "person", "deadline", "doctor", "clinic", "project", "address"])
        return [str(x) for x in raw]

    @property
    def model_idle_ttl_sec(self) -> float:
        return float(self.raw.get("performance", {}).get("model_idle_ttl_sec", 180))

    @property
    def ingest_sequential(self) -> bool:
        return bool(self.raw.get("performance", {}).get("ingest_sequential", True))

    @property
    def chunk_max_chars(self) -> int:
        return int(self.raw.get("performance", {}).get("chunk_max_chars", 1400))

    @property
    def chunk_overlap_chars(self) -> int:
        return int(self.raw.get("performance", {}).get("chunk_overlap_chars", 200))

    @property
    def backup_keep_count(self) -> int:
        return int(self.raw.get("server", {}).get("backup_keep_count", 3))

    @property
    def web_host(self) -> str:
        return str(self.raw.get("server", {}).get("web_host", "127.0.0.1"))

    @property
    def web_port(self) -> int:
        return int(self.raw.get("server", {}).get("web_port", 8765))

    @property
    def embedding_model_name(self) -> str:
        return str(self.raw.get("embeddings", {}).get("model_name", "intfloat/multilingual-e5-small"))

    @property
    def embedding_dimensions(self) -> int:
        return int(self.raw.get("embeddings", {}).get("dimensions", 384))

    @property
    def active_llm_profile_name(self) -> str:
        return str(self.raw.get("llm", {}).get("active_profile", "external_agent"))

    @property
    def active_llm_profile(self) -> dict[str, Any]:
        profiles = self.raw.get("llm", {}).get("profiles", {})
        return dict(profiles.get(self.active_llm_profile_name, {"kind": "none"}))

    @property
    def topic_categories(self) -> list[str]:
        return list(self.raw.get("topics", {}).get("categories", ["Без_темы"]))

    @property
    def default_topic(self) -> str:
        return str(self.raw.get("topics", {}).get("default_topic", "Без_темы"))

    def ensure_topic_registered(self, topic: str) -> str:
        """Normalize topic (supports nested 'Topic/Subtopic'), register in config.toml, and create folders."""
        raw_parts = [p.strip() for p in str(topic or "").replace("\\", "/").split("/") if p.strip() and p.strip() not in {".", ".."}]
        clean_parts = [re.sub(r"[^\w\- ]+", "_", p, flags=re.UNICODE).strip() for p in raw_parts]
        clean_parts = [p for p in clean_parts if p]
        normalized = "/".join(clean_parts) if clean_parts else self.default_topic

        cats = self.raw.setdefault("topics", {}).setdefault("categories", [self.default_topic])
        if normalized not in cats:
            cats.append(normalized)
            self.save()

        arch_target = self.archive_dir.joinpath(*clean_parts) if clean_parts else (self.archive_dir / self.default_topic)
        arch_target.mkdir(parents=True, exist_ok=True)
        if self.create_topic_subfolders_in_drop and normalized != self.default_topic and clean_parts:
            for extra_dir in self.extra_inbox_dirs:
                extra_dir.joinpath(*clean_parts).mkdir(parents=True, exist_ok=True)
        return normalized

    def set_active_llm_profile(self, profile_name: str) -> None:
        profiles = self.raw.get("llm", {}).get("profiles", {})
        if profile_name not in profiles:
            raise ValueError(f"Unknown LLM profile: {profile_name}")
        self.raw.setdefault("llm", {})["active_profile"] = profile_name
        self.save()

    def update_profile(self, profile_name: str, updates: dict[str, Any]) -> None:
        profiles = self.raw.setdefault("llm", {}).setdefault("profiles", {})
        profile = profiles.setdefault(profile_name, {})
        profile.update(updates)
        self.save()

    def resolve_api_key(self, profile: dict[str, Any]) -> str:
        env_name = profile.get("api_key_env")
        if env_name and os.environ.get(env_name):
            return os.environ[env_name]
        return str(profile.get("api_key", ""))

    def ensure_directories(self) -> None:
        for key in (
            "inbox_dir",
            "archive_dir",
            "parsed_dir",
            "ocria_cache_dir",
            "embedder_cache_dir",
            "llm_dir",
            "mcp_configs_dir",
        ):
            self.path(key).mkdir(parents=True, exist_ok=True)
        for extra_dir in self.extra_inbox_dirs:
            extra_dir.mkdir(parents=True, exist_ok=True)
            priv_dir = extra_dir / "_PRIVATE"
            priv_dir.mkdir(parents=True, exist_ok=True)
            priv_guide = priv_dir / "_README.txt"
            if not priv_guide.exists():
                priv_guide.write_text(
                    "ПРИВАТНАЯ ПАПКА ЗАГРУЗКИ (INBOX_DROP_HERE/_PRIVATE)\n"
                    "=====================================================\n\n"
                    "Любой файл, положенный в эту папку (или в её подпапки вроде _PRIVATE/Медицина/),\n"
                    "с первой секунды индексируется с флагом privacy_level = 'local_only':\n"
                    "• Он ПОЛНОСТЬЮ СКРЫТ от облачных AI-агентов по MCP.\n"
                    "• Он виден вам локально в Web UI (http://127.0.0.1:8765) и для оффлайн-моделей.\n"
                    "• Вложения писем .eml и файлы внутри .zip отсюда также автоматически становятся local_only.\n",
                    encoding="utf-8",
                )
            if self.create_topic_subfolders_in_drop:
                for topic in self.topic_categories:
                    if topic != self.default_topic:
                        (extra_dir / topic).mkdir(parents=True, exist_ok=True)
                guide = extra_dir / "_КАК_ЗАГРУЖАТЬ.txt"
                if not guide.exists():
                    guide.write_text(
                        "КАК ПОЛЬЗОВАТЬСЯ ПАПКОЙ ИМПОРТА (INBOX_DROP_HERE)\n"
                        "=====================================================\n\n"
                        "1. Бросьте файл прямо в корень этой папки — харнес сам разберёт PDF/Office/EML/ZIP,\n"
                        "   распознает текст/таблицы, извлечёт реквизиты и автоматически отсортирует в тему.\n"
                        "2. Если нужно задать тему принудительно — положите файл сразу в нужную подпапку\n"
                        "   (например: Договоры/, Финансы/, Госорганы_и_Справки/, Кадры/, Техдокументация/, Переписка/).\n"
                        "3. Приватные файлы (скрыть от облачного MCP с первой секунды): кладите в подпапку _PRIVATE/\n"
                        "   (или _PRIVATE/<Тема>/).\n"
                        "4. Подпапка 'data/inbox/' работает точно так же — можно складывать файлы в любое из мест.\n"
                        "5. После импорта оригиналы аккуратно раскладываются в data/archive/<тема>/,\n"
                        "   дубликаты в data/archive/_duplicates/, а битые/запароленные файлы — в data/quarantine/.\n",
                        encoding="utf-8",
                    )
        self.quarantine_dir.mkdir(parents=True, exist_ok=True)
        self.reranker_cache_dir.mkdir(parents=True, exist_ok=True)
        self.originals_dir.mkdir(parents=True, exist_ok=True)
        self.backups_dir.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.obsidian_export_dir.mkdir(parents=True, exist_ok=True)
        self.wheelhouse_dir.mkdir(parents=True, exist_ok=True)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        for topic in self.topic_categories:
            (self.archive_dir / topic).mkdir(parents=True, exist_ok=True)
