"""Fibula enemy tracker updater.

  python scripts/update.py online   -> data/status.json (who is online now)
  python scripts/update.py scan     -> refresh char info, find new alts and new guild members (data/network.json)

Data source: opentibia.info (public pages). Be polite: one request at a time with a pause.
"""
import json, re, sys, time, datetime as dt
from pathlib import Path
from zoneinfo import ZoneInfo
import requests
from bs4 import BeautifulSoup

BASE = "https://opentibia.info"
ROOT = Path(__file__).resolve().parent.parent
import os
DATA = Path(os.environ.get("DATA_DIR", ROOT / "data"))
NET = DATA / "network.json"
STATUS = DATA / "status.json"
LOG = DATA / "changes.json"
IGNORE = DATA / "ignore.json"
KILLS = DATA / "kills.json"
GUILDS = {"RB": "Reformed Bullies", "BW": "Bullywannabes", "CC": "Carlins Cartel", "WU": "Wyrok Ulicy", "SG": "Stare Gity"}
MIN_SCORE = 40      # new alt candidates below this are ignored
HIGH_SCORE = 100    # at or above this (and never online together) = high confidence
PAUSE = 1.0
TZ = ZoneInfo("Europe/Oslo")

def now():
    return dt.datetime.now(TZ).strftime("%Y-%m-%d %H:%M")

def session():
    s = requests.Session()
    s.headers["User-Agent"] = "Mozilla/5.0 (fibula-tracker)"
    s.get(f"{BASE}/index/server/fibula", timeout=30)   # selects the Fibula server (cookie)
    s.get(f"{BASE}/stats/friends", timeout=30)         # the scanner answers [] unless its page was opened first
    return s

SCAN_HEADERS = {"X-Requested-With": "XMLHttpRequest", "Referer": f"{BASE}/stats/friends",
                "Origin": BASE, "Accept": "application/json, text/javascript, */*; q=0.01"}

def load(p, default):
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default

def save(p, obj):
    p.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")

def all_names(net):
    out = []
    for main, _g, alts in net["clusters"]:
        out.append(main); out += [a[0] for a in alts]
    return out

def ignored():
    """Chars the admin wants kept out of the network (e.g. not at war with us). Scanners never add them."""
    return {(e["name"] if isinstance(e, dict) else e) for e in load(IGNORE, [])}

def owner_of(net):
    return {n: c[0] for c in net["clusters"] for n in [c[0], *[a[0] for a in c[2]]]}

# ---------- online ----------
def online(s):
    html = s.get(f"{BASE}/stats/online", timeout=30).text
    soup = BeautifulSoup(html, "html.parser")
    names = set()
    for a in soup.select('a[href*="/stats/player/"]'):
        names.add(a.get_text(strip=True))
    return names

def run_online():
    net = load(NET, None)
    s = session()
    on = online(s)
    tracked = [n for n in all_names(net) if n in on]
    old = load(STATUS, {})
    same = sorted(old.get("online", [])) == sorted(tracked)
    save(STATUS, {"updated": old.get("updated") if same else now(), "checked": now(),
                  "server_online": len(on), "online": tracked})
    print(f"{len(tracked)} tracked online of {len(on)}")
    record_events(on)

# ---------- own scanner: login/logout event log ----------
WATCH = DATA / "watch.json"     # suspected alts kept off the page; checked on every own scan
EVENTS = DATA / "events.json"     # [[unix_ts, [logged in], [logged out]], ...]
PREV = DATA / "online_prev.json"
KEEP_DAYS = 21

