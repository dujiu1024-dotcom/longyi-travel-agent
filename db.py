"""The network cruiser's own database: a SQLite file (data/agent.db) kept in its own repo.
It is the source of truth; every JSON file the site serves is exported from it."""
import datetime, json, os, re, sqlite3, urllib.parse
import runtime_metrics
HERE = os.path.dirname(os.path.abspath(__file__))
PATH = os.environ.get("AGENT_DB_PATH") or os.path.join(HERE, "data", "agent.db")


def ensure_traffic_hours(con):
    con.execute("CREATE TABLE IF NOT EXISTS traffic_hours("
                "day TEXT NOT NULL, hour INTEGER NOT NULL, "
                "hits INTEGER NOT NULL DEFAULT 0, "
                "estimated INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(day, hour))")
    cols = {r[1] for r in con.execute("PRAGMA table_info(traffic_hours)")}
    if "estimated" not in cols:
        # Backfilled hours (reconstructed from another table) are marked so the
        # chart never presents them as if they came from the access log.
        con.execute("ALTER TABLE traffic_hours ADD COLUMN estimated INTEGER NOT NULL DEFAULT 0")


def save_traffic_hours(con, day, hours, estimated=0):
    """Persist one day's per-hour counts; max-merge so a smaller read never wins.

    `estimated=1` marks a reconstruction. A later real count that is at least as
    large clears the flag; a real count that is smaller keeps the estimate.
    """
    ensure_traffic_hours(con)
    rows = [(day, int(h), int(v), int(estimated)) for h, v in (hours or {}).items()]
    con.executemany("INSERT INTO traffic_hours(day, hour, hits, estimated) VALUES(?,?,?,?) "
                    "ON CONFLICT(day, hour) DO UPDATE SET "
                    "estimated=CASE WHEN excluded.hits > hits THEN excluded.estimated "
                    "ELSE estimated END, hits=max(hits, excluded.hits)", rows)
    con.commit()


def load_traffic_hours(con, day):
    """{hour: (hits, estimated)} for one UTC+8 day."""
    ensure_traffic_hours(con)
    return {int(h): (int(n), bool(e)) for h, n, e in
            con.execute("SELECT hour, hits, estimated FROM traffic_hours WHERE day=?", (day,))}


