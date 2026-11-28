"""Version-compatible probability calibration; cold start never invents a probability."""

from pathlib import Path
import hashlib
import io
from typing import Any, Dict, Iterable, List, Mapping, Optional

from review_agent.contracts import CalibrationResult, FEATURE_SCHEMA_VERSION, REVIEW_VERSION_FIELDS, AGENT_VERSION_FIELDS


FEATURE_ORDER = [
    "quote_located", "evidence_missing", "unique_span_count", "source_group_count",
    "relation_known", "domain_pass", "range_pass", "type_unknown", "mapping_ambiguous",
    "supporting_vote_count", "contradicting_vote_count", "qualifier_issue", "direction_issue",
    "valid_vote_fraction", "invalid_vote_fraction", "uncertain_fraction", "error_fraction",
    "distinct_family_count", "disagreement", "unresolved_counterevidence", "retrieval_depth",
    "round_count", "historical_weighted_support", "reliability_available",
]


def feature_vector(features: Mapping[str, Any], feature_order: Optional[Iterable[str]] = None) -> List[float]:
    values = []
    for key in feature_order or FEATURE_ORDER:
        value = features.get(key)
        try:
            values.append(float(value) if value is not None else 0.0)
        except (TypeError, ValueError):
            values.append(0.0)
    return values


class TripleCalibrator:
    def __init__(
        self, model: Any = None, version: str = "untrained", *,
        feature_schema_version: str = FEATURE_SCHEMA_VERSION,
        feature_order: Optional[List[str]] = None, metadata: Optional[Dict[str, Any]] = None,
    ):
        self.model = model
        self.version = version
        self.feature_schema_version = feature_schema_version
        self.feature_order = list(feature_order or FEATURE_ORDER)
        self.metadata = dict(metadata or {})
        self.artifact_sha256 = None

    @property
    def ready(self) -> bool:
        return self.model is not None and bool(self.metadata.get("trained_with_both_classes", True))

    def fit(
        self, features: Iterable[Mapping[str, Any]], labels: Iterable[int], *,
        training_data_version: str = "unspecified", metadata: Optional[Mapping[str, Any]] = None,
    ) -> None:
        from sklearn.linear_model import LogisticRegression
        feature_rows = list(features)
        y = [int(value) for value in labels]
        if len(set(y)) < 2:
            raise ValueError("calibrator training requires both classes")
        model = LogisticRegression(max_iter=1000)
        model.fit([feature_vector(item, self.feature_order) for item in feature_rows], y)
        self.model = model
        self.artifact_sha256 = None
        self.version = "logistic_regression_v3"
        self.metadata = {
            **dict(metadata or {}), "training_data_version": training_data_version,
            "trained_with_both_classes": True,
            "missing_value_strategy": "zero_with_explicit_flags",
        }

    def predict_result(
        self, features: Mapping[str, Any], *,
        feature_schema_version: str = FEATURE_SCHEMA_VERSION,
        context: Optional[Mapping[str, Any]] = None,
    ) -> CalibrationResult:
        if not self.ready:
            return CalibrationResult(None, "unavailable", self.version, feature_schema_version, False,
                                     ["CALIBRATOR_NOT_READY"])
        reasons=self.compatibility_reasons(context,feature_schema_version=feature_schema_version)
        if reasons:
            return CalibrationResult(None,'incompatible',self.version,feature_schema_version,False,reasons)
        probability = float(self.model.predict_proba([feature_vector(features, self.feature_order)])[0, 1])
        return CalibrationResult(max(0.0, min(1.0, probability)), "ok", self.version,
                                 feature_schema_version, True, [])

    def compatibility_reasons(self, context=None, *, feature_schema_version=FEATURE_SCHEMA_VERSION):
        if feature_schema_version != self.feature_schema_version:
            return ['FEATURE_SCHEMA_MISMATCH']
        context = dict(context or {})
        hash_fields = ("prompt_hash", "response_contract_hash", "committee_policy_hash", "planner_prompt_hash", "memory_scope_hash", "memory_policy_hash", "routing_version")
        for field in ("domain", *REVIEW_VERSION_FIELDS, *AGENT_VERSION_FIELDS, *hash_fields):
            allowed = self.metadata.get(field)
            actual = context.get(field)
            if (field in (*REVIEW_VERSION_FIELDS, *AGENT_VERSION_FIELDS, *hash_fields) and (actual or allowed) and actual != allowed) or (
                field == "domain" and allowed and actual and allowed != actual
            ):
                return [f'{field.upper()}_MISMATCH']
        return []

    def predict_if_compatible(
        self, features: Mapping[str, Any], context: Optional[Mapping[str, Any]] = None
    ) -> CalibrationResult:
        return self.predict_result(features, context=context)

    def predict_proba(
        self, features: Mapping[str, Any], raw_score: Optional[float] = None
    ) -> Optional[float]:
        """Compatibility method. raw_score is deliberately ignored at cold start."""
        return self.predict_result(features).probability

    def save(self, path: str) -> None:
        import joblib
        target = Path(path)
        temporary = target.with_suffix(target.suffix + '.tmp')
        joblib.dump({
            "version": self.version, "model": self.model,
            "feature_schema_version": self.feature_schema_version,
            "feature_order": self.feature_order, "metadata": self.metadata,
        }, temporary)
        temporary.replace(target)
        self.artifact_sha256 = hashlib.sha256(target.read_bytes()).hexdigest()

    @classmethod
    def load(cls, path: str) -> "TripleCalibrator":
        import joblib
        artifact = Path(path).read_bytes()
        payload = joblib.load(io.BytesIO(artifact))
        calibrator = cls(
            model=payload.get("model"), version=payload.get("version", "loaded"),
            feature_schema_version=payload.get("feature_schema_version", "legacy_incompatible"),
            feature_order=payload.get("feature_order") or FEATURE_ORDER,
            metadata=payload.get("metadata") or {},
        )
        calibrator.artifact_sha256 = hashlib.sha256(artifact).hexdigest()
        return calibrator


def load_calibrator(path: str = "confidence/calibrator.joblib") -> TripleCalibrator:
    file_path = Path(path)
    return TripleCalibrator() if not file_path.exists() else TripleCalibrator.load(str(file_path))
