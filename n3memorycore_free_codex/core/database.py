"""Keep memory rows, vector rows and both keyword indexes aligned."""

from contextlib import contextmanager
import re
import sqlite3
import struct
import unicodedata

try:
    import sqlite_vec
except ImportError:
    sqlite_vec = None

BUSY_TIMEOUT_SECONDS = 10
FTS_TABLES = ("memories_fts", "memories_fts_bi")
PUNCTUATION = re.compile(r"""[「」『』【】（）()\[\]{}<>〈〉《》・、。,.!！?？;；:：\-―─…'"“”‘’]""")
CJK = re.compile(r"[々-〇぀-ヿ㐀-鿿豈-﫿가-힯]")
HIRAGANA = re.compile(r"[぀-ゟー]+")
ROLE = re.compile(r"^\[(user|claude)(?: (\d+)/(\d+))?\] ?")


def strip_fts_punctuation(text):
    return " ".join(PUNCTUATION.sub("", text).split())


def fts_index_text(content):
    return ROLE.sub("", content, count=1).replace("[code omitted]", " ")


def bigram_text(text):
    tokens = []
    runs = re.split(f"({CJK.pattern}+)", text)
    for index, run in enumerate(runs):
        if index % 2:
            tokens.extend(run[start:start + 2] for start in range(len(run) - 1))
        else:
            tokens.extend(re.findall(r"[^\W_]+", run))
    return " ".join(tokens)


def fts_terms(text, *, bigram=False):
    clean = "".join(" " if unicodedata.category(ch)[0] in "CPS" else ch for ch in text)
    if bigram:
        terms = (token for token in bigram_text(clean).split() if len(token) >= 2)
    else:
        terms = (
            token
            for word in clean.split()
            for token in ([word[i:i + 3] for i in range(len(word) - 2)]
                          if len(word) > 3 and CJK.search(word) else [word])
            if len(token) >= 3
        )
    tokens = list(dict.fromkeys(term.casefold() for term in terms))
    meaningful = [token for token in tokens if not HIRAGANA.fullmatch(token)]
    return (meaningful or (tokens if bigram else []))[:40]


