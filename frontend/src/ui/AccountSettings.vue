<script setup>
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import StorageOverview from './StorageOverview.vue'
import RecoveryCodePanel from './RecoveryCodePanel.vue'
import { auth, changePassword, endAccountSession, listSessions, logoutAll, reauthenticate, revokeSession, rotateRecoveryCode } from './authClient'
import { accountSummary, confirmAccountClosure, createAccountExport, downloadAccountExport, getAccountExport, requestAccountClosure } from './accountApi'
import { onAdminReset, requestEpoch } from './adminApi'

const router = useRouter(), summary = ref(null), sessions = ref([]), error = ref(''), notice = ref(''), busy = ref(''), loading = ref(false)
const currentPassword = ref(''), newPassword = ref(''), passwordConfirmation = ref(''), allDevicesPassword = ref('')
const recoveryPassword = ref(''), recoveryCode = ref('')
const exportJob = ref(null), refreshingExport = ref(false), closure = ref(null), closurePassword = ref(''), closureConfirmation = ref('')
const exportActive = computed(() => ['queued', 'running', 'processing'].includes(exportJob.value?.status))
const exportStatus = computed(() => ({ queued: '等待导出', running: '正在导出', processing: '正在导出', ready: '导出已就绪', failed: '导出未能完成，请重新申请。', expired: '导出已过期，请重新申请。', cancelled: '导出已取消。' })[exportJob.value?.status] || '')
let alive = true, version = 0, pollTimer = null
const current = (account, revision) => alive && account === requestEpoch() && revision === version
function clearPasswords() { currentPassword.value = ''; newPassword.value = ''; passwordConfirmation.value = ''; allDevicesPassword.value = ''; closurePassword.value = ''; recoveryPassword.value = '' }
function clear() {
  version++; clearTimeout(pollTimer); pollTimer = null; summary.value = null; sessions.value = []; exportJob.value = null; closure.value = null
  clearPasswords(); recoveryCode.value = ''; closureConfirmation.value = ''; error.value = ''; notice.value = ''; busy.value = ''; loading.value = false; refreshingExport.value = false
}
const stopReset = onAdminReset(clear)
const asOf = value => new Date(typeof value === 'number' ? value * 1000 : value).toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false })
async function loadSessions() {
  const value = await listSessions()
  if (!Array.isArray(value) || !value.every(item => item && typeof item.id === 'string' && typeof item.current === 'boolean' && typeof item.device_label === 'string' && Number.isFinite(item.created_at) && Number.isFinite(item.last_seen_at))) throw new Error('会话列表未能确认，请重试。')
  return value
}
async function load() {
  if (loading.value || auth.mode !== 'session' || auth.status !== 'authenticated') return
  const account = requestEpoch(), revision = version
  loading.value = true; error.value = ''
  const results = await Promise.allSettled([loadSessions(), auth.operationsEnabled ? accountSummary() : Promise.resolve(null)])
  if (!current(account, revision)) return
  for (let index = 0; index < results.length; index++) {
    const result = results[index]
    if (result.status === 'rejected') { if (!result.reason.cancelled) error.value = result.reason.message; continue }
    if (index === 0) sessions.value = result.value
    else if (result.value) {
      const identityKey = auth.authMethod === 'username' ? 'username' : 'email'
      if (result.value[identityKey] !== auth.user?.[identityKey] || result.value.workspace_id !== auth.workspace?.id) { error.value = '账号信息未能确认，请重新登录。'; continue }
      summary.value = result.value
    }
  }
  loading.value = false
}
async function action(key, work, done) {
  if (busy.value) return
  const account = requestEpoch(), revision = version
  busy.value = key; error.value = ''; notice.value = ''
  try { const value = await work(); if (current(account, revision)) await done?.(value) }
  catch (e) { if (current(account, revision) && !e.cancelled) error.value = e.message }
  finally { if (current(account, revision)) { busy.value = ''; clearPasswords() } }
}
function passwordError() {
  const length = [...newPassword.value].length
  if (length < 15 || length > 128 || new TextEncoder().encode(newPassword.value).length > 512) return '密码需为 15–128 个字符。'
  if (newPassword.value !== passwordConfirmation.value) return '两次输入的密码不一致。'
  return ''
}
async function updatePassword() {
  error.value = passwordError()
  if (error.value) return
  await action('password', async () => { await changePassword(currentPassword.value, newPassword.value); if (alive) await router.replace('/auth/login') })
}
async function exitAll() {
  await action('logout-all', async () => {
    await reauthenticate(allDevicesPassword.value)
    await logoutAll()
    if (alive) await router.replace('/auth/login')
  })
}
const regenerateRecovery = () => action('recovery', () => rotateRecoveryCode(recoveryPassword.value), value => { recoveryCode.value = value.recovery_code })
async function revoke(item) {
  await action(`revoke:${item.id}`, async () => {
    await revokeSession(item.id, item.current)
    if (item.current) { if (alive) await router.replace('/auth/login'); return null }
    return loadSessions()
  }, value => { if (value) { sessions.value = value; notice.value = '该会话已退出。' } })
}
function schedulePoll() {
  clearTimeout(pollTimer)
  if (alive && exportActive.value) pollTimer = setTimeout(refreshExport, 1200)
}
async function refreshExport() {
  if (!exportJob.value || !alive || refreshingExport.value) return
  if (busy.value) { schedulePoll(); return }
  const account = requestEpoch(), revision = version, id = exportJob.value.id
  refreshingExport.value = true
  try {
    const value = await getAccountExport(id)
    if (current(account, revision) && exportJob.value?.id === id) { exportJob.value = value; schedulePoll() }
  } catch (e) { if (current(account, revision) && !e.cancelled) error.value = e.message }
  finally { if (current(account, revision)) refreshingExport.value = false }
}
const beginExport = () => action('export', createAccountExport, value => { exportJob.value = value; schedulePoll() })
async function saveExport() {
  if (!exportJob.value || exportJob.value.status !== 'ready') return
  const receipt = exportJob.value
  await action('download', () => downloadAccountExport(receipt), blob => {
    const url = URL.createObjectURL(blob), anchor = document.createElement('a')
    anchor.href = url; anchor.download = receipt.filename; document.body.appendChild(anchor)
    try { anchor.click(); notice.value = '已开始下载，请在浏览器下载列表中查看。' }
    finally { anchor.remove(); setTimeout(() => URL.revokeObjectURL(url), 1000) }
  })
}
const beginClosure = () => action('closure-request', requestAccountClosure, value => { closure.value = value; closurePassword.value = ''; closureConfirmation.value = '' })
function cancelClosure() { closure.value = null; closurePassword.value = ''; closureConfirmation.value = '' }
async function freezeAccount() {
  if (!closure.value || closureConfirmation.value !== closure.value.confirmation) { error.value = '请完整输入“注销并冻结”。'; return }
  await action('closure-confirm', async () => {
    await confirmAccountClosure(closure.value.request_id, closurePassword.value, closureConfirmation.value)
    endAccountSession()
    if (alive) await router.replace('/auth/login')
  })
}
onMounted(load)
onUnmounted(() => { alive = false; clear(); stopReset() })
</script>
<template>
  <main class="product-main account-main">
    <header class="page-heading"><div><h1>账号设置</h1></div><button v-if="auth.mode === 'session'" class="ui-text" :disabled="loading || !!busy" @click="load">{{ loading ? '正在读取…' : '刷新' }}</button></header>
    <template v-if="auth.mode === 'session' && auth.status === 'authenticated'">
      <p v-if="error" role="alert" class="ui-alert">{{ error }}</p><p v-if="notice" role="status" class="ui-notice">{{ notice }}</p>
      <section class="ui-card account-card" aria-labelledby="identity-title"><h2 id="identity-title">管理员账号</h2><dl class="identity"><div><dt>{{ auth.authMethod === 'username' ? '用户名' : '邮箱' }}</dt><dd>{{ auth.authMethod === 'username' ? auth.user?.username : auth.user?.email }}</dd></div><div><dt>状态</dt><dd>{{ auth.authMethod === 'username' ? '正常' : '邮箱已验证' }}</dd></div></dl></section>
      <StorageOverview />
      <div class="account-grid">
        <section class="ui-card account-card" aria-labelledby="password-title"><h2 id="password-title">修改密码</h2><form class="field-stack" @submit.prevent="updatePassword"><label for="account-current-password">当前密码</label><input id="account-current-password" v-model="currentPassword" type="password" autocomplete="current-password" :disabled="!!busy" required><label for="account-new-password">新密码</label><input id="account-new-password" v-model="newPassword" type="password" autocomplete="new-password" :disabled="!!busy" required><p class="field-help">15–128 个字符，可使用空格。</p><label for="account-password-confirmation">再次输入新密码</label><input id="account-password-confirmation" v-model="passwordConfirmation" type="password" autocomplete="new-password" :disabled="!!busy" required><p class="field-help">修改成功后，所有设备需重新登录。</p><button class="ui-button" :disabled="!!busy">{{ busy === 'password' ? '正在修改…' : '修改密码' }}</button></form></section>
        <section class="ui-card account-card" aria-labelledby="all-devices-title"><h2 id="all-devices-title">退出所有设备</h2><form class="field-stack" @submit.prevent="exitAll"><label for="account-all-password">确认当前密码</label><input id="account-all-password" v-model="allDevicesPassword" type="password" autocomplete="current-password" :disabled="!!busy" required><p class="field-help">包括当前设备，确认后需重新登录。</p><button class="ui-button light" :disabled="!!busy">{{ busy === 'logout-all' ? '正在退出…' : '退出所有设备' }}</button></form></section>
      </div>
      <section v-if="auth.authMethod === 'username'" class="ui-card account-card" aria-labelledby="recovery-settings-title"><h2 id="recovery-settings-title">账号恢复码</h2><RecoveryCodePanel v-if="recoveryCode" :code="recoveryCode" :username="auth.user?.username" @confirm="recoveryCode = ''" /><form v-else class="field-stack recovery-settings" @submit.prevent="regenerateRecovery"><p class="field-help">新码生成后旧码立即失效。恢复码遗失后无法自动找回。</p><label for="account-recovery-password">确认当前密码</label><input id="account-recovery-password" v-model="recoveryPassword" type="password" autocomplete="current-password" :disabled="!!busy" required><button class="ui-button light" :disabled="!!busy">{{ busy === 'recovery' ? '正在生成…' : '重新生成恢复码' }}</button></form></section>
      <section class="ui-card account-card" aria-labelledby="sessions-title"><h2 id="sessions-title">登录设备</h2><p v-if="loading && !sessions.length" class="subtle" role="status">正在读取会话…</p><ul class="session-list"><li v-for="item in sessions" :key="item.id"><div><strong>{{ item.device_label || '浏览器会话' }}</strong><span v-if="item.current" class="ui-badge">当前设备</span><p>登录于 {{ asOf(item.created_at) }}<br>最近使用 {{ asOf(item.last_seen_at) }}</p></div><button class="ui-text" :disabled="!!busy" @click="revoke(item)">{{ busy === `revoke:${item.id}` ? '正在退出…' : '退出此设备' }}</button></li></ul></section>
      <template v-if="auth.operationsEnabled">
        <section class="ui-card account-card" aria-labelledby="data-title"><h2 id="data-title">导出我的数据</h2><p class="subtle">包含本账号的课程、项目、作业和受管文件。下载包可能含学生资料，请妥善保存。</p><div class="account-actions"><button class="ui-button light" :disabled="!!busy || exportActive || !summary" @click="beginExport">{{ busy === 'export' ? '正在申请…' : '申请数据导出' }}</button><button v-if="exportJob && exportActive" class="ui-text" :disabled="!!busy || refreshingExport" @click="refreshExport">刷新状态</button><button v-if="exportJob?.status === 'ready'" class="ui-button" :disabled="!!busy" @click="saveExport">{{ busy === 'download' ? '正在校验下载…' : '下载数据 ZIP' }}</button></div><p v-if="exportJob" role="status" class="export-status">{{ exportStatus }}<template v-if="exportJob.status === 'ready' && exportJob.expires_at"> · 可下载至 {{ asOf(exportJob.expires_at) }}</template></p></section>
        <section class="ui-card account-card closure-card" aria-labelledby="closure-title"><h2 id="closure-title">注销账号</h2><p v-if="!closure" class="closure-warning">确认后立即冻结账号与学生提交链接，所有设备退出。数据与备份仍保留；实际删除期限待批准。</p><button v-if="!closure" class="ui-button danger-button" :disabled="!!busy || !summary" @click="beginClosure">{{ busy === 'closure-request' ? '正在申请…' : '申请注销' }}</button><form v-else class="field-stack closure-form" @submit.prevent="freezeAccount"><p class="closure-warning">{{ closure.retention_policy.message }}</p><label for="account-closure-password">再次验证当前密码</label><input id="account-closure-password" v-model="closurePassword" type="password" autocomplete="current-password" :disabled="!!busy" required><label for="account-closure-confirmation">输入“注销并冻结”确认</label><input id="account-closure-confirmation" v-model="closureConfirmation" autocomplete="off" :disabled="!!busy" required><div class="account-actions"><button class="ui-button danger-button" :disabled="!!busy || closureConfirmation !== closure.confirmation">{{ busy === 'closure-confirm' ? '正在冻结…' : '确认注销并冻结' }}</button><button type="button" class="ui-text" :disabled="!!busy" @click="cancelClosure">取消</button></div></form></section>
      </template>
    </template>
    <p v-else class="subtle">请使用管理员账号登录。</p>
  </main>
