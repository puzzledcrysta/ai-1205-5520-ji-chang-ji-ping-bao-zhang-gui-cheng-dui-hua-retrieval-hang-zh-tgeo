"""BM25+, CRC32 40-dim TF vector cosine, RRF fusion, and two-pass online softmax."""

from __future__ import annotations

import math
import re
import unicodedata
from typing import Sequence
import zlib

from .contracts import ApronBulletinDoc, ApronSearchHit

PROJ_DIM = 40


def segment_notam_tokens(text: str) -> list[str]:
    """Tokenize ICAO runway/taxiway/stand codes and CJK unigrams/bigrams."""
    clean = unicodedata.normalize("NFKC", text or "").strip()
    tokens: list[str] = []
    for part in re.findall(r"[A-Za-z0-9]+(?:[-/][A-Za-z0-9]+)*|[\u4e00-\u9fff]+", clean):
        if re.fullmatch(r"[\u4e00-\u9fff]+", part):
            tokens.extend(list(part))
            tokens.extend(part[i: i + 2] for i in range(len(part) - 1))
        else:
            tokens.append(part.upper())
    return tokens


def online_softmax_pass(logits: Sequence[float]) -> list[float]:
    """Single-pass running max/normalizer update followed by normalization."""
    if not logits:
        return []
    m_curr = float("-inf")
    d_curr = 0.0
    vals: list[float] = []
    for raw in logits:
        v = float(raw)
        if math.isnan(v) or math.isinf(v):
            raise ValueError("non-finite logit passed to online_softmax_pass")
        vals.append(v)
        if v > m_curr:
            d_curr = d_curr * math.exp(m_curr - v) + 1.0 if m_curr != float("-inf") else 1.0
            m_curr = v
        else:
            d_curr += math.exp(v - m_curr)
    if d_curr <= 0.0 or math.isinf(d_curr):
        return [1.0 / len(vals)] * len(vals)
    return [math.exp(v - m_curr) / d_curr for v in vals]


def crc32_tf_vector(text: str, dims: int = PROJ_DIM) -> list[float]:
    """Project character bigrams and ICAO tokens into 40-dim unit vector via CRC32."""
    norm = unicodedata.normalize("NFKC", text or "").lower().strip()
    vec = [0.0] * dims
    if not norm:
        return vec
    toks = segment_notam_tokens(norm)
    for idx in range(max(0, len(norm) - 1)):
        toks.append("BG:" + norm[idx: idx + 2])
    for tok in toks:
        crc = zlib.crc32(tok.encode("utf-8")) & 0xFFFFFFFF
        idx_slot = crc % dims
        sign = 1.0 if ((crc >> 16) & 1) == 0 else -1.0
        boost = 1.5 if ("/" in tok or "-" in tok) else 1.0
        vec[idx_slot] += sign * boost
    norm_l2 = math.sqrt(sum(x * x for x in vec))
    return [x / norm_l2 for x in vec] if norm_l2 > 1e-12 else vec


def compute_bm25_plus(
    query_tokens: Sequence[str],
    docs_tokens: Sequence[list[str]],
    doc_facilities: Sequence[str],
    target_facilities: Sequence[str],
    k1: float = 1.5,
    b: float = 0.75,
    delta: float = 1.0,
    icao_weight: float = 2.6,
) -> list[float]:
    """Compute BM25+ scores adding lower-bound delta=1.0 to positive TF terms."""
    total_docs = len(docs_tokens)
    if total_docs == 0:
        return []
    avg_dl = max(1.0, sum(len(d) for d in docs_tokens) / total_docs)

    doc_freq: dict[str, int] = {}
    for toks in docs_tokens:
        for tok in set(toks):
            doc_freq[tok] = doc_freq.get(tok, 0) + 1

    unique_q = list(dict.fromkeys(query_tokens))
    target_set = {f.upper() for f in target_facilities}

    scores: list[float] = []
    for idx, d_toks in enumerate(docs_tokens):
        dl = len(d_toks)
        tf_dict: dict[str, int] = {}
        for tok in d_toks:
            tf_dict[tok] = tf_dict.get(tok, 0) + 1

        total = 0.0
        for qt in unique_q:
            tf = tf_dict.get(qt, 0)
            if tf <= 0:
                continue
            df = doc_freq.get(qt, 0)
            idf = math.log((total_docs + 1.0) / max(1.0, float(df)))
            denom = tf + k1 * (1.0 - b + b * (dl / avg_dl))
            total += idf * (((tf * (k1 + 1.0)) / max(denom, 1e-9)) + delta)

        if doc_facilities[idx].upper() in target_set:
            total += icao_weight
        scores.append(total)
    return scores


