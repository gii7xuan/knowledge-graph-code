<script setup>
import { computed, onMounted, onUnmounted, ref } from 'vue';
import { Library, ScanLine, ClipboardCheck, Network } from 'lucide-vue-next';
import BooksView from './views/BooksView.vue';
import BookOntologyView from './views/BookOntologyView.vue';
import ExtractionView from './views/ExtractionView.vue';
import ReviewWorkbenchView from './views/ReviewWorkbenchView.vue';
import GraphOutboxView from './views/GraphOutboxView.vue';
import ReviewMonitor from './components/ReviewMonitor.vue';
import { api } from './api';
import { usePolling } from './composables/usePolling';
import { useToast } from './composables/useToast';
const route = ref(location.pathname + location.search);
const url = computed(() => new URL(route.value, location.origin));
const section = computed(() => url.value.pathname.startsWith('/books/') ? 'ontology' : ({ '/extract': 'extract', '/review': 'review', '/graph': 'graph', '/review-monitor': 'monitor' }[url.value.pathname] || 'books'));
const views = { books: BooksView, ontology: BookOntologyView, extract: ExtractionView, review: ReviewWorkbenchView, graph: GraphOutboxView, monitor: ReviewMonitor };
const tabs = [{ key: 'books', name: '书籍管理', path: '/books', icon: Library }, { key: 'extract', name: '三元组抽取', path: '/extract', icon: ScanLine }, { key: 'review', name: '三元组审核', path: '/review', icon: ClipboardCheck }, { key: 'graph', name: '图谱入库', path: '/graph', icon: Network }];
const health = ref(null), healthError = ref(''), healthOpen = ref(false), pending = ref(0);
const modelConfigs = ref([]), selectedModelId = ref(localStorage.getItem('workbench.selectedModelId') || 'default');
const { toasts } = useToast();
const ready = computed(() => health.value?.ready === true || health.value?.status === 'ok');
const props = computed(() => ({ bookId: decodeURIComponent(url.value.pathname.split('/')[2] || ''), query: Object.fromEntries(url.value.searchParams), selection: Object.fromEntries(url.value.searchParams), modelConfigs: modelConfigs.value, selectedModelId: selectedModelId.value }));
function navigate(path) { history.pushState(null, '', path); route.value = path; window.scrollTo(0, 0); }
function pop() { route.value = location.pathname + location.search; }
function selectModel(id) { selectedModelId.value = id; localStorage.setItem('workbench.selectedModelId', id); }
async function models() { try { modelConfigs.value = (await api('/api/models')).models || []; if (!modelConfigs.value.some(m => m.id === selectedModelId.value)) selectModel(modelConfigs.value[0]?.id || 'default'); } catch { /* Selector reports missing configuration. */ } }
async function refreshSummary() {
  try { pending.value = (await api('/api/triplets/summary')).routes?.manual_review || 0; }
  catch { /* Keep the last successful count; pages report their own API errors. */ }
}
async function checkHealth() { try { health.value = await api('/api/health'); healthError.value = ''; } catch (e) { health.value = null; healthError.value = e.message; } }
usePolling(async () => { await Promise.allSettled([checkHealth(), refreshSummary()]); }, 15000);
onMounted(() => { window.addEventListener('popstate', pop); models(); });
onUnmounted(() => window.removeEventListener('popstate', pop));
</script>
<template>
  <div class="app-shell modern-shell">
    <header class="topbar">
      <div class="brand"><span class="brand-symbol"><Network :size="22" /></span><div>知识图谱工作台<small>Ontology · Extraction · Review</small></div></div>
      <nav class="topnav" aria-label="一级导航"><button v-for="tab in tabs" :key="tab.key" :class="{ active: section === tab.key || tab.key === 'books' && section === 'ontology' }" :aria-current="section === tab.key || tab.key === 'books' && section === 'ontology' ? 'page' : undefined" @click="navigate(tab.path)"><component :is="tab.icon" :size="16" />{{ tab.name }}<span v-if="tab.key === 'review' && pending" class="count-badge">{{ pending }}</span></button></nav>
      <div class="health-wrap"><button class="health-button" :aria-expanded="healthOpen" @click="healthOpen = !healthOpen"><i :class="['status-dot', { good: ready }]" />{{ ready ? '环境就绪' : '配置待检查' }}</button><section v-if="healthOpen" class="health-popover panel"><strong>环境健康状态</strong><p v-if="healthError" class="error-text">{{ healthError }}</p><template v-else><p v-for="key in ['llm', 'sqlite', 'neo4j']" :key="key">{{ { llm: 'LLM 配置', sqlite: 'SQLite', neo4j: 'Neo4j 连接' }[key] }}：{{ health?.[key]?.message || health?.[key]?.status || (health?.[key] === true ? '可用' : '待检查') }}</p></template><button @click="checkHealth">重新检查</button></section></div>
    </header>
    <main class="work-area"><component :is="views[section]" :key="section === 'ontology' ? route : section" v-bind="props" @navigate="navigate" @changed="refreshSummary" @update:selected-model-id="selectModel" @model-created="models" /></main>
    <div class="toast-stack" aria-live="polite"><div v-for="item in toasts" :key="item.id" :class="['toast', item.tone]">{{ item.message }}</div></div>
  </div>
</template>
