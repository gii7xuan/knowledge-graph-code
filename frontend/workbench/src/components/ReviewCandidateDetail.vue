<script setup>
import { computed, nextTick, reactive, ref, watch } from 'vue';
import { api } from '../api';
import ReviewAxes from './ReviewAxes.vue';
import RevisionLoop from './RevisionLoop.vue';
import { tripleFor, relationFor, decisionFor, decisionLabel } from '../workbench';
import { graphPrerequisites, prepareAcceptance } from '../manualAcceptance';
import { withReviewAudit } from '../reviewActions';
const props = defineProps({ item: Object, audit: Object, history: Object, busy: Boolean, actionError: String, savedMessage: String });
const emit = defineEmits(['decision', 'edit', 'reaudit', 'navigate']);
const note = ref(''), quote = ref(''), role = ref(''), scope = ref(''), faithful = ref(false), context = ref(''), contextError = ref(''), contextBusy = ref(false);
const occurrence = ref(null), selectedAnchor = ref(null);
const selections = reactive({});
const showValidation = ref(''), feedback = ref(null), decisionNote = ref(null);
const packet = computed(() => withReviewAudit(props.item, props.audit));
const proposalReady = computed(() => { const a = packet.value.audit_summary; return a?.status === 'completed' && a.selected_round_id && a.selected_proposal_digest && a.selected_evidence_hash && (!a.revision || a.revision === props.item.revision); });
const t = computed(() => tripleFor(props.item));
const currentAudit = computed(() => props.audit?.revision === props.item.revision ? props.audit : null);
const screening = computed(() => {
  const summary = currentAudit.value?.context || packet.value.audit_summary;
  if (!summary?.review_tier) return '';
  if (summary.review_tier === 'prefilter') return '结构检查驳回';
  if (summary.screening_verdict === 'mapping_review') return '双模型确认原文支持，待本体映射复核';
  return summary.screening_verdict === 'valid'
    ? (decisionFor(props.item) === 'auto_accept' ? '批量审核自动通过' : '批量初审通过，待人工确认')
    : '批量初审驳回';
});
const votes = computed(() => currentAudit.value?.committee_votes || packet.value.audit_summary?.votes || []);
const evidence = computed(() => proposalReady.value ? packet.value.audit_summary.evidence_bundle?.items || [] : []);
const sourceAnchors = computed(() => (props.item.evidence_items || []).filter(item =>
  item.anchor_valid === true && item.offset_basis === 'canonical_document'
  && Number.isInteger(item.start) && Number.isInteger(item.end) && item.quote));
const blockers = computed(() => graphPrerequisites(props.item));
const humanDecision = computed(() => decisionFor(props.item));
const canConfirm = computed(() => !['human_confirm', 'human_accept', 'auto_accept'].includes(humanDecision.value)
  && !['pending', 'imported', 'failed'].includes(props.item.import_status));
const axes = computed(() => { const a = packet.value.audit_summary?.review_axes || currentAudit.value?.axes || {}; const passes = { source: 'supported', expression: 'standard', mapping: 'valid', scope: 'include' }; return Object.fromEntries(['source', 'expression', 'mapping', 'scope'].map(key => { const v = a[key] || (key === 'mapping' ? a.ontology : null); return [key, typeof v === 'string' ? { status: v === 'pass' ? passes[key] : v } : v || {}]; })); });
watch([() => props.item.candidate_id, () => props.item.revision, () => packet.value.audit_summary?.selected_proposal_digest], () => { note.value = ''; quote.value = ''; role.value = ''; scope.value = ''; faithful.value = false; occurrence.value = null; selectedAnchor.value = null; context.value = ''; contextError.value = ''; showValidation.value = ''; Object.keys(selections).forEach(k => delete selections[k]); }, { immediate: true });
function draft() {
  const source = selectedAnchor.value && selectedAnchor.value.quote === quote.value
    ? { start: selectedAnchor.value.start, end: selectedAnchor.value.end }
    : { quote: quote.value, occurrence: occurrence.value === '' ? null : occurrence.value };
  return { comment: note.value, evidence_mode: evidence.value.length ? 'proposal' : 'source', selections,
    spans: [{ ...source, role: role.value, note: note.value }],
    annotation: { knowledge_scope: scope.value, expression_status: faithful.value ? 'faithful' : 'unresolved' }, annotation_note: note.value };
}
function selectSource(anchor) { selectedAnchor.value = anchor; quote.value = anchor.quote; occurrence.value = null; }
const validation = computed(() => ['accept', 'confirm'].includes(showValidation.value)
  ? prepareAcceptance(packet.value, draft(), { factOnly: showValidation.value === 'confirm' })
  : null);
