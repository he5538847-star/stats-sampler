"""Hourly integer sampler.

Reads an upstream catalogue described entirely by the SAMPLER_CONFIG secret and
writes one compact gzip CSV per run (id,views,likes,comments) plus the run's
real UTC timestamp to a private data repository. No names or titles are kept.
"""
import base64, csv, gzip, hashlib, io, json, os, re, sys, time
from datetime import datetime, timezone, timedelta

import httpx
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

CFG = json.loads(os.environ["SAMPLER_CONFIG"])
INTERVAL = float(CFG.get("interval", 0.25))
PAGE = int(CFG.get("page_size", 80))
HOT = int(os.environ.get("HOT", CFG.get("hot", 500)))
LOG = []


def md5(t): return hashlib.md5(t.encode()).hexdigest()


def unpad_decrypt(raw, key):
    d = Cipher(algorithms.AES(key.encode()), modes.ECB()).decryptor()
    p = d.update(raw) + d.finalize()
    n = p[-1] if p else 0
    if not 1 <= n <= 16 or p[-n:] != bytes([n]) * n:
        raise ValueError("pad")
    return p[:-n]


def b64(t):
    t = re.sub(r"\s+", "", t).replace("-", "+").replace("_", "/")
    return base64.b64decode(t + "=" * (-len(t) % 4))


class Upstream:
    def __init__(self):
        self.http = httpx.Client(timeout=15, headers={"user-agent": CFG["ua"]}, follow_redirects=True)
        self.hosts = self._hosts()
        self.last = 0.0
        self.calls = self.throttled = self.failed = 0

    def _hosts(self):
        for url in CFG["host_lists"]:
            try:
                txt = re.sub(r"[^A-Za-z0-9+/=]", "", self.http.get(url, timeout=10).text)
                hs = [h.strip().removeprefix("https://").rstrip("/") for h in json.loads(unpad_decrypt(b64(txt), md5(CFG["host_seed"])))["Server"]]
                if hs:
                    return hs
            except Exception:
                continue
        return list(CFG["fallback_hosts"])

    def get(self, path, **params):
        err = None
        for attempt in range(len(self.hosts) * 2):
            host = self.hosts[attempt % len(self.hosts)]
            wait = self.last + INTERVAL - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self.last = time.monotonic()
            ts = str(int(time.time()))
            self.calls += 1
            try:
                r = self.http.get(f"https://{host}{path}", params=params,
                                  headers={"token": md5(ts + CFG["version"]), "tokenparam": f"{ts},{CFG['version']}"})
                if r.status_code in (403, 429, 503):
                    self.throttled += 1
                    time.sleep(min(60, 2 ** attempt))
                    err = r.status_code
                    continue
                body = r.json()
                data = body.get("data") if isinstance(body, dict) else None
                if isinstance(data, str) and data:
                    for seed in CFG["seeds"]:
                        try:
                            return json.loads(unpad_decrypt(b64(data), md5(ts + seed)))
                        except Exception:
                            continue
                    raise ValueError("decode")
                return data if data is not None else body
            except Exception as exc:
                err = type(exc).__name__
                self.hosts.append(self.hosts.pop(self.hosts.index(host)))
                time.sleep(min(10, 1 + attempt))
        self.failed += 1
        return None


ADDED = {}
CAT = {}  # id -> category title, from listings (韓漫 / 單本 / 同人 / 短篇 ...)


def listing(up, order, limit=None, since=None):
    """Ids from a listing order: the first `limit`, or every item added on/after `since`
    (pages are scanned until fewer than a fifth of a page is that recent)."""
    out, prev = [], None
    for page in range(1, 126):
        d = up.get(CFG["list_path"], page=page, c="", o=order) or {}
        items = d.get("content") or []
        ids = [str(i.get("id")) for i in items]
        for i in items:
            CAT[str(i.get("id"))] = ((i.get("category") or {}).get("title") or "")
        if not ids or ids == prev:
            break
        prev = ids
        if since is None:
            out.extend(ids)
            if len(out) >= limit:
                return out[:limit]
            continue
        for i in items:
            ADDED[str(i.get("id"))] = str(i.get("adddate") or "")
        fresh = [str(i.get("id")) for i in items if str(i.get("adddate") or "") >= since]
        out.extend(fresh)
        if len(fresh) < len(items) / 5:
            break
    return out


def num(v):
    try:
        return int(str(v).replace(",", ""))
    except Exception:
        return ""


