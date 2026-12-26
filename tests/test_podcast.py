import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))


class DummyNotionError(Exception):
    def __init__(self, status, code="", headers=None):
        super().__init__(f"HTTP {status} {code}")
        self.status = status
        self.code = code
        self.headers = headers or {}


class PodcastConfigTest(unittest.TestCase):
    def test_no_malformed_urls(self):
        """Ensure no double-h URL typos like hhttps:// exist."""
        for py_file in SCRIPTS.glob("*.py"):
            content = py_file.read_text(encoding="utf-8")
            self.assertNotIn("hhttps://", content, f"Found malformed 'hhttps://' in {py_file.name}")

    def test_refresh_token_validation(self):
        """Ensure refresh_token fails informatively when REFRESH_TOKEN is missing."""
        with patch.dict(os.environ, {}, clear=True):
            import podcast
            with self.assertRaises(ValueError) as ctx:
                podcast.refresh_token()
            self.assertIn("REFRESH_TOKEN", str(ctx.exception))

    def test_notion_helper_env_validation(self):
        """Ensure NotionHelper fails informatively when required env vars are missing."""
        from notion_helper import NotionHelper

        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ValueError) as ctx:
                NotionHelper()
            self.assertIn("NOTION_TOKEN", str(ctx.exception))

        with patch.dict(os.environ, {"NOTION_TOKEN": "mock_token"}, clear=True):
            with self.assertRaises(ValueError) as ctx:
                NotionHelper()
            self.assertIn("NOTION_PAGE", str(ctx.exception))

    def test_default_tracked_podcasts_contains_shifenxiyin(self):
        """Ensure tracked_podcasts.json includes 《十分吸引》 with unplayed preservation."""
        import podcast

        entries = podcast.load_tracked_podcasts(ROOT / "tracked_podcasts.json")
        pids = {entry["pid"]: entry for entry in entries}
        self.assertIn("66b4ec5e29b084247093375f", pids)
        entry = pids["66b4ec5e29b084247093375f"]
        self.assertTrue(entry["sync_all_episodes"])
        self.assertTrue(entry["keep_unplayed"])

    def test_normalize_and_parse_pid_list(self):
        import podcast

        self.assertEqual(
            podcast.normalize_pid("https://www.xiaoyuzhoufm.com/podcast/66b4ec5e29b084247093375f?s=test"),
            "66b4ec5e29b084247093375f",
        )
        self.assertEqual(
            podcast.parse_pid_list([
                "66b4ec5e29b084247093375f, https://www.xiaoyuzhoufm.com/podcast/66b4ec5e29b084247093375f",
                "abcdef0123456789abcdef01",
            ]),
            ["66b4ec5e29b084247093375f", "abcdef0123456789abcdef01"],
        )

    def test_load_tracked_podcasts_variants(self):
        import podcast

        with tempfile.TemporaryDirectory() as tmpdir:
            p = Path(tmpdir) / "tracked.json"
            p.write_text(
                json.dumps([
                    "https://www.xiaoyuzhoufm.com/podcast/66b4ec5e29b084247093375f",
                    {"pid": "66b4ec5e29b084247093375f"},
                ]),
                encoding="utf-8",
            )
            entries = podcast.load_tracked_podcasts(p)
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0]["pid"], "66b4ec5e29b084247093375f")
            self.assertEqual(podcast.load_tracked_podcasts(Path(tmpdir) / "missing.json"), [])