def get_connection(db_path):
    if sqlite_vec is None:
        raise sqlite3.OperationalError("sqlite-vec is not installed. Recovery: pip install sqlite-vec")
    conn = sqlite3.connect(db_path, timeout=BUSY_TIMEOUT_SECONDS, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.enable_load_extension(True)
        try:
            sqlite_vec.load(conn)
        except sqlite3.Error as error:
            if not any(word in str(error).lower() for word in ("already", "duplicate")):
                raise sqlite3.OperationalError(
                    f"sqlite-vec could not be loaded ({error}). Recovery: pip install sqlite-vec"
                ) from error
        finally:
            conn.enable_load_extension(False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA wal_autocheckpoint=1000")
        return conn
    except BaseException:
        conn.close()
        raise


@contextmanager
def write_transaction(conn):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def columns(conn):
    return {row["name"] for row in conn.execute("PRAGMA table_info(memories)")}


def migrate_schema(conn):
    available = columns(conn)
    for field in ("local_id", "agent_name", "session_id", "turn_id"):
        if field not in available:
            conn.execute(f"ALTER TABLE memories ADD COLUMN {field} TEXT")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_memories_turn_id ON memories(turn_id)")
    old = conn.execute("SELECT sql FROM sqlite_master WHERE name='memories_fts'").fetchone()
    if old and "trigram" not in old[0].lower():
        conn.execute("DROP TABLE memories_fts")
        conn.execute("CREATE VIRTUAL TABLE memories_fts USING fts5(content, tokenize='trigram')")
        for row in conn.execute("SELECT rowid, content FROM memories ORDER BY rowid"):
            conn.execute("INSERT INTO memories_fts(rowid, content) VALUES (?, ?)",
                         (row["rowid"], strip_fts_punctuation(fts_index_text(row["content"]))))


def init_db(conn):
    if conn.execute("SELECT count(*) FROM sqlite_master WHERE name IN (?, ?, ?, ?, ?, ?)",
                    ("memories", *FTS_TABLES, "memories_vec", "meta", "idx_memories_turn_id")).fetchone()[0] == 6:
        if {"local_id", "agent_name", "session_id", "turn_id"} <= columns(conn):
            fts_sql = conn.execute("SELECT sql FROM sqlite_master WHERE name='memories_fts'").fetchone()[0]
            if "trigram" in fts_sql.lower():
                return
    with write_transaction(conn):
        conn.execute("""CREATE TABLE IF NOT EXISTS memories (
            id TEXT PRIMARY KEY, content TEXT NOT NULL, timestamp TEXT NOT NULL,
            owner_id TEXT NOT NULL, local_id TEXT, agent_name TEXT, session_id TEXT, turn_id TEXT
        )""")
        conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(content, tokenize='trigram')")
        conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts_bi USING fts5(content, tokenize='unicode61')")
        conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS memories_vec USING vec0(embedding float[768])")
        conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        migrate_schema(conn)


def get_meta(conn, key):
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def set_meta(conn, key, value):
    conn.execute("INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (key, str(value)))


def vector_dimension(conn):
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE name='memories_vec'").fetchone()[0]
    return int(re.search(r"float\s*\[(\d+)\]", sql, re.IGNORECASE)[1])


def serialize_vector(vector):
    return struct.pack(f"<{len(vector)}f", *vector)


def vector_for(conn, rowid):
    row = conn.execute("SELECT embedding FROM memories_vec WHERE rowid=?", (rowid,)).fetchone()
    return struct.unpack(f"<{len(row[0]) // 4}f", row[0]) if row else None


def count_memories(conn):
    return conn.execute("SELECT count(*) FROM memories").fetchone()[0]


def check_exact_duplicate(conn, content, turn_id=None):
    sql, params = "SELECT 1 FROM memories WHERE content=?", [content]
    if turn_id is not None:
        sql += " AND turn_id=?"
        params.append(turn_id)
    return conn.execute(sql + " LIMIT 1", params).fetchone() is not None


def fts_values(content):
    words = strip_fts_punctuation(fts_index_text(content))
    return words, bigram_text(words)


def insert_memory(conn, id, content, timestamp, owner_id, local_id=None, agent_name=None,
                  session_id=None, embedding=None, *, turn_id=None):
    before = count_memories(conn)
    cursor = conn.execute(
        """INSERT INTO memories(id, content, timestamp, owner_id, local_id, agent_name, session_id, turn_id)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (id, content, timestamp, owner_id, local_id, agent_name, session_id, turn_id),
    )
    rowid = cursor.lastrowid
    if count_memories(conn) != before + 1:
        raise sqlite3.DatabaseError("memory count did not increase")
    for table, value in zip(FTS_TABLES, fts_values(content)):
        conn.execute(f"INSERT INTO {table}(rowid, content) VALUES (?, ?)", (rowid, value))
    if embedding is not None:
        conn.execute("INSERT INTO memories_vec(rowid, embedding) VALUES (?, ?)", (rowid, serialize_vector(embedding)))
    return rowid


def insert_memory_once(conn, id, content, timestamp, owner_id, *, model_name=None, **fields):
    with write_transaction(conn):
        if check_exact_duplicate(conn, content, fields.get("turn_id")):
            return None
        rowid = insert_memory(conn, id, content, timestamp, owner_id, **fields)
        if fields.get("embedding") is not None and model_name and get_meta(conn, "embed_model") is None:
            set_meta(conn, "embed_model", model_name)
            set_meta(conn, "embed_dim", len(fields["embedding"]))
            set_meta(conn, "embed_model_at", timestamp)
        return rowid


def delete_memory(conn, memory_id):
    with write_transaction(conn):
        row = conn.execute("SELECT rowid FROM memories WHERE id=?", (memory_id,)).fetchone()
        if row is None:
            return False
        for table in (*FTS_TABLES, "memories_vec", "memories"):
            conn.execute(f"DELETE FROM {table} WHERE rowid=?", (row[0],))
    return True


def time_filter(since=None, until=None, alias="m"):
    clauses, params = [], []
    for operator, value in ((">=", since), ("<=", until)):
        if value is not None:
            clauses.append(f"{alias}.timestamp {operator} ?")
            params.append(value)
    return "".join(" AND " + clause for clause in clauses), params


def get_all_memories(conn, since=None, until=None):
    time_sql, params = time_filter(since, until)
    return [dict(row) for row in conn.execute(
        "SELECT m.rowid, m.* FROM memories m WHERE 1=1" + time_sql + " ORDER BY m.rowid", params)]


def search_fts(conn, query, limit, since=None, until=None, *, bigram=False):
    terms = fts_terms(query, bigram=bigram)
    if not terms:
        return []
    match = " OR ".join('"' + term.replace('"', '""') + '"' for term in terms)
    table = FTS_TABLES[bool(bigram)]
    bounds, params = time_filter(since, until)
    sql = f"""SELECT m.rowid, m.*, bm25({table}) AS bm25 FROM {table}
              JOIN memories m ON m.rowid={table}.rowid WHERE {table} MATCH ?{bounds}
              ORDER BY bm25, m.rowid DESC LIMIT ?"""
    return [dict(row) for row in conn.execute(sql, [match, *params, limit])]


def search_vector(conn, query_vec, k, since=None, until=None):
    blob = serialize_vector(query_vec)
    bounds, params = time_filter(since, until)
    if bounds:
        filtered = """WITH nearest AS (
              SELECT rowid, distance FROM memories_vec WHERE embedding MATCH ? AND k=?
                AND rowid IN (SELECT m.rowid FROM memories m WHERE 1=1""" + bounds + """)
              ORDER BY distance)
              SELECT m.rowid, m.*, nearest.distance FROM nearest JOIN memories m ON m.rowid=nearest.rowid
              ORDER BY nearest.distance"""
        try:
            return [dict(row) for row in conn.execute(filtered, [blob, k, *params])]
        except sqlite3.OperationalError:
            pass
        sql = """SELECT m.rowid, m.*, vec_distance_L2(v.embedding, ?) AS distance
                 FROM memories_vec v JOIN memories m ON m.rowid=v.rowid WHERE 1=1"""
        return [dict(row) for row in conn.execute(sql + bounds + " ORDER BY distance LIMIT ?", [blob, *params, k])]
    sql = """WITH nearest AS (SELECT rowid, distance FROM memories_vec
             WHERE embedding MATCH ? AND k=? ORDER BY distance)
             SELECT m.rowid, m.*, nearest.distance FROM nearest JOIN memories m ON m.rowid=nearest.rowid
             ORDER BY nearest.distance"""
    return [dict(row) for row in conn.execute(sql, (blob, k))]


def find_unindexed_memories(conn, limit=200, after=0):
    sql = """SELECT m.rowid, m.* FROM memories m
             LEFT JOIN memories_fts f ON f.rowid=m.rowid
             LEFT JOIN memories_fts_bi b ON b.rowid=m.rowid
             LEFT JOIN memories_vec v ON v.rowid=m.rowid
             WHERE m.rowid>? AND (f.rowid IS NULL OR b.rowid IS NULL OR v.rowid IS NULL)
             ORDER BY m.rowid LIMIT ?"""
    return [dict(row) for row in conn.execute(sql, (after, limit))]


def get_memories_by_turn_id(conn, turn_id, since=None, until=None):
    if "turn_id" not in columns(conn):
        return []
    bounds, params = time_filter(since, until)
    sql = "SELECT m.rowid, m.* FROM memories m WHERE m.turn_id=?" + bounds + " ORDER BY m.rowid"
    rows = [dict(row) for row in conn.execute(sql, [turn_id, *params])]
    groups = {"user": [], "claude": [], "other": []}
    for row in rows:
        match = ROLE.match(row["content"])
        groups[match[1] if match else "other"].append((row, match))
    result = []
    for items in groups.values():
        if items and all(match and match[2] and len(match[2]) <= 9 and len(match[3]) <= 9 for _, match in items):
            numbers = [int(match[2]) for _, match in items]
            totals = {int(match[3]) for _, match in items}
            if len(totals) == 1 and len(set(numbers)) == len(items) and 0 < min(numbers) <= max(numbers) <= max(totals):
                items.sort(key=lambda item: int(item[1][2]))
        result.extend(row for row, _ in items)
    return result
