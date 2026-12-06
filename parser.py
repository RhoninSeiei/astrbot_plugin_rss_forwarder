from __future__ import annotations

import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from hashlib import sha256
from html import unescape
from typing import Any
from urllib.parse import urlparse

from astrbot.api import logger

if __package__:
    from .feed_document import FeedDocument, FeedFormatError, RDF_NS, json_text, load_feed_document
else:
    from feed_document import FeedDocument, FeedFormatError, RDF_NS, json_text, load_feed_document


class FeedParser:
    """将订阅文档转换为统一条目。"""

    _IMG_SRC_RE = re.compile(r"<img\b[^>]*\bsrc=['\"]([^'\"]+)['\"]", re.IGNORECASE)

    def __init__(self) -> None:
        self._format_warnings: dict[str, tuple[str, str]] = {}

    def parse(
        self, raw_items: list[dict], job=None, *, failed_feed_ids: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        for raw in raw_items:
            feed_id = str(raw.get("feed_id", "")).strip()
            if str(raw.get("source_type", "")).strip().lower() == "twitter":
                parsed_twitter = self._parse_twitter(feed_id, raw)
                for item in parsed_twitter:
                    if job is not None:
                        item.setdefault("job_id", getattr(job, "id", ""))
                    entries.append(item)
                continue
            body = raw.get("body") or ""
            if not isinstance(body, (bytes, str)):
                body = ""
            if not body.strip():
                if failed_feed_ids is not None and str(raw.get("status", 200)) not in {"204", "205", "304"}:
                    failed_feed_ids.add(feed_id)
                continue
            try:
                parsed = self._parse_document(feed_id, body, raw.get("feed_format", "auto"))
                self._format_warnings.pop(feed_id, None)
                parsed = self._limit_items(parsed, raw.get("max_new_items"))
                for item in parsed:
                    self._copy_raw_media_flags(raw, item)
                    if job is not None:
                        item.setdefault("job_id", getattr(job, "id", ""))
                    entries.append(item)
            except FeedFormatError as exc:
                if failed_feed_ids is not None:
                    failed_feed_ids.add(feed_id)
                warning = (exc.code, str(exc))
                if self._format_warnings.get(feed_id) != warning:
                    self._format_warnings[feed_id] = warning
                    logger.warning(
                        "parse job=%s feed=%s %s: %s",
                        getattr(job, "id", "-") or "-", feed_id, exc.code, exc,
                    )
            except Exception as exc:
                if failed_feed_ids is not None:
                    failed_feed_ids.add(feed_id)
                logger.warning("parse feed=%s failed: %s", feed_id, exc)
        return entries

    def _parse_twitter(self, feed_id: str, raw: dict[str, Any]) -> list[dict[str, Any]]:
        feed_title = str(raw.get("feed_title", "") or "").strip()
        result: list[dict[str, Any]] = []
        raw_items = raw.get("items", []) or []
        if not isinstance(raw_items, list):
            return []

        for item in raw_items:
            if not isinstance(item, dict):
                continue
            username = str(item.get("username", "") or "").strip().lstrip("@")
            tweet_id = str(item.get("tweet_id", "") or "").strip()
            if not username or not tweet_id:
                continue
            screen_name = str(item.get("screen_name", "") or "").strip() or username
            images = self._normalize_string_list(item.get("images", []))
            videos = self._normalize_string_list(item.get("videos", []))
            image_paths = self._normalize_string_list(item.get("image_paths", []))
            video_paths = self._normalize_string_list(item.get("video_paths", []))
            text = str(item.get("text", "") or "").strip()
            source = feed_title or f"Twitter @{username}"
            title = f"@{username}"
            if screen_name and screen_name != username:
                title = f"@{username} ({screen_name})"
            link = str(item.get("link", "") or "").strip() or f"https://x.com/{username}/status/{tweet_id}"
            result.append(
                {
                    "feed_id": feed_id,
                    "feed_title": source,
                    "source_type": "twitter",
                    "title": title,
                    "link": link,
                    "guid": f"twitter:{username}:{tweet_id}",
                    "summary": text,
                    "published_at": str(item.get("published_at", "") or "").strip(),
                    "source": source,
                    "image_url": images[0] if images else "",
                    "image_urls": images,
                    "video_urls": videos,
                    "image_paths": image_paths,
                    "video_paths": video_paths,
                    "username": username,
                    "tweet_id": tweet_id,
                    "screen_name": screen_name,
                    "nitter_link": str(item.get("nitter_link", "") or "").strip(),
                    "is_r18": bool(item.get("is_r18", False)),
                    "send_link": bool(item.get("send_link", True)),
                }
            )
        return result

    def _parse_document(self, feed_id: str, body: str | bytes, expected: str) -> list[dict[str, Any]]:
        document = load_feed_document(body, expected)
        if document.kind == "json_feed":
            return self._parse_json_feed(feed_id, document)
        if document.kind == "atom":
            return self._parse_atom(feed_id, document)
        return self._parse_rss(feed_id, document)

    def _parse_rss(self, feed_id: str, document: FeedDocument) -> list[dict[str, Any]]:
        ns = document.namespace
        feed_title = document.title
        result: list[dict[str, Any]] = []
        for item in document.entries:
            title = self._text(item.find(self._tag(ns, "title")))
            about = item.get(self._tag(RDF_NS, "about"), "").strip() if ns else ""
            link = self._text(item.find(self._tag(ns, "link"))) or (about if self._is_http_url(about) else "")
            guid = self._text(item.find(self._tag(ns, "guid"))) or about
            summary = self._text(item.find(self._tag(ns, "description"))) or self._text(
                item.find("{http://purl.org/rss/1.0/modules/content/}encoded")
            )
            published = self._normalize_time(
                self._text(item.find(self._tag(ns, "pubDate")))
                or self._text(item.find("{http://purl.org/dc/elements/1.1/}date"))
                or self._text(item.find("{http://purl.org/dc/terms/}issued"))
            )
            image_url = self._extract_rss_image_url(item, summary)
            item_id = guid or link or sha256(f"{title}|{published}".encode("utf-8")).hexdigest()
            result.append(
                {
                    "feed_id": feed_id,
                    "feed_title": feed_title,
                    "title": title,
                    "link": link,
                    "guid": item_id,
                    "summary": summary,
                    "published_at": published,
                    "source": feed_title,
                    "image_url": image_url,
                }
            )
        return result

    def _parse_atom(self, feed_id: str, document: FeedDocument) -> list[dict[str, Any]]:
        ns = document.namespace
        feed_title = document.title
        result: list[dict[str, Any]] = []
        for entry in document.entries:
            title = self._text(entry.find(self._tag(ns, "title")))
            id_text = self._text(entry.find(self._tag(ns, "id")))
            summary = self._text(entry.find(self._tag(ns, "summary"))) or self._text(
                entry.find(self._tag(ns, "content"))
            )
            published = self._normalize_time(
                self._text(entry.find(self._tag(ns, "published")))
                or self._text(entry.find(self._tag(ns, "issued")))
                or self._text(entry.find(self._tag(ns, "updated")))
                or self._text(entry.find(self._tag(ns, "modified")))
            )
            link = ""
            image_url = ""
            for link_node in entry.findall(self._tag(ns, "link")):
                href = (link_node.attrib.get("href") or "").strip()
                rel = (link_node.attrib.get("rel") or "alternate").strip().lower()
                link_type = (link_node.attrib.get("type") or "").strip().lower()
                if href and rel in {"alternate", ""} and not link:
                    link = href
                if href and rel == "enclosure" and link_type.startswith("image/") and not image_url:
                    image_url = href

            if not image_url:
                for child in entry.iter():
                    if child is entry:
                        continue
                    local = self._strip_ns(child.tag).lower()
                    if local in {"content", "thumbnail", "image"}:
                        url = (child.attrib.get("url") or child.attrib.get("href") or "").strip()
                        if self._is_http_url(url):
                            image_url = url
                            break

            if not image_url:
                image_url = self._extract_image_from_html(summary)

            item_id = id_text or link or sha256(f"{title}|{published}".encode("utf-8")).hexdigest()
            result.append(
                {
                    "feed_id": feed_id,
                    "feed_title": feed_title,
                    "title": title,
                    "link": link,
                    "guid": item_id,
                    "summary": summary,
                    "published_at": published,
                    "source": feed_title,
                    "image_url": image_url,
                }
            )
        return result

    def _parse_json_feed(self, feed_id: str, document: FeedDocument) -> list[dict[str, Any]]:
        result = []
        for entry in document.entries:
            content_html = json_text(entry.get("content_html"))
            summary = json_text(entry.get("summary")) or json_text(entry.get("content_text")) or content_html
            title = json_text(entry.get("title")) or " ".join(
                unescape(re.sub(r"<[^>]*>", " ", summary)).split()
            )[:120]
            media: dict[str, list[str]] = {"image": [], "video": []}
            for key in ("image", "banner_image"):
                url = json_text(entry.get(key))
                if self._is_http_url(url):
                    media["image"].append(url)
            attachments = entry.get("attachments")
            for attachment in attachments if isinstance(attachments, list) else []:
                if not isinstance(attachment, dict):
                    continue
                url = json_text(attachment.get("url"))
                kind = json_text(attachment.get("mime_type")).lower().partition("/")[0]
                if kind in media and self._is_http_url(url):
                    media[kind].append(url)
            if not media["image"] and (url := self._extract_image_from_html(content_html)):
                media["image"].append(url)
            result.append({
                "feed_id": feed_id,
                "feed_title": document.title,
                "source": document.title,
                "guid": entry["id"].strip(),
                "title": title or document.title,
                "summary": summary,
                "link": next((url for url in (json_text(entry.get("url")), json_text(entry.get("external_url")))
                              if self._is_http_url(url)), ""),
                "published_at": self._normalize_time(
                    json_text(entry.get("date_published")) or json_text(entry.get("date_modified"))
                ),
                "image_url": media["image"][0] if media["image"] else "",
                "image_urls": list(dict.fromkeys(media["image"])),
                "video_urls": list(dict.fromkeys(media["video"])),
            })
        return result

    def _extract_rss_image_url(self, item, summary: str) -> str:
        enclosure = item.find("enclosure")
        if enclosure is not None:
            url = (enclosure.attrib.get("url") or "").strip()
            mime = (enclosure.attrib.get("type") or "").strip().lower()
            if self._is_http_url(url) and (not mime or mime.startswith("image/")):
                return url

        for child in item:
            local = self._strip_ns(child.tag).lower()
            if local in {"enclosure", "content", "thumbnail", "image"}:
                url = (child.attrib.get("url") or child.attrib.get("href") or "").strip()
                mime = (child.attrib.get("type") or "").strip().lower()
                if self._is_http_url(url) and (local != "enclosure" or not mime or mime.startswith("image/")):
                    return url

        return self._extract_image_from_html(summary)

    def _extract_image_from_html(self, html_text: str) -> str:
        if not html_text:
            return ""
        match = self._IMG_SRC_RE.search(html_text)
        if not match:
            return ""
        src = unescape((match.group(1) or "").strip())
        if self._is_http_url(src):
            return src
        return ""

    @staticmethod
    def _is_http_url(url: str) -> bool:
        if not url:
            return False
        try:
            parsed = urlparse(url)
        except ValueError:
            return False
        return parsed.scheme in {"http", "https"} and bool(parsed.netloc)

    @staticmethod
    def _normalize_string_list(value) -> list[str]:
        if not isinstance(value, list):
            return []
        result: list[str] = []
        for item in value:
            text = str(item or "").strip()
            if text:
                result.append(text)
        return result

    @staticmethod
    def _limit_items(items: list[dict[str, Any]], max_new_items) -> list[dict[str, Any]]:
        try:
            limit = int(max_new_items or 0)
        except (TypeError, ValueError):
            limit = 0
        if limit <= 0:
            return items
        return items[:limit]

    @staticmethod
    def _copy_raw_media_flags(raw: dict[str, Any], item: dict[str, Any]) -> None:
        for key in ("send_images", "send_videos"):
            if key in raw:
                item[key] = bool(raw.get(key))
        if "proxy_url" in raw:
            item["proxy_url"] = str(raw.get("proxy_url", "") or "").strip()

    @staticmethod
    def _strip_ns(tag: str) -> str:
        return tag.split("}", 1)[-1] if "}" in tag else tag

    @staticmethod
    def _tag(ns: str, name: str) -> str:
        return f"{{{ns}}}{name}" if ns else name

    @staticmethod
    def _text(node) -> str:
        if node is None:
            return ""
        return "".join(node.itertext()).strip()

    @staticmethod
    def _normalize_time(raw: str) -> str:
        text = str(raw or "").strip()
        if not text:
            return ""
        try:
            dt = parsedate_to_datetime(text)
        except Exception:
            try:
                dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            except Exception:
                return text
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
