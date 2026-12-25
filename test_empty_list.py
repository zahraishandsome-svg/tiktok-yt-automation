"""25 Dec 2026: TikTok refused the list (429) and the daily Short was skipped as 'no clip left'."""
import sys, types
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
from src import tiktok_downloader as d
calls = []
class Y:
    answers = []
    def __init__(self, o): pass
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def extract_info(self, url, download=False): calls.append(1); return Y.answers.pop(0)
d.yt_dlp = types.SimpleNamespace(YoutubeDL=Y); waits = []; d.time = types.SimpleNamespace(sleep=lambda s: waits.append(s))
good = {"entries": [{"id": "1", "url": "https://www.tiktok.com/@x/video/1", "title": "a", "timestamp": 5, "duration": 70}]}
Y.answers = [{"entries": iter([None])}, good]; r = d.get_profile_videos("x", end=None); assert [v["id"] for v in r] == ["1"] and waits == [45], (r, waits)
waits.clear(); Y.answers = [{"entries": iter([])}, {"entries": [None, None]}, None]; assert not d.get_profile_videos("x", end=None) and waits == [45, 120], waits
waits.clear(); Y.answers = [{"entries": iter(good["entries"])}]; assert len(d.get_profile_videos("x", end=None)) == 1 and not waits
print("3 tests ok")
