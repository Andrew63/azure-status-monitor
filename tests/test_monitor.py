import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import monitor as m  # noqa: E402

T0 = datetime(2026, 12, 14, 2, 0, tzinfo=timezone.utc)  # 台北 10:00


def rss(*items: str) -> bytes:
    return ("<?xml version='1.0'?><rss version='2.0'><channel><title>Azure Status</title>"
            + "".join(items) + "</channel></rss>").encode()


def item(guid="g1", title="Active - Network issue in East US", desc="<p>Impact <b>A</b></p>",
         pub="Mon, 14 Dec 2026 01:50:00 Z"):
    return (f"<item><guid>{guid}</guid><title>{title}</title><link>https://x/{guid}</link>"
            f"<pubDate>{pub}</pubDate><description><![CDATA[{desc}]]></description></item>")


class Harness:
    """模擬一連串執行。"""
    def __init__(self, **cfg):
        self.cfg = m.Config(**cfg)
        self.state = m.empty_state()
        self.sent = []
        self.fail_send = False

    def send(self, subject, body, email_only=False):
        if self.fail_send:
            return False
        self.sent.append((subject, email_only))
        return True

    def run(self, feed, minutes=0, fetch_error=None):
        def fetch():
            if fetch_error:
                raise fetch_error
            return feed
        self.sent.clear()
        self.state, ok = m.run_once(self.cfg, self.state, fetch, self.send, T0 + timedelta(minutes=minutes))
        return ok

    def kinds(self):
        return [s for s, _ in self.sent if "心跳" not in s]


class ParseTests(unittest.TestCase):
    def test_empty_channel(self):
        self.assertEqual(m.parse_feed(rss()), [])

    def test_fields_and_html_stripped(self):
        (it,) = m.parse_feed(rss(item()))
        self.assertEqual(it.key, "g1")
        self.assertEqual(it.description, "Impact A")
        self.assertIsNotNone(it.published)
        self.assertFalse(it.resolved)

    def test_resolved_detection(self):
        self.assertTrue(m.parse_feed(rss(item(title="Resolved - Network issue")))[0].resolved)
        self.assertFalse(m.parse_feed(rss(item(title="Active - Network issue")))[0].resolved)

    def test_non_rss_raises(self):
        with self.assertRaises(ValueError):
            m.parse_feed(b"<html><body>blocked</body></html>")
        with self.assertRaises(Exception):
            m.parse_feed(b"not xml at all")


