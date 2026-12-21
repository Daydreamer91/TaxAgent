"""轻量意图路由模型（演示实现）。

生产叙事里是「INT8 动态量化轻量 BERT（145MB）」；本 demo 为了让项目离线一键跑通，
用「字符 n-gram 哈希 + 多项逻辑回归 + INT8 权重量化」实现同形态的毫秒级本地意图分类器：
- 权重以 int8 + 每类 scale 存储，推理时反量化；
- 模型文件只有几十 KB，毫秒级返回 5 类意图概率；
- 接口 `IntentClassifier.predict(text)` 与真实轻量 BERT 分类器保持一致，后续可无缝替换。

诚实标注：这不是 BERT，也不是 145MB。UI 和 README 都会明确说明。
"""
from __future__ import annotations

import hashlib
import json
import math
import random
import time
import unicodedata
from pathlib import Path
from typing import Any

import numpy as np

CLASSES = ["tax_qa", "calculate", "calc_and_file", "filing", "audit_check"]
DIM = 384
SEED = 20261021

TRAINING_DATA: dict[str, list[str]] = {
    "tax_qa": [
        "业务招待费的进项税额可以抵扣吗？",
        "业务招待费进项税额能不能抵扣",
        "餐饮发票的进项税可以抵扣吗",
        "业务招待费企业所得税扣除限额是多少",
        "业务招待费按多少比例税前扣除",
        "小型微利企业的企业所得税税率是多少",
        "小型微利企业有什么所得税优惠",
        "小型微利企业的条件是什么",
        "六税两费减半征收包括哪些税种",
        "城建税和教育费附加的税率是多少",
        "附加税的计税依据是什么",
        "增值税期末留抵税额可以结转下期吗",
        "增值税和所得税的申报期限是多久",
        "季度申报截止到几号",
        "罚款可以在企业所得税前扣除吗",
        "行政罚款能不能税前扣除",
        "小规模纳税人月销售额多少免增值税",
        "进项税额转出有哪些情形",
        "业务招待费怎么算扣除限额",
        "什么是小型微利企业",
        "研发费用加计扣除怎么规定",
        "公司的税负率多少算正常",
        "增值税一般纳税人适用哪些税率",
        "季度预缴企业所得税怎么计算",
        "业务招待费进项税转出政策依据是什么",
        "发票没有认证可以抵扣吗",
        "申报表填错了怎么办",
        "税收滞纳金可以税前扣除吗",
        "请介绍一下小微企业税收优惠政策",
        "六税两费减半政策执行到什么时候",
        "业务招待费的进项税可以抵扣吗",
        "差旅费进项税可以抵扣吗",
        "哪些进项税额不得从销项税额中抵扣",
        "小型微利企业从业人数怎么计算",
        "预缴企业所得税时如何判断小型微利企业",
    ],
    "calculate": [
        "帮我算一下这季度的增值税",
        "帮我算一下增值税和企业所得税",
        "算一下申税示例科技这季度的增值税",
        "测算一下沪盈这季度的企业所得税",
        "算算这家公司要交多少增值税",
        "帮我测算本季度应纳增值税",
        "只算增值税，不用生成申报表",
        "先帮我算一下要交多少税",
        "计算一下杭城小铺这季度的增值税和所得税",
        "帮我算算这个季度的税款是多少",
        "测算增值税税负率",
        "帮我算一下销项和进项抵扣后要交多少税",
        "这季度增值税大概要交多少",
        "算一下所得税，先不要出申报表",
        "给我测算一下这个企业本季度税金",
        "帮我算一下收入两百万的增值税",
        "计算增值税应纳税额",
        "算一下企业所得税预缴金额",
        "帮我预估一下这季度的税款",
        "只做税务测算，不出表",
        "帮我测算这季度要交多少税",
        "算一下进项税额能抵扣多少",
        "帮我单独计算企业所得税",
        "测算一下本季度增值税税负",
        "这季度要交多少税，先算给我看",
        "帮我算算附加税是多少",
        "麻烦测算一下申税示例科技本季度的税款",
        "先只算税，不用申报",
    ],
    "calc_and_file": [
        "帮我算一下申税示例科技这季度的增值税和企业所得税，没问题就直接生成申报表。",
        "帮我算一下我们公司这季度的增值税和企业所得税，没问题就直接生成申报表",
        "算一下这季度要交多少税，然后直接出申报表",
        "帮我测算本季度增值税和所得税并生成申报表",
        "先算税，没问题的话直接报税",
        "算税并生成申报表",
        "算一下税款，没问题就申报",
        "测算本季度税款并出具申报表草稿",
        "帮我算增值税和企业所得税，然后直接申报",
        "核算本季度税金并生成申报表",
        "算一下沪盈本季度的税，没异常就直接生成申报表",
        "申报本季度增值税和企业所得税，先帮我算一下",
        "帮我把这季度税算了，然后直接填申报表",
        "算一下这个季度的税，没问题就直接报税",
        "计算本季度应纳税额并申报",
        "算税出表",
        "测算税金后直接申报",
        "算一下所得税和增值税，生成申报表并提交",
        "麻烦算一下本季度税款，确认无误就申报",
        "算一下税，可以的话就出申报表",
        "帮我算一下这季度要交的税，没问题就直接生成申报表",
        "先测算本季度增值税与企业所得税，再生成申报表",
        "算一下税，顺便把申报表做了",
        "帮我核算税款并生成申报表，没问题就提交",
        "这季度税款帮我算一下，算完直接出申报表",
        "计算增值税、企业所得税并生成申报表",
        "算税，然后生成申报表",
        "帮我算算这个季度的增值税和企业所得税，正常的话就直接申报",
    ],
    "filing": [
        "帮我生成本季度的增值税申报表",
        "生成本季度企业所得税申报表草稿",
        "帮我填一下这季度的申报表",
        "导出增值税申报表",
        "做一份企业所得税季度预缴申报表",
        "上次算好的税，现在生成申报表",
        "给我出一下本季度的申报表",
        "生成增值税及附加税费申报表",
        "把申报表草稿导出来",
        "帮我整理季度申报表",
        "填写企业所得税A类预缴申报表",
        "生成申报表文件",
        "出一份季度报税用的申报表",
        "帮我做增值税申报表草稿",
        "直接生成申报表，税已经算过了",
        "把增值税申报表填好",
        "导出本季度企业所得税申报表",
        "生成申报表PDF",
        "帮我填企业所得税季度申报表",
        "生成申报表",
    ],
    "audit_check": [
        "检查一下这家公司本季度的税务风险",
        "帮我做一次申报前风控扫描",
        "看看沪盈这季度的税负率是否异常",
        "审核一下本季度申报有没有风险",
        "这家公司的增值税税负率正常吗，帮我查查风险",
        "对申税示例科技做税务风控检查",
        "扫描一下申报表风险点",
        "复核本季度申报数据风险",
        "税负率偏低有没有风险",
        "做一次税务健康检查",
        "检查申报表勾稽关系和风险",
        "评估一下这家企业的税务风险等级",
        "帮我审核这季度的申报数据",
        "有没有进项转出遗漏的风险",
        "帮我看看税负率是不是异常偏低",
        "风控扫描一下本季度的申报",
        "检查税务风险和异常指标",
        "帮我审核申报表并评估风险",
    ],
}