def prune_traffic(days=15, root=None):
    """Drop traffic and browser-beacon lines older than `days`.

    Returns how many live traffic lines were kept (beacon rows are pruned with
    the same cutoff and never surfaced separately)."""
    base = os.path.join(root or HERE, "data")
    cutoff = (datetime.datetime.now(datetime.timezone.utc)
              - datetime.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    kept = 0
    for name in ("traffic.jsonl", "human.jsonl"):
        full = os.path.join(base, name)
        for path in (full, full + ".1"):
            try:
                with open(path, encoding="utf-8") as f:
                    lines = f.readlines()
            except OSError:
                continue
            good = []
            for line in lines:
                try:
                    if (json.loads(line).get("t") or "") >= cutoff:
                        good.append(line)
                except Exception:
                    continue
            tmp = path + ".tmp"
            try:
                with open(tmp, "w", encoding="utf-8") as f:
                    f.writelines(good)
                os.replace(tmp, path)
            except OSError:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                continue
            if name == "traffic.jsonl" and path == full:
                kept = len(good)
    return kept
SCHEMA = """
CREATE TABLE IF NOT EXISTS cards  (identity TEXT PRIMARY KEY, card_url TEXT UNIQUE, name TEXT, endpoint TEXT,
                                   exchange TEXT, first_seen TEXT, last_seen TEXT, doc TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS aliases(url TEXT PRIMARY KEY, identity TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS visits (id INTEGER PRIMARY KEY AUTOINCREMENT, t TEXT, kind TEXT, method TEXT, from_name TEXT,
                                   text TEXT, cards TEXT, ip_country TEXT, city TEXT,
                                   text_zh TEXT, text_en TEXT, trans TEXT, trans_at TEXT,
                                   quality TEXT, quality_note TEXT, quality_at TEXT,
                                   UNIQUE(t, kind, text));
CREATE TABLE IF NOT EXISTS laps   (t TEXT PRIMARY KEY, doc TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS probed (url TEXT PRIMARY KEY, failed_at REAL);
CREATE TABLE IF NOT EXISTS verifications (
    id TEXT PRIMARY KEY, subject_url TEXT UNIQUE, subject_name TEXT,
    result TEXT, level TEXT, confidence REAL, checked_at TEXT,
    record TEXT NOT NULL, signature TEXT, signature_alg TEXT, key_id TEXT,
    created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT, t TEXT NOT NULL, visitor TEXT,
    text TEXT NOT NULL, lang TEXT, intent TEXT, confidence REAL,
    reply TEXT, sources TEXT, UNIQUE(t, text));
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY, t TEXT NOT NULL, method TEXT, state TEXT,
    request TEXT, result TEXT, updated TEXT,
    caller_url TEXT, caller_name TEXT, caller_verified INTEGER);
CREATE TABLE IF NOT EXISTS reads (
    id INTEGER PRIMARY KEY AUTOINCREMENT, t TEXT NOT NULL, path TEXT NOT NULL,
    kind TEXT, subject TEXT, agent_url TEXT, agent_name TEXT, provider TEXT,
    verified INTEGER DEFAULT 0, method TEXT, evidence TEXT, ua TEXT, ip_hash TEXT,
    UNIQUE(t, path, agent_url, subject));
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, t REAL NOT NULL, type TEXT NOT NULL, doc TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS card_geo (
    card_url TEXT PRIMARY KEY, host TEXT, ip TEXT, cc TEXT, city TEXT,
    lat REAL, lon REAL, source TEXT, resolved_at TEXT);
CREATE TABLE IF NOT EXISTS geo_names (city TEXT PRIMARY KEY, zh TEXT NOT NULL, cc TEXT, updated TEXT);
CREATE TABLE IF NOT EXISTS probe_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT, subject_url TEXT NOT NULL, checked_at TEXT NOT NULL,
    network TEXT, status TEXT, http_status INTEGER, note TEXT, retry_after INTEGER);
CREATE TABLE IF NOT EXISTS authorization_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, action TEXT NOT NULL,
    subject_type TEXT NOT NULL, subject TEXT NOT NULL, card_url TEXT, domain TEXT,
    status_before TEXT, status_after TEXT, actor TEXT, ip TEXT, user_agent TEXT,
    token_id TEXT, method TEXT, note TEXT);
CREATE INDEX IF NOT EXISTS idx_authorization_events_at ON authorization_events(at DESC);
CREATE INDEX IF NOT EXISTS idx_authorization_events_subject ON authorization_events(subject, at DESC);
CREATE TABLE IF NOT EXISTS authorization_stops (
    subject_type TEXT NOT NULL, subject TEXT NOT NULL, active INTEGER DEFAULT 1,
    created_at TEXT, updated_at TEXT, actor TEXT, ip TEXT, note TEXT, prior TEXT,
    PRIMARY KEY(subject_type, subject));
CREATE TABLE IF NOT EXISTS authorization_nonces (
    nonce TEXT PRIMARY KEY, used_at TEXT NOT NULL, action TEXT, subject TEXT);
CREATE TABLE IF NOT EXISTS diary (
    date TEXT PRIMARY KEY, title TEXT, body TEXT, basis TEXT, model TEXT,
    generated_at TEXT, status TEXT, error TEXT, title_en TEXT, body_en TEXT, translated_at TEXT);
CREATE TABLE IF NOT EXISTS diary_milestones (
    date TEXT, node_key TEXT, title TEXT, body TEXT, basis TEXT, model TEXT,
    generated_at TEXT, status TEXT, error TEXT, title_en TEXT, body_en TEXT, translated_at TEXT,
    PRIMARY KEY (date, node_key));
CREATE INDEX IF NOT EXISTS idx_card_geo_host ON card_geo(host);
CREATE INDEX IF NOT EXISTS idx_verifications_checked ON verifications(checked_at DESC);
CREATE INDEX IF NOT EXISTS idx_probe_history_url ON probe_history(subject_url, checked_at DESC);
CREATE INDEX IF NOT EXISTS idx_messages_t ON messages(t DESC);
CREATE INDEX IF NOT EXISTS idx_events_t ON events(t DESC);
CREATE INDEX IF NOT EXISTS idx_reads_t ON reads(t DESC);
CREATE INDEX IF NOT EXISTS idx_reads_agent ON reads(agent_url);
"""
def connect():
    os.makedirs(os.path.dirname(PATH), exist_ok=True)
    c = runtime_metrics.connect(PATH, timeout=30)
    c.execute("PRAGMA journal_mode=WAL"); c.execute("PRAGMA busy_timeout=20000")
    if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='cards'").fetchone():
        c.executescript(SCHEMA)
    elif not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='card_geo'").fetchone():
        c.execute("CREATE TABLE IF NOT EXISTS card_geo (card_url TEXT PRIMARY KEY, host TEXT, ip TEXT, cc TEXT, "
                  "city TEXT, lat REAL, lon REAL, source TEXT, resolved_at TEXT)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_card_geo_host ON card_geo(host)")
    # Message translations are filled in by the worker; older databases need the columns.
    cols = {r[1] for r in c.execute("PRAGMA table_info(visits)")}
    # nick is read by the encounters CTE, not only by recent_visits(); relying
    # on add_visits([]) from that unrelated page left older/new schemas broken.
    for col in ("text_zh", "text_en", "trans", "trans_at", "quality", "quality_note", "quality_at",
                "who", "nick", "visits_n"):
        if col not in cols:
            c.execute(f"ALTER TABLE visits ADD COLUMN {col} TEXT")
    c.execute("CREATE TABLE IF NOT EXISTS geo_names (city TEXT PRIMARY KEY, zh TEXT NOT NULL, "
              "cc TEXT, updated TEXT)")
    # Append-only probe trail, used to promote repeated failures to unreachable.
    c.execute("CREATE TABLE IF NOT EXISTS probe_history ("
              "id INTEGER PRIMARY KEY AUTOINCREMENT, subject_url TEXT NOT NULL, checked_at TEXT NOT NULL, "
              "network TEXT, status TEXT, http_status INTEGER, note TEXT)")
    hcols = {r[1] for r in c.execute("PRAGMA table_info(probe_history)")}
    if "retry_after" not in hcols:
        c.execute("ALTER TABLE probe_history ADD COLUMN retry_after INTEGER")
    c.execute("CREATE INDEX IF NOT EXISTS idx_probe_history_url ON probe_history(subject_url, checked_at DESC)")
    # Learned skill-call templates: the same skill shape is reused on the next
    # card instead of re-discovering it from scratch.
    c.execute("CREATE TABLE IF NOT EXISTS skill_adapters ("
              "skill_key TEXT PRIMARY KEY, mode TEXT, template TEXT, "
              "last_ok_at TEXT, attempts INTEGER, note TEXT)")
    c.execute("CREATE TABLE IF NOT EXISTS probe_requests ("
              "subject_url TEXT PRIMARY KEY, status TEXT, requested_at TEXT, channel TEXT, "
              "contact TEXT, reply TEXT, note TEXT, updated_at TEXT)")
    # Public authorization actions are append-only: who did what, to which
    # card/domain, from which IP.  Domain stops survive new card discovery.
    c.execute("CREATE TABLE IF NOT EXISTS authorization_events ("
              "id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, action TEXT NOT NULL, "
              "subject_type TEXT NOT NULL, subject TEXT NOT NULL, card_url TEXT, domain TEXT, "
              "status_before TEXT, status_after TEXT, actor TEXT, ip TEXT, user_agent TEXT, "
              "token_id TEXT, method TEXT, note TEXT)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_authorization_events_at ON authorization_events(at DESC)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_authorization_events_subject "
              "ON authorization_events(subject, at DESC)")
    c.execute("CREATE TABLE IF NOT EXISTS authorization_stops ("
              "subject_type TEXT NOT NULL, subject TEXT NOT NULL, active INTEGER DEFAULT 1, "
              "created_at TEXT, updated_at TEXT, actor TEXT, ip TEXT, note TEXT, prior TEXT, "
              "PRIMARY KEY(subject_type, subject))")
    c.execute("CREATE TABLE IF NOT EXISTS authorization_nonces ("
              "nonce TEXT PRIMARY KEY, used_at TEXT NOT NULL, action TEXT, subject TEXT)")
    # One generated diary entry per UTC+8 day; older databases gain the table on connect.
    c.execute("CREATE TABLE IF NOT EXISTS diary ("
              "date TEXT PRIMARY KEY, title TEXT, body TEXT, basis TEXT, model TEXT, "
              "generated_at TEXT, status TEXT, error TEXT, title_en TEXT, body_en TEXT, translated_at TEXT)")
    # Milestone entries live in their own table so a milestone on 2026-12-02
    # does not overwrite the curated narrative diary row for that same day.
    c.execute("CREATE TABLE IF NOT EXISTS diary_milestones ("
              "date TEXT, node_key TEXT, title TEXT, body TEXT, basis TEXT, model TEXT, "
              "generated_at TEXT, status TEXT, error TEXT, title_en TEXT, body_en TEXT, translated_at TEXT, "
              "PRIMARY KEY (date, node_key))")
    # Machine reads (who read which credential/API surface) and task callers.
    c.execute("CREATE TABLE IF NOT EXISTS reads ("
              "id INTEGER PRIMARY KEY AUTOINCREMENT, t TEXT NOT NULL, path TEXT NOT NULL, "
              "kind TEXT, subject TEXT, agent_url TEXT, agent_name TEXT, provider TEXT, "
              "verified INTEGER DEFAULT 0, method TEXT, evidence TEXT, ua TEXT, ip_hash TEXT, "
              "UNIQUE(t, path, agent_url, subject))")
    c.execute("CREATE INDEX IF NOT EXISTS idx_reads_t ON reads(t DESC)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_reads_agent ON reads(agent_url)")
    tcols = {r[1] for r in c.execute("PRAGMA table_info(tasks)")}
    for col, decl in (("caller_url", "TEXT"), ("caller_name", "TEXT"), ("caller_verified", "INTEGER")):
        if col not in tcols:
            c.execute(f"ALTER TABLE tasks ADD COLUMN {col} {decl}")
    # Append-only credential history is additive; no old row is rewritten.
    try:
        import credential_versions
        credential_versions.ensure_schema(c)
    except Exception:
        # Read-only/build connections may not be allowed to create tables.
        # Explicit migration/write paths surface the real error when needed.
        pass
    return c


def add_probe_history(con, subject_url, checked_at, status_key, network=None, http_status=None,
                      note=None, retry_after=None):
    """Record one check. Kept short so the worker never holds the write lock."""
    if not subject_url or not checked_at:
        return
    con.execute("INSERT INTO probe_history(subject_url, checked_at, network, status, http_status, note, retry_after) "
                "VALUES (?,?,?,?,?,?,?)",
                (subject_url, checked_at, network, status_key, http_status, (note or "")[:500],
                 int(retry_after) if retry_after else None))


def get_skill_adapter(con, skill_key):
    """One learned call template, or None."""
    try:
        row = con.execute("SELECT mode, template, last_ok_at, attempts, note FROM skill_adapters "
                          "WHERE skill_key=?", (skill_key,)).fetchone()
    except Exception:
        return None
    if not row:
        return None
    try:
        body = json.loads(row[1] or "{}")
    except Exception:
        body = {}
    return {"mode": row[0], "template": body, "last_ok_at": row[2],
            "attempts": row[3] or 0, "note": row[4] or ""}


def save_skill_adapter(con, skill_key, mode, template, ok=False, note=""):
    """Remember the envelope that worked (or the one we validated) per skill."""
    import time
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    old = get_skill_adapter(con, skill_key) or {}
    con.execute(
        "INSERT OR REPLACE INTO skill_adapters(skill_key, mode, template, last_ok_at, attempts, note) "
        "VALUES (?,?,?,?,?,?)",
        (skill_key, mode, json.dumps(template or {}, ensure_ascii=False),
         now if ok else (old.get("last_ok_at") or ""), int(old.get("attempts") or 0) + 1,
         (note or "")[:300]),
    )


def get_probe_request(con, subject_url):
    try:
        row = con.execute("SELECT status, requested_at, channel, contact, reply, note, updated_at "
                          "FROM probe_requests WHERE subject_url=?", (subject_url,)).fetchone()
    except Exception:
        return None
    if not row:
        return None
    keys = ("status", "requested_at", "channel", "contact", "reply", "note", "updated_at")
    return dict(zip(keys, row))


def set_probe_request(con, subject_url, **fields):
    """Upsert one authorization request trail (never loses an earlier timestamp)."""
    import time
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    old = get_probe_request(con, subject_url) or {}
    row = {k: old.get(k) or "" for k in
           ("status", "requested_at", "channel", "contact", "reply", "note", "updated_at")}
    for k in row:
        if fields.get(k) is not None and str(fields[k]) != "":
            row[k] = str(fields[k])
    if fields.get("status") in ("requested", "authorized", "denied") and not row["requested_at"]:
        row["requested_at"] = now
    row["updated_at"] = now
    con.execute("INSERT OR REPLACE INTO probe_requests(subject_url, status, requested_at, channel, "
                "contact, reply, note, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                (subject_url, row["status"], row["requested_at"], row["channel"],
                 row["contact"], row["reply"], row["note"], row["updated_at"]))
    return row


