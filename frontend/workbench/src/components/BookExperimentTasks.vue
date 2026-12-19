<script setup>
import { computed, ref, watch } from 'vue';
import { api } from '../api';
import { usePolling } from '../composables/usePolling';
import { percent } from '../workbench';

const props = defineProps({ bookId: String, reviewOnly: Boolean });
const emit = defineEmits(['navigate']);
const experiments = ref([]), error = ref('');
const labels = { source: '原文准备', ontology: '本体构建', extraction: '三元组抽取',
  extraction_recovery: '补抽取', extraction_combined: '全量候选合并', review: '原文证据审核',
  auto_revision: '自动修订', source_recheck: '修订后原文复审' };
const reviewKinds = new Set(['review', 'auto_revision', 'source_recheck']);
const resultLabels = { auto_accept: '自动接受', auto_reject: '拒绝', human_reject: '拒绝',
  manual_review: '待人工', auto_revise: '待自动修订' };
const statuses = { waiting: '等待上游', waiting_for_coverage: '等待补齐覆盖', starting: '准备中', running: '运行中',
  completed: '已完成', incomplete: '部分完成', failed: '失败', stopped: '已停止', paused: '已暂停',
  interrupted: '已中断', cancelled: '已取消' };
const phases = { preparing: '筛选候选', batch_screening: '批量初审', candidate_review: '逐条复核' };
const poll = usePolling(async () => {
  const book = props.bookId;
  const query = book ? '?' + new URLSearchParams({ book_id: book }) : '';
  try {
    const response = await api('/api/book-experiments' + query);
    if (book === props.bookId) { experiments.value = response.items || []; error.value = ''; }
  } catch (cause) {
    if (book === props.bookId) error.value = cause.message;
  }
}, 5000);
watch(() => props.bookId, () => { experiments.value = []; error.value = ''; poll.refresh(); });
const visible = computed(() => experiments.value.map(item => ({ ...item,
  tasks: props.reviewOnly ? item.tasks.filter(step => reviewKinds.has(step.kind)) : item.tasks })).filter(item => item.tasks.length));
function details(item, step) {
  if (step.monitor_source_id) return '/review-monitor?' + new URLSearchParams({ source_id: step.monitor_source_id });
  if (!item.book_id) return '';
  if (step.kind === 'ontology' && step.status === 'completed') return `/books/${encodeURIComponent(item.book_id)}/ontology`;
  if (step.kind === 'extraction_combined' || step.kind === 'extraction' && !item.tasks.some(task => task.kind === 'extraction_combined')) {
    return '/extract?' + new URLSearchParams({ book: item.book_id });
  }
  return '';
}
</script>

<template>
  <section v-if="error || visible.length" class="panel section-pad book-experiment-tasks" :aria-label="reviewOnly ? '书籍实验审核' : '书籍实验任务'">
    <h2>{{ reviewOnly ? '书籍实验审核' : '书籍实验任务' }}</h2>
    <p v-if="error" class="alert warning" role="status">任务状态暂时无法刷新。{{ error }}</p>
    <article v-for="item in visible" :key="item.id" class="experiment-task-book">
      <h3>{{ item.title }}</h3>
      <div class="table-scroll"><table class="wb-table experiment-task-table">
        <thead><tr><th>任务</th><th>状态</th><th>进度</th><th>模型</th><th>详情</th></tr></thead>
        <tbody><tr v-for="step in item.tasks" :key="step.run_id + ':' + step.kind">
          <td><strong>{{ labels[step.kind] }}</strong><small v-if="step.kind === 'extraction_recovery'">第 {{ Number(step.run_id.match(/_gap(\d+)$/)?.[1] || 1) }} 轮</small></td>
          <td><span :class="['badge', { published: step.status === 'completed', building: step.status === 'running', 'error-text': step.status === 'failed' }]">{{ statuses[step.status] || step.status }}</span>
            <small v-if="phases[step.phase]">{{ phases[step.phase] }}</small></td>
          <td><template v-if="step.done != null && step.total != null">
              <progress v-if="step.total > 0" :value="percent(step.done, step.total)" max="100" :aria-label="`${item.title} ${labels[step.kind]}`" />
              <small>{{ step.done.toLocaleString() }} / {{ step.total.toLocaleString() }} {{ reviewKinds.has(step.kind) ? '条' : '段' }}</small>
            </template><small v-else-if="step.kind === 'source' && step.total != null">{{ step.total.toLocaleString() }} 段</small>
            <small v-if="step.candidate_count != null">{{ step.candidate_count.toLocaleString() }} 条候选</small>
            <small v-if="step.kind === 'auto_revision'">已应用 {{ step.applied }} · 待人工 {{ step.manual }}</small>
            <small v-for="(count, result) in step.result_counts || {}" :key="result">{{ resultLabels[result] || result }} {{ count }}</small>
            <small v-if="step.failed > 0" class="error-text">{{ step.failed }} 项失败或中断</small></td>
          <td>{{ step.model || '—' }}</td>
          <td><a v-if="details(item, step)" :href="details(item, step)" @click.prevent="emit('navigate', details(item, step))">{{ reviewKinds.has(step.kind) ? '查看审核监控' : '查看详情' }}</a>
            <small v-if="step.updated_at">{{ new Date(step.updated_at).toLocaleString() }}</small></td>
        </tr></tbody>
      </table></div>
    </article>
  </section>
</template>

<style scoped>
.experiment-task-book + .experiment-task-book { margin-top: 1.25rem; }
.experiment-task-book h3 { margin: .75rem 0 .35rem; }
.experiment-task-table progress { display: block; width: 8rem; height: .4rem; margin-bottom: .35rem; }
</style>
