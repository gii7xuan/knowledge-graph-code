<script setup>
import { ref, watch } from 'vue';
import { api, post } from '../api';
import { usePolling } from '../composables/usePolling';
import { useToast } from '../composables/useToast';
import { tripleFor, relationFor } from '../workbench';
const counts = ref({}), items = ref([]), status = ref(''), error = ref(''), busy = ref(false), preview = ref(null);
const { toast } = useToast();
async function load() { try { const d = await api('/api/graph/outbox?' + new URLSearchParams({ status: status.value, limit: 100 })); counts.value = d.counts || {}; items.value = d.items || []; error.value = ''; } catch (e) { error.value = e.message; } }
usePolling(load, 10000); watch(status, load);
async function sync(dryRun, candidateId = null) { busy.value = true; error.value = ''; try { const d = await post('/api/graph/sync', { dry_run: dryRun, run_id: null, candidate_id: candidateId }); if (dryRun) preview.value = d; else { preview.value = null; toast('图谱同步请求已完成'); await load(); } } catch (e) { error.value = e.message; } finally { busy.value = false; } }
</script>
<template>
  <div class="wb-page"><div class="page-heading"><div><p class="eyebrow">GRAPH DELIVERY</p><h1>图谱入库</h1><p>将审核通过的知识同步至 Neo4j，追踪每条入库事件。</p></div><button @click="load">刷新队列</button></div><div v-if="error" class="alert error" role="alert">{{ error }}</div><div class="kpi-grid three"><article v-for="(label, key) in { pending: '待同步 · Pending', applied: '已同步 · Applied', failed: '同步失败 · Failed' }" :key="key" class="panel kpi"><span>{{ label }}</span><strong>{{ counts[key] ?? '—' }}</strong></article></div>
    <section v-if="preview" class="panel section-pad"><h2>干跑预检结果</h2><p>预计新增节点 {{ preview.nodes ?? preview.node_count ?? preview.counts?.nodes ?? '—' }} · 关系 {{ preview.relationships ?? preview.relationship_count ?? preview.counts?.relationships ?? '—' }}</p><details><summary>查看预检详情</summary><pre class="source-context">{{ JSON.stringify(preview, null, 2) }}</pre></details></section>
    <section class="panel"><div class="section-toolbar"><h2>Outbox 同步队列</h2><div class="row-actions"><select v-model="status" aria-label="同步状态"><option value="">全部状态</option><option value="pending">待同步</option><option value="applied">已同步</option><option value="failed">失败</option></select><button :disabled="busy" @click="sync(true)">干跑预检</button><button class="primary" :disabled="busy" @click="sync(false)">{{ busy ? '处理中…' : '立即同步到 Neo4j' }}</button></div></div><div class="table-scroll"><table class="wb-table"><thead><tr><th>候选三元组</th><th>修订</th><th>来源书籍</th><th>事件状态</th><th>更新时间 / 失败原因</th><th>操作</th></tr></thead><tbody><tr v-for="(item, i) in items" :key="item.event_id || item.id || i"><td><strong>{{ tripleFor(item).head || item.candidate_id }} → {{ relationFor(item) }} → {{ tripleFor(item).tail ?? tripleFor(item).value }}</strong></td><td>rev {{ item.revision ?? '—' }}</td><td>{{ item.book_title || item.markdown_path || '—' }}</td><td><span :class="['badge', item.status]">{{ { pending: '待同步', applied: '已同步', failed: '同步失败' }[item.status] || item.status }}</span></td><td>{{ item.updated_at || '—' }}<small class="error-text">{{ item.error || item.last_error }}</small></td><td><button v-if="item.status === 'failed'" :disabled="busy || !item.candidate_id" @click="sync(false, item.candidate_id)">重试</button><span v-else>—</span></td></tr></tbody></table></div><div v-if="!items.length" class="empty-state"><h3>暂无同步事件</h3><p>通过候选后，入库事件会出现在这里。</p></div></section>
  </div>
</template>