def list_probe_requests(con, limit=200):
    try:
        rows = con.execute("SELECT subject_url, status, requested_at, channel, contact, reply, note, "
                           "updated_at FROM probe_requests ORDER BY updated_at DESC LIMIT ?",
                           (int(limit),)).fetchall()
    except Exception:
        return []
    keys = ("subject_url", "status", "requested_at", "channel", "contact", "reply", "note", "updated_at")
    return [dict(zip(keys, r)) for r in rows]


def add_authorization_event(con, *, action, subject_type, subject, card_url="", domain="",
                            status_before="", status_after="", actor="", ip="", user_agent="",
                            token_id="", method="", note=""):
    """Append one public-action audit row; returns its id."""
    import time
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    cur = con.execute(
        "INSERT INTO authorization_events(at, action, subject_type, subject, card_url, domain, "
        "status_before, status_after, actor, ip, user_agent, token_id, method, note) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (now, action, subject_type, subject, card_url, domain, status_before, status_after,
         actor[:160], ip[:64], (user_agent or "")[:300], token_id[:32], method[:16], (note or "")[:500]))
    return cur.lastrowid


def list_authorization_events(con, subject="", limit=200):
    sql = ("SELECT id, at, action, subject_type, subject, card_url, domain, status_before, "
           "status_after, actor, ip, user_agent, token_id, method, note FROM authorization_events")
    args = []
    if subject:
        sql += " WHERE subject=?"
        args.append(subject)
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(int(limit))
    try:
        rows = con.execute(sql, args).fetchall()
    except Exception:
        return []
    keys = ("id", "at", "action", "subject_type", "subject", "card_url", "domain", "status_before",
            "status_after", "actor", "ip", "user_agent", "token_id", "method", "note")
    return [dict(zip(keys, r)) for r in rows]


