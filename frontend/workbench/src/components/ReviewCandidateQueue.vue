<script setup>
import { computed } from 'vue';
import { buckets, tripleFor, relationFor, decisionLabel, voteSummary } from '../workbench';
const props = defineProps({ resultBucketsEnabled: Boolean, items: Array, selected: String, filter: String, books: Array, runs: Array, book: String, runId: String, total: Number, loading: Boolean, page: Number });
const availableBuckets = computed(() => ({
  ...(props.resultBucketsEnabled ? buckets : {
    auto_accept_direct: '直接自动通过', auto_accept_revised: '修订后自动通过',
    manual_review: '待人工复核', auto_reject: '自动拒绝'
  }),
  pending_ontology_alignment: '待本体对齐'
}));
const emit = defineEmits(['select', 'filter', 'book', 'run', 'more']);
function keydown(event, items, selected) {
  if (!['ArrowUp', 'ArrowDown'].includes(event.key) || ['INPUT', 'SELECT', 'TEXTAREA', 'BUTTON'].includes(event.target.tagName)) return;
  event.preventDefault(); const index = items.findIndex(item => item.candidate_id === selected); const next = items[Math.max(0, Math.min(items.length - 1, index + (event.key === 'ArrowDown' ? 1 : -1)))]; if (next) emit('select', next.candidate_id);
}
</script>
<template>
  <aside class="panel candidate-queue" tabindex="0" aria-label="候选队列，使用上下方向键切换" @keydown="keydown($event, items, selected)"><div class="queue-heading"><h2>候选队列 <small>{{ total }}</small></h2><label>书籍<select :value="book" @change="$emit('book', $event.target.value)"><option value="">全部书籍</option><option v-for="b in books" :key="b.book_id" :value="b.book_id">{{ b.title }}</option></select></label><label>抽取批次<select :value="runId" @change="$emit('run', $event.target.value)"><option value="">全部批次</option><option v-for="r in runs" :key="r.run_id" :value="r.run_id">{{ r.name || r.run_id }}</option></select></label><div class="bucket-tabs"><button :class="{ active: !filter }" @click="$emit('filter', '')">全部</button><button v-for="(label, key) in availableBuckets" :key="key" :class="{ active: filter === key }" @click="$emit('filter', key)">{{ label }}</button></div></div><div class="queue-items" role="listbox" aria-label="三元组候选"><button v-for="item in items" :key="item.candidate_id" :class="['candidate-item', { active: selected === item.candidate_id }]" role="option" :aria-selected="selected === item.candidate_id" @click="$emit('select', item.candidate_id)"><strong>{{ tripleFor(item).head }} <span>→ {{ relationFor(item) }} →</span> {{ tripleFor(item).tail ?? tripleFor(item).value }}</strong><small>{{ item.book_title || item.markdown_path || item.run_id }} · rev {{ item.revision || 1 }}</small><div><span class="badge">{{ decisionLabel(item) }}</span><small>{{ voteSummary(item) }}</small></div></button><div v-if="!items.length" class="empty-state">{{ loading ? '正在加载候选…' : '当前筛选下暂无候选' }}</div><button v-if="items.length < total" class="load-more" :disabled="loading" @click="$emit('more')">{{ loading ? '加载中…' : '加载更多' }}</button></div><footer class="queue-footer">↑ ↓ 切换候选 · 已显示 {{ items.length }} / {{ total }}</footer></aside>
</template>