class SyncLogicTest(unittest.TestCase):
    def test_merge_episodes_preserves_playback_flags(self):
        import podcast

        history = [
            {"eid": "e1", "pid": "p1", "title": "EP.1", "pubDate": 100, "isFinished": True, "isPicked": True},
        ]
        tracked = [
            {"eid": "e1", "pid": "p1", "title": "EP.1", "pubDate": 100, "isFinished": False, "isPlayed": False},
            {"eid": "e2", "pid": "p1", "title": "EP.2", "pubDate": 200, "isFinished": False, "isPlayed": False},
        ]
        merged = podcast.merge_episodes(history, tracked)
        by_eid = {ep["eid"]: ep for ep in merged}
        self.assertEqual(set(by_eid.keys()), {"e1", "e2"})
        self.assertTrue(by_eid["e1"]["isFinished"])
        self.assertTrue(by_eid["e1"]["isPicked"])
        self.assertFalse(by_eid["e2"]["isFinished"])

    def test_delete_preserves_protected_podcasts(self):
        import podcast

        mock_helper = MagicMock()
        mock_helper.episode_database_id = "ep-db"
        mock_helper.query_all.return_value = [
            {"id": "page-protected", "properties": {"Podcast": {"type": "relation", "relation": [{"id": "pod-shifen"}]}}},
            {"id": "page-other", "properties": {"Podcast": {"type": "relation", "relation": [{"id": "pod-other"}]}}},
        ]
        with patch.object(podcast, "notion_helper", mock_helper):
            podcast.delete(protected_podcast_page_ids=["pod-shifen"])

        mock_helper.delete_block.assert_called_once_with(block_id="page-other")

    def test_insert_episode_skips_unchanged_and_preserves_higher_status(self):
        import podcast

        mock_helper = MagicMock()
        mock_helper.episode_database_id = "ep-db"
        mock_helper.create_page.return_value = {"id": "new-page-id"}

        existing = {
            "e1": {
                "id": "page-e1",
                "标题": "EP.01",
                "Description": "desc1",
                "音频": "https://audio/1.m4a",
                "时间戳": 1700000000,
                "时长": 1200,
                "状态": "听过",
                "喜欢": True,
                "链接": "https://www.xiaoyuzhoufm.com/episode/e1",
                "Podcast": ["pod-page-1"],
            }
        }
        episodes = [
            {
                "eid": "e1",
                "pid": "p1",
                "title": "EP.01",
                "description": "desc1",
                "pubDate": 1700000000,
                "duration": 1200,
                "media": {"source": {"url": "https://audio/1.m4a"}},
                "isFinished": False,
                "isPlayed": False,
                "isPicked": False,
            },
            {
                "eid": "e2",
                "pid": "p1",
                "title": "EP.02",
                "description": "desc2",
                "pubDate": 1700001000,
                "duration": 1800,
                "media": {"source": {"url": "https://audio/2.m4a"}},
                "isFinished": False,
                "isPlayed": False,
                "isPicked": False,
            },
        ]
        d = {"p1": ("pod-page-1", "https://img/cover.jpg")}
        with patch.object(podcast, "notion_helper", mock_helper):
            podcast.insert_episode(episodes, d, existing_episodes=existing, preserve_higher_status=True)

        mock_helper.update_page.assert_not_called()
        mock_helper.create_page.assert_called_once()
        self.assertIn("e2", existing)
        self.assertEqual(existing["e2"]["状态"], "未听")

    def test_main_targeted_pid_skips_history_and_delete(self):
        import podcast

        mock_helper = MagicMock()
        mock_helper.podcast_database_id = "pod-db"
        mock_helper.episode_database_id = "ep-db"
        mock_helper.all_database_id = "all-db"
        mock_helper.author_database_id = "author-db"
        mock_helper.get_relation_id.return_value = "rel-1"
        mock_helper.query.return_value = {"results": []}
        mock_helper.query_all.return_value = []
        mock_helper.create_page.side_effect = [{"id": "pod-shifen"}, {"id": "ep-10"}]

        podcast_detail = {
            "pid": "66b4ec5e29b084247093375f",
            "title": "十分吸引",
            "brief": "系统化洞察多元化适应",
            "description": "十分吸引简介",
            "latestEpisodePubDate": "2026-12-16T00:00:00.000Z",
            "image": {"picUrl": "https://img/shifen.jpg"},
            "podcasters": [{"nickname": "敏-姐", "avatar": {"picture": {"picUrl": "https://img/host.jpg"}}}],
        }
        episode_list = [
            {
                "eid": "ep10",
                "pid": "66b4ec5e29b084247093375f",
                "title": "EP.10 百万美元的小纸片",
                "description": "球星卡",
                "pubDate": 1797379200,
                "duration": 5700,
                "media": {"source": {"url": "https://media/ep10.m4a"}},
                "isFinished": False,
                "isPlayed": False,
                "isPicked": False,
            }
        ]

        with patch.object(podcast, "NotionHelper", return_value=mock_helper), \
             patch.object(podcast, "refresh_token", return_value="tok"), \
             patch.object(podcast, "get_podcast_detail", return_value=podcast_detail) as m_detail, \
             patch.object(podcast, "get_episode", return_value=episode_list) as m_ep, \
             patch.object(podcast, "get_history") as m_hist, \
             patch.object(podcast, "delete") as m_del:
            podcast.main(["--pid", "66b4ec5e29b084247093375f"])

        m_detail.assert_called_once_with("66b4ec5e29b084247093375f")
        m_ep.assert_called_once_with("66b4ec5e29b084247093375f", 0)
        m_hist.assert_not_called()
        m_del.assert_not_called()

    def test_main_default_run_includes_tracked_and_protects_delete(self):
        import podcast

        mock_helper = MagicMock()
        mock_helper.podcast_database_id = "pod-db"
        mock_helper.episode_database_id = "ep-db"
        mock_helper.all_database_id = "all-db"
        mock_helper.author_database_id = "author-db"
        mock_helper.get_relation_id.return_value = "rel-1"
        mock_helper.query_all.return_value = []
        mock_helper.create_page.side_effect = [{"id": "pod-shifen"}, {"id": "ep-10"}]

        podcast_detail = {
            "pid": "66b4ec5e29b084247093375f",
            "title": "十分吸引",
            "brief": "系统化洞察多元化适应",
            "description": "十分吸引简介",
            "latestEpisodePubDate": "2026-12-16T00:00:00.000Z",
            "image": {"picUrl": "https://img/shifen.jpg"},
            "podcasters": [{"nickname": "敏-姐", "avatar": {"picture": {"picUrl": "https://img/host.jpg"}}}],
        }
        episode_list = [
            {
                "eid": "ep10",
                "pid": "66b4ec5e29b084247093375f",
                "title": "EP.10",
                "description": "球星卡",
                "pubDate": 1797379200,
                "duration": 5700,
                "media": {"source": {"url": "https://media/ep10.m4a"}},
                "isFinished": False,
                "isPlayed": False,
                "isPicked": False,
            }
        ]

        with patch.object(podcast, "NotionHelper", return_value=mock_helper), \
             patch.object(podcast, "refresh_token", return_value="tok"), \
             patch.object(podcast, "get_mileage", return_value=[]), \
             patch.object(podcast, "get_podcast", return_value=[]), \
             patch.object(podcast, "get_podcast_detail", return_value=podcast_detail) as m_detail, \
             patch.object(podcast, "get_history", return_value=[]), \
             patch.object(podcast, "get_episode", return_value=episode_list) as m_ep, \
             patch.object(podcast, "delete") as m_del:
            podcast.main(["--tracked-file", str(ROOT / "tracked_podcasts.json")])

        m_detail.assert_called_once_with("66b4ec5e29b084247093375f")
        m_ep.assert_called_once_with("66b4ec5e29b084247093375f", 0)
        m_del.assert_called_once_with(protected_podcast_page_ids=["pod-shifen"])

    def test_fetch_episodes_for_pids_incremental(self):
        import podcast

        podcast_map = {"p1": ("pod-page-1", "cover")}
        existing = {
            "e1": {"时间戳": 1000, "Podcast": ["pod-page-1"]},
            "e2": {"时间戳": 2500, "Podcast": ["pod-page-1"]},
        }
        with patch.object(podcast, "get_episode", return_value=[]) as m_ep:
            podcast.fetch_episodes_for_pids(["p1"], podcast_map, existing_episodes=existing, incremental=True)
        m_ep.assert_called_once_with("p1", 2500)