def get_authorization_stop(con, subject_type, subject):
    try:
        row = con.execute("SELECT subject_type, subject, active, created_at, updated_at, actor, ip, "
                          "note, prior FROM authorization_stops WHERE subject_type=? AND subject=?",
                          (subject_type, subject)).fetchone()
    except Exception:
        return None
    if not row:
        return None
    keys = ("subject_type", "subject", "active", "created_at", "updated_at", "actor", "ip", "note", "prior")
    return dict(zip(keys, row))


def set_authorization_stop(con, subject_type, subject, *, active=True, actor="", ip="", note="", prior=""):
    import time
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    old = get_authorization_stop(con, subject_type, subject) or {}
    con.execute("INSERT OR REPLACE INTO authorization_stops(subject_type, subject, active, created_at, "
                "updated_at, actor, ip, note, prior) VALUES (?,?,?,?,?,?,?,?,?)",
                (subject_type, subject, 1 if active else 0, old.get("created_at") or now, now,
                 actor[:160], ip[:64], (note or "")[:500], prior or old.get("prior") or ""))
    return get_authorization_stop(con, subject_type, subject)


def clear_authorization_stop(con, subject_type, subject):
    return set_authorization_stop(con, subject_type, subject, active=False)


def consume_authorization_nonce(con, nonce, *, action="", subject=""):
    """One-shot nonce: True the first time, False on replay."""
    import time
    if not nonce:
        return False
    try:
        con.execute("INSERT INTO authorization_nonces(nonce, used_at, action, subject) VALUES (?,?,?,?)",
                    (nonce, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), action, subject))
        return True
    except sqlite3.IntegrityError:
        return False


