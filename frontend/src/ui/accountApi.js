import { accountRequest, accountJsonRequest, assertRequestEpoch, requestEpoch } from './adminApi'
import { auth } from './authClient'
const invalid = () => new Error('账号信息未能确认，请重试。')
const jobPath = id => `/exports/${encodeURIComponent(id)}`
export async function accountSummary() {
  const value = await accountRequest('/summary')
  if (!value || typeof value[auth.authMethod === 'username' ? 'username' : 'email'] !== 'string' || typeof value.workspace_id !== 'string' || value.status !== 'active' || !value.retention_policy || typeof value.retention_policy.message !== 'string') throw invalid()
  return value
}
function exportResult(value) {
  if (!value || typeof value.id !== 'string' || !value.id || !['queued', 'running', 'processing', 'ready', 'failed', 'expired', 'cancelled'].includes(value.status)) throw new Error('导出状态未能确认，请重试。')
  if (value.status === 'ready' && (!Number.isSafeInteger(value.size_bytes) || value.size_bytes <= 0 || !/^[a-f\d]{64}$/i.test(value.sha256 || '') || typeof value.filename !== 'string' || !value.filename.endsWith('.zip') || /[\\/\x00-\x1f]/.test(value.filename))) throw new Error('导出结果未能确认，请重试。')
  return value
}
export const createAccountExport = async () => exportResult(await accountJsonRequest('/exports', 'POST', {}))
export const getAccountExport = async id => {
  const value = exportResult(await accountRequest(jobPath(id)))
  if (value.id !== id) throw new Error('导出状态未能确认，请重试。')
  return value
}
export async function downloadAccountExport(result) {
  const current = requestEpoch()
  exportResult(result)
  if (result.status !== 'ready') throw new Error('导出尚未完成。')
  const blob = await accountRequest(`${jobPath(result.id)}/download`, { download: true })
  if (!(blob instanceof Blob) || blob.size !== result.size_bytes) throw new Error('下载文件未能完整获取，请重试。')
  if (!crypto.subtle) throw new Error('当前连接无法校验文件，请使用安全连接后重试。')
  const digest = await crypto.subtle.digest('SHA-256', await blob.arrayBuffer())
  assertRequestEpoch(current)
  const sha = Array.from(new Uint8Array(digest), value => value.toString(16).padStart(2, '0')).join('')
  if (sha !== result.sha256.toLowerCase()) throw new Error('文件校验失败，请重新导出。')
  return blob
}
export async function requestAccountClosure() {
  const value = await accountJsonRequest('/closure/request', 'POST', {})
  if (!value || typeof value.request_id !== 'string' || !value.request_id || value.confirmation !== '注销并冻结' || !value.retention_policy || typeof value.retention_policy.message !== 'string') throw invalid()
  return value
}
export const confirmAccountClosure = (requestId, password, confirmation) => accountJsonRequest('/closure/confirm', 'POST', { request_id: requestId, password, confirmation })
