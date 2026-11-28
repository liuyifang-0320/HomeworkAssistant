<script setup>
import { computed, onUnmounted, ref, watch } from 'vue'
import { previewCourseFile, confirmCourseFile } from './store'
const props = defineProps({ file: { type: Object, required: true } })
const emit = defineEmits(['confirmed', 'cancel'])
const result = ref(null), selection = ref(null), busy = ref(false), confirming = ref(false), error = ref(''), pending = ref(false), acknowledged = ref(false), stale = ref(false)
const currentSheet = computed(() => result.value?.sheets.find(sheet => sheet.name === selection.value?.sheet))
const legacyFormat = computed(() => /\.xls$/i.test(props.file.name))
const legacyColumns = computed(() => result.value?.columns.filter(column => column.kind === 'legacy_assignment') || [])
const canConfirm = computed(() => !!result.value?.can_confirm && (!result.value.warnings?.length || acknowledged.value) && !busy.value && !stale.value)
let generation = 0, requestId = '', attempt = null
const copy = value => JSON.parse(JSON.stringify(value))
async function identify(patch, reset = false) {
  if (busy.value || pending.value) return
  const current = ++generation
  busy.value = true; error.value = ''; acknowledged.value = false; stale.value = true
  try {
    const next = reset ? undefined : selection.value ? { ...copy(selection.value), acknowledge_warnings: false, ...patch } : undefined
    if (next) selection.value = copy(next)
    const preview = await previewCourseFile(props.file, next)
    if (current !== generation) return
    result.value = preview; selection.value = copy(preview.selection); acknowledged.value = !!preview.selection.acknowledge_warnings; stale.value = false
  } catch (e) { if (current === generation) error.value = e.message }
  finally { if (current === generation) busy.value = false }
}
function changeSheet(event) {
  const sheet = result.value.sheets.find(item => item.name === event.target.value), candidate = sheet?.header_candidates[0]
  identify({ sheet: event.target.value, header_row: candidate?.row || 1, student_no_column: candidate?.student_no_column || null, name_column: candidate?.name_column || null, columns: [] })
}
function changeHeader(value) {
  const row = Number(value), candidate = currentSheet.value?.header_candidates.find(item => item.row === row)
  identify({ header_row: row, student_no_column: candidate?.student_no_column || selection.value.student_no_column, name_column: candidate?.name_column || selection.value.name_column, columns: [] })
}
function changeIdentity(key, value) {
  const patch = { [key]: value ? Number(value) : null }
  const identities = [key === 'student_no_column' ? patch.student_no_column : selection.value.student_no_column, key === 'name_column' ? patch.name_column : selection.value.name_column]
  patch.columns = result.value.columns.map(column => ({ column: column.column, kind: identities.includes(column.column) ? 'identity' : column.kind === 'identity' ? 'linked_field' : column.kind }))
  identify(patch)
}
function changeKind(column, kind) {
  identify({ columns: result.value.columns.map(item => ({ column: item.column, kind: item.column === column ? kind : item.kind })) })
}
function acknowledgeWarnings(event) { acknowledged.value = event.target.checked }
async function confirm() {
  if (busy.value || (!pending.value && !canConfirm.value)) return
  if (!attempt) {
    requestId = crypto.randomUUID().replaceAll('-', '')
    attempt = { selection: { ...copy(selection.value), acknowledge_warnings: acknowledged.value }, requestId }
  }
  const current = generation
  busy.value = true; confirming.value = true; error.value = ''
  try {
    const table = await confirmCourseFile(props.file, attempt.selection, attempt.requestId)
    if (current === generation) { pending.value = false; emit('confirmed', table) }
  } catch (e) {
    if (current !== generation) return
    error.value = e.message
    pending.value = !e.status || e.status >= 500
    if (!pending.value) attempt = null
  } finally { if (current === generation) { busy.value = false; confirming.value = false } }
}
function cancel() { if (confirming.value || pending.value) return; generation++; emit('cancel') }
watch(() => props.file, () => { result.value = null; selection.value = null; attempt = null; pending.value = false; identify(undefined, true) }, { immediate: true })
onUnmounted(() => { generation++ })
</script>
<template>
  <section class="excel-import-preview" aria-labelledby="excel-preview-title" :aria-busy="busy">
    <div class="section-title"><div><h3 id="excel-preview-title">确认导入</h3><p class="subtle import-filename">{{ file.name }}</p></div><button type="button" class="ui-text" :disabled="confirming || pending" @click="cancel">取消</button></div>
    <p v-if="error" role="alert" class="ui-alert">{{ error }}</p>
    <p v-if="pending" role="status" class="ui-alert">导入结果尚未确认，请重试确认。</p>
    <p v-if="busy && !result" role="status" class="subtle">正在识别…</p>
    <template v-if="result && selection">
      <fieldset class="import-settings" :disabled="busy || pending">
        <div class="import-mapping-grid">
          <div class="field-stack"><label for="import-sheet">工作表</label><select id="import-sheet" :value="selection.sheet" :disabled="legacyFormat" @change="changeSheet"><option value="" disabled>请选择工作表</option><option v-for="sheet in result.sheets" :key="sheet.name" :value="sheet.name">{{ sheet.name }}</option></select></div>
          <div class="field-stack"><label for="import-header">表头行</label><input id="import-header" type="number" min="1" max="1048576" :disabled="legacyFormat" :value="selection.header_row" @change="changeHeader($event.target.value)"><div v-if="!legacyFormat && currentSheet?.header_candidates.length" class="import-candidates"><button v-for="candidate in currentSheet.header_candidates" :key="candidate.row" type="button" :class="{selected:selection.header_row===candidate.row}" @click="changeHeader(candidate.row)">第 {{ candidate.row }} 行</button></div></div>
          <div class="field-stack"><label for="import-student-no">学号列</label><select id="import-student-no" :value="selection.student_no_column || ''" @change="changeIdentity('student_no_column',$event.target.value)"><option value="">请选择学号列</option><option v-for="column in result.columns" :key="column.column" :value="column.column">{{ column.letter }} · {{ column.name || '未命名列' }}</option></select></div>
          <div class="field-stack"><label for="import-student-name">姓名列</label><select id="import-student-name" :value="selection.name_column || ''" @change="changeIdentity('name_column',$event.target.value)"><option value="">请选择姓名列</option><option v-for="column in result.columns" :key="column.column" :value="column.column">{{ column.letter }} · {{ column.name || '未命名列' }}</option></select></div>
        </div>
        <p v-if="legacyFormat" class="field-help">.xls 使用第一张工作表、第 1 行表头。</p>
        <p v-else-if="result.sheets.length>1 || currentSheet?.header_candidates.length>1" class="field-help">有多个识别候选，请核对工作表和表头行。</p>
        <button v-if="result.warnings.some(warning=>warning.code==='selection_required')" type="button" class="ui-button light" @click="identify({sheet:selection.sheet,header_row:selection.header_row})">使用当前工作表与表头</button>
        <div class="import-roster-summary"><strong>{{ result.student_count }} <span>名有效学生</span></strong><span v-if="legacyColumns.length">{{ legacyColumns.length }} 列历史作业</span></div>
        <div class="table-scroll import-column-table"><table><thead><tr><th>列</th><th>列名</th><th>用途</th><th>内容示例</th></tr></thead><tbody><tr v-for="column in result.columns" :key="column.column"><td>{{ column.letter }}</td><td>{{ column.name || '未命名列' }}</td><td><span v-if="column.kind==='identity'" class="import-identity">{{ column.column===selection.student_no_column?'学号':'姓名' }} · 身份</span><select v-else :aria-label="`${column.letter}列用途`" :value="column.kind" @change="changeKind(column.column,$event.target.value)"><option value="linked_field">收作业表字段</option><option value="legacy_assignment">历史作业</option></select></td><td><span class="import-sample">{{ column.sample_values?.join('、') || '—' }}</span><small v-if="column.kind==='legacy_assignment'" class="import-mark-count">{{ column.mark_count || 0 }} 个历史标记</small></td></tr></tbody></table></div>
      </fieldset>
      <section v-if="result.anomalies.length" class="import-anomalies"><h4>需要处理的异常</h4><ul><li v-for="(anomaly,index) in result.anomalies" :key="index"><span v-if="anomaly.row">第 {{ anomaly.row }} 行：</span>{{ anomaly.message }}</li></ul></section>
      <section v-if="result.warnings.length" class="import-warnings"><h4>导入提示</h4><ul><li v-for="warning in result.warnings" :key="warning.code">{{ warning.message }}</li></ul><label v-if="result.warnings.some(warning=>warning.code!=='selection_required')" class="check-row"><input :checked="acknowledged" type="checkbox" :disabled="busy || pending" @change="acknowledgeWarnings">我已了解以上提示，继续导入</label></section>
    </template>
    <div class="import-actions"><button v-if="!result && !busy" type="button" class="ui-button light" @click="identify(undefined,true)">重新识别</button><button v-else-if="stale && !busy && !pending" type="button" class="ui-button light" @click="identify()">重新识别</button><button v-if="result" type="button" class="ui-button" :disabled="busy || (!pending && !canConfirm)" @click="confirm">{{ confirming?'正在导入…':pending?'重试确认':'确认导入' }}</button></div>
  </section>
</template>