</template>
<style scoped>
.account-main{max-width:1150px}.account-card{padding:28px;margin-bottom:24px;min-width:0}.account-card h2{font-size:18px;margin-bottom:20px}.identity{margin:0;display:flex;gap:25px 70px;flex-wrap:wrap}.identity dt{font-size:12px;color:var(--ui-muted)}.identity dd{margin:5px 0 0;overflow-wrap:anywhere}.account-main :deep(.storage-overview){margin:0 0 24px;padding:28px}.account-grid{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:24px}.account-grid .account-card{margin:0 0 24px}.field-stack{gap:9px}.field-stack input{min-width:0;width:100%}.field-stack .ui-button{margin-top:10px}.session-list{margin:0;padding:0;list-style:none}.session-list li{display:flex;align-items:center;justify-content:space-between;gap:20px;padding:18px 0;border-top:1px solid var(--ui-line)}.session-list li>div{min-width:0}.session-list strong{font-size:13px;overflow-wrap:anywhere;font-weight:500}.session-list .ui-badge{margin-left:10px;font-size:10px}.session-list p{font-size:11px;color:var(--ui-muted);margin:8px 0 0}.session-list .ui-text{min-height:44px;flex-shrink:0}.account-actions{display:flex;align-items:center;gap:18px;flex-wrap:wrap;margin-top:18px}.export-status{margin:17px 0 0!important;font-size:13px;color:var(--ui-muted)}.closure-warning{font-size:13px;line-height:1.8;color:#9e352e}.danger-button{background:#c64036}.danger-button:hover{background:#b53028}.closure-form{max-width:490px;margin-top:20px}.account-card :focus-visible{outline:3px solid #80baff;outline-offset:3px}
@media(max-width:800px){.account-card{padding:23px 20px;margin-bottom:18px}.account-grid{grid-template-columns:minmax(0,1fr);gap:0}.account-grid .account-card{margin-bottom:18px}.account-main :deep(.storage-overview){padding:23px 20px;margin-bottom:18px}.account-card h2{font-size:17px}.account-actions{gap:14px}.account-main .page-heading{gap:15px}.session-list li{gap:12px}.identity{gap:18px}.account-main .ui-button{white-space:normal;text-align:center}.closure-form{max-width:none}}
</style>
