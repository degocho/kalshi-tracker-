import json, math, os, time, urllib.request, urllib.parse, urllib.error
from collections import defaultdict
from datetime import datetime

API = "https://api.elections.kalshi.com/trade-api/v2"
HOOK = os.environ.get("DISCORD_WEBHOOK", "").strip()
CATEGORY = os.environ.get("CATEGORY", "").strip().lower()   # e.g. "sports"; blank = all markets
STATE = os.environ.get("STATE_FILE", "state.json")
MIN_SCORE = float(os.environ.get("MIN_SCORE", 6 if CATEGORY == "sports" else 5))
MIN_USD = float(os.environ.get("MIN_USD", 2000 if CATEGORY == "sports" else 250))
MAX_PRICE = float(os.environ.get("MAX_PRICE", 0.90))  # skip near-sure bets at/above this price
LIVE_HOURS = 3.5     # sports: treat trades this close to expected game end as in-game
COOLDOWN = 3600      # one alert per market per hour
LOOKBACK = 30 * 60   # seconds of trades to scan each run
BIG_MARKETS = ("KXNFLGAME", "KXNBAGAME", "KXMLBGAME", "KXNHLGAME", "KXEPLGAME", "KXUCLGAME",
               "KXBTC", "KXETH", "KXFED", "KXINX", "KXNASDAQ")
NICHE_CATS = ("companies", "entertainment", "mentions", "science and technology", "culture")
LABEL = f"{CATEGORY.title()} " if CATEGORY else ""

def get(path, params=None):
    url = API + path + ("?" + urllib.parse.urlencode(params) if params else "")
    for i in range(4):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "kalshi-bot"})
            return json.load(urllib.request.urlopen(req, timeout=20))
        except urllib.error.HTTPError as e:
            if e.code != 429: raise
            time.sleep(2 ** i)
    raise RuntimeError("rate limited")

def num(*v):
    for x in v:
        try: return float(x)
        except (TypeError, ValueError): pass
    return None

def ts(s):
    try: return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except Exception: return None

def trade(t):
    yes = num(t.get("yes_price_dollars"))
    if yes is None: yes = (num(t.get("yes_price")) or 0) / 100
    side = (t.get("taker_side") or "").lower()
    price = yes if side == "yes" else 1 - yes
    count = num(t.get("count_fp"), t.get("count")) or 0
    return {"id": t.get("trade_id"), "tk": t.get("ticker", ""), "side": side, "yes": yes,
            "price": price, "count": count, "usd": count * price, "ts": ts(t.get("created_time")) or time.time()}

def fetch_trades():
    out, cur = [], None
    for _ in range(30):
        p = {"limit": 1000, "min_ts": int(time.time() - LOOKBACK)}
        if cur: p["cursor"] = cur
        d = get("/markets/trades", p)
        out += [trade(t) for t in d.get("trades", [])]
        cur = d.get("cursor")
        if not cur or not d.get("trades"): break
    return sorted(out, key=lambda t: t["ts"])

def fetch_markets(tickers):
    info = {}
    for tk in tickers:
        try:
            m = get("/markets/" + urllib.parse.quote(tk))["market"]
            info[tk] = {"title": m.get("title", ""), "sub": m.get("yes_sub_title", ""),
                        "event": m.get("event_ticker", ""), "close": ts(m.get("close_time")),
                        "end": ts(m.get("expected_expiration_time")),
                        "vol": num(m.get("volume_24h_fp"), m.get("volume_24h")) or 0}
        except Exception:
            info[tk] = {}
    return info

