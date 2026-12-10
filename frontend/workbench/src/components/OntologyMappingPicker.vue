<script setup>
import { computed, onUnmounted, ref, watch } from 'vue';
import { api } from '../api';

const props = defineProps({
  item: Object, field: String, title: String, modelValue: String, relationId: String, busy: Boolean,
});
const emit = defineEmits(['update:modelValue']);
const query = ref(''), data = ref(null), picked = ref(null), loading = ref(false), error = ref('');
let timer, generation = 0;

const selection = computed(() => {
  if (data.value?.selected?.id === props.modelValue) return data.value.selected;
  if (picked.value?.id === props.modelValue) return picked.value;
  if (data.value?.current?.id === props.modelValue) return data.value.current;
  return null;
});

function schedule() {
  clearTimeout(timer);
  const ticket = ++generation;
  loading.value = true;
  error.value = '';
  timer = setTimeout(async () => {
    const filters = new URLSearchParams({ field: props.field, revision: props.item.revision,
      q: query.value.trim(), selected_id: props.modelValue || '' });
    if (props.field !== 'relation') filters.set('relation_id', props.relationId || '');
    try {
      const result = await api(`/api/triplets/candidates/${encodeURIComponent(props.item.candidate_id)}/mapping-options?${filters}`);
      if (ticket === generation) data.value = result;
    } catch (e) {
      if (ticket === generation) {
        data.value = null;
        error.value = e.status === 404 ? '当前服务的本体选项暂不可用。' : e.message;
      }
    } finally {
      if (ticket === generation) loading.value = false;
    }
  }, 180);
}

watch(() => [props.item.candidate_id, props.item.revision, props.modelValue, props.relationId, query.value], schedule, { immediate: true });
onUnmounted(() => { clearTimeout(timer); generation++; });

function choose(option) {
  picked.value = option;
  emit('update:modelValue', option?.id || '');
}
</script>

<template>
  <details class="evidence-card">
    <summary>{{ title }} · {{ selection?.label || (modelValue ? '已有映射' : '待映射') }}</summary>
    <div class="control-stack">
      <p v-if="selection?.definition">{{ selection.definition }}</p>
      <p v-if="selection?.compatibility === 'fail'" class="error-text">当前类型与所选关系的约束冲突。</p>
      <label>搜索{{ title }}<input v-model="query" type="search" maxlength="120" :disabled="busy" placeholder="名称、别名或定义" /></label>
      <p v-if="loading" class="muted" role="status">正在查询本体</p>
      <p v-else-if="error" class="error-text" role="alert">{{ error }}</p>
      <template v-else>
        <div v-for="option in data?.items || []" :key="option.id" class="evidence-card">
          <strong>{{ option.label }}</strong> <small v-if="option.lexical_suggestion">相似名称或定义</small>
          <p v-if="option.definition">{{ option.definition }}</p>
          <p v-if="option.head?.length || option.tail?.length" class="muted">
            头端 {{ option.head?.join('、') || '未声明' }} · 尾端 {{ option.tail?.join('、') || '未声明' }}
          </p>
          <p v-if="option.compatibility === 'fail'" class="muted">与关系约束冲突</p>
          <button type="button" :disabled="busy || modelValue === option.id || option.compatibility === 'fail'"
            @click="choose(option)">{{ modelValue === option.id ? '已选' : '选择' }}</button>
        </div>
        <p v-if="!data?.items?.length" class="muted">没有匹配项。可换个关键词，或保留待映射状态。</p>
        <button v-if="modelValue" type="button" :disabled="busy" @click="choose(null)">清除映射</button>
      </template>
    </div>
  </details>
</template>
