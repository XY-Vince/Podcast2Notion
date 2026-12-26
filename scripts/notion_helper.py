import logging
import os
import re
import time

from notion_client import Client
from datetime import timedelta
from dotenv import load_dotenv
load_dotenv()
from utils import (
    format_date,
    get_date,
    get_first_and_last_day_of_month,
    get_first_and_last_day_of_week,
    get_first_and_last_day_of_year,
    get_icon,
    get_relation,
    get_title,
)

TAG_ICON_URL = "https://www.notion.so/icons/tag_gray.svg"
USER_ICON_URL = "https://www.notion.so/icons/user-circle-filled_gray.svg"
TARGET_ICON_URL = "https://www.notion.so/icons/target_red.svg"
BOOKMARK_ICON_URL = "https://www.notion.so/icons/bookmark_gray.svg"

RETRYABLE_STATUS_CODES = {409, 429, 500, 502, 503, 504}
DEFAULT_MIN_REQUEST_INTERVAL = 0.35
DEFAULT_MAX_RETRIES = 6
DEFAULT_RETRY_BASE_DELAY = 1.5
DEFAULT_RETRY_MAX_DELAY = 60.0


def _extract_status_code(exc):
    status = getattr(exc, "status", None)
    if status is not None:
        try:
            return int(status)
        except (TypeError, ValueError):
            pass
    response = getattr(exc, "response", None)
    if response is not None:
        code = getattr(response, "status_code", None)
        if code is not None:
            try:
                return int(code)
            except (TypeError, ValueError):
                pass
    return None


def _extract_retry_after(exc):
    headers = getattr(exc, "headers", None)
    if headers is None:
        response = getattr(exc, "response", None)
        headers = getattr(response, "headers", None) if response is not None else None
    if not headers:
        return None
    raw = None
    if hasattr(headers, "get"):
        raw = headers.get("retry-after") or headers.get("Retry-After")
    if raw is None:
        return None
    try:
        return max(float(raw), 0.0)
    except (TypeError, ValueError):
        return None


def _is_retryable_error(exc):
    code = getattr(exc, "code", None)
    if code in {"rate_limited", "conflict_error", "internal_server_error", "service_unavailable", "gateway_timeout"}:
        return True
    status = _extract_status_code(exc)
    if status is not None:
        return status in RETRYABLE_STATUS_CODES
    return isinstance(exc, (TimeoutError, ConnectionError, OSError))


