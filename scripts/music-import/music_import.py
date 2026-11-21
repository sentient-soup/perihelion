#!/usr/bin/env python3
"""YouTube Music -> one deduped song list -> MusicBrainz -> Lidarr, with a Jellyfin coverage ratchet.

Stdlib only, except `collect` (ytmusicapi). Every stage reads/writes ./data (gitignored), rerunnable.

  login [--auth F]             One-time YT Music login (needs `pip install ytmusicapi`): paste request
                               headers from a signed-in music.youtube.com tab, end with Enter, Ctrl-Z,
                               Enter. Writes data/browser.json, a login credential kept in gitignored data/.
  collect [CSV...] [--auth F]  Liked Music + every library playlist (+ any Takeout CSVs given)
                               -> data/collection.csv: one row per unique song, with a Sources
                               column naming every list it came from. This is the record.
  resolve CSV... [--limit N]   collection.csv -> data/tracks.json (MusicBrainz candidates).
                               Raw MB results are cached in data/mb-cache.json: rescoring is free,
                               Ctrl-C loses nothing, and a rerun only fetches what is missing.
  review [--port 8765]         Local page to accept / reject / pick / override each match.
                               Writes data/decisions.json.
  push [--apply] [--limit N]   Chosen release groups -> Lidarr. Dry run unless --apply; both list
       [--no-search]           the exact songs/albums. First test: `push --limit 5`, then add --apply.
                               --no-search monitors without searching indexers (Soularr picks
                               up Lidarr's Wanted list instead): no indexer API limits.
  check                        Jellyfin library vs tracks.json. Prints coverage, writes
                               data/missing.csv, exits 1 if any previously-found track is gone.
                               (Deleted something on purpose? Remove data/check-state.json.)
  selftest

What gets pushed: rows scoring >= AUTO, plus anything accepted in review. Undecided
review/unresolved rows are never pushed. Review is optional: skipping it just leaves those out.

Env: LIDARR_URL, LIDARR_API_KEY, JELLYFIN_URL, JELLYFIN_API_KEY,
     MB_CONTACT (optional, goes in the MusicBrainz User-Agent as they request).
"""
import argparse, csv, difflib, hashlib, http.server, json, os, re, sys, time
import unicodedata, urllib.error, urllib.parse, urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATA = HERE / "data"
COLLECTION, TRACKS, CACHE, DECISIONS, STATE = (DATA / n for n in (
    "collection.csv", "tracks.json", "mb-cache-v2.json", "decisions.json", "check-state.json"))
# ponytail: bump the cache filename whenever trim() keeps new fields (v2 added release dates);
# the old file is just dead weight and safe to delete.
AUTO, REVIEW = 90, 70  # confidence cutoffs: >= AUTO pushes unreviewed, < REVIEW is "unresolved"
UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"


def load_json(p, default):
    return json.loads(p.read_text("utf-8")) if p.exists() else default


def save_json(p, obj):
    DATA.mkdir(exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), "utf-8")
    tmp.replace(p)  # atomic, so Ctrl-C mid-write never corrupts the file


# ---------- normalisation / parsing ----------

FEAT = re.compile(r"[(\[]?\b(?:feat|ft|featuring)\b\.?[^)\]]*[)\]]?", re.I)
NOISE = re.compile(r"[(\[][^)\]]*\b(?:remaster(?:ed)?|official|video|lyrics?|audio|hd|hq|free download|out now|explicit)\b[^)\]]*[)\]]", re.I)


def clean_title(s):
    """Drop feat./video/remaster noise but keep remix/edit tags: a remix is a different recording."""
    return " ".join(NOISE.sub(" ", FEAT.sub(" ", s)).split()) or s


def norm(s):
    s = "".join(c for c in unicodedata.normalize("NFKD", s or "") if not unicodedata.combining(c)).casefold()
    s = clean_title(s).replace("&", " and ")
    return " ".join(re.sub(r"[\W_]+", " ", s).split())


