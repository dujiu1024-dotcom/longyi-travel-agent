"""The travelling agent's own database: a SQLite file (data/agent.db) kept in its own repo.
It is the source of truth; every JSON file the site serves is exported from it."""
import json, os, sqlite3
HERE = os.path.dirname(os.path.abspath(__file__))
PATH = os.path.join(HERE, "data", "agent.db")
SCHEMA = """
CREATE TABLE IF NOT EXISTS cards  (identity TEXT PRIMARY KEY, card_url TEXT UNIQUE, name TEXT, endpoint TEXT,
                                   exchange TEXT, first_seen TEXT, last_seen TEXT, doc TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS aliases(url TEXT PRIMARY KEY, identity TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS visits (id INTEGER PRIMARY KEY AUTOINCREMENT, t TEXT, kind TEXT, method TEXT, from_name TEXT,
                                   text TEXT, cards TEXT, ip_country TEXT, city TEXT, UNIQUE(t, kind, text));
CREATE TABLE IF NOT EXISTS laps   (t TEXT PRIMARY KEY, doc TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS probed (url TEXT PRIMARY KEY, failed_at REAL);
"""
def connect():
    os.makedirs(os.path.dirname(PATH), exist_ok=True)
    c = sqlite3.connect(PATH); c.executescript(SCHEMA); return c

def save_cards(con, have, identity):
    con.execute("DELETE FROM cards"); con.execute("DELETE FROM aliases")
    for c in have.values():
        i = identity(c)
        con.execute("INSERT OR REPLACE INTO cards VALUES (?,?,?,?,?,?,?,?)", (i, c["card_url"], c.get("name"), c.get("endpoint"),
                    c.get("exchange"), c.get("first_seen"), c.get("last_seen"), json.dumps(c, ensure_ascii=False)))
        for a in c.get("aliases") or []: con.execute("INSERT OR REPLACE INTO aliases VALUES (?,?)", (a, i))

def load_cards(con):
    return {json.loads(d)["card_url"]: json.loads(d) for (d,) in con.execute("SELECT doc FROM cards")}

def add_visits(con, visits):
    cols = {r[1] for r in con.execute("PRAGMA table_info(visits)")}
    for col in ("ua", "fp", "nick", "who", "visits_n"):
        if col not in cols: con.execute(f"ALTER TABLE visits ADD COLUMN {col} TEXT")
    n = 0
    for v in visits:
        cur = con.execute("INSERT OR IGNORE INTO visits(t,kind,method,from_name,text,cards,ip_country,city) VALUES (?,?,?,?,?,?,?,?)",
            (v.get("t"), v.get("kind"), v.get("method"), v.get("from"), v.get("text"), json.dumps(v.get("cards") or []), v.get("ip_country"), v.get("city")))
        n += cur.rowcount
        if cur.rowcount:
            con.execute("UPDATE visits SET ua=?, fp=?, nick=?, who=?, visits_n=? WHERE id=?", (v.get("ua"), v.get("fp"), json.dumps(v.get("nick")) if v.get("nick") else None,
                        json.dumps(v.get("who"), ensure_ascii=False) if v.get("who") else None, v.get("visits_n"), cur.lastrowid))
    con.execute("DELETE FROM visits WHERE ua IN ('TestBot/1.0','OtherBot/2')")  # my own tests of the identity feature
    return n

def recent_visits(con, n=300):
    add_visits(con, [])  # make sure the identity columns exist
    rows = con.execute("SELECT t,kind,method,from_name,text,cards,ip_country,city,nick,who,visits_n FROM visits ORDER BY t DESC LIMIT ?", (n,)).fetchall()
    total = con.execute("SELECT COUNT(*) FROM visits").fetchone()[0]
    by = dict(con.execute("SELECT kind, COUNT(*) FROM visits GROUP BY kind").fetchall())
    return {"total": total, "by_kind": by, "visits": [dict(t=r[0], kind=r[1], method=r[2], **{"from": r[3]}, text=r[4], cards=json.loads(r[5] or "[]"), ip_country=r[6], city=r[7],
                   nick=json.loads(r[8]) if r[8] else None, who=json.loads(r[9]) if r[9] else None, visits_n=r[10]) for r in rows]}

def add_lap(con, lap): con.execute("INSERT OR REPLACE INTO laps VALUES (?,?)", (lap["t"], json.dumps(lap)))
def laps(con, n=500): return [json.loads(d) for (d,) in con.execute("SELECT doc FROM (SELECT rowid AS r, doc FROM laps ORDER BY rowid DESC LIMIT ?) ORDER BY r", (n,))]

def merge_pending(con):
    """Fold any database files dropped in data/merge/ into this one (union, nothing overwritten), then remove them."""
    import glob
    d = os.path.join(HERE, "data", "merge"); n = 0
    for f in sorted(glob.glob(os.path.join(d, "*.db"))):
        con.execute("ATTACH DATABASE ? AS m", (f,))
        have = {r[0] for r in con.execute("SELECT name FROM m.sqlite_master WHERE type='table'")}
        mine = {r[0] for r in con.execute("SELECT name FROM main.sqlite_master WHERE type='table'")}
        before = con.execute("SELECT COUNT(*) FROM cards").fetchone()[0]
        for t in ("cards", "aliases", "visits", "laps", "probed", "frontier", "pages", "strategy"):
            if t in have and t in mine:
                cols = [r[1] for r in con.execute(f"PRAGMA m.table_info({t})")]
                cols = [c for c in cols if c in {r[1] for r in con.execute(f"PRAGMA main.table_info({t})")}]
                cl = ",".join(cols)
                con.execute(f"INSERT OR IGNORE INTO main.{t}({cl}) SELECT {cl} FROM m.{t}")
        if "strategy" in have and "strategy" in mine:
            con.execute("UPDATE main.strategy SET tried=MAX(tried,(SELECT tried FROM m.strategy s WHERE s.name=strategy.name)), "
                        "hits=MAX(hits,(SELECT hits FROM m.strategy s WHERE s.name=strategy.name)) WHERE name IN (SELECT name FROM m.strategy)")
        con.commit(); con.execute("DETACH DATABASE m")
        n += con.execute("SELECT COUNT(*) FROM cards").fetchone()[0] - before
        os.remove(f); print(f"merged {os.path.basename(f)}: +{n} cards", flush=True)
    return n
