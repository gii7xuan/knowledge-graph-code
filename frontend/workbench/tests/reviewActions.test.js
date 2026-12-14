import test from 'node:test';
import assert from 'node:assert/strict';
import { withReviewAudit, startAuditBatch, submitReviewDecision } from '../src/reviewActions.js';
import { decisionFor, decisionLabel } from '../src/workbench.js';
import { api } from '../src/api.js';

function fixture() {
  const item = { candidate_id: 'candidate', run_id: 'run', revision: 2, row_version: 7,
    triple: { head: 'A', surface_relation: 'connects', tail: 'B', relation_id: 'R' } };
  const audit = { audit_id: 'audit', revision: 2, status: 'completed',
    selection: { selected_round_id: 2, selected_proposal_digest: 'proposal', selected_evidence_hash: 'evidence' },
    context: {}, votes: [{ round_id: 1, proposal_digest: 'old', counter_evidence_ids: ['old_counter'] },
      { round_id: 2, proposal_digest: 'proposal', response_status: 'ok', counter_evidence_ids: [] }],
    evidence_bundle: { items: [{ evidence_id: 'support', quote: 'A connects B.' }] } };
  const draft = { evidence_mode: 'proposal', comment: '原文明确支持',
    selections: { support: { selected: true, role: 'support', note: '原文明确支持' } } };
  return { item, audit, draft };
}

test('batch start creates an acknowledged job and explicitly distinguishes forced reruns', async () => {
  const calls = [];
  const request = async (path, payload) => { calls.push({ path, payload }); return { job_id: 'job', status: 'queued' }; };
  assert.equal((await startAuditBatch('run', {}, request)).job_id, 'job');
  await startAuditBatch('run', { force: true }, request);
  assert.deepEqual(calls.map(c => c.payload), [{ run_id: 'run', force: false }, { run_id: 'run', force: true }]);
  assert.equal(calls[0].path, '/api/triplets/audit-jobs');
  await assert.rejects(startAuditBatch('', {}, request), /先选择/);
  await assert.rejects(startAuditBatch('run', {}, async () => ({})), /未返回任务编号/);
  assert.equal(calls.length, 2);
});

test('accept uses the displayed revision and exact current proposal, then persists the human decision', async () => {
  const { item, audit, draft } = fixture();
  const calls = [];
  const result = await submitReviewDecision(item, audit, 'accept', draft, null, async (path, payload) => {
    calls.push({ path, payload });
    return path.endsWith('human-bundles') ? { bundle_id: 'human_bundle' } : { ok: true, event: { action: 'accept' } };
  });
  assert.equal(result.event.action, 'accept');
  assert.equal(calls[0].path, '/api/triplets/candidates/candidate/human-bundles');
  assert.equal(calls[0].payload.expected_row_version, 7);
  assert.equal(calls[0].payload.selected_round_id, 2);
  assert.equal(calls[0].payload.selected_proposal_digest, 'proposal');
  assert.deepEqual(calls[0].payload.evidence_ids, ['support']);
  assert.equal(calls[1].path, '/api/triplets/decision');
  assert.equal(calls[1].payload.human_bundle_id, 'human_bundle');
  assert.equal(calls[1].payload.audit_id, 'audit');
  assert.equal(calls[1].payload.revision, 2);
  assert.equal(calls[1].payload.annotation.source_support, 'supported');
  assert.equal(withReviewAudit(item, audit).audit_summary.votes.length, 1);
});

test('empty approval and failed evidence persistence never send a decision', async () => {
  const { item, audit, draft } = fixture();
  const calls = [];
  const request = async path => { calls.push(path); return {}; };
  await assert.rejects(submitReviewDecision(item, audit, 'accept', { evidence_mode: 'proposal' }, null, request), /至少勾选/);
  assert.equal(calls.length, 0);
  await assert.rejects(submitReviewDecision(item, audit, 'accept', draft, null, request), /人工证据未保存/);
  assert.deepEqual(calls, ['/api/triplets/candidates/candidate/human-bundles']);
});

test('a different candidate revision or audit is never silently rebound to displayed evidence', () => {
  const { item, audit } = fixture();
  assert.equal(withReviewAudit(item, { ...audit, revision: 1 }), item);
  const other = { ...item, audit_summary: { audit_id: 'other' } };
  assert.equal(withReviewAudit(other, audit), other);
  const stale = { ...item, audit_summary: { revision: 1, audit_id: 'old', votes: [{ counter_evidence_ids: ['old'] }] } };
  assert.equal(withReviewAudit(stale, { ...audit, revision: 1 }).audit_summary, null);
  assert.equal(withReviewAudit(stale, audit).audit_summary.audit_id, 'audit');
});

