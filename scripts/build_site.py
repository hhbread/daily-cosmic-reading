#!/usr/bin/env python3
"""
配置驱动的静态阅读精选站构建器（Daily Cosmic Reading / 通用多语言阅读精选架构）。

核心流程：
1. 读取 config.json 与历史状态 data/state.json；
2. 扫描 data/inbox/YYYY-MM-DD.json，对新增候选文章执行前置 HTTP 可用性体检；
3. 按配置比例将通过体检的文章与高权威参考池混编，生成 40-70 词独立编辑导语；
4. 依据 7 天归档重温规则自动抽取历史好文（单条最多重温 2 次，支持幂等重跑）；
5. 渲染全套现代杂志风静态站点 dist/（含 JSON-LD、Canonical、OG、RSS 2.0 + WebSub Hub、Sitemap、robots.txt）；
6. 同步更新仓库根目录 README.md（按日期倒序展示最近 30 期精选）；
7. 支持在部署完成后向 WebSub Hub 发送订阅更新通知。
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import hashlib
import html
import json
import re
import sys
from email.utils import format_datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import httpx


# 项目根目录默认定位在 scripts/ 的上一级目录
ROOT_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT_DIR / "config.json"
INBOX_DIR = ROOT_DIR / "data" / "inbox"
STATE_PATH = ROOT_DIR / "data" / "state.json"
DIST_DIR = ROOT_DIR / "dist"
README_PATH = ROOT_DIR / "README.md"

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
WHITESPACE_RE = re.compile(r"\s+")
CJK_RE = re.compile(r"[\u4e00-\u9fff]")


class HeadMetaParser(HTMLParser):
    """轻量 HTML 解析器：仅提取 <title> 与 <meta name='robots'|'googlebot'> 内容。"""

    def __init__(self) -> None:
        super().__init__()
        self.in_title = False
        self.title_parts: list[str] = []
        self.robots_contents: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_lower = tag.lower()
        if tag_lower == "title":
            self.in_title = True
        elif tag_lower == "meta":
            attr_map = {k.lower(): (v or "") for k, v in attrs}
            name = attr_map.get("name", "").strip().lower()
            if name in {"robots", "googlebot"}:
                content = attr_map.get("content", "").strip().lower()
                if content:
                    self.robots_contents.append(content)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "title":
            self.in_title = False

    def handle_data(self, data: str) -> None:
        if self.in_title:
            self.title_parts.append(data)

    @property
    def title(self) -> str:
        return WHITESPACE_RE.sub(" ", "".join(self.title_parts)).strip()


def load_json(path: Path, default: Any) -> Any:
    """读取 JSON 文件；若文件不存在则返回默认值。"""
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def save_json(path: Path, payload: Any) -> None:
    """以格式化 UTF-8 写入 JSON 文件，自动创建父目录。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def normalize_url(raw_url: str) -> str:
    """规范化 URL 用于去重：移除常见追踪参数与 fragment，统一小写协议与域名。"""
    raw_url = raw_url.strip()
    parsed = urlparse(raw_url)
    scheme = (parsed.scheme or "https").lower()
    netloc = parsed.netloc.lower()
    path = parsed.path or "/"
    # 过滤常见追踪参数，保留实质查询参数
    ignored_params = {"utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "ref", "fbclid", "gclid"}
    filtered_q = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=False) if k.lower() not in ignored_params]
    query = urlencode(filtered_q)
    return urlunparse((scheme, netloc, path, "", query, ""))


def extract_domain(url: str) -> str:
    """提取易读的来源域名（去掉 www. 前缀）。"""
    host = urlparse(url).netloc.lower()
    return host[4:] if host.startswith("www.") else host


def count_text_units(text: str, language: str = "en") -> int:
    """统计文本长度：中文按有效字符计，英文按词数计，方便跨语言配置复用。"""
    cleaned = WHITESPACE_RE.sub(" ", text).strip()
    if not cleaned:
        return 0
    if language.lower().startswith("zh") or len(CJK_RE.findall(cleaned)) > len(cleaned) * 0.3:
        return len(re.sub(r"\s+", "", cleaned))
    return len(cleaned.split())


def craft_editors_note(
    raw_summary: str,
    title: str,
    topic: str,
    url: str,
    digest_cfg: dict[str, Any],
    language: str,
) -> str:
    """
    生成符合配置字数区间（默认 40-70 词）的独立编辑导语。
    - 保留原文摘要的核心信息；
    - 偏短时基于 URL 确定性选取配置模板自然延展，保证每次构建输出稳定；
    - 偏长时在合适句末或词边界平滑收尾。
    """
    min_words = int(digest_cfg.get("editors_note_min_words", 40))
    max_words = int(digest_cfg.get("editors_note_max_words", 70))
    templates: list[str] = digest_cfg.get("note_enrichment_templates", [])

    text = WHITESPACE_RE.sub(" ", (raw_summary or "")).strip()
    if not text:
        text = f"An illuminating perspective on {title}, examining {topic.lower()} through thoughtful observation and clear context."
    if text and text[-1] not in ".!?。！？":
        text += "." if not language.lower().startswith("zh") else "。"

    # 若文本短于最小词数，按 URL 哈希确定性补充编辑评注
    if templates and count_text_units(text, language) < min_words:
        digest_idx = int(hashlib.sha256(url.encode("utf-8")).hexdigest()[:8], 16)
        used = 0
        while count_text_units(text, language) < min_words and used < len(templates):
            tpl = templates[(digest_idx + used) % len(templates)]
            addition = tpl.format(topic=topic or "cosmic culture", title=title)
            text = f"{text} {addition}".strip()
            used += 1

    # 若超出最大词数上限，优先按完整句子收尾，其次按词边界平滑截断
    if count_text_units(text, language) > max_words:
        if language.lower().startswith("zh"):
            clipped = text[:max_words].rstrip("，、；： ")
            if clipped and clipped[-1] not in "。！？":
                clipped += "。"
            text = clipped
        else:
            words = text.split()
            candidate = " ".join(words[:max_words])
            # 尝试回退到最后一个完整句号，前提是回退后仍满足最小词数
            last_end = max(candidate.rfind("."), candidate.rfind("!"), candidate.rfind("?"))
            if last_end != -1:
                sentence_trimmed = candidate[: last_end + 1]
                if count_text_units(sentence_trimmed, language) >= min_words:
                    return sentence_trimmed
            text = candidate.rstrip(",;:- ") + "."

    return text


def is_waf_tolerant_domain(host: str, waf_domains: list[str]) -> bool:
    """判断主机名是否属于配置中开启严格 WAF 防护的知名写作平台（支持子域名后缀匹配）。"""
    host_l = host.lower().strip(".")
    for dom in waf_domains:
        d = dom.lower().strip(".")
        if d and (host_l == d or host_l.endswith(f".{d}")):
            return True
    return False