def score(t, m, recent, cat):
    s, why, usd, p = 0.0, [], t["usd"], t["price"]
    vol = m.get("vol") or 0
    # Whale: size judged against this market's normal daily volume
    whale = min(25000, max(2000, 0.10 * vol * 0.5)) if vol else 5000
    if usd >= whale:
        s += min(4, 2 + math.log2(usd / whale)); why.append(f"Whale bet ${usd:,.0f}")
    sizes = sorted(x["usd"] for x in recent if x["usd"] > 0)
    if len(sizes) >= 5 and usd >= 1000:
        typical = sizes[len(sizes) // 2]
        if typical > 0 and usd / typical >= 20:
            s += 2; why.append(f"Outsized: {usd/typical:.0f}x this market's typical trade")
    if p <= 0.20 and usd >= 1000:
        s += 3 if p <= 0.10 else 2; why.append(f"Longshot: big money at {p*100:.0f}¢")
    if m.get("close") and usd >= 1000:
        h = (m["close"] - t["ts"]) / 3600
        if 0 <= h <= 24:
            s += 3 if h <= 2 else 2; why.append(f"Pre-close: {h:.1f}h before close")
    if vol and usd >= 500 and t["count"] / vol >= 0.25:
        s += 2; why.append(f"Thin market: {min(t['count']/vol,1)*100:.0f}% of 24h volume")
    same = [x for x in recent if x["side"] == t["side"] and 0 <= t["ts"] - x["ts"] <= 300]
    if len(same) >= 3 and sum(x["usd"] for x in same) >= 3000:
        s += 2; why.append(f"Burst: {len(same)} same-side buys, ${sum(x['usd'] for x in same):,.0f} in 5 min")
    win = [x for x in recent if 0 <= t["ts"] - x["ts"] <= 900]
    if len(win) >= 2:
        move = (t["yes"] - win[0]["yes"]) * (1 if t["side"] == "yes" else -1)
        if move >= 0.15:
            s += 2; why.append(f"Price shock: +{move*100:.0f} pts toward {t['side'].upper()} in 15 min")
    # Market type: niche markets are where real insider cases show up
    if not why: return 0, why
    if t["tk"].startswith(BIG_MARKETS):
        s -= 1.5; why.append("Big liquid market (−1.5)")
    elif cat in NICHE_CATS:
        s += 1; why.append(f"Niche market: {cat} (+1)")
    elif t["tk"].startswith("KXNCAA"):
        s += 0.5; why.append("College sports (+0.5)")
    return round(s, 1), why

def in_game(t, m, cat):
    """Sports trade placed after the game likely started."""
    end = m.get("end")
    return cat == "sports" and end is not None and t["ts"] >= end - LIVE_HOURS * 3600

def post(payload):
    req = urllib.request.Request(HOOK, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json", "User-Agent": "kalshi-bot"})
    for i in range(3):
        try:
            urllib.request.urlopen(req, timeout=15); return True
        except urllib.error.HTTPError as e:
            if e.code != 429: print("discord error", e.code); return False
            time.sleep(3)
    return False

def card(t, m, s, why):
    title = (m.get("title") or t["tk"]) + (f" — {m['sub']}" if m.get("sub") else "")
    series = (m.get("event") or t["tk"]).split("-")[0].lower()
    return {"title": ("🚨 " + title)[:256], "url": f"https://kalshi.com/markets/{series}",
            "color": 0xFF4F00 if s >= 8 else 0xFFB347 if s >= 6 else 0x9AA0A8,
            "description": "\n".join("• " + w for w in why),
            "fields": [{"name": "Bet", "value": f"{t['side'].upper()} @ {t['price']*100:.0f}¢", "inline": True},
                       {"name": "Size", "value": f"${t['usd']:,.0f}", "inline": True},
                       {"name": "Score", "value": str(s), "inline": True}],
            "footer": {"text": t["tk"] + " · trades are anonymous; a flag is a lead, not proof"}}

def category_of(tk, st):
    """Kalshi category for a ticker's series (e.g. 'sports'), cached in state."""
    series = tk.split("-")[0]
    cats = st.setdefault("cats", {})
    if series not in cats:
        try: cats[series] = (get("/series/" + urllib.parse.quote(series))["series"].get("category") or "").lower()
        except Exception: return ""
    return cats[series]

def load_state():
    try: st = json.load(open(STATE))
    except Exception: st = {}
    if "posted" not in st:                       # upgrade from the old format
        st = {"posted": st, "flags": [], "last_card": time.time()}
    return st

def check_results(st):
    """Look up how flagged markets settled (up to 40 per run)."""
    open_flags = [f for f in st["flags"] if "won" not in f and time.time() - f["ts"] > 3600]
    cache = {}
    for f in open_flags[:40]:
        if f["tk"] not in cache:
            try: cache[f["tk"]] = get("/markets/" + urllib.parse.quote(f["tk"]))["market"]
            except Exception: cache[f["tk"]] = None
        m = cache[f["tk"]]
        if not m: continue
        result = (m.get("result") or "").lower()
        if result in ("yes", "no"):
            f["won"] = result == f["side"]
        elif (m.get("status") or "").lower() in ("settled", "finalized") and result:
            f["won"] = None                     # voided market: doesn't count
    cutoff = time.time() - 60 * 86400
    st["flags"] = [f for f in st["flags"] if f["ts"] >= cutoff]

def scorecard(st, days=7):
    since = time.time() - days * 86400
    done = [f for f in st["flags"] if f["ts"] >= since and f.get("won") is not None]
    pending = [f for f in st["flags"] if f["ts"] >= since and "won" not in f]
    def pl(fs):                                  # profit on $100 per flag at the flagged price
        return sum(100 * (1 - f["price"]) / f["price"] if f["won"] else -100 for f in fs if 0 < f["price"] < 1)
    lines = [f"**📊 {LABEL}Scorecard: last {days} days**"]
    if not done:
        lines.append(f"No flagged markets have settled yet. {len(pending)} still open.")
    else:
        wins = sum(f["won"] for f in done)
        total = pl(done)
        lines.append(f"Settled flags: **{len(done)}** · right **{wins}** ({wins/len(done)*100:.0f}%)")
        lines.append(f"$100 on every flag: **{'+' if total >= 0 else '-'}${abs(total):,.0f}** "
                     f"on ${len(done)*100:,} bet")
        for lo, hi, name in ((5, 6, "Score 5–6"), (6, 8, "Score 6–8"), (8, 99, "Score 8+")):
            band = [f for f in done if lo <= f["score"] < hi]
            if band:
                w, p = sum(f["won"] for f in band), pl(band)
                lines.append(f"• {name}: {w}/{len(band)} right, {'+' if p >= 0 else '-'}${abs(p):,.0f}")
        best = max(done, key=lambda f: (f["won"], (1 - f["price"]) / max(f["price"], 0.01)))
        if best["won"]:
            lines.append(f"Best call: {best['title'][:80]} ({best['side'].upper()} @ {best['price']*100:.0f}¢)")
        lines.append(f"{len(pending)} flags still waiting to settle.")
    lines.append("_Uses the price the flagged trade paid; you'd usually get a worse price. Fees not included._")
    return "\n".join(lines)

def main():
    if not HOOK: raise SystemExit("Add the DISCORD_WEBHOOK secret first")
    st = load_state()
    posted = st["posted"]
    if os.environ.get("TEST") == "true":
        check_results(st)
        post({"content": f"✅ Kalshi {LABEL}insider tracker is connected.\n\n" + scorecard(st)})
        json.dump(st, open(STATE, "w")); return

    trades = fetch_trades()
    by_tk = defaultdict(list)
    for t in trades: by_tk[t["tk"]].append(t)
    big = {t["tk"] for t in trades if t["usd"] >= max(400, MIN_USD) and t["price"] < MAX_PRICE}
    cats = {tk: category_of(tk, st) for tk in big}
    if CATEGORY:
        big = {tk for tk in big if cats[tk] == CATEGORY}
    markets = fetch_markets(sorted(big))
    last_alert = st.setdefault("mk_last", {})

    best = {}                                    # one flag per market: the strongest
    for t in trades:
        if t["tk"] not in big or not t["side"] or t["usd"] < MIN_USD or t["id"] in posted: continue
        if t["price"] >= MAX_PRICE: continue                       # near-sure bet
        m = markets.get(t["tk"], {})
        if in_game(t, m, cats.get(t["tk"])): continue              # live in-game swing
        if time.time() - last_alert.get(t["tk"], 0) < COOLDOWN: continue
        s, why = score(t, m, [x for x in by_tk[t["tk"]] if x["ts"] <= t["ts"]], cats.get(t["tk"]))
        if s >= MIN_SCORE and (t["tk"] not in best or (s, t["usd"]) > (best[t["tk"]][0], best[t["tk"]][1]["usd"])):
            best[t["tk"]] = (s, t, why)
    flags = sorted(best.values(), key=lambda f: (-f[0], -f[1]["usd"]))
    print(f"scanned {len(trades)} trades, {len(flags)} new flags")

    for i in range(0, min(len(flags), 10), 5):
        chunk = flags[i:i + 5]
        if post({"embeds": [card(t, markets.get(t["tk"], {}), s, w) for s, t, w in chunk]}):
            for s, t, w in chunk: posted[t["id"]] = t["ts"]; last_alert[t["tk"]] = time.time()
        time.sleep(1)
    for s, t, w in flags[10:]: posted[t["id"]] = t["ts"]; last_alert[t["tk"]] = time.time()

    tracked = {f["id"] for f in st["flags"]}
    for s, t, w in flags:                        # remember every flag for the scorecard
        if t["id"] in posted and t["id"] not in tracked:
            st["flags"].append({"id": t["id"], "tk": t["tk"], "side": t["side"], "price": t["price"],
                                "usd": round(t["usd"]), "ts": t["ts"], "score": s,
                                "title": markets.get(t["tk"], {}).get("title") or t["tk"]})

    check_results(st)
    if time.time() - st.get("last_card", 0) >= 7 * 86400:
        if post({"content": scorecard(st)}): st["last_card"] = time.time()

    cutoff = time.time() - 6 * 3600
    st["posted"] = {k: v for k, v in posted.items() if v >= cutoff}
    st["mk_last"] = {k: v for k, v in last_alert.items() if v >= time.time() - COOLDOWN}
    json.dump(st, open(STATE, "w"))

main()
