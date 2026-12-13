import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
APP_ROOT = ROOT / "app"
for path in (ROOT, APP_ROOT):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import webhook_manager
from event_bus import EventBus
from plugin_base import PluginRegistry

PLUGIN_DIR = ROOT / "examples" / "rss_reminder"
PLUGIN_PATH = PLUGIN_DIR / "plugin.py"


def _load_plugin_module():
    spec = importlib.util.spec_from_file_location("rss_reminder_plugin_test", str(PLUGIN_PATH))
    module = importlib.util.module_from_spec(spec)
    sys.modules["rss_reminder_plugin_test"] = module
    spec.loader.exec_module(module)
    return module


rss_mod = _load_plugin_module()

SAMPLE_RSS_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Demo Feed</title>
    <item>
      <title>First Post</title>
      <link>https://example.com/posts/1</link>
      <guid>post-1</guid>
      <pubDate>Mon, 01 Dec 2026 08:00:00 GMT</pubDate>
      <description><![CDATA[<p>Hello <b>RSS</b> world!</p>]]></description>
    </item>
  </channel>
</rss>
"""

SAMPLE_RSS_XML_WITH_NEW = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Demo Feed</title>
    <item>
      <title>Second Post</title>
      <link>https://example.com/posts/2</link>
      <guid>post-2</guid>
      <pubDate>Tue, 02 Dec 2026 09:00:00 GMT</pubDate>
      <description>Brand new article content</description>
    </item>
    <item>
      <title>First Post</title>
      <link>https://example.com/posts/1</link>
      <guid>post-1</guid>
      <pubDate>Mon, 01 Dec 2026 08:00:00 GMT</pubDate>
      <description>Hello RSS world!</description>
    </item>
  </channel>
</rss>
"""

SAMPLE_ATOM_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Atom Blog</title>
  <entry>
    <title>Atom Entry</title>
    <id>tag:example.com,2026:1</id>
    <link rel="alternate" href="https://example.com/atom/1" />
    <updated>2026-12-01T10:00:00Z</updated>
    <summary>Atom summary text</summary>
  </entry>
