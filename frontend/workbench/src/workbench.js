export const buckets = { auto_accept: '自动通过', auto_revise: '自动修订', manual_review: '待人工复核',
  human_confirm: '人工已通过（事实）', human_accept: '人工已通过', rejected: '已拒绝' };
export const ontologyLabels = { published: '已发布', building: '构建中', unbuilt: '未构建' };
export const tripleFor = item => item?.triple || item?.candidate?.triple || item || {};
export const relationFor = item => { const t = tripleFor(item); return t.normalized_relation || t.relation_label || t.surface_relation || t.relation || t.relation_id || '—'; };
export const decisionFor = item => item?.latest_decision?.final_decision || item?.latest_decision?.decision || item?.decision
  || ({ accepted: 'human_accept', confirmed: 'human_confirm', rejected: 'human_reject' }[item?.human_status]) || item?.workflow_state || '待审核';
export const decisionLabel = item => ({ ...buckets, human_accept: '人工已通过', human_reject: '人工已拒绝',
  human_modify: '人工已修订', human_defer: '已暂缓', auto_reject: '自动拒绝',
  ready_for_review: '待审核', review_completed: '审核完成',
  pending_ontology_alignment: '待本体对齐' }[decisionFor(item)] || decisionFor(item));
export function voteSummary(item) {
  const tally = item.vote_tally;
  if (decisionFor(item) === 'pending_ontology_alignment') return '事实已通过';
  if (tally?.total > 0) return `${tally.accept ?? tally.passed ?? 0}/${tally.total} 通过`;
  if (item.latest_decision?.screening_verdict) return '批量初审';
  if (item.audit_status === 'running') return '投票进行中';
  return item.audit_status ? '未产生投票' : '待投票';
}
export function percent(done, total) { return total > 0 ? Math.min(100, Math.max(0, Number(done || 0) / total * 100)) : 0; }
export function auditProgressLabel(job) {
  const { phase } = job?.progress || {};
  if (job?.status === 'running' && phase === 'preparing') return '正在筛选待审核候选';
  if (job?.status === 'running' && phase === 'batch_screening') return '分段批量初审';
  if (job?.status === 'running' && phase === 'auto_revision') return '正在自动修订候选';
  if (job?.status === 'running' && phase === 'candidate_review' && job.progress.auto_revised_requeued) {
    return '正在复审修订版本';
  }
  return { queued: '排队中', pending: '排队中', running: '审核中', paused: '已暂停',
    completed: '已完成', failed: '任务失败', cancelled: '已取消' }[job?.status] || '空闲';
}
export function duration(seconds) {
  if (seconds == null || !Number.isFinite(Number(seconds))) return '—';
  const n = Math.max(0, Math.floor(seconds)); return [Math.floor(n / 3600), Math.floor(n / 60) % 60, n % 60].map(v => String(v).padStart(2, '0')).join(':');
}
export function extractionMetrics(job, elapsed = 0) {
  const p = job.progress || {};
  const done = Number(p.completed_effective_chunks ?? p.chunks_done ?? p.completed_chunks ?? 0);
  const total = Number(p.effective_chunk_count ?? p.chunks_total ?? p.total_chunks ?? 0);
  const rate = Number(p.chunks_per_min ?? (elapsed > 0 ? done * 60 / elapsed : 0));
  const avg = p.avg_triplets_per_chunk ?? (done > 0 && p.candidate_count != null ? p.candidate_count / done : null);
  return { ...p, done, total, percent: total ? percent(done, total) : Number(p.percent || 0), rate,
    eta: job.eta_sec ?? (job.running !== false && rate > 0 ? Math.max(0, total - done) * 60 / rate : null),
    avg_triplets_per_chunk: avg == null ? null : Number(avg).toFixed(1) };
}
export const queryString = values => new URLSearchParams(Object.entries(values).filter(([, v]) => v !== '' && v != null)).toString();
