#!/usr/bin/env python3
"""The Shiva Bowl site engine.

Commands
  auth-url                     print the Yahoo sign-in link
  exchange CODE TOKEN_FILE     trade the code from Yahoo for a saved refresh token
  update TOKEN_FILE            pull every season from Yahoo, rebuild data/site.json, write AI posts
  build                        rebuild data/site.json from the saved seasons only (no Yahoo)

Only the Python standard library is used, so GitHub Actions needs no installs.
"""
import base64, json, os, re, sys, time
import urllib.error, urllib.parse, urllib.request
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
SEASONS = os.path.join(DATA, "seasons")
ET = ZoneInfo("America/New_York")
API = "https://fantasysports.yahooapis.com/fantasy/v2/"
AUTH = "https://api.login.yahoo.com/oauth2/"
REDIRECT = os.environ.get("YAHOO_REDIRECT_URI") or "https://localhost:8080"
NAME_MATCH = (os.environ.get("LEAGUE_NAME_MATCH") or "shiva").lower()
LEAGUE_ID = (os.environ.get("YAHOO_LEAGUE_ID") or "").strip()
MODEL = os.environ.get("CLAUDE_MODEL") or "claude-sonnet-5-5"
IMAGE_MODEL = os.environ.get("IMAGE_MODEL") or "gpt-image-1"
PHOTOS = os.environ.get("PHOTO_DIR") or os.path.join(ROOT, "photos_plain")
IMAGES = os.path.join(DATA, "images")
MAX_POSTS_PER_RUN = 8


# ---------- small helpers ----------

