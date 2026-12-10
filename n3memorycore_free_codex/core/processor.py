"""Text preparation, embeddings and hybrid recall."""

from collections import Counter, defaultdict
from dataclasses import dataclass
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
        start = max(start + 1, end - min(overlap, max_chars - 1, (end - start) // 2))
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


def _collapse(hits):
    keep = {}
    ranking_keys = ("score", "filter_score", "cos_sim", "keyword_relevance", "_version_group")
    for row in hits:
        leader = keep.setdefault(row["content"], row)
        if (row["timestamp"], row["id"]) > (leader["timestamp"], leader["id"]):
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
    requested = _requested_evidence(query)
    promote_supported = requested and requested.kind in {"time", "person", "carrier"}
    for row in candidates.values():
        decay = compute_time_decay(row["timestamp"], cfg["half_life_days"], now)
        multiplier = decay * b_session(row.get("session_id"), session_id)
        strong_cos = row["cos_sim"] if row["cos_sim"] >= cfg["vector_min_cos"] else 0
        lexical = 0.3 * row["keyword_relevance"]
        best = 0.7 * strong_cos + lexical
        original = 0.7 * row["cos_sim"] + lexical
        direct = _has_evidence(row["content"], requested) if requested else False
        if (best >= cfg["min_score"] and best > 1e-6) or (promote_supported and direct):
            normal.append(dict(row, cos_sim=strong_cos, filter_score=best,
                               score=best * multiplier, weak=False, _direct=direct))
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
        if row["filter_score"] >= cutoff or row.get("_version_group") or (promote_supported and row.get("_direct")):
            strong.append(row)
        else:
            weak.append(dict(row, weak=True))
    if promote_supported:
        strong.sort(key=lambda row: row["_direct"], reverse=True)
    strong = _cap(_collapse(strong), limit)
    unsupported = []
    failed_pairs = set()
    if requested:
        visible, _, _ = _pairs(conn, strong, cfg, since, until, failed_pairs)
        supporting_turns = {turn for turn, rows in visible.items()
                            if any(_has_evidence(row["content"], requested) for row in rows)}
        unsupported = [row for row in strong if not row["_direct"] and row.get("turn_id") not in supporting_turns]
        strong = [row for row in strong if row not in unsupported]
    query_terms = set(db.fts_terms(query)) | set(db.fts_terms(query, bigram=True))
    matches = set().union(*(_term_matches(row["content"], query_terms) for row in strong))
    def weak_key(row):
        terms = _term_matches(row["content"], query_terms)
        bonus = cfg["weak_related_bonus"] if terms & matches and terms - matches else 0.0
        return row["filter_score"] + bonus, row["timestamp"], row["id"]
    weak.sort(key=weak_key, reverse=True)
    weak = [dict(row, weak=True) for row in unsupported] + weak
    target = min(limit, max(len(strong) + len(unsupported), cfg["min_results"]))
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


_value_patterns = {
    "money": r"(?:[¥$€£]\s*\d|[\d,.]+\s*(?:円|万円|ドル|USD|JPY|euros?))",
    "email": r"[\w.+-]+@[\w.-]+\.[a-zA-Z]{2,}",
    "phone": r"(?:\+?\d[\d(). -]{6,}\d)",
    "birth": r"\d{4}[-/年]\d{1,2}[-/月]\d{1,2}",
    "people": r"\d[\d,]*\s*(?:名|人|people|staff|members|employees)",
    "percent": r"(?:\d+(?:[.,]\d+)?|[〇零一二三四五六七八九十百]+)\s*(?:[%％]|percent\b|パーセント|割)",
    "time": r"(?:\b\d{1,2}:\d{2}\b|\d{1,2}\s*(?:a\.?m\.?|p\.?m\.?|時)"
            r"|before noon|after noon|noon|midnight|正午|午前中|日の出|日没)",
}

_roles = r"店長|館長|所長|センター長|部長|責任者|代表者?|担当者|校長|支配人|国王|首相|社長|会長"
_platform = re.compile(r"(?<![a-z0-9])(?:android|ios|ipados|macos|windows)(?![a-z0-9])", re.I)
_percentage_attributes = (
    r"\btax(?:es)?\b|\bVAT\b|税",
    r"\bdiscount\b|割引|値引",
    r"\bhumidity\b|湿度",
    r"\binterest\b|金利|利率",
)
_time_attributes = {
    "check-in": r"check[ -]?in|チェックイン|入場受付",
    "check-out": r"check[ -]?out|チェックアウト",
    "start": r"start\w*|begin\w*|kick[ -]?off|開演|開会|開始|始ま",
    "end": r"ends?|finish\w*|conclud\w*|閉会|終演|終了|終わ",
    "open": r"open\w*|開店|開館|開場",
    "close": r"clos\w+|閉店|閉館",
    "departure": r"depart\w*|leav\w*|出発|発車",
    "arrival": r"arriv\w*|到着|着席",
}
_shipment_qualifiers = {
    "international": r"international|overseas|abroad|国際|海外|国外",
    "domestic": r"domestic|within the country|国内",
    "sample": r"samples?|サンプル|試料|検体|見本",
}
_carrier_value = re.compile(
    r"(?:shipp?\w*|sent|send\w*|dispatch\w*|deliver\w*)[^。;]{0,40}?"
    r"(?:\bvia\b|\busing\b|\bby\b|\bwith\b)\s+(?P<carrier>[A-Z][\w&.-]+(?:\s+[A-Z][\w&.-]+){0,3})"
    r"|(?:carrier|courier)\s*(?:is|was|:)\s+(?P<stated>[A-Z][\w&.-]+(?:\s+[A-Z][\w&.-]+){0,3})"
    r"|(?:配送業者|運送会社|配送会社|発送業者)[はを：:]\s*(?P<jp>[\w・ー-]{2,30}?)(?:です|を利用|を使用|を使|で発送|に依頼|[\s、]|$)"
    r"|(?P<jp_via>[\w・ー-]{2,30})で(?:発送|配送|送付)(?:する|します|した|しました|される|されます)"
)


@dataclass(frozen=True)
class EvidenceQuestion:
    kind: str
    query: str
    subject: str = ""
    attribute: str = ""
    qualifiers: tuple[str, ...] = ()


def _scope_text(text):
    return re.sub(r"[^\w]+", "", text.casefold())


def _requested_evidence(query):
    if len(query) > 160 or len(query.splitlines()) != 1:
        return None
    if match := re.search(rf"^\s*(.+?)(?:の|での)({_roles}).{{0,12}}(?:誰|だれ|名前|氏名|お名前)", query):
        return EvidenceQuestion("person", query, _scope_text(match[1]), match[2])
    platform = _platform.search(query)
    if (platform and len(_platform.findall(query)) == 1
            and re.search(r"\bversion\b|バージョン", query, re.I)
            and re.search(r"\bminimum\b|\bat least\b|最低|最小|下限", query, re.I)):
        return EvidenceQuestion("platform_minimum", query, attribute=platform[0])
    if re.search(r"何\s*(?:[%％]|パーセント|割)|\bwhat percent(?:age)?\b", query, re.I):
        attribute = next((p for p in _percentage_attributes if re.search(p, query, re.I)), "")
        return EvidenceQuestion("percent", query, attribute=attribute)
    if re.search(r"\b(?:which|what|who)\b.*\b(?:carrier|courier)\b", query, re.IGNORECASE):
        qualifiers = tuple(name for name, pattern in _shipment_qualifiers.items() if re.search(pattern, query, re.I))
        return EvidenceQuestion("carrier", query, qualifiers=qualifiers)
    if re.search(r"\b(?:what time|when)\b|何時|時刻", query, re.I):
        for name, attribute in _time_attributes.items():
            match = re.search(attribute, query, re.I)
            if match:
                side = query[:match.start()]
                if not re.search(r"[ぁ-んァ-ン一-鿿]", query):
                    side = re.sub(r"^\s*(?:what time|when)\s*(?:does|did|will|is|was)?\s*(?:the|a)?\b\s*", "", side,
                                  flags=re.I)
                    if not side.strip():
                        side = re.sub(r"^\s*(?:time\s+)?(?:for|of|at)\s+(?:the\s+)?", "", query[match.end():], flags=re.I)
                else:
                    side = re.sub(r"(?:の|は|が|を)+$", "", side)
                subject = _scope_text(side)
                if subject:
                    return EvidenceQuestion("time", query, subject, name)
    for pattern, kind in (
        (r"how much|\b(?:price|fee|budget|cost)\b.*[?？]|"
         r"^(?:(?:please )?tell me|give me|show me|state|provide)\b.*\b(?:price|fee|budget|cost)\b|いくら|金額|料金|予算", "money"),
        (r"e-?mail address|メールアドレス", "email"),
        (r"phone number|電話番号", "phone"),
        (r"birth(?:day| date)|生年月日|誕生日", "birth"),
        (r"how many (?:people|staff|members|employees)|何人|人数", "people"),
    ):
        if re.search(pattern, query, re.IGNORECASE):
            return EvidenceQuestion(kind, query)
    return None


def _has_evidence(content, request):
    kind, query = request.kind, request.query
    content = db.fts_index_text(content)
    for part in re.findall(r"[^\n。？！?！;；]+(?:[。？！?！;；]|$|(?=\n))", content):
        if part.endswith(("?", "？")):
            continue
        for clause in re.split(r"(?<!\b[aApP])\.(?=\s)|(?:、|,\s*)(?:一方|ただし|whereas\b|while\b|but\b)", part):
            if re.search(r"\b(?:maybe|unknown|unconfirmed|might|not decided|hypothetically|if)\b|未定|未確認|"
                         r"かもしれ|未回答|仮に|担当(?:では|じゃ)ない", clause, re.I):
                continue
            if request.subject and request.subject not in _scope_text(clause):
                continue
            if kind == "person":
                stated = re.search(rf"{request.attribute}(?:の(?:名前|氏名))?\s*[は：:=]\s*([^、。\n;]+)", clause)
                if stated and not re.match(r"定休日|休み|営業時間|不在|不明|誰|だれ|未", stated[1].strip()):
                    return True
            elif kind == "platform_minimum":
                for statement in re.split(r"[,、]|\b(?:but|while|whereas)\b|\band\b(?!\s+(?:above|up|later|higher|newer)\b)",
                                          clause, flags=re.I):
                    if re.search(r"\bnot\b|非対応|未対応", statement, re.I):
                        continue
                    version = re.search(rf"(?<![a-z0-9]){re.escape(request.attribute)}\s*"
                                        r"(?:の?最低対応|の?最低)?(?:version\s*|バージョン\s*)?"
                                        r"(?:is\s+|は\s*|[:：]\s*)?v?\d+(?:\.\d+)*", statement, re.I)
                    if version and re.search(r"\bminimum\b|\bat least\b|\b(?:or|and) (?:later|newer|higher|above|up)\b|"
                                             r"\d\+|最低|最小|下限|以降|以上", statement, re.I):
                        return True
            elif kind == "carrier":
                if (_carrier_value.search(clause) and
                    all(re.search(_shipment_qualifiers[name], clause, re.I) for name in request.qualifiers)):
                    return True
            else:
                if kind == "percent" and request.attribute and not re.search(request.attribute, clause, re.I):
                    continue
                if kind == "time" and not re.search(_time_attributes[request.attribute], clause, re.I):
                    continue
                for match in re.finditer(_value_patterns[kind], clause, re.IGNORECASE):
                    if match[0].strip().casefold() not in query.casefold():
                        return True
    return False


def fmt_saved(timestamp):
    try:
        local = _parse_timestamp(timestamp).astimezone()
        return local.strftime("%Y-%m-%d %H:%M (UTC%z)")
    except (OSError, TypeError, ValueError, OverflowError):
        return str(timestamp)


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
                command = (f"Use the connected product CLI with its data root and `--show-turn {turn}`."
                           if connected else f"Full text: `python -m n3memorycore_free_codex.n3memory --show-turn {turn}`")
                lines.append(f"_({omitted[turn]} more chunk(s) of this exchange omitted. {command})_")
    return "\n\n".join(lines) + "\n"
