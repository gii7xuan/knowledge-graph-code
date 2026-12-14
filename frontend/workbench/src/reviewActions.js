import { post } from './api.js';
import { prepareAcceptance, requiresScopeReview } from './manualAcceptance.js';

// Display and submit exactly the same candidate-bound evidence packet.
export function withReviewAudit(item, audit) {
  if (item.audit_summary?.revision != null && item.audit_summary.revision !== item.revision) {
    item = { ...item, audit_summary: null };
  }
  if (!audit || audit.revision !== item.revision || !audit.selection) return item;
  const summary = item.audit_summary;
  if (summary && summary.audit_id !== audit.audit_id) return item;
  const votes = (audit.votes || summary?.votes || []).filter(vote =>
    vote.round_id === audit.selection.selected_round_id && vote.proposal_digest === audit.selection.selected_proposal_digest);
  return { ...item, audit_summary: { ...summary, ...audit.selection,
    audit_id: audit.audit_id, status: audit.status, votes,
    evidence_bundle: audit.evidence_bundle, issue_history: audit.context?.issue_history || [] } };
}

export async function startAuditBatch(runId, { force = false } = {}, request = post) {
  if (!runId) throw new Error('请先选择需要审核的抽取批次。');
  const result = await request('/api/triplets/audit-jobs', { run_id: runId, force });
  const job = result?.job || result;
  if (!job?.job_id || !job.status) throw new Error('审核服务未返回任务编号，任务尚未确认启动，请重试或检查后端服务。');
  return job;
}

export async function submitReviewDecision(item, audit, decision, draft = {}, modifications = null, request = post) {
  item = withReviewAudit(item, audit);
  const payload = { candidate_id: item.candidate_id, run_id: item.run_id,
    revision: item.revision, expected_row_version: item.row_version,
    audit_id: item.audit_summary?.status === 'completed' ? item.audit_summary.audit_id : null,
    idempotency_key: globalThis.crypto?.randomUUID?.() || `review-${Date.now()}-${Math.random().toString(36).slice(2)}`,
    decision, comment: draft.comment || modifications?.note || '',
    reason_code: { accept: 'HUMAN_ACCEPT', confirm: 'HUMAN_FACT_CONFIRMED', reject: 'HUMAN_REJECT' }[decision] || 'REVISION_REQUIRED' };
  if (decision === 'reject') {
    payload.comment = payload.comment.trim();
    if (!payload.comment) throw new Error('请填写驳回理由。');
  }
  if (modifications) {
    const t = item.triple || item;
    payload.modifications = { head: modifications.head, surface_relation: modifications.relation,
      relation_label: modifications.relation,
      relation_id: 'relation_id' in modifications ? modifications.relation_id || null
        : modifications.relation === (t.relation_label || t.surface_relation) ? t.relation_id || null : null,
      tail: modifications.tail };
    for (const field of ['head_type', 'tail_type', 'datatype', 'value', 'unit', 'language', 'qualifiers', 'qualifier_status']) {
      if (field in modifications) payload.modifications[field] = modifications[field];
    }
  }
  if (decision === 'accept' || decision === 'confirm') {
    const factOnly = decision === 'confirm';
    const acceptance = prepareAcceptance(item, draft, { factOnly });
    if (!acceptance.ok) {
      const error = new Error(acceptance.issues.map(i => i.message).join('；'));
      error.issues = acceptance.issues;
      throw error;
    }
    const bundle = await request(`/api/triplets/candidates/${encodeURIComponent(item.candidate_id)}/human-bundles`, {
      revision: item.revision, expected_row_version: item.row_version, ...acceptance.bundleRequest,
      ...(factOnly ? { fact_only: true } : {}) });
    if (!bundle.bundle_id) throw new Error('人工证据未保存成功，尚未提交通过，请重试。');
    payload.human_bundle_id = bundle.bundle_id;
    payload.audit_id = draft.evidence_mode === 'proposal' ? payload.audit_id : null;
    payload.annotation = { valid_for_kg: factOnly ? null : 1, source_support: 'supported',
      ...(!factOnly && requiresScopeReview(item) ? draft.annotation : {}) };
  }
  let result;
  try { result = await request('/api/triplets/decision', payload); }
  catch (error) {
    if (error.status && ![502, 504].includes(error.status)) throw error;
    // The first request can commit before its reply is lost. Keep its exact idempotency key and bundle.
    result = await request('/api/triplets/decision', payload);
  }
  if (result?.ok !== true) throw new Error('审核服务尚未确认决策保存成功，请刷新候选核对结果后再操作。');
  return result;
}