async def check_single_url(
    client: httpx.AsyncClient,
    semaphore: asyncio.Semaphore,
    item: dict[str, Any],
    hc_cfg: dict[str, Any],
) -> tuple[bool, str, dict[str, Any]]:
    """
    前置 URL 可用性体检：
    1. 协议合法性校验；
    2. 正常要求 HTTP 200，遇到 429 或连接重置时自动退避重试一次；
    3. 对开启严格 WAF 的知名写作平台（waf_tolerant_domains），仅当遇到 403/429/连接重置时宽容放行，
       但对 404/410/5xx、跳转登录页及 noindex 仍严格拦截（不拦截 nofollow）。
    """
    url = str(item.get("url", "")).strip()
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return False, "invalid_url_scheme", item

    login_url_patterns = [p.lower() for p in hc_cfg.get("login_url_patterns", [])]
    login_title_keywords = [k.lower() for k in hc_cfg.get("login_title_keywords", [])]
    waf_domains: list[str] = hc_cfg.get("waf_tolerant_domains", [])
    is_waf_platform = is_waf_tolerant_domain(parsed.hostname or parsed.netloc, waf_domains)

    resp: httpx.Response | None = None
    last_err: str | None = None

    for attempt in range(2):
        async with semaphore:
            try:
                resp = await client.get(url)
                last_err = None
            except httpx.TimeoutException:
                resp = None
                last_err = "request_timeout"
            except httpx.HTTPError as exc:
                resp = None
                last_err = f"http_error:{type(exc).__name__}"

        # 遇到限流或协议重置时稍作退避再试一次，优先获取真实 200 做完整体检
        should_retry = (
            (resp is not None and resp.status_code == 429)
            or (last_err == "http_error:RemoteProtocolError")
        )
        if should_retry and attempt == 0:
            await asyncio.sleep(1.5)
            continue
        break

    if last_err is not None or resp is None:
        if is_waf_platform and last_err == "http_error:RemoteProtocolError":
            cleaned_item = dict(item)
            cleaned_item["url"] = url
            cleaned_item["_check_note"] = f"waf_tolerant:{last_err}"
            return True, cleaned_item["_check_note"], cleaned_item
        return False, last_err or "request_failed", item

    if resp.status_code != 200:
        reason = f"http_status_{resp.status_code}"
        if is_waf_platform and resp.status_code in {403, 429}:
            cleaned_item = dict(item)
            cleaned_item["url"] = url
            cleaned_item["_check_note"] = f"waf_tolerant:{reason}"
            return True, cleaned_item["_check_note"], cleaned_item
        return False, reason, item

    final_url = str(resp.url)
    final_parsed = urlparse(final_url)
    path_and_query = f"{final_parsed.path}?{final_parsed.query}".lower()
    for pat in login_url_patterns:
        if pat in path_and_query:
            return False, f"redirected_to_login({pat})", item

    x_robots = resp.headers.get("x-robots-tag", "").lower()
    if "noindex" in x_robots:
        return False, "header_x_robots_noindex", item

    content_type = resp.headers.get("content-type", "").lower()
    if "html" in content_type or not content_type:
        # 仅解析前 64KB HTML 头部即可完成 meta 与 title 检测，节省内存与时间
        head_snippet = resp.text[:65536]
        parser = HeadMetaParser()
        try:
            parser.feed(head_snippet)
        except Exception:
            pass

        for meta_val in parser.robots_contents:
            if "noindex" in meta_val:
                return False, "meta_robots_noindex", item

        page_title_lower = parser.title.lower()
        for kw in login_title_keywords:
            if kw in page_title_lower:
                return False, f"login_page_title({kw})", item

    cleaned_item = dict(item)
    cleaned_item["url"] = url
    return True, "ok", cleaned_item


async def filter_healthy_items(
    candidates: list[dict[str, Any]],
    hc_cfg: dict[str, Any],
    skip_check: bool = False,
) -> tuple[list[dict[str, Any]], list[tuple[str, str]]]:
    """批量并发执行候选文章 URL 体检，返回通过列表与剔除日志明细。"""
    if not candidates:
        return [], []
    if skip_check or not hc_cfg.get("enabled", True):
        return candidates, []

    timeout = float(hc_cfg.get("timeout_seconds", 12))
    max_concurrency = max(1, int(hc_cfg.get("max_concurrency", 8)))
    headers = {
        "User-Agent": hc_cfg.get("user_agent", "Mozilla/5.0 (compatible; DailyCosmicReading/1.0)"),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }

    semaphore = asyncio.Semaphore(max_concurrency)
    passed: list[dict[str, Any]] = []
    dropped: list[tuple[str, str]] = []

    async with httpx.AsyncClient(
        timeout=httpx.Timeout(timeout),
        follow_redirects=True,
        headers=headers,
    ) as client:
        tasks = [check_single_url(client, semaphore, item, hc_cfg) for item in candidates]
        results = await asyncio.gather(*tasks)

    for ok, reason, item in results:
        if ok:
            passed.append(item)
        else:
            dropped.append((str(item.get("url", "")), reason))
    return passed, dropped


def parse_inbox_file(path: Path) -> list[dict[str, Any]]:
    """解析单个 data/inbox/YYYY-MM-DD.json 文件，兼容列表或对象包装格式。"""
    raw = load_json(path, [])
    if isinstance(raw, dict):
        items = raw.get("items", [])
    elif isinstance(raw, list):
        items = raw
    else:
        items = []

    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in items:
        if not isinstance(entry, dict):
            continue
        url = str(entry.get("url", "")).strip()
        title = str(entry.get("title", "")).strip()
        if not url or not title:
            continue
        norm = normalize_url(url)
        if norm in seen:
            continue
        seen.add(norm)
        normalized.append(
            {
                "url": url,
                "normalized_url": norm,
                "title": title,
                "summary": str(entry.get("summary", "")).strip(),
                "topic": str(entry.get("topic", "Celestial Reading")).strip() or "Celestial Reading",
            }
        )
    return normalized


def select_authority_picks(
    authority_pool: list[dict[str, Any]],
    issue_date: str,
    count: int,
    exclude_norm_urls: set[str],
) -> list[dict[str, Any]]:
    """基于期号日期确定性轮换选取高权威参考链接，确保每天组合丰富且可复现。"""
    available = [
        item for item in authority_pool
        if normalize_url(item["url"]) not in exclude_norm_urls
    ]
    if not available or count <= 0:
        return []

    day_seed = int(hashlib.sha256(issue_date.encode("utf-8")).hexdigest()[:8], 16)
    start = day_seed % len(available)
    selected: list[dict[str, Any]] = []
    for offset in range(min(count, len(available))):
        pick = available[(start + offset) % len(available)]
        selected.append(
            {
                "url": pick["url"],
                "normalized_url": normalize_url(pick["url"]),
                "title": pick["title"],
                "summary": pick["summary"],
                "topic": pick.get("topic", "Reference"),
                "source_type": "authority",
            }
        )
    return selected


