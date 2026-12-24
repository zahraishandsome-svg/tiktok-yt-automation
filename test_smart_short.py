"""python test_smart_short.py   offline checks of src/smart_short.py (no network, no Claude)."""
import sys, tempfile, time, unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock
sys.path.insert(0, str(Path(__file__).parent))
TMP = Path(tempfile.mkdtemp())
from src import db, smart_short as ss, tiktok_downloader as td                      # noqa: E402
db._get_db_path = lambda: TMP / "t.db"
CH = {"id": "c", "youtube_channel_id": "UCx", "smart_candidates": 3, "short_min_seconds": 45}
NOW = datetime.now(timezone.utc)


def clip(i, views=2_000_000, secs=80, days=300, cap=None):
    return {"id": str(i), "title": cap or f"むくの楽しい一日その{i}番目 #日常", "description": cap or f"むくの楽しい一日その{i}番目 #日常", "url": f"u{i}",
            "view_count": views, "duration": secs, "timestamp": time.time() - days * 86400}


def up(y, title, days, views=5000, secs=80):
    return {"id": y, "at": NOW - timedelta(days=days), "views": views, "title": title, "seconds": secs}


def verdict(score, ad=False, ok=True):
    return {"viral_score": score, "is_ad": ad, "ok_for_channel": ok, "stay_percent": 60, "watch_percent": 60, "why": "w", "ad_reason": "a", "what_happens": "h"}


class T(unittest.TestCase):
    def setUp(self):
        for f in TMP.glob("t.db*"):
            f.unlink()
        db.init_db(); self.con = ss.con_()

    def tearDown(self):
        self.con.close()

    def ids(self, kind, clips, hist=None, verdicts=None, ch=CH):
        return [c["id"] for c in ss.candidates(ch, kind, clips, hist or {}, verdicts or {}, set(), lambda t: "#PR" in t)]

    def test_hand_uploads_are_recognised_by_caption(self):
        cl = [clip(1), clip(2), clip(3)]
        h = ss.history(self.con, "c", [up("y1", cl[0]["title"], 10), up("y2", "全然ちがう動画のタイトルです", 5), up("y3", cl[1]["title"][:14], 9)], cl)
        self.assertEqual(sorted(h), ["1", "2"])

    def test_long_versions_do_not_count(self):
        db.mark_uploaded("c", "1", "y1", format_type="merge"); db.mark_uploaded("c", "2", "y2", format_type="longform"); db.mark_uploaded("c", "3", "y3", format_type="short")
        h = ss.history(self.con, "c", [up("y1", "x", 1), up("y2", "x", 1), up("y3", "x", 1)], [clip(1), clip(2), clip(3)])
        self.assertEqual(list(h), ["3"])

    def test_popular_day(self):
        cl = [clip(1, 80e6), clip(2, 3e6), clip(3, 9e6), clip(4, 9e6), clip(5, 90e6, secs=17), clip(6, 4e6, cap="新しいおもちゃ #PR"), clip(7, 6e5, days=3)]
        h = {"1": [up("a", "", 500, 300_000)], "3": [up("b", "", 200, 6000)], "4": [up("c", "", 20, 6000)]}
        self.assertEqual(self.ids("popular", cl, h), ["3", "2", "7"])        # 1 had its big run, 4 was here 20 days ago, 5 is too short, 6 an advert

    def test_new_day(self):
        cl = [clip(1, 9e6), clip(2, 5e5, days=2), clip(3, 9e5, days=9)]
        self.assertEqual(self.ids("latest", cl), ["3", "2", "1"])
        self.assertEqual(self.ids("latest", cl, {"3": [up("a", "", 5)]}), ["2", "1"])

    def test_verdicts(self):
        d = lambda n: (datetime.utcnow() - timedelta(days=n)).isoformat()                                 # noqa: E731
        cl = [clip(i) for i in range(1, 6)]
        v = {"1": (1, 1, 90, d(300)), "2": (0, 0, 80, d(10)), "3": (0, 1, 10, d(10)), "4": (0, 1, 80, d(2)), "5": (0, 1, 10, d(60))}
        self.assertEqual(self.ids("popular", cl, None, v), ["4", "5"])

    def test_season(self):
        ch = {**CH, "season": [{"from": "12-23", "to": "12-25", "words": ["クリスマス"]}]}
        self.assertEqual(ss.season_words(ch, date(2026, 12, 25)), ["クリスマス"]); self.assertEqual(ss.season_words(ch, date(2026, 12, 26)), [])
        c = [clip(1), clip(2), clip(3), clip(4, cap="クリスマスの朝のむくぞ〜")]
        self.assertEqual([x["id"] for x in ss.group_of(c, 3, ["クリスマス"])], ["4", "1", "2"]); self.assertEqual([x["id"] for x in ss.group_of(c, 3, [])], ["1", "2", "3"])

    def test_choose(self):
        def dl(url, i, folder):
            f = TMP / f"{i}.mp4"; f.write_bytes(b"x"); return f
        S = {"1": verdict(20), "2": verdict(80), "3": verdict(90, ad=True)}

        def ask(channel, kind, group, ups):
            for c in group:
                c["verdict"] = S.get(c["id"], verdict(50)); c["rank"] = c["verdict"]["viral_score"]
            return sorted([c for c in group if not c["verdict"]["is_ad"]], key=lambda c: -c["rank"])
        with mock.patch.object(td, "download_video", dl), mock.patch.object(ss, "ask", ask), mock.patch.object(ss, "_speech", lambda p: ""), \
                mock.patch.object(ss.time, "sleep", lambda s: None), mock.patch.object(ss, "uploads", lambda uc: []):
            r = ss.choose(CH, "popular", [clip(1), clip(2), clip(3)], lambda t: False, TMP, False)
            self.assertEqual([c["id"] for c in r], ["2", "1"]); self.assertTrue(Path(r[0]["file"]).exists()); self.assertFalse((TMP / "1.mp4").exists())
            self.assertEqual(self.con.execute("select count(*) from smart_verdicts").fetchone()[0], 3)
        with mock.patch.object(td, "download_video", lambda *a: None), mock.patch.object(ss, "uploads", lambda uc: []), mock.patch.object(ss.time, "sleep", lambda s: None):
            with self.assertRaises(RuntimeError):
                ss.choose(CH, "popular", [clip(i) for i in range(20, 30)], lambda t: False, TMP, False)


if __name__ == "__main__":
    unittest.main()
