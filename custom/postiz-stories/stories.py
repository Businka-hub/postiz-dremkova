"""Stories mirror for Postiz: every published Instagram / Facebook post also goes to the Story of the SAME channel.

Owner, 3. 12. 2026: "potřebuji aby každý příspěvek postiz postoval do stories každého účtu – v každém účtu to svoje".

Every POLL_SECONDS it looks for root posts (no parent) that Postiz published (state PUBLISHED) after START on an
instagram or facebook channel, outside SKIP_ORGS, that are not stories themselves. For each one it creates ONE
story on the same channel through that organization's public API (type "now"):
  - video          -> the same video file
  - image/carousel -> the first image; when it is not 9:16 it is centred on a 1080x1920 canvas with a blurred copy
                      of itself as background (a 4:5 slide would otherwise be cropped by Instagram)
Text-only posts are skipped (a story needs a photo or a video). Every source post is handled once: the result is
kept in STATE_FILE; a failed attempt is retried at most MAX_TRIES times. Nothing is ever deleted or edited.

False errors from Instagram (added 13. 12. 2026): since 10. 12. 2026 Instagram answers media_publish for @wishme_tips
image posts with error 2207051 ("Instagram blocked your request") although the post IS live on the profile. Postiz then
marks the post ERROR, so it is red in the calendar and gets no story. heal_false_errors() checks such recent posts
(HEAL_HOURS) against the channel's real media list (same caption start, published within 20 min) and only then sets
state PUBLISHED + releaseURL; the normal mirror then makes the story (not when healed more than STORY_MAX_AGE_H
hours late). Posts that are not on the profile stay ERROR.

Run: python stories.py [--dry-run] [--once]     (the container runs it without arguments)
"""
import datetime as dt, io, json, os, re, sys, time, urllib.error, urllib.parse, urllib.request, uuid
import psycopg
from PIL import Image, ImageEnhance, ImageFilter

DB = os.environ["DATABASE_URL"]
API = os.environ.get("API_URL", "http://postiz:5000/api/public/v1").rstrip("/")
UPLOADS = os.environ.get("UPLOADS_DIR", "/uploads")
STATE_FILE = os.environ.get("STATE_FILE", "/data/stories.json")
SKIP = {o.strip() for o in os.environ.get("SKIP_ORGS", "").split(",") if o.strip()}
POLL = int(os.environ.get("POLL_SECONDS", "300"))
MAX_TRIES = 3
PROVIDERS = ["instagram", "facebook"]
DRY = "--dry-run" in sys.argv
ONCE = "--once" in sys.argv or DRY
VIDEO_EXT = (".mp4", ".mov", ".m4v", ".webm")
W, H = 1080, 1920
GRAPH = "https://graph.facebook.com/v21.0"
HEAL_HOURS = int(os.environ.get("HEAL_HOURS", "6"))
STORY_MAX_AGE_H = 3  # a post healed later than this gets no story (a pile of stale stories looks like spam)
TOKEN_RE = re.compile(r"(EAA|IGA)[A-Za-z0-9_\-]{10,}")


def log(*a):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(state):
    if DRY:
        return
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE_FILE)


def candidates(cur, start):
    cur.execute('''select p.id, p."integrationId", i."providerIdentifier", i.name, o.name, o."apiKey", p.image,
                          p."publishDate"
                   from "Post" p join "Integration" i on i.id = p."integrationId"
                   join "Organization" o on o.id = p."organizationId"
                   where p."deletedAt" is null and p."parentPostId" is null and p.state = 'PUBLISHED'
                     and i."deletedAt" is null and not i.disabled and i."providerIdentifier" = any(%s)
                     and p."publishDate" >= %s
                     and coalesce(p.settings, '') not like '%%"post_type":"story"%%'
                   order by p."publishDate"''', (PROVIDERS, start))
    return [r for r in cur.fetchall() if r[4] not in SKIP]


