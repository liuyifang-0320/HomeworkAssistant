import { request, jsonRequest } from './adminApi'

const projectPath = id => `/projects/${encodeURIComponent(id)}/exports`
const invalid = () => new Error('打包结果未能确认，请重试。')
function previewResult(value) {
  if (!value || typeof value.snapshot_id !== 'string' || !value.snapshot_id ||
    typeof value.zip_name !== 'string' || typeof value.excel_name !== 'string' ||
    !['preview', 'formal'].includes(value.mode) || !Number.isFinite(Date.parse(value.as_of)) ||
    !['submitted_count', 'missing_count', 'late_count', 'file_count', 'collision_count'].every(key => Number.isInteger(value[key]) && value[key] >= 0) ||
    !Array.isArray(value.files) || value.files.length !== value.file_count ||
    !value.files.every(file => file && ['student_id', 'student_no', 'name', 'normalized_filename', 'zip_filename'].every(key => typeof file[key] === 'string'))) throw invalid()
  return value
}
export async function previewExport(projectId) {
  return previewResult(await request(`${projectPath(projectId)}/preview`))
}
export async function generateExport(projectId, snapshotId) {
  const result = previewResult(await jsonRequest(projectPath(projectId), 'POST', { snapshot_id: snapshotId }))
  if (result.snapshot_id !== snapshotId || typeof result.export_id !== 'string' || !result.export_id ||
    !/^[a-f\d]{64}$/i.test(result.sha256) || !Number.isInteger(result.size_bytes) || result.size_bytes <= 0) throw invalid()
  return result
}
export async function exportFile(projectId, result) {
  const blob = await request(`${projectPath(projectId)}/${encodeURIComponent(result.export_id)}/file`, { download: true })
  if (!(blob instanceof Blob) || blob.size !== result.size_bytes || blob.size === 0) throw new Error('下载文件未能完整获取，请重试。')
  if (!crypto.subtle) throw new Error('当前连接无法校验文件，请使用安全连接后重试。')
  const bytes = await blob.arrayBuffer()
  const digest = await crypto.subtle.digest('SHA-256', bytes)
  const sha = Array.from(new Uint8Array(digest), value => value.toString(16).padStart(2, '0')).join('')
  if (sha !== result.sha256.toLowerCase()) throw new Error('文件校验失败，请重新生成 ZIP 后重试。')
  return blob
}