def main():
    now = datetime.now(timezone.utc)
    up = Upstream()
    recent_cut = (now - timedelta(hours=48)).date().isoformat()
    month_cut = (now - timedelta(days=30)).date().isoformat()
    full = now.hour % 12 == 0 or os.environ.get("FULL") == "1"
    week_cut = (now - timedelta(days=7)).date().isoformat()
    newest = listing(up, "mr", since=month_cut if full else week_cut)
    # 7-day tier: new non-韩漫 works (同人/单本/短篇) every hour so they get 24h/7d deltas;
    # 韩漫 older than 48 h are sampled every 3rd hour only (they dominate the list and are
    # also covered by the hot tier), which pays for the extra calls at the same pace.
    def keep(i):
        return full or "韓漫" not in CAT.get(i, "") or now.hour % 3 == 0 or ADDED.get(i, "") >= recent_cut
    # The weekly/daily orders now return only a handful of items; top up from the monthly and
    # all-time most-viewed lists so the hot tier really holds HOT works.
    hot, have = [], set()
    for order in (CFG.get("hot_order", "mv_w"), "mv_m", "mv"):
        if len(hot) >= HOT:
            break
        for i in listing(up, order, limit=HOT):
            if i not in have and len(hot) < HOT:
                have.add(i); hot.append(i)
    seen, ids = set(), []
    newest = [i for i in newest if keep(i)]
    hot = [i for i in hot if "韓漫" not in CAT.get(i, "") or now.hour % 3 == 0 or full]
    for i in hot + newest:
        if i and i not in seen:
            seen.add(i); ids.append(i)
    rows = []
    for i in ids:
        a = up.get(CFG["detail_path"], id=i)
        if not isinstance(a, dict):
            continue
        rows.append((i, int(time.time()), num(a.get("total_views")), num(a.get("likes")), num(a.get("comment_total"))))
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["id", "t", "views", "likes", "comments"])
    w.writerows(rows)
    stamp = now.strftime("%Y-%m-%dT%H%MZ")
    body = gzip.compress(buf.getvalue().encode(), mtime=0)
    meta = dict(run=stamp, started=int(now.timestamp()), finished=int(time.time()), works=len(rows), listed=len(ids),
                full=full, calls=up.calls, throttled=up.throttled, failed=up.failed)
    put(f"{CFG['out_dir']}/{now:%Y-%m-%d}/{stamp}.csv.gz", body, f"sample {stamp}")
    append_daily(f"{CFG['out_dir']}/daily/{now:%Y-%m-%d}.csv.gz", rows, f"daily {stamp}")
    print(json.dumps(meta))
    with open(os.environ.get("GITHUB_STEP_SUMMARY", os.devnull), "a") as f:
        f.write(json.dumps(meta) + "\n")


def _gh():
    return os.environ["DATA_REPO"], {"authorization": f"Bearer {os.environ['DATA_TOKEN']}", "accept": "application/vnd.github+json"}


def append_daily(path, rows, message):
    """One file per day with every run's rows (id,t,views,likes,comments), for cheap loading."""
    repo, h = _gh()
    for _ in range(3):
        g = httpx.get(f"https://api.github.com/repos/{repo}/contents/{path}", headers=h, timeout=60)
        sha, old = None, b""
        if g.status_code == 200:
            sha = g.json()["sha"]
            raw = httpx.get(f"https://api.github.com/repos/{repo}/contents/{path}", timeout=60,
                            headers={**h, "accept": "application/vnd.github.raw"}).content
            old = gzip.decompress(raw)
        buf = io.StringIO()
        w = csv.writer(buf)
        if not old:
            w.writerow(["id", "t", "views", "likes", "comments"])
        w.writerows(rows)
        body = {"message": message, "content": base64.b64encode(gzip.compress(old + buf.getvalue().encode(), mtime=0)).decode()}
        if sha:
            body["sha"] = sha
        r = httpx.put(f"https://api.github.com/repos/{repo}/contents/{path}", headers=h, json=body, timeout=60)
        if r.status_code in (200, 201):
            return
    sys.exit("daily append failed")


def put(path, data, message):
    repo, h = _gh()
    r = httpx.put(f"https://api.github.com/repos/{repo}/contents/{path}", timeout=60, headers=h,
                  json={"message": message, "content": base64.b64encode(data).decode()})
    if r.status_code not in (200, 201):
        sys.exit(f"write failed: HTTP {r.status_code}")


if __name__ == "__main__":
    main()
