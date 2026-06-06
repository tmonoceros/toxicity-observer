import logging
import re
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from copy import copy
from urllib.parse import urlparse, parse_qs

import requests
from bs4 import BeautifulSoup
import os

from ..models import SteamPost

logger = logging.getLogger(__name__)

STEAM_COMMUNITY = "https://steamcommunity.com"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36"
}
REQUEST_DELAY = 1.0  # seconds between requests


class SteamScraper:
    def __init__(self, config: dict):
        self._use_cache = config.get("development_web_cache", False)
        self._cutoff_hours = config.get("cutoff_hours", 24)
        if (self._use_cache and Path("cache/web_cache").exists()):
            logger.info(f"Development web cache enabled and found")
        elif self._use_cache:
            logger.info(f"Initialized empty development web cache")
        else: 
            logger.info(f"Development web cache disabled, live Steam requests only")

    def _get(self, url: str) -> BeautifulSoup:
        """Fetch a URL and return parsed soup."""
        os.makedirs("cache/web_cache", exist_ok=True)
        cache_path = Path("cache/web_cache") / (re.sub(r"[^a-zA-Z0-9]", "_", url) + ".html")
        if self._use_cache and cache_path.exists():
            with open(cache_path, "r", encoding="utf-8") as f:
                return BeautifulSoup(f.read(), "lxml")
        time.sleep(REQUEST_DELAY)
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
        with open(cache_path, "w", encoding="utf-8") as f:
            f.write(resp.text)
        return BeautifulSoup(resp.text, "lxml")

    def scrape_app(self, app_id: str) -> list[SteamPost]:
        """Main entry point: scrape all recent posts for a Steam app."""
        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(hours=self._cutoff_hours)
        logger.debug(f"Scraping Steam app {app_id}")
        logger.debug(f"Cutoff time: {cutoff.isoformat()}")

        subforums = self._discover_subforums(app_id)
        all_posts = []

        for sf in subforums:
            logger.debug(f"Processing subforum: {sf['url']}")
            threads = self._scan_threads(sf["url"], cutoff)

            for thread in threads:
                logger.debug(f"Extracting posts from: {thread['url']}")
                posts = self._extract_posts(thread["url"], cutoff)
                all_posts.extend(posts)
                logger.debug(f"Found {len(posts)} recent posts")

        logger.debug(f"Total posts collected: {len(all_posts)}")
        return [SteamPost(**post) for post in all_posts]

    def _discover_subforums(self, app_id: str) -> list[dict]:
        """Discover all subforums for an app."""
        url = f"{STEAM_COMMUNITY}/app/{app_id}/discussions/"
        logger.debug(f"Discovering subforums: {url}")
        soup = self._get(url)

        subforums = []
        forum_list = soup.select("div.rightbox.forum_list .rightbox_list_option")
        for option in forum_list:
            link = option.select_one(".forum_list_name a.whiteLink")
            if not link:
                continue
            href = link.get("href", "")
            count_el = option.select_one(".forum_list_postcount")
            thread_count = count_el.get_text(strip=True) if count_el else "0"
            subforums.append({"url": href, "thread_count": thread_count})

        logger.debug(f"Found {len(subforums)} subforums")
        return subforums

    def _scan_threads(self, subforum_url: str, cutoff: datetime, max_pages: int = 50) -> list[dict]:
        """Scan a subforum for threads with recent activity."""
        now = datetime.now(timezone.utc)
        recent_threads = []
        page = 0
        sep = "&" if "?" in subforum_url else "?"

        while True:
            page_url = f"{subforum_url}{sep}fp={page + 1}" if page > 0 else subforum_url
            logger.debug(f"Scanning threads page: {page_url}")
            soup = self._get(page_url)

            topics = soup.select("div.forum_topic")
            if not topics:
                break

            all_old = True
            unparseable = 0
            for topic in topics:
                overlay = topic.select_one("a.forum_topic_overlay")
                if not overlay:
                    continue

                thread_url = overlay.get("href", "")
                thread_id = topic.get("data-gidforumtopic", "")

                lastpost_el = topic.select_one("div.forum_topic_lastpost[data-timestamp]")
                data_ts = lastpost_el.get("data-timestamp") if lastpost_el else None
                try:
                    last_post_time = datetime.fromtimestamp(int(data_ts), tz=timezone.utc) if data_ts else None
                except (ValueError, OSError):
                    last_post_time = None

                if last_post_time and last_post_time >= cutoff:
                    all_old = False
                    recent_threads.append({
                        "url": thread_url,
                        "id": thread_id,
                        "last_post_time": last_post_time,
                    })
                elif last_post_time and last_post_time < cutoff:
                    continue  # old thread, but keep checking this page
                else:
                    unparseable += 1
                    logger.warning(f"Could not parse last post time for thread: {thread_url}")

            # If every thread on the page was unparseable (no tooltips), stop
            if unparseable == len(topics):
                logger.debug("No parseable timestamps on page, skipping subforum")
                break

            if all_old:
                logger.debug("All threads on page are older than 24h, stopping pagination")
                break

            page += 1
            if page >= max_pages:
                logger.debug(f"Reached max page limit ({max_pages}), stopping")
                break

        logger.debug(f"Found {len(recent_threads)} recent threads in subforum")
        return recent_threads

    def _extract_posts(self, thread_url: str, cutoff: datetime) -> list[dict]:
        """Extract recent posts from a thread, including the original post on page 1."""
        posts = []

        # First fetch to determine total pages
        soup = self._get(thread_url)
        total_pages = _extract_total_pages(soup)

        # Start from the last page and work backwards
        current_page = total_pages
        while current_page >= 1:
            if current_page != total_pages or total_pages > 1:
                page_url = f"{thread_url}?ctp={current_page}"
                soup = self._get(page_url)
            else:
                page_url = thread_url

            # Extract the original post on page 1 only
            if current_page == 1:
                op = self._extract_op(soup, page_url, cutoff)
                if op:
                    posts.append(op)

            comments = soup.select("div.commentthread_comment")
            found_old = False

            for comment in comments:
                # Timestamp
                ts_el = comment.select_one(".commentthread_comment_timestamp[data-timestamp]")
                if not ts_el:
                    continue
                data_ts = ts_el.get("data-timestamp")
                try:
                    post_time = datetime.fromtimestamp(int(data_ts), tz=timezone.utc)
                except (ValueError, OSError):
                    logger.debug(f"Skipping comment (bad timestamp): data_ts={data_ts!r} {page_url}")
                    continue

                if post_time < cutoff:
                    found_old = True
                    logger.debug(f"Skipping comment (too old): {post_time.isoformat()} {page_url}")
                    continue

                # Author
                author_el = comment.select_one("a.commentthread_author_link")
                author_profile = author_el.get("href", "") if author_el else ""
                author_name = author_el.get_text(strip=True) if author_el else ""

                # Content — handle quoted text separately
                content_el = comment.select_one("div.commentthread_comment_text")
                content = _extract_comment_text(content_el) if content_el else ""

                # Post ID for link
                comment_id = comment.get("id", "")  # e.g. "comment_757304275016774278"
                post_id = comment_id.replace("comment_", "") if comment_id.startswith("comment_") else ""
                post_url = f"{page_url}#c{post_id}" if post_id else page_url

                logger.debug(f"Collected comment: author={author_name!r} ts={post_time.isoformat()} url={post_url} text={content[:60]!r}")
                posts.append({
                    "author_name": author_name,
                    "author_profile": author_profile,
                    "timestamp": int(post_time.timestamp()),
                    "content": content,
                    "url": post_url,
                    "title": None,
                })

            if found_old or current_page == 1:
                break
            current_page -= 1

        return posts

    def fetch_post(self, url: str) -> SteamPost | None:
        """Fetch a single Steam forum post by its direct URL.

        Supports both comment URLs (with #cNNN fragment) and OP/thread URLs.
        Returns None if the post cannot be found or parsed.
        """
        parsed = urlparse(url)
        fragment = parsed.fragment  # e.g. "c987654321"
        comment_id = fragment[1:] if fragment.startswith("c") else ""

        query = parse_qs(parsed.query)
        start_page = int(query.get("ctp", ["1"])[0])

        # Preserve the trailing slash from the original path so Steam doesn't redirect.
        thread_base = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
        _no_cutoff = datetime(1970, 1, 1, tzinfo=timezone.utc)

        # Use bare URL for page 1 (matches _extract_posts behaviour for single-page threads).
        first_url = thread_base if start_page == 1 else f"{thread_base}?ctp={start_page}"
        first_soup = self._get(first_url)
        total_pages = _extract_total_pages(first_soup)

        if not comment_id:
            op = self._extract_op(first_soup, thread_base, _no_cutoff)
            return SteamPost(**op) if op else None

        # Try the hinted page first, then search all remaining pages.
        pages_to_try = [start_page] + [p for p in range(1, total_pages + 1) if p != start_page]

        comment = None
        for page_num in pages_to_try:
            if page_num == start_page:
                soup = first_soup
            elif page_num == 1:
                soup = self._get(thread_base)
            else:
                soup = self._get(f"{thread_base}?ctp={page_num}")
            comment = soup.select_one(f"div#comment_{comment_id}")
            if comment is not None:
                break

        if comment is None:
            logger.warning(f"Comment #{comment_id} not found in {total_pages} pages of {thread_base}")
            return None

        ts_el = comment.select_one(".commentthread_comment_timestamp[data-timestamp]")
        if not ts_el:
            return None
        data_ts = ts_el.get("data-timestamp")
        try:
            post_time = datetime.fromtimestamp(int(data_ts), tz=timezone.utc)
        except (ValueError, OSError):
            return None

        author_el = comment.select_one("a.commentthread_author_link")
        author_profile = author_el.get("href", "") if author_el else ""
        author_name = author_el.get_text(strip=True) if author_el else ""

        content_el = comment.select_one("div.commentthread_comment_text")
        content = _extract_comment_text(content_el) if content_el else ""

        return SteamPost(
            author_name=author_name,
            author_profile=author_profile,
            timestamp=int(post_time.timestamp()),
            content=content,
            url=url,
            title=None,
        )

    def _extract_op(self, soup: BeautifulSoup, page_url: str, cutoff: datetime) -> dict | None:
        """Extract the original post (forum_op) from a thread page."""
        op_el = soup.select_one("div.forum_op")
        if not op_el:
            return None

        # Timestamp
        ts_el = op_el.select_one(".commentthread_comment_timestamp[data-timestamp]")
        if not ts_el:
            return None
        data_ts = ts_el.get("data-timestamp")
        if not data_ts:
            return None
        try:
            post_time = datetime.fromtimestamp(int(data_ts), tz=timezone.utc)
        except (ValueError, OSError):
            logger.debug(f"Skipping OP (bad timestamp): data_ts={data_ts!r} {page_url}")
            return None

        if post_time < cutoff:
            logger.debug(f"Skipping OP (too old): {post_time.isoformat()} {page_url}")
            return None

        # Title
        title_el = op_el.select_one("div.topic")
        title = title_el.get_text(strip=True) if title_el else None

        # Author
        author_el = op_el.select_one("a.forum_op_author")
        author_name = author_el.get_text(strip=True) if author_el else ""
        author_profile = author_el.get("href", "") if author_el else ""

        # Content
        content_el = op_el.select_one("div.content")
        content = _extract_comment_text(content_el) if content_el else ""

        logger.debug(f"Collected OP: author={author_name!r} ts={post_time.isoformat()} title={title!r} url={page_url}")
        return {
            "author_name": author_name,
            "author_profile": author_profile,
            "timestamp": int(post_time.timestamp()),
            "content": content,
            "url": page_url,
            "title": title,
        }



def _extract_total_pages(soup: BeautifulSoup) -> int:
    """Extract total comment pages from 'Showing X-Y of Z comments' text."""
    paging = soup.select_one(".forum_paging")
    if not paging:
        return 1
    text = paging.get_text()
    match = re.search(r"of\s+([\d,]+)\s+comment", text)
    if not match:
        return 1
    total_comments = int(match.group(1).replace(",", ""))
    per_page = 15  # Steam default
    # Also check from "Showing X-Y"
    range_match = re.search(r"Showing\s+([\d,]+)-([\d,]+)", text)
    if range_match:
        start = int(range_match.group(1).replace(",", ""))
        end = int(range_match.group(2).replace(",", ""))
        if end >= start:
            per_page = end - start + 1
    if per_page <= 0:
        per_page = 15
    return max(1, (total_comments + per_page - 1) // per_page)


def _extract_comment_text(el: BeautifulSoup) -> str:
    """Extract comment text, stripping quoted sections entirely."""
    el = copy(el)
    for quote in el.select("blockquote.bb_blockquote"):
        quote.decompose()
    return el.get_text(strip=True)
