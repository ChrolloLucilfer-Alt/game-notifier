#!/usr/bin/env python3
"""Wishlist sale notifier.

games.txt (one title per line) -> IsThereAnyDeal prices -> Discord webhook.
Stdlib only. Run on a schedule (GitHub Actions / cron). State in state.json
prevents repeat pings: a deal is announced once, and again only if the price
drops further or the sale ends and a new one starts.

Required env:
  ITAD_API_KEY         https://isthereanydeal.com/apps/my/
  DISCORD_WEBHOOK_URL  Channel settings -> Integrations -> Webhooks
Optional env:
  GAMES_FILE   one game title per line, '#' for comments (default games.txt)
  COUNTRY      ISO 3166-1 alpha-2, decides currency/regional price (default IN)
  SHOPS        comma-separated ITAD shop titles (default "Steam,Epic Game Store")
  MIN_CUT      minimum discount % to notify (default 1)
  STATE_FILE   default state.json
  DRY_RUN      "1" = print instead of posting to Discord, don't write state
"""
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

ITAD = os.environ.get("ITAD_BASE", "https://api.isthereanydeal.com").rstrip("/")
UA = "wishlist-deals/1.0 (personal notifier)"  # Discord rejects the default urllib UA
BATCH = 200


def env(name, default=None):
    val = os.environ.get(name, default)
    if val is None or val == "":
        sys.exit(f"missing required env var: {name}")
    return val