test('editing a literal sends its datatype and typed value alongside the source expression', async () => {
  const { item } = fixture();
  for (const [datatype, value] of [['integer', '64'], ['integer', 0], ['boolean', false], ['string', '']]) {
    const literal = { ...item, triple: { ...item.triple, tail_kind: 'literal' } };
    await submitReviewDecision(literal, null, 'modify', {}, {
      head: 'A', relation: '容量', tail: '原文数值', datatype, value, unit: 'MB', language: null,
    }, async (path, payload) => {
      assert.equal(path, '/api/triplets/decision');
      assert.deepEqual(
        Object.fromEntries(['tail', 'datatype', 'value', 'unit', 'language'].map(key => [key, payload.modifications[key]])),
        { tail: '原文数值', datatype, value, unit: 'MB', language: null },
      );
      return { ok: true };
    });
  }
});

test('reject requires a reason and submits it with the selected candidate revision', async () => {
  const { item, audit } = fixture();
  const calls = [];
  const request = async (path, payload) => { calls.push({ path, payload }); return { ok: true }; };
  await assert.rejects(submitReviewDecision(item, audit, 'reject', { comment: '  ' }, null, request), /请填写驳回理由/);
  assert.equal(calls.length, 0);
  await submitReviewDecision(item, audit, 'reject', { comment: '  原文明示相反结论。  ' }, null, request);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].path, '/api/triplets/decision');
  assert.equal(calls[0].payload.decision, 'reject');
  assert.equal(calls[0].payload.comment, '原文明示相反结论。');
  assert.equal(calls[0].payload.revision, item.revision);
});

test('fact confirmation sends an exact source span and retries with the same decision key', async () => {
  const { item } = fixture();
  const calls = [];
  let submissions = 0;
  await submitReviewDecision(item, null, 'confirm', { evidence_mode: 'source',
    spans: [{ start: 12, end: 25, quote: 'A connects B.', role: 'support', note: '原文支持' }] }, null,
  async (path, payload) => {
    calls.push({ path, payload });
    if (path.endsWith('human-bundles')) return { bundle_id: 'human_bundle' };
    if (++submissions === 1) throw new TypeError('connection lost');
    return { ok: true, event: { action: 'confirm' } };
  });
  assert.deepEqual(calls[0].payload.spans, [{ start: 12, end: 25, role: 'support', note: '原文支持' }]);
  assert.deepEqual(calls[1].payload, calls[2].payload);
  assert.equal(calls[1].payload.annotation.valid_for_kg, null);
  assert.equal(calls[1].payload.decision, 'confirm');
});

test('saved human decisions display the real backend decision field', () => {
  const item = { latest_decision: { decision: 'human_accept' }, workflow_state: 'review_completed' };
  assert.equal(decisionFor(item), 'human_accept');
  assert.equal(decisionLabel(item), '人工已通过');
  assert.equal(decisionLabel({ latest_decision: { decision: 'human_reject' } }), '人工已拒绝');
  assert.equal(decisionLabel({ latest_decision: { decision: 'human_confirm' } }), '人工已通过（事实）');
});

test('human fact approval can proceed despite a model revision request', async () => {
  const { item, audit, draft } = fixture();
  const flagged = { ...audit, context: { issue_history: [{ requires_revision: true, status: 'open' }] } };
  const calls = [];
  const request = async (path, payload) => {
    calls.push(payload);
    return path.endsWith('human-bundles') ? { bundle_id: 'fact_bundle' } : { ok: true };
  };
  await assert.rejects(submitReviewDecision(item, flagged, 'accept', draft, null, request), /必须修订/);
  await submitReviewDecision(item, flagged, 'confirm', draft, null, request);
  assert.equal(calls[0].fact_only, true);
  assert.equal(calls[1].decision, 'confirm');
});

test('a successful HTML fallback is an API error instead of a pretend successful mutation', async () => {
  const previous = globalThis.fetch;
  try {
    globalThis.fetch = async () => new Response('<html>frontend fallback</html>', { status: 200 });
    await assert.rejects(api('/api/triplets/decision', { method: 'POST', body: '{}' }), /未返回有效 JSON/);
  } finally { globalThis.fetch = previous; }
});