def score_and_fuse_notams(
    docs: Sequence[ApronBulletinDoc],
    query_text: str,
    query_tokens: Sequence[str],
    target_facilities: Sequence[str],
    rrf_k_param: int = 52,
    k1: float = 1.5,
    b: float = 0.75,
    delta: float = 1.0,
    icao_weight: float = 2.6,
    ips_exponent: float = 0.32,
    lex_mult: float = 1.0,
    vec_mult: float = 1.0,
) -> tuple[list[ApronSearchHit], float]:
    """Run BM25+ and CRC32 vector retrieval with scale-invariant RRF + IPS."""
    if not docs:
        return [], 1.0

    docs_toks = [segment_notam_tokens(f"{d.title} {d.bulletins} {d.facility_id}") for d in docs]
    raw_lex = compute_bm25_plus(
        query_tokens=query_tokens,
        docs_tokens=docs_toks,
        doc_facilities=[d.facility_id for d in docs],
        target_facilities=target_facilities,
        k1=k1,
        b=b,
        delta=delta,
        icao_weight=icao_weight,
    )
    scaled_lex = [s * lex_mult * d.lex_scale for s, d in zip(raw_lex, docs)]

    q_vec = crc32_tf_vector(query_text)
    raw_vec = [
        sum(a * b_val for a, b_val in zip(q_vec, crc32_tf_vector(f"{d.title} {d.bulletins}")))
        for d in docs
    ]
    scaled_vec = [s * vec_mult * d.vec_scale for s, d in zip(raw_vec, docs)]

    # Rank-only RRF guarantees invariance under any positive scalar channel multiplier.
    order_lex = sorted(range(len(docs)), key=lambda i: (-scaled_lex[i], docs[i].notam_id))
    order_vec = sorted(range(len(docs)), key=lambda i: (-scaled_vec[i], docs[i].notam_id))

    rank_lex_map = {idx: rk + 1 for rk, idx in enumerate(order_lex)}
    rank_vec_map = {idx: rk + 1 for rk, idx in enumerate(order_vec)}

    q_set = set(query_tokens)
    q_len = max(1, len(q_set))

    rows: list[tuple[int, float, float, float]] = []
    for idx in range(len(docs)):
        rl = rank_lex_map[idx]
        rv = rank_vec_map[idx]
        rrf_v = (1.0 / (rrf_k_param + rl)) + (1.0 / (rrf_k_param + rv))
        prop = (1.0 / max(1.0, float(rl))) ** ips_exponent
        ips_v = rrf_v * (1.0 + (1.0 - prop) * 0.14)
        ov = len(q_set & set(docs_toks[idx])) / q_len
        rows.append((idx, rrf_v, ips_v, ov))

    rows.sort(key=lambda r: (-r[1], -r[3], docs[r[0]].notam_id))
    probs = online_softmax_pass([r[1] * 90.0 for r in rows])

    hits: list[ApronSearchHit] = []
    for (idx, rrf_v, ips_v, ov), prob in zip(rows, probs):
        doc = docs[idx]
        hits.append(
            ApronSearchHit(
                notam_id=doc.notam_id,
                facility_id=doc.facility_id,
                bm25p_raw=round(scaled_lex[idx], 6),
                vec_cos=round(scaled_vec[idx], 6),
                rank_lex=rank_lex_map[idx],
                rank_vec=rank_vec_map[idx],
                rrf_val=round(rrf_v, 8),
                ips_rrf=round(ips_v, 8),
                prob=round(prob, 8),
                token_overlap=round(ov, 6),
            )
        )

    if len(probs) <= 1:
        ent_ratio = 0.0
    else:
        ent = -sum(p * math.log(max(p, 1e-12)) for p in probs)
        ent_ratio = ent / math.log(len(probs))

    return hits, round(ent_ratio, 6)
