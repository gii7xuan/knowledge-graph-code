<script setup>
import { computed, onMounted, onUnmounted, ref, watch } from 'vue';
import { api, post } from '../api';
import { usePolling } from '../composables/usePolling';
import { useToast } from '../composables/useToast';
import { acceptanceErrorMessage } from '../manualAcceptance';
import { withReviewAudit, startAuditBatch, submitReviewDecision } from '../reviewActions';
import { auditProgressLabel, percent, queryString } from '../workbench';
import ReviewCandidateQueue from '../components/ReviewCandidateQueue.vue';
import ReviewProgressBar from '../components/ReviewProgressBar.vue';
import ReviewCandidateDetail from '../components/ReviewCandidateDetail.vue';
import EditTripleModal from '../components/EditTripleModal.vue';
import BookExperimentTasks from '../components/BookExperimentTasks.vue';
const props = defineProps({ query: Object });
const emit = defineEmits(['navigate', 'changed']);
const books = ref([]), runs = ref([]), book = ref(props.query?.book || ''), runId = ref(props.query?.run_id || ''), filter = ref('');
const items = ref([]), selectedId = ref(''), detail = ref(null), audit = ref(null), history = ref(null), counts = ref({}), total = ref(0), page = ref(1), loading = ref(false), busy = ref(false), error = ref(''), detailError = ref(''), progressError = ref(''), editing = ref(false), job = ref(null), elapsed = ref(0);
const { toast } = useToast(); let sequence = 0, detailSequence = 0, clock;
const actionError = ref(''), pausedModels = ref([]);
const decisionError = ref(''), decisionMessage = ref('');
const factConfirmationEnabled = ref(false);
const reviewJobs = ref([]), overviewError = ref('');
let jobGeneration = 0;
const runOptions = computed(() => runs.value.filter(r => !book.value || r.book_id === book.value || books.value.find(b => b.book_id === book.value)?.markdown_path === (r.markdown_path || r.metadata?.markdown_path)));
const activeJobId = computed(() => job.value?.job_id || job.value?.id);
const runLabel = id => runs.value.find(run => run.run_id === id)?.name || id;
const overview = usePolling(async () => {
  try {
    const response = await api('/api/triplets/audit-jobs/overview');
    reviewJobs.value = response.items || [];
    overviewError.value = '';
    const latestForRun = reviewJobs.value.find(item => item.run_id === runId.value);
    if (latestForRun && latestForRun.job_id !== activeJobId.value && !busy.value) {
      jobGeneration++;
      job.value = latestForRun;
      elapsed.value = 0;
      poll.refresh();
    }
  } catch (e) {
    overviewError.value = e.message;
  }
}, 4000);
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
    if (selectedId.value) await select(selectedId.value, true); else { detail.value = null; audit.value = null; history.value = null; }
  } catch (e) { if (ticket === sequence) error.value = e.message; }
  finally { if (ticket === sequence) loading.value = false; }
}
async function select(id, quiet = false) {
  if (selectedId.value !== id) { decisionError.value = ''; decisionMessage.value = ''; }
  selectedId.value = id; const ticket = ++detailSequence; if (!quiet || detail.value?.candidate_id !== id) { detail.value = null; audit.value = null; history.value = null; } detailError.value = '';
  const results = await Promise.allSettled([api(`/api/triplets/candidates/${encodeURIComponent(id)}?include_review=1`), api(`/api/triplets/candidates/${encodeURIComponent(id)}/audit`), api(`/api/triplets/candidates/${encodeURIComponent(id)}/revision-history`)]);
  if (ticket !== detailSequence) return;
  if (results[0].status === 'rejected') { detailError.value = results[0].reason.message; return; }
  const d = results[0].value;
  const candidate = { ...items.value.find(i => i.candidate_id === id), ...(d.candidate || d), latest_decision: d.latest_decision };
  audit.value = results[1].status === 'fulfilled' ? results[1].value : null;
  if (results[1].status === 'rejected' && results[1].reason.status !== 404) detailError.value = results[1].reason.message;
  detail.value = withReviewAudit(candidate, audit.value);
  history.value = results[2].status === 'fulfilled' ? results[2].value : null;
}
const poll = usePolling(async () => {
  if (!runId.value && !activeJobId.value) return false;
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
    if (['running', 'queued'].includes(previous?.status) && (!running || progressChanged) && page.value === 1 && !busy.value && !editing.value) {
      await load();
      emit('changed');
    }
    return running;
  } catch (e) {
    if (generation === jobGeneration) progressError.value = `批次状态不可用：${e.message}`;
    return false;
  }
}, 2000);
onMounted(() => { clock = setInterval(() => { if (job.value?.running || job.value?.status === 'running') elapsed.value++; }, 1000); load(); Promise.allSettled([api('/api/books'), api('/api/triplets/runs?page_size=100')]).then(data => { if (data[0].status === 'fulfilled') books.value = data[0].value.books || []; if (data[1].status === 'fulfilled') runs.value = data[1].value.items || []; }); });
onMounted(async () => {
  try { factConfirmationEnabled.value = (await api('/api/triplets/config-status')).manual_fact_confirmation_enabled === true; }
  catch { factConfirmationEnabled.value = false; }
});
onUnmounted(() => { clearInterval(clock); sequence++; detailSequence++; });
watch(() => [props.query?.book, props.query?.run_id], ([b, r]) => { book.value = b || ''; runId.value = r || ''; });
watch([book, runId, filter], () => { detailSequence++; page.value = 1; selectedId.value = ''; detail.value = null; items.value = []; load(); });
watch([book, runId], () => {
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
    const result = ['start', 'rerun'].includes(kind)
      ? await startAuditBatch(batch, { force: kind === 'rerun' })
      : await post(`/api/triplets/audit-jobs/${encodeURIComponent(jobId)}/${kind}`, {});
    if (generation !== jobGeneration) return;
    job.value = result;
    if (['start', 'rerun'].includes(kind)) elapsed.value = 0;
    pausedModels.value = [];
    toast(kind === 'cancel' ? '已请求取消审核' : '审核任务已提交：' + result.job_id);
    await poll.refresh();
    overview.refresh();
  } catch (e) {
    if (generation !== jobGeneration) return;
    if (e.data?.paused_models || kind !== 'check') pausedModels.value = e.data?.paused_models || [];
    actionError.value = e.message;
  } finally { busy.value = false; }
}
async function decide(decision, draft = {}, modifications = null) {
  if (!detail.value || busy.value) return;
  const item = detail.value; busy.value = true; decisionError.value = ''; decisionMessage.value = '';
  try {
    const saved = await submitReviewDecision(item, audit.value, decision, draft, modifications);
    editing.value = false;
    decisionMessage.value = {
      modify: '新版本已保存，请完成复审后通过',
      accept: saved.candidate?.import_status === 'pending' ? '人工通过已保存，已加入入库队列' : '人工通过已保存',
      confirm: ['pending_ontology_alignment', 'awaiting_ontology_review', 'awaiting_ontology_release'].includes(saved.candidate?.workflow_state)
        ? '事实已通过，本体问题已登记' : '事实已通过',
      reject: '人工驳回已保存',
    }[decision] || '人工决策已保存';
    if (decision === 'modify') {
      try { const task = await post('/api/triplets/candidates/' + encodeURIComponent(item.candidate_id) + '/reaudit', {}); if (runId.value === item.run_id) job.value = task; await poll.refresh(); }
      catch (e) { decisionError.value = '新版本已保存，但复审启动失败：' + e.message; }
    }
    toast(decisionMessage.value);
    page.value = 1;
    await load();
    emit('changed');
  } catch (e) {
    decisionError.value = acceptanceErrorMessage(e);
    toast(decisionError.value, 'error');
    if (e.status === 409 && selectedId.value === item.candidate_id) await select(item.candidate_id, true);
  }
  finally { busy.value = false; }
}
async function reaudit() { if (busy.value) return; busy.value = true; decisionError.value = ''; try { const task = await post(`/api/triplets/candidates/${encodeURIComponent(selectedId.value)}/reaudit`, {}); if (runId.value === detail.value?.run_id) job.value = task; toast('已提交重新审核：' + task.job_id); await poll.refresh(); } catch (e) { decisionError.value = e.message; toast(e.message, 'error'); } finally { busy.value = false; } }
</script>
<template>
  <div class="wb-page review-workbench">
    <div class="review-top">
      <div class="page-heading">
        <h1>三元组审核</h1>
        <button :disabled="loading" @click="load()">刷新候选</button>
      </div>
      <BookExperimentTasks :book-id="book" review-only @navigate="emit('navigate', $event)" />
      <section v-if="reviewJobs.length || overviewError" class="panel section-pad review-jobs" aria-label="最近审核批次">
        <h2>审核进度</h2>
        <p v-if="overviewError" class="alert warning" role="status">进度暂时无法刷新：{{ overviewError }}</p>
        <div class="review-jobs-list">
          <article v-for="entry in reviewJobs" :key="entry.job_id" class="review-job">
            <div class="section-toolbar">
              <strong :title="entry.run_id">{{ runLabel(entry.run_id) }}</strong>
              <span :class="['badge', { 'error-text': entry.status === 'failed' }]">{{ auditProgressLabel(entry) }}</span>
            </div>
            <progress :aria-label="runLabel(entry.run_id) + '审核进度'"
              :value="percent(entry.progress.completed, entry.progress.total)" max="100" />
            <div class="progress-caption">
              <span v-if="entry.progress.total">已完成 {{ entry.progress.completed ?? 0 }} / {{ entry.progress.total }} 条</span>
              <span v-else>候选总数待统计</span>
              <span v-if="entry.status === 'running' && entry.progress.phase === 'preparing'">已筛选 {{ entry.progress.scanned ?? 0 }} 条</span>
              <span v-if="entry.progress.failed || entry.progress.interrupted">失败 {{ entry.progress.failed ?? 0 }} · 中断 {{ entry.progress.interrupted ?? 0 }}</span>
              <button class="text-button" :disabled="runId === entry.run_id"
                @click="emit('navigate', '/review?' + queryString({ run_id: entry.run_id }))">查看批次</button>
            </div>
            <p v-if="entry.auto_revision?.pending || entry.auto_revision?.working || entry.auto_revision?.rechecking" class="muted">
              自动修订：待起草 {{ entry.auto_revision.pending }} · 修订中 {{ entry.auto_revision.working }} · 待复审或复审中 {{ entry.auto_revision.rechecking }}
            </p>
          </article>
        </div>
      </section>
      <ReviewProgressBar
        :job="job" :counts="counts" :result-buckets-enabled="factConfirmationEnabled" :run-id="runId"
        :elapsed="elapsed" :busy="busy" :action-error="actionError" :paused-models="pausedModels"
        @start="action('start')" @rerun="action('rerun')" @cancel="action('cancel')" @resume="action('resume')"
        @check="action('check')" @filter="filter = $event"
      />
    </div>
    <div class="review-layout">
      <ReviewCandidateQueue
        :items="items" :selected="selectedId" :books="books" :runs="runOptions" :book="book" :run-id="runId"
        :filter="filter" :result-buckets-enabled="factConfirmationEnabled" :total="total" :loading="loading" :page="page"
        @select="select" @book="book = $event; runId = ''" @run="runId = $event"
        @filter="filter = $event" @more="page++; load(true)"
      />
      <section class="review-main" aria-label="审核详情">
        <p v-if="error" class="alert error" role="alert">{{ error }}</p>
        <p v-if="progressError" class="alert warning">{{ progressError }} <button @click="poll.refresh">重试</button></p>
        <p v-if="detailError" class="alert error" role="alert">{{ detailError }}</p>
        <ReviewCandidateDetail
          v-if="detail" :item="detail" :audit="audit" :history="history" :busy="busy"
          :action-error="decisionError" :saved-message="decisionMessage"
          @decision="decide" @edit="editing = true" @reaudit="reaudit" @navigate="emit('navigate', $event)"
        />
        <section v-else class="panel empty-state">
          <h3>{{ selectedId ? '正在加载候选详情…' : '选择一条候选开始审核' }}</h3>
        </section>
      </section>
    </div>
    <EditTripleModal
      v-if="editing && detail" :item="detail" :busy="busy" :error="decisionError"
      @close="editing = false" @save="decide('modify', {}, $event)"
    />
  </div>
</template>