const missingRejectionReason = computed(() => showValidation.value === 'reject' && !note.value.trim());
async function decide(decision) {
  showValidation.value = decision;
  if (missingRejectionReason.value) {
    await nextTick();
    decisionNote.value?.focus();
    return;
  }
  if (validation.value && !validation.value.ok) { await nextTick(); feedback.value?.scrollIntoView({ block: 'nearest' }); return; }
  emit('decision', decision, draft());
}
async function expand(id) { if (!id) return; contextBusy.value = true; contextError.value = ''; const selectedId = props.item.candidate_id; try { const d = await api(`/api/triplets/evidence/${encodeURIComponent(id)}/context`); if (props.item.candidate_id === selectedId) context.value = typeof d.context === 'string' ? d.context : JSON.stringify(d.context, null, 2); } catch (e) { contextError.value = e.message; } finally { contextBusy.value = false; } }
function selectEvidence(id, checked) { if (checked) selections[id] = { selected: true, role: '', note: '', resolutions: '' }; else delete selections[id]; }
const verdicts = { accept: '同意通过', auto_accept: '同意通过', revise: '建议修订', reject: '建议驳回', abstain: '弃权' };
</script>
<template>
  <section class="panel candidate-detail"><div class="section-pad"><div v-if="humanDecision !== 'human_confirm' && audit?.escalation_reasons?.length" class="alert warning"><strong>需要人工复核</strong><p v-for="reason in audit.escalation_reasons" :key="reason">{{ reason }}</p></div><div class="section-toolbar"><h2>候选审核详情</h2><span class="badge">rev {{ item.revision || 1 }} · {{ decisionLabel(item) }}</span></div><div class="triple-display"><strong>{{ t.head }}</strong><span>—— {{ relationFor(item) }} →</span><strong>{{ t.tail ?? t.value }}</strong></div>
    <p v-if="t.normalized_relation && t.normalized_relation !== t.surface_relation" class="muted">原始关系：{{ t.surface_relation }}</p>
    <p v-if="screening" class="muted">{{ screening }}</p>
    <p v-if="humanDecision === 'human_confirm' && item.pending_extension_id" class="muted">已通过事实审核，本体问题正在处理。</p>
    <p v-else-if="humanDecision === 'human_confirm' && item.workflow_state === 'pending_ontology_alignment'" class="muted">已通过事实审核，本体问题已登记。</p>
    <RevisionLoop :loop="history || item.audit_summary?.revision_loop" /><ReviewAxes :axes="axes" />
    <h3>模型委员会投票 <small>{{ votes.length }} 席</small></h3><div class="vote-grid"><article v-for="(vote, i) in votes" :key="vote.model_id || vote.voter_id || i" class="vote-card"><div class="section-toolbar"><strong>{{ vote.display_name || vote.model_id || vote.voter_id }}</strong><span class="badge">{{ verdicts[vote.verdict || vote.admission_recommendation] || vote.verdict || vote.admission_recommendation || '待确认' }}</span></div><small>{{ vote.family || '模型家族未提供' }}</small><p>{{ vote.summary_reason || vote.concise_reason || vote.rationale || vote.explanation?.slice(0, 90) || '暂未提供凝练理由' }}</p><p v-if="vote.suggested_triple" class="suggested-triple">建议：{{ vote.suggested_triple.head }} → {{ vote.suggested_triple.relation }} → {{ vote.suggested_triple.tail }}</p><small>{{ vote.latency_ms != null ? (vote.latency_ms / 1000).toFixed(1) + 's' : '耗时未提供' }} · {{ vote.tokens ?? '—' }} Tokens</small><details><summary>展开审核明细</summary><dl><template v-for="(value, key) in vote.axes || vote.review_axes || {}" :key="key"><dt>{{ key }}</dt><dd>{{ typeof value === 'object' ? value.status : value }}</dd></template></dl></details></article></div><p v-if="!votes.length" class="empty-state">当前候选尚无委员会投票，启动批量审核或重新审核。</p>
    <h3>原文证据</h3><p class="muted">{{ item.book_title || item.markdown_path || item.run_id }} · {{ item.chapter || item.source?.chapter || '原文定位见引文' }}</p><div v-for="(ev, i) in evidence" :key="ev.evidence_id || i" class="evidence-card"><blockquote>{{ ev.quote || ev.text || ev.excerpt }}</blockquote><small>{{ ev.evidence_id }} · {{ ev.location || ev.section || '' }}</small><button class="text-button" :disabled="contextBusy || !ev.evidence_id" @click="expand(ev.evidence_id)">展开上下文</button><label class="check-label"><input type="checkbox" :checked="!!selections[ev.evidence_id]" @change="selectEvidence(ev.evidence_id, $event.target.checked)" />用于人工判断</label><div v-if="selections[ev.evidence_id]" class="control-stack"><select v-model="selections[ev.evidence_id].role" aria-label="证据角色"><option value="">选择证据角色</option><option value="support">支持</option><option value="counter">反驳</option><option value="context">上下文</option><option value="irrelevant">不相关</option></select><input v-model="selections[ev.evidence_id].note" placeholder="这条证据的判断依据" aria-label="证据判断依据" /><input v-model="selections[ev.evidence_id].resolutions" placeholder="反证处置引用的支持证据 ID（如有）" aria-label="反证处置引用" /></div></div><p v-if="contextError" class="error-text" role="alert">{{ contextError }}</p><pre v-if="context" class="source-context">{{ context }}</pre>
    <div v-if="!evidence.length" class="control-stack">
      <div v-for="anchor in sourceAnchors" :key="anchor.evidence_id" class="evidence-card">
        <blockquote>{{ anchor.quote }}</blockquote>
        <button type="button" class="text-button" :disabled="busy" @click="selectSource(anchor)">{{ selectedAnchor === anchor && quote === anchor.quote ? '已选择此段' : '选择此段原文' }}</button>
      </div>
      <label>规范原文引文<textarea v-model="quote" placeholder="选择上方原文，或粘贴完整引文" /></label>
      <label v-if="!selectedAnchor || selectedAnchor.quote !== quote">重复引文的位置（可选）<input v-model.number="occurrence" type="number" min="1" placeholder="例如 2 表示第二次出现" /></label>
      <label>引文角色<select v-model="role"><option value="">请选择</option><option value="support">支持</option><option value="context">上下文</option><option value="counter">反驳</option></select></label></div><label class="decision-note">人工判断依据
      <textarea ref="decisionNote" v-model="note" :aria-invalid="missingRejectionReason || undefined"
        :aria-describedby="missingRejectionReason ? 'rejection-reason-error' : undefined" placeholder="填写判断依据，驳回时必填" />
    </label><p v-if="missingRejectionReason" id="rejection-reason-error" class="error-text" role="alert">请填写驳回理由，再点击「驳回」。</p><div v-if="t.semantic_context && !blockers.length" class="control-stack"><label>知识收录范围<select v-model="scope"><option value="">请确认范围</option><option v-for="(title, key) in { general: '一般知识', conditional: '条件性知识', local_definition: '局部符号约定', example: '示例', derivation: '推导步骤' }" :key="key" :value="key">{{ title }}</option></select></label><label class="check-label"><input v-model="faithful" type="checkbox" />确认候选表述完整忠实</label></div>
    </div><div ref="feedback" class="section-pad" aria-live="polite"><div v-if="actionError || (validation && !validation.ok)" class="alert error" role="alert"><strong>操作未完成</strong><p v-if="actionError">{{ actionError }}</p><ul v-if="validation && !validation.ok"><li v-for="issue in validation.issues" :key="issue.field + issue.message">{{ issue.message }}</li></ul></div><p v-if="savedMessage" class="alert" role="status">{{ savedMessage }}</p></div><footer class="decision-bar"><button v-if="canConfirm" class="primary" :disabled="busy" @click="decide('confirm')">{{ busy ? '正在处理…' : '确认事实并通过' }}</button>
      <button v-if="!blockers.length && !['human_accept', 'auto_accept'].includes(humanDecision)" :disabled="busy" @click="decide('accept')">通过并加入入库队列</button><button :disabled="busy" @click="emit('edit')">编辑并复审</button><button class="danger" :disabled="busy" @click="decide('reject')">驳回</button><button :disabled="busy" @click="emit('reaudit')">重新审核</button><button class="text-button" @click="emit('navigate', '/review-monitor?candidate_id=' + encodeURIComponent(item.candidate_id))">查看 Agent 详细时间线 ↗</button></footer>
  </section>
</template>