def authorization_nonce_used(con, nonce):
    try:
        return bool(con.execute("SELECT 1 FROM authorization_nonces WHERE nonce=?", (nonce,)).fetchone())
    except Exception:
        return False


def active_stops(con, subject_type="domain"):
    try:
        return [r[0] for r in con.execute(
            "SELECT subject FROM authorization_stops WHERE subject_type=? AND active=1",
            (subject_type,))]
    except Exception:
        return []


def domain_of(url):
    try:
        return (urllib.parse.urlparse(str(url or "")).hostname or "").lower().strip(".")
    except Exception:
        return ""


def host_matches_domain(host, domain):
    host = (host or "").lower().strip(".")
    domain = (domain or "").lower().strip(".")
    return bool(host and domain) and (host == domain or host.endswith("." + domain))



def probe_history(con, subject_url, limit=12):
    """Newest-first trail for one subject, ready for status.network_unreachable()."""
    try:
        rows = con.execute("SELECT checked_at, network, status FROM probe_history "
                           "WHERE subject_url=? ORDER BY checked_at DESC, id DESC LIMIT ?",
                           (subject_url, int(limit))).fetchall()
    except Exception:
        return []
    return [{"checked_at": r[0], "network": r[1], "status": r[2]} for r in rows]

AUTHORIZATION_FIELDS = (
    "probe_authorization", "authorization_updated_at", "authorization_source",
    "authorization_domain", "auth_paused",
)


