let credential = '', mode = 'legacy', csrfToken = '', csrfProvider = null, epoch = 0
const pending = new Set(), resetListeners = new Set()
let unauthorized = null, csrfFailure = null
export const requestEpoch = () => epoch
export function assertRequestEpoch(value) {
  if (value !== epoch) { const error = new Error('登录状态已改变，请重新操作。'); error.cancelled = true; throw error }
}
export function onAdminReset(listener) { resetListeners.add(listener); return () => resetListeners.delete(listener) }
export function invalidateAdminRequests() {
  epoch++; for (const controller of pending) controller.abort(); pending.clear()
  for (const listener of resetListeners) listener()
}
export function configureAdminTransport(session, { getCsrf, onUnauthorized, onCsrfFailure } = {}) {
  invalidateAdminRequests(); mode = session ? 'session' : 'legacy'; credential = ''; csrfToken = ''
  csrfProvider = getCsrf || null; unauthorized = onUnauthorized || null; csrfFailure = onCsrfFailure || null
}
export const usesSession = () => mode === 'session'
export function setCsrfToken(value) { csrfToken = typeof value === 'string' ? value : '' }
export function setCredential(value) { credential = value.trim() }
async function scopedRequest(prefix, path, options = {}) {
  const current = epoch, controller = new AbortController()
  pending.add(controller)
  const timer = setTimeout(() => controller.abort(), 20000)
  try {
    const headers = { ...(mode === 'legacy' && credential ? { Authorization: `Bearer ${credential}` } : {}), ...options.headers }
    if (mode === 'session' && !['GET', 'HEAD', 'OPTIONS'].includes((options.method || 'GET').toUpperCase())) {
      if (!csrfToken && csrfProvider) csrfToken = await csrfProvider()
      assertRequestEpoch(current)
      if (!csrfToken) throw new Error('无法确认登录状态，请重新登录。')
      headers['X-CSRF-Token'] = csrfToken
    }
    const response = await fetch(`${prefix}${path}`, {
      ...options, signal: controller.signal, credentials: mode === 'session' ? 'same-origin' : 'omit', cache: 'no-store', headers,
    })
    assertRequestEpoch(current)
    if (options.download && response.ok) { const blob = await response.blob(); assertRequestEpoch(current); return blob }
    const data = response.status === 204 ? null : await response.json()
    assertRequestEpoch(current)
    if (!response.ok) {
      const detail = data?.error?.message || (typeof data?.detail === 'string' ? data.detail : '')
      const error = new Error(detail || (response.status === 401 ? (mode === 'session' ? '登录已失效，请重新登录。' : '管理员凭证无效，请重新连接') : '请求失败，请重试'))
      error.status = response.status; error.code = data?.error?.code
      if (error.code === 'csrf_failed') { csrfToken = ''; csrfFailure?.() }
      if (response.status === 401 && !(prefix === '/api/account' && error.code === 'invalid_credentials')) {
        credential = ''; csrfToken = ''; invalidateAdminRequests()
        if (mode === 'session') unauthorized?.()
      }
      throw error
    }
    return data
  } catch (error) {
    if (current !== epoch && !error.status) assertRequestEpoch(current)
    if (error.name === 'AbortError') throw new Error('连接超时，请重试。当前操作尚未确认完成。')
    if (error instanceof TypeError) throw new Error('无法连接服务，请检查连接后重试。')
    throw error
  } finally { clearTimeout(timer); pending.delete(controller) }
}
export const request = (path, options = {}) => scopedRequest('/api/admin', path, options)
export const accountRequest = (path, options = {}) => scopedRequest('/api/account', path, options)
export const accountJsonRequest = (path, method, body) => accountRequest(path, { method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
export const jsonRequest = (path, method, body) => request(path, { method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
