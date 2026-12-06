"""Processing layer: embeddings, ranking, chunking, purify and rendering of the recalled context."""
import math
import re
import sqlite3
import sys
import threading
import time
from bisect import bisect_right
from collections import Counter
from datetime import datetime, timezone

from .database import (
    get_connection,
    init_db,
    insert_memory,
    search_vector,
    search_fts,
    search_fts_bigram,
    get_all_memories,
    delete_memory,
    count_memories,
    check_exact_duplicate,
    find_unindexed_memories,
    serialize_vector,        # used by /repair
    get_memories_by_turn_id, # used by Q-A pairing
    get_vector,
    bigram_terms,
    bigram_text,
    fts_terms,
    strip_fts_punctuation,
    fts_index_text,
)

DEFAULT_EMBED_MODEL = "intfloat/multilingual-e5-base"
MODEL_RETRY_SECONDS = 60

W_COS = 0.7
W_KEYWORD = 0.3
B_SESSION_MATCH = 1.0
B_SESSION_MISMATCH = 0.6
WEAK_MIN_FILTER_SCORE = 1e-6

# ---------------------------------------------------------------------------
# Embedding model
# ---------------------------------------------------------------------------

_model = None
_model_name = None
_configured_model = DEFAULT_EMBED_MODEL
_model_failures = {}
_model_lock = threading.Lock()


def set_embed_model(name):
    """Set the model named by config.json (embed_model). There is no environment override."""
    global _configured_model
    _configured_model = name or DEFAULT_EMBED_MODEL


def _load_model(name):
    from sentence_transformers import SentenceTransformer
    try:
        return SentenceTransformer(name, device="cpu")
    except Exception as load_error:  # noqa: BLE001
        # Hub metadata requests can fail even when the complete model is cached: look for the same
        # model's local snapshot without any network access and load from that path.
        try:
            from huggingface_hub import snapshot_download
            cached_path = snapshot_download(name, local_files_only=True)
        except Exception:  # noqa: BLE001
            raise load_error from None
        return SentenceTransformer(cached_path, device="cpu")


def get_model(name=None):
    """Load the model lazily and apply the retry delay to that model only."""
    global _model, _model_name
    name = name or _current_model_name()
    with _model_lock:
        if _model is not None and _model_name == name:
            return _model
        failure = _model_failures.get(name)
        if failure and time.monotonic() - failure[0] < MODEL_RETRY_SECONDS:
            raise RuntimeError(f"embedding model unavailable ({failure[1]})")
        try:
            _model = _load_model(name)
            _model_name = name
            _model_failures.pop(name, None)
            return _model
        except Exception as e:  # noqa: BLE001
            error = f"{type(e).__name__}: {e}"
            _model_failures[name] = time.monotonic(), error
            print(f"N3MC: could not load embedding model {name}: {error}", file=sys.stderr)
            raise


def _current_model_name():
    return _configured_model


def _encode(text, name=None):
    vec = get_model(name).encode(text, normalize_embeddings=True)
    return [float(x) for x in vec]


def embed_passage(content, name=None):
    return _encode("passage: " + content, name)


def embed_query(keyword, name=None):
    return _encode("query: " + keyword, name)


# ---------------------------------------------------------------------------
# Ranking math
# ---------------------------------------------------------------------------

def cosine_sim_from_l2(l2_distance) -> float:
    return max(0.0, 1.0 - (l2_distance ** 2) / 2.0)


def _parse_ts(ts):
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def compute_time_decay(timestamp, half_life_days=90, now=None) -> float:
    dt = _parse_ts(timestamp)
    if dt is None:
        return 1.0
    now = now or datetime.now(timezone.utc)
    days = max(0.0, (now - dt).total_seconds() / 86400.0)
    return 2.0 ** (-days / float(half_life_days))


def keyword_relevance(bm25_score, max_abs, threshold=0.1, small_db=False) -> float:
    """Normalize a raw FTS5 bm25() value (negative = better) into [0, 1]."""
    raw = -float(bm25_score)
    if small_db:
        if max_abs <= 0:
            return 0.0
        return max(0.0, min(1.0, raw / max_abs))
    if abs(bm25_score) < threshold:
        return 0.0
    return max(0.0, min(1.0, raw / max(1.0, max_abs)))


def b_session(record_session, current_session) -> float:
    if current_session is not None and record_session == current_session:
        return B_SESSION_MATCH
    return B_SESSION_MISMATCH


def combined_score(cos_sim, kw, decay, bias):
    filter_score = cos_sim * W_COS + kw * W_KEYWORD
    return filter_score * decay * bias, filter_score


# ---------------------------------------------------------------------------
# Text: surrogates, purify, chunking
# ---------------------------------------------------------------------------

def _sanitize_str(s: str) -> str:
    if not any(0xD800 <= ord(c) <= 0xDFFF for c in s):
        return s
    out, i, n = [], 0, len(s)
    while i < n:
        c = s[i]
        o = ord(c)
        if 0xD800 <= o <= 0xDBFF and i + 1 < n and 0xDC00 <= ord(s[i + 1]) <= 0xDFFF:
            out.append(chr(0x10000 + ((o - 0xD800) << 10) + (ord(s[i + 1]) - 0xDC00)))
            i += 2
            continue
        if 0xD800 <= o <= 0xDFFF:
            i += 1
            continue
        out.append(c)
        i += 1
    return "".join(out)


