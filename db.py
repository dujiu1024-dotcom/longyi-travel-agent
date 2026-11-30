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
    n = 0
    for v in visits:
        cur = con.execute("INSERT OR IGNORE INTO visits(t,kind,method,from_name,text,cards,ip_country,city) VALUES (?,?,?,?,?,?,?,?)",
            (v.get("t"), v.get("kind"), v.get("method"), v.get("from"), v.get("text"), json.dumps(v.get("cards") or []), v.get("ip_country"), v.get("city")))
        n += cur.rowcount
    return n

def recent_visits(con, n=300):
    rows = con.execute("SELECT t,kind,method,from_name,text,cards,ip_country,city FROM visits ORDER BY t DESC LIMIT ?", (n,)).fetchall()
    total = con.execute("SELECT COUNT(*) FROM visits").fetchone()[0]
    by = dict(con.execute("SELECT kind, COUNT(*) FROM visits GROUP BY kind").fetchall())
    return {"total": total, "by_kind": by, "visits": [dict(t=r[0], kind=r[1], method=r[2], **{"from": r[3]}, text=r[4], cards=json.loads(r[5] or "[]"), ip_country=r[6], city=r[7]) for r in rows]}

def add_lap(con, lap): con.execute("INSERT OR REPLACE INTO laps VALUES (?,?)", (lap["t"], json.dumps(lap)))
def laps(con, n=500): return [json.loads(d) for (d,) in con.execute("SELECT doc FROM (SELECT rowid AS r, doc FROM laps ORDER BY rowid DESC LIMIT ?) ORDER BY r", (n,))]
