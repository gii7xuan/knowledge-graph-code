<script setup>
import { computed } from 'vue';
import { auditProgressLabel, buckets, duration, percent } from '../workbench';

const props = defineProps({
  job: Object, counts: Object, busy: Boolean, runId: String, elapsed: Number,
  resultBucketsEnabled: Boolean,
  actionError: String, pausedModels: { type: Array, default: () => [] },
});
defineEmits(['start', 'rerun', 'cancel', 'resume', 'check', 'filter']);

const progress = computed(() => props.job?.progress || {});
const done = computed(() => progress.value.completed ?? progress.value.done ?? 0);
const total = computed(() => progress.value.total ?? 0);
const policy = computed(() => props.job?.committee_policy || {});
const running = computed(() => ['running', 'queued', 'pending'].includes(props.job?.status));
const paused = computed(() => props.job?.status === 'paused');
const preparing = computed(() => running.value && progress.value.phase === 'preparing');
const screening = computed(() => progress.value.screening);
const displayedBuckets = computed(() => Object.fromEntries(Object.entries(buckets)
  .filter(([key]) => props.resultBucketsEnabled || !key.startsWith('human_'))));
const status = computed(() => auditProgressLabel(props.job));
const blockedModels = computed(() => props.pausedModels.length ? props.pausedModels : props.job?.paused_models ?? []);
const modelNames = computed(() => blockedModels.value.map(model => {
  const billing = model.http_status === 402 || ['INSUFFICIENT_BALANCE', 'HISTORICAL_INSUFFICIENT_BALANCE'].includes(model.reason_code);
  return billing ? `${model.model_id}（余额不足，HTTP 402）` : model.model_id;
}).join('、'));
const pauseReason = computed(() => {
  const reason = progress.value.pause_reason;
  return paused.value && reason?.reason_code !== 'INSUFFICIENT_BALANCE' && (reason?.reason_code || reason?.error);
});
const deferredCount = computed(() => progress.value.contract_upgrade_deferred?.length || 0);
</script>

<template>
  <section class="panel review-progress section-pad" aria-label="批次审核进度">
    <div class="review-progress-summary">
      <div class="section-toolbar">
        <div>
          <h2><i :class="['status-dot', { good: running }]" />{{ job?.name || '批次审核进度' }}</h2>
          <small>{{ job?.run_id || runId || '请选择抽取批次' }} · {{ status }}</small>
        </div>
        <div v-if="paused" class="row-actions">
          <button class="primary" :disabled="busy || !!blockedModels.length" @click="$emit('resume')">继续审核</button>
          <button :disabled="busy" @click="$emit('cancel')">取消批次</button>
        </div>
        <button v-else-if="running" :disabled="busy" @click="$emit('cancel')">取消批次</button>
        <button v-else class="primary" :disabled="busy || !runId || !!pausedModels.length" @click="$emit('start')">启动批量审核</button>
      </div>
      <progress aria-label="候选审核完成比例" :value="percent(preparing ? progress.scanned : done, total)" max="100" />
      <div class="progress-caption">
        <span v-if="preparing">已筛选 {{ progress.scanned || 0 }} / {{ total }} 条</span>
        <span v-else>已完成 {{ done }} / {{ total }} 条（{{ percent(done, total).toFixed(0) }}%）</span>
        <span>已跑 {{ duration(elapsed ?? job?.elapsed_sec) }} · ETA {{ duration(job?.eta_sec) }}</span>
      </div>
    </div>
    <div class="review-progress-details">
      <p v-if="!runId" class="muted">先在左侧选择抽取批次，再启动审核。</p>
      <p v-if="job?.status === 'queued'" class="muted" role="status">任务已创建，正在等待工作进程领取。任务编号：{{ job.job_id }}</p>
      <div v-if="actionError || modelNames || pauseReason || progress.error" class="alert warning" role="alert">
        <p v-if="actionError">{{ actionError }}</p>
        <p v-if="modelNames">{{ modelNames }}</p>
        <p v-if="!actionError && modelNames">模型服务暂停，请检查服务后继续审核。</p>
        <p v-if="!modelNames && pauseReason">暂停原因 {{ pauseReason }}</p>
        <p v-if="progress.error">{{ progress.error }}</p>
        <button v-if="modelNames" :disabled="busy" @click="$emit('check')">重新检查模型</button>
      </div>
      <span class="badge">委员会 C={{ policy.committee_size ?? '—' }} · R={{ policy.required_votes ?? '—' }} · F={{ policy.minimum_distinct_families ?? '—' }}</span>
      <p v-if="screening" class="muted">
        批量初审已结算 {{ screening.settled }} 条，去重 {{ screening.deduplicated }} 条，调用模型 {{ screening.model_calls }} 次
      </p>
      <p v-if="screening?.fallback != null" class="muted">
        转单条复审 {{ screening.fallback }} 条，其中直接跳过批量筛查 {{ screening.low_risk_bypassed }} 条
        <template v-if="progress.dedup_reused">；复用代表项结论 {{ progress.dedup_reused }} 条</template>
      </p>
      <p v-if="progress.auto_revised_requeued || progress.auto_revision_failed" class="muted">
        已修订并进入复审 {{ progress.auto_revised_requeued || 0 }} 条
        <template v-if="progress.auto_revision_failed">；修订失败并转人工复核 {{ progress.auto_revision_failed }} 条</template>
      </p>
      <p v-if="screening?.tiers" class="muted">
        <span v-for="(stage, name) in screening.tiers" :key="name">
          {{ { tier1: '初审', tier2: '二审', tier3: '三审' }[name] }} {{ stage.model_calls }} 次
          <template v-if="stage.average_candidates_per_call != null">（平均 {{ stage.average_candidates_per_call.toFixed(1) }} 条/次）</template>
          <span aria-hidden="true">　</span>
        </span>
      </p>
      <details v-if="Object.keys(screening?.admission_fallback_reasons || {}).length">
        <summary>批量准入未通过原因</summary>
        <ul><li v-for="(count, reason) in screening.admission_fallback_reasons" :key="reason">{{ reason }} · {{ count }} 条</li></ul>
      </details>
      <p v-if="screening?.sample_checked" :class="screening.sample_alert ? 'alert warning' : 'muted'" role="status">
        抽样复核 {{ screening.sample_checked }} / {{ screening.sample_selected }} 条，结论一致率 {{ (100 * screening.sample_agreed / screening.sample_checked).toFixed(0) }}%
      </p>
      <p v-if="job?.status === 'completed' && progress.selected === 0" class="muted">本次没有可提交的新候选。<template v-if="deferredCount"> {{ deferredCount }} 条需恢复原审核或修订后再审。</template></p>
      <div v-if="job && !running && !paused && runId" class="row-actions"><button :disabled="busy" @click="$emit('rerun')">重新审核本批次</button><small>重新调用模型审核待处理候选，已完成人工裁决的候选保持原结果。</small></div>
      <p v-if="progress.failed" class="error-text">本批次 {{ progress.failed }} 条执行失败。{{ progress.results?.find(item => item.error)?.error || '请查看任务或候选审核详情。' }}</p>
      <p v-if="progress.interrupted" class="muted">本批次 {{ progress.interrupted }} 条审核中断。</p>
      <div class="bucket-counts">
        <button v-for="(label, key) in displayedBuckets" :key="key" :disabled="!resultBucketsEnabled && key !== 'manual_review'" @click="$emit('filter', key)">
          <i :class="['bucket-dot', key]" /><span>{{ label }}</span><strong>{{ counts?.[key] ?? '—' }}</strong>
        </button>
      </div>
    </div>
  </section>
</template>