class FlowTests(unittest.TestCase):
    def test_new_event_notifies_once(self):
        h = Harness()
        h.run(rss(item()))
        self.assertEqual(len(h.kinds()), 1)
        self.assertIn("新事件", h.kinds()[0])
        h.run(rss(item()), minutes=10)
        self.assertEqual(h.kinds(), [])

    def test_update_notifies(self):
        h = Harness()
        h.run(rss(item()))
        h.run(rss(item(desc="Impact grew")), minutes=10)
        self.assertEqual(len(h.kinds()), 1)
        self.assertIn("更新", h.kinds()[0])

    def test_resolved_by_title_once(self):
        h = Harness()
        h.run(rss(item()))
        h.run(rss(item(title="Resolved - Network issue in East US")), minutes=10)
        self.assertIn("已解除", h.kinds()[0])
        h.run(rss(item(title="Resolved - Network issue in East US")), minutes=20)
        self.assertEqual(h.kinds(), [])

    def test_disappearing_item_means_resolved_after_n_runs(self):
        h = Harness(missing_runs=2)
        h.run(rss(item()))
        h.run(rss(), minutes=10)
        self.assertEqual(h.kinds(), [])          # 第一次消失先不判定
        h.run(rss(), minutes=20)
        self.assertIn("推定已解除", h.kinds()[0])
        h.run(rss(), minutes=30)
        self.assertEqual(h.kinds(), [])          # 只通知一次

    def test_reappearing_resets_missing_counter(self):
        h = Harness(missing_runs=2)
        h.run(rss(item()))
        h.run(rss(), minutes=10)
        h.run(rss(item()), minutes=20)
        h.run(rss(), minutes=30)
        self.assertEqual(h.kinds(), [])

    def test_old_resolved_item_is_recorded_silently(self):
        h = Harness()
        h.run(rss(item(title="Resolved - old", pub="Mon, 01 Dec 2026 00:00:00 Z")))
        self.assertEqual(h.kinds(), [])

    def test_recent_resolved_item_notifies(self):
        h = Harness()
        h.run(rss(item(title="Resolved - quick one", pub="Mon, 14 Dec 2026 01:00:00 Z")))
        self.assertIn("已解除", h.kinds()[0])

    def test_reminder_after_interval(self):
        h = Harness(remind_hours=2)
        h.run(rss(item()))
        h.run(rss(item()), minutes=100)
        self.assertEqual(h.kinds(), [])
        h.run(rss(item()), minutes=121)
        self.assertIn("仍未解除", h.kinds()[0])
        h.run(rss(item()), minutes=130)
        self.assertEqual(h.kinds(), [])

    def test_failed_send_is_retried_next_run(self):
        h = Harness()
        h.fail_send = True
        self.assertFalse(h.run(rss(item())))
        self.assertNotIn("g1", h.state["events"])    # 狀態已還原
        h.fail_send = False
        self.assertTrue(h.run(rss(item()), minutes=10))
        self.assertIn("新事件", h.kinds()[0])

    def test_failed_resolution_send_keeps_active_state(self):
        h = Harness()
        h.run(rss(item()))
        h.fail_send = True
        h.run(rss(item(title="Resolved - x")), minutes=10)
        self.assertEqual(h.state["events"]["g1"]["status"], "active")
        h.fail_send = False
        h.run(rss(item(title="Resolved - x")), minutes=20)
        self.assertIn("已解除", h.kinds()[0])


class FailureTests(unittest.TestCase):
    def test_alert_after_consecutive_failures_only_once_then_recovery(self):
        h = Harness(failure_alert_runs=3)
        err = OSError("boom")
        h.run(b"", fetch_error=err)
        h.run(b"", minutes=10, fetch_error=err)
        self.assertEqual(h.sent, [])
        h.run(b"", minutes=20, fetch_error=err)
        self.assertIn("無法讀取", h.kinds()[0])
        h.run(b"", minutes=30, fetch_error=err)
        self.assertEqual(h.kinds(), [])
        h.run(rss(), minutes=40)
        self.assertIn("已恢復", h.kinds()[0])
        self.assertEqual(h.state["failures"], 0)

    def test_html_instead_of_rss_counts_as_failure(self):
        h = Harness(failure_alert_runs=1)
        h.run(b"<html>captcha</html>")
        self.assertIn("無法讀取", h.kinds()[0])


class HeartbeatTests(unittest.TestCase):
    def cfg(self):
        return dict(smtp_host="h", mail_from="a@x", mail_to=["b@x"], heartbeat_hour=9)

    def test_once_per_day_email_only(self):
        h = Harness(**self.cfg())
        h.run(rss())
        beats = [(s, e) for s, e in h.sent if "心跳" in s]
        self.assertEqual(len(beats), 1)
        self.assertTrue(beats[0][1])
        h.run(rss(), minutes=10)
        self.assertEqual([s for s, _ in h.sent if "心跳" in s], [])

    def test_not_before_heartbeat_hour(self):
        h = Harness(**{**self.cfg(), "heartbeat_hour": 12})
        h.run(rss())
        self.assertEqual([s for s, _ in h.sent if "心跳" in s], [])


class NoChurnTests(unittest.TestCase):
    def test_state_unchanged_when_nothing_happens(self):
        h = Harness()
        h.run(rss(item()))
        before = h.state
        h.run(rss(item()), minutes=10)
        self.assertEqual(before, h.state)  # 同一天內無事發生，狀態檔完全不變


if __name__ == "__main__":
    unittest.main()