def interleave_items(primary: list[dict[str, Any]], secondary: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """将主文章列表与权威参考列表自然穿插编排，形成均衡的杂志阅读节奏。"""
    if not secondary:
        return list(primary)
    if not primary:
        return list(secondary)

    merged: list[dict[str, Any]] = []
    step = max(2, len(primary) // (len(secondary) + 1) + 1)
    sec_idx = 0
    for idx, item in enumerate(primary, start=1):
        merged.append(item)
        if idx % step == 0 and sec_idx < len(secondary):
            merged.append(secondary[sec_idx])
            sec_idx += 1
    while sec_idx < len(secondary):
        merged.append(secondary[sec_idx])
        sec_idx += 1
    return merged


def build_editions_and_update_state(
    config: dict[str, Any],
    state: dict[str, Any],
    skip_health_check: bool = False,
    recheck_all: bool = False,
) -> dict[str, Any]:
    """
    核心构建流水线：
    - 按日期顺序处理所有 data/inbox/YYYY-MM-DD.json；
    - 对新增未体检文章执行 HTTP 守门；
    - 生成每期 10-16 条权威混编主列表 + 7 天归档重温区块；
    - 幂等更新 data/state.json。
    """
    site_cfg = config["site"]
    digest_cfg = config["digest"]
    revisit_cfg = config["revisit"]
    hc_cfg = config["health_check"]
    authority_pool = config.get("authority_pool", [])
    language = site_cfg.get("language", "en")

    url_ledger: dict[str, dict[str, Any]] = state.setdefault("url_ledger", {})
    existing_issues: dict[str, dict[str, Any]] = state.setdefault("issues", {})
    verified_cache: dict[str, str] = state.setdefault("verified_cache", {})

    inbox_files = sorted(
        [p for p in INBOX_DIR.glob("*.json") if DATE_RE.match(p.stem)],
        key=lambda p: p.stem,
    )
    if not inbox_files:
        print("[WARN] data/inbox/ 目录下暂无 YYYY-MM-DD.json 文件。")
        return state

    min_items = int(digest_cfg.get("min_items", 10))
    max_items = int(digest_cfg.get("max_items", 16))
    inbox_min = int(digest_cfg.get("inbox_min", 9))
    inbox_max = int(digest_cfg.get("inbox_max", 12))
    auth_min = int(digest_cfg.get("authority_min", 3))
    auth_max = int(digest_cfg.get("authority_max", 4))

    revisit_enabled = bool(revisit_cfg.get("enabled", True))
    revisit_after_days = int(revisit_cfg.get("after_days", 7))
    revisit_max_items = int(revisit_cfg.get("max_items", 3))
    revisit_max_per_url = int(revisit_cfg.get("max_revisits_per_url", 2))

    # 重置所有历史记录的幂等计数集合，后续按期号升序精确重算
    for record in url_ledger.values():
        record.setdefault("featured_dates", [])
        record.setdefault("revisit_dates", [])

    total_passed = 0
    total_dropped = 0

    for inbox_path in inbox_files:
        issue_date = inbox_path.stem
        raw_candidates = parse_inbox_file(inbox_path)
        print(f"\n[ISSUE {issue_date}] 读取候选文章 {len(raw_candidates)} 篇 ({inbox_path.name})")

        # 将候选文章分为“已验通过缓存”和“待体检”两部分
        to_check: list[dict[str, Any]] = []
        cached_ok: list[dict[str, Any]] = []
        for item in raw_candidates:
            norm = item["normalized_url"]
            if not recheck_all and verified_cache.get(norm) == "ok":
                cached_ok.append(item)
            else:
                to_check.append(item)

        if to_check:
            checked_ok, dropped = asyncio.run(
                filter_healthy_items(to_check, hc_cfg, skip_check=skip_health_check)
            )
            for item in checked_ok:
                verified_cache[item["normalized_url"]] = "ok"
                note = item.pop("_check_note", "")
                if note:
                    print(f"  [PASS-WAF] {item['url']} | {note}")
                else:
                    print(f"  [PASS] {item['url']}")
            for bad_url, reason in dropped:
                verified_cache[normalize_url(bad_url)] = f"dropped:{reason}"
                print(f"  [DROP] {bad_url} | reason={reason}")
            total_passed += len(checked_ok)
            total_dropped += len(dropped)
        else:
            checked_ok = []
            print(f"  [CACHE] 全部 {len(cached_ok)} 篇候选文章已通过历史可用性校验，直接复用。")

        # 维持原始投递顺序
        ok_norm_set = {i["normalized_url"] for i in cached_ok} | {i["normalized_url"] for i in checked_ok}
        healthy_inbox = [i for i in raw_candidates if i["normalized_url"] in ok_norm_set]

        # 截取当期主投稿上限（默认最多 12 条）
        selected_inbox = healthy_inbox[:inbox_max]
        for item in selected_inbox:
            item["source_type"] = "inbox"

        # 计算当期需要混编的权威参考条数（正常 9-12 篇时配 3-4 条，保证总数在 10-16 条）
        if len(selected_inbox) >= inbox_min:
            auth_target = auth_max if len(selected_inbox) <= inbox_min + 1 else auth_min
            auth_target = min(auth_target, max_items - len(selected_inbox))
        else:
            # 当某期投递文章少于下限时，用权威池补齐到 min_items，确保阅读页内容饱满
            auth_target = max(auth_min, min_items - len(selected_inbox))
            auth_target = min(auth_target, max_items - len(selected_inbox))

        exclude_norms = {i["normalized_url"] for i in selected_inbox}
        selected_auth = select_authority_picks(authority_pool, issue_date, auth_target, exclude_norms)
        combined = interleave_items(selected_inbox, selected_auth)

        # 生成每条 40-70 词独立编辑导语并标准化展示结构
        rendered_items: list[dict[str, Any]] = []
        for idx, item in enumerate(combined, start=1):
            note = craft_editors_note(
                raw_summary=item.get("summary", ""),
                title=item["title"],
                topic=item.get("topic", "Celestial Reading"),
                url=item["url"],
                digest_cfg=digest_cfg,
                language=language,
            )
            rendered_items.append(
                {
                    "position": idx,
                    "url": item["url"],
                    "normalized_url": item["normalized_url"],
                    "title": item["title"],
                    "topic": item.get("topic", "Celestial Reading"),
                    "source_domain": extract_domain(item["url"]),
                    "source_type": item["source_type"],
                    "editors_note": note,
                    "word_count": count_text_units(note, language),
                }
            )

        # 更新 url_ledger 中的首次展示日期与出场记录（仅对 inbox 投稿文章追踪 7 天重温）
        for item in rendered_items:
            if item["source_type"] != "inbox":
                continue
            norm = item["normalized_url"]
            rec = url_ledger.get(norm)
            if not rec:
                rec = {
                    "url": item["url"],
                    "title": item["title"],
                    "topic": item["topic"],
                    "source_domain": item["source_domain"],
                    "editors_note": item["editors_note"],
                    "source_type": "inbox",
                    "first_seen": issue_date,
                    "featured_dates": [],
                    "revisit_dates": [],
                    "impressions": 0,
                    "revisit_count": 0,
                    "last_revisit": None,
                }
                url_ledger[norm] = rec
            else:
                if issue_date < rec["first_seen"]:
                    rec["first_seen"] = issue_date
                rec["title"] = item["title"]
                rec["editors_note"] = item["editors_note"]
                rec["topic"] = item["topic"]

            if issue_date not in rec["featured_dates"]:
                rec["featured_dates"].append(issue_date)
                rec["featured_dates"].sort()

        # 7 天归档重温槽：抽取满 7 天且重温次数 < 2 的 2-3 条历史文章
        revisit_items: list[dict[str, Any]] = []
        if revisit_enabled:
            current_dt = dt.date.fromisoformat(issue_date)
            in_today_main = {item["normalized_url"] for item in rendered_items}
            eligible: list[tuple[int, str, str, dict[str, Any]]] = []

            for norm, rec in url_ledger.items():
                if rec.get("source_type") != "inbox":
                    continue
                if norm in in_today_main:
                    continue
                first_dt = dt.date.fromisoformat(rec["first_seen"])
                age_days = (current_dt - first_dt).days
                if age_days < revisit_after_days:
                    continue
                # 排除当期本身已记录的幂等日期，精准判断是否已达重温上限
                prior_revisits = [d for d in rec.get("revisit_dates", []) if d < issue_date]
                if len(prior_revisits) >= revisit_max_per_url:
                    continue
                eligible.append((len(prior_revisits), rec["first_seen"], norm, rec))

            eligible.sort(key=lambda x: (x[0], x[1], x[2]))
            chosen = eligible[:revisit_max_items]
            for _, _, norm, rec in chosen:
                if issue_date not in rec["revisit_dates"]:
                    rec["revisit_dates"].append(issue_date)
                    rec["revisit_dates"].sort()
                revisit_items.append(
                    {
                        "url": rec["url"],
                        "normalized_url": norm,
                        "title": rec["title"],
                        "topic": rec.get("topic", "Archive Pick"),
                        "source_domain": rec.get("source_domain") or extract_domain(rec["url"]),
                        "editors_note": rec["editors_note"],
                        "first_seen": rec["first_seen"],
                    }
                )

        # 生成当期导言与核心主题汇总
        topics_unique: list[str] = []
        for it in rendered_items:
            if it["topic"] not in topics_unique:
                topics_unique.append(it["topic"])
        topics_summary = ", ".join(topics_unique[:4]) if topics_unique else "astronomy and reflection"
        intro = digest_cfg["editorial_intro_template"].format(
            date=issue_date,
            site_name=site_cfg["name"],
            total_count=len(rendered_items),
            topics_summary=topics_summary,
        )

        # 计算当期总阅读字数以便验收监控
        total_words = count_text_units(intro, language) + sum(
            count_text_units(f"{i['title']} {i['editors_note']}", language) for i in rendered_items
        ) + sum(
            count_text_units(f"{i['title']} {i['editors_note']}", language) for i in revisit_items
        )

        now_iso = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        prev_issue = existing_issues.get(issue_date, {})
        # 若内容未变化则保持原有 updated_at，确保 sitemap 的 lastmod 精准稳定
        fingerprint_payload = json.dumps(
            {"items": rendered_items, "revisit_items": revisit_items},
            ensure_ascii=False,
            sort_keys=True,
        )
        content_hash = hashlib.sha256(fingerprint_payload.encode("utf-8")).hexdigest()[:16]
        updated_at = prev_issue.get("updated_at", now_iso) if prev_issue.get("content_hash") == content_hash else now_iso

        existing_issues[issue_date] = {
            "date": issue_date,
            "lead_title": f"{site_cfg['name']} — {issue_date}",
            "intro": intro,
            "topics": topics_unique[:5],
            "items": rendered_items,
            "revisit_items": revisit_items,
            "total_words": total_words,
            "content_hash": content_hash,
            "updated_at": updated_at,
        }
        print(
            f"  [BUILT] 主精选 {len(rendered_items)} 条"
            f"（投稿 {sum(1 for x in rendered_items if x['source_type'] == 'inbox')} + "
            f"权威参考 {sum(1 for x in rendered_items if x['source_type'] == 'authority')}），"
            f"归档重温 {len(revisit_items)} 条，约 {total_words} 词。"
        )

    # 重算每条 URL 的汇总统计字段
    for rec in url_ledger.values():
        revisit_dates = sorted(set(rec.get("revisit_dates", [])))
        featured_dates = sorted(set(rec.get("featured_dates", [])))
        rec["featured_dates"] = featured_dates
        rec["revisit_dates"] = revisit_dates
        rec["revisit_count"] = len(revisit_dates)
        rec["impressions"] = len(featured_dates) + len(revisit_dates)
        rec["last_revisit"] = revisit_dates[-1] if revisit_dates else None

    state["last_build_utc"] = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    print(f"\n[SUMMARY] 本次实时体检通过 {total_passed} 篇，剔除 {total_dropped} 篇；累计已发布期数：{len(existing_issues)}。")
    return state


def render_stylesheet() -> str:
    """生成现代杂志风响应式样式表（纸感米白 + 深星蓝 + 暖金点缀）。"""
    return """/* Daily Cosmic Reading — Editorial Magazine Stylesheet */
:root {
  --bg: #faf8f4;
  --surface: #ffffff;
  --surface-alt: #f3efe7;
  --ink: #162032;
  --ink-muted: #516075;
  --accent: #9a6d2f;
  --accent-soft: #f5ebd9;
  --border: #e5dfd3;
  --radius: 12px;
  --max-width: 960px;
  --serif: "Georgia", "Iowan Old Style", "Palatino Linotype", "Times New Roman", serif;
  --sans: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
}

* { box-sizing: border-box; }

html, body {
  margin: 0;
  padding: 0;
  background: var(--bg);
  color: var(--ink);
  font-family: var(--sans);
  line-height: 1.7;
  -webkit-font-smoothing: antialiased;
}

a {
  color: var(--ink);
  text-decoration-color: rgba(154, 109, 47, 0.45);
  text-underline-offset: 3px;
  transition: color 0.15s ease, border-color 0.15s ease;
}

a:hover {
  color: var(--accent);
}

.container {
  width: 100%;
  max-width: var(--max-width);
  margin: 0 auto;
  padding: 0 22px;
}

.site-header {
  border-bottom: 1px solid var(--border);
  background: rgba(250, 248, 244, 0.94);
  position: sticky;
  top: 0;
  z-index: 20;
  backdrop-filter: blur(8px);
}

.header-inner {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 14px;
  padding: 18px 0;
}

.brand {
  text-decoration: none;
  display: inline-flex;
  flex-direction: column;
}

.brand-title {
  font-family: var(--serif);
  font-size: 1.45rem;
  font-weight: 700;
  letter-spacing: -0.01em;
  color: var(--ink);
}

.brand-sub {
  font-size: 0.78rem;
  color: var(--ink-muted);
  letter-spacing: 0.04em;
  text-transform: uppercase;
}

.site-nav {
  display: flex;
  flex-wrap: wrap;
  gap: 18px;
  font-size: 0.92rem;
  font-weight: 500;
}

.site-nav a {
  text-decoration: none;
  color: var(--ink-muted);
}

.site-nav a:hover,
.site-nav a.active {
  color: var(--ink);
  border-bottom: 2px solid var(--accent);
  padding-bottom: 2px;
}

.hero {
  padding: 46px 0 32px;
  border-bottom: 1px solid var(--border);
}

.eyebrow {
  display: inline-block;
  font-size: 0.78rem;
  font-weight: 600;
  letter-spacing: 0.1em;
  text-transform: uppercase;
  color: var(--accent);
  margin-bottom: 10px;
}

h1, h2, h3 {
  font-family: var(--serif);
  line-height: 1.28;
  margin-top: 0;
  color: var(--ink);
}

h1 {
  font-size: clamp(1.9rem, 3.6vw, 2.75rem);
  margin-bottom: 14px;
}

.lead {
  font-size: 1.06rem;
  color: var(--ink-muted);
  max-width: 72ch;
  margin: 0;
}

.featured-banner {
  margin-top: 28px;
  background: var(--surface);
  border: 1px solid var(--border);
  border-left: 4px solid var(--accent);
  border-radius: var(--radius);
  padding: 24px 26px;
  box-shadow: 0 6px 24px rgba(22, 32, 50, 0.04);
}

.meta-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
  font-size: 0.84rem;
  color: var(--ink-muted);
  margin-bottom: 8px;
}

.badge {
  display: inline-block;
  font-size: 0.73rem;
  font-weight: 600;
  letter-spacing: 0.05em;
  text-transform: uppercase;
  padding: 3px 9px;
  border-radius: 999px;
  background: var(--accent-soft);
  color: var(--accent);
}

.badge-muted {
  background: var(--surface-alt);
  color: var(--ink-muted);
}

.btn {
  display: inline-block;
  margin-top: 14px;
  padding: 9px 16px;
  border-radius: 8px;
  background: var(--ink);
  color: #ffffff;
  text-decoration: none;
  font-size: 0.88rem;
  font-weight: 600;
}

.btn:hover {
  background: var(--accent);
  color: #ffffff;
}

.section {
  padding: 36px 0;
}

.section-title {
  font-size: 1.45rem;
  margin-bottom: 18px;
  padding-bottom: 10px;
  border-bottom: 1px solid var(--border);
}

.edition-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(280px, 1fr));
  gap: 18px;
}

.edition-card {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  padding: 20px;
  display: flex;
  flex-direction: column;
  justify-content: space-between;
  transition: transform 0.15s ease, box-shadow 0.15s ease;
}

.edition-card:hover {
  transform: translateY(-2px);
  box-shadow: 0 8px 24px rgba(22, 32, 50, 0.06);
}

.edition-card h3 {
  font-size: 1.12rem;
  margin-bottom: 8px;
}

.edition-card p {
  font-size: 0.92rem;
  color: var(--ink-muted);
  margin: 0 0 12px;
}

.reading-list {
  display: flex;
  flex-direction: column;
  gap: 20px;
  padding: 0;
  list-style: none;
  margin: 0;
}

.reading-card {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  padding: 24px 26px;
}

.reading-card-header {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
  margin-bottom: 10px;
  font-size: 0.82rem;
  color: var(--ink-muted);
}

.reading-index {
  font-family: var(--serif);
  font-weight: 700;
  color: var(--accent);
  font-size: 0.95rem;
}

.reading-card h2 {
  font-size: 1.3rem;
  margin-bottom: 10px;
}

.reading-card h2 a {
  text-decoration: none;
}

.reading-card h2 a:hover {
  color: var(--accent);
}

.editors-note {
  margin: 0 0 14px;
  color: #2b384b;
  font-size: 0.99rem;
}

.editors-note strong {
  font-size: 0.84rem;
  text-transform: uppercase;
  letter-spacing: 0.06em;
  color: var(--accent);
  margin-right: 6px;
}

.source-link {
  font-size: 0.88rem;
  font-weight: 600;
  color: var(--accent);
  text-decoration: none;
}

.source-link:hover {
  text-decoration: underline;
}

.revisit-box {
  margin-top: 42px;
  background: var(--surface-alt);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  padding: 28px;
}

.revisit-box h2 {
  margin-bottom: 6px;
}

.revisit-subtitle {
  margin: 0 0 20px;
  color: var(--ink-muted);
  font-size: 0.94rem;
}

.revisit-item {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 18px 20px;
  margin-bottom: 14px;
}

.revisit-item:last-child {
  margin-bottom: 0;
}

.pager {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  gap: 14px;
  margin-top: 34px;
  padding-top: 22px;
  border-top: 1px solid var(--border);
  font-size: 0.92rem;
}

.archive-month {
  margin-bottom: 28px;
}

.archive-list {
  list-style: none;
  padding: 0;
  margin: 0;
  border-top: 1px solid var(--border);
}

.archive-list li {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  gap: 10px;
  padding: 13px 4px;
  border-bottom: 1px solid var(--border);
}

.prose {
  max-width: 68ch;
  font-size: 1.03rem;
}

.site-footer {
  margin-top: 56px;
  border-top: 1px solid var(--border);
  padding: 28px 0 42px;
  color: var(--ink-muted);
  font-size: 0.86rem;
}

.footer-inner {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  gap: 12px;
}

@media (max-width: 640px) {
  .reading-card, .featured-banner, .revisit-box {
    padding: 18px;
  }
  .hero {
    padding: 32px 0 24px;
  }
}
"""


def render_page_shell(
    config: dict[str, Any],
    *,
    title: str,
    description: str,
    canonical_path: str,
    active_nav: str,
    body_html: str,
    og_type: str = "website",
    json_ld: dict[str, Any] | None = None,
) -> str:
    """生成带完整 SEO Meta、Canonical、OG 标签与可选 JSON-LD 的 HTML5 页面骨架。"""
    site = config["site"]
    labels = config["ui_labels"]
    domain = site["domain"].rstrip("/")
    canonical_url = f"{domain}{canonical_path}"
    lang = html.escape(site.get("language", "en"))
    site_name = html.escape(site["name"])
    tagline = html.escape(site["tagline"])

    ld_block = ""
    if json_ld:
        ld_json = json.dumps(json_ld, ensure_ascii=False, indent=2)
        ld_block = f'\n  <script type="application/ld+json">\n{ld_json}\n  </script>'

    gsc_token = str(site.get("google_site_verification", "")).strip()
    gsc_block = (
        f'\n  <meta name="google-site-verification" content="{html.escape(gsc_token)}">'
        if gsc_token
        else ""
    )

    def nav_cls(key: str) -> str:
        return ' class="active"' if active_nav == key else ""

    return f"""<!DOCTYPE html>
<html lang="{lang}">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">{gsc_block}
  <title>{html.escape(title)}</title>
  <meta name="description" content="{html.escape(description)}">
  <link rel="canonical" href="{html.escape(canonical_url)}">
  <link rel="alternate" type="application/rss+xml" title="{site_name} RSS" href="{html.escape(domain)}/rss.xml">
  <meta property="og:type" content="{html.escape(og_type)}">
  <meta property="og:site_name" content="{site_name}">
  <meta property="og:title" content="{html.escape(title)}">
  <meta property="og:description" content="{html.escape(description)}">
  <meta property="og:url" content="{html.escape(canonical_url)}">
  <meta property="og:locale" content="{html.escape(site.get('locale', 'en_US'))}">
  <meta name="twitter:card" content="summary">
  <meta name="twitter:title" content="{html.escape(title)}">
  <meta name="twitter:description" content="{html.escape(description)}">
  <link rel="stylesheet" href="/assets/style.css">{ld_block}
</head>
<body>
  <header class="site-header">
    <div class="container header-inner">
      <a class="brand" href="/">
        <span class="brand-title">{site_name}</span>
        <span class="brand-sub">{tagline}</span>
      </a>
      <nav class="site-nav" aria-label="Primary">
        <a href="/"{nav_cls("home")}>{html.escape(labels["nav_home"])}</a>
        <a href="/archive/"{nav_cls("archive")}>{html.escape(labels["nav_archive"])}</a>
        <a href="/about/"{nav_cls("about")}>{html.escape(labels["nav_about"])}</a>
        <a href="/rss.xml">{html.escape(labels["nav_rss"])}</a>
      </nav>
    </div>
  </header>

  <main class="container">
{body_html}
  </main>

  <footer class="site-footer">
    <div class="container footer-inner">
      <div>&copy; {dt.date.today().year} {site_name} &middot; {html.escape(site.get("contact_note", ""))}</div>
      <div><a href="/archive/">{html.escape(labels["nav_archive"])}</a> &middot; <a href="/about/">{html.escape(labels["nav_about"])}</a> &middot; <a href="/rss.xml">RSS</a> &middot; <a href="/sitemap.xml">Sitemap</a></div>
    </div>
  </footer>
</body>
</html>
"""


def render_static_site(config: dict[str, Any], state: dict[str, Any]) -> None:
    """将所有精选期次渲染为 dist/ 完整静态站点、RSS 2.0、Sitemap 与 robots.txt。"""
    site = config["site"]
    labels = config["ui_labels"]
    digest_cfg = config["digest"]
    domain = site["domain"].rstrip("/")
    issues_map: dict[str, dict[str, Any]] = state.get("issues", {})
    sorted_dates = sorted(issues_map.keys(), reverse=True)

    # 准备输出目录
    DIST_DIR.mkdir(parents=True, exist_ok=True)
    (DIST_DIR / "assets").mkdir(parents=True, exist_ok=True)
    (DIST_DIR / "assets" / "style.css").write_text(render_stylesheet(), encoding="utf-8")

    # 1. 渲染每一期每日精选页 dist/digest/YYYY-MM-DD/index.html
    for idx, date_str in enumerate(sorted_dates):
        issue = issues_map[date_str]
        newer_date = sorted_dates[idx - 1] if idx > 0 else None
        older_date = sorted_dates[idx + 1] if idx + 1 < len(sorted_dates) else None

        cards_html: list[str] = []
        ld_elements: list[dict[str, Any]] = []

        for item in issue["items"]:
            badge_text = (
                labels["reference_badge"]
                if item.get("source_type") == "authority"
                else labels["curated_badge"]
            )
            badge_cls = "badge badge-muted" if item.get("source_type") == "authority" else "badge"
            cards_html.append(
                f"""      <li class="reading-card">
        <div class="reading-card-header">
          <span class="reading-index">#{item['position']:02d}</span>
          <span class="{badge_cls}">{html.escape(badge_text)}</span>
          <span>{html.escape(item['topic'])}</span>
          <span>&middot;</span>
          <span>{html.escape(item['source_domain'])}</span>
        </div>
        <h2><a href="{html.escape(item['url'])}" target="_blank" rel="noopener">{html.escape(item['title'])}</a></h2>
        <p class="editors-note"><strong>{html.escape(labels['editors_note_label'])}:</strong>{html.escape(item['editors_note'])}</p>
        <a class="source-link" href="{html.escape(item['url'])}" target="_blank" rel="noopener">{html.escape(labels['read_source_cta'])} &rarr;</a>
      </li>"""
            )
            ld_elements.append(
                {
                    "@type": "ListItem",
                    "position": item["position"],
                    "name": item["title"],
                    "url": item["url"],
                    "description": item["editors_note"],
                }
            )

        revisit_section = ""
        revisit_items = issue.get("revisit_items", [])
        if revisit_items:
            revisit_cards: list[str] = []
            for r_idx, r_item in enumerate(revisit_items, start=len(ld_elements) + 1):
                revisit_cards.append(
                    f"""      <article class="revisit-item">
        <div class="meta-row">
          <span class="badge badge-muted">{html.escape(r_item['topic'])}</span>
          <span>{html.escape(labels['first_featured_label'])}: {html.escape(r_item['first_seen'])}</span>
          <span>&middot;</span>
          <span>{html.escape(r_item['source_domain'])}</span>
        </div>
        <h3><a href="{html.escape(r_item['url'])}" target="_blank" rel="noopener">{html.escape(r_item['title'])}</a></h3>
        <p class="editors-note"><strong>{html.escape(labels['editors_note_label'])}:</strong>{html.escape(r_item['editors_note'])}</p>
        <a class="source-link" href="{html.escape(r_item['url'])}" target="_blank" rel="noopener">{html.escape(labels['read_source_cta'])} &rarr;</a>
      </article>"""
                )
                ld_elements.append(
                    {
                        "@type": "ListItem",
                        "position": r_idx,
                        "name": r_item["title"],
                        "url": r_item["url"],
                        "description": r_item["editors_note"],
                    }
                )
            revisit_section = f"""
    <section class="revisit-box" aria-labelledby="revisit-title">
      <h2 id="revisit-title">{html.escape(labels['revisit_heading'])}</h2>
      <p class="revisit-subtitle">{html.escape(labels['revisit_subtitle'])}</p>
{chr(10).join(revisit_cards)}
    </section>"""

        prev_link = (
            f'<a href="/digest/{older_date}/">&larr; {html.escape(labels["prev_edition"])}: {older_date}</a>'
            if older_date
            else "<span></span>"
        )
        next_link = (
            f'<a href="/digest/{newer_date}/">{html.escape(labels["next_edition"])}: {newer_date} &rarr;</a>'
            if newer_date
            else "<span></span>"
        )

        body_html = f"""    <section class="hero">
      <span class="eyebrow">{html.escape(labels['hero_eyebrow'])} &middot; {date_str}</span>
      <h1>{html.escape(issue['lead_title'])}</h1>
      <p class="lead">{html.escape(issue['intro'])}</p>
    </section>

    <section class="section">
      <ol class="reading-list">
{chr(10).join(cards_html)}
      </ol>{revisit_section}
      <nav class="pager" aria-label="Edition navigation">
        {prev_link}
        {next_link}
      </nav>
    </section>"""

        page_url = f"{domain}/digest/{date_str}/"
        json_ld = {
            "@context": "https://schema.org",
            "@type": "CollectionPage",
            "name": issue["lead_title"],
            "description": issue["intro"],
            "url": page_url,
            "datePublished": f"{date_str}T00:00:00Z",
            "dateModified": issue["updated_at"],
            "inLanguage": site.get("language", "en"),
            "isPartOf": {
                "@type": "WebSite",
                "name": site["name"],
                "url": f"{domain}/",
            },
            "mainEntity": {
                "@type": "ItemList",
                "name": f"Reading Selections for {date_str}",
                "numberOfItems": len(ld_elements),
                "itemListOrder": "https://schema.org/ItemListOrderAscending",
                "itemListElement": ld_elements,
            },
        }

        digest_dir = DIST_DIR / "digest" / date_str
        digest_dir.mkdir(parents=True, exist_ok=True)
        (digest_dir / "index.html").write_text(
            render_page_shell(
                config,
                title=f"{issue['lead_title']} | {site['name']}",
                description=issue["intro"],
                canonical_path=f"/digest/{date_str}/",
                active_nav="home",
                body_html=body_html,
                og_type="article",
                json_ld=json_ld,
            ),
            encoding="utf-8",
        )

    # 2. 渲染首页 dist/index.html（展示最新 30 期精选入口，1 跳直达）
    homepage_limit = int(digest_cfg.get("homepage_limit", 30))
    recent_dates = sorted_dates[:homepage_limit]
    featured_block = ""
    if recent_dates:
        latest = issues_map[recent_dates[0]]
        preview_titles = "".join(
            f'<li><a href="/digest/{latest["date"]}/">{html.escape(it["title"])}</a> <span style="color:var(--ink-muted);font-size:0.86rem;">({html.escape(it["source_domain"])})</span></li>'
            for it in latest["items"][:4]
        )
        featured_block = f"""      <div class="featured-banner">
        <div class="meta-row">
          <span class="badge">{html.escape(labels['latest_edition_badge'])}</span>
          <span>{latest['date']}</span>
          <span>&middot;</span>
          <span>{len(latest['items'])} {html.escape(labels['items_count_suffix'])}</span>
        </div>
        <h2><a href="/digest/{latest['date']}/">{html.escape(latest['lead_title'])}</a></h2>
        <p class="lead">{html.escape(latest['intro'])}</p>
        <ul style="margin:14px 0 4px;padding-left:18px;font-size:0.94rem;">{preview_titles}</ul>
        <a class="btn" href="/digest/{latest['date']}/">{html.escape(labels['read_edition_cta'])} &rarr;</a>
      </div>"""

    grid_cards: list[str] = []
    for d in recent_dates:
        iss = issues_map[d]
        topics_text = " · ".join(iss.get("topics", [])[:3])
        grid_cards.append(
            f"""        <article class="edition-card">
          <div>
            <div class="meta-row">
              <span>{d}</span>
              <span>&middot;</span>
              <span>{len(iss['items'])} {html.escape(labels['items_count_suffix'])}</span>
            </div>
            <h3><a href="/digest/{d}/">{html.escape(iss['lead_title'])}</a></h3>
            <p>{html.escape(iss['intro'][:155])}{"..." if len(iss['intro']) > 155 else ""}</p>
          </div>
          <div style="font-size:0.82rem;color:var(--accent);font-weight:600;">{html.escape(topics_text)}</div>
        </article>"""
        )

    home_body = f"""    <section class="hero">
      <span class="eyebrow">{html.escape(labels['hero_eyebrow'])}</span>
      <h1>{html.escape(site['name'])}</h1>
      <p class="lead">{html.escape(site['description'])}</p>
{featured_block}
    </section>

    <section class="section">
      <h2 class="section-title">{html.escape(labels['recent_editions_heading'])}</h2>
      <div class="edition-grid">
{chr(10).join(grid_cards)}
      </div>
    </section>"""

    home_ld = {
        "@context": "https://schema.org",
        "@type": "WebSite",
        "name": site["name"],
        "url": f"{domain}/",
        "description": site["description"],
        "inLanguage": site.get("language", "en"),
    }
    (DIST_DIR / "index.html").write_text(
        render_page_shell(
            config,
            title=f"{site['name']} — {site['tagline']}",
            description=site["description"],
            canonical_path="/",
            active_nav="home",
            body_html=home_body,
            json_ld=home_ld,
        ),
        encoding="utf-8",
    )

    # 3. 渲染归档页 dist/archive/index.html
    grouped: dict[str, list[dict[str, Any]]] = {}
    for d in sorted_dates:
        ym = d[:7]
        grouped.setdefault(ym, []).append(issues_map[d])

    month_blocks: list[str] = []
    for ym, month_issues in grouped.items():
        li_rows = "\n".join(
            f'        <li><a href="/digest/{iss["date"]}/"><strong>{iss["date"]}</strong> &mdash; {html.escape(iss["lead_title"])}</a><span style="color:var(--ink-muted);font-size:0.88rem;">{len(iss["items"])} {html.escape(labels["items_count_suffix"])}</span></li>'
            for iss in month_issues
        )
        month_blocks.append(
            f"""      <div class="archive-month">
        <h2>{ym}</h2>
        <ul class="archive-list">
{li_rows}
        </ul>
      </div>"""
        )

    archive_body = f"""    <section class="hero">
      <span class="eyebrow">{html.escape(labels['nav_archive'])}</span>
      <h1>{html.escape(labels['archive_heading'])}</h1>
      <p class="lead">{html.escape(labels['archive_subtitle'])}</p>
    </section>
    <section class="section">
{chr(10).join(month_blocks)}
    </section>"""

    (DIST_DIR / "archive").mkdir(parents=True, exist_ok=True)
    (DIST_DIR / "archive" / "index.html").write_text(
        render_page_shell(
            config,
            title=f"{labels['archive_heading']} | {site['name']}",
            description=labels["archive_subtitle"],
            canonical_path="/archive/",
            active_nav="archive",
            body_html=archive_body,
        ),
        encoding="utf-8",
    )

    # 4. 渲染关于页 dist/about/index.html
    about_paras = "\n".join(f"      <p>{html.escape(p)}</p>" for p in site.get("about_paragraphs", []))
    about_body = f"""    <section class="hero">
      <span class="eyebrow">{html.escape(labels['nav_about'])}</span>
      <h1>{html.escape(labels['about_heading'])}</h1>
      <p class="lead">{html.escape(site['tagline'])}</p>
    </section>
    <section class="section prose">
{about_paras}
      <p><a href="/rss.xml">{html.escape(labels['nav_rss'])}</a> &middot; <a href="/archive/">{html.escape(labels['nav_archive'])}</a></p>
    </section>"""

    (DIST_DIR / "about").mkdir(parents=True, exist_ok=True)
    (DIST_DIR / "about" / "index.html").write_text(
        render_page_shell(
            config,
            title=f"{labels['about_heading']} | {site['name']}",
            description=site["description"],
            canonical_path="/about/",
            active_nav="about",
            body_html=about_body,
        ),
        encoding="utf-8",
    )

    # 5. 生成 dist/sitemap.xml（精准 ISO <lastmod>）
    latest_mod = (
        issues_map[sorted_dates[0]]["updated_at"]
        if sorted_dates
        else dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    )
    sitemap_entries = [
        (f"{domain}/", latest_mod, "daily", "1.0"),
        (f"{domain}/archive/", latest_mod, "daily", "0.8"),
        (f"{domain}/about/", latest_mod, "monthly", "0.5"),
    ]
    for d in sorted_dates:
        sitemap_entries.append((f"{domain}/digest/{d}/", issues_map[d]["updated_at"], "weekly", "0.9"))

    url_xml_rows = "\n".join(
        f"""  <url>
    <loc>{html.escape(loc)}</loc>
    <lastmod>{html.escape(lastmod)}</lastmod>
    <changefreq>{freq}</changefreq>
    <priority>{prio}</priority>
  </url>"""
        for loc, lastmod, freq, prio in sitemap_entries
    )
    sitemap_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
{url_xml_rows}
</urlset>
"""
    (DIST_DIR / "sitemap.xml").write_text(sitemap_xml, encoding="utf-8")

    # 6. 生成 dist/rss.xml（标准 RSS 2.0，内嵌 WebSub Hub 声明）
    hub_url = config.get("websub", {}).get("hub_url", "https://pubsubhubbub.appspot.com/")
    rss_limit = int(digest_cfg.get("rss_limit", 30))
    rss_items_xml: list[str] = []
    for d in sorted_dates[:rss_limit]:
        iss = issues_map[d]
        link = f"{domain}/digest/{d}/"
        pub_dt = dt.datetime.fromisoformat(iss["updated_at"].replace("Z", "+00:00"))
        pub_rfc822 = format_datetime(pub_dt)
        bullet_html = "".join(
            f'<li><a href="{html.escape(it["url"])}">{html.escape(it["title"])}</a> — {html.escape(it["editors_note"])}</li>'
            for it in iss["items"]
        )
        desc_html = f"<p>{html.escape(iss['intro'])}</p><ul>{bullet_html}</ul>"
        rss_items_xml.append(
            f"""    <item>
      <title>{html.escape(iss['lead_title'])}</title>
      <link>{html.escape(link)}</link>
      <guid isPermaLink="true">{html.escape(link)}</guid>
      <pubDate>{pub_rfc822}</pubDate>
      <description><![CDATA[{desc_html}]]></description>
    </item>"""
        )

    last_build_rfc822 = format_datetime(dt.datetime.now(dt.timezone.utc))
    rss_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom">
  <channel>
    <title>{html.escape(site['name'])}</title>
    <link>{html.escape(domain)}/</link>
    <description>{html.escape(site['description'])}</description>
    <language>{html.escape(site.get('language', 'en'))}</language>
    <lastBuildDate>{last_build_rfc822}</lastBuildDate>
    <atom:link rel="self" href="{html.escape(domain)}/rss.xml" type="application/rss+xml"/>
    <atom:link rel="hub" href="{html.escape(hub_url)}"/>
{chr(10).join(rss_items_xml)}
  </channel>
</rss>
"""
    (DIST_DIR / "rss.xml").write_text(rss_xml, encoding="utf-8")

    # 7. 生成 dist/robots.txt
    robots_txt = f"""User-agent: *
Allow: /

Sitemap: {domain}/sitemap.xml
"""
    (DIST_DIR / "robots.txt").write_text(robots_txt, encoding="utf-8")


def render_readme(config: dict[str, Any], state: dict[str, Any]) -> None:
    """将最近 30 期精选好文按日期倒序优雅渲染到仓库根目录 README.md。"""
    site = config["site"]
    digest_cfg = config["digest"]
    domain = site["domain"].rstrip("/")
    readme_limit = int(digest_cfg.get("readme_limit", 30))
    issues_map: dict[str, dict[str, Any]] = state.get("issues", {})
    sorted_dates = sorted(issues_map.keys(), reverse=True)[:readme_limit]

    lines: list[str] = [
        f"# {site['name']}",
        "",
        f"> {site['tagline']}",
        "",
        site["description"],
        "",
        f"- **Web Edition:** [{domain}]({domain}/)",
        f"- **RSS Feed:** [{domain}/rss.xml]({domain}/rss.xml)",
        f"- **Full Archive:** [{domain}/archive/]({domain}/archive/)",
        "",
        "---",
        "",
        f"## Recent Editions (Latest {readme_limit})",
        "",
    ]

    for d in sorted_dates:
        iss = issues_map[d]
        edition_url = f"{domain}/digest/{d}/"
        lines.append(f"### [{d} — {iss['lead_title']}]({edition_url})")
        lines.append("")
        lines.append(iss["intro"])
        lines.append("")
        for item in iss["items"]:
            lines.append(
                f"- **[{item['title']}]({item['url']})** (`{item['topic']}` · {item['source_domain']})  "
            )
            lines.append(f"  {item['editors_note']}")
        revisit_items = iss.get("revisit_items", [])
        if revisit_items:
            lines.append("")
            lines.append("**Worth Re-Reading from the Archive:**")
            for r_item in revisit_items:
                lines.append(
                    f"- [{r_item['title']}]({r_item['url']}) *(originally featured {r_item['first_seen']} · {r_item['source_domain']})*"
                )
        lines.append("")

    lines.extend(
        [
            "---",
            "",
            "## About This Repository",
            "",
            "This repository hosts the editorial configuration, curated daily reading lists, and static site generator behind "
            f"[{site['name']}]({domain}/). Each edition verifies link availability before publishing and pairs selected essays "
            "with independent editorial notes and enduring institutional references.",
            "",
        ]
    )

    README_PATH.write_text("\n".join(lines), encoding="utf-8")


def notify_websub(config: dict[str, Any]) -> bool:
    """向 WebSub Hub（如 Google PubSubHubbub）发送订阅源更新广播。"""
    websub_cfg = config.get("websub", {})
    hub_url = str(websub_cfg.get("hub_url", "")).strip()
    feed_urls: list[str] = websub_cfg.get("feed_urls", [])
    if not hub_url or not feed_urls:
        print("[WEBSUB] 未配置 hub_url 或 feed_urls，跳过通知。")
        return True

    all_ok = True
    with httpx.Client(timeout=15) as client:
        for feed_url in feed_urls:
            try:
                resp = client.post(
                    hub_url,
                    data={"hub.mode": "publish", "hub.url": feed_url},
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
                ok = resp.status_code in {200, 202, 204}
                print(f"[WEBSUB] hub={hub_url} | url={feed_url} | status={resp.status_code} | ok={ok}")
                if not ok:
                    all_ok = False
            except httpx.HTTPError as exc:
                print(f"[WEBSUB] 通知异常: {exc}")
                all_ok = False
    return all_ok


def main() -> int:
    parser = argparse.ArgumentParser(description="Build static reading digest site and sync README.")
    parser.add_argument("--skip-health-check", action="store_true", help="跳过实时 HTTP 链接体检（仅用于离线调试）")
    parser.add_argument("--recheck-all", action="store_true", help="忽略历史体检缓存，重新校验全部候选链接")
    parser.add_argument("--notify", action="store_true", help="构建完成后立即发送 WebSub 更新通知")
    parser.add_argument("--notify-only", action="store_true", help="仅发送 WebSub 更新通知（用于部署完成后调用）")
    args = parser.parse_args()

    config = load_json(CONFIG_PATH, None)
    if not config:
        print(f"[ERROR] 找不到配置文件: {CONFIG_PATH}", file=sys.stderr)
        return 1

    if args.notify_only:
        return 0 if notify_websub(config) else 1

    state = load_json(STATE_PATH, {"url_ledger": {}, "issues": {}, "verified_cache": {}})
    state = build_editions_and_update_state(
        config,
        state,
        skip_health_check=args.skip_health_check,
        recheck_all=args.recheck_all,
    )
    save_json(STATE_PATH, state)
    render_static_site(config, state)
    render_readme(config, state)
    print(f"[DONE] 静态站点已生成至 {DIST_DIR}，README.md 与 state.json 已同步更新。")

    if args.notify:
        notify_websub(config)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
