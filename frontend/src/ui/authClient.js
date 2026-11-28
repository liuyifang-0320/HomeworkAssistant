import { reactive } from 'vue'
import { configureAdminTransport, invalidateAdminRequests, requestEpoch, assertRequestEpoch, setCsrfToken } from './adminApi'

// Session secrets remain in HttpOnly cookies; CSRF and identity live only in page memory.
export const auth = reactive({ mode: 'legacy', configStatus: 'idle', status: 'idle', user: null, workspace: null,
  authMethod: 'username', emailEnabled: false, registrationEnabled: false, operationsEnabled: false, privacyVersion: '', termsVersion: '', error: '' })
let configJob = null, csrfJob = null, csrfToken = '', channel = null
const clearIdentity = () => { auth.user = null; auth.workspace = null; csrfToken = ''; csrfJob = null; setCsrfToken('') }
function anonymous() { clearIdentity(); auth.status = 'anonymous' }
function clearLegacySecret() {
  try { sessionStorage.removeItem('homework-admin-credential'); localStorage.removeItem('homework-admin-credential') } catch { /* storage is optional */ }
}
function announce() { channel?.postMessage({ type: 'session-changed' }) }
export function resetAuthIdentity() { invalidateAdminRequests(); anonymous() }
export function endAccountSession() { resetAuthIdentity(); announce() }
async function transport(path, options = {}) {
  const current = requestEpoch(), controller = new AbortController(), timer = setTimeout(() => controller.abort(), 20000)
  try {
    const headers = { ...options.headers }
    if (options.method && options.method !== 'GET') {
      headers['X-CSRF-Token'] = await getCsrf(); assertRequestEpoch(current)
    }
    const response = await fetch(`/api/auth${path}`, { ...options, credentials: 'same-origin', cache: 'no-store', signal: controller.signal, headers })
    assertRequestEpoch(current)
    const data = response.status === 204 ? null : await response.json(); assertRequestEpoch(current)
    if (!response.ok) {
      const error = new Error(data?.error?.message || '操作未能完成，请重试。')
      error.status = response.status; error.code = data?.error?.code
      if (error.code === 'csrf_failed') { csrfToken = ''; setCsrfToken('') }
      throw error
    }
    return data
  } catch (error) {
    assertRequestEpoch(current)
    if (error.name === 'AbortError') throw new Error('连接超时，请重试。')
    if (error instanceof TypeError) throw new Error('无法连接服务，请重试。')
    throw error
  } finally { clearTimeout(timer) }
}
export async function initializeAuth() {
  if (auth.configStatus === 'ready') return
  if (configJob) return configJob
  auth.configStatus = 'loading'; auth.error = ''
  configJob = (async () => {
    const controller = new AbortController(), timer = setTimeout(() => controller.abort(), 20000)
    try {
      const response = await fetch('/api/config', { credentials: 'omit', cache: 'no-store', signal: controller.signal })
      if (!response.ok) throw new Error()
      const value = await response.json()
      if (typeof value.auth_enabled !== 'boolean' || typeof value.registration_enabled !== 'boolean') throw new Error()
      if (value.auth_method !== undefined && !['username', 'email'].includes(value.auth_method)) throw new Error()
      auth.mode = value.auth_enabled ? 'session' : 'legacy'
      // 新用户名服务显式声明；缺省字段属于既有邮箱合同，保留其兼容性。
      auth.authMethod = value.auth_method || 'email'; auth.emailEnabled = auth.authMethod === 'email' || value.email_auth_enabled === true || value.email_enabled === true
      auth.registrationEnabled = value.registration_enabled
      auth.operationsEnabled = value.operations_enabled === true
      auth.privacyVersion = value.privacy_version || ''; auth.termsVersion = value.terms_version || ''
      configureAdminTransport(value.auth_enabled, { getCsrf, onUnauthorized: anonymous, onCsrfFailure: () => { csrfToken = ''; csrfJob = null } })
      if (value.auth_enabled) clearLegacySecret()
      clearIdentity(); auth.status = value.auth_enabled ? 'anonymous' : 'idle'; auth.configStatus = 'ready'
      if (value.auth_enabled && typeof BroadcastChannel === 'function' && !channel) {
        channel = new BroadcastChannel('homework-admin-session')
        channel.onmessage = event => {
          if (event.data?.type !== 'session-changed') return
          invalidateAdminRequests(); clearIdentity(); auth.status = 'anonymous'
          window.dispatchEvent(new CustomEvent('homework-session-changed'))
        }
      }
    } catch {
      invalidateAdminRequests(); clearIdentity()
      auth.mode = 'unavailable'; auth.configStatus = 'error'; auth.error = '无法读取登录配置，请重试。'
      throw new Error(auth.error)
    } finally { clearTimeout(timer); configJob = null }
  })()
  return configJob
}
export async function getCsrf() {
  if (csrfToken) return csrfToken
  if (!csrfJob) {
    const job = transport('/csrf').then(value => {
    if (!value?.csrf_token || typeof value.csrf_token !== 'string') throw new Error('无法确认登录状态，请重试。')
    csrfToken = value.csrf_token; setCsrfToken(csrfToken); return csrfToken
    }).finally(() => { if (csrfJob === job) csrfJob = null })
    csrfJob = job
  }
  return csrfJob
}
function acceptSession(value) {
  const identity = auth.authMethod === 'username' ? value?.user?.username : value?.user?.email
  if (!value?.user?.id || typeof identity !== 'string' || !identity || !value.workspace?.id || value.scope !== 'full' || typeof value.csrf_token !== 'string') throw new Error('无法确认登录状态，请重试。')
  auth.user = value.user; auth.workspace = value.workspace; auth.status = 'authenticated'
  csrfToken = value.csrf_token; setCsrfToken(csrfToken)
  return value
}
export async function restoreSession() {
  await initializeAuth()
  if (auth.mode !== 'session') return false
  auth.status = 'loading'; auth.error = ''
  try { acceptSession(await transport('/me')); return true }
  catch (error) {
    if (error.cancelled) throw error
    anonymous()
    if (error.status !== 401) { auth.error = error.message; auth.status = 'error' }
    return false
  }
}
const post = (path, body) => transport(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
function requireActive(isCurrent) {
  if (isCurrent && !isCurrent()) { const error = new Error('页面已改变，请重新操作。'); error.cancelled = true; throw error }
}
export async function login(identity, password, { isCurrent } = {}) {
  invalidateAdminRequests(); clearIdentity()
  const value = await post('/login', { [auth.authMethod === 'username' ? 'username' : 'email']: identity, password })
  requireActive(isCurrent)
  invalidateAdminRequests(); acceptSession(value); clearLegacySecret(); announce()
}
export async function logout() {
  let failure
  try { await post('/logout', {}) } catch (error) { if (error.status !== 401) failure = error }
  finally { resetAuthIdentity(); announce() }
  if (failure) throw failure
}
export const registerEmail = email => post('/register', { email, privacy_version: auth.privacyVersion, terms_version: auth.termsVersion })
export const resendVerification = email => post('/verification/resend', { email })
export const verifyEmail = (token, password) => post('/verify-email', { token, new_password: password, privacy_version: auth.privacyVersion, terms_version: auth.termsVersion })
export const forgotPassword = email => post('/password/forgot', { email })
function recoveryResult(value) {
  if (typeof value?.recovery_code !== 'string' || !/^[A-Za-z0-9_-]{43}$/.test(value.recovery_code)) throw new Error('恢复码未能确认，请在账号设置中重新生成。')
  return value
}
export async function registerUsername(username, password, confirmation, { isCurrent } = {}) {
  invalidateAdminRequests(); clearIdentity()
  const value = recoveryResult(await post('/register', { username, password, confirm_password: confirmation,
    privacy_version: auth.privacyVersion, terms_version: auth.termsVersion }))
  requireActive(isCurrent)
  invalidateAdminRequests(); acceptSession(value); clearLegacySecret(); announce()
  return value
}
export async function recoverWithCode(username, recoveryCode, password, confirmation) {
  const value = recoveryResult(await post('/recovery/reset', { username, recovery_code: recoveryCode,
    new_password: password, confirm_password: confirmation }))
  resetAuthIdentity(); announce()
  return value
}
export async function resetPassword(token, password) {
  await post('/password/reset', { token, new_password: password }); resetAuthIdentity(); announce()
}
async function accountAuth(path, options) {
  try { return await transport(path, options) }
  catch (error) {
    if (error.status === 401 && error.code !== 'invalid_credentials') endAccountSession()
    throw error
  }
}
const accountPost = (path, body) => accountAuth(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
export const listSessions = () => accountAuth('/sessions')
export async function revokeSession(id, current = false) {
  await accountAuth(`/sessions/${encodeURIComponent(id)}`, { method: 'DELETE' })
  if (current) endAccountSession()
}
export const reauthenticate = password => accountPost('/reauthenticate', { password })
export const rotateRecoveryCode = async password => recoveryResult(await accountPost('/recovery/rotate', { password }))
export async function logoutAll() { await accountPost('/logout-all', {}); endAccountSession() }
export async function changePassword(currentPassword, newPassword) {
  await accountPost('/password/change', { current_password: currentPassword, new_password: newPassword }); endAccountSession()
}