def sim(a, b):
    a, b = norm(a), norm(b)
    return difflib.SequenceMatcher(None, a, b).ratio() if a and b else 0.0


def artist_names(artists):
    """'Said The Sky, Kerli' -> itself plus each piece. Keeps the whole for 'Earth, Wind & Fire'."""
    return [n for a in artists for n in (a, *re.split(r",\s*|\s+&\s+|\s+(?:feat|ft)\.?\s+", a, flags=re.I)) if n.strip()]


def parse_upload(title, artist):
    """2012-era rip filenames: 'Artist - Title (junk).mp3', 'Title by Artist', '[Genre] - A - T'."""
    t = re.sub(r"\.(mp3|m4a|flac|wav|ogg)$", "", title.strip(), flags=re.I).lstrip("▶ ")
    t = re.sub(r"^\[[^\]]*\]\s*-?\s*", "", t)  # leading [Dubstep] / [Official Video]
    t = re.sub(r"\s*-?\s*(out now!?|free download|lyrics|\S+\.net exclusive)\s*$", "", NOISE.sub(" ", t), flags=re.I).strip()
    parts = re.split(r"\s*-\s+", t)
    if len(parts) == 1:
        m = re.match(r"(.+?)\s+by\s+([^()\[\]]+?)(\s*[(\[].*)?$", t)
        if m:  # 'Cygnus by Kruewl'
            return (m[1] + (m[3] or "")).strip(), artist or m[2].strip()
        return t, artist
    t = re.sub(r"\s+by\s+[^()\[\]]+$", "", t)  # 'A - T by Uploader': uploader, not artist
    parts = re.split(r"\s*-\s+", t)
    if artist and sim(parts[0], artist) < 0.6:
        return t, artist  # tagged file whose real title contains ' - '
    return " - ".join(parts[1:]), artist or parts[0]


def parse_duration(s):  # '2m11.265s' -> 131.265
    return sum(float(n) * {"h": 3600, "m": 60, "s": 1}[u] for n, u in re.findall(r"([\d.]+)([hms])", s or "")) or None


def load_rows(paths):
    rows = []
    for p in paths:
        with open(p, encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f):
                sources = r["Sources"].split("; ") if r.get("Sources") else [Path(p).name]
                if "Video ID" in r:  # collection.csv or Takeout 'music library songs.csv'
                    artists = [r[f"Artist Name {i}"] for i in range(1, 6) if r.get(f"Artist Name {i}")]
                    row = dict(key=r["Video ID"], source="library", title=r["Song Title"], album=r["Album Title"], artists=artists)
                else:  # Takeout 'music uploads metadata.csv'
                    title, artist = parse_upload(r["Song Title"], r["Artist Name 1"])
                    raw = "|".join((r["Song Title"], r["Artist Name 1"], r["Album Title"]))
                    row = dict(key="up:" + hashlib.sha1(raw.encode()).hexdigest()[:12], source="upload", raw=r["Song Title"],
                               title=title, album=r["Album Title"], length=parse_duration(r.get("Duration")),
                               artists=list(dict.fromkeys(a for a in (artist, r.get("Artist Name 2")) if a)))
                rows.append({**row, "sources": sources})
    return merge(rows)


def merge(rows):
    """Dedupe by video ID, then by normalised title + first artist (album cut vs music video).
    The first occurrence keeps its metadata; sources are unioned so nothing is lost."""
    out, alias = {}, {}
    for r in rows:
        k = alias.get(r["key"]) or (cache_key(r) if r["title"] else r["key"])
        alias[r["key"]] = k
        if k in out:
            out[k]["sources"] = list(dict.fromkeys(out[k]["sources"] + r["sources"]))
        else:
            out[k] = r
    return list(out.values())


