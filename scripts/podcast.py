import argparse
import json
import os
from pathlib import Path
import re
import pendulum
from retrying import retry
import requests
from notion_helper import NotionHelper
import utils
from dotenv import load_dotenv

load_dotenv()
DOUBAN_API_HOST = os.getenv("DOUBAN_API_HOST", "frodo.douban.com")
DOUBAN_API_KEY = os.getenv("DOUBAN_API_KEY", "0ac44ae016490db2204ce0a042db2916")

from config import (
    movie_properties_type_dict,
    book_properties_type_dict,
    TAG_ICON_URL,
)
from utils import get_icon

DEFAULT_TRACKED_FILE = Path(__file__).resolve().parents[1] / "tracked_podcasts.json"
PID_URL_PATTERN = re.compile(r"xiaoyuzhoufm\.com/podcast/([0-9a-fA-F]+)")
STATUS_PRIORITY = {"未听": 0, "在听": 1, "听过": 2}
notion_helper = None


headers = {
    "host": "api.xiaoyuzhoufm.com",
    "applicationid": "app.podcast.cosmos",
    "x-jike-refresh-token": os.getenv("REFRESH_TOKEN"),
    "x-jike-device-id": "5070e349-ba04-4c7b-a32e-13eb0fed01e7",
}


def normalize_pid(value):
    """Extract a Xiaoyuzhou podcast pid from a raw pid or podcast URL."""
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    match = PID_URL_PATTERN.search(text)
    if match:
        return match.group(1)
    return text


def parse_pid_list(values):
    """Parse repeatable or comma/whitespace-separated pid arguments."""
    pids = []
    seen = set()
    for raw in values or []:
        if not raw:
            continue
        for token in re.split(r"[\s,]+", str(raw).strip()):
            pid = normalize_pid(token)
            if pid and pid not in seen:
                seen.add(pid)
                pids.append(pid)
    return pids


def load_tracked_podcasts(path=DEFAULT_TRACKED_FILE):
    """Load tracked podcast entries from JSON config."""
    if not path:
        return []
    config_path = Path(path)
    if not config_path.exists():
        return []
    raw_data = json.loads(config_path.read_text(encoding="utf-8"))
    if isinstance(raw_data, dict):
        items = raw_data.get("podcasts", [])
    elif isinstance(raw_data, list):
        items = raw_data
    else:
        raise ValueError(f"Unsupported tracked podcasts format in {config_path}")

    entries = []
    seen = set()
    for item in items:
        if isinstance(item, str):
            pid = normalize_pid(item)
            entry = {
                "pid": pid,
                "name": "",
                "sync_all_episodes": True,
                "keep_unplayed": True,
            }
        elif isinstance(item, dict):
            pid = normalize_pid(item.get("pid") or item.get("url"))
            entry = {
                "pid": pid,
                "name": item.get("name", ""),
                "sync_all_episodes": bool(item.get("sync_all_episodes", True)),
                "keep_unplayed": bool(item.get("keep_unplayed", True)),
            }
        else:
            continue
        if pid and pid not in seen:
            seen.add(pid)
            entries.append(entry)
    return entries


def _env_flag(name, default=False):
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "y", "on"}


@retry(stop_max_attempt_number=3, wait_fixed=5000)
def refresh_token():
    refresh_tok = os.getenv("REFRESH_TOKEN")
    if not refresh_tok:
        raise ValueError("REFRESH_TOKEN environment variable is not set. Please configure it in GitHub Secrets or .env.")
    headers["x-jike-refresh-token"] = refresh_tok
    url = "https://api.xiaoyuzhoufm.com/app_auth_tokens.refresh"
    resp = requests.post(url, headers=headers)
    if resp.ok:
        token = resp.json().get("x-jike-access-token")
        if token:
            headers["x-jike-access-token"] = token
            return token
        raise Exception(f"Failed to obtain x-jike-access-token from refresh response: {resp.text}")
    else:
        raise Exception(
            f"Failed to refresh Xiaoyuzhou token (HTTP {resp.status_code}): {resp.text}. "
            "Please check if your REFRESH_TOKEN secret is still valid."
        )


