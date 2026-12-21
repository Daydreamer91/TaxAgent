"""全局配置。所有路径都可以通过环境变量覆盖，便于测试和部署。"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent


@dataclass
class Settings:
    data_dir: Path = field(default_factory=lambda: ROOT_DIR / "data")
    storage_dir: Path = field(default_factory=lambda: ROOT_DIR / "data")
    skills_dir: Path = field(default_factory=lambda: ROOT_DIR / "skills")
    static_dir: Path = field(default_factory=lambda: ROOT_DIR / "app" / "static")
    models_dir: Path = field(default_factory=lambda: ROOT_DIR / "models")
    fixtures_path: Path = field(default_factory=lambda: ROOT_DIR / "data" / "fixtures.json")
    policies_path: Path = field(default_factory=lambda: ROOT_DIR / "data" / "policies.json")
    jwt_secret: str = "huishuitong-demo-dev-secret-change-me-in-production-2026"
    jwt_algorithm: str = "HS256"
    access_token_minutes: int = 8 * 60
    checkpoint_backend: str = "sqlite"  # sqlite | postgres
    postgres_dsn: str = ""

    def __post_init__(self) -> None:
        for name in ("data_dir", "storage_dir", "skills_dir", "static_dir", "models_dir", "fixtures_path", "policies_path"):
            value = getattr(self, name)
            if not isinstance(value, Path):
                setattr(self, name, Path(value))

    @property
    def business_db_path(self) -> Path:
        return self.storage_dir / "business.db"

    @property
    def checkpoint_db_path(self) -> Path:
        return self.storage_dir / "checkpoints.db"

    @property
    def intent_model_path(self) -> Path:
        return self.storage_dir / "intent_classifier.json"

    @classmethod
    def from_env(cls, storage_dir: str | Path | None = None) -> "Settings":
        storage = Path(storage_dir) if storage_dir else Path(os.getenv("TAXAGENT_STORAGE_DIR", str(ROOT_DIR / "data")))
        return cls(
            data_dir=ROOT_DIR / "data",
            storage_dir=storage,
            skills_dir=ROOT_DIR / "skills",
            static_dir=ROOT_DIR / "app" / "static",
            models_dir=ROOT_DIR / "models",
            fixtures_path=ROOT_DIR / "data" / "fixtures.json",
            policies_path=ROOT_DIR / "data" / "policies.json",
            jwt_secret=os.getenv("TAXAGENT_JWT_SECRET", "huishuitong-demo-dev-secret-change-me-in-production-2026"),
            access_token_minutes=int(os.getenv("TAXAGENT_TOKEN_MINUTES", str(8 * 60))),
            checkpoint_backend=os.getenv("TAXAGENT_CHECKPOINT_BACKEND", "sqlite"),
            postgres_dsn=os.getenv("TAXAGENT_POSTGRES_DSN", ""),
        )
