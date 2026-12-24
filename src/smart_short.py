"""Claude chooses the daily Short (owner 2026-12-24, 今日のむくぞ: "achi si supervision chahye ta k hm ziada se ziada earn krain").

The rhythm stays as it was: one day a NEW clip, the next day a POPULAR one. What changes is how the clip is found.
Measured 24 Dec 2026 on 865 uploads of this channel:
  * The old "most viewed" rule took clips that had been on the channel already: 503 uploads of 2025/26 were made by hand and are
    unknown to our database. A repeat within 60 days had 5.4K views in the median, a new clip 18K.
  * Older clips that were never here: with 2M+ TikTok views 6 of 19 passed 100K views, with less than 2M none of 31.
  * Since 13 Dec clips under 40 seconds stopped at 6-8K (4 of 4), clips of 67-144 seconds had 36K-193K (7 of 7).
  * TikTok numbers alone say little here (cross-validated rank correlation 0.23), so Claude has to look at the clips.
So: every upload of the channel is matched to its TikTok clip by caption, repeats rest 60 days, and Claude compares the best
candidates (frames, what is said, numbers, season) in one call. Never an advert. No Claude = no upload.
"""
import base64
import json
import logging
import math
import os
import re
import sqlite3
import subprocess
import tempfile
import time
import unicodedata
import urllib.parse
import urllib.request
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

from . import db

logger = logging.getLogger(__name__)
MODEL = "claude-opus-5-5"
MIN_SCORE, BLOCKED = 35, 5
REST_DAYS = 60                 # a clip that was on the channel may come back after this many days
FRESH_DAYS = 14
_WHISPER = None


def norm(s: Optional[str]) -> str:
    return re.sub(r"[\s\W_]+", "", unicodedata.normalize("NFKC", s or "").lower())


def _now() -> datetime:
    return datetime.now(timezone.utc)


def con_() -> sqlite3.Connection:
    con = sqlite3.connect(str(db._get_db_path()))
    con.execute("""CREATE TABLE IF NOT EXISTS smart_verdicts (
        channel_id TEXT, tiktok_video_id TEXT, is_promo INTEGER, ok INTEGER, score INTEGER, why TEXT, slot INTEGER,
        judged_at TEXT, PRIMARY KEY (channel_id, tiktok_video_id))""")
    return con


# ── what was on the channel already ───────────────────────────────────────────
def _yt(path: str, **p) -> dict:
    err = "?"
    for i in range(4):
        try:
            with urllib.request.urlopen(f"https://www.googleapis.com/youtube/v3/{path}?" +
                                        urllib.parse.urlencode({**p, "key": os.environ["YT_API_KEY"]}), timeout=40) as r:
                return json.load(r)
        except Exception as exc:  # noqa: BLE001
            err = type(exc).__name__                             # never log the url: it holds the key
            time.sleep(2 + 3 * i)
    raise RuntimeError(f"YouTube API {path}: {err}")


