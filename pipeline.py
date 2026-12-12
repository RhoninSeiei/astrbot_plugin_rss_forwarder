import asyncio
import json
import os
import re
from html import unescape
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener

from astrbot.api import logger

from .proxy_observation import urllib_proxy_handlers

from .config import DEFAULT_AGGREGATE_PROMPT, DEFAULT_DAILY_DIGEST_PROMPT, RSSConfig


class FeedPipeline:
    """处理层：负责在分发前对条目进行可选增强。"""

    GITHUB_MODELS_ENDPOINT = "https://models.github.ai/inference/chat/completions"
    GOOGLE_TRANSLATE_ENDPOINT = "https://translation.googleapis.com/language/translate/v2"
    _TAG_RE = re.compile(r"<[^>]+>")
    _SPACE_RE = re.compile(r"\s+")
    _HAN_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
    _KANA_RE = re.compile(r"[\u3041-\u3096\u30a1-\u30fa\uff66-\uff9f]")

    def __init__(self, context, config: RSSConfig) -> None:
        self.context = context
        self._config = config

    async def process(self, entry: dict[str, Any]) -> dict[str, Any]:
        """执行分发前处理，失败时始终回退到清洗后的原文。"""
        if not self._translation_enabled():
            return entry

        source = self._extract_source_fields(entry)
        if not source["title"] and not source["summary"]:
            return entry

        enriched = dict(entry)
        enriched.setdefault("_source_title", source.get("title", ""))
        enriched.setdefault("_source_summary", source.get("summary", ""))

        (
            translated,
            selected_engine,
            llm_reason,
            github_reason,
            google_reason,
        ) = await self._translate_fields(entry, source)
        if not translated:
            translated = self._build_fallback_fields(source)
            selected_engine = "fallback"

        logger.info(
            "translation item=%s engine=%s llm=%s google=%s github=%s",
            self._item_ref(entry),
            selected_engine,
            llm_reason or "-",
            google_reason or "-",
            github_reason or "-",
        )

        if translated.get("title"):
            enriched["title"] = translated["title"]
        if translated.get("summary"):
            enriched["summary"] = translated["summary"]
        return enriched

    async def diagnose_translation(self, entry: dict[str, Any] | None = None) -> dict[str, Any]:
        """执行翻译链路自检，不触发消息分发。"""
        sample = dict(entry or {})
        sample.setdefault("title", "RSS translation diagnostic title")
        sample.setdefault("summary", "This is a translation diagnostics message from RSS forwarder.")

        source = self._extract_source_fields(sample)
        input_text = self._build_input_text(source)

        report: dict[str, Any] = {
            "input_chars": len(input_text),
            "selected_engine": "fallback",
            "llm": {
                "enabled": bool(self._config.llm_enabled),
                "timeout_seconds": int(self._config.llm_timeout_seconds),
                "provider_id": "",
                "ok": False,
                "latency_ms": 0,
                "error": "",
                "preview": "",
            },
            "google": {
                "enabled": bool(self._config.google_translate_enabled),
                "timeout_seconds": int(self._config.google_translate_timeout_seconds),
                "target_lang": str(self._config.google_translate_target_lang),
                "ok": False,
                "latency_ms": 0,
                "error": "",
                "preview": "",
            },
            "github": {
                "enabled": bool(self._config.github_models_enabled),
                "timeout_seconds": int(self._config.github_models_timeout_seconds),
                "model": str(self._config.github_models_model),
                "token_source": "",
                "ok": False,
                "latency_ms": 0,
                "error": "",
                "preview": "",
            },
        }

        if not input_text:
            report["error"] = "empty_input"
            return report

        provider_id = await self._resolve_provider_id(sample)
        report["llm"]["provider_id"] = provider_id
        report["github"]["token_source"] = self._github_token_source()

        llm_fields: dict[str, str] = {}
        if self._config.llm_enabled:
            loop = asyncio.get_running_loop()
            start = loop.time()
            llm_fields, llm_reason = await self._try_llm_translate_fields(sample, source)
            report["llm"]["latency_ms"] = int((loop.time() - start) * 1000)
            if llm_fields:
                report["llm"]["ok"] = True
                report["llm"]["preview"] = self._compose_preview(llm_fields)
                report["llm"]["error"] = ""
                report["selected_engine"] = "llm"
                report["google"]["error"] = "skipped_after_llm_success"
                report["github"]["error"] = "skipped_after_llm_success"
                return report
            report["llm"]["error"] = llm_reason
        elif provider_id:
            report["llm"]["error"] = "llm_disabled"
        else:
            report["llm"]["error"] = "llm_disabled_or_provider_missing"

        if self._config.google_translate_enabled:
            loop = asyncio.get_running_loop()
            start = loop.time()
            google_fields, google_reason = await self._try_google_translate_fields(source)
            report["google"]["latency_ms"] = int((loop.time() - start) * 1000)
            if google_fields:
                report["google"]["ok"] = True
                report["google"]["preview"] = self._compose_preview(google_fields)
                report["google"]["error"] = ""
                report["selected_engine"] = "google"
                report["github"]["error"] = "skipped_after_google_success"
                return report
            report["google"]["error"] = google_reason
        else:
            report["google"]["error"] = "google_disabled"

        if self._config.github_models_enabled:
            loop = asyncio.get_running_loop()
            start = loop.time()
            github_fields, github_reason = await self._try_github_models_translate_fields(source)
            report["github"]["latency_ms"] = int((loop.time() - start) * 1000)
            if github_fields:
                report["github"]["ok"] = True
                report["github"]["preview"] = self._compose_preview(github_fields)
                report["github"]["error"] = ""
                report["selected_engine"] = "github_models"
            else:
                report["github"]["error"] = github_reason
        else:
            report["github"]["error"] = "github_models_disabled"

        return report

    async def build_daily_digest_content(
        self,
        digest: dict[str, Any],
        items: list[dict[str, Any]],
        *,
        unified_msg_origin: str = "",
    ) -> dict[str, str]:
        prepared_items = self._prepare_digest_items(
            items,
            limit=int(digest.get("max_items", 20) or 20),
        )
        if not prepared_items:
            return {
                "content": "",
                "engine": "empty",
                "llm_reason": "empty_items",
            }

        digest_entry = {"unified_msg_origin": str(unified_msg_origin or "").strip()}
        llm_reason = "llm_disabled"
        if self._config.llm_enabled:
            content, llm_reason = await self._try_llm_daily_digest_content(
                digest_entry,
                digest,
                prepared_items,
            )
            if content:
                return {
                    "content": content,
                    "engine": "llm",
                    "llm_reason": llm_reason,
                }

        if self._config.google_translate_enabled or self._config.github_models_enabled:
            await self._translate_digest_titles(prepared_items)
        return {
            "content": self._build_daily_digest_fallback_text(prepared_items),
            "engine": "fallback",
            "llm_reason": llm_reason,
        }


    async def build_aggregate_content(
        self,
        job: dict[str, Any],
        items: list[dict[str, Any]],
        *,
        unified_msg_origin: str = "",
    ) -> dict[str, Any]:
        prepared_items = self._prepare_aggregate_items(
            items,
            limit=int(job.get("aggregate_max_items", len(items)) or len(items) or 1),
        )
        if not prepared_items:
            return {
                "title": "RSS 聚合",
                "content": "",
                "sections": [],
                "engine": "empty",
                "llm_reason": "empty_items",
            }

        llm_reason = "llm_disabled"
        if self._config.llm_enabled:
            parsed, llm_reason = await self._try_llm_aggregate_content(
                job,
                prepared_items,
                unified_msg_origin=unified_msg_origin,
            )
            if parsed:
                parsed["engine"] = "llm"
                parsed["llm_reason"] = llm_reason
                return parsed

        fallback_items = prepared_items
        if self._translation_enabled():
            fallback_items = await self._translate_aggregate_fallback_items(items, prepared_items)
        fallback = self._build_aggregate_fallback_payload(fallback_items)
        fallback["llm_reason"] = llm_reason
        return fallback

    async def _try_llm_aggregate_content(
        self,
        job: dict[str, Any],
        items: list[dict[str, Any]],
        *,
        unified_msg_origin: str = "",
    ) -> tuple[dict[str, Any] | None, str]:
        provider_id = await self._resolve_aggregate_provider_id(job, unified_msg_origin=unified_msg_origin)
        if not provider_id:
            return None, "provider_missing"

        text, reason = await self._generate_text(
            provider_id, self._build_aggregate_prompt(job, items), self._aggregate_llm_timeout_seconds(job),
        )
        if not text:
            return None, reason
        parsed = self._parse_aggregate_result(text, items)
        if not parsed:
            return None, "invalid_payload"
        if not self._expects_chinese(job.get("aggregate_prompt_template")):
            return parsed, "ok"

        sections = parsed["sections"]
        untranslated = [section for section in sections if self._untranslated_fields(section)]
        if len(untranslated) == len(sections):
            return None, "untranslated"
        if untranslated:
            # Preserve usable sections, including model-merged indices and their chosen images.
            recovered = await self._translate_aggregate_fallback_items(untranslated, untranslated)
            for section, replacement in zip(untranslated, recovered):
                section.update(replacement)
            parsed["content"] = self._build_aggregate_content_text(sections)
        if self._looks_foreign(parsed["title"]):
            parsed["title"] = self._build_aggregate_title_from_sections(sections)
        return parsed, "partial_translation" if untranslated else "ok"

    async def _translate_fields(
        self,
        entry: dict[str, Any],
        source: dict[str, str],
    ) -> tuple[dict[str, str], str, str, str, str]:
        llm_reason = "llm_disabled"
        github_reason = "github_models_disabled"
        google_reason = "google_disabled"

        if self._config.llm_enabled:
            llm_fields, llm_reason = await self._try_llm_translate_fields(entry, source)
            if llm_fields:
                return (
                    llm_fields,
                    "llm",
                    llm_reason,
                    "skipped_after_llm_success",
                    "skipped_after_llm_success",
                )

        if self._config.google_translate_enabled:
            google_fields, google_reason = await self._try_google_translate_fields(source)
            if google_fields:
                return google_fields, "google", llm_reason, "skipped_after_google_success", google_reason

        if self._config.github_models_enabled:
            github_fields, github_reason = await self._try_github_models_translate_fields(source)
            if github_fields:
                return github_fields, "github_models", llm_reason, github_reason, google_reason

        return {}, "fallback", llm_reason, github_reason, google_reason

    async def _try_llm_daily_digest_content(
        self,
        entry: dict[str, Any],
        digest: dict[str, Any],
        items: list[dict[str, str]],
    ) -> tuple[str, str]:
        provider_id = await self._resolve_provider_id(entry)
        if not provider_id:
            return "", "provider_missing"

        text, reason = await self._generate_text(
            provider_id, self._build_daily_digest_prompt(digest, items),
            self._daily_digest_llm_timeout_seconds(digest),
        )
        if not text:
            return "", reason
        generated_text = self._sanitize_daily_digest_text(text)
        if not generated_text:
            return "", "invalid_payload"
        if self._expects_chinese(digest.get("prompt_template")):
            # A Chinese feed name in a numbered source label is not a translation.
            body = re.sub(r"(?m)^\s*(?:\d+[.、)]\s*)?\[[^\]\n]*\]\s*", "", generated_text)
            if not self._HAN_RE.search(body) or self._looks_foreign(body):
                return "", "untranslated"
        return generated_text, "ok"

    async def _generate_text(self, provider_id: str, prompt: str, timeout: float) -> tuple[str, str]:
        llm_kwargs: dict[str, Any] = {
            "chat_provider_id": provider_id,
            "prompt": prompt,
        }
        profile = str(self._config.llm_profile or "").strip()
        if profile:
            llm_kwargs["profile"] = profile
        llm_kwargs.update(self._build_llm_proxy_kwargs())

        try:
            result = await asyncio.wait_for(self.context.llm_generate(**llm_kwargs), timeout=timeout)
            text = self._extract_generated_text(result)
        except asyncio.TimeoutError:
            return "", "timeout"
        except Exception as exc:
            return "", f"exception:{type(exc).__name__}"
        return (text, "ok") if text else ("", "invalid_payload")

    async def _try_llm_translate_fields(
        self,
        entry: dict[str, Any],
        source: dict[str, str],
    ) -> tuple[dict[str, str], str]:
        provider_id = await self._resolve_provider_id(entry)
        if not provider_id:
            logger.warning("llm enabled but no available provider id, skip llm enrich")
            return {}, "provider_missing"

        text, reason = await self._generate_text(
            provider_id, self._build_prompt(source), self._config.llm_timeout_seconds,
        )
        if not text:
            return {}, reason
        return self._validate_translation(self._parse_llm_translation(text))

    async def _try_github_models_translate_fields(
        self,
        source: dict[str, str],
    ) -> tuple[dict[str, str], str]:
        token = self._resolve_github_models_token()
        if not token:
            logger.warning(
                "github_models_enabled=true but no GitHub token is available, skip github models"
            )
            return {}, "token_missing"

        title = source.get("title", "")
        summary = source.get("summary", "")
        if not title and not summary:
            return {}, "source_empty"

        try:
            translated = await asyncio.wait_for(
                asyncio.to_thread(self._github_models_translate_blocking, source, token),
                timeout=self._config.github_models_timeout_seconds,
            )
        except asyncio.TimeoutError:
            logger.warning(
                "github models translate timeout after %ss",
                self._config.github_models_timeout_seconds,
            )
            return {}, "timeout"
        except Exception as exc:
            return {}, self._translation_error(exc)

        return self._validate_translation(self._parse_llm_translation(translated))

    @staticmethod
    def _translation_error(exc: Exception) -> str:
        cause = exc.__cause__ or exc
        if isinstance(cause, HTTPError):
            return f"http:{cause.code}"
        return f"exception:{type(cause).__name__}"

    @staticmethod
    def _expects_chinese(template: str | None) -> bool:
        # Custom prompts may deliberately request a different language.
        return not template or not template.strip() or "中文" in template

    @classmethod
    def _looks_foreign(cls, text: str) -> bool:
        if cls._KANA_RE.search(text):
            # Quoted game/product names can retain their original spelling.
            prose = re.sub(r"《[^》\n]*》|「[^」\n]*」", "", text)
            if cls._KANA_RE.search(prose) or not cls._HAN_RE.search(prose):
                return True
        if cls._HAN_RE.search(text):
            return False
        # A product name such as "RTX 5090" can accompany valid Chinese prose.
        return sum(not word.isupper() for word in re.findall(r"[a-zA-Z]+", text)) >= 2 or bool(
            re.search(r"[\u0400-\u04ff\uac00-\ud7af]", text)
        )

    @classmethod
    def _untranslated_fields(cls, fields: dict[str, str]) -> bool:
        title, summary = fields["title"], fields["summary"]
        return (
            not cls._HAN_RE.search(title + summary)
            or cls._looks_foreign(title)
            or cls._looks_foreign(summary)
        )

    @classmethod
    def _validate_translation(
        cls, parsed: dict[str, str] | None, *, expect_chinese: bool = True,
    ) -> tuple[dict[str, str], str]:
        if not parsed or not all(isinstance(parsed.get(key), str) for key in ("title", "summary")):
            return {}, "invalid_payload"
        fields = {key: cls._sanitize_text(parsed[key]) for key in ("title", "summary")}
        if not all(fields.values()):
            return {}, "empty_fields"
        if expect_chinese and cls._untranslated_fields(fields):
            return {}, "untranslated"
        return fields, "ok"

    def _google_targets_chinese(self) -> bool:
        return self._config.google_translate_target_lang.lower().replace("_", "-").split("-")[0] == "zh"

    async def _try_google_translate_fields(self, source: dict[str, str]) -> tuple[dict[str, str], str]:
        title, summary = source.get("title", ""), source.get("summary", "")
        if not title and not summary:
            return {}, "source_empty"
        texts = [title, summary] if title and summary and title != summary else [title or summary]
        translated, reason = await self._google_texts(texts)
        if not translated:
            return {}, reason
        fields, reason = self._validate_translation(
            {"title": translated[0], "summary": translated[-1]},
            expect_chinese=self._google_targets_chinese(),
        )
        if not title:
            fields.pop("title", None)
        return fields, reason

    async def _google_texts(self, texts: list[str]) -> tuple[list[str], str]:
        api_key = str(self._config.google_translate_api_key or "").strip()
        if not api_key:
            return [], "api_key_missing"

        try:
            translated = await asyncio.wait_for(
                asyncio.to_thread(self._google_translate_batch_blocking, texts),
                timeout=self._config.google_translate_timeout_seconds,
            )
        except asyncio.TimeoutError:
            return [], "timeout"
        except Exception as exc:
            return [], self._translation_error(exc)
        if not isinstance(translated, list) or len(translated) != len(texts):
            return [], "invalid_payload"
        return [t if isinstance(t, str) else "" for t in translated], "ok"

    def _github_models_translate_blocking(
        self,
        source: dict[str, str],
        token: str,
    ) -> str:
        prompt = self._build_prompt(source)
        body = json.dumps(
            {
                "model": self._config.github_models_model,
                "messages": [{"role": "user", "content": prompt}],
                "response_format": {"type": "json_object"},
            }
        ).encode("utf-8")

        req = Request(
            url=self.GITHUB_MODELS_ENDPOINT,
            data=body,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "X-GitHub-Api-Version": "2022-11-28",
                "Content-Type": "application/json",
                "User-Agent": "astrbot_plugin_rss_forwarder/0.5.0 (+https://github.com/RhoninSeiei/astrbot_plugin_rss_forwarder)",
            },
            method="POST",
        )

        opener = self._build_github_models_opener()
        timeout = self._config.github_models_timeout_seconds
        try:
            with opener.open(req, timeout=timeout) as resp:  # noqa: S310
                raw = resp.read().decode("utf-8", errors="ignore")
        except HTTPError as exc:
            exc.close()
            raise RuntimeError(f"github models http error {exc.code}") from exc
        except URLError as exc:
            raise RuntimeError(f"github models network error: {exc}") from exc

        data = json.loads(raw)
        choices = data.get("choices") or []
        if not isinstance(choices, list) or not choices:
            return ""

        message = choices[0].get("message") or {}
        content = message.get("content", "")
        return str(content or "").strip()

    def _google_translate_batch_blocking(self, texts: list[str]) -> list[str]:
        payload: list[tuple[str, str]] = []
        for text in texts:
            value = str(text or "").strip()
            if value:
                payload.append(("q", value))
        payload.extend(
            [
                ("target", self._config.google_translate_target_lang),
                ("format", "text"),
                ("key", self._config.google_translate_api_key),
            ]
        )
        body = urlencode(payload, doseq=True).encode("utf-8")

        req = Request(
            url=self.GOOGLE_TRANSLATE_ENDPOINT,
            data=body,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": "astrbot_plugin_rss_forwarder/0.5.0 (+https://github.com/RhoninSeiei/astrbot_plugin_rss_forwarder)",
            },
            method="POST",
        )

        opener = self._build_google_opener()
        timeout = self._config.google_translate_timeout_seconds
        try:
            with opener.open(req, timeout=timeout) as resp:  # noqa: S310
                raw = resp.read().decode("utf-8", errors="ignore")
        except HTTPError as exc:
            exc.close()
            raise RuntimeError(f"google translate http error {exc.code}") from exc
        except URLError as exc:
            raise RuntimeError(f"google translate network error: {exc}") from exc

        data = json.loads(raw)
        if isinstance(data, dict) and data.get("error"):
            message = str((data.get("error") or {}).get("message", "unknown error"))
            raise RuntimeError(f"google translate api error: {message}")

        translations = ((data.get("data") or {}).get("translations") or []) if isinstance(data, dict) else []
        if not isinstance(translations, list):
            return []

        output: list[str] = []
        for item in translations:
            # Keep empty slots: dropping one would associate later titles with the wrong news.
            text = item.get("translatedText") if isinstance(item, dict) else None
            output.append(text if isinstance(text, str) else "")
        return output

    def _build_google_opener(self):
        return self._build_proxy_opener(
            self._config.google_translate_proxy_mode,
            self._config.google_translate_proxy_url,
        )

    def _build_github_models_opener(self):
        return self._build_proxy_opener(
            self._config.github_models_proxy_mode,
            self._config.github_models_proxy_url,
            target="github",
        )

    def _build_proxy_opener(self, mode: str, proxy_url: str, *, target="generic"):
        normalized_mode = str(mode or "system").strip().lower()
        normalized_proxy_url = str(proxy_url or "").strip()

        if normalized_mode == "off":
            return build_opener(ProxyHandler({}))

        if normalized_mode == "custom":
            if not normalized_proxy_url:
                return build_opener(ProxyHandler({}))
            return build_opener(
                ProxyHandler(
                    {"http": normalized_proxy_url, "https": normalized_proxy_url}
                ),
                *urllib_proxy_handlers(self.context, target=target),
            )

        return build_opener()

    def _build_llm_proxy_kwargs(self) -> dict[str, Any]:
        mode = str(self._config.llm_proxy_mode or "system").strip().lower()
        proxy_url = str(self._config.llm_proxy_url or "").strip()

        if mode == "custom" and proxy_url:
            return {"proxy": proxy_url, "trust_env": False}
        if mode == "off":
            return {"trust_env": False}
        return {}


    def _build_aggregate_prompt(self, job: dict[str, Any], items: list[dict[str, Any]]) -> str:
        template = (
            str(job.get("aggregate_prompt_template", DEFAULT_AGGREGATE_PROMPT)).strip()
            or DEFAULT_AGGREGATE_PROMPT
        )
        payload = json.dumps(items, ensure_ascii=False, indent=2)
        values = {
            "job_id": str(job.get("id", "") or "").strip(),
            "max_items": int(job.get("aggregate_max_items", len(items)) or len(items)),
            "items": payload,
        }
        try:
            return template.format(**values)
        except Exception:
            return DEFAULT_AGGREGATE_PROMPT.format(**values)

    async def _translate_aggregate_fallback_items(
        self,
        items: list[dict[str, Any]],
        prepared_items: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        translated_items: list[dict[str, Any]] = []
        for raw_item, prepared in zip(items, prepared_items):
            source = self._extract_source_fields(raw_item)
            if not source["title"] and not source["summary"]:
                translated_items.append(dict(prepared))
                continue

            translated: dict[str, str] = {}
            selected_engine = "fallback"
            llm_reason = "skipped_for_aggregate_fallback"
            google_reason = "google_disabled"
            github_reason = "github_models_disabled"

            if self._config.google_translate_enabled:
                translated, google_reason = await self._try_google_translate_fields(source)
                if translated:
                    selected_engine = "google"

            if not translated and self._config.github_models_enabled:
                translated, github_reason = await self._try_github_models_translate_fields(source)
                if translated:
                    selected_engine = "github_models"

            if not translated:
                translated = self._build_fallback_fields(source)

            enriched = dict(prepared)
            if translated.get("title"):
                enriched["title"] = translated["title"]
            if translated.get("summary"):
                enriched["summary"] = translated["summary"]
            translated_items.append(enriched)

            logger.info(
                "aggregate fallback translation item=%s engine=%s llm=%s google=%s github=%s",
                self._item_ref(raw_item),
                selected_engine,
                llm_reason,
                google_reason,
                github_reason,
            )

        if len(translated_items) < len(prepared_items):
            translated_items.extend(dict(item) for item in prepared_items[len(translated_items) :])
        return translated_items

    def _prepare_aggregate_items(self, items: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
        prepared: list[dict[str, Any]] = []
        for index, item in enumerate(items[: max(limit, 1)], start=1):
            title = self._sanitize_text(str(item.get("title", "") or ""))
            source = self._sanitize_text(
                str(item.get("feed_title", "") or item.get("source", "") or "")
            )
            summary = self._sanitize_text(str(item.get("summary", "") or item.get("content", "") or ""))
            if len(summary) > 260:
                summary = summary[:259].rstrip() + "…"
            image_url = self._first_item_image_url(item)
            image_path = self._first_item_image_path(item)
            prepared.append(
                {
                    "index": index,
                    "source": source or "未知来源",
                    "title": title or "(无标题)",
                    "summary": summary,
                    "link": str(item.get("link", "") or "").strip(),
                    "published_at": str(item.get("published_at", "") or "").strip(),
                    "proxy_url": str(item.get("proxy_url", "") or "").strip(),
                    "image_url": image_url,
                    "image_path": image_path,
                }
            )
        return prepared

    def _parse_aggregate_result(
        self,
        text: str,
        items: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        raw = str(text or "").strip()
        if not raw:
            return None
        stripped = self._strip_code_fence(raw)
        candidates = [stripped]
        first = stripped.find("{")
        last = stripped.rfind("}")
        if first != -1 and last != -1 and first < last:
            candidates.append(stripped[first : last + 1])

        data = None
        for candidate in candidates:
            try:
                loaded = json.loads(candidate)
            except Exception:
                continue
            if isinstance(loaded, dict):
                data = loaded
                break
        if not isinstance(data, dict):
            return None

        raw_title = data.get("title")
        title = self._sanitize_text(raw_title) if isinstance(raw_title, str) else ""
        sections_raw = data.get("sections")
        if not isinstance(sections_raw, list):
            return None
        sections: list[dict[str, Any]] = []
        for section_raw in sections_raw:
            if not isinstance(section_raw, dict):
                continue
            if any(not isinstance(section_raw.get(key, ""), str) for key in ("title", "summary")):
                return None
            section_title = self._sanitize_text(section_raw.get("title", ""))
            summary = self._sanitize_text(section_raw.get("summary", ""))
            indices = self._aggregate_item_indices(section_raw.get("item_indices"), max_index=len(items))
            image_index = self._aggregate_image_index(section_raw.get("image_index"), indices)
            image_url = self._image_url_for_index(items, image_index)
            image_path = self._image_path_for_index(items, image_index)
            source = self._aggregate_sources_for_indices(items, indices)
            link = self._aggregate_link_for_indices(items, indices)
            proxy_url = self._aggregate_proxy_for_index(items, image_index)
            if not section_title and not summary:
                continue
            sections.append(
                {
                    "title": section_title or summary,
                    "summary": summary or section_title,
                    "item_indices": indices,
                    "source": source,
                    "link": link,
                    "proxy_url": proxy_url,
                    "image_url": image_url,
                    "image_path": image_path,
                }
            )
        if not sections:
            return None
        if not title:
            title = self._build_aggregate_title_from_sections(sections)
        return {
            "title": title,
            "content": self._build_aggregate_content_text(sections),
            "sections": sections,
        }

    def _build_aggregate_fallback_payload(self, items: list[dict[str, Any]]) -> dict[str, Any]:
        sections = []
        for item in items:
            index = int(item.get("index", len(sections) + 1) or len(sections) + 1)
            sections.append(
                {
                    "title": str(item.get("title", "") or "(无标题)"),
                    "summary": str(item.get("summary", "") or item.get("title", "") or ""),
                    "item_indices": [index],
                    "source": str(item.get("source", "") or "未知来源"),
                    "link": str(item.get("link", "") or ""),
                    "proxy_url": str(item.get("proxy_url", "") or ""),
                    "image_url": str(item.get("image_url", "") or ""),
                    "image_path": str(item.get("image_path", "") or ""),
                }
            )
        return {
            "title": self._build_aggregate_title_from_sections(sections),
            "content": self._build_aggregate_content_text(sections),
            "sections": sections,
            "engine": "fallback",
        }

    @staticmethod
    def _build_aggregate_title_from_sections(sections: list[dict[str, Any]]) -> str:
        if not sections:
            return "RSS 聚合"
        first_title = str(sections[0].get("title", "") or "").strip() or "RSS 更新"
        if len(sections) == 1:
            return first_title
        return "RSS 聚合"

    @staticmethod
    def _build_aggregate_content_text(sections: list[dict[str, Any]]) -> str:
        lines = []
        for index, section in enumerate(sections, start=1):
            title = str(section.get("title", "") or "").strip()
            summary = str(section.get("summary", "") or "").strip()
            if title and summary and title != summary:
                lines.append(f"{index}. {title}：{summary}")
            else:
                lines.append(f"{index}. {title or summary}")
        return "\n".join(lines)

    @staticmethod
    def _aggregate_item_indices(value: Any, *, max_index: int) -> list[int]:
        raw_values = value if isinstance(value, list) else [value]
        indices: list[int] = []
        for raw in raw_values:
            try:
                index = int(raw)
            except (TypeError, ValueError):
                continue
            if 1 <= index <= max_index and index not in indices:
                indices.append(index)
        return indices or [1]

    @staticmethod
    def _aggregate_image_index(value: Any, fallback_indices: list[int]) -> int:
        try:
            index = int(value)
        except (TypeError, ValueError):
            index = 0
        if index > 0:
            return index
        return fallback_indices[0] if fallback_indices else 0

    @staticmethod
    def _image_url_for_index(items: list[dict[str, Any]], index: int) -> str:
        if index <= 0 or index > len(items):
            return ""
        return str(items[index - 1].get("image_url", "") or "").strip()

    @staticmethod
    def _image_path_for_index(items: list[dict[str, Any]], index: int) -> str:
        if index <= 0 or index > len(items):
            return ""
        return str(items[index - 1].get("image_path", "") or "").strip()

    @staticmethod
    def _aggregate_proxy_for_index(items: list[dict[str, Any]], index: int) -> str:
        if index <= 0 or index > len(items):
            return ""
        return str(items[index - 1].get("proxy_url", "") or "").strip()

    @staticmethod
    def _aggregate_sources_for_indices(items: list[dict[str, Any]], indices: list[int]) -> str:
        sources: list[str] = []
        for index in indices:
            if index <= 0 or index > len(items):
                continue
            source = str(items[index - 1].get("source", "") or "").strip()
            if source and source not in sources:
                sources.append(source)
        return " / ".join(sources)

    @staticmethod
    def _aggregate_link_for_indices(items: list[dict[str, Any]], indices: list[int]) -> str:
        for index in indices:
            if index <= 0 or index > len(items):
                continue
            link = str(items[index - 1].get("link", "") or "").strip()
            if link:
                return link
        return ""

    @staticmethod
    def _first_item_image_url(item: dict[str, Any]) -> str:
        for key in ("image_url", "cover_url"):
            value = str(item.get(key, "") or "").strip()
            if value:
                return value
        image_urls = item.get("image_urls")
        if isinstance(image_urls, list):
            for value in image_urls:
                text = str(value or "").strip()
                if text:
                    return text
        source_items = item.get("source_items")
        if isinstance(source_items, list):
            for source_item in source_items:
                if isinstance(source_item, dict):
                    value = FeedPipeline._first_item_image_url(source_item)
                    if value:
                        return value
        return ""

    @staticmethod
    def _first_item_image_path(item: dict[str, Any]) -> str:
        for key in ("image_path", "cover_path"):
            value = str(item.get(key, "") or "").strip()
            if value:
                return value
        image_paths = item.get("image_paths")
        if isinstance(image_paths, list):
            for value in image_paths:
                text = str(value or "").strip()
                if text:
                    return text
        source_items = item.get("source_items")
        if isinstance(source_items, list):
            for source_item in source_items:
                if isinstance(source_item, dict):
                    value = FeedPipeline._first_item_image_path(source_item)
                    if value:
                        return value
        return ""

    async def _resolve_aggregate_provider_id(
        self,
        job: dict[str, Any],
        *,
        unified_msg_origin: str = "",
    ) -> str:
        provider_id = str(job.get("aggregate_provider_id", "") or "").strip()
        if provider_id:
            return provider_id
        provider_id = str(self._config.llm_provider_id or "").strip()
        if provider_id:
            return provider_id
        origin = str(unified_msg_origin or "").strip()
        if not origin:
            return ""
        try:
            provider_id = await self.context.get_current_chat_provider_id(umo=origin)
        except Exception as exc:
            logger.warning("get_current_chat_provider_id for aggregate failed: %s", exc)
            return ""
        return str(provider_id or "").strip()

    def _aggregate_llm_timeout_seconds(self, job: dict[str, Any]) -> float:
        try:
            value = float(job.get("aggregate_llm_timeout_seconds", 0) or 0)
        except (TypeError, ValueError):
            value = 0
        if value > 0:
            return value
        return float(self._config.llm_timeout_seconds)

    def _build_daily_digest_prompt(
        self,
        digest: dict[str, Any],
        items: list[dict[str, str]],
    ) -> str:
        template = (
            str(digest.get("prompt_template", DEFAULT_DAILY_DIGEST_PROMPT)).strip()
            or DEFAULT_DAILY_DIGEST_PROMPT
        )
        payload = json.dumps(items, ensure_ascii=False, indent=2)
        values = {
            "title": str(digest.get("title", "")).strip() or "RSS 日报",
            "window_start": str(digest.get("window_start_text", "")).strip(),
            "window_end": str(digest.get("window_end_text", "")).strip(),
            "max_items": int(digest.get("max_items", len(items)) or len(items)),
            "items": payload,
        }
        try:
            return template.format(**values)
        except Exception:
            return DEFAULT_DAILY_DIGEST_PROMPT.format(**values)

    def _daily_digest_llm_timeout_seconds(self, digest: dict[str, Any]) -> float:
        try:
            value = float(digest.get("llm_timeout_seconds", 0) or 0)
        except (TypeError, ValueError):
            value = 0
        if value > 0:
            return value
        return float(self._config.llm_timeout_seconds)

    def _prepare_digest_items(self, items: list[dict[str, Any]], limit: int) -> list[dict[str, str]]:
        prepared: list[dict[str, str]] = []
        for item in items[: max(limit, 1)]:
            title = self._sanitize_text(str(item.get("title", "") or ""))
            source = self._sanitize_text(
                str(item.get("feed_title", "") or item.get("source", "") or "")
            )
            summary = self._sanitize_text(str(item.get("summary", "") or item.get("content", "") or ""))
            if len(summary) > 200:
                summary = summary[:199].rstrip() + "…"
            source_items = item.get("source_items")
            merged_sources = ""
            merged_titles = ""
            merged_links = ""
            merged_count = int(item.get("merged_count", 0) or 0)
            if isinstance(source_items, list) and source_items:
                source_values = []
                title_values = []
                link_values = []
                for source_item in source_items:
                    if not isinstance(source_item, dict):
                        continue
                    source_value = self._sanitize_text(
                        str(source_item.get("feed_title", "") or source_item.get("source", "") or "")
                    )
                    title_value = self._sanitize_text(str(source_item.get("title", "") or ""))
                    link_value = str(source_item.get("link", "") or "").strip()
                    if source_value and source_value not in source_values:
                        source_values.append(source_value)
                    if title_value and title_value not in title_values:
                        title_values.append(title_value)
                    if link_value and link_value not in link_values:
                        link_values.append(link_value)
                merged_sources = " / ".join(source_values)
                merged_titles = " | ".join(title_values)
                merged_links = " | ".join(link_values)
            prepared.append(
                {
                    "source": source or "未知来源",
                    "title": title or "(无标题)",
                    "summary": summary,
                    "link": str(item.get("link", "") or "").strip(),
                    "published_at": str(item.get("published_at", "") or "").strip(),
                    "merged_count": str(merged_count) if merged_count else "",
                    "merged_sources": merged_sources,
                    "merged_titles": merged_titles,
                    "merged_links": merged_links,
                }
            )
        return prepared

    async def _translate_digest_titles(self, items: list[dict[str, str]]) -> None:
        """Translate only the titles used by the local numbered digest, never rerun the main LLM."""
        google = self._config.google_translate_enabled
        chinese = not google or self._google_targets_chinese()
        pending = {
            i for i, item in enumerate(items)
            if not chinese or not self._HAN_RE.search(item["title"]) or self._looks_foreign(item["title"])
        }
        if not pending:
            return
        total = len(pending)

        async def google_titles() -> None:
            indices = sorted(pending)
            for start in range(0, len(indices), 64):
                batch = indices[start : start + 64]
                values, reason = await self._google_texts([items[i]["title"] for i in batch])
                if reason != "ok":
                    logger.warning("digest google translation failed: %s", reason)
                    break
                for index, text in zip(batch, values):
                    value = self._sanitize_text(text)
                    if not value or (chinese and (not self._HAN_RE.search(value) or self._looks_foreign(value))):
                        continue
                    items[index]["title"] = value
                    pending.remove(index)

        async def github_titles() -> None:
            for index in sorted(pending):
                title = items[index]["title"]
                fields, reason = await self._try_github_models_translate_fields({"title": title, "summary": ""})
                if fields:
                    items[index]["title"] = fields["title"]
                    pending.remove(index)
                elif reason in {"timeout", "token_missing", "http:401", "http:403", "http:429"}:
                    logger.warning("digest github translation stopped: %s", reason)
                    break

        # Each channel has one deadline for the whole digest, not a timeout per news item.
        for enabled, translate, timeout in (
            (google, google_titles, self._config.google_translate_timeout_seconds),
            (self._config.github_models_enabled, github_titles, self._config.github_models_timeout_seconds),
        ):
            if enabled and pending:
                try:
                    await asyncio.wait_for(translate(), timeout=timeout)
                except asyncio.TimeoutError:
                    logger.warning("digest translation timed out: %s", translate.__name__)
        logger.info("digest fallback translation titles=%s untranslated=%s", total, len(pending))

    @staticmethod
    def _build_daily_digest_fallback_text(items: list[dict[str, str]]) -> str:
        lines = []
        for index, item in enumerate(items, start=1):
            source = str(item.get("source", "") or "").strip() or "未知来源"
            title = str(item.get("title", "") or "").strip() or "(无标题)"
            lines.append(f"{index}. [{source}] {title}")
        return "\n".join(lines)

    @classmethod
    def _sanitize_daily_digest_text(cls, text: str) -> str:
        stripped = cls._strip_code_fence(text)
        lines = [line.strip() for line in stripped.splitlines() if line.strip()]
        return "\n".join(lines)

    @staticmethod
    def _astrbot_data_dir() -> Path:
        try:
            from astrbot.core.utils.astrbot_path import get_astrbot_data_path

            return Path(get_astrbot_data_path())
        except Exception:
            return Path("data")

    def _resolve_github_models_token_path(self) -> Path:
        configured = str(self._config.github_models_token_file or "").strip() or "github.token"
        path = Path(configured)
        if path.is_absolute():
            return path
        return self._astrbot_data_dir() / path

    def _resolve_github_models_token(self) -> str:
        env_token = str(
            os.getenv("ASTRBOT_GITHUB_TOKEN") or os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN") or ""
        ).strip()
        if env_token:
            return env_token

        token_path = self._resolve_github_models_token_path()
        try:
            return token_path.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            return ""

    def _github_token_source(self) -> str:
        if str(os.getenv("ASTRBOT_GITHUB_TOKEN") or "").strip():
            return "env:ASTRBOT_GITHUB_TOKEN"
        if str(os.getenv("GITHUB_TOKEN") or "").strip():
            return "env:GITHUB_TOKEN"
        if str(os.getenv("GH_TOKEN") or "").strip():
            return "env:GH_TOKEN"
        return str(self._resolve_github_models_token_path())

    async def _resolve_provider_id(self, entry: dict[str, Any]) -> str:
        provider_id = str(self._config.llm_provider_id or "").strip()
        if provider_id:
            return provider_id

        origin = str(entry.get("unified_msg_origin", "")).strip()
        event = entry.get("event")
        if not origin and event is not None:
            origin = str(getattr(event, "unified_msg_origin", "")).strip()

        if not origin:
            return ""

        try:
            provider_id = await self.context.get_current_chat_provider_id(umo=origin)
        except Exception as exc:
            logger.warning("get_current_chat_provider_id failed: %s", exc)
            return ""
        return str(provider_id or "").strip()

    def _extract_source_fields(self, entry: dict[str, Any]) -> dict[str, str]:
        title = self._sanitize_text(str(entry.get("title", "") or ""))
        summary = self._sanitize_text(str(entry.get("summary", "") or entry.get("content", "") or ""))
        if not summary and title:
            summary = title
        return {"title": title, "summary": summary}

    def _build_input_text(self, source: dict[str, str]) -> str:
        parts = [part for part in [source.get("title", ""), source.get("summary", "")] if part]
        merged = "\n\n".join(parts)
        if not merged:
            return ""
        return merged[: self._config.max_input_chars]

    def _translation_enabled(self) -> bool:
        return any(
            [
                self._config.llm_enabled,
                self._config.github_models_enabled,
                self._config.google_translate_enabled,
            ]
        )

    @staticmethod
    def _build_fallback_fields(source: dict[str, str]) -> dict[str, str]:
        title = str(source.get("title", "") or "").strip()
        summary = str(source.get("summary", "") or "").strip()
        return {"title": title, "summary": summary}

    def _build_prompt(self, source: dict[str, str]) -> str:
        input_text = self._build_input_text(source)
        return (
            "请将以下 RSS 新闻翻译为简体中文，并严格只返回 JSON。\n"
            "输出格式必须是：{\"title\":\"...\",\"summary\":\"...\"}\n"
            "要求：\n"
            "1) title 必须是中文标题，不要保留英文原文；\n"
            "2) summary 必须是中文摘要，不要出现“翻译：”或“摘要：”标签；\n"
            "3) summary 控制在 180 字以内。\n\n"
            f"内容：\n{input_text}"
        )

    @classmethod
    def _parse_llm_translation(cls, text: str) -> dict[str, str] | None:
        raw = str(text or "").strip()
        if not raw:
            return None

        stripped = cls._strip_code_fence(raw)
        candidates = [stripped]

        first = stripped.find("{")
        last = stripped.rfind("}")
        if first != -1 and last != -1 and first < last:
            candidates.append(stripped[first : last + 1])

        for candidate in candidates:
            try:
                data = json.loads(candidate)
            except Exception:
                continue
            if isinstance(data, dict) and all(isinstance(data.get(k), str) for k in ("title", "summary")):
                return {"title": data["title"], "summary": data["summary"]}
        return None

    @staticmethod
    def _strip_code_fence(text: str) -> str:
        value = str(text or "").strip()
        if value.startswith("```"):
            value = re.sub(r"^```[a-zA-Z0-9_-]*\n", "", value)
            if value.endswith("```"):
                value = value[:-3]
        return value.strip()

    @classmethod
    def _sanitize_text(cls, text: str) -> str:
        value = unescape(str(text or ""))
        if not value:
            return ""
        value = cls._TAG_RE.sub(" ", value)
        value = value.replace("\u00a0", " ")
        value = cls._SPACE_RE.sub(" ", value).strip()
        return value

    @classmethod
    def _compose_preview(cls, fields: dict[str, str]) -> str:
        title = cls._preview(fields.get("title", ""), limit=40)
        summary = cls._preview(fields.get("summary", ""), limit=80)
        if title and summary:
            return f"标题：{title} | 摘要：{summary}"
        return title or summary

    @staticmethod
    def _item_ref(entry: dict[str, Any]) -> str:
        for key in ("id", "guid", "link", "title"):
            value = str(entry.get(key, "") or "").strip()
            if value:
                return value[:120]
        return "unknown"

    @staticmethod
    def _preview(text: str, limit: int = 120) -> str:
        value = str(text or "").strip()
        if len(value) <= limit:
            return value
        return value[:limit] + "..."

    @staticmethod
    def _extract_generated_text(result: Any) -> str:
        if result is None:
            return ""
        if isinstance(result, str):
            return result.strip()
        if getattr(result, "role", "") in ("err", "error"):
            return ""
        completion_text = getattr(result, "completion_text", None)
        if isinstance(completion_text, str) and completion_text.strip():
            return completion_text.strip()
        if isinstance(result, dict) and not result.get("error") and result.get("role") not in ("err", "error"):
            for key in ("completion_text", "text", "content", "message", "result"):
                value = result.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
        return ""