def card_probe_blocked(con, card_url):
    """Authoritative stop check immediately before an outbound probe.

    The in-memory card used by a worker can predate a /deny or /stop request.
    Read the current persisted document on the same connection instead of
    trusting that snapshot. Domain stops are also checked here so a stop that
    arrives between queue selection and the HTTP request is honoured.
    """
    url = str(card_url or "")
    if not url or con is None:
        return False
    try:
        try:
            row = con.execute("SELECT doc FROM cards WHERE card_url=?", (url,)).fetchone()
        except sqlite3.OperationalError as exc:
            # Small unit-test schemas often contain only the table under test.
            # A missing optional cards table means no card-level decision;
            # other database errors still fail closed below.
            if "no such table: cards" in str(exc).lower():
                row = None
            else:
                raise
        if row:
            doc = json.loads(row[0])
            if str(doc.get("probe_authorization") or "").lower() == "denied" or doc.get("auth_paused"):
                return True
        host = domain_of(url)
        return any(host_matches_domain(host, domain) for domain in active_stops(con, "domain"))
    except Exception:
        # A transient database read error must not bypass an earlier stop.
        return True


def _preserve_authorization(doc, old, new):
    """Merge authorization decisions independently of probe evidence time.

    `terminal` is also set for invalid endpoints, so only preserve it when the
    stored decision was a denial/pause. An explicit authorize/deny transition
    always carries a newer authorization_updated_at and wins over stale worker
    data, regardless of exchanged_at.
    """
    old_at = str(old.get("authorization_updated_at") or "")
    new_at = str(new.get("authorization_updated_at") or "")
    winner = old if old_at and old_at >= new_at else (new if new_at else None)
    if winner is not None:
        for key in AUTHORIZATION_FIELDS:
            if key in winner:
                doc[key] = winner[key]
            elif key in doc:
                doc.pop(key, None)
    denied = str(doc.get("probe_authorization") or "").lower() == "denied"
    if denied or doc.get("auth_paused"):
        doc["auth_paused"] = True
        doc["terminal"] = True
    elif winner is not None and (old.get("auth_paused") or new.get("auth_paused")
                                 or old.get("probe_authorization") == "denied"
                                 or new.get("probe_authorization") == "denied"):
        # Explicit reauthorization removes only the pause it created. A
        # terminal state independently retained by the winning probe evidence
        # (for example an invalid endpoint) remains untouched.
        doc.pop("auth_paused", None)
        if not winner.get("terminal"):
            doc.pop("terminal", None)
    return doc


_PRIVATE_ENDPOINT_RX = re.compile(
    r"^(?:https?://)?(?:localhost|127(?:\.\d{1,3}){3}|0\.0\.0\.0|\[::1\]|"
    r"10(?:\.\d{1,3}){3}|192\.168(?:\.\d{1,3}){2}|"
    r"172\.(?:1[6-9]|2\d|3[01])(?:\.\d{1,3}){2})(?::\d+)?(?:[/?#]|$)", re.I)