def uploads(uc: str) -> List[dict]:
    ids, token = [], None
    while True:
        r = _yt("playlistItems", part="contentDetails", playlistId="UU" + uc[2:], maxResults=50,
                **({"pageToken": token} if token else {}))
        ids += [i["contentDetails"]["videoId"] for i in r.get("items", [])]
        token = r.get("nextPageToken")
        if not token:
            break
    out = []
    for i in range(0, len(ids), 50):
        for v in _yt("videos", part="snippet,statistics,contentDetails", id=",".join(ids[i:i + 50])).get("items", []):
            m = re.match(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", v["contentDetails"].get("duration", ""))
            out.append({"id": v["id"], "at": datetime.fromisoformat(v["snippet"]["publishedAt"].replace("Z", "+00:00")),
                        "views": int(v["statistics"].get("viewCount", 0)), "title": v["snippet"].get("title", ""),
                        "seconds": sum(int(x or 0) * k for x, k in zip(m.groups(), (3600, 60, 1))) if m else 0})
    return out


def history(con, cid: str, ups: List[dict], clips: List[dict]) -> Dict[str, List[dict]]:
    """TikTok id -> its uploads as a Short / single clip. Parts of joined long videos and the old 4:3 long versions do not count."""
    of: Dict[str, set] = {}
    for y, t, k in con.execute("SELECT youtube_video_id, tiktok_video_id, format_type FROM posted_videos WHERE channel_id=? "
                               "AND status='uploaded' AND youtube_video_id IS NOT NULL", (cid,)):
        of.setdefault(y, set()).add("" if k in ("merge", "longform") else str(t))     # Shorts after a 4:3 long version: 21K median, like new ones
    caps: Dict[str, List[str]] = {}
    for c in clips:
        caps.setdefault(norm(c.get("description") or c.get("title")), []).append(c["id"])
    long_caps = [(k, v) for k, v in caps.items() if len(k) >= 10]
    hist: Dict[str, List[dict]] = {}
    for u in ups:
        ids = {t for t in of.get(u["id"], ()) if t and not t.startswith("repost:")}
        if not ids and u["id"] not in of:                        # made by hand: the title is the TikTok caption
            n = norm(u["title"])
            hit = caps.get(n, []) if len(n) >= 6 else []
            if not hit and len(n) >= 10:
                hit = next((v for k, v in long_caps if k.startswith(n) or n.startswith(k)), [])
            ids = set(hit)
        for t in ids:
            hist.setdefault(t, []).append(u)
    return hist


# ── candidates ────────────────────────────────────────────────────────────────
def age(c: dict) -> float:
    return (_now().timestamp() - (c.get("timestamp") or 0)) / 86400


def candidates(channel: dict, kind: str, clips: List[dict], hist: Dict[str, List[dict]], verdicts: Dict[str, tuple],
               dead: set, is_ad) -> List[dict]:
    lo, hi = int(channel.get("short_min_seconds", 45)), int(channel.get("short_max_seconds", 175))
    fresh, old = [], []
    for c in clips:
        text = f"{c.get('title') or ''} {c.get('description') or ''}"
        if not lo <= (c.get("duration") or 0) <= hi or c["id"] in dead or is_ad(text):
            continue
        v = verdicts.get(c["id"])                                # (is_promo, ok, score, judged_at)
        if v:
            days = (datetime.utcnow() - datetime.fromisoformat(v[3])).days
            if v[0] or (not v[1] and days < 60) or ((v[2] or 0) < MIN_SCORE and days < 45):
                continue
        ups = hist.get(c["id"], [])
        if ups and (_now() - max(u["at"] for u in ups)).days < REST_DAYS:
            continue
        views = float(c.get("view_count") or 1)
        if ups and (views < 5e6 or max(u["views"] for u in ups) >= 60_000):  # back only when huge on TikTok and weak here so far
            continue
        item = dict(c, uploads=ups, prior=math.log10(views) + (0.3 if v and (v[2] or 0) >= 60 else 0) - (0.35 if ups else 0))
        (fresh if not ups and age(c) <= FRESH_DAYS else old).append(item)
    fresh.sort(key=lambda c: -c["prior"])
    old.sort(key=lambda c: -c["prior"])
    return fresh + old if kind == "latest" else old + fresh


def season_words(channel: dict, today: Optional[date] = None) -> List[str]:
    """channels.yaml `season`: [{from: "12-23", to: "12-25", words: [...]}]"""
    d = (today or date.today()).strftime("%m-%d")
    return [w for s in channel.get("season") or [] if s["from"] <= d <= s["to"] for w in s["words"]]


def group_of(cands: List[dict], want: int, season: List[str]) -> List[dict]:
    """The first clips of the list; on a popular day up to 3 places go to the strongest clips that fit the season."""
    first = [c for c in cands if any(w in f"{c.get('title') or ''} {c.get('description') or ''}" for w in season)][:3] if season else []
    return first + [c for c in cands if c not in first][:max(0, want - len(first))]


# ── Claude looks ──────────────────────────────────────────────────────────────
def _speech(path: Path) -> str:
    global _WHISPER
    try:
        if _WHISPER is None:
            from faster_whisper import WhisperModel
            _WHISPER = WhisperModel("small", device="cpu", compute_type="int8")
        segs, _ = _WHISPER.transcribe(str(path), language="ja", vad_filter=True, beam_size=1)
        return " ".join(f"[{s.start:.0f}s] {s.text.strip()}" for s in segs)[:1200]
    except Exception as exc:  # noqa: BLE001 - no text is not a reason to stop
        logger.warning("speech to text failed: %s", str(exc)[:120])
        return ""


def _pictures(path: Path, n: int = 6, width: int = 300) -> List[dict]:
    dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                               capture_output=True, text=True).stdout or 10)
    out = []
    with tempfile.TemporaryDirectory(prefix="pick_") as tmp:
        for i in range(n):
            t, f = (0.5 if i == 0 else dur * i / n + dur / n * 0.4), Path(tmp) / f"{i}.jpg"
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", f"{t:.2f}", "-i", str(path), "-frames:v", "1", "-vf",
                            f"scale={width}:-2", "-q:v", "4", str(f)], check=True)
            out.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                    "data": base64.b64encode(f.read_bytes()).decode()}})
    return out