@retry(stop_max_attempt_number=3, wait_fixed=5000)
def get_podcast():
    results = []
    url = "https://api.xiaoyuzhoufm.com/v1/subscription/list"
    data = {
        "limit": 25,
        "sortBy": "subscribedAt",
        "sortOrder": "desc",
    }
    loadMoreKey = ""
    while loadMoreKey is not None:
        if loadMoreKey:
            data["loadMoreKey"] = loadMoreKey
        resp = requests.post(url, json=data, headers=headers)
        if resp.ok:
            loadMoreKey = resp.json().get("loadMoreKey")
            results.extend(resp.json().get("data") or [])
        else:
            refresh_token()
            raise Exception(f"Error {data} {resp.text}")
    return results


@retry(stop_max_attempt_number=3, wait_fixed=5000)
def get_podcast_detail(pid):
    url = f"https://api.xiaoyuzhoufm.com/v1/podcast/get?pid={pid}"
    resp = requests.get(url, headers=headers)
    if resp.ok:
        podcast = resp.json().get("data")
        if podcast:
            return podcast
        raise Exception(f"Empty podcast data returned for pid={pid}: {resp.text}")
    else:
        refresh_token()
        raise Exception(f"Error fetching podcast pid={pid}: {resp.text}")


@retry(stop_max_attempt_number=3, wait_fixed=5000)
def get_mileage():
    results = []
    url = "https://api.xiaoyuzhoufm.com/v1/mileage/list"
    data = {"rank": "TOTAL"}
    loadMoreKey = ""
    while loadMoreKey is not None:
        if loadMoreKey:
            data["loadMoreKey"] = loadMoreKey
        resp = requests.post(url, json=data, headers=headers)
        if resp.ok:
            loadMoreKey = resp.json().get("loadMoreKey")
            for item in resp.json().get("data") or []:
                podcast = item.get("podcast")
                podcast["playedSeconds"] = item.get("playedSeconds", 0)
                results.append(podcast)
        else:
            refresh_token()
            raise Exception(f"Error {data} {resp.text}")
    return results


@retry(stop_max_attempt_number=3, wait_fixed=5000)
def get_episode(pid, timestamp=0):
    results = []
    url = "https://api.xiaoyuzhoufm.com/v1/episode/list"
    data = {
        "limit": 25,
        "pid": pid,
    }
    loadMoreKey = ""
    while loadMoreKey is not None:
        if loadMoreKey:
            data["loadMoreKey"] = loadMoreKey
        resp = requests.post(url, json=data, headers=headers)
        if resp.ok:
            loadMoreKey = resp.json().get("loadMoreKey")
            d = resp.json().get("data") or []
            for item in d:
                pubDate = pendulum.parse(item.get("pubDate")).in_tz("UTC").int_timestamp
                if pubDate <= timestamp:
                    return results
                item["pubDate"] = pubDate
                item.setdefault("pid", pid)
                results.append(item)
        else:
            refresh_token()
            raise Exception(f"Error {data} {resp.text}")
    return results


@retry(stop_max_attempt_number=3, wait_fixed=5000)
def get_history():
    results = []
    url = "https://api.xiaoyuzhoufm.com/v1/episode-played/list-history"
    data = {
        "limit": 25,
    }
    loadMoreKey = ""
    while loadMoreKey is not None:
        if loadMoreKey:
            data["loadMoreKey"] = loadMoreKey
        resp = requests.post(url, json=data, headers=headers)
        if resp.ok:
            loadMoreKey = resp.json().get("loadMoreKey")
            d = resp.json().get("data") or []
            for item in d:
                episode = item.get("episode")
                pubDate = pendulum.parse(episode.get("pubDate")).in_tz("UTC").int_timestamp
                episode["pubDate"] = pubDate
                results.append(episode)
        else:
            refresh_token()
            raise Exception(f"Error {data} {resp.text}")
    return results


def _plain_text_prop(properties, name):
    prop = properties.get(name) or {}
    prop_type = prop.get("type")
    if prop_type in ("title", "rich_text"):
        parts = prop.get(prop_type) or []
        return "".join(part.get("plain_text", "") for part in parts)
    return ""


def _relation_ids_prop(properties, name):
    prop = properties.get(name) or {}
    return sorted(item.get("id") for item in (prop.get("relation") or []) if item.get("id"))


def _status_prop(properties, name):
    prop = properties.get(name) or {}
    status = prop.get("status")
    return status.get("name") if isinstance(status, dict) else None


def _number_prop(properties, name):
    prop = properties.get(name) or {}
    return prop.get("number")


def _checkbox_prop(properties, name):
    prop = properties.get(name) or {}
    return bool(prop.get("checkbox"))


def _url_prop(properties, name):
    prop = properties.get(name) or {}
    return prop.get("url") or ""