def login(auth):
    # ytmusicapi's own `ytmusicapi browser` CLI does the same, but its .exe lands in the user
    # Scripts folder, which often isn't on PATH. Calling setup() directly sidesteps that.
    from ytmusicapi import setup
    DATA.mkdir(exist_ok=True)
    setup(filepath=str(auth))
    print(f"saved {auth} (a login credential: keep it in data/, never commit or share it)")


def collect(auth, csvs):
    if not Path(auth).exists():
        sys.exit(f"{auth} missing: run `python music_import.py login` first")
    from ytmusicapi import YTMusic  # only this command needs it: pip install ytmusicapi
    yt = YTMusic(str(auth))
    # LM = Liked Music (auto-generated, absent from Takeout). SE = podcast 'Episodes for later'.
    lists = [("Liked Music", "LM")] + [(p["title"], p["playlistId"]) for p in yt.get_library_playlists(limit=None)
                                       if p["playlistId"] not in ("LM", "SE")]
    rows = []
    for name, pid in lists:
        tracks = yt.get_playlist(pid, limit=None)["tracks"]  # limit=None = every track
        print(f"  {len(tracks):5}  {name}")  # eyeball this: saved auto-mixes would add songs that aren't your taste
        for s in tracks:
            title, artists = s.get("title") or "", [a["name"] for a in s.get("artists") or []]
            key = s.get("videoId") or "yt:" + hashlib.sha1(f"{title}|{artists}".encode()).hexdigest()[:12]
            rows.append(dict(key=key, source="library", title=title, album=(s.get("album") or {}).get("name") or "",
                             artists=artists, sources=[name]))
    songs = merge(rows + load_rows(csvs))
    DATA.mkdir(exist_ok=True)
    with open(COLLECTION, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["Video ID", "Song Title", "Album Title"] + [f"Artist Name {i}" for i in range(1, 6)] + ["Sources"])
        for s in songs:
            a = s["artists"][:5]
            w.writerow([s["key"], s["title"], s["album"], *a, *[""] * (5 - len(a)), "; ".join(s["sources"])])
    print(f"{len(rows)} playlist entries + {len(csvs)} CSVs -> {len(songs)} unique songs in {COLLECTION}")


# ---------- MusicBrainz ----------

_last_call = 0.0


def mb_search(title, artist, album):
    global _last_call
    esc = lambda s: re.sub(r'([+\-&|!(){}\[\]^"~*?:\\/])', r"\\\1", s)
    q = f"recording:({esc(clean_title(title))})" + (f" AND artist:({esc(clean_title(artist))})" if artist else "")
    q += f" release:({esc(album)})" if album else ""  # optional clause: boosts the studio cut, doesn't filter
    url = "https://musicbrainz.org/ws/2/recording?" + urllib.parse.urlencode({"query": q, "limit": 25, "fmt": "json"})
    ua = f"perihelion-music-import/0.1 ( {os.environ.get('MB_CONTACT', 'personal library import')} )"
    for attempt in range(6):
        time.sleep(max(0.0, _last_call + 1.1 - time.time()))  # MB allows 1 req/s
        _last_call = time.time()
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": ua}), timeout=30) as r:
                return [trim(rec) for rec in json.load(r).get("recordings", [])]
        except urllib.error.HTTPError as e:
            if e.code not in (429, 500, 502, 503, 504):
                raise
        except (urllib.error.URLError, TimeoutError):
            pass
        time.sleep(2 ** attempt)
    raise RuntimeError(f"MusicBrainz kept failing for {q}")


def trim(rec):  # keep only what scoring needs; the full payload would make the cache ~50MB
    return {"id": rec["id"], "title": rec.get("title", ""), "length": rec.get("length"),
            "credit": [[c["name"], c.get("joinphrase", ""), c["artist"]["id"]] for c in rec.get("artist-credit", [])],
            "releases": [{"title": rel.get("title", ""), "status": rel.get("status"), "date": rel.get("date"), "rg": {
                "id": rel["release-group"]["id"], "title": rel["release-group"].get("title") or rel.get("title", ""),
                "primary": rel["release-group"].get("primary-type"), "secondary": rel["release-group"].get("secondary-types", [])}}
                for rel in rec.get("releases", []) if "release-group" in rel]}


