// Validate explicit human input; never infer evidence roles or approval.
const roles = new Set(['support', 'counter', 'context', 'irrelevant']);
const qualifierKeys = ['polarity', 'condition', 'time_scope', 'applicability', 'modality', 'quantifier'];
const normalized = value => value == null || value === '' ? null : value;
const splitIds = value => [...new Set(String(value || '').split(/[,，\s]+/).filter(Boolean))];
const tripleFor = item => item.triple || item;
export const requiresScopeReview = item => Object.keys(tripleFor(item).semantic_context || {}).length > 0;

export function graphPrerequisites(item) {
  const t = tripleFor(item);
  const missing = [];
  const open = item.allow_open_relations === true;
  if (open) {
    if (!String(t.surface_relation || t.relation || t.relation_id || '').trim()) missing.push('关系表述');
  } else {
    if (!t.relation_id) missing.push('正式本体关系');
    if (!t.head_type || ((t.tail_kind ?? 'entity') === 'entity' && !t.tail_type)) missing.push('实体类型');
  }
  if (item.contract_version !== 'extraction_candidate_v4' || (!open && item.fact_key_state !== 'canonical') ||
      item.expression_complete === false) {
    missing.push('候选身份或限定条件校验');
  }
  const blocked = ['revision_required', 'semantic_revision_required', 'normalization_required', 'superseded_by_split',
    'scope_review', 'evidence_insufficient', 'expression_review', 'source_review', 'review_incomplete', 'excluded_by_scope'];
  if (!open) blocked.push('schema_unresolved', 'mapping_review', 'pending_ontology_alignment',
    'awaiting_ontology_review', 'awaiting_ontology_release');
  if (blocked.includes(item.workflow_state)) missing.push('当前审核状态的准入复核');
  return missing;
}

function stable(value) {
  if (Array.isArray(value)) return value.map(stable);
  if (value && typeof value === 'object') return Object.fromEntries(Object.keys(value).sort().map(key => [key, stable(value[key])]));
  return value;
}

function hasUnsavedChanges(item, draft) {
  const triple = tripleFor(item);
  for (const key of ['head', 'tail', 'head_type', 'tail_type']) {
    if (key in draft && normalized(draft[key]) !== normalized(triple[key])) return true;
  }
  if ('relation' in draft && draft.relation !== (draft.original_relation ?? triple.relation_label ?? triple.surface_relation ?? triple.relation_id ?? '')) return true;
  if ('relation_id' in draft && normalized(draft.relation_id) !== normalized(triple.relation_id)) return true;
  if (item.contract_version !== 'extraction_candidate_v4') return false;
  for (const key of ['tail_kind', 'value', 'datatype', 'unit', 'language']) {
    if (key in draft && normalized(draft[key]) !== normalized(triple[key])) return true;
  }
  for (const key of qualifierKeys) {
    if (draft.qualifiers && normalized(draft.qualifiers[key]) !== normalized(triple.qualifiers?.[key])) return true;
    if (draft.qualifier_status && normalized(draft.qualifier_status[key]) !== normalized(triple.qualifier_status?.[key])) return true;
  }
  if (draft.semantic_context_json) {
    try {
      if (JSON.stringify(stable(JSON.parse(draft.semantic_context_json))) !== JSON.stringify(stable(triple.semantic_context))) return true;
    } catch { return true; }
  }
  return Boolean(triple.semantic_context && !draft.semantic_context_json && 'semantic_context_json' in draft);
}