def _date_timestamp_prop(properties, name):
    prop = properties.get(name) or {}
    date_val = prop.get("date")
    if not isinstance(date_val, dict) or not date_val.get("start"):
        return None
    try:
        return int(pendulum.parse(date_val["start"], tz="Asia/Shanghai").int_timestamp)
    except Exception:
        return None


def _truncate(value):
    if value is None:
        return ""
    return str(value)[: utils.MAX_LENGTH]


def load_existing_podcasts():
    """Preload all existing podcasts from Notion keyed by Pid."""
    pages = notion_helper.query_all(database_id=notion_helper.podcast_database_id)
    index = {}
    for page in pages:
        props = page.get("properties") or {}
        pid = _plain_text_prop(props, "Pid")
        if not pid:
            continue
        index[pid] = {
            "id": page.get("id"),
            "播客": _plain_text_prop(props, "播客"),
            "Brief": _plain_text_prop(props, "Brief"),
            "Description": _plain_text_prop(props, "Description"),
            "收听时长": _number_prop(props, "收听时长"),
            "最后更新时间": _date_timestamp_prop(props, "最后更新时间"),
            "链接": _url_prop(props, "链接"),
            "作者": _relation_ids_prop(props, "作者"),
            "全部": _relation_ids_prop(props, "全部"),
        }
    return index


def load_existing_episodes(podcast_page_ids=None):
    """Preload existing episodes from Notion keyed by Eid.

    When podcast_page_ids is provided, only loads episodes linked to those podcasts.
    """
    pages = []
    if podcast_page_ids is not None:
        seen_page_ids = set()
        for podcast_page_id in podcast_page_ids:
            filter_cond = {"property": "Podcast", "relation": {"contains": podcast_page_id}}
            for page in notion_helper.query_all(
                database_id=notion_helper.episode_database_id, filter=filter_cond
            ):
                page_id = page.get("id")
                if page_id not in seen_page_ids:
                    seen_page_ids.add(page_id)
                    pages.append(page)
    else:
        pages = notion_helper.query_all(database_id=notion_helper.episode_database_id)

    index = {}
    for page in pages:
        props = page.get("properties") or {}
        eid = _plain_text_prop(props, "Eid")
        if not eid:
            continue
        index[eid] = {
            "id": page.get("id"),
            "标题": _plain_text_prop(props, "标题"),
            "Description": _plain_text_prop(props, "Description"),
            "音频": _plain_text_prop(props, "音频"),
            "时间戳": _number_prop(props, "时间戳"),
            "时长": _number_prop(props, "时长"),
            "状态": _status_prop(props, "状态"),
            "喜欢": _checkbox_prop(props, "喜欢"),
            "链接": _url_prop(props, "链接"),
            "Podcast": _relation_ids_prop(props, "Podcast"),
        }
    return index


def podcast_needs_update(podcast_data, existing):
    """Return True if any synced podcast property differs from Notion."""
    if not existing:
        return True
    if _truncate(podcast_data.get("播客")) != existing.get("播客", ""):
        return True
    if _truncate(podcast_data.get("Brief")) != existing.get("Brief", ""):
        return True
    if _truncate(podcast_data.get("Description")) != existing.get("Description", ""):
        return True
    if "收听时长" in podcast_data and podcast_data.get("收听时长") != existing.get("收听时长"):
        return True
    if podcast_data.get("最后更新时间") is not None and podcast_data.get("最后更新时间") != existing.get("最后更新时间"):
        return True
    if (podcast_data.get("链接") or "") != existing.get("链接", ""):
        return True
    if sorted(podcast_data.get("作者") or []) != existing.get("作者", []):
        return True
    if sorted(podcast_data.get("全部") or []) != existing.get("全部", []):
        return True
    return False


def episode_needs_update(episode_data, existing):
    """Return True if any synced episode property differs from Notion."""
    if not existing:
        return True
    if _truncate(episode_data.get("标题")) != existing.get("标题", ""):
        return True
    if _truncate(episode_data.get("Description")) != existing.get("Description", ""):
        return True
    if _truncate(episode_data.get("音频")) != existing.get("音频", ""):
        return True
    if episode_data.get("时间戳") != existing.get("时间戳"):
        return True
    if episode_data.get("时长") != existing.get("时长"):
        return True
    if episode_data.get("状态") != existing.get("状态"):
        return True
    if bool(episode_data.get("喜欢")) != existing.get("喜欢", False):
        return True
    if (episode_data.get("链接") or "") != existing.get("链接", ""):
        return True
    if sorted(episode_data.get("Podcast") or []) != existing.get("Podcast", []):
        return True
    return False