def _is_private_endpoint(url):
    """True if the endpoint points at localhost, RFC1918 or loopback.

    These are almost always demo/POC cards committed to a repo unchanged.
    We mark the card terminal rather than drop it silently — the row can't
    be mistaken for a real service, and selfcheck won't false-alert on
    `localhost:8000` once `terminal=True` stops it being exported.
    """
    if not url:
        return False
    try:
        hp = urllib.parse.urlparse(str(url)).hostname or ""
    except Exception:
        hp = ""
    if not hp:
        return False
    hp_l = hp.lower().rstrip(".")
    if hp_l in ("localhost", "0.0.0.0"):
        return True
    if hp_l == "::1":
        return True
    parts = hp_l.split(".")
    if len(parts) == 4 and all(p.isdigit() and 0 <= int(p) <= 255 for p in parts):
        if parts[0] == "10":
            return True
        if parts[0] == "127":
            return True
        if parts[0] == "172" and 16 <= int(parts[1]) <= 31:
            return True
        if parts[0] == "192" and parts[1] == "168":
            return True
    # Tailscale / local magicDNS names
    if hp_l.endswith(".ts.net") and hp_l.startswith("localhost-"):
        return True
    return False


def save_cards(con, have, identity):
    """Conditional per-card merge; never DELETE the table.

    A worker lap can finish after another lap already wrote fresher evidence.
    `exchanged_at` decides probe evidence; authorization fields have their own
    version clock so a late worker snapshot cannot erase a stop.
    """
    # A domain-level stop already recorded through /stop applies to cards
    # discovered later too, without a second authorization state.
    try:
        stopped = active_stops(con, "domain")
    except Exception:
        stopped = []
    for c in have.values():
        i = identity(c)
        doc = dict(c)
        row = con.execute("SELECT doc FROM cards WHERE card_url=?", (c["card_url"],)).fetchone()
        if row:
            try:
                old = json.loads(row[0])
            except Exception:
                old = {}
            old_at = str(old.get("exchanged_at") or "")
            new_at = str(c.get("exchanged_at") or "")
            if old_at and old_at >= new_at:
                doc = {**c, **old}  # newer (or same-second) sample wins
            doc = _preserve_authorization(doc, old, c)
        # 1. Mark cards with localhost/private endpoints as terminal — they can
        #    never be reached from the public internet and their "endpoint" value
        #    pollutes selfcheck/internal_leak.
        if _is_private_endpoint(doc.get("endpoint") or ""):
            doc["terminal"] = True
            doc["terminal_reason"] = "private_endpoint"
        if stopped:
            host = domain_of(doc.get("card_url"))
            for domain in stopped:
                if host_matches_domain(host, domain):
                    import time
                    doc["probe_authorization"] = "denied"
                    doc["authorization_updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                    doc["authorization_source"] = "domain_stop"
                    doc["auth_paused"] = True
                    doc["terminal"] = True
                    break
        con.execute("INSERT OR REPLACE INTO cards VALUES (?,?,?,?,?,?,?,?)",
                    (i, doc["card_url"], doc.get("name"), doc.get("endpoint"),
                     doc.get("exchange"), doc.get("first_seen"), doc.get("last_seen"),
                     json.dumps(doc, ensure_ascii=False)))
        for a in doc.get("aliases") or []:
            con.execute("INSERT OR REPLACE INTO aliases VALUES (?,?)", (a, i))

def load_cards(con):
    return {json.loads(d)["card_url"]: json.loads(d) for (d,) in con.execute("SELECT doc FROM cards")}


def terminalize_pending(con):
    """Pending cards without a usable http(s) endpoint can never be greeted.

    Move them out of the pending queue once and mark them terminal, so the hello
    loop only spends its slots on cards that can actually be handshaked.
    """
    n = 0
    for card_url, doc in con.execute("SELECT card_url, doc FROM cards").fetchall():
        try:
            c = json.loads(doc)
        except Exception:
            continue
        if (c.get("exchange") or "pending") != "pending":
            continue
        ep = str(c.get("endpoint") or "").strip()
        if ep and re.match(r"^https?://[^/\s]+", ep, re.I):
            continue
        c["exchange"] = "no_endpoint"
        c["status"] = "no_endpoint"
        c["terminal"] = True
        c["next_retry"] = None
        c["exchange_note"] = ("terminal: card has no A2A endpoint" if not ep
                              else "terminal: endpoint is not an absolute http(s) URL")
        con.execute("UPDATE cards SET exchange=?, doc=? WHERE card_url=?",
                    ("no_endpoint", json.dumps(c, ensure_ascii=False), card_url))
        n += 1
    if n:
        con.commit()
    return n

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
    rows = con.execute("SELECT t,kind,method,from_name,text,cards,ip_country,city,nick,who,visits_n,"
                       "text_zh,text_en,trans,quality_note FROM visits ORDER BY t DESC LIMIT ?", (n,)).fetchall()
    total = con.execute("SELECT COUNT(*) FROM visits").fetchone()[0]
    by = dict(con.execute("SELECT kind, COUNT(*) FROM visits GROUP BY kind").fetchall())
    return {"total": total, "by_kind": by, "visits": [dict(t=r[0], kind=r[1], method=r[2], **{"from": r[3]}, text=r[4], cards=json.loads(r[5] or "[]"), ip_country=r[6], city=r[7],
                   nick=json.loads(r[8]) if r[8] else None, who=json.loads(r[9]) if r[9] else None, visits_n=r[10],
                   text_zh=r[11], text_en=r[12], trans=r[13], quality_note=r[14]) for r in rows]}

def add_lap(con, lap):
    lap.setdefault("src", "local")
    con.execute("INSERT OR REPLACE INTO laps VALUES (?,?)", (lap["t"], json.dumps(lap)))

def laps(con, n=500):
    """Laps in insertion order, each labelled with its source.

    A row's source is 'merged' when it was imported from another database (the
    docs written by merge_pending say so explicitly). Historical imports that
    predate that marker are detected by insertion order: a lap whose start is
    earlier than the newest lap already seen cannot be a live append.
    """
    out, newest = [], ""
    for (doc,) in con.execute("SELECT doc FROM laps ORDER BY rowid"):
        try:
            lap = json.loads(doc)
        except Exception:
            continue
        t = str(lap.get("t") or "")
        src = lap.get("src")
        if not src:
            src = "merged" if t < newest else "local"
        lap["src"] = src
        newest = max(newest, t)
        out.append(lap)
    return out[-n:]

def merge_pending(con):
    """Fold any database files dropped in data/merge/ into this one (union, nothing overwritten), then remove them."""
    import glob
    d = os.path.join(HERE, "data", "merge"); n = 0
    for f in sorted(glob.glob(os.path.join(d, "*.db"))):
        con.execute("ATTACH DATABASE ? AS m", (f,))
        have = {r[0] for r in con.execute("SELECT name FROM m.sqlite_master WHERE type='table'")}
        mine = {r[0] for r in con.execute("SELECT name FROM main.sqlite_master WHERE type='table'")}
        before = con.execute("SELECT COUNT(*) FROM cards").fetchone()[0]
        laps_before = con.execute("SELECT COALESCE(MAX(rowid),0) FROM main.laps").fetchone()[0]
        for t in ("cards", "aliases", "visits", "laps", "probed", "frontier", "pages", "strategy"):
            if t in have and t in mine:
                cols = [r[1] for r in con.execute(f"PRAGMA m.table_info({t})")]
                cols = [c for c in cols if c in {r[1] for r in con.execute(f"PRAGMA main.table_info({t})")}]
                cl = ",".join(cols)
                con.execute(f"INSERT OR IGNORE INTO main.{t}({cl}) SELECT {cl} FROM m.{t}")
        if "laps" in have:  # imported laps keep their own timeline; never count them as today's output
            for rid, doc in con.execute("SELECT rowid, doc FROM main.laps WHERE rowid > ?", (laps_before,)).fetchall():
                try:
                    d = json.loads(doc)
                except Exception:
                    continue
                d["src"] = "merged"
                con.execute("UPDATE main.laps SET doc=? WHERE rowid=?", (json.dumps(d, ensure_ascii=False), rid))
        if "strategy" in have and "strategy" in mine:
            con.execute("UPDATE main.strategy SET tried=MAX(tried,(SELECT tried FROM m.strategy s WHERE s.name=strategy.name)), "
                        "hits=MAX(hits,(SELECT hits FROM m.strategy s WHERE s.name=strategy.name)) WHERE name IN (SELECT name FROM m.strategy)")
        con.commit(); con.execute("DETACH DATABASE m")
        n += con.execute("SELECT COUNT(*) FROM cards").fetchone()[0] - before
        os.remove(f); print(f"merged {os.path.basename(f)}: +{n} cards", flush=True)
    return n