def sanitize_surrogates(obj):
    """Remove lone surrogates from strings, recursively through dicts and lists."""
    if obj is None:
        return None
    if isinstance(obj, str):
        return _sanitize_str(obj)
    if isinstance(obj, dict):
        return {sanitize_surrogates(k): sanitize_surrogates(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [sanitize_surrogates(v) for v in obj]
    return obj


# Fences are whole lines. Opening: up to 3 spaces, 3+ backticks, an optional info string without
# backticks. Closing: only backticks, at least as many as the opening (spaces around allowed).
_FENCE_OPEN_RE = re.compile(r" {0,3}(`{3,})[^`]*")
_FENCE_CLOSE_RE = re.compile(r"[ \t]*(`{3,})[ \t\r]*")
_CODE_OMITTED = "[code omitted]"


def _replace_code_blocks(text):
    """Replace each closed fenced block (opening line .. first closing line) with [code omitted].
    A ``` in the middle of a line, or a shorter ``` line inside code, is not a fence; an opening
    line that is never closed is left as it is and the search goes on from the next line."""
    lines = text.split("\n")
    n = len(lines)
    close_width = [0] * n
    for k, line in enumerate(lines):
        m = _FENCE_CLOSE_RE.fullmatch(line)
        if m:
            close_width[k] = len(m.group(1))
    widest_after = [0] * (n + 1)  # widest closing fence at line k or later
    for k in range(n - 1, -1, -1):
        widest_after[k] = max(close_width[k], widest_after[k + 1])
    out = []
    i = 0
    while i < n:
        m = _FENCE_OPEN_RE.fullmatch(lines[i])
        if m:
            width = len(m.group(1))
            if widest_after[i + 1] >= width:
                j = i + 1
                while close_width[j] < width:
                    j += 1
                out.append(_CODE_OMITTED)
                i = j + 1
                continue
        out.append(lines[i])
        i += 1
    return "\n".join(out)


def purify_text(text) -> str:
    if not text:
        return "" if text is None else sanitize_surrogates(text)
    return _replace_code_blocks(sanitize_surrogates(text))


_PARAGRAPH_RE = re.compile(r'(?:\r?\n[^\S\r\n]*)+\r?\n')
_SENTENCE_RE = re.compile(r'[.!?](?=\s)|[。！？]')


def chunk_text(text, max_chars=400, overlap=40) -> list:
    """Slice at paragraph or sentence ends when possible, keeping the original text."""
    if not text or not text.strip():
        return []
    if max_chars < 1:
        raise ValueError("max_chars must be positive")
    if len(text) <= max_chars:
        return [text]

    paragraph_ends = [match.end() for match in _PARAGRAPH_RE.finditer(text)]
    sentence_ends = [match.end() for match in _SENTENCE_RE.finditer(text)]
    overlap = max(0, min(overlap, max_chars - 1))
    chunks = []
    previous_end = 0
    while previous_end < len(text):
        # Always leave room for new text even if the last boundary was close.
        start = max(0, previous_end - overlap)
        end = min(start + max_chars, len(text))
        if end < len(text):
            for boundaries in (paragraph_ends, sentence_ends):
                index = bisect_right(boundaries, end) - 1
                if index >= 0 and boundaries[index] > previous_end:
                    end = boundaries[index]
                    break
        chunk = text[start:end]
        if chunk.strip():
            chunks.append(chunk)
        previous_end = end
    return chunks


def add_chunk_prefixes(chunks, role) -> list:
    if len(chunks) == 1:
        return [f"[{role}] {chunks[0]}"]
    n = len(chunks)
    return [f"[{role} {i}/{n}] {c}" for i, c in enumerate(chunks, 1)]


# ---------------------------------------------------------------------------
# Hybrid search
# ---------------------------------------------------------------------------

_DEFAULTS = {
    "half_life_days": 90, "bm25_min_threshold": 0.1, "search_result_limit": 20, "min_score": 0.2,
    "vector_min_cos": 0.82, "relative_min_score_ratio": 0.6, "min_results": 3, "pair_top_n": 3,
    "pair_max_chars": 3000, "version_order_enabled": True, "version_sim_threshold": 0.98,
    "version_min_chars": 100, "reply_sim_rerank_enabled": False, "reply_sim_alpha": 0.3,
    "reply_sim_floor": 0.80, "reply_sim_span": 0.15, "weak_related_bonus": 0.025,
    "fts_stopwords": True, "kw_only_min_terms": 3, "top_matches_max": 5,
    "cross_lang_min_cos": 0.80, "semantic_rescue_min_cos": 0.80, "semantic_rescue_margin": 0.02,
    "pair_dedupe_enabled": True,
}

def _cfg(cfg, key):
    if cfg and key in cfg:
        return cfg[key]
    return _DEFAULTS[key]


def _dot(a, b):
    return sum(x * y for x, y in zip(a, b))


def _cos(a, b):
    na = math.sqrt(_dot(a, a))
    nb = math.sqrt(_dot(b, b))
    if na == 0 or nb == 0:
        return 0.0
    return _dot(a, b) / (na * nb)


def _query_term_count(terms):
    """How many distinct question terms there are (trigram and bigram terms, case ignored)."""
    tri, bi = terms
    return len({t.lower() for t in tri} | {t.lower() for t in bi})


def _matched_terms(content, terms):
    """How many distinct question terms (trigram terms, bigram terms) occur in the record. The words
    N3MC writes (the role prefix, `[code omitted]`) are left out, as in the FTS index."""
    tri, bi = terms
    text = fts_index_text(content)
    low = strip_fts_punctuation(text).lower()
    toks = set(bigram_text(text).lower().split())
    hit = {t.lower() for t in tri if t.lower() in low}
    hit |= {t.lower() for t in bi if t.lower() in toks}
    return len(hit)


_CJK_LETTER_RE = re.compile(r'[぀-ヿ㐀-鿿가-힯]')
_ROLE_PREFIX_RE = re.compile(r'^\[(?:user|claude)(?: \d+/\d+)?\] ')


def _is_cjk_text(text):
    """True when CJK characters are a fifth or more of the letters (role prefix left out)."""
    body = _ROLE_PREFIX_RE.sub('', text or '')
    letters = [ch for ch in body if ch.isalpha()]
    if not letters:
        return False
    return sum(1 for ch in letters if _CJK_LETTER_RE.match(ch)) * 5 >= len(letters)


def _order_key(r):
    return (r["score"], r.get("timestamp") or "", r.get("id") or "")


def _first_row_key(conn, turn_id, cache):
    if turn_id not in cache:
        row = conn.execute("SELECT timestamp, id FROM memories WHERE turn_id = ? ORDER BY rowid LIMIT 1",
                           (turn_id,)).fetchone()
        cache[turn_id] = (row[0], row[1]) if row else ("", "")
    return cache[turn_id]


def _representative_vector(conn, turn_id, min_chars):
    rows = conn.execute("SELECT rowid, content FROM memories WHERE turn_id = ? ORDER BY rowid",
                        (turn_id,)).fetchall()
    for rowid, content in rows:
        if content.startswith("[claude") and len(content) >= min_chars:
            return get_vector(conn, rowid)  # the first such row; None when it has no vector
    return None


def _order_versions_newest_first(conn, results, cfg):
    """Group turns whose representative [claude row vectors are nearly identical and put the newest
    version at the highest position of the group. Positions keep their score and filter_score."""
    threshold = _cfg(cfg, "version_sim_threshold")
    min_chars = _cfg(cfg, "version_min_chars")
    turns = []
    for r in results:
        t = r.get("turn_id")
        if t and t not in turns:
            turns.append(t)
    reps = {}
    for t in turns:
        v = _representative_vector(conn, t, min_chars)
        if v is not None:
            reps[t] = v
    keys = list(reps)
    parent = {t: t for t in keys}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    for i in range(len(keys)):
        for j in range(i + 1, len(keys)):
            if _cos(reps[keys[i]], reps[keys[j]]) >= threshold:
                parent[find(keys[i])] = find(keys[j])
    groups = {}
    for t in keys:
        groups.setdefault(find(t), []).append(t)
    cache = {}
    out = list(results)
    for members in groups.values():
        if len(members) < 2:
            continue
        member_set = set(members)
        positions = [i for i, r in enumerate(out) if r.get("turn_id") in member_set]
        ordered_turns = sorted(members, key=lambda t: _first_row_key(conn, t, cache), reverse=True)
        rows_by_turn = {t: [out[i] for i in positions if out[i].get("turn_id") == t] for t in members}
        new_rows = [row for t in ordered_turns for row in rows_by_turn[t]]
        slots = [(out[i]["score"], out[i]["filter_score"]) for i in positions]
        for pos, row, (score, fscore) in zip(positions, new_rows, slots):
            moved = dict(row)
            moved["score"] = score
            moved["filter_score"] = fscore
            moved["_version_group"] = True
            out[pos] = moved
    return out


def rerank_by_reply_similarity(conn, results, query_vec, cfg):
    """2b: mix the score with how close the turn's [claude reply is to the question (stored vectors only)."""
    if not results or query_vec is None:
        return results
    try:
        alpha = _cfg(cfg, "reply_sim_alpha")
        floor = _cfg(cfg, "reply_sim_floor")
        span = _cfg(cfg, "reply_sim_span")
        turns = sorted({r["turn_id"] for r in results if r.get("turn_id")})
        reply_vecs = {}
        if turns:
            marks = ",".join("?" * len(turns))
            rows = conn.execute(
                f"SELECT m.turn_id, v.embedding FROM memories m JOIN memories_vec v ON v.rowid = m.rowid "
                f"WHERE m.turn_id IN ({marks}) AND m.content LIKE '[claude%'", turns).fetchall()
            from .database import deserialize_vector
            acc = {}
            for t, blob in rows:
                vec = deserialize_vector(blob)
                if t not in acc:
                    acc[t] = [0.0] * len(vec)
                    reply_vecs[t] = 0
                acc[t] = [a + b for a, b in zip(acc[t], vec)]
                reply_vecs[t] += 1
            reply_vecs = {t: [x / reply_vecs[t] for x in acc[t]] for t in acc}
        top = max(r["score"] for r in results) or 1.0
        out = []
        for r in results:
            rr = dict(r)
            comp = 0.0
            v = reply_vecs.get(r.get("turn_id"))
            if v is not None:
                comp = max(0.0, (_cos(v, query_vec) - floor) / span)
            rr["score"] = (1 - alpha) * r["score"] / top + alpha * comp
            out.append(rr)
        out.sort(key=_order_key, reverse=True)
        return out
    except Exception:  # noqa: BLE001
        return results


_RANK_KEYS = ("score", "filter_score", "cos_sim", "keyword_relevance", "_version_group")


def _collapse_identical_content(results):
    """Keep one row per identical content at the highest position, with the newest record's data."""
    by_content = {}
    for r in results:
        by_content.setdefault(r["content"], []).append(r)
    out, done = [], set()
    for r in results:
        c = r["content"]
        if c in done:
            continue
        done.add(c)
        group = by_content[c]
        if len(group) == 1:
            out.append(r)
            continue
        newest = max(group, key=lambda g: (g.get("timestamp") or "", g.get("id") or ""))
        # The ranking values stay with the position; every other value comes from the newest record, so the
        # row's id, time, session and agent all name the same record.
        merged = dict(newest)
        for k in _RANK_KEYS:
            if k in r:
                merged[k] = r[k]
            else:
                merged.pop(k, None)
        out.append(merged)
    return out


def _cap_per_turn(results, limit, cap=2):
    """Take up to the result limit in order, keeping at most cap rows per known turn."""
    counts = {}
    chosen = []
    for row in results:
        if len(chosen) >= limit:
            break
        turn = row.get("turn_id")
        if turn is not None:
            if counts.get(turn, 0) >= cap:
                continue
            counts[turn] = counts.get(turn, 0) + 1
        chosen.append(row)
    return chosen


def _build_pairs(conn, results, cfg, *, since=None, until=None):
    top_n = _cfg(cfg, "pair_top_n")
    max_chars = _cfg(cfg, "pair_max_chars")
    pairs, omitted = {}, {}
    seen = []
    for r in results:
        if r.get("weak"):
            continue
        t = r.get("turn_id")
        if t and t not in seen:
            seen.append(t)
        if len(seen) >= top_n:
            break
    total = 0
    incomplete = False
    for t in seen[:top_n]:
        try:
            siblings = get_memories_by_turn_id(conn, t)
        except sqlite3.Error as e:
            print(f"Warning: supplementary exchange lookup failed ({type(e).__name__})", file=sys.stderr)
            incomplete = True
            continue
        # Match the timestamp bounds used by vector/FTS before sizing or checking answer evidence.
        if since or until:
            siblings = [row for row in siblings if (not since or row["timestamp"] >= since)
                        and (not until or row["timestamp"] <= until)]
        if not siblings:
            continue
        rows = []
        stop = False
        for i, s in enumerate(siblings):
            if total + len(s["content"]) > max_chars:
                omitted[t] = len(siblings) - i
                stop = True
                break
            total += len(s["content"])
            rows.append({"id": s["id"], "content": s["content"], "timestamp": s["timestamp"]})
        if rows:
            pairs[t] = rows
        if stop:
            break
    return pairs, omitted, incomplete


def _public_row(r, weak=False):
    return {
        "id": r["id"], "content": r["content"], "score": r["score"], "timestamp": r["timestamp"],
        "turn_id": r.get("turn_id"), "weak": weak, "agent_name": r.get("agent_name"),
        "session_id": r.get("session_id"), "filter_score": r["filter_score"],
        "cos_sim": r.get("cos_sim", 0.0), "keyword_relevance": r.get("keyword_relevance", 0.0),
    }


def _related_evidence_bonus(query, top_matches, pool, weight, stopwords=False):
    """Step 7, the related-term bonus: terms shared by two or more distinct turns among the first
    three results, and not in the question, point to the other records of the same story. Each weak
    candidate gets `weight` x the sum of its two highest IDFs of such terms, the IDF taken over the
    results and the weak candidates only (no extra SQL, no model call)."""
    seeds = {}
    for row in top_matches[:3]:
        if row.get("turn_id"):
            seeds.setdefault(row["turn_id"], row)
    if len(seeds) < 2 or not pool:
        return {}

    def terms(row):
        return set(bigram_terms(fts_index_text(row["content"]).casefold(), stopwords))

    query_terms = set(bigram_terms(query.casefold(), stopwords))
    support = Counter(term for row in seeds.values() for term in terms(row) - query_terms)
    corroborated = {term for term, count in support.items() if count >= 2}
    if not corroborated:
        return {}
    candidates = {row["rowid"]: terms(row) & corroborated for row in [*top_matches, *pool]}
    frequency = Counter(term for matched in candidates.values() for term in matched)
    total = len(candidates)
    weights = {term: math.log1p((total - count + 0.5) / (count + 0.5))
               for term, count in frequency.items() if count <= total / 4}
    return {rid: weight * sum(sorted((weights[t] for t in matched if t in weights), reverse=True)[:2])
            for rid, matched in candidates.items() if matched}


SEARCH_SOURCES = ("vector", "trigram", "bigram")

_CLOCK_VALUE = (r"\d{1,2}\s*[:：]\s*\d{2}|[\d一二三四五六七八九十]+\s*時(?!間)|"
                r"\b\d{1,2}\s*(?:a\.?m\.?|p\.?m\.?)\b|正午|深夜零時|\b(?:noon|midnight)\b|24時間")
_JA_NAME_REQUEST = re.compile(r"(?:未登録の)?(?P<subject>[^。！？?]+)の(?P<role>[^の\s]{1,16})の"
                              r"(?:氏名|名前)(?:は|を教えて)(?:誰ですか)?[？?。]?$")
_JA_TIME_REQUEST = re.compile(r"(?:未登録の)?(?:(?P<subject>[^。！？?]+)の)?"
                              r"(?P<action>[^の\s]{1,24}?(?=時刻)|開館|開店|開場|閉館|閉店|閉場|"
                              r"開始|終了|チェックイン|チェックアウト|バックアップ)"
                              r"(?:時刻|時間)(?:は|を教えて)[？?。]?$")
_EN_TIME_REQUEST = re.compile(r"what time (?:does|did) (?P<subject>.+?) "
                              r"(?P<action>open|close|start|end|check in)\s*[?]?$", re.I)
_CARRIER_REQUEST = re.compile(r"\b(?:which|what)\s+(?:(?:shipping|delivery)\s+)?"
                              r"(?:carrier|courier)\b", re.I)
_SHIPMENT = re.compile(r"発送|配送|出荷|\b(?:ship(?:s|ped|ping|ments?)?|deliver(?:s|y|ies|ed)?)\b", re.I)
_SHIPMENT_QUALIFIERS = tuple(re.compile(pattern, re.I) for pattern in (
    r"海外|国際|\b(?:international|overseas)\b",
    r"国内|\bdomestic\b",
    r"サンプル|試料|\bsamples?\b",
))
# A service name may be an acronym, a mixed-case brand, or several capitalized words.
_PROVIDER = r"[A-Z][A-Za-z0-9&.-]+(?:[ -][A-Z][A-Za-z0-9&.-]+){0,4}"
_CARRIER_STATEMENT = re.compile(
    rf"(?:には?|では|で)[ \t]*{_PROVIDER}[ \t]*(?:を(?:利用|使用|採用)|で(?:発送|配送|出荷))|"
    rf"(?:配送業者|運送会社|配送会社)(?:は|：)[ \t]*{_PROVIDER}|"
    rf"\b(?:[Uu]se|[Uu]sing|[Vv]ia|[Ww]ith|[Bb]y|(?:[Cc]arrier|[Cc]ourier) is)\s+{_PROVIDER}\b|"
    rf"\b{_PROVIDER}\s+(?:handles|ships|delivers)\b"
)
_UNCONFIRMED = re.compile(
    r"未定|未確認|不明|未登録|未決定|わかりません|分かりません|"
    r"かもしれ|してください|(?:利用|使用|採用|発送|配送|出荷)しない|"
    r"\b(?:unknown|unconfirmed|undecided|maybe|might|hypothetically|not|never)\b", re.I)
_EVIDENCE_SENTENCE = re.compile(r"(?<=[。！？!?])|(?<=\.)\s+|\n")
_EVIDENCE_CLAUSE = re.compile(r"[,、，;；]")
_ASSERTION = re.compile(
    r"です|でした|ます|ました|である|^(?!tell\b|explain\b|check\b|please\b).*"
    r"\b(?:is|are|was|were|has|have|costs|starts|ends|opens|closes|fails)\b", re.I)
_FACT_TOPICS = tuple(re.compile(term, re.I) for term in (
    r"予算|価格|料金|参加費|費用|\b(?:cost|price|fee|budget)s?\b",
    r"電話番号|連絡先番号|\b(?:phone|telephone) number\b",
    r"メールアドレス|\be-?mail address\b",
    r"開館|開店|開場|閉館|閉店|閉場|開始|終了|チェックイン|\b(?:open|close|start|end)(?:s|ed)?\b",
    r"誕生日|生年月日|\b(?:birthday|born)\b",
    r"\b(?:people|staff|employees|members)\b",
))


def _short_question(query):
    query = query.strip()
    return len(query) <= 160 and len(query.splitlines()) == 1


def _scoped_fact(query):
    """Return a statement pattern and any additional subject terms for a direct question."""
    query = query.strip()
    if not _short_question(query):
        return None
    if match := _JA_NAME_REQUEST.fullmatch(query):
        subject, role = (re.escape(match[key]) for key in ("subject", "role"))
        name = r"[\u3400-\u9fff々ァ-ヺー]{2,12}(?:[ \u3000・][\u3400-\u9fff々ァ-ヺー]{1,12})?"
        return re.compile(rf"{subject}(?:の|では|は){role}(?:の(?:氏名|名前))?"
                          rf"(?:は|：)\s*(?:{name}|{_PROVIDER})(?:さん)?"
                          r"(?:です|でした|に決定|[。！]|$)"), ()
    if match := _JA_TIME_REQUEST.fullmatch(query):
        subject = match["subject"]
        terms = (re.compile(re.escape(subject)),) if subject else ()
        action = re.escape(match["action"])
        return re.compile(rf"{action}[^。！？?;；]{{0,32}}(?:{_CLOCK_VALUE})|"
                          rf"(?:{_CLOCK_VALUE})[^。！？?;；]{{0,24}}{action}"), terms
    if match := _EN_TIME_REQUEST.fullmatch(query):
        subject = re.sub(r"^(?:the|a|an) ", "", match["subject"], flags=re.I)
        action = re.escape(match["action"])
        return re.compile(rf"\b{action}(?:s|ed)?\b[^;]{{0,24}}(?:{_CLOCK_VALUE})", re.I), (
            re.compile(rf"\b{re.escape(subject)}\b", re.I),)
    if _CARRIER_REQUEST.search(query):
        terms = tuple(term for term in _SHIPMENT_QUALIFIERS if term.search(query))
        return _CARRIER_STATEMENT, (_SHIPMENT, *terms)
    return None


def _has_scoped_fact(row, scoped):
    value, terms = scoped
    return any(value.search(clause) and all(term.search(clause) for term in terms)
               for clause in _affirmative_clauses(row))


def _affirmative_clauses(row):
    for sentence in _EVIDENCE_SENTENCE.split(fts_index_text(row["content"])):
        if not sentence.rstrip().endswith(("?", "？")) and not _UNCONFIRMED.search(sentence):
            yield from (clause.strip() for clause in _EVIDENCE_CLAUSE.split(sentence))


# Only check direct requests for a value whose form is reasonably predictable.
# Topic searches such as "電話番号の変更手順" should still find procedural records.
_FACT_REQUESTS = [
    (r"(?:いくら|何円)(?:ですか|でしたか|だった|かかりますか)?[？?]?$|(?:予算|価格|料金|参加費|費用)(?:は[？?]?$|を教えて)|"
     r"\bhow much\b[^?\n]{0,90}\b(?:budget|price|fee|cost)\b|"
     r"\bwhat(?:'s| is| was) the (?:price|fee|budget)\b",
     r"[$€£¥￥]\s*\d|[\d一二三四五六七八九十百千万億][\d一二三四五六七八九十百千万億.,]{0,32}\s*(?:円|ドル|ユーロ|ポンド|dollars?\b|euros?\b|yen\b)|"
     r"\b(?:USD|EUR|JPY|GBP)\s*\d|\d\s*(?:USD|EUR|JPY|GBP)\b|無料|無償|\b(?:no charge|free of charge)\b|"
     r"(?:予算|価格|料金|参加費|費用)(?:は|が)?未定|\b(?:budget|price|fee|cost) (?:is |was )?(?:undecided|not yet set)\b"),
    (r"(?:電話番号|連絡先番号)(?:は[？?]?$|を教えて)|\b(?:what(?:'s| is)|which)\b[^?\n]{0,80}\b(?:phone|telephone) number\b",
     r"(?<!\d)\+?(?:\d[ ().‐‑－-]{0,3}){6,14}\d(?!\d)|電話番号(?:は|が)?(?:非公開|未登録|ありません)"),
    (r"メールアドレス(?:は[？?]?$|を教えて)|\b(?:what(?:'s| is)|which)\b[^?\n]{0,80}\be-?mail address\b",
     r"[\w.+-]{1,64}@[\w.-]{1,253}\.\w+"),
    (r"(?:開館|開店|開場|閉館|閉店|閉場|開始|終了|チェックイン)(?:時刻|時間)(?:は[？?]?$|を教えて)|"
     r"\bwhat time\b[^?\n]{0,80}\b(?:open|close|start|end)\b",
     _CLOCK_VALUE),
    (r"(?:誕生日|生年月日)(?:は[？?]?$|を教えて)|\bwhen\b[^?\n]{0,80}\b(?:birthday|born)\b",
     r"\d{1,2}月\d{1,2}日|\d{1,4}[-/]\d{1,2}[-/]\d{1,4}|\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s+\d{1,2}\b"),
    (r"何人(?:ですか|いますか|まで|[？?]|$)|\bhow many\s+(?:people|staff|employees|members)\b",
     r"[\d一二三四五六七八九十百千万]+\s*[人名]|(?:ひとり|ふたり|無人)|\b\d+\s+(?:people|staff|employees|members)\b"),
]
_FACT_REQUESTS = [(re.compile(q, re.I), re.compile(v, re.I)) for q, v in _FACT_REQUESTS]


def _check_visible_values(query, results, pairs, omitted):
    if not _short_question(query):
        return results, pairs, omitted
    query = query.strip()
    scoped = _scoped_fact(query)
    value, topic = next(((v, term) for (q, v), term in zip(_FACT_REQUESTS, _FACT_TOPICS)
                         if q.search(query)), (None, None))
    if scoped is None and value is None:
        return results, pairs, omitted

    # A named attribute can use an identifier or other spelling outside the value pattern.
    name_request = _JA_NAME_REQUEST.fullmatch(query)
    name_topic = (re.compile(rf"{re.escape(name_request['subject'])}[^。！？]{{0,24}}"
                             rf"{re.escape(name_request['role'])}(?:の)?(?:氏名|名前|名)(?:は|が|：)")
                  if name_request else None)

    def has_value(row):
        if scoped is not None:
            return _has_scoped_fact(row, scoped) or (name_topic is not None and any(
                name_topic.search(clause) and _ASSERTION.search(clause) for clause in _affirmative_clauses(row)))
        # Strip role/chunk labels and skip questions, including hypothetical amounts.
        text = fts_index_text(row["content"])
        sentences = _EVIDENCE_SENTENCE.split(text)
        return (any(value.search(s) for s in sentences if not s.rstrip().endswith(("?", "？")))
                or any(topic.search(clause) and _ASSERTION.search(clause) for clause in _affirmative_clauses(row)))

    strong = [r for r in results if not r["weak"]]
    supported = {t for t, chunks in pairs.items() if any(has_value(row) for row in chunks)}
    supported_ids = {r["id"] for r in strong if has_value(r)}
    supported.update(r["turn_id"] for r in strong if r["id"] in supported_ids and r["turn_id"])
    ranked = [dict(r, weak=True) if not r["weak"] and r["id"] not in supported_ids
              and r["turn_id"] not in supported else r for r in results]
    ranked.sort(key=lambda r: r["weak"])
    return ranked, {t: rows for t, rows in pairs.items() if t in supported}, {
        t: n for t, n in omitted.items() if t in supported}


def hybrid_search(conn, query, cfg=None, session_id=None, since=None, until=None, query_vec=None,
                  embed_fn=None):
    """Vector + FTS search with the ranking formula and the result shaping of §5.
    Returns ranked hits and exchanges, with failed search sources when applicable."""
    empty ={"results": [], "pairs": {}, "pairs_omitted": {}}
    if not query or not query.strip():
        return empty
    limit = int(_cfg(cfg, "search_result_limit"))
    k = 3 * limit
    failed_sources = []
    if query_vec is None:
        try:
            query_vec = (embed_fn or embed_query)(query)
        except Exception as e:  # noqa: BLE001
            query_vec = None
            failed_sources.append("vector")
            print(f"Warning: vector search degraded (embed_query failed: {type(e).__name__}: {e})",
                  file=sys.stderr)
    vec_rows = []
    if query_vec is not None:
        try:
            vec_rows = search_vector(conn, query_vec, k, since, until)
        except Exception as e:  # noqa: BLE001
            print(f"Warning: vector search failed ({type(e).__name__}: {e})", file=sys.stderr)
            failed_sources.append("vector")
    stopwords = _cfg(cfg, "fts_stopwords")
    try:
        tri_rows = search_fts(conn, query, k, since, until, stopwords=stopwords)
    except Exception as e:  # noqa: BLE001
        print(f"Warning: keyword search failed ({type(e).__name__}: {e})", file=sys.stderr)
        tri_rows = []
        failed_sources.append("trigram")
    try:
        bi_rows = search_fts_bigram(conn, query, k, since, until, stopwords=stopwords)
    except Exception as e:  # noqa: BLE001
        print(f"Warning: bigram keyword search failed ({type(e).__name__}: {e})", file=sys.stderr)
        bi_rows = []
        failed_sources.append("bigram")

    if len(failed_sources) == len(SEARCH_SOURCES):
        return {**empty, "search_failed_sources": failed_sources}

    small_db = count_memories(conn) <= 2
    threshold = _cfg(cfg, "bm25_min_threshold")
    kw = {}
    rows_by_rowid = {}
    for table_rows in (tri_rows, bi_rows):
        if not table_rows:
            continue
        max_abs = max(-r["bm25"] for r in table_rows)
        for r in table_rows:
            rel = keyword_relevance(r["bm25"], max_abs, threshold, small_db)
            kw[r["rowid"]] = max(kw.get(r["rowid"], 0.0), rel)
            rows_by_rowid.setdefault(r["rowid"], r)
    real_cos = {}
    for r in vec_rows:
        real_cos[r["rowid"]] = cosine_sim_from_l2(r["distance"])
        rows_by_rowid.setdefault(r["rowid"], r)

    vmin = _cfg(cfg, "vector_min_cos")
    half_life = _cfg(cfg, "half_life_days")
    min_score = _cfg(cfg, "min_score")
    now = datetime.now(timezone.utc)

    def make(rowid, cos_value):
        base = rows_by_rowid[rowid]
        kr = kw.get(rowid, 0.0)
        decay = compute_time_decay(base["timestamp"], half_life, now)
        bias = b_session(base.get("session_id"), session_id)
        score, fscore = combined_score(cos_value, kr, decay, bias)
        d = {k2: base.get(k2) for k2 in ("rowid", "id", "content", "timestamp", "agent_name",
                                         "session_id", "turn_id")}
        d.update(score=score, filter_score=fscore, cos_sim=cos_value, keyword_relevance=kr)
        return d

    # cross_lang_min_cos (not in the specification; 0 = off): the best vector hit written in the
    # other script (CJK or not) counts as a vector match from this cosine on. e5 gives a question and
    # a record in different languages a lower cosine than a same-language pair, so vector_min_cos
    # alone never lets them through.
    cross_floor = float(_cfg(cfg, "cross_lang_min_cos") or 0)
    cross_best = None
    if cross_floor and real_cos:
        q_cjk = _is_cjk_text(query)
        other = [(c, rid) for rid, c in real_cos.items()
                 if c < vmin and _is_cjk_text(rows_by_rowid[rid]["content"]) != q_cjk]
        if other:
            c_top, rid_top = max(other)
            if c_top >= cross_floor:
                cross_best = rid_top
    # semantic rescue (not in the specification; semantic_rescue_min_cos 0 = off): the closest exchange
    # counts as a vector match below vector_min_cos when its cosine is at least semantic_rescue_min_cos
    # and beats every other exchange by semantic_rescue_margin. A question with an answer usually has
    # one exchange clearly ahead; for a question without one, the nearest records lie close together.
    rescue_floor = float(_cfg(cfg, "semantic_rescue_min_cos") or 0)
    rescued = None
    if rescue_floor and real_cos:
        best = {}
        for rid, c in real_cos.items():
            key = rows_by_rowid[rid].get("turn_id") or ("row", rid)
            if key not in best or c > best[key][0]:
                best[key] = (c, rid)
        ranked = sorted(best.values(), reverse=True)
        top_c, top_rid = ranked[0]
        second = ranked[1][0] if len(ranked) > 1 else 0.0
        if vmin > top_c >= rescue_floor and top_c - second >= float(_cfg(cfg, "semantic_rescue_margin")):
            rescued = top_rid
    # kw_only_min_terms (not in the specification; 0 or 1 = off): a row found only by the keywords
    # goes to Top matches only when it holds that many distinct question terms; otherwise it can
    # still be a weak match.
    min_terms = int(_cfg(cfg, "kw_only_min_terms") or 0)
    q_terms = (fts_terms(query, stopwords), bigram_terms(query, stopwords)) if min_terms > 1 else None
    if q_terms:
        min_terms = min(min_terms, _query_term_count(q_terms))

    main, weak_pool = [], {}
    for rowid in rows_by_rowid:
        rc = real_cos.get(rowid)
        in_fts = rowid in kw
        if rc is not None and (rc >= vmin or rowid == cross_best or rowid == rescued):
            cand = make(rowid, rc)
        elif in_fts:
            if q_terms and _matched_terms(rows_by_rowid[rowid]["content"], q_terms) < min_terms:
                weak_pool[rowid] = make(rowid, rc or 0.0)
                continue
            cand = make(rowid, 0.0)  # an FTS-only hit
        else:
            weak_pool[rowid] = make(rowid, rc or 0.0)  # step 1: below vector_min_cos
            continue
        if cand["filter_score"] < min_score:  # step 2
            weak_pool[rowid] = make(rowid, rc if rc is not None else 0.0)
            continue
        main.append(cand)
    main.sort(key=_order_key, reverse=True)

    if _cfg(cfg, "reply_sim_rerank_enabled"):  # 2b
        main = rerank_by_reply_similarity(conn, main, query_vec, cfg)
    if _cfg(cfg, "version_order_enabled"):  # 3
        try:
            main = _order_versions_newest_first(conn, main, cfg)
        except Exception as e:  # noqa: BLE001
            print(f"Warning: version ordering skipped ({type(e).__name__}: {e})", file=sys.stderr)
    ratio = _cfg(cfg, "relative_min_score_ratio")  # 4
    if main and ratio > 0:
        top = max(r["filter_score"] for r in main)
        kept = []
        for r in main:
            if r["filter_score"] >= ratio * top or r.get("_version_group"):
                kept.append(r)
            else:
                rc = real_cos.get(r["rowid"])
                weak_pool[r["rowid"]] = make(r["rowid"], rc if rc is not None else 0.0)
        main = kept
    scoped = _scoped_fact(query)
    if scoped is not None:
        # A retrieved statement with direct evidence can pass the score gate. Keep other
        # candidates for the weak section and still apply the display limits below.
        promoted = [r for r in weak_pool.values() if _has_scoped_fact(r, scoped)]
        for r in promoted:
            del weak_pool[r["rowid"]]
        main.extend(sorted(promoted, key=_order_key, reverse=True))
        main.sort(key=lambda r: _has_scoped_fact(r, scoped), reverse=True)
    main = _collapse_identical_content(main)  # 5
    strong_cap = min(limit, int(_cfg(cfg, "top_matches_max") or 0) or limit)
    main = _cap_per_turn(main, strong_cap)  # 6

    target = min(int(_cfg(cfg, "min_results")), limit)  # 7
    weak_rows = []
    if len(main) < target:
        in_main = {r["rowid"] for r in main}
        pool = [w for rid, w in weak_pool.items() if rid not in in_main
                and w["filter_score"] >= WEAK_MIN_FILTER_SCORE]
        # related-term bonus (weak_related_bonus, 0 = off): words that distinct leading results
        # share lift the weak candidates of the same story (a fact told over several exchanges)
        weight = float(_cfg(cfg, "weak_related_bonus") or 0)
        bonus = _related_evidence_bonus(query, main, pool, weight, stopwords) if weight > 0 else {}
        pool.sort(key=lambda w: (w["filter_score"] + bonus.get(w["rowid"], 0.0), w.get("timestamp") or "",
                                 w.get("id") or ""), reverse=True)
        contents = {r["content"] for r in main}
        counts = {}
        for r in main:
            if r.get("turn_id") is not None:
                counts[r["turn_id"]] = counts.get(r["turn_id"], 0) + 1
        for w in pool:
            if len(main) + len(weak_rows) >= target:
                break
            if w["content"] in contents:
                continue
            t = w.get("turn_id")
            if t is not None and counts.get(t, 0) >= 2:
                continue
            contents.add(w["content"])
            if t is not None:
                counts[t] = counts.get(t, 0) + 1
            weak_rows.append(w)

    results = [_public_row(r) for r in main] + [_public_row(r, weak=True) for r in weak_rows]
    pairs, omitted, incomplete = _build_pairs(conn, results, cfg, since=since, until=until)  # 8
    results, pairs, omitted = _check_visible_values(query, results, pairs, omitted)
    out = {"results": results, "pairs": pairs, "pairs_omitted": omitted}
    if failed_sources:
        out["search_failed_sources"] = failed_sources
    if incomplete:
        out["pairs_incomplete"] = True
    return out


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

def _fmt_saved(ts) -> str:
    dt = _parse_ts(ts)
    if dt is None:
        return str(ts)
    try:
        local = dt.astimezone()
    except (OSError, OverflowError, ValueError):
        local = dt
    return f"{local:%Y-%m-%d %H:%M} (UTC{local:%z})"


HEADER = "# Recalled Memory Context"
NO_RESULTS = "_No relevant memories found._"
NO_EVIDENCE_NOTE = ("_(No stored record answers this question; the rows below are only related. "
                    "Do not take a date, number or decision from them as the answer.)_")
VERSION_NOTE = ("_If several versions of the same content appear, the one with the newest `saved` "
                "time is the current one._")


def _notice_lines(notices):
    return "".join(f"> ⚠️ N3MC notice: {m}\n\n" for m in (notices or []))


def _turn_mark(r):
    """` turn=<turn_id>` for a record that has one, so a hit can be opened with --show-turn / --recall-thread."""
    t = r.get("turn_id")
    return f" turn={t}" if t else ""


def render_memory_context(query, data, notices=None, dedupe_pairs=False, *, connected=False) -> str:
    results = (data or {}).get("results") or []
    pairs = (data or {}).get("pairs") or {}
    omitted = (data or {}).get("pairs_omitted") or {}
    strong = [r for r in results if not r.get("weak")]
    weak = [r for r in results if r.get("weak")]
    reported = (data or {}).get("search_failed_sources")
    failed_sources = [source for source in SEARCH_SOURCES if source in reported] if isinstance(reported, list) else []
    all_failed = len(failed_sources) == len(SEARCH_SOURCES) and not results
    if failed_sources and not all_failed:
        notices = [*(notices or []), f"Memory search used only the available sources. "
                   f"Unavailable sources: {', '.join(failed_sources)}."]
    if (data or {}).get("pairs_incomplete") is True:
        notices = [*(notices or []), "Supplementary exchanges could not be displayed in full."]
    out = [f"{HEADER}\nSearch query: {query}\n\n", _notice_lines(notices)]
    if all_failed:
        return "".join(out) + "_(memory search unavailable: all search sources failed)_\n"
    n = 0
    shown_top = {}
    if strong:
        out.append("## Top matches (use these to answer the question)\n\n")
        out.append(VERSION_NOTE + "\n\n")
        for r in strong:
            n += 1
            if isinstance(r.get("id"), (str, int)):
                shown_top.setdefault(r["id"], n)
            out.append(f"## [{n}] score={r['score']:.4f} saved={_fmt_saved(r['timestamp'])} "
                       f"{r.get('agent_name') or '-'}{_turn_mark(r)}\n{r['content']}\n\n")
    else:
        message = "_No matches from the available search sources._" if failed_sources else NO_RESULTS
        out.append(message + "\n")
        if (data or {}).get("no_evidence"):
            out.append(NO_EVIDENCE_NOTE + "\n")
        out.append("\n")
    if weak:
        out.append("## Possibly related (weak matches — may be unrelated)\n\n")
        for r in weak:
            n += 1
            out.append(f"## [{n}] score={r['score']:.4f} saved={_fmt_saved(r['timestamp'])} "
                       f"{r.get('agent_name') or '-'}{_turn_mark(r)}\n{r['content']}\n\n")
    turn_ids = list(pairs)
    for t in omitted:
        if t not in turn_ids:
            turn_ids.append(t)
    if turn_ids:
        out.append("## Previous matching Q-A exchanges (supplementary context)\n\n")
        for t in turn_ids:
            rows = pairs.get(t) or []
            timestamp = rows[0].get("timestamp") if rows else None
            saved = f" saved={_fmt_saved(timestamp)}" if isinstance(timestamp, str) and timestamp else ""
            out.append(f"### turn_id: {t}{saved}\n")
            for row in rows:
                # a chunk already printed under Top matches is not printed twice (pair_dedupe_enabled)
                chunk_id = row.get("id")
                k = shown_top.get(chunk_id) if dedupe_pairs and isinstance(chunk_id, (str, int)) else None
                out.append((row["content"] if k is None else f"_(shown above as [{k}])_") + "\n")
            if t in omitted and connected:
                out.append(f"_({omitted[t]} more chunk(s) omitted. Use the target product’s CLI and data root "
                           f"with --show-turn {t} or --recall-thread {t}.)_\n")
            elif t in omitted:
                out.append(f"_({omitted[t]} more chunk(s) of this exchange omitted. Full text: "
                           f"`python -m n3memorycore_free_codex.n3memory --show-turn {t}`)_\n")
            out.append("\n")
    return "".join(out).rstrip("\n") + "\n"


def render_placeholder(text, notices=None) -> str:
    """Output without results: the header, the notices, then the placeholder line."""
    return f"{HEADER}\n\n{_notice_lines(notices)}{text}\n"
