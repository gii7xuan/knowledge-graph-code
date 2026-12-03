<script setup>
import { computed, onMounted, onUnmounted, ref, watch } from 'vue';
import { api, post } from '../api';
import { usePolling } from '../composables/usePolling';
import { useToast } from '../composables/useToast';
import { prepareAcceptance, acceptanceErrorMessage } from '../manualAcceptance';
import { queryString } from '../workbench';
import ReviewCandidateQueue from '../components/ReviewCandidateQueue.vue';
import ReviewProgressBar from '../components/ReviewProgressBar.vue';
import ReviewCandidateDetail from '../components/ReviewCandidateDetail.vue';
import EditTripleModal from '../components/EditTripleModal.vue';
const props = defineProps({ query: Object });
const emit = defineEmits(['navigate', 'changed']);
const books = ref([]), runs = ref([]), book = ref(props.query?.book || ''), runId = ref(props.query?.run_id || ''), filter = ref('');
const items = ref([]), selectedId = ref(''), detail = ref(null), audit = ref(null), history = ref(null), counts = ref({}), total = ref(0), page = ref(1), loading = ref(false), busy = ref(false), error = ref(''), detailError = ref(''), progressError = ref(''), editing = ref(false), job = ref(null), elapsed = ref(0);
const { toast } = useToast(); let sequence = 0, detailSequence = 0, clock;
const actionError = ref(''), pausedModels = ref([]);
let jobGeneration = 0;
const runOptions = computed(() => runs.value.filter(r => !book.value || r.book_id === book.value || books.value.find(b => b.book_id === book.value)?.markdown_path === (r.markdown_path || r.metadata?.markdown_path)));
const activeJobId = computed(() => job.value?.job_id || job.value?.id);
async function fetchPage() {
  const query = queryString({ run_id: runId.value, book_id: book.value, decision_filter: filter.value || 'all', page: page.value, page_size: 40, compact: 1 });
  const summaryQuery = queryString({ run_id: runId.value, book_id: book.value });
  const [list, summary] = await Promise.all([api('/api/triplets/items?' + query), api('/api/triplets/summary' + (summaryQuery ? '?' + summaryQuery : ''))]);
  return { items: list.items || [], total: list.total || 0, counts: summary.routes || {} };
}
async function load(append = false) {
  const ticket = ++sequence; loading.value = true; error.value = '';
  try {
    const d = await fetchPage(); if (ticket !== sequence) return;
    items.value = append ? [...items.value, ...d.items] : d.items; total.value = d.total; counts.value = d.counts;
    if (!items.value.some(i => i.candidate_id === selectedId.value)) selectedId.value = items.value[0]?.candidate_id || '';
    if (selectedId.value) select(selectedId.value, true); else { detail.value = null; audit.value = null; history.value = null; }
  } catch (e) { if (ticket === sequence) error.value = e.message; }
  finally { if (ticket === sequence) loading.value = false; }
}
async function select(id, quiet = false) {
  selectedId.value = id; const ticket = ++detailSequence; if (!quiet || detail.value?.candidate_id !== id) { detail.value = null; audit.value = null; history.value = null; } detailError.value = '';
  const results = await Promise.allSettled([api(`/api/triplets/candidates/${encodeURIComponent(id)}?include_review=1`), api(`/api/triplets/candidates/${encodeURIComponent(id)}/audit`), api(`/api/triplets/candidates/${encodeURIComponent(id)}/revision-history`)]);
  if (ticket !== detailSequence) return;
  if (results[0].status === 'rejected') { detailError.value = results[0].reason.message; return; }
  const d = results[0].value; detail.value = { ...items.value.find(i => i.candidate_id === id), ...(d.candidate || d), latest_decision: d.latest_decision }; if (results[1].status === 'fulfilled') audit.value = results[1].value; else if (results[1].reason.status !== 404) detailError.value = results[1].reason.message; if (results[2].status === 'fulfilled') history.value = results[2].value;
}
const poll = usePolling(async () => {
  const generation = jobGeneration;
  const activeQuery = runId.value ? '?run_id=' + encodeURIComponent(runId.value) : '';
  const path = activeJobId.value ? `/api/triplets/audit-jobs/${encodeURIComponent(activeJobId.value)}` : '/api/triplets/audit-jobs/active' + activeQuery;
  try {
    const response = await api(path);
    if (generation !== jobGeneration) return false;
    const previous = job.value;
    job.value = response.job ?? (response.job_id ? response : null);
    elapsed.value = Math.max(elapsed.value, job.value?.elapsed_sec || 0);
    progressError.value = '';
    const running = ['queued', 'running'].includes(job.value?.status);
    const progressChanged = previous?.progress?.completed !== job.value?.progress?.completed
      || previous?.progress?.revised !== job.value?.progress?.revised;
    if (previous?.status === 'running' && (!running || progressChanged) && page.value === 1) {
      load();
      emit('changed');
    }
    return running;
  } catch (e) {
    if (generation === jobGeneration) progressError.value = `批次状态不可用：${e.message}`;
    return false;
  }
}, 2000);
onMounted(() => { clock = setInterval(() => { if (job.value?.running || job.value?.status === 'running') elapsed.value++; }, 1000); load(); Promise.allSettled([api('/api/books'), api('/api/triplets/runs?page_size=100')]).then(data => { if (data[0].status === 'fulfilled') books.value = data[0].value.books || []; if (data[1].status === 'fulfilled') runs.value = data[1].value.items || []; }); });
onUnmounted(() => { clearInterval(clock); sequence++; detailSequence++; });
watch(() => [props.query?.book, props.query?.run_id], ([b, r]) => { book.value = b || ''; runId.value = r || ''; });
watch([book, runId, filter], () => { detailSequence++; page.value = 1; selectedId.value = ''; detail.value = null; items.value = []; load(); });
watch(runId, () => {
  jobGeneration++;
  job.value = null;
  elapsed.value = 0;
  actionError.value = '';
  pausedModels.value = [];
  poll.refresh();
});

