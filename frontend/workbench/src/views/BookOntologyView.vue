<script setup>
import { computed, ref } from 'vue';
import { api, post } from '../api';
import ModelSelector from '../components/ModelSelector.vue';
import { usePolling } from '../composables/usePolling';
import { useToast } from '../composables/useToast';
import { duration, ontologyLabels, percent } from '../workbench';
const props = defineProps({ bookId: String, modelConfigs: Array, selectedModelId: String });
const emit = defineEmits(['navigate', 'changed', 'update:selectedModelId', 'model-created']);
const data = ref(null), job = ref({}), error = ref(''), busy = ref(false), showBuild = ref(false), release = ref(''), search = ref('');
const workers = ref(4), tokens = ref(4096), mode = ref('auto'), autoPublish = ref(true);
const { toast } = useToast();
const status = computed(() => job.value.running ? 'building' : data.value?.current_release_id ? 'published' : 'unbuilt');
const stageLabels = { preparing: '准备语料', candidate_extraction: '抽取候选', failed: '失败', completed: '已结束' };
const failedChunks = computed(() => job.value.progress?.failed_chunks ?? 0);
const processedChunks = computed(() => job.value.progress?.chunks_done ?? 0);
const schema = computed(() => data.value?.schema || {});
const filtered = key => (schema.value[key] || []).filter(row => JSON.stringify(row).toLowerCase().includes(search.value.toLowerCase()));
async function load() { data.value = await api(`/api/books/${encodeURIComponent(props.bookId)}/ontology${release.value ? '?release_id=' + encodeURIComponent(release.value) : ''}`); job.value = data.value.build_job || {}; if (!release.value) release.value = data.value.current_release_id || ''; }
const poll = usePolling(async () => {
  try {
    if (!data.value) await load();
    if (job.value.running) {
      job.value = await api('/api/ontology/build-status?book_id=' + encodeURIComponent(data.value.book_id || props.bookId));
      if (!job.value.running) {
        release.value = '';
        await load();
        emit('changed');
      }
    }
    error.value = '';
  } catch (e) { error.value = e.message; }
  return job.value.running === true;
}, 2000);
async function start() { busy.value = true; error.value = ''; try { job.value = await post('/api/ontology/build-run', { book_id: props.bookId, markdown_path: data.value?.markdown_path, model_id: props.selectedModelId, max_workers: workers.value, max_output_tokens: tokens.value, review_mode: mode.value, auto_publish_ontology: autoPublish.value }); toast('本体构建已启动'); showBuild.value = false; await poll.refresh(); } catch (e) { error.value = e.message; } finally { busy.value = false; } }
async function changeRelease() { try { await load(); } catch (e) { error.value = e.message; } }
</script>
<template>
  <div class="wb-page"><div class="page-heading"><div><button class="text-button" @click="emit('navigate', '/books')">← 返回书籍列表</button><h1>{{ data?.title || '书籍本体' }} <span :class="['badge', status]">{{ ontologyLabels[status] }}</span></h1><p>本体定义了知识抽取与审核共享的语义边界。</p></div></div>
    <div v-if="error" class="alert error" role="alert">{{ error }} <button @click="poll.refresh">重试</button></div>
    <div v-if="job.error" class="alert error" role="alert">构建失败。{{ job.error }}<template v-if="job.failure?.http_status">（HTTP {{ job.failure.http_status }}）</template></div>
    <template v-if="data">
      <section v-if="status === 'building'" class="panel section-pad"><h2>正在构建本体 · {{ stageLabels[job.stage] || '准备中' }}</h2>
        <progress :value="job.progress?.percent ?? percent(job.progress?.chunks_done, job.progress?.chunks_total)" max="100" />
        <p>已处理 {{ processedChunks }} / {{ job.progress?.chunks_total || '—' }} 分段 · 成功 {{ Math.max(0, processedChunks - failedChunks) }} · 失败 {{ failedChunks }} · 已跑 {{ duration(job.elapsed_sec) }}</p>
      </section>
      <template v-if="status === 'published'"><div class="section-toolbar"><label>发布版本<select v-model="release" @change="changeRelease"><option v-for="r in data.releases || []" :key="r.release_id" :value="r.release_id">{{ r.version || r.release_id }}</option></select></label><div class="row-actions"><button @click="showBuild = !showBuild">重新构建本体</button><button class="primary" @click="emit('navigate', '/extract?book=' + encodeURIComponent(bookId))">去抽取三元组 →</button></div></div>
        <div class="kpi-grid"><article v-for="(label, i) in ['实体类', '关系类', '属性类', '发布校验']" :key="label" class="panel kpi"><span>{{ label }}</span><strong>{{ i < 3 ? (schema[['classes', 'relations', 'attributes'][i]] || []).length : (data.auto_publish_summary?.quarantined ?? '—') }}</strong><small>{{ i === 3 ? '隔离条目数' : '当前发布版本' }}</small></article></div>
        <input v-model="search" class="ontology-search" placeholder="过滤实体类、关系或属性…" aria-label="过滤本体" />
        <section v-for="(label, key) in { classes: '实体类', relations: '关系类', attributes: '属性类' }" :key="key" class="panel"><div class="section-toolbar"><h2>{{ label }}</h2></div><div class="table-scroll"><table class="wb-table"><thead><tr><th>名称</th><th>父类 / 定义域</th><th>值域 / 类型</th><th>说明</th></tr></thead><tbody><tr v-for="(row, i) in filtered(key)" :key="i"><td><strong>{{ row.name }}</strong></td><td>{{ Array.isArray(row.domain) ? row.domain.join('、') : row.parent || row.domain || '—' }}</td><td>{{ Array.isArray(row.range) ? row.range.join('、') : row.range || row.datatype || '—' }} <small>{{ row.property_kind }}</small></td><td>{{ row.description || '—' }}</td></tr></tbody></table><p v-if="!filtered(key).length" class="empty-state">暂无匹配条目</p></div></section>
      </template>
      <section v-if="status === 'unbuilt' || showBuild" class="panel section-pad"><h2>{{ status === 'unbuilt' ? '该书籍尚未构建本体' : '重新构建本体' }}</h2><p class="muted">建议先构建并发布本体再进行三元组抽取，以降低审核阶段的映射不足比例。</p><form class="build-form" @submit.prevent="start"><ModelSelector :model-configs="modelConfigs" :selected-model-id="selectedModelId" :disabled="busy" @update:selected-model-id="emit('update:selectedModelId', $event)" @model-created="emit('model-created', $event)" /><div class="form-grid"><label>并发数<input v-model.number="workers" type="number" min="1" max="64" required /></label><label>单次最大输出 Token<input v-model.number="tokens" type="number" min="256" max="131072" required /></label><label>审核模式<select v-model="mode"><option value="auto">自动审核</option><option value="hybrid">混合审核</option><option value="manual">人工审核</option></select></label></div><label class="check-label"><input v-model="autoPublish" type="checkbox" />校验通过后自动发布本体</label><button class="primary" :disabled="busy || !modelConfigs?.length">{{ busy ? '正在启动…' : '立即启动本体构建' }}</button></form></section>
    </template>
  </div>
</template>
