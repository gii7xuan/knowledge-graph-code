<script setup>
import { computed, onMounted, onUnmounted, reactive, ref, watch } from 'vue';
import { Play, Square, Activity } from 'lucide-vue-next';
import { api, post } from '../api';
import ModelSelector from '../components/ModelSelector.vue';
import { usePolling } from '../composables/usePolling';
import { duration, extractionMetrics } from '../workbench';
const props = defineProps({ query: Object, modelConfigs: Array, selectedModelId: String });
const emit = defineEmits(['navigate', 'update:selectedModelId', 'model-created']);
const books = ref([]), book = ref(props.query?.book || ''), job = ref({}), elapsed = ref(0);
const booksLoaded = ref(false);
const error = ref(''), statusError = ref(''), busy = ref(false);
const form = reactive({ chunk_size: 1600, max_workers: 4, max_output_tokens: 8192, split_depth: 1, stream: true, resume_from_checkpoint: true, partial_keep: true, enable_thinking: false });
const selected = computed(() => books.value.find(b => b.book_id === book.value));
const metrics = computed(() => extractionMetrics(job.value, elapsed.value));
const statusLabels = { idle: '空闲', starting: '正在准备抽取', running: '运行中', stopped: '已停止', completed: '已完成', incomplete: '部分完成', failed: '失败' };
const state = computed(() => statusLabels[job.value.status] || '空闲');
const canStart = computed(() => selected.value?.ontology?.status === 'published'
  && !job.value.workbench_busy
  && props.modelConfigs?.some(model => model.id === props.selectedModelId && model.ready));
let clock, origin = Date.now(), jobGeneration = 0;

function updateJob(next) {
  const same = next.run_id && next.run_id === job.value.run_id;
  const serverElapsed = next.elapsed_sec ?? 0;
  if (!same) { elapsed.value = serverElapsed; origin = Date.now() - serverElapsed * 1000; }
  else { elapsed.value = Math.max(elapsed.value, serverElapsed); origin = Math.min(origin, Date.now() - serverElapsed * 1000); }
  job.value = next;
}

const poll = usePolling(async () => {
  const generation = jobGeneration;
  try {
    const query = book.value ? `?${new URLSearchParams({ book_id: book.value })}` : '';
    const next = await api(`/api/triplet/status${query}`);
    if (generation !== jobGeneration) return false;
    statusError.value = '';
    updateJob(next);
  } catch (e) {
    if (generation !== jobGeneration) return false;
    statusError.value = '读取抽取状态失败。' + e.message;
  }
}, 2000);
onMounted(async () => {
  clock = setInterval(() => { if (job.value.running && !document.hidden) elapsed.value = Math.max(elapsed.value, Math.floor((Date.now() - origin) / 1000)); }, 1000);
  try {
    books.value = (await api('/api/books')).books || [];
    booksLoaded.value = true;
    if (!book.value) book.value = books.value.find(item => item.extraction?.running)?.book_id || books.value[0]?.book_id || '';
  } catch (e) { error.value = '书籍选择不可用：' + e.message; }
});
onUnmounted(() => clearInterval(clock));
watch(() => props.query?.book, value => { if (value) book.value = value; });
watch(book, () => {
  jobGeneration++;
  statusError.value = '';
  updateJob({});
  poll.refresh();
});
async function command(action, payload) {
  if (busy.value) return;
  busy.value = true;
  error.value = '';
  jobGeneration++;
  try {
    const next = await post(`/api/triplet/${action}`, payload);
    jobGeneration++;
    updateJob(next);
  }
  catch (e) { error.value = e.message; }
  finally {
    busy.value = false;
    await poll.refresh();
  }
}

function start() {
  if (job.value.running || !canStart.value) return;
  return command('start', { ...form, book_id: book.value, markdown_path: selected.value.markdown_path,
    ontology_release: selected.value.ontology.release_id, output_stem: book.value, model_id: props.selectedModelId });
}

