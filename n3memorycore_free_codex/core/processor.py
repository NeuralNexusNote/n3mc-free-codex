"""Text preparation, embeddings and hybrid recall."""

from collections import Counter, defaultdict
from datetime import datetime, timezone
from math import sqrt
import re
import struct
import sys
from threading import Lock
from time import monotonic

from . import database as db

MODEL_NAME = "intfloat/multilingual-e5-base"
MODEL_RETRY_SECONDS = 60
_model_lock = Lock()
_models = {}
_failed = {}
_boundaries = re.compile(r"\r?\n[ \t]*\r?\n|[.!?](?=\s)|[。！？]")
_fence = re.compile(r"(?m)^[ \t]{0,3}(`{3,}|~{3,})[^\r\n]*(?:\r?\n|$)")


def _load_model(name):
    from sentence_transformers import SentenceTransformer

    try:
        return SentenceTransformer(name)
    except Exception as original:
        from huggingface_hub import snapshot_download
        try:
            local = snapshot_download(name, local_files_only=True)
            return SentenceTransformer(local, local_files_only=True)
        except Exception:
            raise original from None


def get_model(name=MODEL_NAME):
    with _model_lock:
        if name not in _models:
            if monotonic() - _failed.get(name, float("-inf")) < MODEL_RETRY_SECONDS:
                raise RuntimeError("embedding model is in its retry interval")
            try:
                model = _load_model(name)
            except Exception as error:
                _failed[name] = monotonic()
                print(f"N3MC: could not load {name}: {error}", file=sys.stderr)
                raise
            _models.clear()
            _models[name] = model
            _failed.pop(name, None)
        return _models[name]


def embed_passage(content, name=MODEL_NAME):
    return get_model(name).encode("passage: " + content, normalize_embeddings=True).tolist()


def embed_query(query, name=MODEL_NAME):
    return get_model(name).encode("query: " + query, normalize_embeddings=True).tolist()


def sanitize_text(value):
    return value.encode("utf-8", "ignore").decode("utf-8")


def purify_text(text):
    text = sanitize_text(text)
    output, offset = [], 0
    while opening := _fence.search(text, offset):
        marker = opening[1]
        closing = re.compile(rf"(?m)^[ \t]{{0,3}}{marker[0]}{{{len(marker)},}}[ \t]*(?=\r?$)")
        end = closing.search(text, opening.end())
        output.extend((text[offset:opening.start()], "[code omitted]"))
        offset = end.end() if end else len(text)
    return "".join(output) + text[offset:]



def _is_ascii_word_char(ch):
    return ch.isascii() and (ch.isalnum() or ch == "_")


def _overlap_start(text, start, end):
    """Where the overlap with the previous chunk begins (spec 5.1 "the overlap starts at a word"): ``start``
    itself, unless that cut falls inside an ASCII word; then just after the first whitespace before ``end``.
    An overlap without whitespace is kept."""
    if 0 < start < end and _is_ascii_word_char(text[start - 1]) and _is_ascii_word_char(text[start]):
        for index in range(start, end):
            if text[index].isspace():
                while index < end and text[index].isspace():
                    index += 1
                return index
    return start


