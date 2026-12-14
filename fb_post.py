#!/usr/bin/env python3
"""
ONE video a day from a TikTok account to a Facebook page (owner 2026-12-13), see fb_pages.yaml.

  * Even day-number = the NEWEST clip, odd = the most-VIEWED clip. Never the same clip twice.
  * content_filter comedy_skit: Claude (owner's subscription, src/claude_call.py) looks at 10 frames
    + the caption and says whether it is a comedy skit; every verdict is saved (never asked twice).
  * Posted as it is: no editing, TikTok caption as the description. <= 90 s -> Reel, longer ->
    normal page video. After posting we poll Facebook until the video is ready (or report it).
  * At most one scheduled post per slot (the retry run stops if a post went up in the last 6 h; late GitHub starts >3 h are skipped).

Usage: python fb_post.py --page fb_ella [--dry-run] [--kind latest|popular]
"""
import argparse, base64, json, logging, os, re, sqlite3, subprocess, sys, tempfile, time
from datetime import timezone, date, datetime, timedelta
from pathlib import Path

import requests
import yaml

sys.path.insert(0, str(Path(__file__).parent))
from src.tiktok_downloader import get_profile_videos, download_video, cleanup_download  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("fb")
G = "https://graph.facebook.com/v23.0"
REEL_MAX = 90
MAX_TRIES = 10
JUDGE_MODEL = "claude-sonnet-5-5"

JUDGE_SYSTEM = """You sort TikTok videos for a Facebook comedy page. Decide if the video is a COMEDY SKIT:
the creator acts out a scripted funny scene, usually playing one or more characters (e.g. a
mother-in-law, a customer, an 'alpha male' guy, a parody, a story series with characters).
NOT a skit: vlogs or day-in-my-life, unboxing / PR packages / gifts, cosplay or outfit looks,
convention clips, plain talking to camera about her life or news, stitches/duets/replies to other
videos, product reviews, dancing/trends with no scene. Judge from the frames and the caption.
Answer is_skit true only if you are fairly sure."""
JUDGE_SCHEMA = {"type": "object", "additionalProperties": False,
                "properties": {"is_skit": {"type": "boolean"}, "reason": {"type": "string"}},
                "required": ["is_skit", "reason"]}


def db(page_id):
    p = Path("data") / f"{page_id}.db"
    p.parent.mkdir(exist_ok=True)
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE IF NOT EXISTS posted (tiktok_id TEXT PRIMARY KEY, fb_video_id TEXT, kind TEXT,"
              " as_reel INTEGER, seconds REAL, views INTEGER, caption TEXT, status TEXT, permalink TEXT, posted_at TEXT)")
    c.execute("CREATE TABLE IF NOT EXISTS judged (tiktok_id TEXT PRIMARY KEY, ok INTEGER, reason TEXT, judged_at TEXT)")
    c.commit()
    return c


def probe(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", str(path)],
                         capture_output=True, text=True).stdout
    return float((json.loads(out or "{}").get("format") or {}).get("duration") or 0)


def judge(path, caption, seconds):
    from src.claude_call import structured
    content = []
    with tempfile.TemporaryDirectory() as tmp:
        for i in range(10):
            f = Path(tmp) / f"f{i}.jpg"
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", f"{seconds * (i + 0.5) / 10:.2f}", "-i", str(path),
                            "-frames:v", "1", "-vf", "scale=-2:512", str(f)], capture_output=True)
            if f.exists():
                content.append({"type": "text", "text": f"frame {i + 1}"})
                content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                            "data": base64.b64encode(f.read_bytes()).decode()}})
    content.append({"type": "text", "text": f"Length: {seconds:.0f} s\nCaption: {caption or '(none)'}"})
    d = structured(JUDGE_SYSTEM, content, JUDGE_SCHEMA, model=JUDGE_MODEL, max_tokens=2000)
    return bool(d["is_skit"]), d["reason"].strip()


def fb_ok(r):
    try:
        j = r.json()
    except ValueError:
        j = {"raw": r.text[:300]}
    if not r.ok or "error" in j:
        raise RuntimeError(f"facebook {r.status_code}: {json.dumps(j)[:400]}")
    return j


