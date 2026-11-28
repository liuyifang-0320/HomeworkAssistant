<script setup>
import { computed, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { projectFor, linkedFields, prettyTime, readLocal, writeLocal, validateFile, submitMock, storageWarning } from './demoStore'
import { publicRequest, publicProjectFromServer, receiptFromServer, sendSubmission } from './studentApi'
const route = useRoute(), demo = computed(() => ['demo', 'python', 'closed'].includes(route.params.token))
const remoteProject = ref(null), project = computed(() => demo.value ? projectFor(route.params.token) : remoteProject.value)
const key = computed(() => `homework-student-ui-${route.params.token}`)
const identity = reactive({ no: '', name: '', custom: {} })
const file = ref(null), fileInput = ref(null), error = ref(''), dragging = ref(false), busy = ref(false), mobile = ref(false), pasteSupported = ref(false)
const recovered = ref(false), success = ref(null), successIdentity = ref(null), loading = ref(false), pending = ref(false), receiptPending = ref(false), fileNotice = ref('')
const fields = computed(() => {
  if (!project.value) return []
  if (demo.value) return linkedFields(project.value).filter(field => project.value.fields.includes(field.name))
  // 身份字段始终独立填写；公开接口不需要提供命名 Token 或花名册。
  const required = [{ name: '学号', key: 'no' }, { name: '姓名', key: 'name' }]
  return required
})
const customFields = computed(() => project.value?.customFields || [])
const identityFilled = computed(() => fields.value.every(field => String(identity[field.key] || '').trim()) && customFields.value.every(field => String(identity.custom[field.name] || '').trim()))
const locked = computed(() => busy.value || pending.value)
const canSwitchStudent = computed(() => !locked.value && !receiptPending.value && !loading.value)
const canChooseFile = computed(() => project.value?.status === 'active' && !success.value && !locked.value && !receiptPending.value)
const currentIdentity = computed(() => successIdentity.value || identity)
let media, timer, controller, generation = 0, selectionGeneration = 0, restoring = false, attempt = null, savedReceipt = null, identitySignature = '["",""]'
const copyIdentity = () => JSON.parse(JSON.stringify(identity))
function clearFile() {
  selectionGeneration++
  file.value = null
  if (fileInput.value) fileInput.value.value = ''
  dragging.value = false
}
function saveLocal(submitted = false, receipt = null) {
  writeLocal(key.value, { identity: copyIdentity(), submitted, ...(receipt ? { receiptToken: receipt } : {}) })
}
watch(identity, () => {
  if (restoring) return
  selectionGeneration++
  const next = JSON.stringify([identity.no, identity.name])
  if (next !== identitySignature) {
    const hadFile = !!file.value
    clearFile(); attempt = null; error.value = ''; recovered.value = false
    fileNotice.value = hadFile ? '身份已更改，请重新选择文件' : ''
    identitySignature = next
  }
  saveLocal()
}, { deep: true, flush: 'sync' })
async function confirmReceipt(current = generation) {
  if (!savedReceipt || busy.value) return
  busy.value = true; error.value = ''; receiptPending.value = true
  try {
    const receipt = receiptFromServer(await publicRequest(route.params.token, `/receipts/${encodeURIComponent(savedReceipt)}`, { signal: controller.signal }))
    if (current !== generation) return
    if (receipt.activeVersion) { successIdentity.value = copyIdentity(); success.value = receipt; saveLocal(true, receipt.receiptToken) }
    else { error.value = '这次提交已被较新的提交替换。'; savedReceipt = null; saveLocal() }
    receiptPending.value = false
  } catch (e) {
    if (current !== generation) return
    error.value = e.message
    if (e.status && e.status < 500) { receiptPending.value = false; savedReceipt = null; saveLocal() }
  } finally { if (current === generation) busy.value = false }
}
async function loadProject() {
  const current = ++generation
  controller?.abort(); controller = new AbortController(); clearTimeout(timer)
  restoring = true
  const stored = readLocal(key.value, null)
  for (const name of Object.keys(identity)) delete identity[name]
  Object.assign(identity, { no: '', name: '', ...(stored?.identity || {}), custom: { ...(stored?.identity?.custom || {}) } })
  restoring = false
  identitySignature = JSON.stringify([identity.no, identity.name])
  clearFile(); error.value = ''; fileNotice.value = ''; busy.value = false; pending.value = false
  success.value = null; successIdentity.value = null; remoteProject.value = null; attempt = null; savedReceipt = stored?.receiptToken || null; receiptPending.value = false
  recovered.value = !!stored?.identity && Object.entries(identity).some(([name, value]) => name === 'custom'
    ? Object.values(value || {}).some(item => String(item || '').trim()) : String(value || '').trim())
  if (demo.value) {
    loading.value = false
    restoring = true
    for (const field of project.value?.customFields || []) {
      if (field.legacyKey && identity.custom[field.name] === undefined && identity[field.legacyKey] !== undefined) identity.custom[field.name] = identity[field.legacyKey]
    }
    restoring = false
    success.value = stored?.submitted ? project.value?.submissions.find(s => s.no === identity.no.trim() && s.name === identity.name.trim()) || null : null
    if (success.value) successIdentity.value = copyIdentity()
    return
  }
  loading.value = true
  try {
    const result = publicProjectFromServer(await publicRequest(route.params.token, '', { signal: controller.signal }))
    if (current !== generation) return
    remoteProject.value = result
    if (savedReceipt) await confirmReceipt(current)
  } catch (e) { if (current === generation) error.value = e.message }
  finally { if (current === generation) loading.value = false }
}
watch(() => route.params.token, loadProject, { immediate: true })
function selectFile(selected) {
  if (!canChooseFile.value || !selected) return
  selectionGeneration++
  error.value = ''; fileNotice.value = ''
  const problem = validateFile(selected, project.value?.extensions || [])
  if (problem) { error.value = problem; clearFile(); return }
  file.value = selected; recovered.value = false
}
function onDrop(event) { if (!canChooseFile.value) return; dragging.value = false; const files = event.dataTransfer?.files; if (files?.length !== 1) { error.value = '请每次只选择一个作业文件'; return }; selectFile(files[0]) }
function onPaste(event) { if (success.value || !project.value || project.value.status !== 'active' || locked.value || receiptPending.value) return; const files = Array.from(event.clipboardData?.files || []); if (!files.length) return; event.preventDefault(); if (files.length !== 1) { error.value = '请每次只粘贴一个作业文件'; return }; pasteSupported.value = true; selectFile(files[0]) }
async function readClipboard() {
  if (!canChooseFile.value) return
  const current = generation, selection = ++selectionGeneration
  const isCurrent = () => current === generation && selection === selectionGeneration && canChooseFile.value
  try {
    const items = await navigator.clipboard.read()
    if (!isCurrent()) return
    for (const item of items) {
      const type = item.types.find(t => t !== 'text/plain' && t !== 'text/html')
      if (type) { const blob = await item.getType(type); if (isCurrent()) selectFile(new File([blob], `粘贴文件.${type.split('/').pop().replace('jpeg', 'jpg')}`, { type })); return }
    }
    if (isCurrent()) error.value = '剪贴板中没有可用文件，请选择文件'
  } catch { if (isCurrent()) error.value = '暂时无法粘贴，请选择文件' }
}
function updateMobile() { mobile.value = media.matches }
onMounted(() => { media = window.matchMedia('(max-width: 700px)'); updateMobile(); media.addEventListener('change', updateMobile); window.addEventListener('paste', onPaste); pasteSupported.value = !!(window.isSecureContext && navigator.clipboard?.read && window.ClipboardItem) })
onUnmounted(() => { generation++; controller?.abort(); media?.removeEventListener('change', updateMobile); window.removeEventListener('paste', onPaste); clearTimeout(timer) })
async function submit() {
  if (busy.value || !project.value || receiptPending.value) return
  error.value = ''
  if (!identityFilled.value) { error.value = '请填写全部必填字段'; return }
  const problem = validateFile(file.value, project.value.extensions)
  if (problem) { error.value = problem; return }
  busy.value = true
  const current = generation
  if (demo.value) {
    timer = setTimeout(() => {
      if (current !== generation) return
      try { success.value = submitMock(project.value, identity, file.value); successIdentity.value = copyIdentity(); saveLocal(true); clearFile() }
      catch (e) { error.value = e.message }
      finally { busy.value = false }
    }, 450)
    return
  }
  if (!attempt) {
    const values = Object.fromEntries(fields.value.map(field => [field.name, String(identity[field.key] || '').trim()]))
    for (const field of customFields.value) values[field.name] = String(identity.custom[field.name] || '').trim()
    attempt = { requestId: crypto.randomUUID(), file: file.value, fields: values }
  }
  try {
    const receipt = await sendSubmission(route.params.token, attempt, controller.signal)
    if (current !== generation) return
    successIdentity.value = copyIdentity(); success.value = receipt; savedReceipt = receipt.receiptToken; saveLocal(true, receipt.receiptToken)
    clearFile(); attempt = null; pending.value = false
  } catch (e) {
    if (current !== generation) return
    error.value = e.message
    // 未收到确定结果时，保留同一文件、字段和请求标识，重试不会产生另一个版本。
    pending.value = !e.status || e.status >= 500
    if (!pending.value) attempt = null
  } finally { if (current === generation) busy.value = false }
}
function again() {
  if (!success.value || !project.value?.allowResubmit || project.value.status !== 'active' || !canSwitchStudent.value) return
  clearFile(); success.value = null; successIdentity.value = null; error.value = ''; fileNotice.value = ''; recovered.value = false; attempt = null; savedReceipt = null; saveLocal()
}
function switchStudent() {
  if (!canSwitchStudent.value) return
  generation++; controller?.abort(); controller = new AbortController(); clearTimeout(timer)
  clearFile(); success.value = null; successIdentity.value = null; error.value = ''; fileNotice.value = ''; recovered.value = false; attempt = null; savedReceipt = null; pending.value = false; receiptPending.value = false
  restoring = true
  for (const name of Object.keys(identity)) delete identity[name]
  Object.assign(identity, { no: '', name: '', custom: {} })
  restoring = false; identitySignature = '["",""]'; saveLocal()
}
</script>
<template>
<div class="student-page"><header class="student-header"><RouterLink :to="demo?'/s/demo':`/s/${encodeURIComponent(route.params.token)}`" class="product-brand"><span class="brand-tile" aria-hidden="true">✓</span><span>收作业助手</span></RouterLink></header>
<main class="student-content">
  <template v-if="project && !loading">
    <section v-if="success" class="student-card success-card"><div class="success-mark" aria-hidden="true">✓</div><h1>提交成功</h1><div class="student-identity success-identity" aria-label="当前学生"><span>当前学生</span><strong>{{ currentIdentity.name || '未填写姓名' }}</strong><span>学号 {{ currentIdentity.no || '未填写' }}</span></div><div class="success-meta"><span>提交时间</span><strong>{{ prettyTime(success.time) }}</strong></div><p v-if="project.allowResubmit&&project.status==='active'" class="field-help">再次提交会替换上一次文件。</p><p v-else class="field-help">{{ project.status==='closed'?'本次作业已结束。':'本次作业不接受再次提交。' }}</p><div class="student-actions"><button v-if="project.allowResubmit&&project.status==='active'" class="ui-button light" @click="again">再次提交</button><button class="ui-text" :disabled="!canSwitchStudent" @click="switchStudent">换一位同学</button></div></section>
    <section v-else-if="receiptPending" class="student-card empty-state"><h1>正在确认提交结果</h1><div class="student-identity success-identity" aria-label="当前学生"><span>当前学生</span><strong>{{ currentIdentity.name || '未填写姓名' }}</strong><span>学号 {{ currentIdentity.no || '未填写' }}</span></div><p v-if="error" role="alert" class="ui-alert">{{ error }}</p><button class="ui-button light" :disabled="busy" @click="confirmReceipt()">{{ busy?'正在确认…':'重试确认' }}</button><button class="ui-text blocked-switch" disabled @click="switchStudent">换一位同学</button><p class="field-help">请先确认本次提交结果，再换人。</p></section>
    <section v-else-if="project.status==='closed'" class="student-card empty-state"><h1>本次作业已结束</h1><p class="subtle">如需补交，请联系课代表。</p></section>
    <section v-else class="student-card"><div class="student-title"><h1>{{ project.name }}</h1><p class="deadline-line">截止：{{ prettyTime(project.deadline) }}</p></div><div class="student-requirements"><template v-if="project.note"><h2>备注 / 提交要求</h2><p class="preserve-lines">{{ project.note }}</p></template><div class="allowed-formats" :class="{'without-note':!project.note}"><strong>仅支持 {{ project.extensions.map(e=>'.'+e).join('、') }}</strong></div></div>
      <p v-if="recovered" role="status" class="ui-notice">你的填写内容已恢复，请重新选择文件</p><p v-if="storageWarning" role="alert" class="ui-alert">{{ storageWarning }}</p><p v-if="error" role="alert" class="ui-alert">{{ error }}</p>
      <div class="student-identity" aria-label="当前学生"><div><span>当前学生</span><strong>{{ currentIdentity.name || '请填写姓名' }}</strong><span>学号 {{ currentIdentity.no || '待填写' }}</span></div><button type="button" class="ui-text" :disabled="!canSwitchStudent" @click="switchStudent">换一位同学</button></div><p v-if="busy||pending" class="field-help switch-help" role="status">{{ pending?'请先重试确认本次提交结果，再换人。':'请等待本次提交完成，再换人。' }}</p><p v-if="fileNotice" class="field-help switch-help" role="status">{{ fileNotice }}</p>
      <form @submit.prevent="submit"><div class="identity-grid"><div v-for="field in fields" :key="field.key" class="field-stack"><label :for="`student-${field.key}`">{{ field.name }} <span class="required">*</span></label><input :id="`student-${field.key}`" v-model="identity[field.key]" :inputmode="field.key==='no'?'numeric':'text'" maxlength="100" autocomplete="off" :disabled="locked"></div><div v-for="field in customFields" :key="field.id" class="field-stack"><label :for="`student-custom-${field.id}`">{{ field.name }} <span class="required">*</span></label><input :id="`student-custom-${field.id}`" v-model="identity.custom[field.name]" maxlength="100" autocomplete="off" :disabled="locked"></div></div>
      <label class="upload-label">作业文件 <span class="required">*</span></label><div class="upload-zone" :class="{dragging,selected:!!file}" @dragover.prevent="canChooseFile&&(dragging=true)" @dragleave.prevent="dragging=false" @drop.prevent="onDrop"><input ref="fileInput" class="visually-hidden" id="student-file" type="file" :accept="project.extensions.map(e=>'.'+e).join(',')" aria-label="选择作业文件" :disabled="locked" @change="selectFile($event.target.files[0])"><template v-if="!file"><span class="upload-symbol" aria-hidden="true">↑</span><strong v-if="!mobile">拖拽文件到这里</strong><p v-if="!mobile">支持 Ctrl+V 粘贴</p><button class="ui-button light" type="button" :disabled="locked" @click="fileInput.click()">选择文件</button><p class="upload-limit">单个文件，最大 20 MB</p><button v-if="mobile&&pasteSupported" :disabled="locked" type="button" class="ui-text" @click="readClipboard">粘贴文件</button></template><template v-else><span class="upload-symbol ready">✓</span><strong class="selected-file">{{ file.name }}</strong><p>{{ Math.max(1,Math.round(file.size/1024)) }} KB</p><button class="ui-text" type="button" :disabled="locked" @click="clearFile">重新选择</button></template></div>
      <button class="ui-button submit-button" type="submit" :disabled="busy">{{ busy?'正在提交…':pending?'重试确认':'提交作业' }}</button><p v-if="!project.allowResubmit" class="student-assurance">本次作业仅允许提交一次。</p></form>
    </section>
  </template><section v-else class="student-card empty-state"><h1>提交暂未开放</h1><p v-if="loading" role="status" class="subtle">正在读取提交要求…</p><template v-else><p v-if="error" role="alert" class="ui-alert">{{ error }}</p><p v-else class="subtle">请等待课代表开放提交。</p><button v-if="!demo" class="ui-button light" @click="loadProject">重试</button></template></section>
</main></div>
</template>

<style scoped>
.student-identity{display:flex;align-items:center;justify-content:space-between;gap:18px;padding:16px 18px;background:#f7f8fa;border-radius:13px;margin-bottom:22px;text-align:left}
.student-identity>div{min-width:0}.student-identity span{display:block;font-size:11px;color:var(--ui-muted);overflow-wrap:anywhere}.student-identity strong{display:block;font-size:16px;font-weight:600;overflow-wrap:anywhere}.student-identity .ui-text{flex-shrink:0;min-height:44px}.student-identity.success-identity{display:block;text-align:center;margin:22px 0 0}.success-identity strong{margin:3px 0}.student-actions{display:flex;align-items:center;justify-content:center;gap:24px;margin-top:22px}.success-card .student-actions .ui-button{margin-top:0}.student-actions .ui-text{min-height:44px}.switch-help{margin:-12px 0 20px!important}.blocked-switch{display:block;margin:12px auto;min-height:44px}@media(max-width:600px){.student-identity{padding:14px 15px;gap:12px}.student-identity strong{font-size:15px}.student-actions{gap:20px;flex-wrap:wrap}}
</style>
