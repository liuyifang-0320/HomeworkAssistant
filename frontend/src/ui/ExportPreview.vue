<script setup>
import { ref, onMounted, onUnmounted, nextTick, watch } from 'vue'
import { previewExport, generateExport, exportFile } from './exportApi'
const props = defineProps({ projectId: { type: String, required: true } })
const emit = defineEmits(['close'])
const preview = ref(null), result = ref(null), loading = ref(false), generating = ref(false), downloading = ref(false)
const error = ref(''), stale = ref(false), notice = ref(''), dialog = ref(null)
let alive = true, requestVersion = 0
let activeWriter = null
const canSave = typeof window.showSaveFilePicker === 'function'
async function abortWriter(writer) {
  if (!writer) return
  if (activeWriter === writer) activeWriter = null
  try { await writer.abort() } catch { /* The browser may already have discarded this write. */ }
}
function invalidate() { requestVersion++; abortWriter(activeWriter) }
function close() { invalidate(); emit('close') }
const previousFocus = document.activeElement
const asOf = value => new Date(value).toLocaleString('zh-CN', { year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false })
async function load() {
  if (loading.value || generating.value || downloading.value) return
  const version = ++requestVersion
  loading.value = true; error.value = ''; stale.value = false; notice.value = ''; result.value = null; preview.value = null
  try { const value = await previewExport(props.projectId); if (alive && version === requestVersion) preview.value = value }
  catch (e) { if (alive && version === requestVersion) error.value = e.message }
  finally { if (alive && version === requestVersion) loading.value = false }
}
async function generate() {
  if (!preview.value || stale.value || generating.value || downloading.value || result.value) return
  const version = requestVersion, snapshot = preview.value.snapshot_id
  generating.value = true; error.value = ''; notice.value = ''
  try {
    const value = await generateExport(props.projectId, snapshot)
    if (alive && version === requestVersion) { result.value = value; notice.value = '教师 ZIP 已生成，可下载。' }
  } catch (e) {
    if (alive && version === requestVersion) { error.value = e.message; stale.value = e.status === 409 }
  } finally { if (alive && version === requestVersion) generating.value = false }
}
async function download() {
  if (!result.value || downloading.value) return
  const version = requestVersion, projectId = props.projectId, receipt = result.value
  const current = () => alive && version === requestVersion
  let writer = null
  downloading.value = true; error.value = ''; notice.value = ''
  try {
    let handle = null
    if (canSave) {
      // This call must remain in the click's user gesture, before any network await.
      try { handle = await window.showSaveFilePicker({ suggestedName: receipt.zip_name, types: [{ description: 'ZIP 压缩文件', accept: { 'application/zip': ['.zip'] } }] }) }
      catch (e) { if (e.name === 'AbortError') { if (current()) notice.value = '已取消保存。'; return } throw e }
      if (!current()) return
    }
    const blob = await exportFile(projectId, receipt)
    if (!current()) return
    if (handle) {
      writer = await handle.createWritable()
      if (!current()) { await abortWriter(writer); return }
      activeWriter = writer
      await writer.write(blob)
      if (!current()) { await abortWriter(writer); return }
      await writer.close()
      if (activeWriter === writer) activeWriter = null
      writer = null
      if (current()) notice.value = 'ZIP 已保存。'
      return
    }
    const url = URL.createObjectURL(blob), anchor = document.createElement('a')
    anchor.href = url; anchor.download = receipt.zip_name; document.body.appendChild(anchor)
    try { anchor.click(); notice.value = '已开始下载，请在浏览器下载列表中查看。' }
    finally { anchor.remove(); setTimeout(() => URL.revokeObjectURL(url), 1000) }
  } catch (e) {
    await abortWriter(writer)
    if (current()) error.value = canSave ? `保存失败：${e.status || /校验|完整|连接|重试/.test(e.message) ? e.message : '文件未能写入所选位置，请重新选择位置后重试。'}` : e.message
  }
  finally { if (alive && version === requestVersion) downloading.value = false }
}
watch(() => props.projectId, () => { invalidate(); preview.value = null; result.value = null; loading.value = false; generating.value = false; downloading.value = false; load() })
onMounted(async () => { load(); await nextTick(); if (alive) dialog.value?.focus() })
onUnmounted(() => { alive = false; invalidate(); previousFocus?.focus?.() })
</script>
<template>
  <div class="modal-backdrop" @click.self="close" @keydown.esc.stop="close">
    <section ref="dialog" class="ui-modal export-modal" role="dialog" aria-modal="true" aria-labelledby="export-title" tabindex="-1" :aria-busy="loading || generating || downloading">
      <div class="section-title"><h2 id="export-title">作业打包预览</h2><button class="ui-text" aria-label="关闭打包预览" @click="close">关闭</button></div>
      <p v-if="loading" class="subtle" role="status">正在读取最新提交…</p>
      <template v-if="preview">
        <p class="subtle export-mode">{{ preview.mode === 'formal' ? '正式包' : '当前预览包' }} · 数据截至 {{ asOf(preview.as_of) }}<br v-if="preview.mode === 'preview'"><span v-if="preview.mode === 'preview'">项目仍在收集中，后续提交需重新生成。</span></p>
        <div class="filename-preview"><strong>{{ preview.zip_name }}</strong><span>{{ preview.file_count }} 份学生文件 ＋ 1 份提交情况 Excel</span></div>
        <p class="export-counts">已提交 {{ preview.submitted_count }} 人 · 未提交 {{ preview.missing_count }} 人 · 迟交 {{ preview.late_count }} 人</p>
        <p v-if="preview.collision_count" class="ui-alert" role="status">存在 {{ preview.collision_count }} 个重名，打包时已自动消歧</p>
        <h3 class="export-files-title">包内文件</h3>
        <ul class="export-files" aria-label="教师 ZIP 文件清单">
          <li v-for="file in preview.files" :key="file.student_id"><strong>{{ file.zip_filename }}</strong><span>{{ file.student_no }} · {{ file.name }}<span v-if="file.late"> · 迟交</span></span><small v-if="file.zip_filename !== file.normalized_filename">规范文件名：{{ file.normalized_filename }}</small></li>
          <li><strong>{{ preview.excel_name }}</strong><span>项目花名册与提交情况</span></li>
        </ul>
        <p v-if="!preview.file_count" class="field-help">暂无学生提交，ZIP 仅包含提交情况 Excel。</p>
      </template>
      <p v-if="error" class="ui-alert" role="alert">{{ error }}</p>
      <p v-if="notice" class="ui-notice" role="status">{{ notice }}</p>
      <div class="modal-actions export-actions">
        <button class="ui-button light" :disabled="loading || generating || downloading" @click="load">{{ stale || !preview ? '重新读取预览' : '刷新预览' }}</button>
        <button v-if="preview && !result" class="ui-button" :disabled="loading || generating || stale" @click="generate">{{ generating ? '正在生成…' : '生成教师 ZIP' }}</button>
        <button v-if="result" class="ui-button" :disabled="downloading" @click="download">{{ downloading ? (canSave ? '正在保存…' : '正在下载…') : (canSave ? '保存 ZIP' : '下载 ZIP') }}</button>
      </div>
    </section>
  </div>
</template>
<style scoped>
.export-modal{max-height:calc(100dvh - 40px);overflow-y:auto;overflow-x:hidden;outline:none}
.export-modal .section-title{align-items:flex-start}.export-modal .section-title h2{margin:0}.export-modal .section-title button{flex-shrink:0}
.export-counts{font-size:12px;color:var(--ui-muted)}.export-files-title{font-size:12px;font-weight:550;margin:22px 0 10px}
.export-files{list-style:none;margin:0;padding:0;border-top:1px solid var(--ui-line)}
.export-files li{padding:12px 0;border-bottom:1px solid var(--ui-line);display:flex;flex-direction:column;gap:3px;overflow-wrap:anywhere}
.export-files strong{font-size:12px;font-weight:500}.export-files span,.export-files small{font-size:11px;color:var(--ui-muted)}
.export-modal .ui-alert,.export-modal .ui-notice{margin-top:16px}.export-actions{flex-wrap:wrap}
@media(max-width:600px){.export-modal{padding:24px}.export-actions .ui-button{flex:1;padding:12px}.export-modal .section-title h2{font-size:19px}}
</style>