SYSTEM = """You choose the Short a Japanese family channel uploads today. The channel posts one family's own TikTok clips: the boy
むく, his father (ダッド), his mother and the new baby. The viewers are Japanese, mostly mothers. You see several candidates: frames
in order (the first one is half a second into the clip), the caption, what is said (automatic text), and the TikTok numbers.

Judge like a tired mother who scrolls in the evening: does she STAY in the first two seconds, does she watch to the end, does she
smile, feel touched or send it to a friend? TikTok views are only a weak hint on this channel.

For every candidate: what_happens (one short sentence with the best moment); opening (what is seen and heard in the first 2
seconds, stay or swipe); is_ad + ad_reason (true for #PR, タイアップ, a product shown to sell it, a shop or brand presented; also when
you honestly cannot tell); ok_for_channel (false: out of season for today's date, cannot be understood alone, a child is
humiliated, hurt, in danger, undressed or in the bath, or an illness or quarrel that is not light); stay_percent and
watch_percent (your estimates); viral_score 0-100 (whole scale, no two the same); why (one short sentence).
best = the number of the clip to upload now, never an advert, never one with ok_for_channel false. Write the texts in English."""

SCHEMA = {"type": "object", "additionalProperties": False, "required": ["clips", "best"], "properties": {
    "clips": {"type": "array", "items": {
        "type": "object", "additionalProperties": False,
        "required": ["n", "what_happens", "opening", "is_ad", "ad_reason", "ok_for_channel", "stay_percent", "watch_percent",
                     "viral_score", "why"],
        "properties": {"n": {"type": "integer"}, "what_happens": {"type": "string"}, "opening": {"type": "string"},
                       "is_ad": {"type": "boolean"}, "ad_reason": {"type": "string"}, "ok_for_channel": {"type": "boolean"},
                       "stay_percent": {"type": "integer"}, "watch_percent": {"type": "integer"},
                       "viral_score": {"type": "integer"}, "why": {"type": "string"}}}},
    "best": {"type": "integer"}}}


def ask(channel: dict, kind: str, group: List[dict], ups: List[dict]) -> List[dict]:
    """One Claude call over all candidates. Returns the usable ones, best first."""
    from . import claude_call
    recent = sorted([u for u in ups if (_now() - u["at"]).days <= 21], key=lambda u: u["at"], reverse=True)[:16]
    facts = [f"TODAY: {date.today():%d %B %Y}. Day: " + ("a NEW clip" if kind == "latest" else "a POPULAR older clip")]
    if channel.get("ai_lessons"):
        facts.append("LESSONS FROM THIS CHANNEL'S OWN NUMBERS:\n" + channel["ai_lessons"])
    facts.append("LAST UPLOADS (do not pick nearly the same moment again):\n" + "\n".join(
        f"{u['views']:,} views after {(_now() - u['at']).days} days, {u['seconds']} s: {u['title'][:70]}" for u in recent))
    content = [{"type": "text", "text": "\n\n".join(facts)}]
    for n, c in enumerate(group, 1):
        s = (f"CANDIDATE {n}\ncaption: {(c.get('description') or c.get('title') or '(none)')[:300]}\n{int(c.get('duration') or 0)} s, "
             f"on TikTok for {age(c):.0f} days: {c.get('view_count') or 0:,} views, {c.get('like_count') or 0:,} likes, "
             f"{c.get('repost_count') or 0:,} shares, {c.get('comment_count') or 0:,} comments.")
        if c["uploads"]:
            s += (f"\nWAS ON THE CHANNEL: {(_now() - max(u['at'] for u in c['uploads'])).days} days ago, best "
                  f"{max(u['views'] for u in c['uploads']):,} views.")
        content.append({"type": "text", "text": s + f"\nsaid: {c.get('speech') or '(nothing or unknown)'}"})
        content += _pictures(Path(c["file"]))
    d = claude_call.structured(SYSTEM, content, SCHEMA, model=MODEL, max_tokens=9000)
    seen, good = {r["n"]: r for r in d["clips"]}, []
    for n, c in enumerate(group, 1):
        r = seen.get(n)
        if not r:                                                # not judged = not uploaded
            continue
        c["verdict"], c["rank"] = r, 0.015 * r["viral_score"] + 0.25 * c["prior"] + (0.05 if d["best"] == n else 0)
        logger.info("[%s] %s %s | score %s stay %s watch %s%s%s | TikTok %s, %ss | %s | %s", channel["id"],
                    "BEST" if d["best"] == n else "    ", c["id"], r["viral_score"], r["stay_percent"], r["watch_percent"],
                    " AD (" + r["ad_reason"][:60] + ")" if r["is_ad"] else "", "" if r["ok_for_channel"] else " NOT OK",
                    f"{c.get('view_count') or 0:,}", c.get("duration"), r["what_happens"][:150], r["why"][:130])
        if not r["is_ad"] and r["ok_for_channel"]:
            good.append(c)
    return sorted(good, key=lambda c: -c["rank"])


