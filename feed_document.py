"""Recognize and validate syndication documents without depending on HTTP hints."""

from codecs import BOM_UTF8
from dataclasses import dataclass
import json
from xml.etree import ElementTree as ET
from xml.parsers import expat


FEED_FORMATS = ("auto", "rss", "atom", "rdf", "json_feed")
RDF_NS = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
RSS_RDF_NAMESPACES = ("http://purl.org/rss/1.0/", "http://my.netscape.com/rdf/simple/0.9/")
ATOM_NAMESPACES = ("http://www.w3.org/2005/Atom", "http://purl.org/atom/ns#")
JSON_VERSIONS = ("https://jsonfeed.org/version/1", "https://jsonfeed.org/version/1.1")


class FeedFormatError(ValueError):
    def __init__(self, code: str, message: str, detected: str = "unknown") -> None:
        super().__init__(message)
        self.code = code
        self.detected = detected


def normalize_feed_format(value: object) -> str:
    if isinstance(value, str) and value.strip().lower() in FEED_FORMATS:
        return value.strip().lower()
    raise FeedFormatError("format_mismatch", "订阅格式必须是 auto、rss、atom、rdf 或 json_feed")


def _qname(namespace: str, local: str) -> str:
    return f"{{{namespace}}}{local}" if namespace else local


def node_text(node: ET.Element | None) -> str:
    return "".join(node.itertext()).strip() if node is not None else ""


def json_text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


@dataclass(slots=True)
class FeedDocument:
    kind: str
    title: str
    entries: list
    namespace: str = ""

    def sample_titles(self) -> list[str]:
        if self.kind == "json_feed":
            return [
                json_text(entry.get("title")) or json_text(entry.get("content_text"))[:120]
                for entry in self.entries[:3]
            ]
        return [node_text(entry.find(_qname(self.namespace, "title"))) for entry in self.entries[:3]]


class _RootFound(Exception):
    pass


def _xml_signature(body: str | bytes) -> tuple[str, str]:
    # Check the prolog with Expat so an internal entity also fails in UTF-16.
    # A legacy public DTD can be declared; neither parser fetches it.
    signature = ("", "")
    parser = expat.ParserCreate(namespace_separator="}")

    def root(name, _attrs):
        nonlocal signature
        prefix, _, local = name.rpartition("}")
        signature = prefix, local.lower()
        raise _RootFound

    def doctype(_name, _sysid, _pubid, internal):
        if internal:
            raise FeedFormatError("invalid_feed", "订阅 XML 包含不安全的内部 DTD，已拒绝")

    parser.StartElementHandler = root
    parser.StartDoctypeDeclHandler = doctype
    try:
        parser.Parse(body, False)
    except _RootFound:
        pass
    return signature


def _xml_kind(namespace: str, local: str) -> str:
    if not namespace and local == "rss":
        return "rss"
    if namespace in ATOM_NAMESPACES and local == "feed":
        return "atom"
    if namespace == RDF_NS and local == "rdf":
        return "rdf"
    return "unknown"


def sniff_xml_format(body: str | bytes) -> str:
    try:
        return _xml_kind(*_xml_signature(body))
    except (expat.ExpatError, ValueError, LookupError):
        return "unknown"


def load_feed_document(body: str | bytes, expected: str = "auto") -> FeedDocument:
    expected = normalize_feed_format(expected)
    if not isinstance(body, (str, bytes)):
        raise FeedFormatError("invalid_feed", "响应不是有效的订阅文档")
    prefix = body.lstrip().removeprefix(BOM_UTF8 if isinstance(body, bytes) else chr(0xFEFF)).lstrip()
    json_open = (b"{", b"[") if isinstance(body, bytes) else ("{", "[")
    if prefix.startswith(json_open):
        document = _load_json(prefix)
    else:
        document = _load_xml(body)
    if expected != "auto" and expected != document.kind:
        raise FeedFormatError(
            "format_mismatch", f"配置格式为 {expected}，实际检测到 {document.kind}", document.kind,
        )
    return document


def _load_json(body: str | bytes) -> FeedDocument:
    try:
        data = json.loads(body)
    except (ValueError, UnicodeError, RecursionError):
        raise FeedFormatError("invalid_feed", "订阅 JSON 无法解析") from None
    if not isinstance(data, dict) or data.get("version") not in JSON_VERSIONS:
        raise FeedFormatError("unsupported_format", "响应不是受支持的 JSON Feed 1.0 或 1.1")
    items = data.get("items")
    title = json_text(data.get("title"))
    if not title or not isinstance(items, list):
        raise FeedFormatError("invalid_feed", "JSON Feed 缺少标题或条目列表", "json_feed")
    entries = [entry for entry in items if isinstance(entry, dict) and json_text(entry.get("id"))]
    if items and not entries:
        raise FeedFormatError("invalid_feed", "JSON Feed 条目缺少有效 ID", "json_feed")
    return FeedDocument("json_feed", title, entries)


def _load_xml(body: str | bytes) -> FeedDocument:
    kind = "unknown"
    try:
        namespace, local = _xml_signature(body)
        kind = _xml_kind(namespace, local)
        if local == "html":
            raise FeedFormatError("invalid_feed", "响应是网页，未返回订阅源")
        if local and kind == "unknown":
            raise FeedFormatError("unsupported_format", "XML 文档不是受支持的 RSS、Atom 或 RSS 1.0/RDF")
        root = ET.fromstring(body)
    except (ET.ParseError, expat.ExpatError, UnicodeError, LookupError):
        raise FeedFormatError("invalid_feed", "响应不是有效的订阅文档", kind) from None

    if kind == "atom":
        return FeedDocument(kind, node_text(root.find(_qname(namespace, "title"))),
                            root.findall(_qname(namespace, "entry")), namespace)
    if kind == "rss":
        channel = root.find("channel")
        if channel is None:
            raise FeedFormatError("invalid_feed", "RSS 缺少 channel", kind)
        return FeedDocument(kind, node_text(channel.find("title")), channel.findall("item"))
    for namespace in RSS_RDF_NAMESPACES:
        channel = root.find(_qname(namespace, "channel"))
        if channel is not None:
            return FeedDocument(kind, node_text(channel.find(_qname(namespace, "title"))),
                                root.findall(_qname(namespace, "item")), namespace)
    raise FeedFormatError("unsupported_format", "RDF 文档没有 RSS 1.0 或 RSS 0.90 的 channel", kind)