def post_reel(page, token, path, caption):
    size = path.stat().st_size
    j = fb_ok(requests.post(f"{G}/{page}/video_reels", data={"upload_phase": "start", "access_token": token}, timeout=60))
    vid, url = j["video_id"], j.get("upload_url") or f"https://rupload.facebook.com/video-upload/v23.0/{j['video_id']}"
    with open(path, "rb") as f:
        fb_ok(requests.post(url, headers={"Authorization": f"OAuth {token}", "offset": "0", "file_size": str(size)},
                            data=f, timeout=600))
    fb_ok(requests.post(f"{G}/{page}/video_reels", data={"upload_phase": "finish", "video_id": vid, "video_state": "PUBLISHED",
                                                         "description": caption, "access_token": token}, timeout=120))
    return vid


def post_video(page, token, path, caption):
    with open(path, "rb") as f:
        j = fb_ok(requests.post(f"https://graph-video.facebook.com/v23.0/{page}/videos",
                                data={"description": caption, "published": "true", "access_token": token},
                                files={"source": (path.name, f, "video/mp4")}, timeout=900))
    return j["id"]


def wait_ready(vid, token, minutes=15):
    st = {}
    for _ in range(minutes * 4):
        try:
            st = requests.get(f"{G}/{vid}", params={"fields": "status,permalink_url", "access_token": token}, timeout=30).json()
        except Exception:  # noqa: BLE001
            st = {}
        s = st.get("status") or {}
        if s.get("video_status") in ("ready", "error") or (s.get("processing_phase") or {}).get("status") == "error":
            break
        time.sleep(15)
    return st


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--page", required=True)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--kind", choices=["latest", "popular"])
    ap.add_argument("--extra", action="store_true",
                    help="owner-requested extra post now; does not count as the day's scheduled post")
    a = ap.parse_args()
    cfg = next(p for p in yaml.safe_load(open("fb_pages.yaml", encoding="utf-8"))["pages"] if p["id"] == a.page)
    token = os.environ.get(cfg["token_env"], "")
    if not token and not a.dry_run:
        log.error("[%s] secret %s is missing", a.page, cfg["token_env"]); return 1
    kind = a.kind or cfg.get("pick") or ("latest" if date.today().toordinal() % 2 == 0 else "popular")
    # GitHub sometimes starts a scheduled run many hours late (13 Dec 8 PM runs started 14 Dec ~11:40 AM PKT).
    # Owner: post only at the page's own time. A scheduled run more than 3 h after every slot does nothing.
    if os.environ.get("GITHUB_EVENT_NAME") == "schedule" and not a.dry_run:
        now = datetime.utcnow()
        def _late(slot):
            h, m = map(int, slot.split(":"))
            d = (now.hour * 60 + now.minute - (h * 60 + m)) % 1440
            return d
        lates = [_late(s) for s in cfg.get("post_times_utc", [])]
        if lates and min(lates) > 180:
            log.info("[%s] scheduled run started %d min after the post time - too late, skipping (next slot posts)", a.page, min(lates)); return 0
    con = db(a.page)
    # "already posted" = a scheduled post in the last 6 hours (not the UTC calendar day), so an off-time post
    # never blocks the evening slot
    since = (datetime.utcnow() - timedelta(hours=6)).isoformat()
    if int(cfg.get("per_day", 1)) > 1 and a.kind:
        # several posts a day (one per kind, e.g. Bubba Moments: 1 latest + 1 popular): check this kind only
        row = con.execute("SELECT fb_video_id FROM posted WHERE posted_at>=? AND kind=?", (since, kind)).fetchone()
    else:
        row = con.execute("SELECT fb_video_id FROM posted WHERE posted_at>=? AND kind NOT LIKE '%-extra'", (since,)).fetchone()
    if row and not a.dry_run and not a.extra:
        log.info("[%s] today's post is already up (%s) - nothing to do", a.page, row[0]); return 0
    posted = {r[0] for r in con.execute("SELECT tiktok_id FROM posted")}
    # clips that were on the page before the workflow started (owner: never repost them)
    if cfg.get("avoid_file") and os.path.exists(cfg["avoid_file"]):
        posted |= {l.strip() for l in open(cfg["avoid_file"], encoding="utf-8") if l.strip() and not l.startswith("#")}
    judged = {r[0]: (r[1], r[2]) for r in con.execute("SELECT tiktok_id, ok, reason FROM judged")}
    skip_re = re.compile(cfg.get("skip_caption_regex") or r"(?!)", re.I)
    need_re = re.compile(cfg["require_caption_regex"], re.I) if cfg.get("require_caption_regex") else None

    vids = get_profile_videos(cfg["tiktok_username"], end=None)
    if not vids:
        log.error("[%s] @%s gave no videos (TikTok blocked?)", a.page, cfg["tiktok_username"]); return 1
    pool = []
    for v in vids:
        cap = v.get("title") or ""
        if not v.get("id") or v["id"] in posted or (v.get("duration") or 0) < cfg.get("min_seconds", 15):
            continue
        if need_re and not need_re.search(cap):
            continue
        if skip_re.search(cap) or (v["id"] in judged and not judged[v["id"]][0]):
            continue
        v["url"] = v.get("url") or f"https://www.tiktok.com/@{cfg['tiktok_username']}/video/{v['id']}"
        pool.append(v)
    # owner 2026-12-13: newest clips first until we reach the clips from before the workflow
    # (the page's last earlier post); only then do "popular" days start
    if cfg.get("latest_until") and not a.kind:
        cut = datetime.strptime(str(cfg["latest_until"]), "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()
        if any((v.get("timestamp") or 0) >= cut for v in pool):
            kind = "latest"
    key = (lambda v: v.get("timestamp") or 0) if kind == "latest" else (lambda v: v.get("view_count") or 0)
    pool.sort(key=key, reverse=True)
    log.info("[%s] post of the day = %s; %d of %d clips eligible", a.page, kind, len(pool), len(vids))

    work = Path("downloads") / a.page
    for v in pool[:MAX_TRIES]:
        cap = (v.get("title") or "").strip()
        log.info("[%s] try %s | %ss | %s views | '%s'", a.page, v["id"], v.get("duration"), v.get("view_count"), cap[:70])
        f = download_video(v["url"], v["id"], work)
        if not f:
            log.warning("download failed - next clip"); continue
        secs = probe(f) or float(v.get("duration") or 0)
        if cfg.get("content_filter") == "comedy_skit" and v["id"] not in judged:
            try:
                ok, why = judge(f, cap, secs)
            except Exception as e:  # noqa: BLE001
                log.warning("Claude check failed (%s) - not posting unchecked, next clip", e)
                cleanup_download(f); continue
            con.execute("INSERT OR REPLACE INTO judged VALUES (?,?,?,?)", (v["id"], int(ok), why, datetime.utcnow().isoformat()))
            con.commit()
            log.info("[%s] skit check: %s - %s", a.page, "YES" if ok else "no", why)
            if not ok:
                cleanup_download(f); continue
        as_reel = secs <= REEL_MAX
        if a.dry_run:
            log.info("[DRY RUN] would post %s as a %s (%.0fs): '%s'", v["id"], "Reel" if as_reel else "video", secs, cap[:80])
            cleanup_download(f); return 0
        try:
            vid = post_reel(cfg["page_id"], token, f, cap) if as_reel else post_video(cfg["page_id"], token, f, cap)
        except Exception as e:  # noqa: BLE001
            if not as_reel:
                raise
            log.warning("Reel failed (%s) - posting as a normal video instead", e)
            as_reel = False
            vid = post_video(cfg["page_id"], token, f, cap)
        cleanup_download(f)
        con.execute("INSERT OR REPLACE INTO posted VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (v["id"], vid, kind + ("-extra" if a.extra else ""), int(as_reel), secs, v.get("view_count"), cap, "posted", None, datetime.utcnow().isoformat()))
        con.commit()
        st = wait_ready(vid, token)
        s = (st.get("status") or {}).get("video_status")
        link = st.get("permalink_url")
        link = ("https://www.facebook.com" + link) if link and link.startswith("/") else link
        con.execute("UPDATE posted SET status=?, permalink=? WHERE tiktok_id=?", (s or "unknown", link, v["id"]))
        con.commit()
        log.info("[%s] POSTED %s (%s, %s) fb video %s | status %s | %s", a.page, v["id"], kind,
                 "Reel" if as_reel else "video", vid, s, link)
        return 0 if s != "error" else 1
    log.error("[%s] no comedy skit found in %d tries today", a.page, min(len(pool), MAX_TRIES)); return 1


if __name__ == "__main__":
    sys.exit(main())