BAD_SECONDARY = {"Compilation", "DJ-mix", "Live", "Mixtape/Street"}  # Lidarr handles Various Artists poorly


def pick_rg(releases, album, today=None):
    today = today or time.strftime("%Y-%m-%d")

    def score(rel):
        rg, date = rel["rg"], rel.get("date") or ""
        # Lidarr won't grab an album that isn't out yet (a liked pre-release single would otherwise
        # point at its upcoming album). Partial dates like '2026' compare as released: fine.
        timing = -8 if date > today else -2 if not date else 0
        return ({"Album": 3, "EP": 2, "Single": 2}.get(rg["primary"], 0) + 2 * (rel["status"] == "Official") + timing
                - 6 * bool(BAD_SECONDARY & set(rg["secondary"])) + 3 * (bool(album) and norm(rel["title"]) == norm(album)))
    best = max(releases, key=score, default=None)
    return best and {"id": best["rg"]["id"], "title": best["rg"]["title"], "score": score(best),
                     "type": " + ".join([best["rg"]["primary"] or "?"] + best["rg"]["secondary"])}


def candidate(rec, row):
    credit = "".join(n + j for n, j, _ in rec["credit"])
    names = [credit] + [n for n, _, _ in rec["credit"]]
    a = max((sim(q, n) for q in artist_names(row["artists"]) for n in names), default=0.0)
    conf = 100 * (0.6 * sim(row["title"], rec["title"]) + 0.4 * a)
    if row.get("length") and rec["length"]:
        d = abs(row["length"] - rec["length"] / 1000)
        conf += 5 if d < 5 else -10 if d > 30 else 0
    return {"recording": rec["id"], "title": rec["title"], "artist": credit,
            "rg": pick_rg(rec["releases"], row["album"]), "conf": max(0, min(100, round(conf)))}


def score_row(row, recs):
    # Studio and live cuts are separate recordings with identical titles; release quality breaks the tie
    cands = sorted((c for c in (candidate(r, row) for r in recs) if c["rg"]), key=lambda c: (-c["conf"], -c["rg"]["score"]))
    row["candidates"] = cands[:3]
    top = cands[0]["conf"] if cands else 0
    if top >= AUTO and any(s in cands[0]["rg"]["type"] for s in BAD_SECONDARY):
        top = AUTO - 1  # only found on a compilation / DJ mix: a human should look before Lidarr gets it
    row["status"] = "auto" if top >= AUTO else "review" if top >= REVIEW else "unresolved"


def cache_key(row):
    return f"{norm(row['title'])}|{norm(row['artists'][0]) if row['artists'] else ''}"


def resolve(paths, limit=None):
    rows, cache = load_rows(paths), load_json(CACHE, {})
    todo = [r for r in rows if r["title"] and cache_key(r) not in cache][:limit]
    for i, r in enumerate(todo, 1):
        cache[cache_key(r)] = mb_search(r["title"], r["artists"][0] if r["artists"] else "", r["album"])
        if i % 25 == 0 or i == len(todo):
            save_json(CACHE, cache)
            print(f"  {i}/{len(todo)} fetched", flush=True)
    for r in rows:
        if r["title"] and cache_key(r) in cache:
            score_row(r, cache[cache_key(r)])
        else:
            r["candidates"], r["status"] = [], "unresolved" if not r["title"] else "pending"
    save_json(TRACKS, rows)
    counts = {s: sum(r["status"] == s for r in rows) for s in ("auto", "review", "unresolved", "pending")}
    print(f"{len(rows)} unique tracks: {counts}")


# ---------- decisions (shared by push / check / review) ----------

