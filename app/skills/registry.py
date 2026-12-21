"""Agent Skills 渐进式披露注册表。

- 启动时只扫描每个技能包的 SKILL.md 前置元数据（name / title / description / keywords），
  形成轻量“目录”，不读取 rules.json 正文；
- 子图节点判断需要哪个税种规则包时，才调用 load_pack() 读取完整 SKILL.md 与 rules.json；
- 每次加载/跳过的上下文 token 用启发式估算，用于演示“按需加载节省上下文”。
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from app.utils import estimate_tokens


def _parse_frontmatter(text: str) -> dict[str, Any]:
    meta: dict[str, Any] = {}
    if not text.startswith("---"):
        return meta
    end = text.find("\n---", 3)
    if end == -1:
        return meta
    block = text[3:end]
    for line in block.splitlines():
        line = line.strip()
        if not line or ":" not in line:
            continue
        key, value = line.split(":", 1)
        key, value = key.strip(), value.strip()
        if value.startswith("[") and value.endswith("]"):
            meta[key] = [v.strip() for v in value[1:-1].split(",") if v.strip()]
        else:
            meta[key] = value
    return meta


class SkillRegistry:
    def __init__(self, skills_dir: str | Path):
        self.skills_dir = Path(skills_dir)
        self._catalog: dict[str, dict[str, Any]] = {}
        self._scan()

    def _scan(self) -> None:
        if not self.skills_dir.exists():
            return
        for child in sorted(self.skills_dir.iterdir()):
            skill_md = child / "SKILL.md"
            if not child.is_dir() or not skill_md.exists():
                continue
            text = skill_md.read_text(encoding="utf-8")
            meta = _parse_frontmatter(text)
            name = meta.get("name") or child.name
            catalog_blob = " ".join(str(meta.get(k, "")) for k in ("name", "title", "description", "when_to_use", "keywords"))
            self._catalog[name] = {
                "name": name,
                "dir": child,
                "skill_md": skill_md,
                "rules_path": child / "rules.json",
                "title": meta.get("title", name),
                "description": meta.get("description", ""),
                "when_to_use": meta.get("when_to_use", ""),
                "version": meta.get("version", "demo"),
                "keywords": meta.get("keywords", []),
                "catalog_tokens": estimate_tokens(catalog_blob),
            }

    def catalog(self) -> list[dict[str, Any]]:
        """只返回轻量目录元数据，不包含规则正文。"""
        out = []
        for name, meta in self._catalog.items():
            out.append({k: meta[k] for k in ("name", "title", "description", "when_to_use", "version", "keywords", "catalog_tokens")})
        return out

    def catalog_tokens(self) -> int:
        return sum(m["catalog_tokens"] for m in self._catalog.values())

    def names(self) -> list[str]:
        return list(self._catalog.keys())

    def load_pack(self, name: str) -> dict[str, Any]:
        if name not in self._catalog:
            raise KeyError(f"未知技能包: {name}")
        meta = self._catalog[name]
        body = meta["skill_md"].read_text(encoding="utf-8")
        rules: dict[str, Any] = {}
        if meta["rules_path"].exists():
            rules = json.loads(meta["rules_path"].read_text(encoding="utf-8"))
        full_tokens = estimate_tokens(body) + estimate_tokens(json.dumps(rules, ensure_ascii=False))
        return {
            "name": name,
            "title": meta["title"],
            "version": meta["version"],
            "description": meta["description"],
            "body": body,
            "rules": rules,
            "full_tokens": full_tokens,
            "catalog_tokens": meta["catalog_tokens"],
        }

    def select_for_stage(self, stage: str) -> list[str]:
        """按子图阶段决定需要披露哪些规则包。"""
        if stage == "calculate":
            return [n for n in ("vat_general_taxpayer", "cit_small_low_profit", "surtax_reduction") if n in self._catalog]
        if stage == "audit":
            return [n for n in ("risk_audit",) if n in self._catalog]
        return []

    def stage_metrics(self, stage: str, loaded: list[str]) -> dict[str, Any]:
        needed = self.select_for_stage(stage)
        new_names = [n for n in needed if n not in loaded]
        skipped = [n for n in self._catalog if n not in loaded and n not in new_names]
        loaded_tokens = 0
        for n in new_names:
            loaded_tokens += self.load_pack(n)["full_tokens"]
        skipped_tokens = sum(self.load_pack(n)["full_tokens"] for n in skipped)
        total_all = sum(self.load_pack(n)["full_tokens"] for n in self._catalog)
        return {
            "stage": stage,
            "catalog_tokens": self.catalog_tokens(),
            "loaded_this_stage": new_names,
            "already_loaded": [n for n in loaded if n in self._catalog],
            "skipped": skipped,
            "loaded_tokens_this_stage": loaded_tokens,
            "skipped_full_tokens": skipped_tokens,
            "all_packs_full_tokens": total_all,
            "tokens_saved_this_stage": skipped_tokens,
        }


_SKILL_REF_RE = re.compile(r"[a-z_]+")
