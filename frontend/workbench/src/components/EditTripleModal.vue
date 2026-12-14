<script setup>
import { onMounted, onUnmounted, reactive, ref } from 'vue';
import { tripleFor, relationFor } from '../workbench';
import OntologyMappingPicker from './OntologyMappingPicker.vue';
const props = defineProps({ item: Object, busy: Boolean, error: String });
const emit = defineEmits(['close', 'save']);
const t = tripleFor(props.item);
const modern = props.item.contract_version === 'extraction_candidate_v4';
const literal = modern && t.tail_kind === 'literal';
const fields = { polarity: '肯定或否定', condition: '成立条件', time_scope: '时间范围',
  applicability: '适用范围', modality: '情态', quantifier: '数量限定' };
const unresolved = modern ? (props.item.blocking_fields || []).filter(field => field in fields) : [];
const form = reactive({ head: t.head || '', relation: t.surface_relation || relationFor(props.item),
  tail: String(t.tail ?? t.value ?? ''), relation_id: t.relation_id || '',
  datatype: t.datatype || '', value: String(t.value ?? ''), unit: t.unit || '', language: t.language || '',
  head_type: t.head_type || '', tail_type: t.tail_type || '', note: '',
  qualifiers: Object.fromEntries(unresolved.map(field => [field, ''])),
  qualifier_status: Object.fromEntries(unresolved.map(field => [field, 'unknown'])),
});
function save() {
  const { head, relation, tail, note, relation_id, head_type, tail_type } = form;
  const changes = { head, relation, tail, note };
  if (literal) {
    changes.datatype = form.datatype;
    changes.value = t.value != null && String(t.value) === form.value ? t.value : form.value;
    changes.unit = form.unit || null;
    changes.language = form.language || null;
  }
  if (modern) {
    Object.assign(changes, { relation_id: relation_id || null, head_type: head_type || null, tail_type: tail_type || null });
    const clarified = unresolved.filter(field => field === 'polarity' ? form.qualifiers[field] : form.qualifier_status[field] !== 'unknown');
    if (clarified.length) {
      changes.qualifier_status = Object.fromEntries(clarified.map(field => [field, field === 'polarity' ? 'extracted' : form.qualifier_status[field]]));
      changes.qualifiers = Object.fromEntries(clarified.map(field => [field,
        changes.qualifier_status[field] === 'not_stated' ? null : form.qualifiers[field]]));
    }
  }
  emit('save', changes);
}
const dialog = ref(null), first = ref(null); let previous;
function keys(e) { if (e.key === 'Escape' && !props.busy) emit('close'); if (e.key === 'Tab') { const nodes = [...dialog.value.querySelectorAll('input,textarea,select,button,summary')].filter(n => !n.disabled && n.getClientRects().length); const a = nodes[0], b = nodes.at(-1); if (e.shiftKey && document.activeElement === a) { e.preventDefault(); b.focus(); } else if (!e.shiftKey && document.activeElement === b) { e.preventDefault(); a.focus(); } } }
onMounted(() => { previous = document.activeElement; first.value.focus(); });
onUnmounted(() => previous?.focus());
</script>
<template>
  <div class="modal-backdrop" @click.self="!busy && emit('close')">
    <section ref="dialog" class="panel edit-modal" role="dialog" aria-modal="true" aria-labelledby="edit-title" @keydown="keys">
      <h2 id="edit-title">编辑三元组</h2>
      <p v-if="error" class="alert error" role="alert">{{ error }}</p>
      <form class="control-stack" @submit.prevent="save">
        <label>头实体<input ref="first" v-model.trim="form.head" required /></label>
        <label>原文关系表述<input v-model.trim="form.relation" required /></label>
        <label>{{ literal ? '原文中的尾部表述' : '尾实体 / 属性值' }}<input v-model.trim="form.tail" required /></label>
        <template v-if="literal">
          <label>属性值<input v-model="form.value" :required="t.value !== ''" placeholder="例如 64 或 true" /></label>
          <label>数据类型<input v-model.trim="form.datatype" list="review-literal-datatypes" required /></label>
          <datalist id="review-literal-datatypes">
            <option v-for="datatype in ['string', 'integer', 'decimal', 'double', 'boolean', 'date', 'dateTime', 'anyURI', 'rdf:langString']"
              :key="datatype" :value="datatype" />
          </datalist>
          <label>单位（可选）<input v-model.trim="form.unit" placeholder="例如 kg" /></label>
          <label>语言标签（可选）<input v-model.trim="form.language" placeholder="例如 zh" /></label>
        </template>
        <template v-if="modern">
          <OntologyMappingPicker v-model="form.relation_id" :item="item" :busy="busy" field="relation" title="本体关系" />
          <OntologyMappingPicker v-model="form.head_type" :item="item" :relation-id="form.relation_id" :busy="busy" field="head" title="头实体类型" />
          <OntologyMappingPicker v-if="t.tail_kind !== 'literal'" v-model="form.tail_type" :item="item"
            :relation-id="form.relation_id" :busy="busy" field="tail" title="尾实体类型" />
          <template v-for="field in unresolved" :key="field">
            <label v-if="field === 'polarity'">{{ fields[field] }}
              <select v-model="form.qualifiers[field]"><option value="">暂不修改</option><option value="positive">肯定</option><option value="negative">否定</option></select>
            </label>
            <template v-else>
              <label>{{ fields[field] }}
                <select v-model="form.qualifier_status[field]"><option value="unknown">暂不修改</option><option value="not_stated">原文未限定</option><option value="extracted">原文有明确限定</option></select>
              </label>
              <label v-if="form.qualifier_status[field] === 'extracted'">限定内容
                <select v-if="field === 'modality'" v-model="form.qualifiers[field]" required>
                  <option value="">选择情态</option><option v-for="(label, value) in { asserted: '断言', assumed: '假定', can: '能力', may: '可能', must: '必须', usually: '通常', possible: '可能成立', necessary: '必要' }" :key="value" :value="value">{{ label }}</option>
                </select>
                <input v-else v-model.trim="form.qualifiers[field]" required />
              </label>
            </template>
          </template>
        </template>
        <label>修订说明<textarea v-model.trim="form.note" required /></label>
        <div class="row-actions"><button type="button" :disabled="busy" @click="emit('close')">取消</button><button class="primary" :disabled="busy">保存修改并复审</button></div>
      </form>
    </section>
  </div>
</template>
