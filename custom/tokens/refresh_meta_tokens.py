"""Keep Facebook / Instagram (Facebook Business) channels working from ONE login.

Meta invalidates every token of a user at once (password change, security reset:
error 190 / subcode 460). Postiz then needs a manual reconnect per channel. This
script takes the best valid user login stored in the database (the second half of
an Instagram channel token, or the refreshToken of any Meta channel - so ONE channel
reconnected in the UI is enough), asks Meta for fresh Page tokens and writes them
to every dead channel.

Run ON THE SERVER (it talks to the postiz-postgres container):
    ssh businka-prod 'python3 - --dry-run' < custom/tokens/refresh_meta_tokens.py
    ssh businka-prod 'python3 - --apply'   < custom/tokens/refresh_meta_tokens.py
The hourly watchdog (/opt/postiz/hlidac-tokenu.sh) runs it with
    --apply --skip-org Gutiva,GET24 --renew-before-days 14 --extend-days 14

Options:
  --apply                  write changes (otherwise a dry run)
  --skip-org A,B           leave channels of these organizations untouched
  --renew-before-days N    also re-issue Page tokens whose Facebook data access ends
                           within N days, when the stored login reaches further
  --extend-days N          Facebook Page tokens do not expire, but Postiz forces a
                           reconnect at "tokenExpiration" (59 days after login). Push it
                           30 days forward for working channels closer than N days.

Machine-readable lines for the watchdog:
  WARN data-access <YYYY-MM-DD>   the newest login itself loses data access within N days
  WARN no-login                   channels are dead and no valid login is stored
Tokens are never printed. Token changes are backed up first to
/opt/postiz/backups/tokens-<time>.json (chmod 600).
"""
import datetime as dt, json, os, re, subprocess, sys, time, urllib.error, urllib.parse, urllib.request

GRAPH = "https://graph.facebook.com/v21.0/"
APPLY = "--apply" in sys.argv
ENV_FILE = "/opt/postiz/deploy/.env"
SAFE = re.compile(r"^[A-Za-z0-9_]+$")


def arg(name, default=""):
    return sys.argv[sys.argv.index(name) + 1] if name in sys.argv else default


SKIP = {o for o in arg("--skip-org").split(",") if o}
RENEW_DAYS = int(arg("--renew-before-days", "0"))
EXTEND_DAYS = int(arg("--extend-days", "0"))
NOW = time.time()


def sh(cmd):
    return subprocess.check_output(cmd, shell=True, text=True).strip()


U = sh("docker exec postiz-postgres printenv POSTGRES_USER")
D = sh("docker exec postiz-postgres printenv POSTGRES_DB")


def env(key):
    try:
        for line in open(ENV_FILE, encoding="utf-8"):
            if line.startswith(key + "="):
                return line.split("=", 1)[1].strip().strip('"')
    except OSError:
        pass
    return ""


APP_TOKEN = env("FACEBOOK_APP_ID") + "|" + env("FACEBOOK_APP_SECRET")


def psql(sql):
    out = subprocess.run(["docker", "exec", "-i", "postiz-postgres", "psql", "-U", U, "-d", D,
                          "-At", "-F", "\t", "-v", "ON_ERROR_STOP=1"],
                         input=sql, text=True, capture_output=True)
    if out.returncode:
        sys.exit("psql failed: " + out.stderr[:300])
    return [l.split("\t") for l in out.stdout.splitlines() if l]


def graph(path, token, **params):
    params["access_token"] = token
    try:
        with urllib.request.urlopen(GRAPH + path + "?" + urllib.parse.urlencode(params), timeout=20) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        try:
            return {"error": json.load(e).get("error", {})}
        except Exception:
            return {"error": {"code": e.code}}
    except Exception as e:  # network trouble: treat as unknown, never as "dead"
        return {"error": {"code": "network", "message": type(e).__name__}}


def alive(token, internal_id):
    return "id" in graph(internal_id, token, fields="id")


def debug(token):
    """is_valid / type / data_access_expires_at of a token (needs the app id + secret)."""
    if APP_TOKEN == "|":
        return {}
    return graph("debug_token", APP_TOKEN, input_token=token).get("data", {}) or {}


def day(ts):
    return dt.datetime.fromtimestamp(ts).strftime("%Y-%m-%d")


rows = psql('''select i.id, o.name, i."providerIdentifier", i.name, i."internalId", i.token,
                      coalesce(i."refreshToken", ''), coalesce(i."tokenExpiration"::text, ''),
                      i."refreshNeeded", coalesce(extract(epoch from i."tokenExpiration")::bigint, 0)
               from "Integration" i join "Organization" o on o.id = i."organizationId"
               where i."deletedAt" is null and i."providerIdentifier" in ('facebook', 'instagram')
               order by i."updatedAt" desc;''')
rows = [r for r in rows if r[1] not in SKIP]
for org in sorted(SKIP):
    print(f"skip     organization {org}")