def chunk_text(text, max_chars=400, overlap=40):
    if max_chars < 1 or overlap < 0:
        raise ValueError("invalid chunk bounds")
    chunks, start, covered = [], 0, 0
    while start < len(text):
        end = min(start + max_chars, len(text))
        if end < len(text):
            boundaries = [match for match in _boundaries.finditer(text, max(start, covered), end)]
            paragraphs = [match.end() for match in boundaries if "\n" in match[0]]
            ends = paragraphs or [match.end() for match in boundaries]
            if ends:
                end = ends[-1]
        chunk = text[start:end]
        if chunk.strip():
            chunks.append(chunk)
        if end == len(text):
            break
        covered = end
        start = max(start + 1, _overlap_start(text, end - min(overlap, max_chars - 1, (end - start) // 2), end))
    return chunks


def add_chunk_prefixes(chunks, role):
    chunks = [chunk for chunk in chunks if chunk.strip()]
    if len(chunks) == 1:
        return [f"[{role}] {chunks[0]}"]
    return [f"[{role} {index}/{len(chunks)}] {chunk}" for index, chunk in enumerate(chunks, 1)]


def cosine_sim_from_l2(distance):
    return max(0.0, 1.0 - distance ** 2 / 2)


def keyword_relevance(score, maximum, threshold=0.1, small_db=False):
    if small_db:
        return -score / maximum if maximum else 0.0
    return -score / max(1.0, maximum) if -score >= threshold else 0.0


def _parse_timestamp(value):
    time = datetime.fromisoformat(value.removesuffix("Z") + ("+00:00" if value.endswith("Z") else ""))
    return time if time.tzinfo else time.replace(tzinfo=timezone.utc)


def compute_time_decay(timestamp, half_life_days=90, now=None):
    try:
        age = ((now or datetime.now(timezone.utc)) - _parse_timestamp(timestamp)).total_seconds() / 86400
        return 2 ** (-max(0, age) / half_life_days)
    except (TypeError, ValueError, OverflowError):
        return 1.0


def b_session(record_session, current_session):
    return 1.0 if record_session and record_session == current_session else 0.6


def _cosine(a, b):
    product = sum(x * y for x, y in zip(a, b))
    scale = sqrt(sum(x * x for x in a) * sum(y * y for y in b))
    return product / scale if scale else 0.0


def _use_reply_vectors(conn, hits, query_vector, cfg, since=None, until=None):
    turns = {row["turn_id"] for row in hits if row.get("turn_id")}
    if not turns or not query_vector:
        return
    # Batch lookups to keep the SQLite bound-variable count predictable.
    vectors = defaultdict(list)
    turn_ids = sorted(turns)
    bounds, params = db.time_filter(since, until)
    try:
        for start in range(0, len(turn_ids), 100):
            batch = turn_ids[start:start + 100]
            clauses = ",".join("?" for _ in batch)
            sql = f"""SELECT m.turn_id, v.embedding FROM memories m
                      JOIN memories_vec v ON v.rowid=m.rowid
                      WHERE m.turn_id IN ({clauses}) AND m.content LIKE '[claude%'{bounds}"""
            for turn, blob in conn.execute(sql, [*batch, *params]):
                vectors[turn].append(struct.unpack(f"<{len(blob) // 4}f", blob))
    except Exception:
        return
    lead = max((row["score"] for row in hits), default=0)
    if not lead:
        return
    alpha = cfg["reply_sim_alpha"]
    for row in hits:
        replies = vectors.get(row.get("turn_id"))
        similarity = _cosine(query_vector, [sum(col) for col in zip(*replies)]) if replies else 0
        bonus = max(0, (similarity - cfg["reply_sim_floor"]) / cfg["reply_sim_span"])
        row["score"] = (1 - alpha) * row["score"] / lead + alpha * bonus
    hits.sort(key=lambda row: row["score"], reverse=True)


def _newest_first(conn, hits, cfg, since=None, until=None):
    positions = defaultdict(list)
    for pos, row in enumerate(hits):
        if row.get("turn_id"):
            positions[row["turn_id"]].append(pos)
    if len(positions) < 2:
        return hits
    reps, first = {}, {}
    for turn_id in positions:
        exchange = db.get_memories_by_turn_id(conn, turn_id, since, until)
        if not exchange:
            continue
        row = min(exchange, key=lambda item: item["rowid"])
        first[turn_id] = row["timestamp"], row["id"]
        for reply in exchange:
            if reply["content"].startswith("[claude") and len(reply["content"]) >= cfg["version_min_chars"]:
                vector = db.vector_for(conn, reply["rowid"])
                if vector is not None:
                    reps[turn_id] = vector
                break
    group = {turn_id: turn_id for turn_id in reps}

    def root(turn_id):
        while group[turn_id] != turn_id:
            turn_id = group[turn_id]
        return turn_id

    turns = list(reps)
    for index, turn in enumerate(turns):
        for other in turns[:index]:
            if _cosine(reps[turn], reps[other]) >= cfg["version_sim_threshold"]:
                group[root(turn)] = root(other)
    connected = defaultdict(list)
    for turn in turns:
        connected[root(turn)].append(turn)
    ordered = list(hits)
    for cluster in connected.values():
        if len(cluster) < 2:
            continue
        slots = sorted(index for turn in cluster for index in positions[turn])
        sorted_turns = sorted(cluster, key=first.__getitem__, reverse=True)
        sources = [index for turn in sorted_turns for index in positions[turn]]
        for slot, source in zip(slots, sources):
            ordered[slot] = dict(hits[source], score=hits[slot]["score"],
                                 filter_score=hits[slot]["filter_score"], _version_group=True)
    return ordered


# Answered exchanges. A reply is cut into parts at runs of 。!！?？, at line breaks and at an ASCII "."
# followed by white space ("1.5" stays whole); a part ends with a question when its last character, after
# trailing white space, closing brackets and quotes, is ? or ？ ("!?" and "?!" count as questions).
_ROLE_PREFIX_RE = re.compile(r"^\[[^\]]*\]\s*")
_PART_SPLIT_RE = re.compile(r"(?<=[。!！?？])(?![。!！?？)）」』】〕\]}\"'”’》〉])|\n|(?<=\.)\s")
_PART_TRAIL = " \t\r\n\u3000)）」』】〕]}\"'”’》〉"


def _strip_role(content):
    return _ROLE_PREFIX_RE.sub("", content or "", count=1).strip()


def _ends_with_question(part):
    text = part.rstrip(_PART_TRAIL)
    if not text:
        return False
    if text[-1] in "?？":
        return True
    return text[-1] in "!！" and len(text) >= 2 and text[-2] in "?？"


def _is_question_row(content):
    return (content or "").startswith("[user") and _ends_with_question(_strip_role(content))


def reply_tier(reply):
    """1: a reply whose end is not a question. 2: it ends with a question, but an earlier part does not.
    3: no reply, or every part of it ends with a question (a pure counter-question)."""
    parts = [part.strip() for part in _PART_SPLIT_RE.split(reply or "") if part and part.strip()]
    if not parts:
        return 3
    if not _ends_with_question(parts[-1]):
        return 1
    return 3 if all(_ends_with_question(part) for part in parts) else 2


def _reply_tiers(conn, turns, since=None, until=None):
    """One query per 100 exchanges, in the search's own period: the [claude rows of each turn in rowid order,
    prefixes removed and joined, as a tier."""
    texts = {turn: [] for turn in turns}
    bounds, params = db.time_filter(since, until)
    turn_ids = sorted(texts)
    for start in range(0, len(turn_ids), 100):
        batch = turn_ids[start:start + 100]
        clauses = ",".join("?" for _ in batch)
        sql = f"""SELECT m.turn_id, m.content FROM memories m
                  WHERE m.turn_id IN ({clauses}) AND m.content LIKE '[claude%'{bounds} ORDER BY m.rowid"""
        for turn, content in conn.execute(sql, [*batch, *params]):
            texts[turn].append(_strip_role(content))
    return {turn: reply_tier("\n".join(parts)) for turn, parts in texts.items()}


def _answered_choice(conn, hits, query, since=None, until=None):
    """Returns ({question content: id of the representative row}, kept rows, moved rows). Rule 1: rows of the
    same question (a [user row ending with a question) are represented by the newest exchange of the lowest
    tier. Rule 2: a question identical to the search query whose exchanges are all of tier 3 is no basis for
    an answer: the rows of those exchanges move to the weak candidates."""
    asked_text = query.strip()
    groups = defaultdict(list)
    for row in hits:
        if row.get("turn_id") and _is_question_row(row["content"]):
            groups[row["content"]].append(row)
    asked = {content for content in groups if _strip_role(content) == asked_text}
    todo = {content: rows for content, rows in groups.items() if len(rows) >= 2 or content in asked}
    if not todo:
        return {}, hits, []
    tiers = _reply_tiers(conn, {row["turn_id"] for rows in todo.values() for row in rows}, since, until)
    chosen, drop = {}, set()
    for content, rows in todo.items():
        best = min(tiers.get(row["turn_id"], 3) for row in rows)
        if content in asked:
            drop.update(row["turn_id"] for row in rows if tiers.get(row["turn_id"], 3) == 3)
            if best == 3:
                continue
        chosen[content] = max((row for row in rows if tiers.get(row["turn_id"], 3) == best),
                              key=lambda row: (row["timestamp"], row["id"]))["id"]
    kept = [row for row in hits if not (row.get("turn_id") and row["turn_id"] in drop)]
    return chosen, kept, [row for row in hits if row.get("turn_id") and row["turn_id"] in drop]


def _collapse(hits, chosen=None):
    chosen = chosen or {}
    keep = {}
    ranking_keys = ("score", "filter_score", "cos_sim", "keyword_relevance", "_version_group")
    for row in hits:
        leader = keep.setdefault(row["content"], row)
        if row["content"] in chosen:
            newer = row is not leader and row["id"] == chosen[row["content"]]
        else:
            newer = (row["timestamp"], row["id"]) > (leader["timestamp"], leader["id"])
        if newer:
            ranks = {key: leader[key] for key in ranking_keys if key in leader}
            keep[row["content"]] = dict(row, **ranks)
    return list(keep.values())


def _cap(hits, limit):
    count = Counter()
    output = []
    for row in hits:
        if len(output) >= limit:
            break
        turn = row.get("turn_id")
        if turn and count[turn] >= 2:
            continue
        count[turn] += 1
        output.append(row)
    return output


def _pairs(conn, hits, cfg, since, until, failed):
    pairs, omitted, order = {}, {}, {}
    budget = cfg["pair_max_chars"]
    turns = dict.fromkeys(row["turn_id"] for row in hits if row.get("turn_id") and not row["weak"])
    for turn in list(turns)[:cfg["pair_top_n"]]:
        if turn in failed:
            continue
        try:
            rows = db.get_memories_by_turn_id(conn, turn, since, until)
        except Exception as error:
            failed.add(turn)
            print(f"N3MC: supplementary exchange lookup failed: {error}", file=sys.stderr)
            continue
        if rows:
            order[turn] = rows[0]["timestamp"]
        for index, row in enumerate(rows):
            if len(row["content"]) > budget:
                omitted[turn] = len(rows) - index
                return pairs, omitted, order
            pairs.setdefault(turn, []).append(row)
            budget -= len(row["content"])
    return pairs, omitted, order


def hybrid_search(conn, query, cfg, session_id=None, since=None, until=None, *, query_vec=None):
    if not query.strip():
        return {"results": [], "pairs": {}, "pairs_omitted": {}}
    query = query[:cfg["search_query_max_chars"]]
    candidates, failed = {}, []
    limit = cfg["search_result_limit"]
    try:
        if query_vec is None:
            query_vec = embed_query(query, cfg["embed_model"])
        for row in db.search_vector(conn, query_vec, 3 * limit, since, until):
            candidates[row["id"]] = dict(row, cos_sim=cosine_sim_from_l2(row["distance"]), keyword_relevance=0.0)
    except Exception as error:
        failed.append("vector")
        print(f"Warning: vector search degraded ({error})", file=sys.stderr)
    small_db = db.count_memories(conn) <= 2
    for bigram in (False, True):
        try:
            rows = db.search_fts(conn, query, 3 * limit, since, until, bigram=bigram)
        except Exception as error:
            source = "bigram" if bigram else "trigram"
            failed.append(source)
            print(f"N3MC: {source} search failed: {error}", file=sys.stderr)
            continue
        maximum = max((-row["bm25"] for row in rows), default=0)
        for row in rows:
            hit = candidates.setdefault(row["id"], dict(row, cos_sim=0.0, keyword_relevance=0.0))
            relevance = keyword_relevance(row["bm25"], maximum, cfg["bm25_min_threshold"], small_db)
            hit["keyword_relevance"] = max(hit["keyword_relevance"], relevance)
    normal, weak = [], []
    now = datetime.now(timezone.utc)
    for row in candidates.values():
        decay = compute_time_decay(row["timestamp"], cfg["half_life_days"], now)
        multiplier = decay * b_session(row.get("session_id"), session_id)
        strong_cos = row["cos_sim"] if row["cos_sim"] >= cfg["vector_min_cos"] else 0
        lexical = 0.3 * row["keyword_relevance"]
        best = 0.7 * strong_cos + lexical
        original = 0.7 * row["cos_sim"] + lexical
        if best >= cfg["min_score"] and best > 1e-6:
            normal.append(dict(row, cos_sim=strong_cos, filter_score=best,
                               score=best * multiplier, weak=False))
        if original > 1e-6 and (strong_cos != row["cos_sim"] or best < cfg["min_score"]):
            weak.append(dict(row, filter_score=original, score=original * multiplier, weak=True))
    normal.sort(key=lambda row: (row["score"], row["timestamp"], row["id"]), reverse=True)
    if cfg["reply_sim_rerank_enabled"]:
        _use_reply_vectors(conn, normal, query_vec, cfg, since, until)
    if cfg["version_order_enabled"]:
        try:
            normal = _newest_first(conn, normal, cfg, since, until)
        except Exception as error:
            print(f"N3MC: version ordering unavailable: {error}", file=sys.stderr)
    cutoff = max((row["filter_score"] for row in normal), default=0) * cfg["relative_min_score_ratio"]
    strong = []
    for row in normal:
        if row["filter_score"] >= cutoff or row.get("_version_group"):
            strong.append(row)
        else:
            weak.append(dict(row, weak=True))
    chosen = {}
    if strong:
        chosen, strong, moved = _answered_choice(conn, strong, query, since, until)
        weak.extend(dict(row, weak=True) for row in moved)
    strong = _cap(_collapse(strong, chosen), limit)
    failed_pairs = set()
    query_terms = set(db.fts_terms(query)) | set(db.fts_terms(query, bigram=True))
    matches = set().union(*(_term_matches(row["content"], query_terms) for row in strong))
    def weak_key(row):
        terms = _term_matches(row["content"], query_terms)
        bonus = cfg["weak_related_bonus"] if terms & matches and terms - matches else 0.0
        return row["filter_score"] + bonus, row["timestamp"], row["id"]
    weak.sort(key=weak_key, reverse=True)
    target = min(limit, max(len(strong), cfg["min_results"]))
    seen = {row["content"] for row in strong}
    more = []
    for row in weak:
        if row["content"] not in seen:
            if len(_cap(strong + more + [row], limit)) > len(strong) + len(more):
                more.append(row)
                seen.add(row["content"])
        if len(strong) + len(more) >= target:
            break
    hits = strong + more if len(strong) < target else strong
    pairs, omitted, order = _pairs(conn, hits, cfg, since, until, failed_pairs)
    result = {"results": hits, "pairs": pairs, "pairs_omitted": omitted, "pair_timestamps": order}
    if failed:
        result["search_failed_sources"] = failed
    if failed_pairs:
        result["pairs_failed"] = sorted(failed_pairs)
    return result


def _term_matches(content, terms):
    content = db.fts_index_text(content).casefold()
    return {word for word in terms if word in content}


def fmt_saved(timestamp):
    try:
        parsed = _parse_timestamp(timestamp)
    except (TypeError, AttributeError, ValueError, OverflowError):
        return str(timestamp)
    try:
        local = parsed.astimezone()
    except (OSError, OverflowError):
        try:
            local = (parsed - parsed.utcoffset()).replace(tzinfo=timezone.utc)
        except (OverflowError, ValueError):
            return str(timestamp)
    return local.strftime("%Y-%m-%d %H:%M (UTC%z)")


def render_memory_context(query, data, notices=(), *, pair_dedupe=True, connected=False, unavailable=None):
    lines = ["# Recalled Memory Context"]
    if query is not None:
        lines.append(f"Search query: {query}")
    lines.extend(f"> ⚠️ N3MC notice: {notice}" for notice in notices)
    if unavailable:
        return "\n\n".join([*lines, f"_(memory search unavailable: {unavailable})_"]) + "\n"
    rows = data.get("results", [])
    pairs, omitted = data.get("pairs", {}), data.get("pairs_omitted", {})
    failed = data.get("search_failed_sources", [])
    sources = ("vector", "trigram", "bigram")
    available = [source for source in sources if source not in failed]
    if not available and not (rows or pairs or omitted):
        return "\n\n".join([*lines, "_(memory search unavailable: all search sources failed)_"]) + "\n"
    if failed:
        lines.append("_(partial memory search: failed sources: " + ", ".join(failed) + ")_")
    if data.get("response_incomplete"):
        if not (rows or pairs or omitted):
            return "\n\n".join([*lines, "_(memory search unavailable: no usable results in the server response)_"]) + "\n"
        lines.append("_(partial memory search: some fields or records in the server response could not be used)_")
    if data.get("pairs_failed"):
        lines.append("_(Some supplementary exchanges could not be loaded. Ranked matches remain available.)_")
    top = [row for row in rows if not row.get("weak")]
    weak = [row for row in rows if row.get("weak")]
    if not top:
        if failed and not rows:
            lines.append("_No matches from available search sources: " + ", ".join(available) + "._")
        else:
            lines.append("_No relevant memories found._")
    printed = {}
    for heading, group in (("Top matches (use these to answer the question)", top),
                           ("Possibly related (weak matches — may be unrelated)", weak)):
        if not group:
            continue
        lines.append("## " + heading)
        if group is top:
            lines.append("_If several versions of the same content appear, the one with the newest `saved` time is the current one._")
        for row in group:
            number = len(printed) + 1
            printed[row["id"]] = number
            agent = f' {row["agent_name"]}' if row.get("agent_name") else ""
            turn = f' turn={row["turn_id"]}' if row.get("turn_id") else ""
            lines.append(f'## [{number}] score={row["score"]:.4f} saved={fmt_saved(row["timestamp"])}{agent}{turn}\n{row["content"]}')
    if pairs or omitted:
        lines.append("## Previous matching Q-A exchanges (supplementary context)")
        for turn in dict.fromkeys([*pairs, *omitted]):
            exchange = pairs.get(turn, [])
            time = data.get("pair_timestamps", {}).get(turn) or (exchange[0]["timestamp"] if exchange else None)
            lines.append(f"### turn_id: {turn}" + (f" saved={fmt_saved(time)}" if time else ""))
            for row in exchange:
                if pair_dedupe and row["id"] in printed:
                    lines.append(f'_(shown above as [{printed[row["id"]]}])_')
                else:
                    lines.append(row["content"])
            if turn in omitted:
                command = (f"Use the connected product CLI with its data root and "
                           f"`--show-turn {turn}` or `--recall-thread {turn}`."
                           if connected else f"Full text: `python -m n3memorycore_free_codex.n3memory --show-turn {turn}`")
                lines.append(f"_({omitted[turn]} more chunk(s) of this exchange omitted. {command})_")
    return "\n\n".join(lines) + "\n"