def check_podcast(pid):
    """检查是否已经插入过"""
    filter = {"property": "Pid", "rich_text": {"equals": pid}}
    response = notion_helper.query(
        database_id=notion_helper.podcast_database_id, filter=filter
    )
    if len(response["results"]) > 0:
        return response["results"][0].get("id")


def check_eposide(eid):
    """检查是否已经插入过"""
    filter = {"property": "Eid", "rich_text": {"equals": eid}}
    response = notion_helper.query(
        database_id=notion_helper.episode_database_id, filter=filter
    )
    if len(response["results"]) > 0:
        return response["results"][0].get("id")


def get_timestamp(id):
    """检查是否已经插入过"""
    filter = {"property": "Podcast", "relation": {"contains": id}}
    sorts = [
        {
            "property": "时间戳",
            "direction": "descending",
        }
    ]
    response = notion_helper.query(
        database_id=notion_helper.episode_database_id,
        filter=filter,
        sorts=sorts,
        page_size=1,
    )
    if len(response["results"]) > 0:
        return response["results"][0].get("properties").get("时间戳").get("number") or 0
    return 0


def delete(protected_podcast_page_ids=None):
    """删除未听的（保留受保护播客的单集）"""
    protected = set(protected_podcast_page_ids or [])
    filter = {"property": "状态", "status": {"equals": "未听"}}
    results = notion_helper.query_all(
        database_id=notion_helper.episode_database_id, filter=filter
    )
    deleted = 0
    skipped = 0
    for index, result in enumerate(results):
        props = result.get("properties") or {}
        podcast_ids = _relation_ids_prop(props, "Podcast")
        if protected and any(pid in protected for pid in podcast_ids):
            skipped += 1
            continue
        print(f"正在删除第{index+1}个，共{len(results)}个")
        notion_helper.delete_block(block_id=result.get("id"))
        deleted += 1
    if skipped:
        print(f"清理完成：删除 {deleted} 个未听单集，保留受保护播客单集 {skipped} 个")


def merge_podcast(list1, list2):
    results = []
    results.extend(list1)
    d = {x.get("pid"): x for x in list1}
    for item in list2:
        if item.get("pid") not in d:
            results.append(item)
            d[item.get("pid")] = item
    return results


def merge_episodes(primary_episodes, secondary_episodes):
    """Merge episode lists by eid, preserving stronger played/finished/picked flags."""
    merged = {}
    order = []
    for ep in list(primary_episodes or []) + list(secondary_episodes or []):
        eid = ep.get("eid")
        if not eid:
            continue
        if eid not in merged:
            merged[eid] = dict(ep)
            order.append(eid)
        else:
            existing = merged[eid]
            # Keep richer metadata and stronger playback/like flags
            for flag in ("isFinished", "isPlayed", "isPicked"):
                if ep.get(flag):
                    existing[flag] = True
            for key, val in ep.items():
                if key not in ("isFinished", "isPlayed", "isPicked") and not existing.get(key) and val:
                    existing[key] = val
    return [merged[eid] for eid in order]


def _extract_cover(podcast_result):
    image = podcast_result.get("image") or {}
    return image.get("picUrl")


def _extract_podcaster_avatar(podcaster):
    avatar = podcaster.get("avatar") or {}
    picture = avatar.get("picture") or {}
    return picture.get("picUrl")


def _extract_audio_url(episode_result):
    media = episode_result.get("media") or {}
    source = media.get("source") or {}
    return source.get("url")


