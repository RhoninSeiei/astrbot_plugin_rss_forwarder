import unittest
import sys
import types


astrbot_module = types.ModuleType("astrbot")
astrbot_api_module = types.ModuleType("astrbot.api")
astrbot_api_module.logger = types.SimpleNamespace(
    info=lambda *a, **k: None,
    warning=lambda *a, **k: None,
    error=lambda *a, **k: None,
)
sys.modules.setdefault("astrbot", astrbot_module)
sys.modules["astrbot.api"] = astrbot_api_module

from parser import FeedParser


class FeedParserTests(unittest.TestCase):
    def test_rdf_uses_namespaced_items_dates_and_about(self):
        xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
                 xmlns="http://purl.org/rss/1.0/" xmlns:dc="http://purl.org/dc/elements/1.1/">
            <channel rdf:about="https://example.com/feed"><title>PC Watch</title></channel>
            <item rdf:about="https://example.com/a">
                <title>New PC</title><link>https://example.com/a</link>
                <description><![CDATA[<img src="https://example.com/a.jpg">]]></description>
                <dc:date>2026-12-06T09:00:00+09:00</dc:date>
            </item>
        </rdf:RDF>"""
        [row] = FeedParser().parse([{"feed_id": "rdf", "body": xml, "feed_format": "auto"}])
        self.assertEqual(row["guid"], "https://example.com/a")
        self.assertEqual(row["image_url"], "https://example.com/a.jpg")
        self.assertEqual(row["feed_title"], "PC Watch")
        self.assertEqual(row["published_at"], "2026-12-06T00:00:00+00:00")

    def test_json_feed_falls_back_to_content_for_title_and_keeps_media(self):
        body = b"""{"version":"https://jsonfeed.org/version/1.1","title":"Updates","items":[
            {"id":"1","url":"https://example.com/1","content_text":"New release",
            "date_published":"2026-12-06T00:00:00Z","image":"https://example.com/cover.jpg",
            "attachments":[{"url":"https://example.com/clip.mp4","mime_type":"video/mp4"}]}]}"""
        [row] = FeedParser().parse([{"feed_id": "json", "body": body}])
        self.assertEqual((row["guid"], row["title"]), ("1", "New release"))
        self.assertEqual(row["image_url"], "https://example.com/cover.jpg")
        self.assertEqual(row["video_urls"], ["https://example.com/clip.mp4"])

    def test_override_mismatch_marks_only_failed_source(self):
        failed = set()
        rss = "<rss version='0.92'><channel><title>RSS</title></channel></rss>"
        rows = FeedParser().parse(
            [{"feed_id": "wrong", "body": rss, "feed_format": "atom"},
             {"feed_id": "valid", "body": rss, "feed_format": "rss"}],
            failed_feed_ids=failed,
        )
        self.assertEqual(rows, [])
        self.assertEqual(failed, {"wrong"})

    def test_legacy_rss_uses_declared_encoding_and_never_expands_dtd_entities(self):
        rss = '<?xml version="1.0" encoding="UTF-16"?><rss version="0.91"><channel><item><title>日本語</title></item></channel></rss>'
        parsed = FeedParser().parse([{"feed_id": "utf16", "body": rss.encode("utf-16")}])
        self.assertEqual(parsed[0]["title"], "日本語")
        legacy_dtd = ('<!DOCTYPE rss SYSTEM "https://example.invalid/rss.dtd">'
                      '<rss version="0.91"><channel><item><title>Legacy</title></item></channel></rss>')
        self.assertEqual(len(FeedParser().parse([{"feed_id": "legacy", "body": legacy_dtd}])), 1)
        entity = '<!DOCTYPE rss [<!ENTITY x "not a title">]><rss><channel><item><title>&x;</title></item></channel></rss>'
        failed = set()
        self.assertEqual(FeedParser().parse([{"feed_id": "entity", "body": entity.encode("utf-16")}],
                                            failed_feed_ids=failed), [])
        self.assertEqual(failed, {"entity"})

    def test_parse_rss_prefers_enclosure_image_url(self):
        xml = """
        <rss version="2.0">
          <channel>
            <title>TechPowerUp</title>
            <item>
              <title>News A</title>
              <link>https://example.com/a</link>
              <guid>a-1</guid>
              <pubDate>Mon, 16 Mar 2026 13:34:50 +0000</pubDate>
              <description><![CDATA[<img src="https://example.com/thumb.jpg"/>]]></description>
              <enclosure url="https://example.com/full.jpg" type="image/jpeg" />
            </item>
          </channel>
        </rss>
        """

        entries = FeedParser().parse([{"feed_id": "f1", "body": xml}])

        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["image_url"], "https://example.com/full.jpg")

    def test_parse_rss_fallback_to_description_img(self):
        xml = """
        <rss version="2.0">
          <channel>
            <title>TechPowerUp</title>
            <item>
              <title>News B</title>
              <link>https://example.com/b</link>
              <guid>b-1</guid>
              <pubDate>Mon, 16 Mar 2026 13:34:50 +0000</pubDate>
              <description><![CDATA[<div><img src="https://example.com/from-desc.jpg"/></div>]]></description>
            </item>
          </channel>
        </rss>
        """

        entries = FeedParser().parse([{"feed_id": "f1", "body": xml}])

        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["image_url"], "https://example.com/from-desc.jpg")

    def test_parse_rss_respects_raw_max_items_and_media_flags(self):
        xml = """
        <rss version="2.0">
          <channel>
            <title>TechPowerUp</title>
            <item><title>News A</title><link>https://example.com/a</link><guid>a-1</guid></item>
            <item><title>News B</title><link>https://example.com/b</link><guid>b-1</guid></item>
            <item><title>News C</title><link>https://example.com/c</link><guid>c-1</guid></item>
          </channel>
        </rss>
        """

        entries = FeedParser().parse(
            [
                {
                    "feed_id": "f1",
                    "body": xml,
                    "max_new_items": 2,
                    "send_images": False,
                    "send_videos": False,
                    "proxy_url": "http://127.0.0.1:7890",
                }
            ]
        )

        self.assertEqual([item["title"] for item in entries], ["News A", "News B"])
        self.assertIs(entries[0]["send_images"], False)
        self.assertIs(entries[0]["send_videos"], False)
        self.assertEqual(entries[0]["proxy_url"], "http://127.0.0.1:7890")

    def test_parse_atom_enclosure_image_url(self):
        xml = """
        <feed xmlns="http://www.w3.org/2005/Atom">
          <title>Atom Feed</title>
          <entry>
            <title>News C</title>
            <id>c-1</id>
            <updated>2026-03-16T13:34:50+00:00</updated>
            <link rel="alternate" href="https://example.com/c" />
            <link rel="enclosure" type="image/jpeg" href="https://example.com/c.jpg" />
            <summary><![CDATA[<img src="https://example.com/c-desc.jpg"/>]]></summary>
          </entry>
        </feed>
        """

        entries = FeedParser().parse([{"feed_id": "f1", "body": xml}])

        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["image_url"], "https://example.com/c.jpg")

    def test_parse_twitter_raw_items_to_unified_entries(self):
        entries = FeedParser().parse(
            [
                {
                    "feed_id": "tw-1",
                    "source_type": "twitter",
                    "items": [
                        {
                            "tweet_id": "123",
                            "username": "alice",
                            "screen_name": "Alice",
                            "text": "hello world",
                            "images": ["https://nitter.net/pic/a.jpg"],
                            "videos": ["https://nitter.net/video/a.mp4"],
                            "image_paths": ["/tmp/a.jpg"],
                            "video_paths": ["/tmp/a.mp4"],
                            "send_link": False,
                        }
                    ],
                }
            ]
        )

        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["guid"], "twitter:alice:123")
        self.assertEqual(entries[0]["link"], "https://x.com/alice/status/123")
        self.assertEqual(entries[0]["image_url"], "https://nitter.net/pic/a.jpg")
        self.assertEqual(entries[0]["image_urls"], ["https://nitter.net/pic/a.jpg"])
        self.assertEqual(entries[0]["video_urls"], ["https://nitter.net/video/a.mp4"])
        self.assertEqual(entries[0]["image_paths"], ["/tmp/a.jpg"])
        self.assertEqual(entries[0]["video_paths"], ["/tmp/a.mp4"])
        self.assertIs(entries[0]["send_link"], False)


if __name__ == "__main__":
    unittest.main()