async function action(kind) {
  busy.value = true;
  actionError.value = '';
  const generation = ++jobGeneration;
  const batch = runId.value;
  const jobId = activeJobId.value;
  try {
    if (kind === 'check') {
      await post('/api/triplets/audit-models/check', {});
      if (generation !== jobGeneration) return;
      pausedModels.value = [];
      toast('已完成审核模型可用性检查');
      await poll.refresh();
      return;
    }
    const result = kind === 'start'
      ? await post('/api/triplets/audit-jobs', { run_id: batch })
      : await post(`/api/triplets/audit-jobs/${encodeURIComponent(jobId)}/${kind}`, {});
    if (generation !== jobGeneration) return;
    job.value = result;
    if (kind === 'start') elapsed.value = 0;
    pausedModels.value = [];
    if (kind !== 'cancel') toast('审核任务已进入队列');
    await poll.refresh();
  } catch (e) {
    if (generation !== jobGeneration) return;
    if (e.data?.paused_models || kind !== 'check') pausedModels.value = e.data?.paused_models || [];
    actionError.value = e.message;
  } finally { busy.value = false; }
}
async function decide(decision, draft = {}, modifications = null) {
  if (!detail.value || busy.value) return;
  const item = detail.value; busy.value = true; error.value = '';
  try { const payload = { candidate_id: item.candidate_id, run_id: item.run_id || runId.value, revision: item.revision, expected_row_version: item.row_version, audit_id: item.audit_summary?.audit_id || audit.value?.audit_id, idempotency_key: crypto.randomUUID(), decision, comment: draft.comment || modifications?.note || '', modifications: modifications ? { head: modifications.head, surface_relation: modifications.relation, relation_label: modifications.relation, relation_id: modifications.relation === (item.triple?.relation_label || item.triple?.surface_relation) ? item.triple?.relation_id || null : null, tail: modifications.tail } : null, reason_code: decision === 'accept' ? 'HUMAN_ACCEPT' : decision === 'reject' ? 'HUMAN_REJECT' : 'REVISION_REQUIRED' };
    if (decision === 'accept') { const acceptance = prepareAcceptance(item, draft); if (!acceptance.ok) throw new Error(acceptance.issues.map(i => i.message).join('；')); const bundle = await post(`/api/triplets/candidates/${encodeURIComponent(item.candidate_id)}/human-bundles`, { revision: item.revision, expected_row_version: item.row_version, ...acceptance.bundleRequest }); payload.human_bundle_id = bundle.bundle_id; payload.audit_id = draft.evidence_mode === 'proposal' ? payload.audit_id : null; payload.annotation = { valid_for_kg: 1, source_support: 'supported', ...(item.triple?.semantic_context && Object.keys(item.triple.semantic_context).length ? draft.annotation : {}) }; }
    await post('/api/triplets/decision', payload); editing.value = false; if (decision === 'modify') { try { await post('/api/triplets/candidates/' + encodeURIComponent(item.candidate_id) + '/reaudit', {}); } catch (e) { toast('新版本已保存，但复审启动失败：' + e.message, 'error'); } } toast(decision === 'modify' ? '新版本已保存，请完成复审后通过' : '人工决策已保存'); await load(); emit('changed');
  } catch (e) { error.value = acceptanceErrorMessage(e); } finally { busy.value = false; }
}
async function reaudit() { busy.value = true; try { await post(`/api/triplets/candidates/${encodeURIComponent(selectedId.value)}/reaudit`, {}); toast('已提交重新审核'); await poll.refresh(); } catch (e) { error.value = e.message; } finally { busy.value = false; } }
</script>
<template>
  <div class="wb-page review-workbench"><div class="page-heading"><div><p class="eyebrow">HUMAN + MODEL COMMITTEE</p><h1>三元组审核</h1><p>以原文为依据，让每一次入库都有据可查。</p></div><button :disabled="loading" @click="load()">刷新候选</button></div><div v-if="error" class="alert error" role="alert">{{ error }}</div>
    <div class="review-layout"><ReviewCandidateQueue :items="items" :selected="selectedId" :books="books" :runs="runOptions" :book="book" :run-id="runId" :filter="filter" :total="total" :loading="loading" :page="page" @select="select" @book="book = $event; runId = ''" @run="runId = $event" @filter="filter = $event" @more="page++; load(true)" /><div class="review-main"><ReviewProgressBar :job="job" :counts="job?.counts || counts" :run-id="runId" :elapsed="elapsed" :busy="busy" @start="action('start')" @cancel="action('cancel')" @resume="action('resume')" @check="action('check')" :action-error="actionError" :paused-models="pausedModels" @filter="filter = $event" /><p v-if="progressError" class="alert warning">{{ progressError }} <button @click="poll.refresh">重试</button></p><p v-if="detailError" class="alert error" role="alert">{{ detailError }}</p><ReviewCandidateDetail v-if="detail" :item="detail" :audit="audit" :history="history" :busy="busy" @decision="decide" @edit="editing = true" @reaudit="reaudit" @navigate="emit('navigate', $event)" /><section v-else class="panel empty-state"><h3>{{ selectedId ? '正在加载候选详情…' : '选择一条候选开始审核' }}</h3><p>审核进度始终保留在上方，候选详情将在此处显示。</p></section></div></div><EditTripleModal v-if="editing && detail" :item="detail" :busy="busy" @close="editing = false" @save="decide('modify', {}, $event)" />
  </div>
</template>