def chosen(row, decisions):
    """The candidate to act on, or None. Undecided review/unresolved rows are not trusted."""
    d = decisions.get(row["key"])
    if d is None:
        return row["candidates"][0] if row["status"] == "auto" else None
    if d["action"] == "reject":
        return None
    if d.get("rg"):
        return {"recording": None, "rg": {"id": d["rg"], "title": "(manual)", "type": "?"}}
    i = d.get("choice", 0)
    return row["candidates"][i] if i < len(row["candidates"]) else None


def review(port):
    tracks = load_json(TRACKS, None) or sys.exit("run resolve first")
    keys = {t["key"] for t in tracks}

    class H(http.server.BaseHTTPRequestHandler):
        def reply(self, code, body=b"", ctype="text/plain"):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/data":
                body = {"tracks": tracks, "decisions": load_json(DECISIONS, {}), "auto": AUTO}
                return self.reply(200, json.dumps(body, ensure_ascii=False).encode(), "application/json")
            self.reply(200, (HERE / "review.html").read_bytes(), "text/html; charset=utf-8")

        def do_POST(self):
            # JSON content type forces a CORS preflight, so other sites can't post here
            if self.path != "/decide" or self.headers.get("Content-Type") != "application/json":
                return self.reply(400, b"bad request")
            d = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if d.get("key") not in keys or d.get("action") not in (None, "accept", "reject") \
                    or (d.get("rg") and not re.fullmatch(UUID, d["rg"])):
                return self.reply(400, b"bad key, action or release-group id")
            decisions = load_json(DECISIONS, {})
            if d.get("action"):
                decisions[d["key"]] = {k: d[k] for k in ("action", "choice", "rg") if d.get(k) is not None}
            else:
                decisions.pop(d["key"], None)
            save_json(DECISIONS, decisions)
            self.reply(204)

        def log_message(self, *a):
            pass

    print(f"review at http://127.0.0.1:{port}  (Ctrl-C to stop)")
    http.server.HTTPServer(("127.0.0.1", port), H).serve_forever()


# ---------- Lidarr ----------