PREFIXES = ["", "你好，", "麻烦", "请"]
SUFFIXES = ["", "，谢谢", "。", "，尽快"]


def normalize_text(text: str) -> str:
    text = unicodedata.normalize("NFKC", text or "").lower()
    return "".join(ch for ch in text if ("\u4e00" <= ch <= "\u9fff") or ch.isalnum())


def _hash_feature(ngram: str, dim: int = DIM) -> tuple[int, float]:
    digest = hashlib.blake2b(ngram.encode("utf-8"), digest_size=8).digest()
    idx = int.from_bytes(digest[:4], "little") % dim
    sign = 1.0 if (digest[4] & 1) else -1.0
    return idx, sign


def featurize(text: str, dim: int = DIM) -> np.ndarray:
    norm = normalize_text(text)
    vec = np.zeros(dim, dtype=np.float32)
    if not norm:
        return vec
    n = len(norm)
    for size in (1, 2, 3):
        for i in range(0, max(0, n - size + 1)):
            idx, sign = _hash_feature(norm[i : i + size], dim)
            vec[idx] += sign
    norm_val = float(np.linalg.norm(vec))
    if norm_val > 0:
        vec /= norm_val
    return vec


def build_examples() -> tuple[list[str], list[int]]:
    texts: list[str] = []
    labels: list[int] = []
    for label_idx, cls in enumerate(CLASSES):
        for base in TRAINING_DATA[cls]:
            for p in PREFIXES:
                for s in SUFFIXES:
                    if p == "" and s in ("", "。") or (p in ("你好，", "麻烦", "请") and s in ("", "，谢谢")):
                        texts.append(f"{p}{base}{s}")
                        labels.append(label_idx)
    return texts, labels