def insert_podcast(target_pids=None, tracked_pids=None, existing_podcasts=None):
    if target_pids:
        results = [get_podcast_detail(pid) for pid in target_pids]
    else:
        list1 = get_mileage()
        list2 = get_podcast()
        results = merge_podcast(list1, list2)
        known_pids = {item.get("pid") for item in results}
        for pid in tracked_pids or []:
            if pid not in known_pids:
                results.append(get_podcast_detail(pid))
                known_pids.add(pid)

    if existing_podcasts is None:
        existing_podcasts = load_existing_podcasts() if not target_pids else {}

    dict_map = {}
    skipped = 0
    for index, result in enumerate(results):
        podcast = {}
        podcast["播客"] = result.get("title")
        podcast["Brief"] = result.get("brief")
        pid = result.get("pid")
        podcast["Pid"] = pid
        if "playedSeconds" in result:
            podcast["收听时长"] = result.get("playedSeconds", 0)
        elif not target_pids:
            podcast["收听时长"] = 0
        podcast["Description"] = result.get("description")
        podcast["链接"] = f"https://www.xiaoyuzhoufm.com/podcast/{pid}"
        if result.get("latestEpisodePubDate"):
            podcast["最后更新时间"] = (
                pendulum.parse(result.get("latestEpisodePubDate"))
                .in_tz("UTC")
                .int_timestamp
            )
        cover = _extract_cover(result)
        podcast["全部"] = [
            notion_helper.get_relation_id(
                "全部", notion_helper.all_database_id, TAG_ICON_URL
            )
        ]
        podcast["作者"] = [
            notion_helper.get_relation_id(
                x.get("nickname"),
                notion_helper.author_database_id,
                _extract_podcaster_avatar(x),
            )
            for x in (result.get("podcasters") or [])
            if x.get("nickname")
        ]

        existing = existing_podcasts.get(pid)
        page_id = existing["id"] if existing else (check_podcast(pid) if target_pids else None)
        if page_id and existing and not podcast_needs_update(podcast, existing):
            skipped += 1
            dict_map[pid] = (page_id, cover)
            continue

        properties = utils.get_properties(podcast, movie_properties_type_dict)
        parent = {
            "database_id": notion_helper.podcast_database_id,
            "type": "database_id",
        }
        print(
            f"正在同步 = {result.get('title')}，共{len(results)}个播客，当前是第{index+1}个"
        )
        if page_id:
            notion_helper.update_page(page_id=page_id, properties=properties)
        else:
            page_id = notion_helper.create_page(
                parent=parent,
                properties=properties,
                icon=get_icon(cover) if cover else None,
            ).get("id")
        dict_map[pid] = (page_id, cover)
    if skipped:
        print(f"跳过无变更播客 {skipped} 个")
    return dict_map


def insert_episode(episodes, d, existing_episodes=None, preserve_higher_status=False):
    episodes.sort(key=lambda x: x["pubDate"])
    if existing_episodes is None:
        existing_episodes = load_existing_episodes()

    created = 0
    updated = 0
    skipped = 0
    for index, result in enumerate(episodes):
        pid = result.get("pid")
        if pid not in d:
            continue
        episode = {}
        episode["标题"] = result.get("title")
        episode["Description"] = result.get("description")
        episode["时间戳"] = result.get("pubDate")
        episode["发布时间"] = result.get("pubDate")
        episode["音频"] = _extract_audio_url(result)
        eid = result.get("eid")
        episode["Eid"] = eid

        episode["时长"] = result.get("duration")
        episode["喜欢"] = bool(result.get("isPicked", False))
        episode["Podcast"] = [d.get(pid)[0]]
        episode["链接"] = f"https://www.xiaoyuzhoufm.com/episode/{eid}"
        status = "未听"
        if result.get("isFinished"):
            status = "听过"
        elif result.get("isPlayed"):
            status = "在听"

        existing = existing_episodes.get(eid)
        if preserve_higher_status and existing:
            existing_status = existing.get("状态")
            if STATUS_PRIORITY.get(existing_status, -1) > STATUS_PRIORITY.get(status, -1):
                status = existing_status
            if existing.get("喜欢") and not episode["喜欢"]:
                episode["喜欢"] = True

        episode["状态"] = status

        if existing and not episode_needs_update(episode, existing):
            skipped += 1
            continue

        properties = utils.get_properties(episode, book_properties_type_dict)
        print(
            f"正在同步 = {result.get('title')}，共{len(episodes)}个Episode，当前是第{index+1}个"
        )
        parent = {
            "database_id": notion_helper.episode_database_id,
            "type": "database_id",
        }
        page_id = existing["id"] if existing else None
        if page_id:
            notion_helper.update_page(page_id=page_id, properties=properties)
            updated += 1
        else:
            cover = d.get(pid)[1]
            page_id = notion_helper.create_page(
                parent=parent,
                properties=properties,
                icon=get_icon(cover) if cover else None,
            ).get("id")
            created += 1
        existing_episodes[eid] = {
            "id": page_id,
            "标题": _truncate(episode.get("标题")),
            "Description": _truncate(episode.get("Description")),
            "音频": _truncate(episode.get("音频")),
            "时间戳": episode.get("时间戳"),
            "时长": episode.get("时长"),
            "状态": episode.get("状态"),
            "喜欢": bool(episode.get("喜欢")),
            "链接": episode.get("链接") or "",
            "Podcast": sorted(episode.get("Podcast") or []),
        }
    print(f"单集同步完成：新增 {created} 个，更新 {updated} 个，跳过无变更 {skipped} 个")


