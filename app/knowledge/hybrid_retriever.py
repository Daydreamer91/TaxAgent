"""混合检索：BM25 + 本地稠密向量（代替 Milvus）+ RRF 融合 + 轻量重排。

诚实标注：
- 演示不依赖外部 Milvus 服务，使用“字符 n-gram 哈希向量 + 余弦相似度”的本地向量索引作为替身；
  接口 `vector_search()` 与向量库形态一致，生产可替换为 Milvus collection。
- 重排器为本地确定性特征重排（RRF + 词项覆盖 + 标题/标签命中），不是 cross-encoder 模型；
  生产可替换为 bge-reranker 等模型。
- 知识库为演示摘要，不构成正式税务意见。
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter
from pathlib import Path
from typing import Any

STOPWORDS = {"的", "了", "吗", "呢", "是", "在", "和", "与", "及", "对", "有", "哪些", "如何", "怎么", "什么", "是否", "可以", "需要", "应该", "规定", "多少", "时候", "情况"}
# 演示用口语 → 规范术语扩展，提升政策问答的句子召回（生产可替换为同义词词典 / query rewrite 模型）
QUERY_EXPANSIONS = {
    "城建税": "城市维护建设税",
    "教育附加": "教育费附加",
    "留抵": "留抵税额",
    "招待费": "业务招待费",
    "小微": "小型微利企业",
    "进项税": "进项税额",
    "所得税": "企业所得税",
}


def expand_query_text(query: str) -> str:
    extras = [canonical for slang, canonical in QUERY_EXPANSIONS.items() if slang in (query or "")]
    return (query or "") + (" " + " ".join(extras) if extras else "")
_ASCII_RE = re.compile(r"[a-z0-9]+")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")


def tokenize(text: str) -> list[str]:
    text = (text or "").lower()
    tokens: list[str] = []
    for seg in _CJK_RE.findall(text):
        for i in range(len(seg) - 1):
            tokens.append(seg[i : i + 2])
        tokens.extend(list(seg))
    tokens.extend(_ASCII_RE.findall(text))
    return [t for t in tokens if t not in STOPWORDS]


def query_terms(text: str) -> set[str]:
    return set(tokenize(text))


class BM25Index:
    def __init__(self, docs: list[dict[str, Any]], k1: float = 1.5, b: float = 0.75):
        self.docs = docs
        self.k1 = k1
        self.b = b
        self.doc_tokens = [tokenize(f"{d['title']} {d['content']} {' '.join(d.get('tags', []))}") for d in docs]
        self.doc_len = [len(t) for t in self.doc_tokens]
        self.avgdl = sum(self.doc_len) / max(1, len(self.doc_len))
        self.df: Counter[str] = Counter()
        for toks in self.doc_tokens:
            for term in set(toks):
                self.df[term] += 1
        self.tf = [Counter(t) for t in self.doc_tokens]

    def score(self, query: str, doc_idx: int) -> float:
        q_tokens = tokenize(query)
        if not q_tokens:
            return 0.0
        n = len(self.docs)
        dl = self.doc_len[doc_idx] or 1
        s = 0.0
        for term in q_tokens:
            f = self.tf[doc_idx].get(term, 0)
            if not f:
                continue
            df = self.df.get(term, 0)
            idf = math.log(1 + (n - df + 0.5) / (df + 0.5))
            denom = f + self.k1 * (1 - self.b + self.b * dl / self.avgdl)
            s += idf * (f * (self.k1 + 1)) / denom
        return s

    def search(self, query: str) -> list[float]:
        return [self.score(query, i) for i in range(len(self.docs))]


class LocalDenseVectorIndex:
    """本地稠密向量替身：字符 1-3 gram 哈希到 256 维并 L2 归一化，余弦相似度检索。"""

    def __init__(self, docs: list[dict[str, Any]], dim: int = 256):
        self.docs = docs
        self.dim = dim
        self.vectors = [self._embed(f"{d['title']} {d['content']} {' '.join(d.get('tags', []))}") for d in docs]

    def _embed(self, text: str) -> list[float]:
        text = (text or "").lower()
        vec = [0.0] * self.dim
        for n in (1, 2, 3):
            for i in range(0, max(0, len(text) - n + 1)):
                gram = text[i : i + n]
                if gram.isspace():
                    continue
                digest = hashlib.blake2b(gram.encode("utf-8"), digest_size=8).digest()
                h = int.from_bytes(digest[:4], "little")
                idx = h % self.dim
                sign = 1.0 if (digest[4] & 1) else -1.0
                vec[idx] += sign
        norm = math.sqrt(sum(v * v for v in vec)) or 1.0
        return [v / norm for v in vec]

    @staticmethod
    def _cosine(a: list[float], b: list[float]) -> float:
        return sum(x * y for x, y in zip(a, b))

    def search(self, query: str) -> list[float]:
        qv = self._embed(query)
        return [self._cosine(qv, dv) for dv in self.vectors]


class HybridRetriever:
    def __init__(self, policies_path: str | Path):
        data = json.loads(Path(policies_path).read_text(encoding="utf-8"))
        self.docs: list[dict[str, Any]] = data.get("documents", [])
        self.disclaimer = data.get("_disclaimer", "")
        self.bm25 = BM25Index(self.docs)
        self.vector = LocalDenseVectorIndex(self.docs)
        self.hash_note = "本地哈希向量代替 Milvus；BM25 + RRF + 特征重排"

    def _candidates(self, query: str) -> list[dict[str, Any]]:
        bm25_scores = self.bm25.search(query)
        dense_scores = self.vector.search(query)
        bm25_rank = sorted(range(len(self.docs)), key=lambda i: bm25_scores[i], reverse=True)
        dense_rank = sorted(range(len(self.docs)), key=lambda i: dense_scores[i], reverse=True)
        rrf_k = 60.0
        fused: dict[int, float] = {}
        for rank, idx in enumerate(bm25_rank):
            fused[idx] = fused.get(idx, 0.0) + 1.0 / (rrf_k + rank + 1)
        for rank, idx in enumerate(dense_rank):
            fused[idx] = fused.get(idx, 0.0) + 1.0 / (rrf_k + rank + 1)
        max_bm25 = max(bm25_scores) or 1.0
        max_dense = max(dense_scores) or 1.0
        out = []
        for idx, rrf in fused.items():
            d = self.docs[idx]
            out.append(
                {
                    "idx": idx,
                    "id": d["id"],
                    "title": d["title"],
                    "doc_no": d.get("doc_no", ""),
                    "effective_from": d.get("effective_from", ""),
                    "effective_to": d.get("effective_to", ""),
                    "tags": d.get("tags", []),
                    "content": d["content"],
                    "bm25_score": round(bm25_scores[idx], 4),
                    "dense_score": round(dense_scores[idx], 4),
                    "bm25_norm": round(bm25_scores[idx] / max_bm25, 4) if max_bm25 > 0 else 0.0,
                    "dense_norm": round(dense_scores[idx] / max_dense, 4) if max_dense > 0 else 0.0,
                    "rrf_score": round(rrf, 6),
                }
            )
        return out

    def rerank(self, query: str, candidates: list[dict[str, Any]], top_k: int = 3) -> list[dict[str, Any]]:
        terms = query_terms(query)
        max_rrf = max((c["rrf_score"] for c in candidates), default=1.0) or 1.0
        reranked = []
        for c in candidates:
            doc_text = f"{c['title']} {c['content']} {' '.join(c['tags'])}"
            doc_terms = query_terms(doc_text)
            coverage = len(terms & doc_terms) / max(1, len(terms))
            title_hit = sum(1 for t in terms if t in (c["title"] + " " + " ".join(c["tags"])))
            title_boost = min(1.0, title_hit / max(1, len(terms)))
            score = 0.55 * (c["rrf_score"] / max_rrf) + 0.30 * coverage + 0.15 * title_boost
            c2 = dict(c)
            c2["term_coverage"] = round(coverage, 4)
            c2["rerank_score"] = round(score, 5)
            reranked.append(c2)
        reranked.sort(key=lambda x: (x["rerank_score"], x["bm25_score"], x["dense_score"]), reverse=True)
        for i, c in enumerate(reranked):
            c["rank"] = i + 1
            c["source"] = "bm25+local_dense+rrf+feature_rerank"
        return reranked[:top_k]

    def search(self, query: str, top_k: int = 3, candidate_k: int = 10) -> list[dict[str, Any]]:
        cands = self._candidates(query)
        cands.sort(key=lambda c: c["rrf_score"], reverse=True)
        cands = cands[:candidate_k]
        results = self.rerank(query, cands, top_k=top_k)
        return results

    def hybrid_candidates(self, query: str, candidate_k: int = 10) -> list[dict[str, Any]]:
        cands = self._candidates(query)
        cands.sort(key=lambda c: c["rrf_score"], reverse=True)
        return cands[:candidate_k]

    def extract_sentences(self, query: str, docs: list[dict[str, Any]], max_sentences: int = 3) -> list[dict[str, Any]]:
        expanded = expand_query_text(query)
        terms = {t for t in query_terms(expanded) if len(t) >= 2} or query_terms(expanded)
        n_docs = max(1, len(self.docs))
        idf = {t: math.log(1 + (n_docs - self.bm25.df.get(t, 0) + 0.5) / (self.bm25.df.get(t, 0) + 0.5)) for t in terms}
        scored: list[dict[str, Any]] = []
        fallback: dict[str, Any] | None = None
        for doc_rank, doc in enumerate(docs):
            sentences = [s.strip() for s in re.split(r"[。\n]", doc["content"]) if s.strip()]
            if not sentences:
                continue
            # 主题词加分按“文档”统一计入（同一文档内各句加同样的分）：
            # 这样既不改变文档内部的句子排序（正文里明确提到“税率”的句子仍胜出），
            # 又能让主题词只出现在标题/标签里的文档（如“六税两费”）不被通用句抢走引用。
            doc_context = f"{doc['title']} {' '.join(doc.get('tags', []))}"
            doc_bonus = 0.5 * sum(idf[t] for t in (terms & set(tokenize(doc_context))))
            doc_factor = 0.9 + 0.1 * float(doc.get("rerank_score", 0.0))
            matched_any = False
            for s in sentences:
                matched = terms & set(tokenize(s))
                if not matched:
                    continue
                matched_any = True
                score = (sum(idf[t] for t in matched) + doc_bonus) * doc_factor
                scored.append(
                    {"doc_id": doc["id"], "doc_title": doc["title"], "sentence": s, "score": round(score, 4), "overlap": len(matched)}
                )
            # 兜底：正文句子没有任何问题词、但文档本身命中了主题词（如“六税两费是什么”），
            # 取该文档首句作为主题句引用，前提是文档确实有主题词命中。
            if not matched_any and doc_bonus > 0 and fallback is None:
                fallback = {
                    "doc_id": doc["id"],
                    "doc_title": doc["title"],
                    "sentence": sentences[0],
                    "score": round(doc_bonus * doc_factor, 4),
                    "overlap": 0,
                }
        if not scored and fallback is not None:
            scored.append(fallback)
        scored.sort(key=lambda x: x["score"], reverse=True)
        if not scored:
            return []
        top_score = scored[0]["score"] or 1.0
        picked: list[dict[str, Any]] = []
        seen_docs: set[str] = set()
        for item in scored:
            if item["score"] < top_score * 0.62:
                continue  # 只保留与最佳证据强度接近的句子，避免拼入弱相关政策
            if item["doc_id"] in seen_docs:
                continue  # 每篇文档先取最能回答的一句，保证引用来源多样
            picked.append(item)
            seen_docs.add(item["doc_id"])
            if len(picked) >= max_sentences:
                break
        return picked