def load(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
        f.write("\n")


def num(v):
    try:
        return round(float(v), 2)
    except (TypeError, ValueError):
        return None


def inum(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def summary(text):
    """Write to the GitHub Actions run page, if we are in one."""
    print(text)
    p = os.environ.get("GITHUB_STEP_SUMMARY")
    if p:
        with open(p, "a", encoding="utf-8") as f:
            f.write(text + "\n")


# ---------- Yahoo sign-in ----------

def basic_auth():
    cid = os.environ["YAHOO_CLIENT_ID"].strip()
    sec = os.environ["YAHOO_CLIENT_SECRET"].strip()
    return "Basic " + base64.b64encode(f"{cid}:{sec}".encode()).decode()


def token_call(fields):
    cid = os.environ.get("YAHOO_CLIENT_ID", "").strip()
    sec = os.environ.get("YAHOO_CLIENT_SECRET", "").strip()
    # safe hints for setup problems: lengths and shapes only, never the values
    print(f"Yahoo app check: Client ID {len(cid)} characters, starts with dj0y: {cid.startswith('dj0y')}; "
          f"Client Secret {len(sec)} characters, letters/numbers only: {sec.isalnum()}")
    # Yahoo accepts the app's codes in the header; some accounts also need them in the body
    body = urllib.parse.urlencode({**fields, "redirect_uri": REDIRECT, "client_id": cid, "client_secret": sec}).encode()
    req = urllib.request.Request(AUTH + "get_token", data=body, headers={
        "Authorization": basic_auth(),
        "Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        sys.exit(f"Yahoo sign-in failed ({e.code}): {e.read().decode(errors='replace')[:300]}")


def cmd_auth_url():
    q = urllib.parse.urlencode({"client_id": os.environ["YAHOO_CLIENT_ID"].strip(),
                                "redirect_uri": REDIRECT, "response_type": "code", "language": "en-us"})
    summary("## Step 1 of 2: sign in to Yahoo\n\nOpen this link, sign in with the Yahoo account that is in "
            "The Shiva Bowl, and press Agree:\n\n" + AUTH + "request_auth?" + q +
            "\n\nYour browser then lands on a page that won't load (that's expected). Copy the address from the "
            "address bar, run **Connect Yahoo** again and paste it into the code box.")


def cmd_exchange(code, out):
    code = code.strip()
    if "code=" in code:
        code = urllib.parse.parse_qs(urllib.parse.urlparse(code).query).get("code", [code])[0]
    t = token_call({"grant_type": "authorization_code", "code": code})
    save(out, {"refresh_token": t["refresh_token"]})
    summary("## Yahoo connected\n\nThe sign-in is saved (encrypted) in the repo. Now run **Update Shiva Bowl**.")


class Yahoo:
    def check(self):
        """On a 403, try a few Yahoo addresses and report what each says, to show where the block is."""
        tests = [("fantasy JSON", API + "game/nfl?format=json"), ("fantasy XML", API + "game/nfl"),
                 ("fantasy user", API + "users;use_login=1?format=json"),
                 ("Yahoo profile", "https://api.login.yahoo.com/openid/v1/userinfo")]
        for name, url in tests:
            req = urllib.request.Request(url, headers={"Authorization": "Bearer " + self.access})
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    print(f"Yahoo check, {name}: OK {r.status}")
            except urllib.error.HTTPError as e:
                body = e.read().decode(errors="replace")
                m = re.search(r'"description"\s*:\s*"([^"]*)"|<description>([^<]*)', body)
                print(f"Yahoo check, {name}: {e.code} {((m.group(1) or m.group(2)) if m else body[:120]).strip()}")
            except Exception as e:
                print(f"Yahoo check, {name}: {type(e).__name__}")

    def __init__(self, token_path):
        self.path = token_path
        tok = load(token_path, {})
        if not tok.get("refresh_token"):
            sys.exit("No Yahoo sign-in yet. Run the Connect Yahoo workflow first.")
        t = token_call({"grant_type": "refresh_token", "refresh_token": tok["refresh_token"]})
        self.access = t["access_token"]
        # what Yahoo granted (names and scope only, never the token itself)
        print(f"Yahoo token check: fields {sorted(t)}; scope {t.get('scope', '(not listed)')!r}; "
              f"access token {len(self.access)} characters")
        if t.get("refresh_token") and t["refresh_token"] != tok["refresh_token"]:
            save(token_path, {"refresh_token": t["refresh_token"]})
            open(token_path + ".rotated", "w").close()
        self.calls = 0

    def get(self, path):
        url = API + path + ("&" if "?" in path else "?") + "format=json"
        for attempt in range(5):
            req = urllib.request.Request(url, headers={"Authorization": "Bearer " + self.access})
            try:
                with urllib.request.urlopen(req, timeout=40) as r:
                    self.calls += 1
                    time.sleep(0.25)
                    return json.load(r)["fantasy_content"]
            except urllib.error.HTTPError as e:
                if e.code in (429, 500, 502, 503, 504, 999) and attempt < 4:
                    time.sleep(3 * 2 ** attempt)
                    continue
                msg = e.read().decode(errors="replace")[:300]
                if e.code == 403:
                    self.check()
                raise SystemExit(f"Yahoo said {e.code} for {path}: {msg}")
            except urllib.error.URLError:
                if attempt < 4:
                    time.sleep(3 * 2 ** attempt)
                    continue
                raise


# ---------- Yahoo's nested JSON ----------

def flat(x):
    """Yahoo wraps fields in lists of one-key dicts; merge them into one dict."""
    out = {}
    if isinstance(x, list):
        for i in x:
            if isinstance(i, list):
                out.update(flat(i))
            elif isinstance(i, dict):
                out.update(i)
    elif isinstance(x, dict):
        out.update(x)
    return out


def coll(d, key):
    """Yahoo collections look like {"0": {key: ...}, "1": {...}, "count": n}."""
    if isinstance(d, list):
        for i in d:
            if isinstance(i, dict) and key in i:
                yield i[key]
            elif isinstance(i, dict):
                yield from coll(i, key)
        return
    if not isinstance(d, dict):
        return
    for k in sorted((k for k in d if str(k).isdigit()), key=int):
        v = d[k]
        if isinstance(v, dict) and key in v:
            yield v[key]


def league_parts(fc):
    lg = fc["league"]
    meta = lg[0] if isinstance(lg, list) else lg
    rest = {}
    if isinstance(lg, list):
        for part in lg[1:]:
            rest.update(part if isinstance(part, dict) else flat(part))
    return meta, rest


def first(v):
    return v[0] if isinstance(v, list) and v else v


def parse_team(t):
    f = flat(t)
    mgrs = []
    m = f.get("managers", [])
    items = list(coll(m, "manager")) if isinstance(m, dict) else [i.get("manager", i) for i in m if isinstance(i, dict)]
    for mm in items:
        mgrs.append({"guid": mm.get("guid", ""), "nickname": mm.get("nickname", "")})
    st = f.get("team_standings", {}) or {}
    ot = st.get("outcome_totals", {}) or {}
    return {"key": f.get("team_key"), "id": str(f.get("team_id")), "name": f.get("name", ""),
            "managers": mgrs,
            "w": inum(ot.get("wins")) or 0, "l": inum(ot.get("losses")) or 0, "t": inum(ot.get("ties")) or 0,
            "pf": num(st.get("points_for")), "pa": num(st.get("points_against")),
            "rank": inum(st.get("rank")), "seed": inum(st.get("playoff_seed")),
            "pts": num((f.get("team_points") or {}).get("total")),
            "proj": num((f.get("team_projected_points") or {}).get("total"))}


def parse_scoreboard(fc):
    _, rest = league_parts(fc)
    sb = rest.get("scoreboard", {})
    box = sb.get("0", sb) if isinstance(sb, dict) else first(sb)
    out = []
    for m in coll(box.get("matchups", {}), "matchup"):
        teams = (m.get("0") or {}).get("teams") or m.get("teams") or {}
        ts = [parse_team(t) for t in coll(teams, "team")]
        out.append({"week": inum(m.get("week")), "status": m.get("status", ""),
                    "playoffs": str(m.get("is_playoffs")) == "1",
                    "consolation": str(m.get("is_consolation")) == "1",
                    "tied": str(m.get("is_tied")) == "1",
                    "winner": m.get("winner_team_key", ""),
                    "teams": [{"key": t["key"], "pts": t["pts"], "proj": t["proj"]} for t in ts]})
    return out


# ---------- pulling seasons ----------

def discover(y):
    if LEAGUE_ID:
        gk = first(y.get("game/nfl")["game"])["game_key"]
        return f"{gk}.l.{LEAGUE_ID}"
    fc = y.get("users;use_login=1/games;game_codes=nfl/leagues")
    best = None
    for user in coll(fc["users"], "user"):
        for g in coll(flat(user).get("games", {}), "game"):
            for lg in coll(flat(g).get("leagues", {}), "league"):
                lm = flat(lg)
                if NAME_MATCH in lm.get("name", "").lower():
                    cand = (int(lm["season"]), lm["league_key"])
                    best = max(best, cand) if best else cand
    if not best:
        sys.exit(f"No Yahoo league with '{NAME_MATCH}' in its name was found for this account. "
                 "Set the YAHOO_LEAGUE_ID variable to the number in your league's Yahoo address.")
    return best[1]


def fetch_season(y, key, cached):
    meta, rest = league_parts(y.get(f"league/{key}/settings"))
    s = first(rest.get("settings", {})) or {}
    _, rest2 = league_parts(y.get(f"league/{key}/standings"))
    st = first(rest2.get("standings", {})) or {}
    teams = [parse_team(t) for t in coll(st.get("teams", {}), "team")]
    start, end = inum(meta.get("start_week")) or 1, inum(meta.get("end_week")) or 17
    cur = inum(meta.get("current_week")) or end
    finished = str(meta.get("is_finished")) == "1"
    last = end if finished else min(cur, end)
    old = (cached or {}).get("weeks", {})
    weeks = {}
    for w in range(start, last + 1):
        prev = old.get(str(w))
        done = prev and all(m["status"] == "postevent" for m in prev)
        if done and (finished or w <= last - 2):
            weeks[str(w)] = prev
        else:
            weeks[str(w)] = parse_scoreboard(y.get(f"league/{key}/scoreboard;week={w}"))
    renew = meta.get("renew") or ""
    slots = []
    for rp in s.get("roster_positions", []) or []:
        r = rp.get("roster_position", rp) if isinstance(rp, dict) else {}
        pos, n = r.get("position"), inum(r.get("count")) or 0
        if pos and pos not in INACTIVE:
            slots += [pos] * n
    return {"season": int(meta["season"]), "key": key, "name": meta.get("name", ""),
            "slots": slots, "draft_status": meta.get("draft_status", ""),
            "num_teams": inum(meta.get("num_teams")) or len(teams),
            "start_week": start, "end_week": end, "current_week": cur, "finished": finished,
            "playoff_start_week": inum(s.get("playoff_start_week")) or max(start, end - 2),
            "num_playoff_teams": inum(s.get("num_playoff_teams")) or 4,
            "prev_key": renew.replace("_", ".l.") if renew else "",
            "teams": teams, "weeks": weeks}


def cmd_update(token_path):
    os.makedirs(SEASONS, exist_ok=True)
    index = load(os.path.join(SEASONS, "index.json"), {})
    newest = max((load(os.path.join(SEASONS, f"{v}.json"), {}) for v in index.values()),
                 key=lambda s: s.get("season", 0), default={})
    now = datetime.now(ET)
    if newest.get("finished") and now.hour != 12 and os.environ.get("GITHUB_EVENT_NAME") == "schedule":
        print("Off-season: checking for the new season once a day at noon ET.")
        build()
        return
    y = Yahoo(token_path)
    key, seen = discover(y), set()
    while key and key not in seen:
        seen.add(key)
        path = os.path.join(SEASONS, f"{index[key]}.json") if key in index else None
        cached = load(path, None) if path else None
        if cached and cached.get("finished") and cached.get("teams"):
            season = cached
        else:
            season = fetch_season(y, key, cached)
            save(os.path.join(SEASONS, f"{season['season']}.json"), season)
            index[key] = season["season"]
            save(os.path.join(SEASONS, "index.json"), index)
            print(f"Pulled {season['season']} ({season['name']})")
        key = season.get("prev_key")
    newest_season = max((load(os.path.join(SEASONS, f"{v}.json"), {}) for v in index.values()),
                        key=lambda x: x.get("season", 0), default={})
    if newest_season and not newest_season.get("finished"):
        fetch_primetime(lambda: y, newest_season)
    for v in sorted(set(index.values())):
        sx = load(os.path.join(SEASONS, f"{v}.json"), None)
        if sx:
            fetch_draft(y, sx)
    if newest_season and not newest_season.get("finished"):
        fetch_bench(y, newest_season)
        fetch_trades(y, newest_season)
    print(f"Yahoo calls: {y.calls}")
    patch_link_preview()
    site = build()
    write_posts(site)
    made = royal_portrait(site)
    made = header_picture(site) or made
    if made:
        build()


# ---------- extra Yahoo data: bench lineups, trades, drafts ----------

INACTIVE = {"BN", "IR", "IR+", "NA"}
BENCH_DIR = os.path.join(DATA, "bench")
DRAFTS = os.path.join(DATA, "drafts")
TRADES = os.path.join(DATA, "trades.json")
FLEX_CODE = {"Q": "QB", "W": "WR", "R": "RB", "T": "TE"}


def player_info(pl):
    pf = flat(pl)
    ep = pf.get("eligible_positions", [])
    if isinstance(ep, dict):
        ep = ep.get("position", [])
        elig = [str(e) for e in (ep if isinstance(ep, list) else [ep])]
    else:
        elig = [e.get("position") for e in ep if isinstance(e, dict) and e.get("position")]
    return {"key": pf.get("player_key", ""), "name": (pf.get("name") or {}).get("full", ""),
            "pos": pf.get("display_position", ""), "nfl": str(pf.get("editorial_team_abbr", "")).upper(),
            "elig": elig, "slot": flat(pf.get("selected_position", [])).get("position", ""),
            "pts": num((pf.get("player_points") or {}).get("total"))}


def fits(p, slot):
    if slot in p["elig"]:
        return True
    return "/" in slot and any(FLEX_CODE.get(c) in p["elig"] for c in slot.split("/"))


def best_lineup(players, slots):
    """Best possible score from this roster: fill single-position slots first, then the flex slots."""
    pool = sorted([p for p in players if p["pts"] is not None], key=lambda p: -p["pts"])
    used, total = set(), 0.0
    for sl in sorted(slots, key=lambda x: x.count("/")):
        for p in pool:
            if p["key"] not in used and fits(p, sl):
                used.add(p["key"])
                total += p["pts"]
                break
    return round(total, 2)


def done_week(season):
    ws = [int(w) for w, ms in season["weeks"].items() if ms and all(m["status"] == "postevent" for m in ms)]
    return max(ws) if ws else None


def team_roster(y, team_key, week):
    fc = y.get(f"team/{team_key}/roster;week={week}/players/stats;type=week;week={week}")
    ros = flat(fc["team"]).get("roster", {})
    box = ros.get("0", ros) if isinstance(ros, dict) else first(ros)
    return [player_info(pl) for pl in coll(box.get("players", {}), "player")]


def fetch_bench(y, season, max_weeks=6):
    path = os.path.join(BENCH_DIR, f"{season['season']}.json")
    bench = load(path, {})
    slots = season.get("slots") or []
    if not slots:
        return
    todo = sorted((w for w, ms in season["weeks"].items() if w not in bench and ms and all(m["status"] == "postevent" for m in ms)), key=int)
    for w in todo[:max_weeks]:
        wk = {}
        for t in season["teams"]:
            players = team_roster(y, t["key"], w)
            actual = round(sum(p["pts"] or 0 for p in players if p["slot"] not in INACTIVE), 2)
            best = max(best_lineup(players, slots), actual)
            bn = [p for p in players if p["slot"] == "BN" and p["pts"] is not None]
            top = max(bn, key=lambda p: p["pts"]) if bn else None
            wk[t["key"]] = {"actual": actual, "optimal": best, "left": round(best - actual, 2),
                            "best_bench": {k: top[k] for k in ("name", "pos", "pts")} if top else None}
        bench[w] = wk
        save(path, bench)
        print(f"Bench points for week {w}")


def player_points(y, league_key, keys, stat):
    out = {}
    for i in range(0, len(keys), 25):
        _, rest = league_parts(y.get(f"league/{league_key}/players;player_keys={','.join(keys[i:i + 25])}/stats;{stat}"))
        for pl in coll(rest.get("players", {}), "player"):
            p = player_info(pl)
            out[p["key"]] = p
    return out


def fetch_trades(y, season):
    trades = load(TRADES, None)
    first_run = trades is None
    trades = trades or []
    have = {t["id"] for t in trades}
    _, rest = league_parts(y.get(f"league/{season['key']}/transactions;types=trade"))
    for tx in coll(rest.get("transactions", {}), "transaction"):
        meta = tx[0] if isinstance(tx, list) else tx
        if meta.get("status") != "successful" or meta.get("transaction_key") in have:
            continue
        part = tx[1].get("players", {}) if isinstance(tx, list) and len(tx) > 1 and isinstance(tx[1], dict) else {}
        moves = []
        for pl in coll(part, "player"):
            pf = flat(pl)
            td = first(pf.get("transaction_data", {})) or {}
            moves.append({"key": pf.get("player_key"), "name": (pf.get("name") or {}).get("full", ""),
                          "pos": pf.get("display_position", ""), "from": td.get("source_team_key"), "to": td.get("destination_team_key")})
        trades.append({"id": meta["transaction_key"], "season": season["season"], "time": inum(meta.get("timestamp")),
                       "week": season["current_week"], "moves": moves, "old": first_run, "check": None})
    # the follow-up: what each traded player has scored since, four weeks on (or at the end of the season)
    lw = done_week(season)
    for t in trades:
        if t["old"] or t["season"] != season["season"] or t.get("check") or not lw or lw < t["week"]:
            continue
        if lw - t["week"] < 3 and lw < season["end_week"]:
            continue
        pts = {}
        for w in range(t["week"], lw + 1):
            for k, p in player_points(y, season["key"], [m["key"] for m in t["moves"]], f"type=week;week={w}").items():
                pts[k] = round(pts.get(k, 0) + (p["pts"] or 0), 2)
        t["check"] = {"from_week": t["week"], "through": lw, "points": pts}
    save(TRADES, trades)


def fetch_draft(y, season):
    path = os.path.join(DRAFTS, f"{season['season']}.json")
    d = load(path, None)
    lw = done_week(season)
    if d and (d.get("final") or (not season["finished"] and d.get("through") == lw)):
        return
    if not d:
        _, rest = league_parts(y.get(f"league/{season['key']}/draftresults"))
        picks = [{"pick": inum(r.get("pick")), "round": inum(r.get("round")), "team": r.get("team_key"), "player": r["player_key"]}
                 for r in coll(rest.get("draft_results", {}), "draft_result") if r.get("player_key")]
        if not picks:
            return
        d = {"picks": sorted(picks, key=lambda p: p["pick"]), "drafted": datetime.now(timezone.utc).isoformat(timespec="minutes")}
    info = player_points(y, season["key"], [p["player"] for p in d["picks"]], "type=season")
    for p in d["picks"]:
        i = info.get(p["player"], {})
        p.update(name=i.get("name", p.get("name", "")), pos=i.get("pos", p.get("pos", "")), nfl=i.get("nfl", ""), pts=i.get("pts"))
    d["through"], d["final"] = lw, season["finished"]
    save(path, d)
    print(f"Draft {season['season']}: {len(d['picks'])} picks")


def patch_link_preview():
    """Point the link-preview image at this repo's GitHub Pages address, so group chats show the Shiva."""
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if "/" not in repo:
        return
    owner, name = repo.split("/", 1)
    base = f"https://{owner.lower()}.github.io/" + ("" if name.lower() == f"{owner.lower()}.github.io" else f"{name}/")
    path = os.path.join(ROOT, "index.html")
    html = open(path, encoding="utf-8").read()
    new = re.sub(r'<meta property="og:image" content="[^"]*">', f'<meta property="og:image" content="{base}og.png">', html)
    new = re.sub(r'<meta property="og:url" content="[^"]*">', f'<meta property="og:url" content="{base}">', new)
    if new != html:
        open(path, "w", encoding="utf-8").write(new)


# ---------- building the site data ----------

def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-") or "x"


def load_seasons():
    out = []
    for fn in os.listdir(SEASONS) if os.path.isdir(SEASONS) else []:
        if re.fullmatch(r"\d{4}\.json", fn):
            s = load(os.path.join(SEASONS, fn), None)
            if s and s.get("teams"):
                out.append(s)
    return sorted(out, key=lambda s: s["season"])


def people_rules():
    cfg = load(os.path.join(DATA, "people.json"), {})
    rules, info = {}, {}
    for p in cfg.get("people", []):
        if not p.get("name"):
            continue
        pid = "p-" + slug(p["name"])
        info[pid] = {"name": p["name"], "notes": p.get("notes", "")}
        for m in p.get("match", []):
            rules[norm(m)] = pid
    return rules, info


def norm(s):
    """Match keys ignore case, spaces and punctuation (Yahoo may use curly apostrophes)."""
    return re.sub(r"[^a-z0-9:]", "", str(s).lower())


def outcome(m, key):
    """+1 win, -1 loss, 0 tie, None not final."""
    if m["status"] != "postevent":
        return None
    if m["tied"]:
        return 0
    if m["winner"]:
        return 1 if m["winner"] == key else -1
    a, b = m["teams"][0], m["teams"][1]
    me, op = (a, b) if a["key"] == key else (b, a)
    if me["pts"] is None or op["pts"] is None:
        return None
    return (me["pts"] > op["pts"]) - (me["pts"] < op["pts"])


_BUILT = []


def build():
    seasons = load_seasons()
    _BUILT[:] = seasons
    rules, pinfo = people_rules()
    people, found = {}, {}

    newest = seasons[-1]["season"] if seasons else None

    def keys(season, team):
        mg = (team["managers"] or [{}])[0]
        guid, nick = mg.get("guid", ""), mg.get("nickname", "")
        ks = [f"{season}:{team['id']}", norm(guid)]
        if season == newest:  # names only match this season; older seasons follow the Yahoo account
            ks += [norm(nick), norm(team["name"])]
        return guid, [k for k in ks if k]

    gmap = {}
    for s in seasons:
        for t in s["teams"]:
            guid, ks = keys(s["season"], t)
            for k in ks:
                if k in rules and guid and guid not in ("--", "--hidden--"):
                    gmap.setdefault(guid, rules[k])

    def who(season, team):
        guid, ks = keys(season, team)
        if ks[0] in rules:
            return rules[ks[0]]
        if guid in gmap:
            return gmap[guid]
        for k in ks:
            if k in rules:
                return rules[k]
        if guid and guid not in ("--", "--hidden--"):
            return "g-" + guid
        return f"t-{season}-{team['id']}"

    for s in seasons:
        for t in s["teams"]:
            pid = who(s["season"], t)
            t["pid"] = pid
            nick = ((t["managers"] or [{}])[0]).get("nickname", "")
            f = found.setdefault(pid, {"guid": ((t["managers"] or [{}])[0]).get("guid", ""), "nicknames": [], "teams": []})
            if nick and nick not in f["nicknames"]:
                f["nicknames"].append(nick)
            f["teams"].append(f"{s['season']}: {t['name']} (match key {s['season']}:{t['id']})")
            p = people.setdefault(pid, {"id": pid, "name": None, "seasons": [], "titles": [], "runnerups": [],
                                        "sackos": [], "w": 0, "l": 0, "t": 0, "pf": 0.0, "playoffs": 0,
                                        "finishes": [], "teams": [], "h2h": {}, "best_week": None})
            if pid in pinfo:
                p["name"] = pinfo[pid]["name"]
            elif nick and not nick.startswith("--"):
                p["name"] = nick  # latest season wins, seasons are sorted
            p["name"] = p["name"] or t["name"]
            p["seasons"].append(s["season"])
            p["teams"].append({"season": s["season"], "name": t["name"]})

    def tm(s):
        return {t["key"]: t for t in s["teams"]}

    seasons_out, records = [], {"high": [], "low": [], "blowout": [], "closest": [], "season_pf": []}
    for s in seasons:
        teams, T = s["teams"], tm(s)
        final = s["finished"]
        reg = [t for t in teams]
        for t in teams:
            p = people[t["pid"]]
            p["w"] += t["w"]; p["l"] += t["l"]; p["t"] += t["t"]
            p["pf"] += t["pf"] or 0
            if t["seed"] and t["seed"] <= s["num_playoff_teams"]:
                p["playoffs"] += 1
            if final and t["rank"]:
                p["finishes"].append(t["rank"])
            if final and t["pf"] is not None:
                records["season_pf"].append({"pid": t["pid"], "team": t["name"], "season": s["season"], "pts": t["pf"]})
        by_rank = sorted([t for t in teams if t["rank"]], key=lambda t: t["rank"])
        champ = by_rank[0] if final and by_rank else None
        runner = by_rank[1] if final and len(by_rank) > 1 else None
        # the Sacko goes to last place in the regular season (no losers bracket), decided once the regular season ends
        reg_weeks = [w for w in s["weeks"] if int(w) < s["playoff_start_week"]]
        reg_done = final or (len(reg_weeks) >= s["playoff_start_week"] - s["start_week"] and
                             all(s["weeks"][w] and all(m["status"] == "postevent" for m in s["weeks"][w]) for w in reg_weeks))
        last_reg = max(teams, key=lambda t: (t["seed"] or 0, -t["w"], -(t["pf"] or 0))) if teams else None
        sacko = last_reg if reg_done else None
        if champ:
            people[champ["pid"]]["titles"].append(s["season"])
        if runner:
            people[runner["pid"]]["runnerups"].append(s["season"])
        if sacko:
            people[sacko["pid"]]["sackos"].append(s["season"])
        seeded = sorted(reg, key=lambda t: (t["seed"] or 99, -(t["w"]), -(t["pf"] or 0)))
        top_pf = max(reg, key=lambda t: t["pf"] or 0) if reg else None

        for wk, ms in s["weeks"].items():
            for m in ms:
                if len(m["teams"]) != 2 or m["status"] != "postevent":
                    continue
                a, b = m["teams"]
                if a["key"] not in T or b["key"] not in T or a["pts"] is None or b["pts"] is None:
                    continue
                for me, op in ((a, b), (b, a)):
                    pid = T[me["key"]]["pid"]
                    row = {"pid": pid, "team": T[me["key"]]["name"], "season": s["season"], "week": int(wk),
                           "pts": me["pts"], "playoffs": m["playoffs"]}
                    records["high"].append(row)
                    if me["pts"] > 0:
                        records["low"].append(row)
                    bw = people[pid]["best_week"]
                    if not bw or me["pts"] > bw["pts"]:
                        people[pid]["best_week"] = row
                    if not m["consolation"]:
                        o = outcome(m, me["key"])
                        opp = T[op["key"]]["pid"]
                        h = people[pid]["h2h"].setdefault(opp, [0, 0, 0])
                        if o == 1: h[0] += 1
                        elif o == -1: h[1] += 1
                        elif o == 0: h[2] += 1
                win, lose = (a, b) if a["pts"] >= b["pts"] else (b, a)
                margin = round(win["pts"] - lose["pts"], 2)
                g = {"win": T[win["key"]]["pid"], "lose": T[lose["key"]]["pid"], "wpts": win["pts"], "lpts": lose["pts"],
                     "margin": margin, "season": s["season"], "week": int(wk), "playoffs": m["playoffs"]}
                records["blowout"].append(g)
                if margin > 0:
                    records["closest"].append(g)

        def tref(t):
            return {"pid": t["pid"], "team": t["name"]} if t else None

        seasons_out.append({
            "season": s["season"], "name": s["name"], "finished": final, "num_teams": s["num_teams"],
            "champion": tref(champ), "runnerup": tref(runner), "sacko": tref(sacko),
            "regular_winner": tref(seeded[0]) if seeded and (final or s["current_week"] >= s["playoff_start_week"]) else None,
            "top_scorer": dict(tref(top_pf), pts=top_pf["pf"]) if top_pf and final else None,
            "teams": [{"pid": t["pid"], "team": t["name"], "w": t["w"], "l": t["l"], "t": t["t"], "pf": t["pf"],
                       "rank": t["rank"], "seed": t["seed"]} for t in sorted(teams, key=lambda t: t["rank"] or 99)]})

    records["high"] = sorted(records["high"], key=lambda r: -r["pts"])[:10]
    records["low"] = sorted(records["low"], key=lambda r: r["pts"])[:10]
    records["blowout"] = sorted(records["blowout"], key=lambda r: -r["margin"])[:10]
    records["closest"] = sorted(records["closest"], key=lambda r: r["margin"])[:10]
    records["season_pf"] = sorted(records["season_pf"], key=lambda r: -r["pts"])[:10]

    for p in people.values():
        p["pf"] = round(p["pf"], 2)
        p["avg_finish"] = round(sum(p["finishes"]) / len(p["finishes"]), 1) if p["finishes"] else None
        p["best_finish"] = min(p["finishes"]) if p["finishes"] else None

    done = [x for x in seasons_out if x["champion"]]
    royalty = None
    if done:
        last = done[-1]
        cur = seasons_out[-1]
        royalty = {"pid": last["champion"]["pid"], "team": last["champion"]["team"], "season": last["season"],
                   "fresh": last is cur,
                   "previous": done[-2]["champion"]["pid"] if len(done) > 1 else None,
                   "sacko": next((x["sacko"]["pid"] for x in reversed(seasons_out) if x["sacko"]), None)}
        port = f"data/images/throne-{last['season']}.jpg"
        royalty["portrait"] = port if os.path.exists(os.path.join(ROOT, port)) else None

    cur_s = seasons[-1] if seasons else None
    week = None
    if cur_s:
        T = tm(cur_s)
        wk = str(min(cur_s["current_week"], cur_s["end_week"]))
        ms = cur_s["weeks"].get(wk, [])
        week = {"week": int(wk), "matchups": [{
            "status": m["status"], "playoffs": m["playoffs"], "consolation": m["consolation"],
            "teams": [{"pid": T[x["key"]]["pid"], "team": T[x["key"]]["name"], "pts": x["pts"], "proj": x["proj"]}
                      for x in m["teams"] if x["key"] in T]} for m in ms]}

    site = {
        "sample": False,
        "league": {"name": cur_s["name"] if cur_s else "The Shiva Bowl",
                   "season": cur_s["season"] if cur_s else None,
                   "week": cur_s["current_week"] if cur_s else None,
                   "playoff_start_week": cur_s["playoff_start_week"] if cur_s else None,
                   "end_week": cur_s["end_week"] if cur_s else None,
                   "finished": cur_s["finished"] if cur_s else False,
                   "first_season": seasons[0]["season"] if seasons else None},
        "royalty": royalty, "week": week,
        "standings": seasons_out[-1]["teams"] if seasons_out else [],
        "seasons": list(reversed(seasons_out)),
        "people": sorted(people.values(), key=lambda p: (-len(p["titles"]), -(p["w"]), p["name"].lower())),
        "records": records,
    }
    roy_season = (royalty or {}).get("season", "league")
    hp = f"data/images/header-{roy_season}.jpg"
    site["header"] = hp if os.path.exists(os.path.join(ROOT, hp)) else None
    site["gotw"] = gotw_view(seasons)
    site["bench"] = bench_view(seasons)
    site["drafts"] = draft_view(seasons)
    site["money"] = money_view(seasons)
    if cur_s:
        site["league"]["preseason"] = all(m["status"] == "preevent" for ms in cur_s["weeks"].values() for m in ms)
        site["league"]["drafted"] = os.path.exists(os.path.join(DRAFTS, f"{cur_s['season']}.json"))
        site["league"].update(start_week=cur_s["start_week"], playoff_teams=cur_s["num_playoff_teams"],
                              num_teams=cur_s["num_teams"], slots=cur_s.get("slots") or [])
    site["primetime"] = primetime_view(seasons)
    path = os.path.join(DATA, "site.json")
    old = load(path, {})
    old.pop("updated", None)
    if old != site:
        site["updated"] = datetime.now(timezone.utc).isoformat(timespec="minutes")
        save(path, site)
        print("site.json updated")
    else:
        site["updated"] = load(path, {}).get("updated")
    save(os.path.join(DATA, "managers_found.json"), found)
    return site


def bench_view(seasons):
    if not seasons:
        return None
    s = seasons[-1]
    bench = load(os.path.join(BENCH_DIR, f"{s['season']}.json"), {})
    if not bench:
        return None
    T = {t["key"]: t for t in s["teams"]}
    weeks, total = [], {}
    for w in sorted(bench, key=int):
        rows = []
        for m in s["weeks"].get(w, []):
            if len(m["teams"]) != 2:
                continue
            for me, op in (m["teams"], m["teams"][::-1]):
                b = bench[w].get(me["key"])
                if not b or me["key"] not in T:
                    continue
                o = outcome(m, me["key"])
                rows.append({"pid": T[me["key"]]["pid"], "team": T[me["key"]]["name"], "left": b["left"], "actual": me["pts"],
                             "optimal": b["optimal"], "opp_pts": op["pts"], "best_bench": b["best_bench"],
                             "cost_win": o == -1 and op["pts"] is not None and b["optimal"] > op["pts"]})
                total[T[me["key"]]["pid"]] = round(total.get(T[me["key"]]["pid"], 0) + b["left"], 2)
        weeks.append({"week": int(w), "rows": sorted(rows, key=lambda r: -r["left"])})
    return {"season": s["season"], "weeks": list(reversed(weeks)),
            "season_total": sorted(({"pid": k, "left": v} for k, v in total.items()), key=lambda r: -r["left"])}


def draft_view(seasons):
    rows, classes, current = [], [], None
    for s in seasons:
        d = load(os.path.join(DRAFTS, f"{s['season']}.json"), None)
        if not d:
            continue
        T = {t["key"]: t for t in s["teams"]}
        picks = [dict(p, pid=T[p["team"]]["pid"], team_name=T[p["team"]]["name"], season=s["season"])
                 for p in d["picks"] if p["team"] in T]
        if s["finished"]:
            rows += picks
            by = {}
            for p in picks:
                by[p["pid"]] = round(by.get(p["pid"], 0) + (p["pts"] or 0), 2)
            if by:
                classes.append({"season": s["season"], "best": max(by.items(), key=lambda x: x[1]),
                                "worst": min(by.items(), key=lambda x: x[1])})
        if s is seasons[-1]:
            current = {"season": s["season"], "finished": s["finished"], "picks": picks}
    scored = [p for p in rows if p["pts"] is not None]
    keep = ("season", "round", "pick", "pid", "team_name", "name", "pos", "pts")
    trim = lambda ps: [{k: p[k] for k in keep} for p in ps]
    rounds = max((p["round"] for p in scored), default=15)
    return {"current": current,
            "busts": trim(sorted([p for p in scored if p["round"] <= 3], key=lambda p: p["pts"])[:10]),
            "steals": trim(sorted([p for p in scored if p["round"] >= max(8, rounds // 2)], key=lambda p: -p["pts"])[:10]),
            "classes": [{"season": c["season"], "best": {"pid": c["best"][0], "pts": c["best"][1]},
                         "worst": {"pid": c["worst"][0], "pts": c["worst"][1]}} for c in reversed(classes)]}


def money_view(seasons):
    cfg = load(os.path.join(DATA, "rules.json"), {})
    if not seasons:
        return None
    pay = cfg.get("payouts", {}) or {}
    since = cfg.get("money_since") or seasons[-1]["season"]
    rweeks = [str(w) for w in cfg.get("rivalry_weeks", [1, 7, 14])]
    all_time, out = {}, None
    for s in seasons:
        if s["season"] < since:
            continue
        T = {t["key"]: t for t in s["teams"]}
        earn, prizes, weekly, rivals = {}, [], [], []

        def give(label, amount, pids, detail, show=True):
            if show:
                prizes.append({"label": label, "amount": amount, "pids": pids, "detail": detail})
            if isinstance(amount, (int, float)) and pids:
                for p in pids:
                    earn[p] = round(earn.get(p, 0) + amount / len(pids), 2)

        reg = [w for w in sorted(s["weeks"], key=int) if int(w) < s["playoff_start_week"]]
        final = lambda w: s["weeks"].get(w) and all(m["status"] == "postevent" for m in s["weeks"][w])
        pf = {}
        for w in reg:
            if not final(w):
                continue
            sc = [(x["pts"], T[x["key"]]["pid"]) for m in s["weeks"][w] for x in m["teams"] if x["key"] in T and x["pts"] is not None]
            for v, p in sc:
                pf[p] = round(pf.get(p, 0) + v, 2)
            hi = max(v for v, _ in sc)
            who = [p for v, p in sc if v == hi]
            weekly.append({"week": int(w), "pts": hi, "pids": who})
            give(f"Week {w} high score", pay.get("weekly_high"), who, "", show=False)
        reg_done = reg and all(final(w) for w in reg)
        if reg_done:
            top = min(s["teams"], key=lambda t: t["seed"] or 99)
            give("Regular season champion", pay.get("regular_season_champ"), [top["pid"]], f"{top['w']}-{top['l']}")
            mx = max(pf.values())
            give("Most regular-season points", pay.get("most_points"), [p for p, v in pf.items() if v == mx], f"{mx:.2f}")
        # rivalries: the week-1 opponent, met again in each rivalry week
        if rweeks and s["weeks"].get(rweeks[0]):
            for m in s["weeks"][rweeks[0]]:
                pair = {x["key"] for x in m["teams"]}
                if len(pair) != 2 or not pair <= set(T):
                    continue
                a, b = sorted(pair)
                res = []
                for w in rweeks:
                    mm = next((x for x in s["weeks"].get(w, []) if {t["key"] for t in x["teams"]} == pair), None)
                    o = outcome(mm, a) if mm else None
                    res.append({"week": int(w), "winner": None if o in (None, 0) else (T[a]["pid"] if o == 1 else T[b]["pid"]),
                                "played": mm is not None and o is not None, "met": mm is not None or not s["weeks"].get(w)})
                wins = {T[a]["pid"]: sum(r["winner"] == T[a]["pid"] for r in res), T[b]["pid"]: sum(r["winner"] == T[b]["pid"] for r in res)}
                lead = max(wins, key=wins.get)
                done = all(r["played"] for r in res)
                status = "sweep" if wins[lead] == len(rweeks) else "won" if done and wins[lead] * 2 > len(rweeks) else \
                         "clinched" if wins[lead] * 2 > len(rweeks) else "open"
                if done and status in ("sweep", "won"):
                    give(f"Rivalry: {lead}", pay.get("rivalry_sweep" if status == "sweep" else "rivalry_2_wins"), [lead], "", show=False)
                rivals.append({"pids": [T[a]["pid"], T[b]["pid"]], "results": res, "wins": wins, "status": status, "leader": lead})
        if s["finished"]:
            ranked = sorted([t for t in s["teams"] if t["rank"]], key=lambda t: t["rank"])
            for i, (label, k) in enumerate((("Runner-up", "runner_up"), ("Third place", "third"))):
                if len(ranked) > i + 1:
                    give(label, pay.get(k), [ranked[i + 1]["pid"]], "")
            champ_amt = pay.get("champion")
            if champ_amt == "rest" and isinstance(cfg.get("buy_in"), (int, float)):
                champ_amt = round(cfg["buy_in"] * s["num_teams"] - sum(earn.values()), 2)
            give("Shiva champion", champ_amt, [ranked[0]["pid"]], "")
        for p, v in earn.items():
            all_time[p] = round(all_time.get(p, 0) + v, 2)
        out = {"season": s["season"], "earnings": sorted(({"pid": k, "total": v} for k, v in earn.items()), key=lambda r: -r["total"]),
               "prizes": prizes, "weekly": list(reversed(weekly)), "rivalries": rivals}
    return {"since": since, "buy_in": cfg.get("buy_in"), "payouts": pay, "rivalry_weeks": [int(w) for w in rweeks],
            "punishment": cfg.get("punishment", ""), "rules": cfg.get("rules", []), "current": out,
            "all_time": sorted(({"pid": k, "total": v} for k, v in all_time.items()), key=lambda r: -r["total"])}


def gotw_view(seasons):
    by = {x["season"]: x for x in seasons}
    rows = []
    for g in load(os.path.join(DATA, "gotw.json"), []):
        s = by.get(g["season"])
        if not s:
            continue
        T = {t["key"]: t for t in s["teams"]}
        m = next((m for m in s["weeks"].get(str(g["week"]), []) if {x["key"] for x in m["teams"]} == set(g["keys"])), None)
        if not m or any(k not in T for k in g["keys"]):
            continue
        sides = []
        for k, pj in zip(g["keys"], g["proj_at_pick"]):
            x = next(x for x in m["teams"] if x["key"] == k)
            sides.append({"pid": T[k]["pid"], "team": T[k]["name"], "pts": x["pts"], "proj": x["proj"], "proj_at_pick": pj,
                          "pick": k == g["pick"]})
        o = outcome(m, g["pick"])
        rows.append({"id": g["id"], "season": g["season"], "week": g["week"], "status": m["status"], "playoffs": g.get("playoffs"),
                     "sides": sides, "result": None if o is None else ("right" if o == 1 else "wrong" if o == -1 else "push")})
    if not rows:
        return None
    season = seasons[-1]["season"]
    mine = [r for r in rows if r["season"] == season]
    return {"current": mine[0] if mine else None, "history": rows,
            "record": [sum(r["result"] == "right" for r in mine), sum(r["result"] == "wrong" for r in mine)]}


def primetime_view(seasons):
    """Today's primetime and holiday NFL games that haven't finished, with who has players in them."""
    pt = load(os.path.join(DATA, "primetime.json"), {})
    today = datetime.now(ET).date().isoformat()
    if not seasons or pt.get("date") != today:
        return []
    T = {t["key"]: t for t in seasons[-1]["teams"]}
    out = []
    for g in pt.get("games", []):
        if g["state"] == "post":
            continue
        mgrs = []
        for key, players in pt.get("rosters", {}).items():
            mine = [p for p in players if p["team"] in (g["away"], g["home"])]
            if mine and key in T:
                mgrs.append({"pid": T[key]["pid"], "team": T[key]["name"],
                             "players": sorted(mine, key=lambda p: (not p["start"], p["pos"]))})
        mgrs.sort(key=lambda m: -sum(p["start"] for p in m["players"]))
        for m in mgrs:
            m["live"] = round(sum(p["pts"] or 0 for p in m["players"] if p["start"]), 2)
        out.append({k: g.get(k) for k in ("label", "kick", "away", "home", "away_name", "home_name", "state", "detail",
                                          "away_score", "home_score")} | {"managers": mgrs})
    return out


ESPN_FIX = {"WAS": "WSH", "JAC": "JAX"}


def holiday(d):
    if d.month == 11 and d.weekday() in (3, 4):
        thanks = 22 + (3 - datetime(d.year, 11, 1).weekday()) % 7  # 4th Thursday
        if d.day == thanks:
            return "Thanksgiving"
        if d.day == thanks + 1:
            return "Black Friday"
    return {(12, 24): "Christmas Eve", (12, 25): "Christmas Day", (12, 31): "New Year's Eve", (1, 1): "New Year's Day"}.get((d.month, d.day))


def fetch_primetime(get_yahoo, season):
    """Look up today's NFL games on ESPN's public scoreboard. On primetime or holiday days, pull every roster
    from Yahoo plus live fantasy points for the players in those games. Returns True if anything was written."""
    now = datetime.now(ET)
    url = "https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard?dates=" + now.strftime("%Y%m%d")
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "shiva-bowl-site"}), timeout=30) as r:
            events = json.load(r).get("events", [])
    except Exception as e:
        print(f"NFL schedule lookup failed: {e}")
        return False
    games = []
    for ev in events:
        kick = datetime.fromisoformat(ev["date"].replace("Z", "+00:00")).astimezone(ET)
        hol = holiday(kick.date())
        if kick.date() != now.date() or not (hol or kick.hour >= 19):
            continue
        comp = ev["competitions"][0]
        side = {c["homeAway"]: c["team"] for c in comp["competitors"]}
        label = hol or {3: "Thursday night", 5: "Saturday night", 6: "Sunday night", 0: "Monday night"}.get(kick.weekday(), "Primetime")
        games.append({"label": label, "kick": kick.isoformat(), "state": ev["status"]["type"]["state"],
                      "detail": ev["status"]["type"].get("shortDetail", ""),
                      "away_score": next((c.get("score") for c in comp["competitors"] if c["homeAway"] == "away"), None),
                      "home_score": next((c.get("score") for c in comp["competitors"] if c["homeAway"] == "home"), None),
                      "away": side["away"]["abbreviation"], "home": side["home"]["abbreviation"],
                      "away_name": side["away"].get("displayName", ""), "home_name": side["home"].get("displayName", "")})
    if not games:
        return False
    data = {"date": now.date().isoformat(), "games": games, "rosters": {}}
    live_teams = {t for g in games if g["state"] != "post" for t in (g["away"], g["home"])}
    if live_teams:
        y = get_yahoo()
        _, rest = league_parts(y.get(f"league/{season['key']}/teams/roster;week={season['current_week']}"))
        for t in coll(rest.get("teams", {}), "team"):
            f = flat(t)
            ros = f.get("roster", {})
            box = ros.get("0", ros) if isinstance(ros, dict) else first(ros)
            players = []
            for pl in coll(box.get("players", {}), "player"):
                pf = flat(pl)
                slot = flat(pf.get("selected_position", [])).get("position", "")
                abbr = str(pf.get("editorial_team_abbr", "")).upper()
                players.append({"key": pf.get("player_key", ""), "pts": None,
                                "name": (pf.get("name") or {}).get("full", ""), "pos": pf.get("display_position", ""),
                                "team": ESPN_FIX.get(abbr, abbr), "slot": slot, "start": slot not in ("BN", "IR", "IR+")})
            data["rosters"][f.get("team_key")] = players
        # live fantasy points for every rostered player in tonight's games, 25 per Yahoo call
        want = sorted({p["key"] for ps in data["rosters"].values() for p in ps if p["team"] in live_teams and p["key"]})
        pts = {}
        for i in range(0, len(want), 25):
            _, rest = league_parts(y.get(f"league/{season['key']}/players;player_keys={','.join(want[i:i + 25])}"
                                         f"/stats;type=week;week={season['current_week']}"))
            for pl in coll(rest.get("players", {}), "player"):
                pf = flat(pl)
                pts[pf.get("player_key")] = num((pf.get("player_points") or {}).get("total"))
        for ps in data["rosters"].values():
            for p in ps:
                p["pts"] = pts.get(p["key"])
    else:  # every game tonight is over: keep the last numbers, the boxes hide themselves
        data["rosters"] = load(os.path.join(DATA, "primetime.json"), {}).get("rosters", {})
    save(os.path.join(DATA, "primetime.json"), data)
    return True


def cmd_live(token_path):
    """Quick run every 10 minutes on game nights: primetime boxes only, no posts."""
    index = load(os.path.join(SEASONS, "index.json"), {})
    newest = max((load(os.path.join(SEASONS, f"{v}.json"), {}) for v in index.values()),
                 key=lambda x: x.get("season", 0), default={})
    if not newest or newest.get("finished"):
        return
    box = {}

    def get_yahoo():
        if "y" not in box:
            box["y"] = Yahoo(token_path)
        return box["y"]
    if fetch_primetime(get_yahoo, newest):
        build()


# ---------- AI posts ----------

STYLE = """You write posts for the website of The Shiva Bowl, a fantasy football league that has run for more than a decade.
The league is built around the FX comedy The League: the championship trophy is the Shiva, and last place in the regular season gets the Sacko
(there is no losers bracket). Eight teams make the playoffs, with no byes.
The managers are a tight group of friends who live to talk trash. Write like the funniest, meanest friend in the group chat:
sharp, specific, ruthless about fantasy decisions, never boring.

Rules:
- Use ONLY the facts and numbers in the data. Never invent trades, injuries, quotes, lineups, players or events.
- Call managers by the name given; team names exactly as given. Managers and team names change over the years; history belongs to the person.
- The reigning champion is royalty. Every mention gets a royal title (His/Her Majesty, the Keeper of the Shiva, etc.) and grovelling respect.
- The biggest losers of the week get roasted hard; the winners get their flowers.
- Some swearing is fine, the way friends talk, but no slurs, nothing sexual, and nothing about real-life health, family, money, jobs,
  looks or anything outside fantasy football unless it is in that manager's notes, and keep that light.
- Reference the spirit of the show (the Shiva, the Sacko, the trash talk) but don't quote lines of dialogue from it.
- Vary openings and jokes; check the recent post titles and don't repeat their angles.
Return only JSON: {"title": "...", "teaser": "two short sentences", "body": "paragraphs separated by blank lines"}.
When asked for a picture, also include "picture": {"people": ["up to 3 manager names from the data"], "scene": "one or two
sentences describing a funny, family-friendly illustrated scene of those managers that matches the post, e.g. the winner
celebrating while the loser suffers"}. The picture must not include text, real team logos, drinking games or anything crude."""

PIC_KINDS = {"wl", "decree", "sacko", "coronation", "sacko-final", "gotw", "bench", "power", "trade", "trade-check", "draft", "draft-retro"}
ART = ("A funny, vivid, high-detail illustration for a fantasy football league website called The Shiva Bowl. "
       "Bold editorial cartoon style with warm, dramatic lighting and rich color. The league trophy, the Shiva, is a tall gold "
       "cup with two handles on a dark wooden base; last place gets the Sacko, a battered brown bag. Keep it good-natured and "
       "family-friendly: no nudity, no violence, nothing crude. No text or words anywhere, no real team logos or brand marks; "
       "any jerseys are plain team colors. ")


def photos_for(name):
    if not os.path.isdir(PHOTOS):
        return []
    base = slug(name)
    return sorted(os.path.join(PHOTOS, f) for f in os.listdir(PHOTOS)
                  if re.fullmatch(re.escape(base) + r"(-\d+)?\.(jpg|jpeg|png)", f.lower()))


def openai_image(prompt, files, size):
    key = os.environ["OPENAI_API_KEY"].strip()
    common = {"model": IMAGE_MODEL, "prompt": prompt, "size": size, "quality": "medium",
              "output_format": "jpeg", "output_compression": "82", "n": "1"}
    if files:
        b = "----shiva" + os.urandom(8).hex()
        parts = [f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode() for k, v in common.items()]
        for f in files:
            ct = "image/png" if f.lower().endswith(".png") else "image/jpeg"
            with open(f, "rb") as fh:
                parts.append(f'--{b}\r\nContent-Disposition: form-data; name="image[]"; filename="{os.path.basename(f)}"\r\n'
                             f"Content-Type: {ct}\r\n\r\n".encode() + fh.read() + b"\r\n")
        parts.append(f"--{b}--\r\n".encode())
        req = urllib.request.Request("https://api.openai.com/v1/images/edits", data=b"".join(parts), headers={
            "Authorization": "Bearer " + key, "Content-Type": f"multipart/form-data; boundary={b}"})
    else:
        common["output_compression"] = 82
        common["n"] = 1
        req = urllib.request.Request("https://api.openai.com/v1/images/generations", data=json.dumps(common).encode(),
                                     headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=300) as r:
        return base64.b64decode(json.load(r)["data"][0]["b64_json"])


def make_picture(out_name, people, scene, size="1536x1024", most=3, per=2):
    """Returns the site path of the saved picture, or None."""
    if not os.environ.get("OPENAI_API_KEY"):
        return None
    files, who = [], []
    for name in people[:most]:
        fs = photos_for(name)[:per]
        if fs:
            n0 = len(files) + 1
            files += fs
            who.append(f"{name} is the person in reference image{'s' if len(fs) > 1 else ''} "
                       + " and ".join(str(n0 + i) for i in range(len(fs))))
    prompt = ART + "Scene: " + scene
    if who:
        prompt += " Use the reference photos for these people's faces and hair so friends recognize them: " + "; ".join(who) + "."
    try:
        data = openai_image(prompt, files, size)
    except Exception as e:
        print(f"Picture {out_name} failed: {e}")
        return None
    os.makedirs(IMAGES, exist_ok=True)
    with open(os.path.join(IMAGES, out_name), "wb") as f:
        f.write(data)
    print(f"Made picture {out_name}")
    return "data/images/" + out_name


def header_picture(site):
    """The whole league in one picture across the top of the site. Made once per reign: a new champion gets a new one."""
    roy = site.get("royalty") or {}
    out = f"header-{roy.get('season', 'league')}.jpg"
    if os.path.exists(os.path.join(IMAGES, out)):
        return False
    cfg = load(os.path.join(DATA, "people.json"), {})
    names = [p["name"] for p in cfg.get("people", []) if p.get("name") and photos_for(p["name"])]
    if len(names) < 2:
        return False
    king = next((p["name"] for p in site["people"] if p["id"] == roy.get("pid")), None)
    if king in names:
        names = [king] + [n for n in names if n != king]
        center = (f"{king}, the reigning champion, sits in the center on a carved wooden throne wearing a crown and holding the "
                  "gold Shiva trophy; ")
        rest = names[1:]
    else:
        center, rest = "the gold Shiva trophy stands on a pedestal in the center under a spotlight; ", names
    scene = ("A wide group portrait of all the managers of The Shiva Bowl fantasy football league in an old wood-paneled trophy room "
             "with brass trophy cases, warm spotlights and dark walnut walls. " + center +
             "the others stand around and behind, some bowing, some smirking, some with arms crossed: " + ", ".join(rest) + ". "
             "Every face clearly visible and recognizable. Keep the left third of the picture darker and calmer, with no faces there, "
             "so a title can sit on top of it.")
    return bool(make_picture(out, names, scene, size="1536x1024", most=16, per=1))


def royal_portrait(site):
    roy = site.get("royalty") or {}
    if not roy or roy.get("portrait"):
        return False
    name = next((p["name"] for p in site["people"] if p["id"] == roy["pid"]), None)
    if not name or not photos_for(name):
        return False
    return bool(make_picture(f"throne-{roy['season']}.jpg", [name],
        f"A grand royal portrait of {name}, the reigning Shiva Bowl champion of {roy['season']}, seated on a golden throne "
        "in a red velvet robe and a jeweled crown, cradling the gold Shiva trophy, with tiny bowing subjects at the foot of the throne.",
        size="1024x1024"))

KINDS = {
    "wl": ("Winners & losers", 1000, "Week {week} winners and losers. Rank the week's biggest winners and biggest losers using the stats: "
           "high score, low score, blowout, luckiest win, unluckiest loss, best and worst vs projection. Short punchy sections."),
    "decree": ("Royal decree", 500, "A royal decree issued by the court of the reigning Shiva holder about week {week}, "
               "written in mock-formal royal language. Praise the monarch, address their result this week, and issue one ruling or warning to a peasant from the results."),
    "sacko": ("Sacko watch", 500, "Sacko watch after week {week}: the race to the bottom. Last place when the regular season ends takes the Sacko, with no losers bracket to escape through. Focus on the last-place manager and whoever is close to them."),
    "coronation": ("Coronation", 1000, "The {season} season is over. Crown the new Shiva champion like royalty: their path through the season, "
                   "their place in league history (titles, past finishes) and the end of the previous reign."),
    "sacko-final": ("The Sacko", 700, "The {season} regular season is over and the Sacko goes to last place. Ceremonially hand it to its new owner with all the shame it deserves, "
                    "using their season numbers and any past Sacko history."),
    "gotw": ("Shiva's game of the week", 800, "Week {week} Game of the Week, written in the voice of the Shiva itself: the league's "
             "sacred gold trophy, which has watched every season and every champion. Yahoo projects this as the week's closest matchup. "
             "Preview it using the Yahoo projections, both managers' records, their head-to-head history and their past titles and Sackos, "
             "then pick a winner and stand by it. State the pick plainly in the last paragraph."),
    "bench": ("Points left on the bench", 500, "Week {week} points left on the bench: who started the wrong guys. Lead with anyone whose "
              "best possible lineup would have beaten their opponent (cost_win), then the biggest totals left on the bench and the best "
              "bench performances, then the season leaderboard of shame."),
    "power": ("Power rankings", 700, "Week {week} power rankings of every manager, from best to worst, judged on record, points, "
              "recent form and the eye test. Say who moved up or down since the previous ranking if there was one. A line or two per manager."),
    "trade": ("Trade autopsy", 500, "A trade just went through. Break it down: who gave up what, who won it on paper, who got fleeced, "
              "and what it says about both managers' trading history and season."),
    "trade-check": ("Trade autopsy: the verdict", 500, "Weeks after this trade, look at what every player in it has scored since "
                    "(points_since) and declare who actually won the trade. Revisit what the first autopsy would have expected."),
    "draft-retro": ("Draft, in hindsight", 1500, "Look back at the {season} Shiva Bowl draft now that the whole season is known. Grade every "
                    "manager's draft (A to F) on what their picks actually scored and where they finished: their best steal, their worst bust, "
                    "and whether the draft explains who won the Shiva and who got the Sacko that year. Use the draft_retro data for that season; "
                    "the standings and weekly data elsewhere describe the current season, not that one."),
    "draft": ("Draft day", 1500, "The {season} Shiva Bowl draft is done. Grade every manager's draft (A to F) with their best pick, "
              "their worst reach and a prediction, using the picks by round. Bring up each manager's past draft busts where the data has them."),
}


def week_stats(site, s, wk):
    names = {p["id"]: p["name"] for p in site["people"]}
    T = {t["key"]: t for t in s["teams"]}
    games, rows = [], []
    for m in s["weeks"].get(str(wk), []):
        if len(m["teams"]) != 2:
            continue
        a, b = m["teams"]
        if a["key"] not in T or b["key"] not in T:
            continue
        g = []
        for me, op in ((a, b), (b, a)):
            r = {"manager": names[T[me["key"]]["pid"]], "team": T[me["key"]]["name"], "pts": me["pts"], "proj": me["proj"],
                 "opponent": names[T[op["key"]]["pid"]], "opp_pts": op["pts"], "result": {1: "W", -1: "L", 0: "T"}.get(outcome(m, me["key"]))}
            g.append(r); rows.append(r)
        games.append({"playoffs": m["playoffs"], "consolation": m["consolation"], "sides": g})
    scored = [r for r in rows if r["pts"] is not None]
    wins = [r for r in scored if r["result"] == "W"]
    losses = [r for r in scored if r["result"] == "L"]
    vs = [dict(r, diff=round(r["pts"] - r["proj"], 2)) for r in scored if r["proj"] is not None]
    pick = lambda xs, k: xs and k(xs)
    return {"games": games, "highlights": {
        "high_score": pick(scored, lambda x: max(x, key=lambda r: r["pts"])),
        "low_score": pick(scored, lambda x: min(x, key=lambda r: r["pts"])),
        "blowout": pick(wins, lambda x: max(x, key=lambda r: r["pts"] - r["opp_pts"])),
        "luckiest_win": pick(wins, lambda x: min(x, key=lambda r: r["pts"])),
        "unluckiest_loss": pick(losses, lambda x: max(x, key=lambda r: r["pts"])),
        "beat_projection_most": pick(vs, lambda x: max(x, key=lambda r: r["diff"])),
        "missed_projection_most": pick(vs, lambda x: min(x, key=lambda r: r["diff"]))}}


def context(site, s, wk, posts):
    names = {p["id"]: p["name"] for p in site["people"]}
    _, notes = people_rules()
    roy = site.get("royalty") or {}
    return {
        "league": site["league"],
        "reigning_champion": names.get(roy.get("pid")) if roy else None,
        "reigning_since": roy.get("season"),
        "standings": [{"manager": names[t["pid"]], "team": t["team"], "record": f"{t['w']}-{t['l']}-{t['t']}",
                       "points_for": t["pf"], "rank": t["rank"]} for t in site["standings"]],
        "week": wk, "week_results": week_stats(site, s, wk) if wk else None,
        "all_time": [{"manager": p["name"], "seasons": len(p["seasons"]), "titles": p["titles"], "sackos": p["sackos"],
                      "runner_ups": p["runnerups"], "record": f"{p['w']}-{p['l']}-{p['t']}", "team_names": [t["name"] for t in p["teams"]],
                      "notes": notes.get(p["id"], {}).get("notes", "")} for p in site["people"] if site["league"]["season"] in p["seasons"]],
        "champions_by_year": [{"season": x["season"], "champion": names[x["champion"]["pid"]], "sacko": names[x["sacko"]["pid"]] if x["sacko"] else None}
                              for x in site["seasons"] if x["champion"]],
        "recent_post_titles": [p["title"] for p in posts[:10]],
    }


def claude(prompt):
    body = json.dumps({"model": MODEL, "max_tokens": 5000, "system": STYLE,
                       "messages": [{"role": "user", "content": prompt}]}).encode()
    req = urllib.request.Request("https://api.anthropic.com/v1/messages", data=body, headers={
        "x-api-key": os.environ["ANTHROPIC_API_KEY"].strip(), "anthropic-version": "2023-06-01",
        "content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=180) as r:
        text = "".join(c.get("text", "") for c in json.load(r)["content"])
    m = re.search(r"\{.*\}", text, re.S)
    post = json.loads(m.group(0))
    assert post.get("title") and post.get("body")
    return post


def write_posts(site):
    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("No ANTHROPIC_API_KEY secret, so no AI posts this run.")
        return
    seasons = _BUILT or load_seasons()
    if not seasons or "pid" not in seasons[-1]["teams"][0]:
        return
    s = seasons[-1]
    path = os.path.join(DATA, "posts.json")
    posts = load(path, [])
    have = {p["id"] for p in posts}
    now = datetime.now(ET)
    todo = []
    done_weeks = [int(w) for w, ms in s["weeks"].items() if ms and all(m["status"] == "postevent" for m in ms)]
    lw = max(done_weeks) if done_weeks else None
    # posts wait until Tuesday 9am ET, after Monday night's games
    ready = not (now.weekday() == 0 or (now.weekday() == 1 and now.hour < 9))
    if lw and ready and not s["finished"]:
        base = f"{s['season']}-w{lw}"
        todo += [(f"{base}-wl", "wl", lw), (f"{base}-decree", "decree", lw)]
        if lw < s["playoff_start_week"] - 1:
            todo.append((f"{base}-sacko", "sacko", lw))
    if lw and ready and lw >= s["playoff_start_week"] - 1:  # regular season over: the Sacko is decided
        todo.append((f"{s['season']}-sacko-final", "sacko-final", s["playoff_start_week"] - 1))
    if s["finished"]:
        todo += [(f"{s['season']}-coronation", "coronation", s["end_week"])]
        if lw and f"{s['season']}-w{lw}-wl" not in have:
            todo.insert(0, (f"{s['season']}-w{lw}-wl", "wl", lw))
    names = {p["id"]: p["name"] for p in site["people"]}
    T = {t["key"]: t for t in s["teams"]}
    nm = lambda k: names.get(T[k]["pid"], T[k]["name"]) if k in T else k
    extra = {}
    if lw and ready and not s["finished"]:
        base = f"{s['season']}-w{lw}"
        prev = next((p for p in posts if p.get("kind") == "power" and p.get("ranking")), None)
        form = {}
        for w in sorted((int(x) for x in s["weeks"]), reverse=True):
            for m in s["weeks"][str(w)]:
                for x in m["teams"]:
                    o = outcome(m, x["key"])
                    if x["key"] in T and o is not None and len(form.setdefault(nm(x["key"]), [])) < 3:
                        form[nm(x["key"])].append({1: "W", -1: "L", 0: "T"}[o])
        extra[f"{base}-power"] = {"recent_form_last_3": form, "previous_ranking": prev["ranking"] if prev else None}
        todo.append((f"{base}-power", "power", lw))
        bv = site.get("bench") or {}
        bw = next((w for w in bv.get("weeks", []) if w["week"] == lw), None)
        if bw:
            extra[f"{base}-bench"] = {"bench_week": [{"manager": names[r["pid"]], "team": r["team"], "scored": r["actual"],
                                                     "best_possible": r["optimal"], "left_on_bench": r["left"],
                                                     "opponent_scored": r["opp_pts"], "cost_win": r["cost_win"],
                                                     "best_bench_player": r["best_bench"]} for r in bw["rows"]],
                                      "season_left_on_bench": [{"manager": names[r["pid"]], "total": r["left"]} for r in bv["season_total"]]}
            todo.append((f"{base}-bench", "bench", lw))
    for t in load(TRADES, []):
        if t.get("old") or t["season"] != s["season"]:
            continue
        sides = {}
        for mv in t["moves"]:
            sides.setdefault(nm(mv["to"]), []).append({"player": mv["name"], "pos": mv["pos"], "from": nm(mv["from"]),
                                                      "points_since": (t.get("check") or {}).get("points", {}).get(mv["key"])})
        facts = {"received_by_manager": sides, "trade_week": t["week"]}
        extra[f"trade-{t['id']}"] = facts
        todo.append((f"trade-{t['id']}", "trade", t["week"]))
        if t.get("check"):
            extra[f"trade-{t['id']}-check"] = dict(facts, through_week=t["check"]["through"],
                                                   total_since={k: round(sum(x["points_since"] or 0 for x in v), 2) for k, v in sides.items()})
            todo.append((f"trade-{t['id']}-check", "trade-check", t["check"]["through"]))
    dv = (site.get("drafts") or {}).get("current")
    if dv and dv["picks"] and not s["finished"] and site["league"].get("preseason"):
        by = {}
        for p in dv["picks"]:
            by.setdefault(names[p["pid"]], []).append(f"round {p['round']}, pick {p['pick']}: {p['name']} ({p['pos']}, {p['nfl']})")
        busts = [{"manager": names[b["pid"]], "season": b["season"], "round": b["round"], "player": b["name"], "points": b["pts"]}
                 for b in (site.get("drafts") or {}).get("busts", [])]
        extra[f"{s['season']}-draft"] = {"picks_by_manager": by, "all_time_draft_busts": busts}
        todo.append((f"{s['season']}-draft", "draft", 0))
    # hindsight grades for every finished season's draft, two per run, newest first
    retro = 0
    for sx in sorted(seasons, key=lambda x: -x["season"]):
        rid = f"{sx['season']}-draft-retro"
        d = load(os.path.join(DRAFTS, f"{sx['season']}.json"), None)
        if retro >= 2 or rid in have or not sx["finished"] or not d or not d.get("final"):
            continue
        TX = {t["key"]: t for t in sx["teams"]}
        by = {}
        for pk in d["picks"]:
            if pk["team"] in TX:
                by.setdefault(names[TX[pk["team"]]["pid"]], []).append(
                    f"round {pk['round']}: {pk.get('name', '')} ({pk.get('pos', '')}), {pk.get('pts')} season points")
        sv = next((x for x in site["seasons"] if x["season"] == sx["season"]), {})
        extra[rid] = {"season": sx["season"], "picks_by_manager": by,
                      "final_finish": [{"rank": t["rank"], "manager": names[t["pid"]], "team": t["team"], "record": f"{t['w']}-{t['l']}"}
                                       for t in sv.get("teams", [])],
                      "champion": names.get((sv.get("champion") or {}).get("pid")), "sacko": names.get((sv.get("sacko") or {}).get("pid"))}
        todo.append((rid, "draft-retro", 0))
        retro += 1
    gotw = None
    cur = s["current_week"]
    cms = s["weeks"].get(str(cur), [])
    if ready and not s["finished"] and cms and all(m["status"] == "preevent" for m in cms):
        T = {t["key"]: t for t in s["teams"]}
        names = {p["id"]: p["name"] for p in site["people"]}
        pool = [m for m in cms if len(m["teams"]) == 2 and all(x["proj"] is not None and x["key"] in T for x in m["teams"])]
        pool = [m for m in pool if not m["consolation"]] or pool
        if pool:
            m = min(pool, key=lambda m: abs(m["teams"][0]["proj"] - m["teams"][1]["proj"]))
            a, b = m["teams"]
            pa, pb = T[a["key"]]["pid"], T[b["key"]]["pid"]
            h = next((x["h2h"].get(pb, [0, 0, 0]) for x in site["people"] if x["id"] == pa), [0, 0, 0])
            gotw = {"keys": [a["key"], b["key"]], "proj": [a["proj"], b["proj"]], "playoffs": m["playoffs"],
                    "facts": {"matchup": [{"manager": names[pa], "team": T[a["key"]]["name"], "yahoo_projection": a["proj"]},
                                          {"manager": names[pb], "team": T[b["key"]]["name"], "yahoo_projection": b["proj"]}],
                              "head_to_head": f"{names[pa]} leads {h[0]}-{h[1]}" + (f"-{h[2]}" if h[2] else "") if h[0] >= h[1]
                              else f"{names[pb]} leads {h[1]}-{h[0]}" + (f"-{h[2]}" if h[2] else ""),
                              "playoff_game": m["playoffs"]},
                    "names": [names[pa], names[pb]], "pids": [pa, pb]}
            todo.append((f"{s['season']}-w{cur}-gotw", "gotw", cur))
    made = 0
    for pid, kind, wk in todo:
        if pid in have or made >= MAX_POSTS_PER_RUN:
            continue
        label, words, ask = KINDS[kind]
        pic = " Include a picture." if kind in PIC_KINDS else ""
        ctx = context(site, s, wk if kind != "gotw" else (lw or 0), posts)
        if kind == "gotw":
            ctx["game_of_the_week"] = gotw["facts"]
            pic += ' Also include "pick": the name of the manager the Shiva picks to win.'
        if pid in extra:
            ctx[kind.replace("-", "_")] = extra[pid]
        if kind == "power":
            pic += ' Also include "ranking": every manager\'s name in order from first to last.'
        if kind in ("draft", "draft-retro"):
            pic += ' Also include "picture2" in the same format as "picture", a second, different scene.'
        season_of = extra.get(pid, {}).get("season", s["season"])
        prompt = (ask.format(week=wk, season=season_of) + f" About {words} words.{pic}\n\nLeague data:\n" +
                  json.dumps(ctx, ensure_ascii=False))
        try:
            p = claude(prompt)
        except Exception as e:  # keep the site updating even if one post fails
            print(f"Post {pid} failed: {e}")
            continue
        posts.insert(0, {"id": pid, "kind": kind, "label": label, "season": season_of, "week": wk,
                         "title": p["title"].strip(), "teaser": p.get("teaser", "").strip(), "body": p["body"].strip(),
                         "created": datetime.now(timezone.utc).isoformat(timespec="minutes")})
        if kind == "gotw":
            said = str(p.get("pick", "")).lower()
            hits = [i for i, n in enumerate(gotw["names"]) if n.lower() in said]
            i = hits[0] if len(hits) == 1 else (0 if gotw["proj"][0] >= gotw["proj"][1] else 1)
            g = load(os.path.join(DATA, "gotw.json"), [])
            g.insert(0, {"id": pid, "season": s["season"], "week": wk, "keys": gotw["keys"], "proj_at_pick": gotw["proj"],
                         "pick": gotw["keys"][i], "playoffs": gotw["playoffs"]})
            save(os.path.join(DATA, "gotw.json"), g)
        if kind == "power" and isinstance(p.get("ranking"), list):
            posts[0]["ranking"] = [str(x) for x in p["ranking"]]
        imgs = []
        for n, key in enumerate(("picture", "picture2") if kind in ("draft", "draft-retro") else ("picture",)):
            pc = p.get(key) or {}
            if kind in PIC_KINDS and pc.get("scene"):
                img = make_picture(f"{pid}{'-' + str(n + 1) if n else ''}.jpg", [str(x) for x in pc.get("people", [])], pc["scene"])
                if img:
                    imgs.append(img)
        if imgs:
            posts[0]["image"], posts[0]["images"] = imgs[0], imgs
        have.add(pid)
        made += 1
        save(path, posts)
        print(f"Wrote post {pid}: {p['title']}")


if __name__ == "__main__":
    a = sys.argv[1:]
    if not a:
        sys.exit(__doc__)
    if a[0] == "auth-url":
        cmd_auth_url()
    elif a[0] == "exchange":
        cmd_exchange(a[1], a[2])
    elif a[0] == "update":
        cmd_update(a[1])
    elif a[0] == "live":
        cmd_live(a[1])
    elif a[0] == "build":
        build()
    else:
        sys.exit(__doc__)