def http(method, url, params=None, body=None, tries=4):
    """JSON request with 429/5xx backoff. Returns parsed JSON (or None on empty body)."""
    if params:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
    data = json.dumps(body).encode() if body is not None else None
    headers = {"User-Agent": UA, "Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    for attempt in range(1, tries + 1):
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read()
                return json.loads(raw) if raw.strip() else None
        except urllib.error.HTTPError as e:
            raw = e.read().decode(errors="replace")
            retryable = e.code == 429 or e.code >= 500
            if not retryable or attempt == tries:
                safe_url = url.split("?")[0]
                sys.exit(f"HTTP {e.code} from {method} {safe_url}: {raw[:300]}")
            wait = float(e.headers.get("Retry-After") or 0)
            if not wait:
                try:
                    wait = float(json.loads(raw).get("retry_after", 0))
                except (ValueError, AttributeError):
                    wait = 0
            time.sleep(min(wait or 2 ** attempt, 120))
        except urllib.error.URLError as e:
            if attempt == tries:
                sys.exit(f"network error calling {url.split('?')[0]}: {e.reason}")
            time.sleep(2 ** attempt)


def chunks(seq, n):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


# ---------- sources ----------

def read_games(path):
    if not path.exists():
        sys.exit(f"games file not found: {path}")
    seen, out = set(), []
    for line in path.read_text(encoding="utf-8").splitlines():
        title = line.strip()
        if title and not title.startswith("#") and title.lower() not in seen:
            seen.add(title.lower())
            out.append(title)
    if not out:
        sys.exit(f"{path} has no game titles")
    return out


def resolve_shops(key, country, wanted):
    """Map shop titles -> ITAD shop IDs using the live shop list (no hardcoded IDs)."""
    shops = http("GET", f"{ITAD}/service/shops/v1", {"key": key, "country": country})
    by_title = {s["title"].lower(): s for s in shops}
    out = {}
    for name in wanted:
        s = by_title.get(name.lower())
        if not s:
            sys.exit(f"shop '{name}' not found for country {country}. "
                     f"Available: {', '.join(sorted(x['title'] for x in shops))}")
        out[s["id"]] = s["title"]
    return out


def itad_ids_from_titles(key, titles):
    """Returns ({itad_id: title}, [titles ITAD could not match])."""
    matched, unmatched = {}, []
    for part in chunks(titles, BATCH):
        res = http("POST", f"{ITAD}/lookup/id/title/v1", {"key": key}, part) or {}
        for title in part:
            gid = res.get(title)
            if gid:
                matched[gid] = title
            else:
                unmatched.append(title)
    return matched, unmatched


def current_deals(key, country, shop_ids, gids):
    """{gid: {"historyLow": int|None, "deals": [deal, ...]}} - discounted prices only."""
    out = {}
    params = {"key": key, "country": country, "deals": "true",
              "shops": ",".join(str(s) for s in shop_ids)}
    for part in chunks(gids, BATCH):
        for g in http("POST", f"{ITAD}/games/prices/v3", params, part) or []:
            low = ((g.get("historyLow") or {}).get("all") or {}).get("amountInt")
            out[g["id"]] = {"historyLow": low, "deals": g.get("deals") or []}
    return out


def game_info(key, gid):
    info = http("GET", f"{ITAD}/games/info/v2", {"key": key, "id": gid}) or {}
    return {
        "title": info.get("title"),
        "url": (info.get("urls") or {}).get("game"),
        "image": (info.get("assets") or {}).get("banner300")
                 or (info.get("assets") or {}).get("boxart"),
    }


# ---------- output ----------

def money(m):
    return f"{m['amount']:,.2f} {m['currency']}"


def deal_line(deal, history_low):
    line = (f"**{deal['shop']['name']}** — {money(deal['price'])} "
            f"~~{money(deal['regular'])}~~ (-{deal['cut']}%)")
    tags = []
    price = deal["price"]["amountInt"]
    if history_low is not None and price <= history_low:
        tags.append("all-time low")
    elif (deal.get("storeLow") or {}).get("amountInt") is not None \
            and price <= deal["storeLow"]["amountInt"]:
        tags.append("store low")
    if deal.get("expiry"):
        try:
            ts = int(datetime.fromisoformat(deal["expiry"].replace("Z", "+00:00")).timestamp())
            tags.append(f"ends <t:{ts}:R>")
        except ValueError:
            pass
    if deal.get("url"):
        line += f" · [open]({deal['url']})"
    return line + (" · " + " · ".join(tags) if tags else "")


def post_discord(webhook, embeds, dry_run):
    for part in chunks(embeds, 10):  # Discord: max 10 embeds per message
        if dry_run:
            print(json.dumps({"embeds": part}, indent=2, ensure_ascii=False))
        else:
            http("POST", webhook, {"wait": "true"}, {"username": "Wishlist Deals", "embeds": part})
            time.sleep(1)


def main():
    key = env("ITAD_API_KEY")
    dry_run = os.environ.get("DRY_RUN") == "1"
    webhook = os.environ.get("DISCORD_WEBHOOK_URL") if dry_run else env("DISCORD_WEBHOOK_URL")
    country = env("COUNTRY", "IN").upper()
    wanted = [s.strip() for s in env("SHOPS", "Steam,Epic Game Store").split(",") if s.strip()]
    min_cut = int(env("MIN_CUT", "1"))
    state_path = Path(env("STATE_FILE", "state.json"))
    titles = read_games(Path(env("GAMES_FILE", "games.txt")))

    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    notified = state.get("notified", {})        # {gid: {shop_id(str): amountInt}}
    meta = state.get("meta", {})                # {gid: {title, url, image}}
    warned = set(state.get("unmatched", []))    # titles already reported as not found

    shops = resolve_shops(key, country, wanted)
    gid_to_title, unmatched = itad_ids_from_titles(key, titles)
    gids = sorted(gid_to_title)
    print(f"games: {len(titles)} in file, {len(gids)} matched on ITAD; shops: {shops}")
    for t in unmatched:
        print(f"WARN: no ITAD match for '{t}'", file=sys.stderr)

    embeds = []
    # A typo in games.txt would otherwise fail silently, so report each bad title once.
    new_unmatched = [t for t in unmatched if t not in warned]
    if new_unmatched:
        embeds.append({
            "title": "Not found on IsThereAnyDeal",
            "description": ("These titles in the games file didn't match any game, so they "
                            "aren't being tracked. Check the spelling:\n"
                            + "\n".join(f"- {t}" for t in new_unmatched))[:4096],
            "color": 0xED4245,
        })

    prices = current_deals(key, country, list(shops), gids) if gids else {}

    new_notified = {}
    for gid in gids:
        entry = prices.get(gid, {"historyLow": None, "deals": []})
        deals = [d for d in entry["deals"]
                 if d["shop"]["id"] in shops and d.get("cut", 0) >= min_cut]
        if not deals:
            continue  # not on sale -> dropped from state, so the next sale re-notifies
        prev = notified.get(gid, {})
        new_notified[gid] = {str(d["shop"]["id"]): d["price"]["amountInt"] for d in deals}
        fresh = [d for d in deals
                 if str(d["shop"]["id"]) not in prev
                 or d["price"]["amountInt"] < prev[str(d["shop"]["id"])]]
        if not fresh:
            continue
        if gid not in meta or not meta[gid].get("title"):
            meta[gid] = game_info(key, gid)
        m = meta[gid]
        deals.sort(key=lambda d: d["price"]["amountInt"])
        embed = {
            "title": (m.get("title") or gid_to_title[gid])[:256],
            "description": "\n".join(deal_line(d, entry["historyLow"]) for d in deals)[:4096],
            "color": 0x57F287,
        }
        if m.get("url"):
            embed["url"] = m["url"]
        if m.get("image"):
            embed["thumbnail"] = {"url": m["image"]}
        embeds.append(embed)

    print(f"on sale: {len(new_notified)} games, "
          f"new/dropped since last run: {len(embeds) - bool(new_unmatched)}")
    post_discord(webhook, embeds, dry_run)
    if not dry_run:
        meta = {g: v for g, v in meta.items() if g in gid_to_title}
        state_path.write_text(json.dumps(
            {"notified": new_notified, "meta": meta, "unmatched": sorted(unmatched)},
            indent=1, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