def _softmax(logits: np.ndarray) -> np.ndarray:
    z = logits - np.max(logits, axis=-1, keepdims=True)
    e = np.exp(z)
    return e / np.sum(e, axis=-1, keepdims=True)


def train_model(path: str | Path | None = None, seed: int = SEED) -> dict[str, Any]:
    rng = random.Random(seed)
    np.random.seed(seed)
    texts, labels = build_examples()
    items = list(zip(texts, labels))
    rng.shuffle(items)
    texts = [t for t, _ in items]
    labels = [y for _, y in items]
    X = np.stack([featurize(t) for t in texts])
    y = np.array(labels, dtype=np.int64)
    n = len(texts)
    split = int(n * 0.85)
    X_train, y_train = X[:split], y[:split]
    X_test, y_test = X[split:], y[split:]

    def fit(X_fit: np.ndarray, y_fit: np.ndarray, epochs: int = 320, lr: float = 0.55, l2: float = 2e-4):
        W = np.zeros((len(CLASSES), DIM), dtype=np.float64)
        b = np.zeros(len(CLASSES), dtype=np.float64)
        Y = np.eye(len(CLASSES))[y_fit]
        m = len(y_fit)
        for _ in range(epochs):
            logits = X_fit @ W.T + b
            probs = _softmax(logits)
            grad = (probs - Y) / m
            gW = grad.T @ X_fit + l2 * W
            gb = grad.sum(axis=0)
            W -= lr * gW
            b -= lr * gb
        return W, b

    W_eval, b_eval = fit(X_train, y_train)
    eval_pred = np.argmax(X_test @ W_eval.T + b_eval, axis=1)
    test_acc = float((eval_pred == y_test).mean())

    W, b = fit(X, y, epochs=420)
    train_pred = np.argmax(X @ W.T + b, axis=1)
    train_acc = float((train_pred == y).mean())

    # INT8 对称量化（按类别行做 max-abs scaling）
    weights_q: list[list[int]] = []
    scales: list[float] = []
    for row in W:
        max_abs = float(np.max(np.abs(row))) or 1.0
        scale = max_abs / 127.0
        q = np.clip(np.round(row / scale), -127, 127).astype(int)
        weights_q.append(q.tolist())
        scales.append(round(scale, 10))

    model = {
        "model_type": "hashed_char_ngram_int8_logreg",
        "version": "demo-1.0",
        "feature": {"dim": DIM, "ngram_min": 1, "ngram_max": 3, "hash": "blake2b"},
        "classes": CLASSES,
        "weights_int8": weights_q,
        "weight_scales": scales,
        "bias": [round(float(x), 8) for x in b],
        "meta": {
            "note": "演示用轻量意图分类器（非 BERT）；生产可替换为微调并 INT8 量化的轻量 BERT",
            "train_size": n,
            "test_size": n - split,
            "test_accuracy": round(test_acc, 4),
            "full_train_accuracy": round(train_acc, 4),
            "quantization": "per-row symmetric int8",
        },
    }
    if path is not None:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(model, ensure_ascii=False), encoding="utf-8")
        model["meta"]["file_size_bytes"] = p.stat().st_size
    return model


