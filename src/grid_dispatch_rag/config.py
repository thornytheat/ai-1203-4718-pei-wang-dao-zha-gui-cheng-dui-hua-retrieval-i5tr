from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from grid_dispatch_rag.grounded_answer_synth import SynthesisPolicy
from grid_dispatch_rag.scoped_clause_recall import RecallPolicy


@dataclass(frozen=True)
class RuntimeConfig:
    code_version: str
    config_dir: Path
    data_dir: Path
    db_path: Path
    recall_policy: RecallPolicy
    synthesis_policy: SynthesisPolicy
    max_history_turns: int
    substation_catalog: dict[str, Any]
    config_hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "code_version": self.code_version,
            "config_dir": str(self.config_dir),
            "data_dir": str(self.data_dir),
            "db_path": str(self.db_path),
            "recall_policy": self.recall_policy.to_dict(),
            "synthesis_policy": self.synthesis_policy.to_dict(),
            "max_history_turns": self.max_history_turns,
            "config_hash": self.config_hash,
        }


def _default_project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def compute_config_hash(
    retrieval_raw: dict[str, Any],
    catalog_raw: dict[str, Any],
) -> str:
    canonical = json.dumps(
        {"retrieval_policy": retrieval_raw, "substation_catalog": catalog_raw},
        sort_keys=True,
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()[:16]


def load_runtime_config(
    *,
    config_dir: str | Path | None = None,
    data_dir: str | Path | None = None,
    db_path: str | Path | None = None,
    retrieval_overrides: dict[str, Any] | None = None,
) -> RuntimeConfig:
    root = _default_project_root()
    cfg_dir = Path(config_dir or os.environ.get("GRID_RAG_CONFIG_DIR") or (root / "configs"))
    rt_data_dir = Path(data_dir or os.environ.get("GRID_RAG_DATA_DIR") or (root / "runtime_data"))
    rt_data_dir.mkdir(parents=True, exist_ok=True)
    resolved_db = Path(db_path) if db_path is not None else (rt_data_dir / "grid_dispatch_rag.sqlite")

    retrieval_file = cfg_dir / "retrieval_policy.json"
    catalog_file = cfg_dir / "substation_catalog.json"
    retrieval_raw: dict[str, Any] = json.loads(retrieval_file.read_text(encoding="utf-8"))
    catalog_raw: dict[str, Any] = json.loads(catalog_file.read_text(encoding="utf-8"))

    if retrieval_overrides:
        for key, val in retrieval_overrides.items():
            retrieval_raw[key] = val

    weights = retrieval_raw.get("channel_weights", {})
    recall_policy = RecallPolicy(
        bm25_k1=float(retrieval_raw.get("bm25_k1", 1.4)),
        bm25_b=float(retrieval_raw.get("bm25_b", 0.75)),
        rrf_k=int(retrieval_raw.get("rrf_k", 45)),
        weight_bm25=float(weights.get("bm25", 0.45)),
        weight_semantic=float(weights.get("semantic", 0.35)),
        weight_structural=float(weights.get("structural", 0.20)),
        ips_clip_min=float(retrieval_raw.get("ips_clip_min", 0.22)),
        ips_enabled=bool(retrieval_raw.get("ips_enabled", True)),
        top_k=int(retrieval_raw.get("top_k", 5)),
        min_recall_score=float(retrieval_raw.get("min_recall_score", 0.04)),
    )
    synthesis_policy = SynthesisPolicy(
        calibration_temperature=float(retrieval_raw.get("calibration_temperature", 1.85)),
        calibration_bias=float(retrieval_raw.get("calibration_bias", -0.35)),
        ood_energy_threshold=float(retrieval_raw.get("ood_energy_threshold", 0.58)),
        ood_min_domain_overlap=float(retrieval_raw.get("ood_min_domain_overlap", 0.14)),
        min_calibrated_confidence=float(retrieval_raw.get("min_calibrated_confidence", 0.42)),
    )
    code_version = str(
        os.environ.get("GRID_RAG_CODE_VERSION") or retrieval_raw.get("code_version", "1.0.0")
    )
    cfg_hash = compute_config_hash(retrieval_raw, catalog_raw)
    return RuntimeConfig(
        code_version=code_version,
        config_dir=cfg_dir,
        data_dir=rt_data_dir,
        db_path=resolved_db,
        recall_policy=recall_policy,
        synthesis_policy=synthesis_policy,
        max_history_turns=int(retrieval_raw.get("max_history_turns", 6)),
        substation_catalog=catalog_raw,
        config_hash=cfg_hash,
    )
