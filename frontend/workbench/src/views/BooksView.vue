<script setup>
import { computed, ref } from 'vue';
import { UploadCloud, Search, BookOpen, RefreshCw } from 'lucide-vue-next';
import { api, previewBookImport, uploadBookImport } from '../api';
import BookImportPreview from '../components/BookImportPreview.vue';
import BookExperimentTasks from '../components/BookExperimentTasks.vue';
import { usePolling } from '../composables/usePolling';
import { useToast } from '../composables/useToast';
import { ontologyLabels, percent } from '../workbench';
const emit = defineEmits(['navigate', 'changed']);
const books = ref([]), summary = ref({}), error = ref(''), loading = ref(false), uploading = ref(false), dragging = ref(false), search = ref(''), status = ref(''), input = ref(null);
const { toast } = useToast();
const importPlan = ref(null), selectedFiles = ref([]), importError = ref('');
const filtered = computed(() => books.value.filter(b => (!status.value || b.ontology?.status === status.value) && `${b.title} ${b.markdown_path}`.toLowerCase().includes(search.value.toLowerCase())));
async function load() { loading.value = true; try { const d = await api('/api/books'); books.value = d.books || []; summary.value = d.summary || {}; error.value = ''; } catch (e) { error.value = `书籍列表暂不可用。${e.message}`; } finally { loading.value = false; } }
usePolling(load, 10000);
async function upload(files) {
  if (uploading.value || importPlan.value || !files.length) return;
  const batch = Array.from(files);
  const invalid = batch.find(file => !/\.(md|markdown)$/i.test(file.name) || file.size > 20 * 1024 * 1024);
  if (invalid) { toast(`${invalid.name}：请选择不超过 20 MB 的 Markdown 文件`, 'error'); if (input.value) input.value.value = ''; return; }
  if (batch.length > 50 || batch.reduce((total, file) => total + file.size, 0) > 100 * 1024 * 1024) { toast('每次最多 50 个文件，总大小不能超过 100 MB', 'error'); if (input.value) input.value.value = ''; return; }
  uploading.value = true; importError.value = '';
  try { selectedFiles.value = batch; importPlan.value = await previewBookImport(batch); }
  catch (e) { toast(e.message, 'error'); selectedFiles.value = []; }
  finally { uploading.value = false; if (input.value) input.value.value = ''; }
}
function cancelImport() { importPlan.value = null; selectedFiles.value = []; importError.value = ''; }
async function confirmImport(options) {
  uploading.value = true; importError.value = '';
  try { const result = await uploadBookImport(selectedFiles.value, options); cancelImport(); await load(); emit('changed'); toast(`已导入《${result.book.title}》，${result.import.files.length} 个文件合并为一本书`); }
  catch (e) { importError.value = e.message; }
  finally { uploading.value = false; }
}
function open(b, page) { emit('navigate', page === 'ontology' ? `/books/${encodeURIComponent(b.book_id)}/ontology` : `/${page}?book=${encodeURIComponent(b.book_id)}`); }
</script>
<template>
  <div class="wb-page"><div class="page-heading"><div><p class="eyebrow">KNOWLEDGE LIBRARY</p><h1>书籍管理</h1><p>从一本书开始，构建可信赖的知识图谱。</p></div><button :disabled="loading" @click="load"><RefreshCw :size="15" />刷新书库</button></div>
    <div v-if="error" class="alert error" role="alert">{{ error }}</div>
    <div class="kpi-grid"><article v-for="(label, i) in ['书籍总数', '已发布本体', '累计抽取三元组', '待人工复核']" :key="label" class="panel kpi"><span>{{ label }}</span><strong>{{ [summary.total_books ?? '—', summary.published_ontologies == null ? '—' : `${summary.published_ontologies} / ${summary.total_books}`, summary.total_triplets ?? '—', summary.manual_review_pending ?? '—'][i] }}</strong><small>{{ ['管理全部 Markdown 语料', '已绑定书籍的发布版本', '从文本中发现知识关系', '等待你的判断与确认'][i] }}</small></article></div>
    <div class="upload-zone" :class="{ dragging }" @dragover.prevent="dragging = true" @dragleave.prevent="dragging = false" @drop.prevent="dragging = false; upload($event.dataTransfer.files)"><UploadCloud :size="30" /><div><strong>{{ uploading ? '正在识别分卷与书名…' : '上传一本书的 Markdown 文件' }}</strong><p>可多选或拖入多个分卷，自动排序、识别书名并合并为一本书</p><p>单文件最大 20 MB · 每次最多 50 个文件 / 100 MB · 支持 .md / .markdown</p></div><button class="primary" :disabled="uploading || !!importPlan" @click="input.click()">选择一个或多个文件</button><input ref="input" class="sr-only" type="file" multiple accept=".md,.markdown" :disabled="uploading || !!importPlan" @change="upload($event.target.files)" /></div>
    <section class="panel"><div class="section-toolbar"><h2><BookOpen :size="18" />全部书籍 <small>{{ filtered.length }}</small></h2><div class="inline-fields"><label class="search-field"><Search :size="16" /><input v-model="search" aria-label="搜索书籍" placeholder="搜索书名或文件名…" /></label><select v-model="status" aria-label="本体状态"><option value="">全部状态</option><option v-for="(label, key) in ontologyLabels" :key="key" :value="key">{{ label }}</option></select></div></div>
      <div class="table-scroll"><table class="wb-table"><thead><tr><th>书籍名称</th><th>文本体量</th><th>本体状态</th><th>三元组抽取</th><th>审核摘要</th><th>快捷操作</th></tr></thead><tbody><tr v-for="b in filtered" :key="b.book_id"><td><strong>{{ b.title }}</strong><small>{{ b.markdown_path }}</small></td><td>
        {{ (b.char_count || 0).toLocaleString() }} 字符
        <small v-if="b.chunk_count_source === 'actual'">
          原始 {{ b.raw_chunk_count }} 段<span v-if="b.extraction?.effective_chunk_count != null"> · 有效 {{ b.extraction.effective_chunk_count }} 段</span>
          <span v-if="b.extraction?.executed_scope_count != null"> · 执行单元 {{ b.extraction.executed_scope_count }}</span>
        </small>
        <small v-else>约 {{ b.estimated_chunks || 0 }} 段（按 {{ b.estimated_chunk_size }} 字符估算）</small>
      </td><td><span :class="['badge', b.ontology?.status]">{{ ontologyLabels[b.ontology?.status] || '未构建' }} {{ b.ontology?.status === 'published' ? b.ontology.version : '' }}</span><small v-if="b.ontology?.status === 'published'">{{ b.ontology.class_count }} 类 · {{ b.ontology.relation_count }} 关系</small><small v-if="b.ontology?.status === 'building'">{{ b.ontology.build_progress || 0 }}%</small></td><td><div class="mini-progress"><i :style="{ width: percent(b.extraction?.chunks_done, b.extraction?.chunks_total) + '%' }" /></div><small><template v-if="b.extraction?.running">抽取中 · </template><template v-if="b.extraction?.chunks_total">{{ b.extraction.chunks_done }} / {{ b.extraction.chunks_total }} 段 · {{ percent(b.extraction.chunks_done, b.extraction.chunks_total).toFixed(1) }}% · </template>{{ b.extraction?.triplet_count || 0 }} 条</small></td><td><span class="warning-text">{{ b.review?.manual_review || 0 }} 待复核</span><small>{{ b.review?.auto_accept || 0 }} 已通过</small></td><td><div class="row-actions"><button @click="open(b, 'ontology')">{{ !b.ontology || b.ontology.status === 'unbuilt' ? '构建本体' : '查看本体' }}</button><button class="text-button" @click="open(b, 'extract')">抽取</button><button class="text-button" @click="open(b, 'review')">审核</button></div></td></tr></tbody></table></div><div v-if="!filtered.length" class="empty-state"><BookOpen :size="30" /><h3>{{ loading ? '正在加载书籍…' : search || status ? '没有匹配的书籍' : '书库等待第一本书' }}</h3><p>上传 Markdown 文件，开始本体构建与知识抽取。</p></div>
    </section>
    <BookExperimentTasks @navigate="emit('navigate', $event)" />
    <BookImportPreview v-if="importPlan" :plan="importPlan" :busy="uploading" :error="importError" @cancel="cancelImport" @confirm="confirmImport" />
  </div>
</template>