</feed>
"""


class RssReminderPluginTests(unittest.TestCase):
    def _create_plugin(self, tmp_dir: str, extra_cfg: dict | None = None):
        sent: list[tuple[str, str]] = []
        plugin = rss_mod.RssReminderPlugin()
        plugin._send_func = lambda to_user, text, source="plugin": (sent.append((to_user, text)) or {"ok": True})
        cfg = {
            "db_path": str(Path(tmp_dir) / "rss_test.db"),
            "initial_fetch_silent": True,
            "max_fail_count": 3,
            "rsshub_base": "https://rsshub.example.com",
        }
        if extra_cfg:
            cfg.update(extra_cfg)
        with patch.dict("os.environ", {}, clear=False):
            plugin.configure(cfg)
        return plugin, sent

    def test_manifest_discovery_registers_rss_plugin(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = PluginRegistry(EventBus())
            with patch.dict("os.environ", {"RSS_REMINDER_DB_PATH": str(Path(tmp) / "disc.db")}):
                webhook_manager.discover_and_register_plugins(registry)
            plugin = registry.route_command("/rss", "wx-user-1")
            self.assertIsNotNone(plugin)
            self.assertEqual(plugin.name, "rss-reminder")

    def test_url_resolver_rules(self):
        base = "https://rsshub.example.com"
        r_native = rss_mod.resolve_subscription_url("https://example.com/blog/atom.xml", rsshub_base=base)
        self.assertTrue(r_native.supported)
        self.assertEqual(r_native.platform, "native_rss")

        r_zhihu = rss_mod.resolve_subscription_url("https://zhuanlan.zhihu.com/python-dev", rsshub_base=base)
        self.assertTrue(r_zhihu.supported)
        self.assertEqual(r_zhihu.feed_url, f"{base}/zhihu/zhuanlan/python-dev")

        r_zhihu_post = rss_mod.resolve_subscription_url("https://zhuanlan.zhihu.com/p/12345", rsshub_base=base)
        self.assertFalse(r_zhihu_post.supported)

        r_bili = rss_mod.resolve_subscription_url("https://space.bilibili.com/946974/video", rsshub_base=base)
        self.assertTrue(r_bili.supported)
        self.assertEqual(r_bili.feed_url, f"{base}/bilibili/user/video/946974")

        r_juejin = rss_mod.resolve_subscription_url("https://juejin.cn/user/2875978147692910/posts", rsshub_base=base)
        self.assertTrue(r_juejin.supported)
        self.assertEqual(r_juejin.feed_url, f"{base}/juejin/posts/2875978147692910")

        r_cnki = rss_mod.resolve_subscription_url("https://navi.cnki.net/knavi/journals/JSJX/detail", rsshub_base=base)
        self.assertTrue(r_cnki.supported)
        self.assertEqual(r_cnki.feed_url, f"{base}/cnki/journals/JSJX")

        r_cnki_art = rss_mod.resolve_subscription_url("https://kns.cnki.net/kcms2/article/abstract?v=abc", rsshub_base=base)
        self.assertFalse(r_cnki_art.supported)
        self.assertIn("知网期刊主页", r_cnki_art.hint)

        r_no_hub = rss_mod.resolve_subscription_url("https://zhuanlan.zhihu.com/python-dev", rsshub_base="")
        self.assertFalse(r_no_hub.supported)
        self.assertIn("RSSHUB_BASE", r_no_hub.hint)

        r_force = rss_mod.resolve_subscription_url("https://example.com/custom-endpoint", force_rss=True)
        self.assertTrue(r_force.supported)
        self.assertEqual(r_force.feed_url, "https://example.com/custom-endpoint")

    def test_parse_rss_atom_and_html_discovery(self):
        rss_entries = rss_mod.parse_feed_xml(SAMPLE_RSS_XML)
        self.assertEqual(len(rss_entries), 1)
        self.assertEqual(rss_entries[0].title, "First Post")
        self.assertEqual(rss_entries[0].content, "Hello RSS world!")

        atom_entries = rss_mod.parse_feed_xml(SAMPLE_ATOM_XML)
        self.assertEqual(len(atom_entries), 1)
        self.assertEqual(atom_entries[0].link, "https://example.com/atom/1")

        html = b'<!doctype html><html><head><link rel="alternate" type="application/rss+xml" href="/feed.xml"></head></html>'
        self.assertEqual(rss_mod.discover_feed_url_from_html("https://site.test/blog", html), "https://site.test/feed.xml")

    def test_silent_baseline_then_push_new_article_and_dedup(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin, sent = self._create_plugin(tmp)
            ok, sid, _ = plugin.store.add_source(
                "user-a", "Demo", "https://example.com/rss.xml", "https://example.com/rss.xml", "native"
            )
            self.assertTrue(ok)
            source = plugin.store.get_source("user-a", sid)

            # 1. First fetch -> silent baseline (no push)
            with patch.object(rss_mod, "fetch_feed_entries", return_value=rss_mod.parse_feed_xml(SAMPLE_RSS_XML)):
                res1 = plugin.fetch_and_notify_source(source)
            self.assertEqual(res1["inserted"], 1)
            self.assertEqual(res1["pushed"], 0)
            self.assertTrue(res1["silent_baseline"])
            self.assertEqual(len(sent), 0)

            # 2. Second fetch with a new article -> pushes only the new one
            source = plugin.store.get_source("user-a", sid)
            with patch.object(rss_mod, "fetch_feed_entries", return_value=rss_mod.parse_feed_xml(SAMPLE_RSS_XML_WITH_NEW)):
                res2 = plugin.fetch_and_notify_source(source)
            self.assertEqual(res2["inserted"], 1)
            self.assertEqual(res2["pushed"], 1)
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0][0], "user-a")
            self.assertIn("Second Post", sent[0][1])

            # 3. Third fetch with same feed -> deduplicated, zero new pushes
            source = plugin.store.get_source("user-a", sid)
            with patch.object(rss_mod, "fetch_feed_entries", return_value=rss_mod.parse_feed_xml(SAMPLE_RSS_XML_WITH_NEW)):
                res3 = plugin.fetch_and_notify_source(source)
            self.assertEqual(res3["inserted"], 0)
            self.assertEqual(res3["pushed"], 0)

    def test_auto_pause_after_three_failures_and_user_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin, sent = self._create_plugin(tmp)
            _, sid, _ = plugin.store.add_source(
                "user-a", "Broken", "https://bad.test/rss.xml", "https://bad.test/rss.xml", "native"
            )

            with patch.object(rss_mod, "fetch_feed_entries", side_effect=rss_mod.FeedParseError("bad xml")):
                for expected_pause in (False, False, True):
                    src = plugin.store.get_source("user-a", sid)
                    res = plugin.fetch_and_notify_source(src)
                    self.assertEqual(res["status"], "failed")
                    self.assertEqual(res["auto_paused"], expected_pause)

            paused_src = plugin.store.get_source("user-a", sid)
            self.assertEqual(paused_src["enabled"], 0)
            self.assertEqual(paused_src["last_fetch_status"], "paused")
            self.assertEqual(paused_src["fail_count"], 3)

            # User B cannot see, toggle, or delete User A's source
            self.assertEqual(plugin.store.list_sources("user-b"), [])
            self.assertIsNone(plugin.store.delete_source("user-b", sid))
            self.assertIsNone(plugin.store.toggle_source("user-b", sid))

            # User A re-enables -> fail_count resets to 0
            plugin.handle({"from_user": "user-a", "command": "/rss", "args": f"toggle {sid}"})
            re_enabled = plugin.store.get_source("user-a", sid)
            self.assertEqual(re_enabled["enabled"], 1)
            self.assertEqual(re_enabled["fail_count"], 0)
            self.assertTrue(any("已启用" in msg for _, msg in sent))


if __name__ == "__main__":
    unittest.main()