def choose(channel: dict, kind: str, clips: List[dict], is_ad, folder: Path, dry: bool) -> List[dict]:
    """Clips in the order they should be tried, the first one downloaded ("file"). Raises when Claude or TikTok is not available."""
    from .tiktok_downloader import cleanup_download, download_video
    cid, con = channel["id"], con_()
    try:
        ups = uploads(channel["youtube_channel_id"])
        hist = history(con, cid, ups, clips)
        verdicts = {r[0]: r[1:] for r in con.execute("SELECT tiktok_video_id, is_promo, ok, score, judged_at FROM smart_verdicts "
                                                     "WHERE channel_id=?", (cid,))}
        dead = {r[0] for r in con.execute("SELECT tiktok_video_id FROM posted_videos WHERE channel_id=? AND format_type='short' "
                                          "AND status='failed_permanent'", (cid,))}
        cands = candidates(channel, kind, clips, hist, verdicts, dead, is_ad)
        logger.info("[%s] daily Short (%s): %d TikToks, %d uploads, %d clips were here as a single video, %d allowed", cid, kind,
                    len(clips), len(ups), len(hist), len(cands))
        want, season, weak = int(channel.get("smart_candidates", 8)), season_words(channel) if kind == "popular" else [], []
        for _ in range(2):
            group, in_a_row = [], 0
            for c in group_of(cands, want + 4, season):
                if len(group) >= want or in_a_row >= BLOCKED:
                    break
                cands.remove(c)
                f = download_video(c["url"], c["id"], folder)
                in_a_row = 0 if f else in_a_row + 1
                if f:
                    group.append({**c, "file": f, "speech": _speech(Path(f))})
                time.sleep(1)
            if not group:
                if in_a_row >= BLOCKED:
                    raise RuntimeError("TikTok blocks the downloads on this machine - the backup run gets a fresh one")
                break
            ranked = ask(channel, kind, group, ups)
            if not dry:
                with con:
                    for c in group:
                        v = c.get("verdict")
                        if v:
                            con.execute("INSERT OR REPLACE INTO smart_verdicts VALUES (?,?,?,?,?,?,?,?)",
                                        (cid, c["id"], int(v["is_ad"]), int(v["ok_for_channel"]), v["viral_score"],
                                         (v["ad_reason"] if v["is_ad"] else v["why"])[:300], 3, datetime.utcnow().isoformat()))
            strong = [c for c in ranked if c["verdict"]["viral_score"] >= MIN_SCORE]
            weak += [c for c in ranked if c not in strong]
            keep = strong[0]["id"] if strong else None
            for c in group:                                      # only the winner's file stays on the disk
                if c["id"] != keep:
                    cleanup_download(Path(c.pop("file")))
            if strong:
                logger.info("[%s] CHOSEN %s | score %s | %s", cid, keep, strong[0]["verdict"]["viral_score"],
                            strong[0]["verdict"]["what_happens"][:200])
                return strong + weak
        return sorted(weak, key=lambda c: -c["rank"])
    finally:
        con.close()