class NotionRateLimitTest(unittest.TestCase):
    def _make_helper(self):
        from notion_helper import NotionHelper

        with patch.dict(
            os.environ,
            {
                "NOTION_TOKEN": "tok",
                "NOTION_PAGE": "https://www.notion.so/1234567890abcdef1234567890abcdef",
                "NOTION_MIN_INTERVAL": "0",
                "NOTION_MAX_RETRIES": "3",
                "NOTION_RETRY_BASE_DELAY": "0.1",
            },
            clear=True,
        ), patch("notion_helper.Client") as mock_client_cls:
            mock_client = MagicMock()
            mock_client.blocks.children.list.return_value = {"results": []}
            mock_client_cls.return_value = mock_client
            helper = NotionHelper()
        return helper

    def test_retries_on_429_respecting_retry_after(self):
        helper = self._make_helper()
        calls = {"n": 0}

        def flaky():
            calls["n"] += 1
            if calls["n"] == 1:
                raise DummyNotionError(429, "rate_limited", {"Retry-After": "2"})
            return {"ok": True}

        with patch("notion_helper.time.sleep") as mock_sleep:
            result = helper._request_with_retry(flaky)

        self.assertEqual(result, {"ok": True})
        self.assertEqual(calls["n"], 2)
        mock_sleep.assert_called_once_with(2.0)

    def test_does_not_retry_on_non_retryable_400(self):
        helper = self._make_helper()
        calls = {"n": 0}

        def bad_request():
            calls["n"] += 1
            raise DummyNotionError(400, "validation_error")

        with patch("notion_helper.time.sleep") as mock_sleep:
            with self.assertRaises(DummyNotionError):
                helper._request_with_retry(bad_request)

        self.assertEqual(calls["n"], 1)
        mock_sleep.assert_not_called()

    def test_query_all_without_filter_paginates(self):
        helper = self._make_helper()
        helper.client.databases.query.side_effect = [
            {"results": [{"id": "1"}], "has_more": True, "next_cursor": "cur-1"},
            {"results": [{"id": "2"}], "has_more": False, "next_cursor": None},
        ]

        rows = helper.query_all("db-1")
        self.assertEqual([r["id"] for r in rows], ["1", "2"])
        first_kwargs = helper.client.databases.query.call_args_list[0].kwargs
        self.assertEqual(first_kwargs, {"database_id": "db-1", "page_size": 100})
        second_kwargs = helper.client.databases.query.call_args_list[1].kwargs
        self.assertEqual(
            second_kwargs,
            {"database_id": "db-1", "page_size": 100, "start_cursor": "cur-1"},
        )


if __name__ == "__main__":
    unittest.main()