export function prepareAcceptance(item, draft, { factOnly = false } = {}) {
  const issues = [];
  const add = (field, message) => issues.push({ field, message });
  const audit = item.audit_summary;
  const materialCounters = new Set((audit?.votes || []).filter(vote => vote.response_status === 'ok')
    .flatMap(vote => vote.counter_evidence_ids || []));
  let bundleRequest;
  if (hasUnsavedChanges(item, draft)) add('candidate', '您修改了候选内容，请先“保存修改并复审”，再通过新版本。');
  if (!factOnly && audit?.issue_history?.some(issue => issue.requires_revision && issue.status !== 'resolved')) {
    add('candidate', '当前候选仍有必须修订的问题，请先“保存修改并复审”。');
  }
  if (draft.evidence_mode === 'proposal') {
    if (audit?.status !== 'completed' || !audit.audit_id || !audit.selected_round_id ||
        !audit.selected_proposal_digest || !audit.selected_evidence_hash) {
      add('mode', '当前审核提案或版本信息不完整，请刷新后重新核对，或从规范原文选择引文。');
    }
    const catalog = new Set((audit?.evidence_bundle?.items || []).map(item => item.evidence_id));
    const selected = Object.entries(draft.selections || {}).filter(([, value]) => value.selected);
    const ids = new Set(selected.map(([id]) => id));
    const supports = new Set(selected.filter(([, value]) => value.role === 'support').map(([id]) => id));
    if (!selected.length) add('evidence', '请至少勾选一条当前审核提案的原文证据，设为“支持”，并填写判断依据。');
    else if (!supports.size) add('role:' + selected[0][0], '已勾选的证据中，至少需要一条明确标为“支持”。');
    for (const [id, selection] of selected) {
      if (!catalog.has(id)) add('mode', '所选证据不属于当前审核提案，请刷新后重新核对：' + id);
      if (!roles.has(selection.role)) add('role:' + id, '请选择证据的判断角色：' + id);
      if (!String(selection.note || '').trim()) add('note:' + id, '请填写这条证据如何支持或限定候选：' + id);
      const refs = splitIds(selection.resolutions);
      if (refs.some(ref => !ids.has(ref))) add('resolution:' + id, '反证处置引用的 ID 必须属于已勾选的本轮证据：' + id);
      if (selection.role === 'counter') add('role:' + id, '仍有标为“反驳”的证据，请先解决分歧、修订或暂缓，不能直接通过。');
      if (materialCounters.has(id) && (selection.role === 'counter' || !refs.some(ref => supports.has(ref)))) {
        add('resolution:' + id, '这条模型反证需要说明处置依据，并引用已勾选的支持证据 ID：' + id);
      }
    }
    for (const id of materialCounters) if (!ids.has(id)) add('evidence', '请保留并勾选模型提出的反证，说明其处置依据：' + id);
    bundleRequest = {
      audit_id: audit?.audit_id, selected_round_id: audit?.selected_round_id,
      selected_proposal_digest: audit?.selected_proposal_digest, selected_evidence_hash: audit?.selected_evidence_hash,
      evidence_ids: selected.map(([id]) => id),
      evidence_assessments: selected.map(([id, selection]) => ({
        evidence_id: id, role: selection.role, note: String(selection.note || '').trim(),
        resolution_evidence_ids: splitIds(selection.resolutions)
      }))
    };
  } else {
    const spans = draft.spans || [];
    if (!spans.length || spans.length > 24) add('spans', '请提供1至24段规范原文引文。');
    if (materialCounters.size) add('mode', '当前审核包含模型反证，请使用原审核提案的证据保留并处理反证；审核未结束时请先完成原审核或修订。');
    spans.forEach((span, index) => {
      const anchored = Number.isInteger(span.start) && Number.isInteger(span.end) && span.start >= 0 && span.end > span.start;
      if (!anchored && !String(span.quote || '').trim()) add('quote:' + index, '请填写第' + (index + 1) + '段完整原文引文，或移除空白条目。');
      if (!anchored && span.occurrence != null && (!Number.isInteger(span.occurrence) || span.occurrence < 1)) add('occurrence:' + index, '引文出现次数必须是从1开始的整数。');
      if (!roles.has(span.role)) add('span-role:' + index, '请选择第' + (index + 1) + '段引文的判断角色。');
      if (span.role === 'counter') add('span-role:' + index, '存在未解决的反驳引文，请先处理分歧、修订或暂缓。');
      if (!String(span.note || '').trim()) add('span-note:' + index, '请填写第' + (index + 1) + '段引文的判断依据。');
    });
    if (spans.length && !spans.some(span => span.role === 'support')) add('spans', '至少需要一段明确标为“支持”的原文引文。');
    bundleRequest = { spans: spans.map(span => {
      const source = Number.isInteger(span.start) && Number.isInteger(span.end)
        ? { start: span.start, end: span.end }
        : { quote: span.quote, ...(span.occurrence == null ? {} : { occurrence: span.occurrence }) };
      return { ...source, role: span.role, note: String(span.note || '').trim() };
    }) };
  }
  if (!factOnly && requiresScopeReview(item)) {
    if (!draft.annotation?.knowledge_scope || draft.annotation.knowledge_scope === 'unresolved') add('scope', '请确认这条知识的收录范围。');
    if (draft.annotation?.expression_status !== 'faithful') add('expression', '通过前需确认表述“完整忠实”；需要修订时请先保存修改并复审。');
    if (!String(draft.annotation_note || '').trim()) add('scope-note', '请填写知识范围与表述完整性的原文判断依据。');
    bundleRequest.scope_review = { knowledge_scope: draft.annotation?.knowledge_scope,
      expression_status: draft.annotation?.expression_status, note: String(draft.annotation_note || '').trim() };
  }
  return { ok: !issues.length, issues, bundleRequest };
}

