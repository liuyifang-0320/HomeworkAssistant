<script setup>
import { computed, onUnmounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import RecoveryCodePanel from './RecoveryCodePanel.vue'
import { auth, initializeAuth, login, registerUsername, recoverWithCode } from './authClient'
import { connectSession } from './store'
import { onAdminReset } from './adminApi'

const route = useRoute(), router = useRouter()
const username = ref(''), password = ref(''), confirmation = ref(''), inputRecoveryCode = ref('')
const shownRecoveryCode = ref(''), recoveryUsername = ref(''), recoveryPurpose = ref(''), busy = ref(false), error = ref('')
const page = computed(() => route.path.split('/').pop())
const resetting = computed(() => ['forgot-password', 'reset-password'].includes(page.value))
const settingPassword = computed(() => page.value === 'register' || resetting.value)
const unsupported = computed(() => !['login', 'register', 'forgot-password', 'reset-password'].includes(page.value))
const title = computed(() => shownRecoveryCode.value ? (recoveryPurpose.value === 'register' ? '账号已创建' : '密码已重置') : resetting.value ? '找回密码' : page.value === 'register' ? '创建管理员账号' : '登录')
let alive = true, version = 0
function clearSecrets() { password.value = ''; confirmation.value = ''; inputRecoveryCode.value = ''; shownRecoveryCode.value = ''; recoveryUsername.value = ''; recoveryPurpose.value = '' }
const stopReset = onAdminReset(clearSecrets)
watch(() => auth.user?.id, (next, previous) => { if (previous !== next) clearSecrets() })
async function setup() {
  const current = ++version
  username.value = ''; clearSecrets(); busy.value = false; error.value = ''
  // Recovery codes are typed or returned in memory, never accepted from a URL.
  if (route.hash || Object.keys(route.query).length) router.replace({ path: route.path, hash: '', query: {} })
  try { await initializeAuth() } catch (e) { if (alive && current === version) error.value = e.message }
}
watch(() => route.path, setup, { immediate: true })
function passwordError() {
  const length = [...password.value].length
  if (length < 15 || length > 128 || new TextEncoder().encode(password.value).length > 512) return '密码需为 15–128 个字符。'
  if (password.value !== confirmation.value) return '两次输入的密码不一致。'
  return ''
}
async function submit() {
  if (busy.value) return
  error.value = settingPassword.value ? passwordError() : ''
  if (error.value) return
  const current = version, selected = page.value, identity = username.value
  busy.value = true
  try {
    if (selected === 'login') {
      await login(identity, password.value, { isCurrent: () => alive && current === version })
      if (!alive || current !== version) return
      await connectSession()
      if (alive && current === version) await router.replace('/admin')
    } else if (selected === 'register') {
      const value = await registerUsername(identity, password.value, confirmation.value, { isCurrent: () => alive && current === version })
      if (!alive || current !== version || auth.user?.id !== value.user.id) return
      recoveryUsername.value = value.user.username; recoveryPurpose.value = 'register'; shownRecoveryCode.value = value.recovery_code
    } else if (resetting.value) {
      const value = await recoverWithCode(identity, inputRecoveryCode.value, password.value, confirmation.value)
      if (!alive || current !== version || auth.status === 'authenticated') return
      recoveryUsername.value = identity; recoveryPurpose.value = 'reset'; shownRecoveryCode.value = value.recovery_code
    }
  } catch (e) { if (alive && current === version && !e.cancelled) error.value = e.message }
  finally { if (alive && current === version) { password.value = ''; confirmation.value = ''; inputRecoveryCode.value = ''; busy.value = false } }
}
async function finishRecovery() {
  if (busy.value) return
  const current = version, purpose = recoveryPurpose.value
  busy.value = true; error.value = ''
  try {
    if (purpose === 'register') {
      await connectSession()
      if (alive && current === version && auth.status === 'authenticated') await router.replace('/admin')
    } else { clearSecrets(); await router.replace('/auth/login') }
  } catch (e) { if (alive && current === version && !e.cancelled) error.value = e.message }
  finally { if (alive && current === version) busy.value = false }
}
onUnmounted(() => { alive = false; version++; clearSecrets(); username.value = ''; stopReset() })
</script>
<template>
  <div class="student-page auth-page">
    <header class="student-header"><span v-if="shownRecoveryCode" class="product-brand"><span class="brand-tile" aria-hidden="true">✓</span><span>收作业助手</span></span><RouterLink v-else class="product-brand" to="/admin"><span class="brand-tile" aria-hidden="true">✓</span><span>收作业助手</span></RouterLink></header>
    <main class="auth-main"><section class="ui-card auth-card" :aria-busy="busy || auth.configStatus === 'loading'" aria-labelledby="auth-title">
      <h1 id="auth-title">{{ title }}</h1>
      <p v-if="auth.configStatus === 'loading'" class="subtle" role="status">正在读取登录配置…</p>
      <template v-else-if="auth.mode === 'unavailable'"><p class="ui-alert" role="alert">{{ auth.error }}</p><button class="ui-button" @click="setup">重试</button></template>
      <template v-else-if="auth.mode === 'legacy'"><p class="subtle">当前服务使用管理员凭证连接。</p><RouterLink class="ui-button" to="/admin">连接管理服务</RouterLink></template>
      <template v-else-if="page === 'register' && !auth.registrationEnabled"><p class="subtle" role="status">当前未开放注册。</p><RouterLink class="ui-button" to="/auth/login">返回登录</RouterLink></template>
      <template v-else-if="unsupported"><p class="subtle">请使用用户名与恢复码找回账号。</p><RouterLink class="ui-button" to="/auth/login">返回登录</RouterLink></template>
      <template v-else>
        <p v-if="error || auth.error" class="ui-alert" role="alert">{{ error || auth.error }}</p>
        <RecoveryCodePanel v-if="shownRecoveryCode" :code="shownRecoveryCode" :username="recoveryUsername" :busy="busy" :action-label="recoveryPurpose === 'register' ? '进入项目' : '返回登录'" @confirm="finishRecovery" />
        <form v-else class="field-stack auth-form" @submit.prevent="submit">
          <label for="auth-username">用户名</label><input id="auth-username" v-model="username" autocomplete="username" autocapitalize="none" spellcheck="false" :disabled="busy" minlength="3" maxlength="32" required>
          <template v-if="page === 'register'"><p class="field-help">3–32 个字符，可用汉字、字母、数字、下划线和短横线。</p></template>
          <template v-if="resetting"><label for="auth-recovery-code">账号恢复码</label><input id="auth-recovery-code" v-model="inputRecoveryCode" autocomplete="off" autocapitalize="none" spellcheck="false" :disabled="busy" maxlength="128" required><p class="field-help">恢复码遗失后无法自动找回。</p></template>
          <label for="auth-password">{{ settingPassword ? '设置新密码' : '密码' }}</label><input id="auth-password" v-model="password" type="password" :autocomplete="settingPassword ? 'new-password' : 'current-password'" :disabled="busy" required><p v-if="settingPassword" class="field-help">15–128 个字符，可使用空格。</p>
          <template v-if="settingPassword"><label for="auth-confirmation">再次输入密码</label><input id="auth-confirmation" v-model="confirmation" type="password" autocomplete="new-password" :disabled="busy" required></template>
          <details v-if="page === 'register'" class="privacy-note"><summary>隐私说明</summary><p>系统保存用户名和密码、恢复码的安全摘要。作业项目可能处理学生姓名、学号及提交文件。请仅上传你有权处理的资料。</p><p>你可以在账号设置中导出数据并申请注销。注销后账号无法访问，已存数据会继续保留。</p><p>请向部署者确认联系渠道和数据保留期限。本机演示请使用虚构资料。</p></details>
          <button class="ui-button" :disabled="busy">{{ busy ? '正在处理…' : page === 'register' ? '创建账号' : resetting ? '重置密码' : '登录' }}</button>
        </form>
        <div v-if="!shownRecoveryCode" class="auth-links"><template v-if="page === 'login'"><RouterLink to="/auth/forgot-password">忘记密码</RouterLink><RouterLink v-if="auth.registrationEnabled" to="/auth/register">创建账号</RouterLink></template><RouterLink v-else to="/auth/login">返回登录</RouterLink></div>
      </template>
    </section></main>
  </div>
</template>
<style scoped>
.auth-page{min-height:100dvh;display:flex;flex-direction:column}.auth-main{width:100%;max-width:510px;padding:55px 24px 30px;margin:0 auto;flex:1}.auth-card{padding:36px;min-width:0}.auth-card h1{font-size:28px;margin:0 0 27px}.auth-form{gap:10px}.auth-form input{min-width:0;width:100%}.auth-form .ui-button{margin-top:16px;width:100%}.auth-links{display:flex;justify-content:space-between;gap:18px;margin-top:24px;font-size:12px}.auth-card .ui-alert,.auth-card .ui-notice{margin-top:15px}.auth-card a:focus-visible,.auth-card button:focus-visible,.privacy-note summary:focus-visible{outline:3px solid #80baff;outline-offset:3px}.privacy-note{margin-top:12px;font-size:11px;color:var(--ui-muted);line-height:1.8}.privacy-note summary{cursor:pointer}.privacy-note p{font-size:11px;margin:10px 0 0}
@media(max-width:600px){.auth-main{padding:30px 16px 20px}.auth-card{padding:29px 24px}.auth-card h1{font-size:25px}.auth-links{margin-top:23px}}
</style>