def lidarr(method, path, body=None):
    url = os.environ.get("LIDARR_URL", "http://localhost:8686").rstrip("/") + "/api/v1" + path
    req = urllib.request.Request(url, method=method, data=None if body is None else json.dumps(body).encode(),
                                 headers={"X-Api-Key": os.environ["LIDARR_API_KEY"], "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as r:
        raw = r.read()
        return json.loads(raw) if raw else None


def push(tracks, decisions, apply, limit, search=True, wait=180):
    picks = {}  # release group -> first (track, candidate) that chose it, for the printout
    for t in tracks:
        if c := chosen(t, decisions):
            picks.setdefault(c["rg"]["id"], (t, c))
    albums = {a["foreignAlbumId"]: a for a in lidarr("GET", "/album")}
    artist_list = lidarr("GET", "/artist")
    artists = {a["foreignArtistId"] for a in artist_list}
    watched = {a["id"] for a in artist_list if a["monitored"]}

    def done(g):  # Lidarr only lists as Wanted / auto-searches when album AND artist are monitored
        a = albums.get(g)
        return bool(a and a["monitored"] and a["artistId"] in watched)

    todo = [g for g in picks if not done(g)][:limit]
    print(f"{len(picks)} release groups chosen; {len(todo)} to monitor this run:")
    for g in todo[:50]:
        t, c = picks[g]
        print(f"  {', '.join(t['artists'])} - {t['title']}  ->  {c['rg']['title']} ({c['rg']['type']})  {g}")
    if len(todo) > 50:
        print(f"  ... and {len(todo) - 50} more")
    if not apply:
        print("dry run. Rerun with --apply to change Lidarr.")
        return
    root = lidarr("GET", "/rootfolder")[0]  # its default profiles are used for new artists
    by_artist, failed, pending, added = {}, [], [], 0
    for g in todo:
        if g in albums:
            continue
        hit = (lidarr("GET", "/album/lookup?term=" + urllib.parse.quote("lidarr:" + g)) or [None])[0]
        if not hit:
            failed.append(g)
            continue
        by_artist.setdefault(hit["artist"]["foreignArtistId"], (hit["artist"], []))[1].append(g)
    for fid, (art, gs) in by_artist.items():
        if fid in artists:  # artist known but album absent: refreshing, or excluded by metadata profile
            pending += gs
            continue
        try:
            # monitor "none" + albumsToMonitor = only these albums. Lidarr also reads "none" as
            # "artist unmonitored" whatever "monitored" says; that's fixed via the editor below.
            lidarr("POST", "/artist", {**art, "rootFolderPath": root["path"], "monitored": True, "monitorNewItems": "none",
                                       "qualityProfileId": root["defaultQualityProfileId"],
                                       "metadataProfileId": root["defaultMetadataProfileId"],
                                       "addOptions": {"monitor": "none", "albumsToMonitor": gs, "searchForMissingAlbums": False}})
            added += 1
        except urllib.error.HTTPError as e:
            print(f"  add {art.get('artistName')} failed: {e.code} {e.read()[:200]!r}")
            failed += gs
    # A new artist's albums only exist once Lidarr's refresh finishes (~10-20s each): wait for them.
    expect = {g for fid, (_, gs) in by_artist.items() if fid not in artists for g in gs} - set(failed)
    deadline = time.time() + wait
    while expect - albums.keys() and time.time() < deadline:
        time.sleep(5)
        albums = {a["foreignAlbumId"]: a for a in lidarr("GET", "/album")}
    pending += sorted(expect - albums.keys())
    ready = [albums[g] for g in todo if g in albums]
    fixed = sorted({a["artistId"] for a in ready} - watched)
    if fixed:  # artist monitored, monitorNewItems stays "none": no discography creep
        lidarr("PUT", "/artist/editor", {"artistIds": fixed, "monitored": True})
    if ready:
        ids = [a["id"] for a in ready]
        lidarr("PUT", "/album/monitor", {"albumIds": ids, "monitored": True})
        if search:  # --no-search: leave them in Wanted for Soularr, no indexer API calls
            lidarr("POST", "/command", {"name": "AlbumSearch", "albumIds": ids})
    print(f"monitored{'+searched' if search else ' (no search)'} {len(ready)} albums ({len(fixed)} artists switched to monitored), added {added} artists, "
          f"{len(pending)} pending (rerun later; if they stick, the metadata profile likely excludes that type), "
          f"{len(failed)} failed")


# ---------- Jellyfin coverage ratchet ----------

def check():
    tracks = load_json(TRACKS, None) or sys.exit("run resolve first")
    url = os.environ.get("JELLYFIN_URL", "http://localhost:8096").rstrip("/") + "/Items?" + urllib.parse.urlencode(
        {"IncludeItemTypes": "Audio", "Recursive": "true", "Fields": "ProviderIds", "EnableImages": "false"})
    req = urllib.request.Request(url, headers={"Authorization": f'MediaBrowser Token="{os.environ["JELLYFIN_API_KEY"]}"'})
    with urllib.request.urlopen(req, timeout=120) as r:
        items = json.load(r)["Items"]
    found = sorted(t["key"] for t in tracks if have(t, items_index(items)))
    total = len(tracks)
    print(f"coverage: {len(found)}/{total} ({100 * len(found) / total:.1f}%)")
    with open(DATA / "missing.csv", "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["key", "title", "artists", "album", "status"])
        fs = set(found)
        w.writerows([t["key"], t["title"], "; ".join(t["artists"]), t["album"], t["status"]] for t in tracks if t["key"] not in fs)
    lost = set(load_json(STATE, {"found": []})["found"]) - set(found)
    if lost:
        print(f"REGRESSION: {len(lost)} tracks were present before and are gone:")
        for t in tracks:
            if t["key"] in lost:
                print(f"  {', '.join(t['artists'])} - {t['title']}")
        sys.exit(1)  # state left untouched, so this keeps failing until fixed or reset
    save_json(STATE, {"found": found, "count": len(found), "at": time.strftime("%Y-%m-%d %H:%M")})


_index_cache = {}


def items_index(items):
    if id(items) not in _index_cache:
        ids = {v for it in items for v in (it.get("ProviderIds") or {}).values()}
        names = {(norm(it.get("Name")), norm(a)) for it in items
                 for a in artist_names((it.get("Artists") or []) + [it.get("AlbumArtist") or ""])}
        _index_cache[id(items)] = (ids, names)
    return _index_cache[id(items)]


def have(t, index):
    """Recording MBID (Lidarr tags files with it) first, then normalised title + any artist."""
    ids, names = index
    if ids & {c["recording"] for c in t["candidates"]}:
        return True
    return any((norm(t["title"]), norm(a)) in names for a in artist_names(t["artists"]))


# ---------- self-check ----------

def selftest():
    assert norm("Wave (feat. Kali Uchis)") == "wave"
    assert norm("U Don’t Know (Slander Remix)") != norm("U Don't Know")  # remix kept distinct
    assert norm("Light It Up (feat. Nyla & Fuse ODG) [4B Remix]") == "light it up 4b remix"
    assert norm("Ichiban") and norm("一番") == "一番"  # non-latin titles must not normalise to ""
    assert parse_upload("▶ Martin Solveig - The Night Out (Madeon Remix) by Madeon.mp3", "") == ("The Night Out (Madeon Remix)", "Martin Solveig")
    assert parse_upload("[Dubstep] - Au5 - Blossom [Monstercat EP Release].mp3", "") == ("Blossom [Monstercat EP Release]", "Au5")
    assert parse_upload("Cygnus by Kruewl", "Kruewl") == ("Cygnus", "Kruewl")
    assert parse_upload("Ke$ha - Take It Off (Official Music Video).mp3", "") == ("Take It Off", "Ke$ha")
    assert parse_upload("Fade into Darkness (SirensCeol Remix)", "Avicii") == ("Fade into Darkness (SirensCeol Remix)", "Avicii")
    assert parse_duration("2m11.265s") == 131.265 and parse_duration("2m20s") == 140
    rel = lambda t, p, s=(), st="Official", d="2020-01-01": {"title": t, "status": st, "date": d,
                                                            "rg": {"id": t, "title": t, "primary": p, "secondary": list(s)}}
    # Trouble Trouble: liked pre-release single must beat its not-yet-out album
    assert pick_rg([rel("Trouble Mountain", "Album", d="2026-11-13"), rel("Trouble Trouble", "Single", d="2026-09-01")],
                   "", today="2026-11-10")["id"] == "Trouble Trouble"
    assert pick_rg([rel("Mountain", "Album", d="2026-11-13")], "", today="2026-11-10")["id"] == "Mountain"  # only option: keep it
    assert pick_rg([rel("Uncaged 7", "Album", ["Compilation"]), rel("Trigger", "Single")], "Uncaged 7")["id"] == "Trigger"
    assert pick_rg([rel("Single", "Single"), rel("The Album", "Album")], "The Album")["id"] == "The Album"
    row = {"key": "k", "title": "Trigger", "artists": ["KUURO"], "album": "", "length": None}
    rec = {"id": "r1", "title": "Trigger", "length": None, "credit": [["KUURO", "", "a1"]], "releases": [rel("Trigger", "Single")]}
    live = {**rec, "id": "r0", "releases": [rel("Live at X", "Album", ["Live"])]}
    score_row(row, [live, rec])  # MB returned the live cut first; the studio single must still win
    assert row["status"] == "auto" and chosen(row, {})["recording"] == "r1"
    comp = {**row}
    score_row(comp, [{**rec, "releases": [rel("Uncaged 7", "Album", ["Compilation"])]}])
    assert comp["candidates"][0]["conf"] == 100 and comp["status"] == "review"  # compilation-only never auto
    assert chosen(row, {"k": {"action": "reject"}}) is None
    assert chosen({**row, "status": "review"}, {}) is None  # undecided review rows never pushed
    assert chosen(row, {"k": {"action": "accept", "rg": "x"}})["rg"]["id"] == "x"
    a = dict(key="v1", title="Trigger", album="", artists=["KUURO"], sources=["Liked Music"])
    m = merge([a, {**a, "sources": ["Gym"]}, {**a, "key": "v2", "title": "Trigger (Official Video)", "sources": ["Drive"]},
               {**a, "key": "v3", "title": "Other", "sources": ["Gym"]}])
    assert [(r["key"], r["sources"]) for r in m] == [("v1", ["Liked Music", "Gym", "Drive"]), ("v3", ["Gym"])]
    items = [{"Name": "Trigger", "Artists": ["KUURO"], "ProviderIds": {}}]
    assert have(row, items_index(items)) and not have({**row, "title": "Other", "candidates": []}, items_index(items))
    # push vs a fake Lidarr in the 2026-11-10 state: album monitored, artist not -> nothing was ever searched
    global lidarr
    real, calls = lidarr, []
    lib = {"/album": [{"id": 7, "foreignAlbumId": "Trigger", "monitored": True, "artistId": 1}],
           "/artist": [{"id": 1, "foreignArtistId": "a1", "monitored": False}],
           "/rootfolder": [{"path": "/data/music", "defaultQualityProfileId": 3, "defaultMetadataProfileId": 1}]}
    lidarr = lambda m, p, b=None: calls.append((m, p, b)) or (lib.get(p) if m == "GET" else None)
    try:
        push([row], {}, apply=True, limit=None)
        writes = [(m, p, b) for m, p, b in calls if m != "GET"]
        assert ("PUT", "/artist/editor", {"artistIds": [1], "monitored": True}) in writes
        assert ("POST", "/command", {"name": "AlbumSearch", "albumIds": [7]}) in writes
        calls[:] = []
        push([row], {}, apply=True, limit=None, search=False)  # --no-search: monitor, never hit indexers
        assert not any(p == "/command" for _, p, _ in calls) and any(p == "/album/monitor" for _, p, _ in calls)
        lib["/artist"][0]["monitored"], calls[:] = True, []
        push([row], {}, apply=True, limit=None)  # both monitored now: rerun must not touch Lidarr
        assert all(m == "GET" for m, _, _ in calls)
    finally:
        lidarr = real
    print("selftest ok")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("resolve"); p.add_argument("csv", nargs="+"); p.add_argument("--limit", type=int)
    p = sub.add_parser("login"); p.add_argument("--auth", default=DATA / "browser.json")
    p = sub.add_parser("collect"); p.add_argument("csv", nargs="*"); p.add_argument("--auth", default=DATA / "browser.json")
    p = sub.add_parser("review"); p.add_argument("--port", type=int, default=8765)
    p = sub.add_parser("push"); p.add_argument("--apply", action="store_true"); p.add_argument("--limit", type=int)
    p.add_argument("--no-search", dest="search", action="store_false", help="monitor only; Soularr / RSS do the finding")
    sub.add_parser("check"); sub.add_parser("selftest")
    a = ap.parse_args()
    {"login": lambda: login(a.auth), "collect": lambda: collect(a.auth, a.csv), "resolve": lambda: resolve(a.csv, a.limit), "review": lambda: review(a.port), "push": lambda: push(load_json(TRACKS, []), load_json(DECISIONS, {}), a.apply, a.limit, a.search),
     "check": check, "selftest": selftest}[a.cmd]()
