#!/usr/bin/env python3
"""
RSS 订阅收集与自动提醒插件（WeChat Bridge 扩展）。

功能特性：
- 纯 Python 标准库 + requests + 内置 SQLite，无需额外安装第三方依赖
- 按微信 user_id 天然隔离，每个用户管理自己的订阅源与历史记录
- URL 自动识别与可选 RSSHub 中转（支持原生 RSS/Atom、知乎专栏、B站空间、掘金作者、知网期刊/作者）
- 首次添加默认静默基线入库（防历史旧文刷屏），后续新文章定时自动推送到微信
- 连续抓取失败 3 次自动暂停，区分网络错误、超时与 XML 解析失败，支持 HTML 内嵌 RSS 自动发现
- 可选 Gemini AI 摘要与打标签（仅当配置 GEMINI_API_KEY 时启用，未配置自动跳过不报错）

可用指令：
    /rss help                      查看使用说明
    /rss add <链接> [备注名]        添加订阅源（末尾加 --force 可强制按标准 RSS 提交）
    /rss list                      查看我的订阅源列表与状态
    /rss del <编号>                删除指定订阅源
    /rss toggle <编号>             启用 / 停用指定订阅源（重新启用时清零失败次数）
    /rss pull                      立即抓取我的启用订阅源并推送新文章
    /rss recent [数量]             查看最近抓取的文章（默认 5 篇，最多 10 篇）

环境变量（优先级高于 plugin.json）：
    RSS_REMINDER_DB_PATH           SQLite 数据库路径（默认 data/rss_reminder.db）
    RSS_FETCH_INTERVAL_MINUTES     定时抓取间隔分钟数（默认 30）
    RSS_FETCH_TIMEOUT_SECONDS      HTTP 请求超时秒数（默认 20）
    RSS_INITIAL_FETCH_SILENT       首次添加是否静默建基线（true/false，默认 true）
    RSS_MAX_FAIL_COUNT             连续失败自动暂停阈值（默认 3）
    RSSHUB_BASE                    可选 RSSHub 中转服务地址（留空则仅使用原生 RSS）
    GEMINI_API_KEY                 可选 Gemini API Key（留空则跳过 AI 摘要与打标签）
    GEMINI_MODEL                   可选 Gemini 模型名（默认 gemini-2.5-flash）
    GEMINI_BASE_URL                可选 Gemini API 自定义 Base URL
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlparse

import requests
from plugin_base import Plugin

logger = logging.getLogger(__name__)

_WHITESPACE_RE = re.compile(r"\s+")
_RSS_PATH_SUFFIX_RE = re.compile(
    r"(?:/|^)(?:feed|rss|rss2|atom|rdf|index\.xml|feed\.xml|rss\.xml|atom\.xml|rss2\.xml)"
    r"|\.(?:xml|rss|atom|rdf)$",
    re.IGNORECASE,
)

_PLATFORM_RULES: list[tuple[str, re.Pattern[str], str, str]] = [
    (
        "zhihu_column",
        re.compile(
            r"^https?://(?:zhuanlan\.zhihu\.com/(?!p/)([A-Za-z0-9_-]+)"
            r"|www\.zhihu\.com/column/([A-Za-z0-9_-]+))/?(?:\?.*)?$",
            re.IGNORECASE,
        ),
        "/zhihu/zhuanlan/{target_id}",
        "识别为知乎专栏，自动中转",
    ),
    (
        "bilibili_user",
        re.compile(
            r"^https?://(?:space\.bilibili\.com/(\d+)"
            r"|m\.bilibili\.com/space/(\d+))(?:/[^?]*)?(?:\?.*)?$",
            re.IGNORECASE,
        ),
        "/bilibili/user/video/{target_id}",
        "识别为B站用户空间，自动中转",
    ),
    (
        "juejin_user",
        re.compile(
            r"^https?://(?:www\.)?juejin\.(?:cn|im)/user/(\d+)(?:/[^?]*)?(?:\?.*)?$",
            re.IGNORECASE,
        ),
        "/juejin/posts/{target_id}",
        "识别为掘金作者主页，自动中转",
    ),
    (
        "cnki_journal",
        re.compile(
            r"^https?://navi\.cnki\.net/knavi/journals/([A-Za-z0-9_-]+)(?:/[^?]*)?(?:\?.*)?$",
            re.IGNORECASE,
        ),
        "/cnki/journals/{target_id}",
        "识别为知网期刊，自动中转",
    ),
]

_CNKI_JOURNAL_QUERY_RE = re.compile(r"^https?://navi\.cnki\.net/knavi/(?:JournalDetail|journals)", re.IGNORECASE)
_CNKI_AUTHOR_RE = re.compile(r"^https?://kns\.cnki\.net/kcms2?/author/detail", re.IGNORECASE)
_CNKI_ARTICLE_RE = re.compile(
    r"^https?://(?:kns|chn\.oversea|www)\.cnki\.net/(?:kcms2?/article/abstract|KCMS/detail|kns8s?/detail)",
    re.IGNORECASE,
)

_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

_REDDIT_HEADERS = {
    "User-Agent": "python:wechat-bridge-rss-reminder:v1.0 (personal RSS reader)",
    "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
}


class FeedParseError(ValueError):
    """HTTP 请求成功但响应不是有效的 RSS/Atom XML。"""


@dataclass
class UrlResolveResult:
    supported: bool
    original_url: str
    feed_url: str | None
    platform: str
    hint: str
    used_rsshub: bool = False


@dataclass
class ParsedEntry:
    title: str
    link: str
    guid: str
    published: str
    content: str


class _HtmlTextExtractor(HTMLParser):
    """使用标准库剥离 HTML 标签并提取纯文本。"""

    def __init__(self) -> None:
        super().__init__()
        self._skip_depth = 0
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() in {"script", "style", "noscript"}:
            self._skip_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in {"script", "style", "noscript"} and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data:
            self._parts.append(data)

    def get_text(self) -> str:
        return _WHITESPACE_RE.sub(" ", " ".join(self._parts)).strip()


class _HtmlFeedLinkDiscoverer(HTMLParser):
    """在 HTML 页面中查找 <link rel="alternate" type="application/rss+xml|atom+xml">。"""

    def __init__(self) -> None:
        super().__init__()
        self.feed_href: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self.feed_href or tag.lower() != "link":
            return
        attr_map = {k.lower(): (v or "").strip() for k, v in attrs}
        rel = attr_map.get("rel", "").lower()
        mime = attr_map.get("type", "").lower()
        href = attr_map.get("href", "")
        if "alternate" in rel and href and any(t in mime for t in ("rss+xml", "atom+xml", "xml")):
            self.feed_href = href


def clean_html(raw_html: str | None) -> str:
    if not raw_html:
        return ""
    parser = _HtmlTextExtractor()
    try:
        parser.feed(raw_html)
        parser.close()
        return parser.get_text()
    except Exception:
        return _WHITESPACE_RE.sub(" ", re.sub(r"<[^>]+>", " ", raw_html)).strip()


def truncate_text(text: str | None, max_length: int) -> str:
    if not text:
        return ""
    if len(text) <= max_length:
        return text
    return text[: max(1, max_length - 1)].rstrip() + "…"


def compute_article_hash(source_id: int, guid: str, link: str, title: str) -> str:
    identity = (guid or "").strip() or (link or "").strip() or (title or "").strip()
    return hashlib.sha256(f"{source_id}:{identity}".encode()).hexdigest()


def is_standard_rss_url(url: str) -> bool:
    parsed = urlparse(url)
    path = (parsed.path or "").rstrip("/")
    if path and _RSS_PATH_SUFFIX_RE.search(path):
        return True
    query_params = parse_qs((parsed.query or "").lower())
    for key in ("feed", "format", "output", "type"):
        if any(v in {"rss", "rss2", "atom", "xml", "rdf", "feed"} for v in query_params.get(key, [])):
            return True
    return False


def is_local_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host in {"127.0.0.1", "localhost", "::1"}


def _build_rsshub_result(
    original_url: str,
    platform: str,
    route: str,
    hint: str,
    rsshub_base: str,
) -> UrlResolveResult:
    if not rsshub_base:
        return UrlResolveResult(
            supported=False,
            original_url=original_url,
            feed_url=None,
            platform=f"{platform}_no_rsshub",
            hint=f"{hint}，但尚未配置 RSSHUB_BASE 中转地址，请先在环境变量或 plugin.json 中配置 RSSHUB_BASE",
            used_rsshub=False,
        )
    return UrlResolveResult(
        supported=True,
        original_url=original_url,
        feed_url=f"{rsshub_base}{route}",
        platform=platform,
        hint=hint,
        used_rsshub=True,
    )


def resolve_subscription_url(
    raw_url: str,
    *,
    force_rss: bool = False,
    rsshub_base: str = "",
) -> UrlResolveResult:
    """将任意网页或 RSS 链接转换为可抓取的 Feed 地址，不抛异常。"""
    cleaned = (raw_url or "").strip()
    base = (rsshub_base or "").strip().rstrip("/")

    if not (cleaned.startswith("http://") or cleaned.startswith("https://")):
        return UrlResolveResult(
            supported=False,
            original_url=cleaned,
            feed_url=None,
            platform="invalid_url",
            hint="链接格式无效，必须以 http:// 或 https:// 开头",
        )

    if force_rss:
        return UrlResolveResult(
            supported=True,
            original_url=cleaned,
            feed_url=cleaned,
            platform="forced_rss",
            hint="已强制作为标准 RSS 订阅提交",
            used_rsshub=bool(base and cleaned.startswith(f"{base}/")),
        )

    if base and cleaned.startswith(f"{base}/"):
        return UrlResolveResult(
            supported=True,
            original_url=cleaned,
            feed_url=cleaned,
            platform="rsshub_direct",
            hint="识别为 RSSHub 中转链接",
            used_rsshub=True,
        )

    if is_standard_rss_url(cleaned):
        return UrlResolveResult(
            supported=True,
            original_url=cleaned,
            feed_url=cleaned,
            platform="native_rss",
            hint="识别为原生 RSS/Atom 订阅链接",
        )

    for platform, pattern, route_tpl, hint in _PLATFORM_RULES:
        match = pattern.match(cleaned)
        if match:
            target_id = next((g for g in match.groups() if g), None)
            if target_id:
                return _build_rsshub_result(
                    cleaned, platform, route_tpl.format(target_id=target_id), hint, base
                )

    parsed = urlparse(cleaned)
    query_params = parse_qs(parsed.query or "")
    if _CNKI_JOURNAL_QUERY_RE.match(cleaned):
        pykm = next((v.strip() for v in query_params.get("pykm", []) if v.strip()), None)
        if pykm:
            return _build_rsshub_result(
                cleaned, "cnki_journal", f"/cnki/journals/{pykm}", "识别为知网期刊，自动中转", base
            )

    if _CNKI_AUTHOR_RE.match(cleaned):
        author_code = next(
            (v.strip() for v in (query_params.get("code", []) or query_params.get("sfield", [])) if v.strip()),
            None,
        )
        if author_code:
            return _build_rsshub_result(
                cleaned, "cnki_author", f"/cnki/author/{author_code}", "识别为知网作者主页，自动中转", base
            )

    if _CNKI_ARTICLE_RE.match(cleaned):
        return UrlResolveResult(
            supported=False,
            original_url=cleaned,
            feed_url=None,
            platform="cnki_article_unsupported",
            hint="检测到知网单篇论文链接：单篇论文不会持续更新，请改为粘贴该论文的【知网期刊主页】或【作者主页】链接",
        )

    return UrlResolveResult(
        supported=False,
        original_url=cleaned,
        feed_url=None,
        platform="unsupported",
        hint="暂不支持自动中转，请提供标准 RSS 链接（若确认本身是 RSS，可在命令末尾加 --force）",
    )


def _local_tag(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1].lower()
    return tag.lower()


def _child_text(elem: ET.Element, names: tuple[str, ...]) -> str:
    for child in elem:
        if _local_tag(child.tag) in names:
            text = "".join(child.itertext()).strip()
            if text:
                return text
    return ""


def _atom_link(entry: ET.Element) -> str:
    fallback = ""
    for child in entry:
        if _local_tag(child.tag) == "link":
            href = (child.attrib.get("href") or "").strip()
            rel = (child.attrib.get("rel") or "alternate").lower()
            if href and rel == "alternate":
                return href
            if href and not fallback:
                fallback = href
            text = (child.text or "").strip()
            if text and not fallback:
                fallback = text
    return fallback


def parse_feed_xml(raw_bytes: bytes, fallback_url: str = "") -> list[ParsedEntry]:
    """使用标准库解析 RSS 2.0 / Atom / RDF XML，零第三方解析器依赖。"""
    if not raw_bytes or not raw_bytes.strip():
        raise FeedParseError("响应内容为空")

    try:
        root = ET.fromstring(raw_bytes.lstrip(b"\xef\xbb\xbf \t\r\n"))
    except ET.ParseError as exc:
        raise FeedParseError(f"XML 语法解析失败：{exc}") from exc

    root_name = _local_tag(root.tag)
    entries: list[ParsedEntry] = []

    if root_name == "feed":
        # Atom feed
        for child in root:
            if _local_tag(child.tag) != "entry":
                continue
            title = truncate_text(clean_html(_child_text(child, ("title",))) or "无标题", 300)
            link = _atom_link(child) or fallback_url
            guid = _child_text(child, ("id",)) or link or title
            published = _child_text(child, ("published", "updated"))
            raw_body = _child_text(child, ("content", "summary"))
            entries.append(
                ParsedEntry(
                    title=title,
                    link=link,
                    guid=guid,
                    published=published,
                    content=clean_html(raw_body),
                )
            )
        return entries

    # RSS 2.0 / RSS 1.0 (RDF)
    item_nodes: list[ET.Element] = []
    if root_name in {"rss", "rdf"}:
        for elem in root.iter():
            if _local_tag(elem.tag) == "item":
                item_nodes.append(elem)
    else:
        raise FeedParseError(f"未能识别有效的 RSS/Atom 根节点：<{root_name}>")

    for item in item_nodes:
        title = truncate_text(clean_html(_child_text(item, ("title",))) or "无标题", 300)
        link = _child_text(item, ("link",)) or fallback_url
        guid = _child_text(item, ("guid", "id")) or link or title
        published = _child_text(item, ("pubdate", "date", "published", "updated"))
        raw_body = _child_text(item, ("encoded", "content", "description", "summary"))
        entries.append(
            ParsedEntry(
                title=title,
                link=link,
                guid=guid,
                published=published,
                content=clean_html(raw_body),
            )
        )

    return entries


def _looks_like_html(content_type: str, body: bytes) -> bool:
    ctype = (content_type or "").lower()
    if "text/html" in ctype or "application/xhtml" in ctype:
        return True
    head = body[:512].lstrip().lower()
    return head.startswith(b"<!doctype html") or head.startswith(b"<html")


def discover_feed_url_from_html(base_url: str, html_bytes: bytes) -> str | None:
    parser = _HtmlFeedLinkDiscoverer()
    try:
        parser.feed(html_bytes.decode("utf-8", errors="ignore"))
        parser.close()
    except Exception:
        return None
    if parser.feed_href:
        return urljoin(base_url, parser.feed_href)
    return None


def _build_request_headers(url: str) -> dict[str, str]:
    host = (urlparse(url).hostname or "").lower()
    if host.endswith("reddit.com"):
        return dict(_REDDIT_HEADERS)
    return dict(_BROWSER_HEADERS)


def _fetch_bytes_with_retry(url: str, timeout: float) -> tuple[bytes, str, str]:
    headers = _build_request_headers(url)
    session = requests.Session()
    if is_local_url(url):
        session.trust_env = False

    last_exc: Exception | None = None
    try:
        for attempt in range(1, 3):
            try:
                resp = session.get(url, headers=headers, timeout=timeout, allow_redirects=True)
                if resp.status_code in {429, 502, 503, 504} and attempt < 2:
                    time.sleep(1.5)
                    continue
                resp.raise_for_status()
                return resp.content, resp.headers.get("content-type", ""), str(resp.url)
            except requests.Timeout as exc:
                last_exc = exc
                if attempt < 2:
                    time.sleep(1.5)
                    continue
                raise
    finally:
        session.close()

    if last_exc:
        raise last_exc
    raise RuntimeError("HTTP 请求失败")


def fetch_feed_entries(url: str, timeout: float = 20.0) -> list[ParsedEntry]:
    """拉取并解析 RSS/Atom 源，支持 HTML 内嵌 RSS 自动发现与错误分类。"""
    raw_bytes, content_type, final_url = _fetch_bytes_with_retry(url, timeout)
    if _looks_like_html(content_type, raw_bytes):
        discovered = discover_feed_url_from_html(final_url, raw_bytes)
        if discovered and discovered != url:
            logger.info("检测到 HTML 页面，自动发现内嵌 RSS 地址：%s", discovered)
            raw_bytes, content_type, _ = _fetch_bytes_with_retry(discovered, timeout)
        else:
            raise FeedParseError("目标地址返回的是普通 HTML 网页而非 RSS/Atom XML，且未发现内嵌 RSS 链接")
    return parse_feed_xml(raw_bytes, fallback_url=url)


def summarize_with_gemini(
    *,
    title: str,
    source_name: str,
    link: str,
    content: str,
    api_key: str,
    model: str = "gemini-2.5-flash",
    base_url: str = "",
    timeout: float = 20.0,
) -> tuple[str, str, list[str]] | None:
    """可选 Gemini 摘要、分类与标签生成；未配置 Key 或调用失败时安全返回 None。"""
    key = (api_key or "").strip()
    if not key:
        return None

    endpoint_base = (base_url or "https://generativelanguage.googleapis.com").rstrip("/")
    url = f"{endpoint_base}/v1beta/models/{model}:generateContent"
    prompt = (
        "请阅读以下 RSS 文章，输出严格 JSON 对象，包含字段：\n"
        '1. "summary": 80~140字简体中文精炼摘要；\n'
        '2. "category": 唯一主分类（如 AI技术、后端开发、前端工程、开源工具、行业资讯、效率资源、其他）；\n'
        '3. "tags": 3~5个简短标签数组（不含#号）。\n\n'
        f"订阅源：{source_name}\n标题：{title}\n链接：{link}\n内容：{truncate_text(content, 4000)}"
    )
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.2,
            "responseMimeType": "application/json",
        },
    }
    try:
        resp = requests.post(
            url,
            params={"key": key},
            json=payload,
            timeout=timeout,
        )
        resp.raise_for_status()
        data = resp.json()
        text = data["candidates"][0]["content"]["parts"][0]["text"].strip()
        if text.startswith("```"):
            text = text.strip("`")
            if text.lower().startswith("json"):
                text = text[4:].strip()
        parsed = json.loads(text)
        summary = str(parsed.get("summary") or "").strip()
        category = str(parsed.get("category") or "其他").strip()[:32]
        raw_tags = parsed.get("tags") or []
        tags = [str(t).strip().lstrip("#")[:20] for t in raw_tags if str(t).strip()][:5]
        if summary:
            return summary, category, tags
    except Exception as exc:
        logger.warning("Gemini 摘要生成失败（已降级为原文预览）：%s", exc)
    return None


class RssStore:
    """内置轻量 SQLite 存储，按微信 user_id 严格隔离订阅源与抓取记录。"""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_tables()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_tables(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS rss_sources (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    url TEXT NOT NULL,
                    original_url TEXT,
                    resolve_hint TEXT,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    is_initialized INTEGER NOT NULL DEFAULT 0,
                    fail_count INTEGER NOT NULL DEFAULT 0,
                    last_fetch_status TEXT NOT NULL DEFAULT 'idle',
                    last_error TEXT,
                    last_fetched_at TEXT,
                    created_at TEXT NOT NULL,
                    UNIQUE(user_id, url)
                );

                CREATE INDEX IF NOT EXISTS idx_rss_sources_user ON rss_sources(user_id);

                CREATE TABLE IF NOT EXISTS rss_articles (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT NOT NULL,
                    source_id INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    link TEXT NOT NULL,
                    unique_hash TEXT NOT NULL UNIQUE,
                    published TEXT,
                    summary TEXT,
                    category TEXT,
                    tags_json TEXT,
                    push_status TEXT NOT NULL DEFAULT 'pending',
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (source_id) REFERENCES rss_sources(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_rss_articles_user ON rss_articles(user_id);
                CREATE INDEX IF NOT EXISTS idx_rss_articles_source ON rss_articles(source_id);
                """
            )

    def add_source(
        self,
        user_id: str,
        name: str,
        url: str,
        original_url: str,
        resolve_hint: str,
    ) -> tuple[bool, int | None, str]:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._lock, self._connect() as conn:
            existing = conn.execute(
                "SELECT id, name FROM rss_sources WHERE user_id = ? AND url = ?",
                (user_id, url),
            ).fetchone()
            if existing:
                return False, int(existing["id"]), f"你已订阅过该源（编号 #{existing['id']} {existing['name']}）"
            cur = conn.execute(
                """
                INSERT INTO rss_sources (user_id, name, url, original_url, resolve_hint, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (user_id, name, url, original_url, resolve_hint, now),
            )
            return True, int(cur.lastrowid), "ok"

    def list_sources(self, user_id: str | None = None, *, enabled_only: bool = False) -> list[dict]:
        clauses: list[str] = []
        params: list = []
        if user_id is not None:
            clauses.append("s.user_id = ?")
            params.append(user_id)
        if enabled_only:
            clauses.append("s.enabled = 1")
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT s.*, COUNT(a.id) AS article_count
            FROM rss_sources s
            LEFT JOIN rss_articles a ON a.source_id = s.id
            {where_sql}
            GROUP BY s.id
            ORDER BY s.id ASC
        """
        with self._lock, self._connect() as conn:
            return [dict(row) for row in conn.execute(sql, params).fetchall()]

    def get_source(self, user_id: str, source_id: int) -> dict | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM rss_sources WHERE id = ? AND user_id = ?",
                (source_id, user_id),
            ).fetchone()
            return dict(row) if row else None

    def delete_source(self, user_id: str, source_id: int) -> dict | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM rss_sources WHERE id = ? AND user_id = ?",
                (source_id, user_id),
            ).fetchone()
            if not row:
                return None
            conn.execute("DELETE FROM rss_sources WHERE id = ? AND user_id = ?", (source_id, user_id))
            return dict(row)

    def toggle_source(self, user_id: str, source_id: int) -> dict | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM rss_sources WHERE id = ? AND user_id = ?",
                (source_id, user_id),
            ).fetchone()
            if not row:
                return None
            new_enabled = 0 if row["enabled"] else 1
            if new_enabled:
                conn.execute(
                    """
                    UPDATE rss_sources
                    SET enabled = 1, fail_count = 0, last_error = NULL,
                        last_fetch_status = CASE WHEN last_fetch_status = 'paused' THEN 'idle' ELSE last_fetch_status END
                    WHERE id = ? AND user_id = ?
                    """,
                    (source_id, user_id),
                )
            else:
                conn.execute(
                    "UPDATE rss_sources SET enabled = 0 WHERE id = ? AND user_id = ?",
                    (source_id, user_id),
                )
            updated = conn.execute(
                "SELECT * FROM rss_sources WHERE id = ? AND user_id = ?",
                (source_id, user_id),
            ).fetchone()
            return dict(updated) if updated else None

    def get_existing_hashes(self, hashes: set[str]) -> set[str]:
        if not hashes:
            return set()
        placeholders = ",".join("?" for _ in hashes)
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"SELECT unique_hash FROM rss_articles WHERE unique_hash IN ({placeholders})",
                tuple(hashes),
            ).fetchall()
            return {row["unique_hash"] for row in rows}

    def save_new_articles(self, source_id: int, user_id: str, rows: list[dict]) -> list[dict]:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        saved: list[dict] = []
        with self._lock, self._connect() as conn:
            for item in rows:
                try:
                    cur = conn.execute(
                        """
                        INSERT INTO rss_articles (
                            user_id, source_id, title, link, unique_hash,
                            published, summary, category, tags_json, push_status, created_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            user_id,
                            source_id,
                            item["title"],
                            item["link"],
                            item["unique_hash"],
                            item.get("published", ""),
                            item.get("summary", ""),
                            item.get("category", ""),
                            json.dumps(item.get("tags") or [], ensure_ascii=False),
                            item.get("push_status", "pending"),
                            now,
                        ),
                    )
                    item_copy = dict(item)
                    item_copy["id"] = int(cur.lastrowid)
                    saved.append(item_copy)
                except sqlite3.IntegrityError:
                    continue
        return saved

    def mark_article_pushed(self, article_id: int, status: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE rss_articles SET push_status = ? WHERE id = ?",
                (status, article_id),
            )

    def mark_source_success(self, source_id: int) -> None:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE rss_sources
                SET is_initialized = 1, fail_count = 0, last_fetch_status = 'success',
                    last_error = NULL, last_fetched_at = ?
                WHERE id = ?
                """,
                (now, source_id),
            )

    def mark_source_failure(self, source_id: int, error_msg: str, max_fail_count: int) -> tuple[int, bool]:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT fail_count FROM rss_sources WHERE id = ?", (source_id,)).fetchone()
            new_fail = (int(row["fail_count"]) if row else 0) + 1
            auto_paused = new_fail >= max_fail_count
            if auto_paused:
                full_err = truncate_text(f"{error_msg}（连续失败 {new_fail} 次，已自动暂停）", 500)
                conn.execute(
                    """
                    UPDATE rss_sources
                    SET enabled = 0, fail_count = ?, last_fetch_status = 'paused',
                        last_error = ?, last_fetched_at = ?
                    WHERE id = ?
                    """,
                    (new_fail, full_err, now, source_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE rss_sources
                    SET fail_count = ?, last_fetch_status = 'failed',
                        last_error = ?, last_fetched_at = ?
                    WHERE id = ?
                    """,
                    (new_fail, truncate_text(error_msg, 500), now, source_id),
                )
            return new_fail, auto_paused

    def list_recent_articles(self, user_id: str, limit: int = 5) -> list[dict]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT a.*, s.name AS source_name
                FROM rss_articles a
                JOIN rss_sources s ON a.source_id = s.id
                WHERE a.user_id = ?
                ORDER BY a.id DESC
                LIMIT ?
                """,
                (user_id, limit),
            ).fetchall()
            return [dict(row) for row in rows]


class RssReminderPlugin(Plugin):
    """WeChat Bridge RSS 订阅收集与定时提醒插件。"""

    name = "rss-reminder"
    description = "RSS 订阅收集与自动提醒 (/rss help 查看用法)"
    commands = ["/rss"]

    def __init__(self) -> None:
        super().__init__()
        self.db_path = "data/rss_reminder.db"
        self.fetch_interval_minutes = 30
        self.fetch_timeout_seconds = 20.0
        self.initial_fetch_silent = True
        self.max_articles_per_feed = 30
        self.max_fail_count = 3
        self.max_push_per_cycle = 10
        self.rsshub_base = ""
        self.gemini_api_key = ""
        self.gemini_model = "gemini-2.5-flash"
        self.gemini_base_url = ""
        self.store: RssStore | None = None
        self._stop_event = threading.Event()
        self._poll_lock = threading.Lock()
        self._worker_thread: threading.Thread | None = None

    def configure(self, config: dict | None = None) -> None:
        super().configure(config)
        cfg = self.config
        self.db_path = os.environ.get("RSS_REMINDER_DB_PATH") or str(cfg.get("db_path") or "data/rss_reminder.db")
        self.fetch_interval_minutes = max(
            1, int(os.environ.get("RSS_FETCH_INTERVAL_MINUTES") or cfg.get("fetch_interval_minutes") or 30)
        )
        self.fetch_timeout_seconds = float(
            os.environ.get("RSS_FETCH_TIMEOUT_SECONDS") or cfg.get("fetch_timeout_seconds") or 20.0
        )
        silent_env = os.environ.get("RSS_INITIAL_FETCH_SILENT")
        if silent_env is not None:
            self.initial_fetch_silent = silent_env.strip().lower() in {"1", "true", "yes", "on"}
        else:
            self.initial_fetch_silent = bool(cfg.get("initial_fetch_silent", True))

        self.max_articles_per_feed = max(1, int(cfg.get("max_articles_per_feed", 30)))
        self.max_fail_count = max(
            1, int(os.environ.get("RSS_MAX_FAIL_COUNT") or cfg.get("max_fail_count") or 3)
        )
        self.max_push_per_cycle = max(1, int(cfg.get("max_push_per_cycle", 10)))
        self.rsshub_base = (
            os.environ.get("RSSHUB_BASE") or os.environ.get("RSSHUB_URL") or str(cfg.get("rsshub_base") or "")
        ).strip().rstrip("/")
        self.gemini_api_key = (os.environ.get("GEMINI_API_KEY") or str(cfg.get("gemini_api_key") or "")).strip()
        self.gemini_model = (
            os.environ.get("GEMINI_MODEL") or str(cfg.get("gemini_model") or "gemini-2.5-flash")
        ).strip()
        self.gemini_base_url = (
            os.environ.get("GEMINI_BASE_URL") or str(cfg.get("gemini_base_url") or "")
        ).strip()
        self.store = RssStore(self.db_path)

    def _ensure_store(self) -> RssStore:
        if self.store is None:
            self.store = RssStore(self.db_path)
        return self.store

    def get_command_specs(self) -> list[dict]:
        return [{"command": "/rss", "description": "RSS 订阅收集与定时提醒（发送 /rss help 查看指令）"}]

    def on_start(self) -> None:
        self._ensure_store()
        self._stop_event.clear()
        self._worker_thread = threading.Thread(
            target=self._background_poll_loop,
            name="rss-reminder-poller",
            daemon=True,
        )
        self._worker_thread.start()
        logger.info(
            "RSS 提醒插件已启动（周期 %d 分钟，RSSHUB_BASE=%s，AI摘要=%s）",
            self.fetch_interval_minutes,
            self.rsshub_base or "未配置",
            "已启用" if self.gemini_api_key else "未配置（自动跳过）",
        )

    def on_stop(self) -> None:
        self._stop_event.set()
        logger.info("RSS 提醒插件已停止")

    def handle(self, payload: dict) -> None:
        from_user = (payload.get("from_user") or "").strip()
        args = (payload.get("args") or "").strip()
        if not from_user:
            return

        if not args:
            self.send_reply(from_user, self._help_text())
            return

        parts = args.split(maxsplit=1)
        action = parts[0].lower()
        rest = parts[1].strip() if len(parts) > 1 else ""

        if action in {"help", "帮助", "?"}:
            self.send_reply(from_user, self._help_text())
        elif action in {"add", "添加", "订阅"}:
            self._cmd_add(from_user, rest)
        elif action in {"list", "ls", "列表"}:
            self._cmd_list(from_user)
        elif action in {"del", "delete", "rm", "删除"}:
            self._cmd_delete(from_user, rest)
        elif action in {"toggle", "enable", "disable", "启停"}:
            self._cmd_toggle(from_user, rest)
        elif action in {"pull", "fetch", "抓取", "刷新"}:
            self._cmd_pull(from_user)
        elif action in {"recent", "最新", "历史"}:
            self._cmd_recent(from_user, rest)
        else:
            self.send_reply(from_user, f"未识别的子指令 `{action}`。\n\n{self._help_text()}")

    def _help_text(self) -> str:
        rsshub_line = f"已配置（`{self.rsshub_base}`）" if self.rsshub_base else "未配置（仅原生 RSS 可用）"
        return "\n".join(
            [
                "## 📡 RSS 订阅提醒扩展",
                "",
                "- `/rss add <链接> [备注名]`：新增订阅（支持标准 RSS/Atom，配置 RSSHub 后支持知乎专栏/B站空间/掘金作者/知网期刊）",
                "- `/rss add <链接> [备注名] --force`：跳过自动识别，强制按标准 RSS 提交",
                "- `/rss list`：查看我的订阅列表与状态",
                "- `/rss del <编号>`：删除我的订阅源",
                "- `/rss toggle <编号>`：启用或停用订阅源（重新启用时清零失败次数）",
                "- `/rss pull`：立即抓取一次并推送最新文章",
                "- `/rss recent [条数]`：查看最近抓取的文章（默认 5 条）",
                "",
                f"- **定时周期**：每 {self.fetch_interval_minutes} 分钟自动抓取一次",
                f"- **中转服务**：{rsshub_line}",
            ]
        )

    def _cmd_add(self, user_id: str, rest: str) -> None:
        if not rest:
            self.send_reply(user_id, "用法：`/rss add <链接> [备注名]`（如需强制识别为 RSS 可在末尾加 `--force`）")
            return

        tokens = rest.split()
        force_rss = False
        cleaned_tokens: list[str] = []
        for tok in tokens:
            if tok == "--force":
                force_rss = True
            else:
                cleaned_tokens.append(tok)

        if not cleaned_tokens:
            self.send_reply(user_id, "请提供要订阅的链接。")
            return

        raw_url = cleaned_tokens[0]
        custom_name = " ".join(cleaned_tokens[1:]).strip() if len(cleaned_tokens) > 1 else ""

        resolved = resolve_subscription_url(raw_url, force_rss=force_rss, rsshub_base=self.rsshub_base)
        if not resolved.supported or not resolved.feed_url:
            self.send_reply(user_id, f"⚠️ {resolved.hint}")
            return

        default_name = urlparse(resolved.original_url).netloc or "未命名订阅源"
        source_name = truncate_text(custom_name or default_name, 80)

        store = self._ensure_store()
        ok, source_id, msg = store.add_source(
            user_id=user_id,
            name=source_name,
            url=resolved.feed_url,
            original_url=resolved.original_url,
            resolve_hint=resolved.hint,
        )
        if not ok or source_id is None:
            self.send_reply(user_id, f"ℹ️ {msg}")
            return

        mode_note = "首次抓取将静默建立历史基线（不刷屏），后续新文章会自动推送。" if self.initial_fetch_silent else ""
        self.send_reply(
            user_id,
            "\n".join(
                [
                    f"✅ 已添加订阅源 **#{source_id} {source_name}**",
                    f"- **识别结果**：{resolved.hint}",
                    f"- **Feed 地址**：{resolved.feed_url}",
                    f"- **说明**：{mode_note}" if mode_note else "",
                ]
            ).strip(),
        )

        # 后台线程执行首次抓取（静默基线）以避免阻塞消息主循环
        threading.Thread(
            target=self._run_single_source_background,
            args=(user_id, source_id, False),
            daemon=True,
        ).start()

    def _cmd_list(self, user_id: str) -> None:
        sources = self._ensure_store().list_sources(user_id=user_id)
        if not sources:
            self.send_reply(user_id, "你还没有添加任何 RSS 订阅源。发送 `/rss add <链接> [备注名]` 开始订阅。")
            return

        lines = [f"## 📋 我的 RSS 订阅源（共 {len(sources)} 个）", ""]
        for s in sources:
            if not s["enabled"] and s["last_fetch_status"] == "paused":
                state_str = f"⛔ 自动暂停（连续失败 {s['fail_count']} 次）"
            elif s["enabled"]:
                state_str = "✅ 启用中"
            else:
                state_str = "⏸️ 已停用"
            hint = f" · {s['resolve_hint']}" if s.get("resolve_hint") else ""
            lines.append(f"- **#{s['id']} {s['name']}**（{state_str}，已收录 {s['article_count']} 篇{hint}）")
            lines.append(f"  {s['url']}")
            if s.get("last_error"):
                lines.append(f"  最近错误：{truncate_text(s['last_error'], 120)}")
        self.send_reply(user_id, "\n".join(lines))

    def _cmd_delete(self, user_id: str, rest: str) -> None:
        if not rest.isdigit():
            self.send_reply(user_id, "用法：`/rss del <编号>`（先发送 `/rss list` 查看编号）")
            return
        deleted = self._ensure_store().delete_source(user_id, int(rest))
        if not deleted:
            self.send_reply(user_id, f"未找到你名下编号为 `#{rest}` 的订阅源。")
            return
        self.send_reply(user_id, f"🗑️ 已删除订阅源 **#{deleted['id']} {deleted['name']}**。")

    def _cmd_toggle(self, user_id: str, rest: str) -> None:
        if not rest.isdigit():
            self.send_reply(user_id, "用法：`/rss toggle <编号>`")
            return
        updated = self._ensure_store().toggle_source(user_id, int(rest))
        if not updated:
            self.send_reply(user_id, f"未找到你名下编号为 `#{rest}` 的订阅源。")
            return
        status_label = "已启用（失败计数已清零）" if updated["enabled"] else "已停用"
        self.send_reply(user_id, f"已更新订阅源 **#{updated['id']} {updated['name']}**：{status_label}。")

    def _cmd_pull(self, user_id: str) -> None:
        sources = self._ensure_store().list_sources(user_id=user_id, enabled_only=True)
        if not sources:
            self.send_reply(user_id, "你当前没有启用中的 RSS 订阅源。发送 `/rss list` 查看状态。")
            return
        self.send_reply(user_id, f"⏳ 正在为你抓取 {len(sources)} 个启用中的订阅源，有新文章会自动推送...")
        threading.Thread(
            target=self._pull_user_sources_and_report,
            args=(user_id,),
            daemon=True,
        ).start()

    def _cmd_recent(self, user_id: str, rest: str) -> None:
        limit = 5
        if rest.isdigit():
            limit = max(1, min(10, int(rest)))
        articles = self._ensure_store().list_recent_articles(user_id, limit=limit)
        if not articles:
            self.send_reply(user_id, "暂无历史抓取文章。")
            return

        lines = [f"## 📰 最近抓取的 {len(articles)} 篇文章", ""]
        for idx, art in enumerate(articles, 1):
            summary = truncate_text(art.get("summary") or "", 100)
            lines.append(f"{idx}. **{art['title']}**（{art['source_name']}）")
            if summary:
                lines.append(f"   摘要：{summary}")
            lines.append(f"   原文：{art['link']}")
        self.send_reply(user_id, "\n".join(lines))

    def fetch_and_notify_source(self, source: dict) -> dict:
        """抓取单个订阅源、去重入库，并对新文章推送微信提醒。"""
        store = self._ensure_store()
        source_id = int(source["id"])
        user_id = str(source["user_id"])
        source_name = str(source["name"])
        is_silent = self.initial_fetch_silent and not bool(source["is_initialized"])

        result = {
            "source_id": source_id,
            "status": "success",
            "inserted": 0,
            "pushed": 0,
            "silent_baseline": is_silent,
            "error": None,
            "auto_paused": False,
        }

        try:
            entries = fetch_feed_entries(source["url"], timeout=self.fetch_timeout_seconds)
            entries = entries[: self.max_articles_per_feed]

            candidates: list[tuple[str, ParsedEntry]] = []
            seen_hashes: set[str] = set()
            for entry in entries:
                h = compute_article_hash(source_id, entry.guid, entry.link, entry.title)
                if h in seen_hashes:
                    continue
                seen_hashes.add(h)
                candidates.append((h, entry))

            existing_hashes = store.get_existing_hashes(seen_hashes)
            to_insert: list[dict] = []
            for unique_hash, entry in candidates:
                if unique_hash in existing_hashes:
                    continue

                summary = truncate_text(entry.content, 180)
                category = ""
                tags: list[str] = []
                if not is_silent and self.gemini_api_key:
                    ai_res = summarize_with_gemini(
                        title=entry.title,
                        source_name=source_name,
                        link=entry.link,
                        content=entry.content,
                        api_key=self.gemini_api_key,
                        model=self.gemini_model,
                        base_url=self.gemini_base_url,
                        timeout=self.fetch_timeout_seconds,
                    )
                    if ai_res:
                        summary, category, tags = ai_res

                to_insert.append(
                    {
                        "title": entry.title,
                        "link": entry.link,
                        "unique_hash": unique_hash,
                        "published": entry.published,
                        "summary": summary,
                        "category": category,
                        "tags": tags,
                        "push_status": "skipped" if is_silent else "pending",
                    }
                )

            saved = store.save_new_articles(source_id, user_id, to_insert)
            store.mark_source_success(source_id)
            result["inserted"] = len(saved)

            if not is_silent and saved:
                pushed = 0
                for art in saved[: self.max_push_per_cycle]:
                    msg = self._format_push_message(source_name, art)
                    send_res = self.send_reply(user_id, msg)
                    if isinstance(send_res, dict) and send_res.get("ok") is False:
                        store.mark_article_pushed(art["id"], "failed")
                    else:
                        store.mark_article_pushed(art["id"], "sent")
                        pushed += 1
                result["pushed"] = pushed

            return result
        except requests.Timeout as exc:
            err = f"[网络超时] 请求超过 {self.fetch_timeout_seconds}s：{exc}"
        except requests.HTTPError as exc:
            status_code = exc.response.status_code if exc.response is not None else "unknown"
            err = f"[网络错误] HTTP {status_code}"
        except requests.RequestException as exc:
            err = f"[网络错误] 连接异常：{exc}"
        except FeedParseError as exc:
            err = f"[解析失败] {exc}"
        except Exception as exc:
            err = f"[未知异常] {exc}"

        fail_count, auto_paused = store.mark_source_failure(source_id, err, self.max_fail_count)
        result["status"] = "failed"
        result["error"] = err
        result["auto_paused"] = auto_paused
        logger.warning("RSS 抓取失败 [user=%s #%d %s] (%d/%d): %s", user_id, source_id, source_name, fail_count, self.max_fail_count, err)
        return result

    def _format_push_message(self, source_name: str, art: dict) -> str:
        lines = [f"## 📰 {art['title']}", "", f"- **来源**：{source_name}"]
        if art.get("category"):
            lines.append(f"- **分类**：{art['category']}")
        tags = art.get("tags") or []
        if tags:
            lines.append(f"- **标签**：{' '.join(f'#{t}' for t in tags)}")
        if art.get("published"):
            lines.append(f"- **发布**：{art['published']}")
        summary = art.get("summary") or "暂无摘要"
        lines.extend(["", f"**摘要**：{summary}", "", f"原文链接：{art['link']}"])
        return "\n".join(lines)

    def _run_single_source_background(self, user_id: str, source_id: int, notify_result: bool) -> None:
        source = self._ensure_store().get_source(user_id, source_id)
        if not source:
            return
        res = self.fetch_and_notify_source(source)
        if notify_result:
            if res["status"] == "success":
                self.send_reply(user_id, f"抓取完成：新增 {res['inserted']} 篇，推送 {res['pushed']} 篇。")
            else:
                self.send_reply(user_id, f"⚠️ 抓取失败：{res['error']}")

    def _pull_user_sources_and_report(self, user_id: str) -> None:
        sources = self._ensure_store().list_sources(user_id=user_id, enabled_only=True)
        total_inserted = 0
        total_pushed = 0
        failed_notes: list[str] = []
        for source in sources:
            res = self.fetch_and_notify_source(source)
            if res["status"] == "success":
                total_inserted += res["inserted"]
                total_pushed += res["pushed"]
            else:
                pause_tip = "（已自动暂停）" if res["auto_paused"] else ""
                failed_notes.append(f"- #{source['id']} {source['name']}{pause_tip}：{res['error']}")

        lines = [f"✅ 抓取完成：共检查 {len(sources)} 个源，新增 {total_inserted} 篇，推送 {total_pushed} 篇。"]
        if failed_notes:
            lines.extend(["", "以下订阅源抓取失败：", *failed_notes])
        self.send_reply(user_id, "\n".join(lines))

    def poll_all_once(self) -> dict:
        """执行一轮全用户定时抓取与推送（加锁防并发重入）。"""
        if not self._poll_lock.acquire(blocking=False):
            return {"skipped": True}
        try:
            sources = self._ensure_store().list_sources(enabled_only=True)
            stats = {"sources": len(sources), "inserted": 0, "pushed": 0, "failed": 0}
            for source in sources:
                if self._stop_event.is_set():
                    break
                res = self.fetch_and_notify_source(source)
                if res["status"] == "success":
                    stats["inserted"] += res["inserted"]
                    stats["pushed"] += res["pushed"]
                else:
                    stats["failed"] += 1
            return stats
        finally:
            self._poll_lock.release()

    def _background_poll_loop(self) -> None:
        interval_sec = max(60, self.fetch_interval_minutes * 60)
        while not self._stop_event.wait(interval_sec):
            try:
                self.poll_all_once()
            except Exception as exc:
                self.on_error(exc, "background_poll_loop")


PLUGIN_CLASS = RssReminderPlugin