class IntentClassifier:
    def __init__(self, model: dict[str, Any], model_path: str | Path | None = None):
        self.model = model
        self.model_path = str(model_path) if model_path else None
        self.classes: list[str] = list(model["classes"])
        self.dim: int = int(model["feature"]["dim"])
        self.scales = np.array(model["weight_scales"], dtype=np.float32)
        Wq = np.array(model["weights_int8"], dtype=np.float32)
        self.W = Wq * self.scales[:, None]
        self.b = np.array(model["bias"], dtype=np.float32)
        self.meta: dict[str, Any] = dict(model.get("meta", {}))

    @classmethod
    def load_or_train(cls, path: str | Path) -> "IntentClassifier":
        p = Path(path)
        if p.exists():
            model = json.loads(p.read_text(encoding="utf-8"))
            inst = cls(model, p)
            inst.meta.setdefault("file_size_bytes", p.stat().st_size)
            return inst
        model = train_model(p)
        return cls(model, p)

    def info(self) -> dict[str, Any]:
        size = self.meta.get("file_size_bytes") or (Path(self.model_path).stat().st_size if self.model_path and Path(self.model_path).exists() else None)
        return {
            "model_type": self.model.get("model_type"),
            "version": self.model.get("version"),
            "classes": self.classes,
            "dim": self.dim,
            "file_size_bytes": size,
            "file_size_kb": round(size / 1024, 1) if size else None,
            "meta": self.meta,
        }

    def probabilities(self, text: str) -> dict[str, float]:
        vec = featurize(text, self.dim)
        logits = self.W @ vec + self.b
        probs = _softmax(logits)
        return {cls: float(probs[i]) for i, cls in enumerate(self.classes)}

    def predict(self, text: str) -> dict[str, Any]:
        t0 = time.perf_counter()
        probs = self.probabilities(text)
        top = max(probs.items(), key=lambda kv: kv[1])
        label, confidence = top[0], top[1]
        latency_ms = (time.perf_counter() - t0) * 1000.0
        source = "model"
        if confidence < 0.55:
            h = self._heuristic(text)
            if h:
                label, source = h, "model+heuristic"
        return {
            "intent": label,
            "confidence": round(confidence, 4),
            "probabilities": {k: round(v, 4) for k, v in probs.items()},
            "latency_ms": round(latency_ms, 3),
            "source": source,
            "model": "int8_hashed_logreg_demo",
        }

    @staticmethod
    def _heuristic(text: str) -> str | None:
        t = text or ""
        wants_calc = any(k in t for k in ("算一下", "测算", "算算", "只算", "计算一下", "帮我算", "核算", "单独计算"))
        negated_file = any(
            k in t for k in ("不用生成申报表", "不用出表", "不要生成申报表", "不要出表", "不出表", "不用申报", "先不要生成", "先不要出表", "不要申报表", "不申报")
        )
        wants_file = any(k in t for k in ("申报表", "申报", "报税", "出表", "填表")) and not negated_file
        if wants_calc and wants_file:
            return "calc_and_file"
        if wants_calc:
            return "calculate"
        if wants_file:
            return "filing"
        if any(k in t for k in ("风控", "风险", "异常", "审核", "复核")):
            return "audit_check"
        if "?" in t or "？" in t or t.rstrip().endswith("吗") or any(
            k in t for k in ("怎么", "如何", "多少", "能否", "可以", "政策", "规定", "税率", "期限", "条件", "依据")
        ):
            return "tax_qa"
        return None


if __name__ == "__main__":  # pragma: no cover
    p = Path(__file__).resolve().parents[2] / "data" / "intent_classifier.json"
    m = train_model(p)
    print(json.dumps(m["meta"], ensure_ascii=False, indent=2))
