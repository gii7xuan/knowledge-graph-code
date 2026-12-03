<script setup>
import { computed, onMounted, onUnmounted, ref } from 'vue';
import { ArrowUp, ArrowDown, FileText, BookOpen, X } from 'lucide-vue-next';
const props = defineProps({ plan: { type: Object, required: true }, busy: Boolean, error: String });
const emit = defineEmits(['cancel', 'confirm']);
const title = ref(props.plan.title), parts = ref([...props.plan.files]), joinMode = ref('auto'), adjusted = ref(false), announcement = ref('');
const dialog = ref(null), titleInput = ref(null);
const valid = computed(() => title.value.trim().length > 0 && title.value.trim().length <= 160);
let previous;
function move(index, delta) {
  const next = index + delta;
  if (next < 0 || next >= parts.value.length || props.busy) return;
  const [part] = parts.value.splice(index, 1);
  parts.value.splice(next, 0, part);
  adjusted.value = true;
  announcement.value = `${part.filename} 已移动到第 ${next + 1} 位`;
}
function keys(event) {
  if (event.key === 'Escape' && !props.busy) emit('cancel');
  if (event.key !== 'Tab') return;
  const nodes = [...dialog.value.querySelectorAll('input,select,button,summary')].filter(node => !node.disabled);
  const first = nodes[0], last = nodes.at(-1);
  if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
  else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
}
onMounted(() => { previous = document.activeElement; titleInput.value.focus(); });
onUnmounted(() => previous?.focus());
</script>
<template>
  <div class="modal-backdrop"><section ref="dialog" class="panel import-dialog" role="dialog" aria-modal="true" aria-labelledby="import-title" @keydown="keys">
    <header class="section-toolbar"><div><h2 id="import-title"><BookOpen :size="19" />{{ parts.length > 1 ? '合并分卷，导入一本书' : '导入书籍' }}</h2><p class="muted">已自动检测书名和阅读顺序，可在导入前调整。</p></div><button class="icon-button" type="button" aria-label="取消导入" :disabled="busy" @click="emit('cancel')"><X :size="17" /></button></header>
    <form @submit.prevent="valid && emit('confirm', { title: title.trim(), order: parts.map(part => part.id), joinMode })">
      <div class="import-content">
        <div v-if="error" class="alert error" role="alert">{{ error }}</div>
        <label>最终书籍名<input ref="titleInput" v-model="title" maxlength="160" :disabled="busy" required placeholder="输入书籍名称" /></label><p class="muted title-basis">识别依据：{{ plan.title_basis }}<span v-if="plan.detected_title && title !== plan.detected_title"> · 已修改书名</span></p>
        <div v-if="plan.warnings?.length" class="alert warning"><strong>请核对检测结果</strong><ul><li v-for="warning in plan.warnings" :key="warning">{{ warning }}</li></ul></div>
        <div class="section-toolbar"><h3>文件顺序 <small>{{ parts.length }} 个文件 → 1 本书</small></h3><span :class="['badge', { pending: plan.order_confidence === 'high' }]">{{ adjusted ? '已手动调整' : plan.order_basis }}</span></div>
        <ol class="import-parts" aria-label="合并文件顺序"><li v-for="(part, index) in parts" :key="part.id"><span class="part-number">{{ index + 1 }}</span><FileText :size="18" class="file-icon" /><div class="part-info"><strong>{{ part.filename }}</strong><small>{{ (part.size / 1024).toFixed(1) }} KB · {{ part.char_count.toLocaleString() }} 字符<span v-if="part.content_page_start != null || part.filename_page_start != null"> · 页码 {{ part.content_page_start ?? part.filename_page_start }}{{ (part.content_page_end ?? part.filename_page_end) !== (part.content_page_start ?? part.filename_page_start) ? '–' + (part.content_page_end ?? part.filename_page_end) : '' }}</span><span v-if="part.chapter_start != null"> · 第 {{ part.chapter_start }} 章起</span></small></div><div class="part-actions"><button type="button" :aria-label="'上移 ' + part.filename" :disabled="busy || index === 0" @click="move(index, -1)"><ArrowUp :size="15" /></button><button type="button" :aria-label="'下移 ' + part.filename" :disabled="busy || index === parts.length - 1" @click="move(index, 1)"><ArrowDown :size="15" /></button></div></li></ol>
        <p class="sr-only" aria-live="polite">{{ announcement }}</p>
        <label v-if="parts.length > 1">分卷衔接方式<select v-model="joinMode" :disabled="busy"><option value="auto">自动衔接（保留原文换行，连续正文直接拼接）</option><option value="paragraph">分卷之间保留空行</option><option value="direct">原样直接拼接</option></select></label>
        <p class="muted">合并后约 {{ plan.char_count.toLocaleString() }} 字符，{{ (plan.merged_bytes / 1024 / 1024).toFixed(2) }} MB。仅生成一个 Markdown 文件，书籍列表显示一条记录。</p>
      </div>
      <footer class="import-footer"><button type="button" :disabled="busy" @click="emit('cancel')">取消</button><button class="primary" :disabled="busy || !valid">{{ busy ? '正在合并并导入…' : parts.length > 1 ? '确认顺序，合并导入' : '确认导入' }}</button></footer>
    </form>
  </section></div>
</template>
<style scoped>
.import-dialog { width:min(760px,100%); max-height:90vh; overflow:auto; }
.import-dialog > header { padding:22px 24px 12px; border-bottom:1px solid var(--border); }
.import-dialog h2 { display:flex; align-items:center; gap:8px; font-size:17px; margin:0; }
.import-dialog h3 { font-size:13px; margin:16px 0 12px; }
.import-content { padding:22px 24px; }
.import-content > label { font-size:12px; gap:8px; }
.title-basis { margin:6px 0 18px; }
.import-content ul { padding-left:20px; margin-bottom:0; }
.import-parts { list-style:none; padding:0; margin:0 0 18px; border:1px solid var(--border); border-radius:9px; max-height:320px; overflow:auto; }
.import-parts li { display:flex; gap:10px; align-items:center; padding:14px; border-bottom:1px solid var(--border); }
.import-parts li:last-child { border:0; }
.part-number { display:grid; place-items:center; width:24px; height:24px; flex-shrink:0; background:#eef2ff; color:var(--primary); font-size:11px; border-radius:6px; }
.file-icon { color:#94a3b8; flex-shrink:0; }
.part-info { flex:1; min-width:0; overflow-wrap:anywhere; }
.part-info strong { font-size:12px; }.part-info small { display:block; color:#64748b; font-size:10px; margin-top:6px; }
.part-actions { display:flex; gap:5px; }.part-actions button { padding:5px; min-height:30px; }
.import-footer { display:flex; justify-content:flex-end; gap:10px; padding:16px 24px; border-top:1px solid var(--border); background:white; position:sticky; bottom:0; }
@media(max-width:600px) { .import-content { padding:16px; }.import-dialog > header { padding:18px 16px 8px; }.import-parts li { padding:10px; gap:7px; }.file-icon { display:none; }.part-actions { flex-direction:column; }.import-dialog h2 { font-size:15px; } }
</style>