def record_events(on):
    ts = int(time.time())
    prev = load(PREV, None)
    save(PREV, {"t": ts, "online": sorted(on)})
    if not prev or ts - prev["t"] > 20 * 60:   # gap too long: no reliable handovers
        return
    p = set(prev["online"])
    ins, outs = sorted(on - p), sorted(p - on)
    if not ins and not outs: return
    ev = load(EVENTS, [])
    ev.append([ts, ins, outs])
    cut = ts - KEEP_DAYS * 86400
    ev = [e for e in ev if e[0] >= cut]
    EVENTS.write_text(json.dumps(ev, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")

# ---------- scan ----------
def player(s, name):
    html = s.get(f"{BASE}/stats/player/{requests.utils.quote(name)}", timeout=30).text
    soup = BeautifulSoup(html, "html.parser")
    t = soup.find("table")
    if not t: return None
    tds = [re.sub(r"\s+", " ", td.get_text(" ", strip=True)) for td in t.find_all("td")]
    if len(tds) < 2: return None   # unknown or empty player page
    info = tds[0]
    voc = re.search(r"Voc: (.+?) Town", info)
    guild = re.search(r"Guild: (.*?)\s*of (.+)$", info)
    level = int(tds[1]) if tds[1].isdigit() else 0
    ls = next((x for x in tds[2:6] if re.match(r"\d{4}-\d\d-\d\d \d", x)), "")
    gcode, rank = "X", ""
    if guild:
        gname = guild.group(2).strip()
        gcode = next((k for k, v in GUILDS.items() if v == gname), "X")
        rank = guild.group(1).strip() if gcode != "X" else ""
    return {"g": gcode, "r": rank, "l": level, "v": voc.group(1) if voc else "", "ls": ls[:16]}

def scanner(s, name):
    r = s.post(f"{BASE}/stats/friends", data={"name": name},
               headers=SCAN_HEADERS, timeout=30)
    try: return r.json()
    except Exception: return []

def guild_members(s, gname):
    html = s.get(f"{BASE}/stats/guild/{requests.utils.quote(gname)}", timeout=30).text
    soup = BeautifulSoup(html, "html.parser")
    tables = soup.find_all("table")
    if not tables: return []
    out = []
    for tr in tables[-1].find_all("tr"):
        c = [td.get_text(strip=True) for td in tr.find_all("td")]
        if len(c) >= 5 and c[2].isdigit(): out.append(c[1])
    return out

def run_scan():
    net = load(NET, None)
    log = load(LOG, [])
    s = session()
    today = now()[:10]
    chars, clusters = net["chars"], net["clusters"]
    own = owner_of(net)
    skip = ignored()

    # 1) new guild members become their own entry
    for code, gname in GUILDS.items():
        members = guild_members(s, gname)
        new = [n for n in members if n not in own]
        first_time = members and len(new) == len(members)
        for n in new:
            link_new(s, net, own, chars, clusters, log, n, f"member of {gname}", today, log_added=False)
            if not first_time:
                log.append({"date": today, "type": "new_member", "name": n, "owner": own.get(n), "guild": gname})
        if first_time:
            log.append({"date": today, "type": "guild_added", "guild": gname, "names": new})
        time.sleep(PAUSE)

    # 2) refresh info + look for new alts
    for n in list(own):
        try: p = player(s, n)
        except Exception as e: print('player failed', n, e); p = None
        time.sleep(PAUSE)
        if p:
            old = chars.get(n, {})
            if p["g"] == old.get("g") and not p["r"]: p["r"] = old.get("r", "")
            if old and p["g"] != old.get("g"):
                gname = lambda c: GUILDS.get(c, "no guild")
                log.append({"date": today, "type": "guild_change", "name": n, "owner": own[n],
                            "from": gname(old.get("g")), "to": gname(p["g"])})
            chars[n] = p  # never removed: a char stays tracked even after leaving a guild
        for e in scanner(s, n):
            other, score = e.get("name"), float(e.get("score") or 0)
            if not other or score < MIN_SCORE or other in own or other in skip: continue
            shared = (e.get("overlap") or {}).get("status") == "confirmed"
            cf = "h" if score >= HIGH_SCORE and not shared else "m"
            ev = f"score {round(score)} with {n}" + (", shared online time" if shared else "") + f" (new {today})"
            main = own[n]
            cl = next(c for c in clusters if c[0] == main)
            cl[2].append([other, cf, ev, today]); own[other] = main
            chars.setdefault(other, {"g": "X", "r": "", "l": int(e.get("level") or 0), "v": "", "ls": ""})
            log.append({"date": today, "type": "new_alt", "name": other, "owner": main, "via": n, "score": round(score)})
        time.sleep(PAUSE)

    net["scanned"] = now()
    save(NET, net); save(LOG, log[-300:])
    print("scan done", len(own), "chars")

# ---------- kills / deaths ----------
LVL = re.compile(r"^(.*?)\s*\((\d+)\)\s*$")

def split_name(t):
    m = LVL.match(t.strip())
    return (m.group(1).strip(), int(m.group(2))) if m else (t.strip(), None)

def deaths_page(s, page):
    url = f"{BASE}/stats/deaths" + (f"/{page}" if page > 1 else "")
    soup = BeautifulSoup(s.get(url, timeout=30).text, "html.parser")
    out = []
    for t in soup.find_all("table"):
        heads = [th.get_text(strip=True) for th in t.find_all("th")]
        if "Via" not in heads: continue
        for tr in t.find_all("tr"):
            c = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
            if len(c) < 3: continue
            date = next((x for x in c if re.match(r"\d{4}-\d\d-\d\d \d", x)), None)
            if not date: continue
            victim, vl = split_name(c[0])
            killers = [split_name(k) for k in c[-1].split(",") if k.strip()]
            out.append({"date": date[:16], "victim": victim, "vlevel": vl,
                        "killers": [[n, l] for n, l in killers]})
    return out

def run_kills(pages=3):
    net = load(NET, None)
    own = owner_of(net)
    kills = load(KILLS, [])
    seen = {(k["date"], k["victim"]) for k in kills}
    s = session()
    added = 0
    for p in range(1, pages + 1):
        rows = deaths_page(s, p)
        new_here = 0
        for r in rows:
            key = (r["date"], r["victim"])
            if key in seen: continue
            players = [k for k in r["killers"] if k[0][:1].isupper()]
            tk = [k[0] for k in players if k[0] in own]
            if r["victim"] not in own and not tk: continue
            if not players: r["pve"] = True
            r["tracked_killers"] = tk
            r["owner_victim"] = own.get(r["victim"])
            kills.append(r); seen.add(key); added += 1; new_here += 1
        time.sleep(PAUSE)
        if pages <= 3 and rows and all((r["date"], r["victim"]) in seen for r in rows): break
    kills.sort(key=lambda k: k["date"], reverse=True)
    save(KILLS, kills[:2000])
    print("kills added", added)

def link_new(s, net, own, chars, clusters, log, name, note, today, log_added=True):
    """Track a new character permanently. Put it under an existing owner if the scanner links it strongly."""
    p = player(s, name); time.sleep(PAUSE)
    if p: chars[name] = p
    res = [e for e in scanner(s, name) if float(e.get("score") or 0) >= MIN_SCORE]
    time.sleep(PAUSE)
    best = next((e for e in res if e.get("name") in own), None)
    if best:
        score = float(best["score"]); shared = (best.get("overlap") or {}).get("status") == "confirmed"
        main = own[best["name"]]
        cf = "h" if score >= HIGH_SCORE and not shared else "m"
        ev = f"score {round(score)} with {best['name']}" + (", shared online time" if shared else "") + f"; {note}"
        next(c for c in clusters if c[0] == main)[2].append([name, cf, ev, today]); own[name] = main
    else:
        clusters.append([name, chars.get(name, {}).get("g", "X"), []]); own[name] = name; main = name
    if log_added: log.append({"date": today, "type": "added", "name": name, "owner": main, "guild": note})
    skip = ignored()
    for e in res:
        other = e.get("name")
        if not other or other in own or other in skip: continue
        score = float(e["score"]); shared = (e.get("overlap") or {}).get("status") == "confirmed"
        cf = "h" if score >= HIGH_SCORE and not shared else "m"
        next(c for c in clusters if c[0] == own[name])[2].append([other, cf, f"score {round(score)} with {name}" + (", shared online time" if shared else "") + f" (new {today})", today])
        own[other] = own[name]
        chars.setdefault(other, {"g": "X", "r": "", "l": int(e.get("level") or 0), "v": "", "ls": ""})
        log.append({"date": today, "type": "new_alt", "name": other, "owner": own[name], "via": name, "score": round(score)})

def run_add(names, note):
    net = load(NET, None); log = load(LOG, [])
    s = session(); today = now()[:10]
    own = owner_of(net)
    for n in names:
        n = n.strip()
        if n and n not in own:
            link_new(s, net, own, net["chars"], net["clusters"], log, n, note, today)
    save(NET, net); save(LOG, log[-300:])

def probe_guild(gname):
    s = session()
    soup = BeautifulSoup(s.get(f"{BASE}/stats/guild/{requests.utils.quote(gname)}", timeout=30).text, "html.parser")
    out = []
    for ti, t in enumerate(soup.find_all("table")):
        out.append(f"-- table {ti}: " + " | ".join(th.get_text(" ", strip=True) for th in t.find_all("th")))
        for tr in t.find_all("tr")[:4]:
            out.append("   " + " | ".join(td.get_text(" ", strip=True) for td in tr.find_all("td")))
    for h in soup.find_all(["h1","h2","h3","h4","b","strong"]):
        tx = h.get_text(" ", strip=True)
        if "nvit" in tx: out.append("HEADING: " + tx)
    (DATA / "probe_guild.txt").write_text("\n".join(out), encoding="utf-8")

def probe_page(path):
    """Debug: save the raw HTML of an opentibia.info page (GET) to probe_page.html."""
    s = session(); r = s.get(BASE + path, timeout=30)
    (DATA / "probe_page.html").write_text(f"<!-- HTTP {r.status_code} {r.url} -->\n" + r.text, encoding="utf-8")

def probe_scan(names):
    s = session(); out = []; full = {}
    for n in names:
        r = s.post(f"{BASE}/stats/friends", data={"name": n}, headers=SCAN_HEADERS, timeout=30)
        out.append(f"{n}: HTTP {r.status_code} {r.headers.get('content-type')} {r.text[:300]!r}")
        try: full[n] = [{k: e.get(k) for k in ("name", "level", "score")} | {"shared": (e.get("overlap") or {}).get("status")} for e in r.json()]
        except Exception: full[n] = None
        time.sleep(PAUSE)
    for g in ["Stare Gity", "Stare gity"]:
        out.append(f"guild {g}: {len(guild_members(s, g))} members")
    (DATA / "probe_scan.txt").write_text("\n".join(out), encoding="utf-8")
    save(DATA / "probe_scan.json", full)

# ---------- own scanner: find and verify alts ----------
def sessions(s, name):
    """Exact login/logout pairs (last 20) from the player page, as datetimes."""
    html = s.get(f"{BASE}/stats/player/{requests.utils.quote(name)}", timeout=30).text
    soup = BeautifulSoup(html, "html.parser")
    out = []
    for t in soup.find_all("table"):
        if "Last 20 login" not in t.get_text(" ", strip=True)[:80]: continue
        for tr in t.find_all("tr"):
            c = [td.get_text(strip=True) for td in tr.find_all("td")]
            if len(c) >= 2 and re.match(r"\d{4}-", c[0]) and re.match(r"\d{4}-", c[1]):
                out.append((dt.datetime.fromisoformat(c[0]), dt.datetime.fromisoformat(c[1])))
    return out

def exact_matches(a, b):
    """Count a-logout -> b-login and b-logout -> a-login within 1 minute, and overlap minutes."""
    one = dt.timedelta(minutes=1)
    m = sum(1 for _, ao in a for bi, _ in b if abs(bi - ao) <= one) + \
        sum(1 for ai, _ in a for _, bo in b if abs(ai - bo) <= one)
    ov = 0
    for ai, ao in a:
        for bi, bo in b:
            x = (min(ao, bo) - max(ai, bi)).total_seconds() / 60
            if x > 2: ov += x
    return m, ov

def handovers(events, tracked):
    """For each tracked char, count other chars that log in when it logs out (same or next 5-min tick) and vice versa."""
    from collections import defaultdict
    cnt = defaultdict(lambda: defaultdict(set))   # tracked -> other -> set(days)
    for i, (ts, ins, outs) in enumerate(events):
        nxt = events[i + 1] if i + 1 < len(events) and events[i + 1][0] - ts <= 6 * 60 else None
        near_in = set(ins) | set(nxt[1] if nxt else [])
        near_out = set(outs) | set(nxt[2] if nxt else [])
        day = time.strftime("%Y-%m-%d", time.gmtime(ts))
        for t in tracked:
            if t in outs:
                for x in near_in - {t}: cnt[t][x].add(day)
            if t in ins:
                for x in near_out - {t}: cnt[t][x].add(day)
    return cnt

def handover_counts(events, name):
    """Number of handover ticks between name and every other char (same or next 5-min tick)."""
    from collections import Counter
    c = Counter()
    for i, (ts, ins, outs) in enumerate(events):
        nxt = events[i + 1] if i + 1 < len(events) and events[i + 1][0] - ts <= 6 * 60 else None
        if name in outs: c.update(set(ins) | set(nxt[1] if nxt else []))
        if name in ins: c.update(set(outs) | set(nxt[2] if nxt else []))
    c.pop(name, None)
    return c

def online_together(events, a, b):
    """Snapshots where a and b were both online."""
    on, prev, n = set(), None, 0
    for ts, ins, outs in events:
        if prev and ts - prev > 20 * 60: on = set()
        prev = ts; on |= set(ins); on -= set(outs)
        if a in on and b in on: n += 1
    return n

def better_partner(events, own, x, t):
    """A char outside t's account that explains x's handovers clearly better than t does: at least 6 and
    twice as many handovers with x, and never online together with x. Then t only logged out at the same time (e.g. hunting together)."""
    c = handover_counts(events, x)
    group = {n for n, o in own.items() if o == own[t]}
    mine = max((c[g] for g in group), default=0)
    for y, k in c.most_common(10):
        if k < max(6, 2 * mine): break   # clearly better, not just noise
        if y in group: continue
        if online_together(events, x, y) == 0: return y, k, mine
    return None

def check_watch(net, log, events, alert_days=4):
    """Count handover days and online-together snapshots between each watched char and its owner's chars.
    Logs a 'watch' change once when handovers keep recurring."""
    watch = load(WATCH, [])
    if not watch: return set()
    own = owner_of(net); today = now()[:10]
    for w in watch:
        group = {n for n, o in own.items() if o == w["owner"]}
        cnt = handovers(events, group)
        days = set().union(*[cnt[t].get(w["name"], set()) for t in group]) if group else set()
        on, prev, together = set(), None, 0
        for ts, ins, outs in events:
            if prev and ts - prev > 20 * 60: on = set()
            prev = ts; on |= set(ins); on -= set(outs)
            if w["name"] in on and on & group: together += 1
        w.update({"handover_days": len(days), "together": together, "checked": now()})
        if len(days) >= alert_days and not w.get("alerted"):
            w["alerted"] = today
            log.append({"date": today, "type": "watch", "name": w["name"], "owner": w["owner"],
                        "note": f"handovers with {w['owner']}'s chars on {len(days)} days, online together in {together} snapshots"})
    save(WATCH, watch)
    return {w["name"] for w in watch}

def run_ownscan(min_days=2, max_verify=60):
    net = load(NET, None); log = load(LOG, [])
    own = owner_of(net); chars, clusters = net["chars"], net["clusters"]
    events = load(EVENTS, [])
    if len(events) < 50:
        print("own scanner: not enough events yet", len(events)); return
    watched = check_watch(net, log, events) | ignored()
    cnt = handovers(events, set(own))
    cands = []
    for t, others in cnt.items():
        for x, days in others.items():
            if x in own or x in watched or len(days) < min_days: continue
            cands.append((len(days), t, x))
    cands.sort(reverse=True)
    s = session(); today = now()[:10]; cache = {}
    def sess(n):
        if n not in cache:
            cache[n] = sessions(s, n); time.sleep(PAUSE)
        return cache[n]
    added = 0; per_owner = {}
    for d, t, x in cands[:max_verify]:
        if x in own: continue
        m, ov = exact_matches(sess(t), sess(x))
        # online at the same time as the tracked char = a different account, not a handover
        if m < 4 or ov > 0: continue
        alt = better_partner(events, own, x, t)
        if alt:
            print(f"own scanner: skip {x} (via {t}): {alt[0]} has {alt[1]} handovers with it vs {alt[2]}"); continue
        main = own[t]
        if per_owner.get(main, 0) >= 3: continue   # one busy account must not flood its owner
        per_owner[main] = per_owner.get(main, 0) + 1
        cf = "h" if m >= 6 else "m"
        ev = f"own scanner: {m} exact handovers with {t}, seen on {d} days (new {today})"
        next(c for c in clusters if c[0] == main)[2].append([x, cf, ev, today]); own[x] = main
        p = player(s, x); time.sleep(PAUSE)
        chars[x] = p or {"g": "X", "r": "", "l": 0, "v": "", "ls": ""}
        log.append({"date": today, "type": "new_alt", "name": x, "owner": main, "via": t, "score": f"own {m}"})
        added += 1
    net["ownscan"] = {"time": now(), "events": len(events), "candidates": len(cands), "added": added}
    save(NET, net); save(LOG, log[-300:])
    print("own scanner added", added, "of", len(cands), "candidates")

# ---------- player suggestions (Cloudflare worker, approved by admin) ----------
def run_import():
    key = os.environ.get("SUGGEST_ADMIN_KEY", ""); cfg = load(DATA / "config.json", {})
    api = cfg.get("api", "")
    if not key or not api: return
    rows = requests.get(f"{api}/admin/approved", params={"key": key}, timeout=30).json()
    if not rows: return
    net = load(NET, None); log = load(LOG, []); own = owner_of(net); s = session(); today = now()[:10]; done = []
    for r in rows:
        ch, main = r["char"], r["main"]
        if ch not in own and main in own:
            owner = own[main]
            p = player(s, ch); time.sleep(PAUSE)
            if p: net["chars"][ch] = p
            ev = f"suggested by a player, approved by admin: {r.get('comment', '')[:160]}"
            next(c for c in net["clusters"] if c[0] == owner)[2].append([ch, "m", ev, today]); own[ch] = owner
            log.append({"date": today, "type": "new_alt", "name": ch, "owner": owner, "via": "player suggestion", "score": "-"})
        done.append(r["id"])
    save(NET, net); save(LOG, log[-300:])
    requests.post(f"{api}/admin/imported", json={"key": key, "ids": done}, timeout=30)

def run_sugset(spec):
    """spec like 'approved:3,5;rejected:4' -> set status on the suggestion server, then import approved ones."""
    key = os.environ.get("SUGGEST_ADMIN_KEY", ""); api = load(DATA / "config.json", {}).get("api", "")
    for part in filter(None, spec.split(";")):
        st, ids = part.split(":")
        for i in filter(None, ids.split(",")):
            r = requests.post(f"{api}/admin/set", json={"key": key, "id": int(i), "status": st.strip()}, timeout=30)
            print(i, st, r.status_code, r.text[:200])
    run_import()

def run_stats():
    key = os.environ.get("SUGGEST_ADMIN_KEY", ""); api = load(DATA / "config.json", {}).get("api", "")
    for r in requests.get(f"{api}/admin/stats", params={"key": key}, timeout=30).json():
        print("STATS", r["day"], r["views"], r["visitors"])

if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "online"
    if mode == "backfill": run_kills(20)
    elif mode == "ownscan": run_ownscan()
    elif mode == "import": run_import()
    elif mode == "stats": run_stats()
    elif mode == "sugset": run_sugset(sys.argv[2])
    elif mode == "add": run_add(sys.argv[2].split(";"), sys.argv[3] if len(sys.argv) > 3 else "added by hand")
    elif mode == "probeguild": probe_guild(sys.argv[2])
    elif mode == "probescan": probe_scan(sys.argv[2].split(";"))
    elif mode == "probepage": probe_page(sys.argv[2])
    else: {"online": run_online, "scan": run_scan, "kills": run_kills}[mode]()