def fetch_episodes_for_pids(pids, podcast_map, existing_episodes=None, incremental=False):
    """Fetch episodes for specified podcast pids (full list by default; incremental if requested)."""
    latest_by_podcast_page = {}
    if incremental and existing_episodes:
        for snap in existing_episodes.values():
            ts = snap.get("时间戳") or 0
            for podcast_page_id in snap.get("Podcast") or []:
                if ts > latest_by_podcast_page.get(podcast_page_id, 0):
                    latest_by_podcast_page[podcast_page_id] = ts

    all_episodes = []
    for pid in pids:
        if pid not in podcast_map:
            continue
        podcast_page_id = podcast_map[pid][0]
        if not incremental:
            since_ts = 0
        elif existing_episodes is not None:
            since_ts = latest_by_podcast_page.get(podcast_page_id, 0)
        else:
            since_ts = get_timestamp(podcast_page_id)
        fetched = get_episode(pid, since_ts)
        print(f"播客 {pid} 拉取到 {len(fetched)} 个单集 (since_ts={since_ts})")
        all_episodes.extend(fetched)
    return all_episodes


def build_arg_parser():
    parser = argparse.ArgumentParser(description="Sync Xiaoyuzhou podcasts and episodes to Notion.")
    parser.add_argument(
        "--pid",
        action="append",
        default=[],
        help="Target Xiaoyuzhou podcast pid or URL (repeatable or comma-separated). Runs targeted sync only for these podcasts.",
    )
    parser.add_argument(
        "--tracked-file",
        default=str(DEFAULT_TRACKED_FILE),
        help="Path to tracked podcasts JSON file (default: tracked_podcasts.json).",
    )
    parser.add_argument(
        "--incremental",
        action="store_true",
        help="Stop fetching tracked/targeted podcast episodes once reaching the latest timestamp already in Notion.",
    )
    parser.add_argument(
        "--skip-delete",
        action="store_true",
        help="Skip deleting unplayed episodes in Notion.",
    )
    return parser


def main(argv=None):
    global notion_helper
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    target_pids = parse_pid_list(args.pid)
    if not target_pids:
        target_pids = parse_pid_list([os.getenv("SYNC_PIDS", "")])
    incremental = args.incremental or _env_flag("INCREMENTAL_SYNC", False)
    skip_delete = args.skip_delete or _env_flag("SKIP_DELETE", False)

    notion_helper = NotionHelper()
    refresh_token()

    if target_pids:
        print(f"定向同步模式：target_pids={target_pids}, incremental={incremental}")
        d = insert_podcast(target_pids=target_pids)
        target_page_ids = [d[pid][0] for pid in target_pids if pid in d]
        existing_episodes = load_existing_episodes(podcast_page_ids=target_page_ids)
        episodes = fetch_episodes_for_pids(
            target_pids, d, existing_episodes=existing_episodes, incremental=incremental
        )
        insert_episode(
            episodes,
            d,
            existing_episodes=existing_episodes,
            preserve_higher_status=True,
        )
        return

    tracked_entries = load_tracked_podcasts(args.tracked_file)
    tracked_pids = [entry["pid"] for entry in tracked_entries]
    sync_all_pids = [entry["pid"] for entry in tracked_entries if entry.get("sync_all_episodes", True)]
    keep_unplayed_pids = [entry["pid"] for entry in tracked_entries if entry.get("keep_unplayed", True)]

    d = insert_podcast(tracked_pids=tracked_pids)
    existing_episodes = load_existing_episodes()

    history_episodes = get_history()
    tracked_episodes = fetch_episodes_for_pids(
        sync_all_pids, d, existing_episodes=existing_episodes, incremental=incremental
    )
    episodes = merge_episodes(history_episodes, tracked_episodes)
    insert_episode(
        episodes,
        d,
        existing_episodes=existing_episodes,
        preserve_higher_status=bool(tracked_episodes),
    )

    if not skip_delete:
        protected_page_ids = [d[pid][0] for pid in keep_unplayed_pids if pid in d]
        delete(protected_podcast_page_ids=protected_page_ids)


if __name__ == "__main__":
    main()
