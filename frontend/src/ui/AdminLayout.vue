<script setup>
import { onMounted, onUnmounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { storageWarning, connection, connect, connectSession, storedCredential, draftStatus, flushDraft } from './store'
import { auth, initializeAuth, restoreSession, logout } from './authClient'
const router = useRouter(), credential = ref(auth.mode === 'legacy' ? storedCredential() : ''), loggingOut = ref(false)
let alive = true
async function start() {
  if (auth.mode === 'unavailable') { try { await initializeAuth() } catch { return } }
  if (auth.mode === 'session') {
    if (connection.ready && auth.status === 'authenticated') return
    if (await restoreSession()) { if (alive) await connectSession() }
    else if (alive && auth.status === 'anonymous') router.replace('/auth/login')
  } else if (!connection.ready && credential.value) await connect(credential.value)
}
async function exit() {
  if (loggingOut.value) return
  loggingOut.value = true
  try { await logout(); auth.error = '' }
  catch { auth.error = '本页已退出，尚未确认服务端会话撤销，请重试退出或关闭浏览器。' }
  finally { loggingOut.value = false; if (alive) router.replace('/auth/login') }
}
watch(() => auth.status, value => { if (alive && auth.mode === 'session' && value === 'anonymous') router.replace('/auth/login') })
onMounted(start)
onUnmounted(() => { alive = false; credential.value = '' })
</script>
<template>
  <div class="product-shell">
    <aside class="product-sidebar">
      <RouterLink to="/admin" class="product-brand"><span class="brand-tile" aria-hidden="true">✓</span><span>收作业助手</span></RouterLink>
      <nav class="product-nav" aria-label="主导航">
        <RouterLink to="/admin" :class="{selected: $route.path === '/admin' || $route.path.includes('/projects')}"><span aria-hidden="true">▦</span>作业项目</RouterLink>
        <RouterLink to="/admin/tables"><span aria-hidden="true">▤</span>收作业表</RouterLink>
        <RouterLink v-if="auth.mode === 'session'" to="/admin/account"><span aria-hidden="true">◎</span>账号设置</RouterLink>
        <span class="coming-nav"><span aria-hidden="true">◷</span>信息收集<small>即将推出</small></span>
      </nav>
      <div class="sidebar-bottom"><span class="avatar">课</span><span>管理员</span></div>
    </aside>
    <div class="product-workspace">
      <div v-if="auth.mode === 'session' && auth.user" class="account-bar"><span>{{ auth.authMethod === 'username' ? auth.user.username : auth.user.email }}</span><button class="ui-text" :disabled="loggingOut" @click="exit">{{ loggingOut ? '正在退出…' : '退出登录' }}</button></div>
      <p v-if="storageWarning" role="alert" class="ui-alert">{{ storageWarning }}</p>
      <main v-if="auth.mode === 'unavailable'" class="product-main share-main"><section class="ui-card"><p class="ui-alert" role="alert">{{ auth.error }}</p><button class="ui-button" @click="start">重试</button></section></main>
      <main v-else-if="!connection.ready && auth.mode === 'session'" class="product-main share-main"><section class="ui-card"><h1>管理作业项目</h1><p v-if="auth.error || connection.error" role="alert" class="ui-alert">{{ auth.error || connection.error }}</p><p v-else class="subtle" role="status">正在确认登录状态…</p><button v-if="auth.status === 'error' || connection.error" class="ui-button" @click="start">重试</button><RouterLink v-if="auth.status === 'anonymous'" class="ui-button" to="/auth/login">登录</RouterLink></section></main>
      <main v-else-if="!connection.ready" class="product-main share-main"><section class="ui-card"><h1>连接管理服务</h1><p v-if="connection.error" role="alert" class="ui-alert">{{ connection.error }}</p><form class="field-stack" @submit.prevent="connect(credential)"><label for="admin-credential">管理员凭证</label><input id="admin-credential" v-model="credential" type="password" autocomplete="current-password" :disabled="connection.loading" required><button class="ui-button" :disabled="connection.loading">{{ connection.loading?'正在连接…':'连接' }}</button></form></section></main>
      <template v-else><p v-if="draftStatus.error" role="alert" class="ui-alert">{{ draftStatus.error }} <button class="ui-text" :disabled="draftStatus.saving" @click="flushDraft().catch(()=>{})">重试保存</button></p><RouterView :key="`${auth.user?.id || 'legacy'}:${$route.path}`" /></template>
    </div>
    <nav v-if="!$route.path.endsWith('/new')" class="mobile-nav" aria-label="手机导航"><RouterLink to="/admin">▦<span>项目</span></RouterLink><RouterLink to="/admin/tables">▤<span>收作业表</span></RouterLink><RouterLink v-if="auth.mode === 'session'" to="/admin/account">◎<span>账号</span></RouterLink><span v-else class="disabled">◷<span>信息收集 · 即将推出</span></span></nav>
  </div>
</template>
<style scoped>
.account-bar{display:flex;justify-content:flex-end;align-items:center;gap:18px;padding:14px 42px;border-bottom:1px solid var(--ui-line);font-size:12px;min-width:0}.account-bar span{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--ui-muted)}.account-bar button{flex-shrink:0;min-height:30px}
@media(max-width:800px){.account-bar{padding:10px 20px;gap:12px;font-size:11px}}
</style>
