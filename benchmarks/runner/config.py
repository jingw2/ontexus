"""Run configuration resolved from CLI flags and environment variables.

No user or /tmp paths are hardcoded. Dataset roots default under
``~/ontexus-bench-data`` (override with ``ONTEXUS_BENCH_DATA_ROOT``), and every
scorer/dataset file has an explicit env override.
"""
from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DATA_ROOT = Path(os.environ.get("ONTEXUS_BENCH_DATA_ROOT", Path.home() / "ontexus-bench-data"))


def _env_path(name: str, default: Path | None) -> Path | None:
    value = os.environ.get(name)
    return Path(value) if value else default


@dataclass
class Config:
    dataset: str
    run_id: str
    out_dir: Path
    limit: int = 0
    workers: int = 1
    ids: list[str] = field(default_factory=list)

    model: str = os.environ.get("ONTEXUS_BENCH_MODEL", "deepseek-flash")
    api_base: str = os.environ.get("ONTEXUS_BENCH_API_BASE", "https://api.deepseek.com")
    max_rounds: int = int(os.environ.get("ONTEXUS_BENCH_MAX_ROUNDS", "30"))
    database_url: str | None = os.environ.get("ONTEXUS_BENCH_DATABASE_URL")
    evo_root: Path | None = _env_path("ONTEXUS_BENCH_EVO_ROOT", None)
    judge_deps: Path | None = _env_path("ONTEXUS_BENCH_JUDGE_DEPS", None)
    workdir: Path = Path(os.environ.get("ONTEXUS_BENCH_WORKDIR", str(Path(tempfile.gettempdir()) / "ontexus-bench")))

    # dataset paths (resolved lazily in the adapters via helpers below)
    bird_json: Path | None = None
    bird_db_root: Path | None = None
    insight_json_dir: Path | None = None
    insight_csv_dir: Path | None = None
    ddr_db: Path | None = None
    ddr_ids: Path | None = None
    ddr_qa: Path | None = None

    # insight branch parameters (frozen defaults)
    insight_max_questions: int = int(os.environ.get("ONTEXUS_BENCH_INSIGHT_MAX_QUESTIONS", "3"))
    insight_branch_depth: int = int(os.environ.get("ONTEXUS_BENCH_INSIGHT_BRANCH_DEPTH", "4"))
    insight_max_rounds: int = int(os.environ.get("ONTEXUS_BENCH_INSIGHT_MAX_ROUNDS", "6"))

    @property
    def run_dir(self) -> Path:
        return self.out_dir / self.run_id

    def resolve_dataset_paths(self) -> None:
        if self.dataset == "bird":
            self.bird_json = _env_path("ONTEXUS_BENCH_BIRD_JSON",
                                       DATA_ROOT / "bird" / "bird-data" / "full_archive" / "minidev" / "MINIDEV" / "mini_dev_sqlite.json")
            self.bird_db_root = _env_path("ONTEXUS_BENCH_BIRD_DB_ROOT", (self.bird_json.parent / "dev_databases") if self.bird_json else None)
        elif self.dataset == "insight":
            self.insight_json_dir = _env_path("ONTEXUS_BENCH_INSIGHT_JSON_DIR", DATA_ROOT / "insight" / "hf_repo_full" / "json")
            self.insight_csv_dir = _env_path("ONTEXUS_BENCH_INSIGHT_CSV_DIR", DATA_ROOT / "insight" / "hf_repo_full" / "notebooks" / "csvs")
        elif self.dataset == "ddr":
            self.ddr_db = _env_path("ONTEXUS_BENCH_DDR_DB", DATA_ROOT / "ddr" / "raw" / "10k_financial_data.db")
            self.ddr_ids = _env_path("ONTEXUS_BENCH_DDR_IDS", DATA_ROOT / "ddr" / "raw" / "entity_ids.json")
            self.ddr_qa = _env_path("ONTEXUS_BENCH_DDR_QA", DATA_ROOT / "ddr" / "raw" / "qa.json")
        else:
            raise ValueError(f"unknown dataset: {self.dataset!r} (expected bird|insight|ddr)")

    def require(self, path: Path | None, name: str) -> Path:
        if path is None or not path.exists():
            raise FileNotFoundError(f"{name} not found: {path}")
        return path