class NotionHelper:
    database_name_dict = {
        "PODCAST_DATABASE_NAME": "Podcast",
        "EPISODE_DATABASE_NAME": "Episode",
        "ALL_DATABASE_NAME": "全部",
        "AUTHOR_DATABASE_NAME": "Author",
    }
    database_id_dict = {}
    image_dict = {}

    def __init__(self):
        token = os.getenv("NOTION_TOKEN")
        if not token:
            raise ValueError("NOTION_TOKEN 未设置，请在环境变量或 GitHub Secrets 中配置 Notion Token")
        self.client = Client(auth=token, log_level=logging.ERROR)
        self.__cache = {}
        self.database_name_dict = dict(self.__class__.database_name_dict)
        self.database_id_dict = {}
        self.image_dict = {}
        self._min_request_interval = float(
            os.getenv("NOTION_MIN_INTERVAL", str(DEFAULT_MIN_REQUEST_INTERVAL))
        )
        self._max_retries = int(
            os.getenv("NOTION_MAX_RETRIES", str(DEFAULT_MAX_RETRIES))
        )
        self._retry_base_delay = float(
            os.getenv("NOTION_RETRY_BASE_DELAY", str(DEFAULT_RETRY_BASE_DELAY))
        )
        self._retry_max_delay = float(
            os.getenv("NOTION_RETRY_MAX_DELAY", str(DEFAULT_RETRY_MAX_DELAY))
        )
        self._last_request_at = 0.0
        self.page_id = self.extract_page_id(os.getenv("NOTION_PAGE"))
        self.search_database(self.page_id)
        for key in self.database_name_dict.keys():
            if os.getenv(key) != None and os.getenv(key) != "":
                self.database_name_dict[key] = os.getenv(key)
        self.episode_database_id = self.database_id_dict.get(
            self.database_name_dict.get("EPISODE_DATABASE_NAME")
        )
        self.podcast_database_id = self.database_id_dict.get(
            self.database_name_dict.get("PODCAST_DATABASE_NAME")
        )
        self.author_database_id = self.database_id_dict.get(
            self.database_name_dict.get("AUTHOR_DATABASE_NAME")
        )
        self.all_database_id = self.database_id_dict.get(
            self.database_name_dict.get("ALL_DATABASE_NAME")
        )

    def _throttle(self):
        if self._min_request_interval <= 0:
            return
        now = time.monotonic()
        elapsed = now - self._last_request_at
        if self._last_request_at > 0 and elapsed < self._min_request_interval:
            time.sleep(self._min_request_interval - elapsed)
        self._last_request_at = time.monotonic()

    def _request_with_retry(self, func, *args, **kwargs):
        attempt = 0
        while True:
            self._throttle()
            try:
                return func(*args, **kwargs)
            except Exception as exc:
                if not _is_retryable_error(exc) or attempt >= self._max_retries:
                    raise
                retry_after = _extract_retry_after(exc)
                backoff = min(self._retry_base_delay * (2 ** attempt), self._retry_max_delay)
                delay = max(retry_after, backoff) if retry_after is not None else backoff
                status = _extract_status_code(exc)
                print(
                    f"Notion API 请求受限/临时失败 (status={status}, attempt={attempt + 1}/{self._max_retries})，"
                    f"{delay:.2f}s 后重试..."
                )
                time.sleep(delay)
                self._last_request_at = time.monotonic()
                attempt += 1

    def extract_page_id(self, notion_url):
        if not notion_url:
            raise ValueError("获取NotionID失败：NOTION_PAGE 未设置，请在环境变量或 GitHub Secrets 中配置 Notion 页面地址")
        # 正则表达式匹配 32 个字符的 Notion page_id
        match = re.search(
            r"([a-f0-9]{32}|[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12})",
            notion_url,
        )
        if match:
            return match.group(0)
        else:
            raise Exception(f"获取NotionID失败，请检查输入的Url是否正确: {notion_url}")

    def search_database(self, block_id):
        children = self._request_with_retry(
            self.client.blocks.children.list, block_id=block_id
        )["results"]
        # 遍历子块
        for child in children:
            # 检查子块的类型
            if child["type"] == "child_database":
                self.database_id_dict[
                    child.get("child_database").get("title")
                ] = child.get("id")
            # 如果子块有子块，递归调用函数
            if "has_children" in child and child["has_children"]:
                self.search_database(child["id"])

    def update_image_block_link(self, block_id, new_image_url):
        # 更新 image block 的链接
        return self._request_with_retry(
            self.client.blocks.update,
            block_id=block_id,
            image={"external": {"url": new_image_url}},
        )

    def get_week_relation_id(self, date):
        year = date.isocalendar().year
        week = date.isocalendar().week
        week = f"{year}年第{week}周"
        start, end = get_first_and_last_day_of_week(date)
        properties = {"日期": get_date(format_date(start), format_date(end))}
        return self.get_relation_id(
            week, self.week_database_id, TARGET_ICON_URL, properties
        )

    def get_month_relation_id(self, date):
        month = date.strftime("%Y年%-m月")
        start, end = get_first_and_last_day_of_month(date)
        properties = {"日期": get_date(format_date(start), format_date(end))}
        return self.get_relation_id(
            month, self.month_database_id, TARGET_ICON_URL, properties
        )

    def get_year_relation_id(self, date):
        year = date.strftime("%Y")
        start, end = get_first_and_last_day_of_year(date)
        properties = {"日期": get_date(format_date(start), format_date(end))}
        return self.get_relation_id(
            year, self.year_database_id, TARGET_ICON_URL, properties
        )

    def get_day_relation_id(self, date):
        new_date = date.replace(hour=0, minute=0, second=0, microsecond=0)
        day = new_date.strftime("%Y年%m月%d日")
        properties = {
            "日期": get_date(format_date(date)),
        }
        properties["年"] = get_relation(
            [
                self.get_year_relation_id(new_date),
            ]
        )
        properties["月"] = get_relation(
            [
                self.get_month_relation_id(new_date),
            ]
        )
        properties["周"] = get_relation(
            [
                self.get_week_relation_id(new_date),
            ]
        )
        return self.get_relation_id(
            day, self.day_database_id, TARGET_ICON_URL, properties
        )

    def get_relation_id(self, name, id, icon, properties=None):
        key = f"{id}{name}"
        if key in self.__cache:
            return self.__cache.get(key)
        filter = {"property": "标题", "title": {"equals": name}}
        response = self._request_with_retry(
            self.client.databases.query, database_id=id, filter=filter
        )
        if len(response.get("results")) == 0:
            parent = {"database_id": id, "type": "database_id"}
            props = dict(properties) if properties else {}
            props["标题"] = get_title(name)
            create_kwargs = {"parent": parent, "properties": props}
            if icon:
                create_kwargs["icon"] = get_icon(icon)
            page_id = self._request_with_retry(
                self.client.pages.create, **create_kwargs
            ).get("id")
        else:
            page_id = response.get("results")[0].get("id")
        self.__cache[key] = page_id
        return page_id

    def update_book_page(self, page_id, properties):
        return self._request_with_retry(
            self.client.pages.update, page_id=page_id, properties=properties
        )

    def update_page(self, page_id, properties):
        return self._request_with_retry(
            self.client.pages.update, page_id=page_id, properties=properties
        )

    def create_page(self, parent, properties, icon=None):
        kwargs = {"parent": parent, "properties": properties}
        if icon:
            kwargs["icon"] = icon
            kwargs["cover"] = icon
        return self._request_with_retry(self.client.pages.create, **kwargs)

    def query(self, **kwargs):
        kwargs = {k: v for k, v in kwargs.items() if v}
        return self._request_with_retry(self.client.databases.query, **kwargs)

    def get_block_children(self, id):
        response = self._request_with_retry(self.client.blocks.children.list, id)
        return response.get("results")

    def append_blocks(self, block_id, children):
        return self._request_with_retry(
            self.client.blocks.children.append, block_id=block_id, children=children
        )

    def append_blocks_after(self, block_id, children, after):
        return self._request_with_retry(
            self.client.blocks.children.append,
            block_id=block_id,
            children=children,
            after=after,
        )

    def delete_block(self, block_id):
        return self._request_with_retry(self.client.blocks.delete, block_id=block_id)

    def query_all(self, database_id, filter=None):
        results = []
        has_more = True
        start_cursor = None
        while has_more:
            kwargs = {
                "database_id": database_id,
                "page_size": 100,
            }
            if filter:
                kwargs["filter"] = filter
            if start_cursor:
                kwargs["start_cursor"] = start_cursor
            response = self._request_with_retry(self.client.databases.query, **kwargs)
            start_cursor = response.get("next_cursor")
            has_more = response.get("has_more")
            results.extend(response.get("results"))
        return results