function stop() { return command('stop', {}); }
</script>
<template>
  <div class="wb-page"><div class="page-heading"><div><p class="eyebrow">STRUCTURED EXTRACTION</p><h1>三元组抽取</h1><p>以发布本体为约束，将原文转化为可审核的知识候选。</p></div></div><div v-if="error || statusError" class="alert error" role="alert">{{ error || statusError }} <button @click="poll.refresh">刷新状态</button></div>
    <div class="extraction-layout"><section class="panel section-pad"><h2>抽取配置</h2><form class="control-stack" @submit.prevent="start"><label>目标书籍<select v-model="book" :disabled="job.running && job.can_stop"><option value="" disabled>请选择书籍</option><option v-for="b in books" :key="b.book_id" :value="b.book_id">{{ b.title }}</option></select></label>
      <div v-if="selected?.ontology?.status === 'published'" class="alert success">已绑定发布本体 {{ selected.ontology.release_id }}<small>{{ selected.ontology.class_count }} 实体类 / {{ selected.ontology.relation_count }} 关系类</small></div><div v-else-if="booksLoaded" class="alert warning">当前书籍尚未发布本体，抽取结果在审核时容易出现映射不足。<button v-if="book" class="text-button" type="button" @click="emit('navigate', `/books/${encodeURIComponent(book)}/ontology`)">去构建本体 →</button></div>
      <ModelSelector :model-configs="modelConfigs" :selected-model-id="selectedModelId" :disabled="job.running" @update:selected-model-id="emit('update:selectedModelId', $event)" @model-created="emit('model-created', $event)" />
      <div class="form-grid"><label>分段大小（字符）<input v-model.number="form.chunk_size" type="number" min="100" max="50000" :disabled="job.running" required /></label><label>并发线程<input v-model.number="form.max_workers" type="number" min="1" max="64" :disabled="job.running" required /></label><label>单次输出上限<input v-model.number="form.max_output_tokens" type="number" min="256" max="131072" :disabled="job.running" required /></label><label>截断递归拆分深度<select v-model.number="form.split_depth" :disabled="job.running"><option v-for="n in [0,1,2]" :key="n" :value="n">{{ n }}</option></select></label></div>
      <fieldset :disabled="job.running"><legend>高级选项</legend><label v-for="(label, key) in { stream: '流式输出', resume_from_checkpoint: '断点续传', partial_keep: '截断保留局部有效三元组', enable_thinking: '启用思考模式' }" :key="key" class="check-label"><input v-model="form[key]" type="checkbox" />{{ label }}</label></fieldset><button v-if="!job.running" class="primary" type="submit" :disabled="busy || !canStart"><Play :size="16" />{{ busy ? '正在启动…' : '开始抽取' }}</button><button v-else-if="job.can_stop" type="button" class="danger" :disabled="busy" @click="stop"><Square :size="14" />停止（支持断点续传）</button>
    </form></section>
    <section class="panel section-pad extraction-monitor"><div class="section-toolbar"><h2><Activity :size="18" />实时进度</h2><span :class="['badge', { published: state === '已完成', building: job.running }]">{{ state }}</span></div><p>{{ books.find(b => b.book_id === job.book_id || b.markdown_path === job.markdown_path)?.title || job.book_id || job.markdown_path || '等待启动抽取任务' }}</p><small class="run-id">{{ job.run_id || '尚无运行记录' }}<template v-if="job.model?.model"> · {{ job.model.model }}</template></small>
      <p v-if="job.failure?.message" class="alert error" role="alert">{{ job.failure.message }}<template v-if="job.failure.http_status">（HTTP {{ job.failure.http_status }}）</template></p>
      <p v-else-if="job.status === 'starting'" class="muted">正在加载本体并切分原文。</p>
      <p v-if="job.source === 'book_experiment'" class="muted">书籍实验<template v-if="job.updated_at"> · 最近同步 {{ new Date(job.updated_at).toLocaleTimeString() }}</template></p>
      <div class="large-progress">{{ metrics.percent.toFixed(1) }}<span>%</span></div><progress :value="metrics.percent" max="100" />
      <p class="muted">
        已处理 {{ metrics.done }} / {{ metrics.total }} {{ metrics.effective_chunk_count != null ? '有效分段' : '分段' }}
        <span v-if="metrics.raw_chunk_count != null"> · 原始 {{ metrics.raw_chunk_count }} 段</span>
        <span v-if="metrics.executed_scope_count != null"> · 执行单元 {{ metrics.executed_scope_count }}</span>
      </p>
      <div class="metric-grid"><article><span>已跑时间</span><strong>{{ duration(elapsed) }}</strong></article><article><span>预计剩余时间 · ETA</span><strong>{{ duration(metrics.eta) }}</strong></article><article><span>抽取吞吐</span><strong>{{ metrics.rate.toFixed(1) }} <small>段/分钟</small></strong><small>均值 {{ metrics.avg_triplets_per_chunk ?? '—' }} 条/段</small></article><article><span>异常与截断</span><strong>{{ metrics.truncated_count ?? '—' }} <small>次截断</small></strong><small>失败 {{ metrics.failed_count ?? '—' }} · 重试 {{ metrics.retried_count ?? '—' }}</small></article></div>
      <div v-if="metrics.done > 0 && metrics.truncated_count / metrics.done > .2" class="alert warning">截断率超过 20%，建议调小分段大小或关闭思考模式。</div><div class="result-summary"><div><strong>{{ job.counts?.candidates ?? job.counts?.accepted ?? '—' }}</strong><span>{{ job.source === 'book_experiment' ? '已抽取候选三元组' : '已入库候选三元组' }}</span></div><div><strong>{{ job.counts?.rejected ?? '—' }}</strong><span>格式过滤</span></div></div><button v-if="job.review_monitor_source_id" class="primary" @click="emit('navigate', '/review-monitor?' + new URLSearchParams({ source_id: job.review_monitor_source_id }))">查看书籍实验审核 →</button><button v-else-if="job.run_id && job.review_available !== false && ['completed', 'incomplete'].includes(job.status)" class="primary" @click="emit('navigate', '/review?' + new URLSearchParams({ book: job.book_id || book, run_id: job.run_id }))">前往三元组审核 →</button>
    </section></div>
  </div>
</template>
