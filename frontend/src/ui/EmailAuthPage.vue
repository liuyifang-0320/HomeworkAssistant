<script setup>
import { computed, ref, watch, onUnmounted } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { auth, initializeAuth, login, registerEmail, resendVerification, verifyEmail, forgotPassword, resetPassword } from './authClient'
import { connectSession } from './store'
import { consumeAuthLink } from './authLink'
const route = useRoute(), router = useRouter()
const email = ref(''), password = ref(''), confirmation = ref(''), consent = ref(false), busy = ref(false), error = ref(''), notice = ref(''), completed = ref(false)
const page = computed(() => route.path.split('/').pop()), token = ref('')
const title = computed(() => ({ login: '登录', register: '创建管理员账号', 'verify-email': '验证邮箱', 'forgot-password': '找回密码', 'reset-password': '重置密码' })[page.value] || '登录')
const isPasswordSetup = computed(() => ['verify-email', 'reset-password'].includes(page.value))
const registrationPage = computed(() => ['register', 'verify-email'].includes(page.value))
let alive = true, version = 0, previousPath = ''
async function setup() {
  const current = ++version
  email.value = ''; password.value = ''; confirmation.value = ''; consent.value = false; error.value = ''; notice.value = ''; completed.value = false; busy.value = false
  if (route.path !== previousPath || route.hash) token.value = isPasswordSetup.value ? consumeAuthLink(route.path, route.hash) : ''
  previousPath = route.path
  // GET only displays a form. The token is consumed by the server after explicit submit.
  if (route.hash) router.replace({ path: route.path, hash: '', query: {} })
  try { await initializeAuth() } catch (e) { if (alive && current === version) error.value = e.message }
}
watch(() => route.path, setup, { immediate: true })
function passwordError() {
  const length = [...password.value].length
  if (length < 15 || length > 128 || new TextEncoder().encode(password.value).length > 512) return '密码需为 15–128 个字符。'
  if (password.value !== confirmation.value) return '两次输入的密码不一致。'
  return ''
}
async function submit(resend = false) {
  if (busy.value) return
  error.value = ''; notice.value = ''
  if (isPasswordSetup.value && !resend) {
    error.value = passwordError()
    if (error.value) return
  }
  if (registrationPage.value && !resend && !consent.value) { error.value = '请确认邮箱归你本人，并同意用于管理本地测试账号。'; return }
  const current = version, selected = page.value
  busy.value = true
  try {
    if (selected === 'login') {
      await login(email.value, password.value)
      password.value = ''
      if (!alive || current !== version) return
      await connectSession()
      if (alive && current === version) await router.replace('/admin')
    } else if (selected === 'register') {
      const result = await (resend ? resendVerification(email.value) : registerEmail(email.value))
      if (alive && current === version) { notice.value = result.message; completed.value = true }
    } else if (selected === 'forgot-password') {
      const result = await forgotPassword(email.value)
      if (alive && current === version) { notice.value = result.message; completed.value = true }
    } else if (selected === 'verify-email') {
      await verifyEmail(token.value, password.value)
      if (alive && current === version) { token.value = ''; completed.value = true; notice.value = '邮箱已验证，请登录。' }
    } else if (selected === 'reset-password') {
      await resetPassword(token.value, password.value)
      if (alive && current === version) { token.value = ''; completed.value = true; notice.value = '密码已重置，请重新登录。' }
    }
  } catch (e) {
    if (alive && current === version && !e.cancelled) error.value = e.message
  } finally {
    if (alive && current === version) {
      password.value = ''; confirmation.value = ''; busy.value = false
    }
  }
}
onUnmounted(() => { alive = false; version++; token.value = ''; password.value = ''; confirmation.value = ''; email.value = '' })
</script>
<template>
  <div class="student-page auth-page">
    <header class="student-header"><RouterLink class="product-brand" to="/admin"><span class="brand-tile" aria-hidden="true">✓</span><span>收作业助手</span></RouterLink></header>
    <main class="auth-main">
      <section class="ui-card auth-card" :aria-busy="busy || auth.configStatus === 'loading'" aria-labelledby="auth-title">
        <h1 id="auth-title">{{ title }}</h1>
        <p v-if="auth.configStatus === 'loading'" class="subtle" role="status">正在读取登录配置…</p>
        <template v-else-if="auth.mode === 'unavailable'"><p class="ui-alert" role="alert">{{ auth.error }}</p><button class="ui-button" @click="setup">重试</button></template>
        <template v-else-if="auth.mode === 'legacy'"><p class="subtle">当前服务使用管理员凭证连接。</p><RouterLink class="ui-button" to="/admin">连接管理服务</RouterLink></template>
        <template v-else-if="registrationPage && !auth.registrationEnabled"><p class="subtle" role="status">当前未开放注册。</p><RouterLink class="ui-button" to="/auth/login">返回登录</RouterLink></template>
        <template v-else-if="isPasswordSetup && !token && !completed"><p class="ui-alert" role="alert">链接无效或已失效，请重新申请邮件。</p><RouterLink class="ui-button" :to="page === 'verify-email' ? '/auth/register' : '/auth/forgot-password'">重新申请</RouterLink></template>
        <template v-else>
          <p v-if="notice" class="ui-notice" role="status">{{ notice }}</p>
          <p v-if="error || auth.error" class="ui-alert" role="alert">{{ error || auth.error }}</p>
          <form v-if="!completed || page === 'register' || page === 'forgot-password'" class="field-stack auth-form" @submit.prevent="submit()">
            <template v-if="!isPasswordSetup"><label for="auth-email">邮箱</label><input id="auth-email" v-model="email" type="email" autocomplete="username" inputmode="email" maxlength="254" :disabled="busy" required></template>
            <template v-if="page === 'login' || isPasswordSetup"><label for="auth-password">{{ isPasswordSetup ? '设置新密码' : '密码' }}</label><input id="auth-password" v-model="password" type="password" :autocomplete="isPasswordSetup ? 'new-password' : 'current-password'" :disabled="busy" required><p v-if="isPasswordSetup" class="field-help">15–128 个字符，可使用空格。</p></template>
            <template v-if="isPasswordSetup"><label for="auth-confirmation">再次输入密码</label><input id="auth-confirmation" v-model="confirmation" type="password" autocomplete="new-password" :disabled="busy" required></template>
            <label v-if="registrationPage" class="check-row auth-consent"><input v-model="consent" type="checkbox" :disabled="busy" required>我确认邮箱归本人所有，同意用于管理本地测试账号。</label>
            <button class="ui-button" :disabled="busy">{{ busy ? '正在处理…' : ({ login:'登录', register:'发送验证邮件', 'verify-email':'验证并设置密码', 'forgot-password':'发送重置邮件', 'reset-password':'重置密码' })[page] }}</button>
            <button v-if="page === 'register' && completed" type="button" class="ui-text" :disabled="busy" @click="submit(true)">重新发送验证邮件</button>
          </form>
          <div class="auth-links"><template v-if="page === 'login'"><RouterLink to="/auth/forgot-password">忘记密码</RouterLink><RouterLink v-if="auth.registrationEnabled" to="/auth/register">创建账号</RouterLink></template><RouterLink v-else to="/auth/login">返回登录</RouterLink></div>
        </template>
      </section>
    </main>
  </div>
</template>
<style scoped>
.auth-page{min-height:100dvh;display:flex;flex-direction:column}.auth-main{width:100%;max-width:490px;padding:55px 24px 30px;margin:0 auto;flex:1}.auth-card{padding:36px;min-width:0}.auth-card h1{font-size:28px;margin:0 0 27px}.auth-form{gap:10px}.auth-form .ui-button{margin-top:16px;width:100%}.auth-links{display:flex;justify-content:space-between;gap:18px;margin-top:24px;font-size:12px}.auth-consent{margin-top:15px!important;font-size:11px!important;align-items:flex-start!important;line-height:1.8}.auth-consent input{width:16px;height:16px;flex-shrink:0;margin-top:3px;accent-color:var(--ui-blue)}.auth-card .ui-alert,.auth-card .ui-notice{margin-top:15px}.auth-card a:focus-visible,.auth-card button:focus-visible{outline:3px solid #80baff;outline-offset:3px}
@media(max-width:600px){.auth-main{padding:30px 16px 20px}.auth-card{padding:29px 24px}.auth-card h1{font-size:25px}.auth-links{margin-top:23px}}
</style>
