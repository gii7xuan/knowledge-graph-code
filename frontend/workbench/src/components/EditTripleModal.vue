<script setup>
import { onMounted, onUnmounted, reactive, ref } from 'vue';
import { tripleFor, relationFor } from '../workbench';
const props = defineProps({ item: Object, busy: Boolean, error: String });
const emit = defineEmits(['close', 'save']);
const t = tripleFor(props.item), form = reactive({ head: t.head || '', relation: relationFor(props.item), tail: t.tail ?? t.value ?? '', note: '' });
const dialog = ref(null), first = ref(null); let previous;
function keys(e) { if (e.key === 'Escape' && !props.busy) emit('close'); if (e.key === 'Tab') { const nodes = [...dialog.value.querySelectorAll('input,textarea,button')].filter(n => !n.disabled); const a = nodes[0], b = nodes.at(-1); if (e.shiftKey && document.activeElement === a) { e.preventDefault(); b.focus(); } else if (!e.shiftKey && document.activeElement === b) { e.preventDefault(); a.focus(); } } }
onMounted(() => { previous = document.activeElement; first.value.focus(); });
onUnmounted(() => previous?.focus());
</script>
<template><div class="modal-backdrop" @click.self="!busy && emit('close')"><section ref="dialog" class="panel edit-modal" role="dialog" aria-modal="true" aria-labelledby="edit-title" @keydown="keys"><h2 id="edit-title">编辑三元组</h2><p class="muted">修改后将保存新版本，并由审核流水线重新验证。</p><p v-if="error" class="alert error" role="alert">{{ error }}</p><form class="control-stack" @submit.prevent="emit('save', { ...form })"><label>头实体<input ref="first" v-model.trim="form.head" required /></label><label>关系<input v-model.trim="form.relation" required /></label><label>尾实体 / 属性值<input v-model.trim="form.tail" required /></label><label>修订说明<textarea v-model.trim="form.note" required /></label><div class="row-actions"><button type="button" :disabled="busy" @click="emit('close')">取消</button><button class="primary" :disabled="busy">保存修改并复审</button></div></form></section></div></template>
