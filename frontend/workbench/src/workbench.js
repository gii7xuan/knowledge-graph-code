export const buckets = { auto_accept: '自动通过', auto_revise: '自动修订', manual_review: '待人工复核', rejected: '已拒绝' };
export const ontologyLabels = { published: '已发布', building: '构建中', unbuilt: '未构建' };
export const tripleFor = item => item?.triple || item?.candidate?.triple || item || {};
export const relationFor = item => { const t = tripleFor(item); return t.relation_label || t.surface_relation || t.relation || t.relation_id || '—'; };
export const decisionFor = item => item?.latest_decision?.final_decision || item?.decision || item?.workflow_state || '待审核';
export function percent(done, total) { return total > 0 ? Math.min(100, Math.max(0, Number(done || 0) / total * 100)) : 0; }
export function duration(seconds) {
  if (seconds == null || !Number.isFinite(Number(seconds))) return '—';
  const n = Math.max(0, Math.floor(seconds)); return [Math.floor(n / 3600), Math.floor(n / 60) % 60, n % 60].map(v => String(v).padStart(2, '0')).join(':');
}
export function extractionMetrics(job, elapsed = 0) {
  const p = job.progress || {};
  const done = Number(p.chunks_done ?? p.completed_chunks ?? 0), total = Number(p.chunks_total ?? p.total_chunks ?? 0);
  const rate = Number(p.chunks_per_min ?? (elapsed > 0 ? done * 60 / elapsed : 0));
  return { ...p, done, total, percent: total ? percent(done, total) : Number(p.percent || 0), rate, eta: job.eta_sec ?? (rate > 0 ? Math.max(0, total - done) * 60 / rate : null) };
}
export const queryString = values => new URLSearchParams(Object.entries(values).filter(([, v]) => v !== '' && v != null)).toString();