# best stored login: valid USER token with the furthest data access
seen, best = set(), None
for r in rows:
    cands = []
    if r[2] == "instagram" and "___" in r[5]:
        cands.append(r[5].split("___")[1])
    if r[6]:
        cands.append(r[6])
    for cand in cands:
        if cand in seen or not SAFE.match(cand):
            continue
        seen.add(cand)
        if "id" not in graph("me", cand, fields="id"):
            continue
        info = debug(cand)
        reach = int(info.get("data_access_expires_at") or 0)
        if best is None or reach > best[2]:
            best = (cand, r[3], reach)
user_token = best[0] if best else None
if best:
    print("login taken from channel:", best[1], f"(data access until {day(best[2])})" if best[2] else "")

pages, by_ig = {}, {}
if user_token:
    FIELDS = "id,name,access_token,instagram_business_account"

    def collect(path):
        for p in graph(path, user_token, fields=FIELDS, limit=100).get("data", []):
            pages.setdefault(p["id"], p)

    collect("me/accounts")
    for b in graph("me/businesses", user_token, limit=100).get("data", []):
        collect(b["id"] + "/owned_pages")
        collect(b["id"] + "/client_pages")
    by_ig = {p["instagram_business_account"]["id"]: p for p in pages.values()
             if p.get("instagram_business_account")}

updates, backup, missing, extend, dead = [], [], [], [], 0
for iid, org, prov, name, internal, token, rtoken, exp, need, exp_epoch in rows:
    label = f"{org} | {prov} | {name[:30]}"
    current = token.split("___")[0]
    ok = need == "f" and alive(current, internal)
    renew = False
    if ok and RENEW_DAYS and best and best[2]:
        reach = int(debug(current).get("data_access_expires_at") or 0)
        renew = bool(reach) and reach < NOW + RENEW_DAYS * 86400 and best[2] > reach + 86400
    if ok and not renew:
        if EXTEND_DAYS and int(exp_epoch or 0) and int(exp_epoch) < NOW + EXTEND_DAYS * 86400:
            extend.append(iid)
            print(f"extend   {label}  (Postiz expiry {exp[:10]} -> +30 days)")
        else:
            print(f"ok       {label}")
        continue
    if not ok:
        dead += 1
    page = pages.get(internal) if prov == "facebook" else by_ig.get(internal)
    page_token = (page or {}).get("access_token") or (
        graph(page["id"], user_token, fields="access_token").get("access_token") if page else None)
    if not page_token:
        missing.append(label)
        print(f"MISSING  {label}  (" + ("no valid login stored" if not user_token
                                         else "this login does not manage the page") + ")")
        continue
    new_token = page_token if prov == "facebook" else page_token + "___" + user_token
    if not (SAFE.match(new_token) and alive(page_token, internal)):
        missing.append(label)
        print(f"BAD      {label}  (new token does not work)")
        continue
    print(f"{'renew' if renew else 'repair'}   {label}")
    backup.append(dict(id=iid, token=token, refreshToken=rtoken, tokenExpiration=exp, refreshNeeded=need))
    updates.append((iid, new_token))

if dead and not user_token:
    print("WARN no-login")
if best and best[2] and RENEW_DAYS and best[2] < NOW + RENEW_DAYS * 86400:
    print(f"WARN data-access {day(best[2])}")

print(f"\n{len(updates)} to repair, {len(extend)} to extend, {len(missing)} not covered")
if not APPLY or not (updates or extend):
    print("dry run - nothing written" if not APPLY else "nothing to do")
    sys.exit(1 if missing else 0)

sql = "begin;\n"
if updates:
    path = f"/opt/postiz/backups/tokens-{time.strftime('%Y%m%d-%H%M%S')}.json"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(backup, f)
    print("old values saved to", path)
    for iid, tok in updates:
        assert SAFE.match(iid) and SAFE.match(tok) and SAFE.match(user_token)
        sql += (f'''update "Integration" set token = '{tok}', "refreshToken" = '{user_token}', '''
                f'''"tokenExpiration" = now() + interval '59 days', "refreshNeeded" = false, '''
                f'''"updatedAt" = now() where id = '{iid}';\n''')
for iid in extend:
    assert SAFE.match(iid)
    sql += f'''update "Integration" set "tokenExpiration" = now() + interval '30 days' where id = '{iid}';\n'''
sql += "commit;\n"
psql(sql)

bad = 0
for iid, _org, prov, name, internal, *_ in rows:
    if iid not in {u[0] for u in updates}:
        continue
    tok = psql(f'''select token from "Integration" where id = '{iid}';''')[0][0].split("___")[0]
    if not alive(tok, internal):
        bad += 1
        print("STILL DEAD:", prov, name[:30])
print("verified: repaired channels answer" if not bad else f"{bad} channels still dead")
sys.exit(1 if bad or missing else 0)