def api(method, path, key, body=None, data=None, ctype="application/json"):
    req = urllib.request.Request(API + path, method=method, headers={"Authorization": key, "Content-Type": ctype},
                                 data=data if data is not None else (json.dumps(body).encode() if body is not None else None))
    with urllib.request.urlopen(req, timeout=300) as r:
        return json.load(r)


def upload(key, filename, content, mime):
    boundary = uuid.uuid4().hex
    data = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{filename}\"\r\n"
            f"Content-Type: {mime}\r\n\r\n").encode() + content + f"\r\n--{boundary}--\r\n".encode()
    return api("POST", "/upload", key, data=data, ctype=f"multipart/form-data; boundary={boundary}")


def read_media(path):
    """Bytes of a Postiz media file: from the uploads volume, otherwise over HTTP."""
    if "/uploads/" in path:
        local = os.path.join(UPLOADS, path.split("/uploads/", 1)[1])
        if os.path.exists(local):
            with open(local, "rb") as f:
                return f.read()
    with urllib.request.urlopen(urllib.request.Request(path, headers={"User-Agent": "postiz-stories"}), timeout=120) as r:
        return r.read()


def story_canvas(raw):
    """9:16 story image. None when the image already is (about) 9:16 and can be used as it is."""
    im = Image.open(io.BytesIO(raw)).convert("RGB")
    w, h = im.size
    if abs(w / h - W / H) < 0.02:
        return None
    k = max(W / w, H / h)
    bg = im.resize((max(W, round(w * k)), max(H, round(h * k))), Image.LANCZOS)
    left, top = (bg.width - W) // 2, (bg.height - H) // 2
    bg = bg.crop((left, top, left + W, top + H)).filter(ImageFilter.GaussianBlur(48))
    bg = ImageEnhance.Brightness(bg).enhance(0.82)
    k = min(W / w, H / h)
    fg = im.resize((round(w * k), round(h * k)), Image.LANCZOS)
    bg.paste(fg, ((W - fg.width) // 2, (H - fg.height) // 2))
    out = io.BytesIO()
    bg.save(out, "JPEG", quality=90, optimize=True)
    return out.getvalue()


def make_story(row):
    pid, integration, prov, channel, org, key, image_json, _ = row
    media = [m for m in json.loads(image_json or "[]") if m.get("path")]
    if not media:
        return "skip", "text only"
    first = media[0]
    path = first["path"].split("?")[0].lower()
    if path.endswith(VIDEO_EXT):
        item, kind = {"id": first["id"], "path": first["path"]}, "video"
    else:
        canvas = story_canvas(read_media(first["path"]))
        if canvas is None:
            item, kind = {"id": first["id"], "path": first["path"]}, "image 9:16"
        else:
            kind = "image on 9:16 canvas"
            if DRY:
                item = {"id": "dry", "path": "dry"}
            else:
                up = upload(key, f"story-{pid}.jpg", canvas, "image/jpeg")
                item = {"id": up["id"], "path": up["path"]}
    settings = ({"__type": "instagram", "post_type": "story", "collaborators": []} if prov == "instagram"
                else {"__type": "facebook", "post_type": "story"})
    if DRY:
        return "dry", kind
    body = {"type": "now", "date": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "shortLink": False, "tags": [],
            "posts": [{"integration": {"id": integration}, "value": [{"content": "", "image": [item]}],
                       "settings": settings}]}
    res = api("POST", "/posts", key, body)
    return "ok", f"{kind}, story post {res[0]['postId']}"


def _norm(text):
    return re.sub(r"\W+", "", (text or "").lower())[:60]


def heal_false_errors(conn, state):
    """Instagram post marked ERROR "blocked your request" but really published -> PUBLISHED + releaseURL."""
    with conn.cursor() as cur:
        cur.execute('''select p.id, p.content, p."publishDate", split_part(i.token, '___', 1), i."internalId", i.name
                       from "Post" p join "Integration" i on i.id = p."integrationId"
                       where p."deletedAt" is null and p."parentPostId" is null and p.state = 'ERROR'
                         and i."deletedAt" is null and i."providerIdentifier" = 'instagram'
                         and p.error like '%%blocked your request%%'
                         and p."publishDate" >= (now() at time zone 'utc') - make_interval(hours => %s)''', (HEAL_HOURS,))
        rows = cur.fetchall()
    media_cache = {}
    for pid, content, when, token, igid, channel in rows:
        try:
            if igid not in media_cache:
                q = urllib.parse.urlencode({"fields": "id,caption,timestamp,permalink", "limit": 30, "access_token": token})
                with urllib.request.urlopen(f"{GRAPH}/{igid}/media?{q}", timeout=30) as r:
                    media_cache[igid] = json.load(r).get("data", [])
            want = _norm(content)
            hit = None
            for m in media_cache[igid]:
                ts = dt.datetime.strptime(m["timestamp"][:19], "%Y-%m-%dT%H:%M:%S")
                if abs((ts - when).total_seconds()) <= 20 * 60 and want and _norm(m.get("caption")).startswith(want[:40]):
                    hit = m
                    break
        except urllib.error.HTTPError as e:
            log("HEAL ERROR", channel, pid, "- HTTP", e.code, TOKEN_RE.sub("***", e.read()[:200].decode("utf-8", "replace")))
            continue
        except Exception as e:
            log("HEAL ERROR", channel, pid, "-", type(e).__name__, TOKEN_RE.sub("***", str(e)[:200]))
            continue
        if not hit:
            log("HEAL NONE", channel, pid, "- not on the profile, stays ERROR")
            continue
        if DRY:
            log("HEAL DRY", channel, pid, "->", hit["permalink"])
            continue
        with conn.cursor() as cur:
            cur.execute('''update "Post" set state = 'PUBLISHED', "releaseURL" = %s, "releaseId" = %s, error = null
                           where id = %s and state = 'ERROR' ''', (hit["permalink"], hit["id"], pid))
        conn.commit()
        log("HEAL OK", channel, pid, "->", hit["permalink"])
        if (dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) - when).total_seconds() > STORY_MAX_AGE_H * 3600:
            state["posts"][pid] = {"result": "skip", "info": "healed late, no story", "tries": 0,
                                   "at": time.strftime("%Y-%m-%d %H:%M:%S")}
            save_state(state)


def tick(state):
    start = state["start"]
    with psycopg.connect(DB, connect_timeout=10) as conn:
        heal_false_errors(conn, state)
        with conn.cursor() as cur:
            rows = candidates(cur, start)
    for row in rows:
        pid, prov, channel, org = row[0], row[2], row[3], row[4]
        done = state["posts"].get(pid, {})
        if done.get("result") in ("ok", "skip") or done.get("tries", 0) >= MAX_TRIES:
            continue
        label = f"{org} | {prov} | {channel} | post {pid}"
        try:
            result, info = make_story(row)
        except urllib.error.HTTPError as e:
            result, info = "error", f"HTTP {e.code}: {e.read()[:200]!r}"
        except Exception as e:  # never crash the loop; retry next time
            result, info = "error", f"{type(e).__name__}: {str(e)[:200]}"
        log(result.upper(), label, "-", info)
        if result != "dry":
            state["posts"][pid] = {"result": result, "info": info, "tries": done.get("tries", 0) + 1,
                                   "at": time.strftime("%Y-%m-%d %H:%M:%S")}
            save_state(state)


def main():
    state = load_state()
    if not state.get("start"):
        # first run: mirror only what is published from now on, never the history
        state = {"start": os.environ.get("START") or dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
                 "posts": {}}
        save_state(state)
    state.setdefault("posts", {})
    log(f"stories mirror: start {state['start']} UTC, skip orgs {sorted(SKIP)}, every {POLL}s{' (dry run)' if DRY else ''}")
    while True:
        try:
            tick(state)
        except Exception as e:
            log("tick failed:", type(e).__name__, str(e)[:200])
        if ONCE:
            return
        time.sleep(POLL)


if __name__ == "__main__":
    main()