export function acceptanceErrorMessage(error) {
  const text = error?.message || '提交失败，请稍后重试。';
  if (error?.status === 409) return '候选或审核版本已更新，请刷新并重新核对证据后再提交。';
  const messages = [
    ['typed literal requires datatype and value', '请在编辑窗口填写属性值和数据类型。'],
    ['literal value must be a finite scalar', '属性值须为文本、布尔值或有限数字。'],
    ['select nonempty evidence IDs', '请至少勾选一条当前审核提案的证据，标为“支持”并填写依据。'],
    ['material counterevidence must remain', '模型提出的反证不能省略，请勾选并填写处置依据。'],
    ['candidate expression issues require', '候选表述仍需修订，请先“保存修改并复审”。'],
    ['manual assessment requires', '每条已选择的证据都需要明确角色和非空判断依据。'],
    ['counterevidence requires', '请说明反证的范围或适用条件，并引用本轮已选择的支持证据 ID。'],
    ['counter resolution references', '反证处置引用的 ID 必须属于本轮已选择的证据。'],
    ['quote is absent/ambiguous', '引文未在规范原文中找到，或出现多次。请核对原文并指定第几次出现。'],
    ['quote must be an exact nonempty', '请填写规范原文中的完整引文。'],
    ['provide 1..24 explicit source spans', '请提供1至24段规范原文引文。'],
    ['manual selection requires a completed', '当前审核尚未结束，请等待原审核完成或从规范原文选择引文。'],
    ['use the exact audited proposal', '存在原审核的反证，请使用对应审核提案的证据进行处置。'],
    ['scope review requires', '请补齐知识范围、表述完整性和原文判断依据。'],
    ['SOURCE_SEMANTIC_SUPPORT_MISSING', '缺少人工确认的支持证据，请至少选择一条支持证据并填写依据。'],
    ['FAITHFUL_EXPRESSION_CONFIRMATION_REQUIRED', '请确认候选表述完整忠实；不完整时请先修订。'],
    ['KNOWLEDGE_SCOPE_CONFIRMATION_REQUIRED', '请确认知识范围并填写判断依据。'],
    ['EXCLUDED_BY_SCOPE', '该知识范围不在当前收录范围内，请核对收录意见。'],
    ['fact confirmation requires verified supporting evidence', '请选择可核验的支持引文，并处理尚未解决的反证。'],
    ['CANDIDATE_IDENTITY_PROVISIONAL', '候选身份或限定条件尚未核验。可先确认事实，或修订后复审再入库。'],
    ['CANDIDATE_WORKFLOW_NOT_ADMITTED', '候选仍处于本体、映射或修订复核流程。可先保存人工事实确认。'],
    ['STANDARD_RELATION_ID_REQUIRED', '请在编辑中按名称和定义选择本体关系，保存新版本并复审。'],
    ['STANDARD_ENDPOINT_TYPE_REQUIRED', '请在编辑中选择与原文相符的实体类型，保存新版本并复审。'],
    ['ONTOLOGY_GUARD_NOT_PASS', '关系的本体约束仍需处理。可先保存人工事实确认。']
  ];
  return messages.find(([key]) => text.includes(key))?.[1] || text;
}
