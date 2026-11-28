// 公开提交使用独立传输入口；不会读取或发送管理员凭证。
export async function publicRequest(token, suffix = '', options = {}) {
  const controller = new AbortController()
  const abort = () => controller.abort()
  options.signal?.addEventListener('abort', abort, { once: true })
  if (options.signal?.aborted) controller.abort()
  const timer = setTimeout(abort, 30000)
  try {
    const response = await fetch(`/api/public/projects/${encodeURIComponent(token)}${suffix}`, {
      method: options.method || 'GET', body: options.body,
      signal: controller.signal, credentials: 'omit',
    })
    const data = await response.json()
    if (controller.signal.aborted) throw new DOMException('Aborted', 'AbortError')
    if (!response.ok) {
      const error = new Error(data?.error?.message || (typeof data?.detail === 'string' ? data.detail : '') || '请求失败，请重试')
      error.status = response.status
      throw error
    }
    return data
  } catch (error) {
    if (error.name === 'AbortError') throw new Error('连接超时或已取消，当前操作尚未确认完成，请重试确认。')
    if (error instanceof TypeError) throw new Error('无法连接服务，当前操作尚未确认完成，请检查连接后重试。')
    throw error
  } finally {
    clearTimeout(timer)
    options.signal?.removeEventListener('abort', abort)
  }
}

export function publicProjectFromServer(project) {
  if (!project?.id || !['active', 'closed'].includes(project.status) || !Array.isArray(project.allowed_extensions) || !Array.isArray(project.submission_fields) || !Array.isArray(project.schema_snapshot)) throw new Error('暂时无法读取提交要求，请重试')
  return {
    id: project.id, name: project.name, status: project.status, note: project.note || '', deadline: project.deadline,
    allowResubmit: project.allow_resubmit, extensions: project.allowed_extensions,
    fields: project.submission_fields, customFields: project.custom_fields || [], schemaSnapshot: project.schema_snapshot,
    maxFileSize: project.max_file_size || 20 * 1024 * 1024,
  }
}

export function receiptFromServer(receipt) {
  if (typeof receipt?.receipt_token !== 'string' || !receipt.receipt_token || !Number.isFinite(Date.parse(receipt.submitted_at)) || typeof receipt.late !== 'boolean' || !Number.isInteger(receipt.version_no) || receipt.version_no < 1) throw new Error('暂时无法确认提交结果，请重试确认')
  return { receiptToken: receipt.receipt_token, time: receipt.submitted_at, late: receipt.late, versionNo: receipt.version_no, activeVersion: receipt.active_version !== false }
}

export async function sendSubmission(token, attempt, signal) {
  const body = new FormData()
  body.append('file', attempt.file)
  body.append('fields', JSON.stringify(attempt.fields))
  body.append('request_id', attempt.requestId)
  return receiptFromServer(await publicRequest(token, '/submissions', { method: 'POST', body, signal }))
}
