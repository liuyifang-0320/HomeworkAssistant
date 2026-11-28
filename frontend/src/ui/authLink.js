let saved = null
export function captureAuthLink() {
  if (!['/auth/verify-email', '/auth/reset-password'].includes(window.location.pathname)) return
  const token = new URLSearchParams(window.location.hash.slice(1)).get('token') || ''
  saved = { path: window.location.pathname, token }
  if (window.location.hash) window.history.replaceState(window.history.state, '', window.location.pathname)
}
export function consumeAuthLink(path, fragment = '') {
  const token = saved?.path === path ? saved.token : new URLSearchParams(fragment.replace(/^#/, '')).get('token') || ''
  saved = null
  return /^[A-Za-z0-9_-]{32,128}$/.test(token) ? token : ''
}
