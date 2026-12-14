"""Human feedback semantics and optimistic-concurrency submission."""

from __future__ import annotations

import logging
from typing import Any, Dict, Mapping, Optional

from .repository import ReviewRepository, UnprocessableEntityError, ValidationError

logger = logging.getLogger(__name__)

NON_FACTUAL_REJECTIONS = {"DUPLICATE", "OUT_OF_SCOPE", "NOT_RELEVANT_TO_TASK", "SCHEMA_GAP", "SCHEMA_UNRESOLVED", "REJECT_FOR_SCHEMA", "SCHEMA_INCOMPATIBLE"}
FACTUAL_REJECTIONS = {
    "FACT_INCORRECT", "NEGATION_IGNORED", "DIRECTION_MISMATCH", "CONDITION_MISSING",
    "RELATION_MISMATCH", "ENTITY_MISMATCH", "SOURCE_CONTRADICTS",
}


class FeedbackService:
    def __init__(self, repository: ReviewRepository, *, ontology_guard: Any = None,config=None):
        self.repository = repository
        self.ontology_guard = ontology_guard
        self.config=dict(config or {})

    def _labels(self, payload: Mapping[str, Any]) -> Dict[str, Any]:
        action = str(payload.get("action") or "")
        reason = str(payload.get("reason_code") or "")
        from .labels import validate_labels
        submitted = validate_labels(payload.get('labels') if payload.get('labels') is not None else {})
        if action in {'accept','accept_corrected'} and submitted.get('adjudication_status')=='pending':
            raise UnprocessableEntityError('pending adjudication cannot grant admission')
        if action in {"accept", "accept_corrected"}:
            if submitted.get("valid_for_kg") not in (None, 1):
                raise ValidationError("accept cannot carry a negative valid_for_kg label")
            submitted["valid_for_kg"] = 1
            if submitted.get("source_support") not in {None, "supported"}: raise UnprocessableEntityError("accept requires human-confirmed source support")
            submitted.setdefault("source_support", "supported")
            from .admission import allows_open_relations, relation_review_policy
            if (submitted.get('schema_valid')==0 and not allows_open_relations(relation_review_policy(self.config))
                    or submitted.get('task_relevance')==0):
                raise UnprocessableEntityError('accept conflicts with the submitted schema/task annotation')
        elif action == "reject":
            if not reason:
                raise ValidationError("reject requires a reason_code")
            expected = 0 if reason in FACTUAL_REJECTIONS else None
            if submitted.get("valid_for_kg") not in (None, expected):
                raise ValidationError("reject label conflicts with reason_code")
            submitted["valid_for_kg"] = expected
            if expected == 0 and reason == 'SOURCE_CONTRADICTS':
                submitted.setdefault("source_support", "contradicted")
        elif action == "confirm":
            if submitted.get("valid_for_kg") is not None or submitted.get("source_support") not in {None, "supported"}:
                raise ValidationError("fact confirmation requires source support without an admission label")
            submitted.update(valid_for_kg=None, source_support="supported")
        elif action == "defer":
            if submitted.get("valid_for_kg") is not None:
                raise ValidationError("defer must not create a truth label")
            submitted["valid_for_kg"] = None
        elif action == "modify":
            original_label = 0 if reason in FACTUAL_REJECTIONS else None
            if submitted.get("valid_for_kg") not in (None, original_label):
                raise ValidationError("modify label conflicts with the original-version reason")
            submitted["valid_for_kg"] = original_label
            submitted["new_revision_valid_for_kg"] = None
        else:
            raise ValidationError("unsupported feedback action")
        return submitted

    def submit(self, payload: Mapping[str, Any]) -> Dict[str, Any]:
        request = dict(payload)
        from .tiered_routing import finite_probability
        sampling=request.get('sampling_probability',1.)
        if not finite_probability(sampling) or sampling<=0:
            raise ValidationError('sampling_probability must be in (0,1]')
        action = str(request.get("action") or request.get("decision") or "")
        request["action"] = action
        request["labels"] = self._labels(request)
        # Repository resolves idempotency/CAS before the shared gate loads the
        # actual immutable release. A caller-supplied guard cannot grant admission.
        from .admission import relation_review_policy
        event = self.repository.apply_human_feedback(request, admission_policy=relation_review_policy(self.config))
        from .experience import learn_feedback
        try:learning=learn_feedback(self.config,self.repository,event)
        except Exception as exc:
            logger.warning('Experience learning failed for candidate %s, event %s',
                           event['candidate_id'], event['event_id'], exc_info=True)
            learning={'status':'experience_write_failed','error':str(exc),'feedback_committed':True}
        result={"ok": True, "event": event, "candidate": self.repository.get_candidate(request["candidate_id"])}
        if learning['status']!='disabled':result['experience_learning']=learning
        from .reliability_store import update_from_feedback
        result['reliability_update']=update_from_feedback(self.config,self.repository,event)
        return result


def submit_feedback(repository: ReviewRepository, payload: Mapping[str, Any], *, ontology_guard: Any = None,
                    config: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    return FeedbackService(repository, ontology_guard=ontology_guard, config=config).submit(payload)
