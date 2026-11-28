import { publicConfig } from './publicConfig'
import { mount, flushPromises } from '@vue/test-utils'
import { createRouter, createMemoryHistory } from 'vue-router'
import { beforeEach, afterEach, expect, it, vi } from 'vitest'
import StudentPortal from './StudentPortal.vue'
import ProjectDetail from './ProjectDetail.vue'
import ProjectHome from './ProjectHome.vue'
import * as admin from './store'
import { setCredential } from './adminApi'
import { publicRequest } from './studentApi'

const copy = value => JSON.parse(JSON.stringify(value))
const response = (data, status = 200) => ({ ok: status >= 200 && status < 300, status, json: async () => copy(data) })
const deferred = () => { let resolve, reject; const promise = new Promise((a, b) => { resolve = a; reject = b }); return { promise, resolve, reject } }
const metadata = {
  id: 'real-project', name: '第三周 · 实验', status: 'active', deadline: '2026-12-20T15:59:00Z', note: '上传源文件',
  allow_resubmit: true, allowed_extensions: ['py'], submission_fields: ['学号', '姓名', '学院'],
  custom_fields: [{ id: 'date', name: '日期' }, { id: 'group', name: '小组' }], max_file_size: 20 * 1024 * 1024,
  schema_snapshot: [{ name: '学号', key: 'no' }, { name: '姓名', key: 'name' }, { name: '学院', key: '学院' }],
}
const receipt = { receipt_token: 'unguessable-receipt', submitted_at: '2026-09-20T10:11:12Z', late: false, version_no: 1 }
const key = 'homework-student-ui-real-token'
const identity = { no: '0001', name: '张三', 学院: '任意填写学院', custom: { 日期: '20260920', 小组: '第2组' } }
const file = (name = '原始作业.py') => new File(['print(1)'], name)
const adminProject = {
  ...metadata, public_token: 'real-token', course_table_id: 'real-table', assignment_column_name: '第三周', naming_tokens: ['日期'],
  roster_snapshot: [
    { student_id: 'student-1', student_no: '0001', name: '张三', extra_fields: { 学院: '快照学院' } },
    { student_id: 'student-2', student_no: '0002', name: '李四', extra_fields: { 学院: '快照学院' } },
  ],
  submissions: [{ id: 'submission-1', student_id: 'student-1', metadata: { 学号: '0001', 姓名: '张三', 日期: '20260920' },
    original_filename: '原始.py', normalized_filename: '服务器最终文件.py', submitted_at: receipt.submitted_at, late: true, version_no: 2 }],
}
let wrappers = [], fetchMock
beforeEach(() => {
  Object.assign(publicConfig, { status: 'ready', origin: location.origin, error: '' })
  localStorage.clear(); sessionStorage.clear(); setCredential('private-admin-credential')
  admin.state.projects = []; admin.state.courses = []; admin.state.draft = null
  vi.stubGlobal('matchMedia', () => ({ matches: false, addEventListener() {}, removeEventListener() {} }))
  fetchMock = vi.fn(async (url, options = {}) => {
    if (url === '/api/public/projects/real-token') return response(metadata)
    if (url === '/api/public/projects/real-token/submissions') return response(receipt, 201)
    if (url === '/api/public/projects/real-token/receipts/unguessable-receipt') return response({ ...receipt, active_version: true })
    if (url === '/api/admin/storage') return response({ total_bytes: 0, student_upload_bytes: 0, excel_bytes: 0, export_bytes: 0, other_bytes: 0, project_upload_limit_bytes: 1073741824 })
    if (url === '/api/admin/projects') return response([adminProject])
    if (url === '/api/admin/projects/real-project') return response(adminProject)
    return response({ error: { message: '提交链接不存在' } }, 404)
  })
  vi.stubGlobal('fetch', fetchMock)
})
afterEach(() => { wrappers.forEach(wrapper => wrapper.unmount()); wrappers = []; vi.useRealTimers(); vi.restoreAllMocks(); vi.unstubAllGlobals() })
async function render(component = StudentPortal, path = '/s/real-token') {
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/s/:token', component: StudentPortal }, { path: '/admin', component: ProjectHome },
    { path: '/admin/projects/:id', component: ProjectDetail }, { path: '/admin/projects/new', component: ProjectHome },
  ] })
  await router.push(path); await router.isReady()
  const wrapper = mount(component, { global: { plugins: [router] } }); wrappers.push(wrapper)
  await flushPromises()
  return { wrapper, router }
}
async function fill(wrapper) {
  await wrapper.get('#student-no').setValue(identity.no)
  await wrapper.get('#student-name').setValue(identity.name)
  await wrapper.get('#student-custom-date').setValue(identity.custom.日期)
  await wrapper.get('#student-custom-group').setValue(identity.custom.小组)
  await wrapper.get('.upload-zone').trigger('drop', { dataTransfer: { files: [file()] } })
}
const posts = () => fetchMock.mock.calls.filter(([, options]) => options?.method === 'POST')

it('真实公开页仅填写身份和自由字段，旧 Linked 字段不重复输入，身份不依赖命名 Token', async () => {
  const { wrapper } = await render()
  expect(wrapper.get('h1').text()).toBe(metadata.name)
  expect(wrapper.get('.product-brand').attributes('href')).toBe('/s/real-token')
  expect(wrapper.findAll('.identity-grid input')).toHaveLength(4)
  expect(wrapper.find('[id="student-学院"]').exists()).toBe(false)
  await fill(wrapper)
  await wrapper.get('form').trigger('submit'); await flushPromises()
  expect(posts()).toHaveLength(1)
  const [url, options] = posts()[0], payload = options.body
  expect(url).toBe('/api/public/projects/real-token/submissions')
  expect(payload.get('file').name).toBe('原始作业.py')
  expect(JSON.parse(payload.get('fields'))).toEqual({ 学号: '0001', 姓名: '张三', 日期: '20260920', 小组: '第2组' })
  expect(payload.get('request_id')).toMatch(/^[\w-]{16,128}$/)
  expect(options.credentials).toBe('omit')
  expect(options.headers).toBeUndefined()
  expect(wrapper.get('h1').text()).toBe('提交成功')
  expect(wrapper.text()).not.toMatch(/Token|规范文件名|重命名|原始作业|服务器最终|Excel|数据库/)
  expect(JSON.parse(localStorage.getItem(key))).toMatchObject({ submitted: true, receiptToken: receipt.receipt_token })
})

it('必填身份字段始终显示，即使公开 submission_fields 缺少学号姓名', async () => {
  fetchMock.mockResolvedValue(response({ ...metadata, submission_fields: ['学院'] }))
  const { wrapper } = await render()
  expect(wrapper.find('#student-no').exists()).toBe(true)
  expect(wrapper.find('#student-name').exists()).toBe(true)
  await wrapper.get('form').trigger('submit')
  expect(wrapper.get('[role=alert]').text()).toContain('必填字段')
  expect(posts()).toHaveLength(0)
})

it('未知真实链接或元数据损坏只显示错误和重试，不落回演示名单', async () => {
  const { wrapper, router } = await render(StudentPortal, '/s/unknown')
  expect(wrapper.find('form').exists()).toBe(false)
  expect(wrapper.get('[role=alert]').text()).toContain('提交链接不存在')
  fetchMock.mockResolvedValue(response({ ...metadata, schema_snapshot: null }))
  await router.push('/s/broken'); await flushPromises()
  expect(wrapper.find('form').exists()).toBe(false)
  expect(wrapper.get('[role=alert]').text()).toContain('提交要求')
  expect(wrapper.text()).not.toContain('数据结构作业')
})

it('身份不匹配由服务端拒绝，保留填写值并允许改正后重新提交', async () => {
  const { wrapper } = await render(); await fill(wrapper)
  fetchMock.mockResolvedValueOnce(response({ error: { message: '学号与姓名不匹配，请检查后重新填写' } }, 422))
  await wrapper.get('form').trigger('submit'); await flushPromises()
  expect(wrapper.get('[role=alert]').text()).toContain('不匹配')
  expect(wrapper.get('#student-no').element.value).toBe('0001')
  expect(wrapper.get('#student-no').element.disabled).toBe(false)
  expect(wrapper.text()).not.toContain('提交成功')
  const requestId = posts()[0][1].body.get('request_id')
  await wrapper.get('#student-name').setValue('李四')
  expect(wrapper.find('.selected-file').exists()).toBe(false)
  await wrapper.get('form').trigger('submit'); await flushPromises()
  expect(posts()).toHaveLength(1)
  await wrapper.get('.upload-zone').trigger('drop', { dataTransfer: { files: [file()] } })
  await wrapper.get('form').trigger('submit'); await flushPromises()
  expect(posts()[1][1].body.get('request_id')).not.toBe(requestId)
  expect(JSON.parse(posts()[1][1].body.get('fields')).姓名).toBe('李四')
})

it('空文件、后缀、超过20MiB均在本地阻止，恰好20MiB可选择', async () => {
  const { wrapper } = await render(); await fill(wrapper)
  for (const invalid of [new File([], 'empty.py'), file('bad.exe'), Object.assign(file(), {})]) {
    if (invalid.name === '原始作业.py') Object.defineProperty(invalid, 'size', { value: 20 * 1024 * 1024 + 1 })
    await wrapper.get('.upload-zone').trigger('drop', { dataTransfer: { files: [invalid] } })
    expect(wrapper.find('[role=alert]').exists()).toBe(true)
  }
  await wrapper.get('form').trigger('submit')
  expect(posts()).toHaveLength(0)
  const boundary = file('boundary.py'); Object.defineProperty(boundary, 'size', { value: 20 * 1024 * 1024 })
  await wrapper.get('.upload-zone').trigger('drop', { dataTransfer: { files: [boundary] } })
  expect(wrapper.text()).toContain('boundary.py'); expect(wrapper.find('[role=alert]').exists()).toBe(false)
})

it.each([[409, '你已提交过本次作业'], [409, '本次作业已关闭提交'], [422, '截止时间后不能覆盖已有提交'], [413, '文件不能超过20MB']])('展示服务端%s提交校验错误，不误报成功', async (status, message) => {
  const { wrapper } = await render(); await fill(wrapper)
  fetchMock.mockResolvedValue(response({ error: { message } }, status))
  await wrapper.get('form').trigger('submit'); await flushPromises()
  expect(wrapper.get('[role=alert]').text()).toBe(message)
  expect(wrapper.find('.success-card').exists()).toBe(false)
  expect(JSON.parse(localStorage.getItem(key)).submitted).toBe(false)
})

it('未确认网络结果锁定内容，重复点击仅一个请求，重试使用同request_id/fields/file', async () => {
  const { wrapper } = await render(); await fill(wrapper)
  const gate = deferred(); fetchMock.mockReturnValueOnce(gate.promise)
  await wrapper.get('form').trigger('submit'); await wrapper.get('form').trigger('submit')
  expect(posts()).toHaveLength(1)
  expect(wrapper.get('button[type=submit]').element.disabled).toBe(true)
  gate.reject(new TypeError('response lost')); await flushPromises()
  expect(wrapper.get('button[type=submit]').text()).toBe('重试确认')
  expect(wrapper.get('#student-no').element.disabled).toBe(true)
  expect(wrapper.get('input[type=file]').element.disabled).toBe(true)
  await wrapper.get('.upload-zone').trigger('drop', { dataTransfer: { files: [file('changed.py')] } })
  await wrapper.get('form').trigger('submit'); await flushPromises()
  const original = posts()[0][1].body, retry = posts()[1][1].body
  expect(retry.get('request_id')).toBe(original.get('request_id'))
  expect(retry.get('fields')).toBe(original.get('fields'))
  expect(retry.get('file')).toBe(original.get('file'))
  expect(wrapper.get('h1').text()).toBe('提交成功')
})

it('非法成功回包视为未确认结果，保持原请求重试', async () => {
  const { wrapper } = await render(); await fill(wrapper)
  fetchMock.mockResolvedValueOnce(response({ submitted_at: 'bad', normalized_filename: '不应展示.py' }))
  await wrapper.get('form').trigger('submit'); await flushPromises()
  expect(wrapper.get('button[type=submit]').text()).toBe('重试确认')
  expect(wrapper.find('.success-card').exists()).toBe(false)
  expect(wrapper.text()).not.toContain('不应展示')
})

it('只有本地submitted标志不能恢复成功，字段可恢复而文件句柄不恢复', async () => {
  localStorage.setItem(key, JSON.stringify({ identity, submitted: true }))
  const { wrapper } = await render()
  expect(wrapper.find('form').exists()).toBe(true)
  expect(wrapper.text()).toContain('你的填写内容已恢复，请重新选择文件')
  expect(wrapper.get('#student-custom-group').element.value).toBe('第2组')
  expect(wrapper.find('.selected-file').exists()).toBe(false)
  expect(wrapper.find('.success-card').exists()).toBe(false)
})

it('刷新先验证服务端回执，确认后才恢复成功且不暴露文件名', async () => {
  localStorage.setItem(key, JSON.stringify({ identity, submitted: true, receiptToken: receipt.receipt_token }))
  const gate = deferred()
  fetchMock.mockImplementation(url => url.endsWith('/real-token') ? Promise.resolve(response(metadata)) : gate.promise)
  const { wrapper } = await render()
  expect(wrapper.find('.success-card').exists()).toBe(false)
  gate.resolve(response({ ...receipt, active_version: true, normalized_filename: '不得显示.py' })); await flushPromises()
  expect(wrapper.get('h1').text()).toBe('提交成功')
  expect(wrapper.text()).not.toMatch(/不得显示|规范文件名|重命名/)
  expect(fetchMock.mock.calls[1][0]).toBe('/api/public/projects/real-token/receipts/unguessable-receipt')
})

it('回执暂时无法确认时禁止重复提交，重试回执成功后显示成功', async () => {
  localStorage.setItem(key, JSON.stringify({ identity, submitted: true, receiptToken: receipt.receipt_token }))
  fetchMock.mockImplementation(url => url.endsWith('/real-token') ? Promise.resolve(response(metadata)) : Promise.reject(new TypeError('offline')))
  const { wrapper } = await render()
  expect(wrapper.find('form').exists()).toBe(false)
  expect(wrapper.get('[role=alert]').text()).toContain('无法连接')
  fetchMock.mockResolvedValue(response({ ...receipt, active_version: true }))
  await wrapper.get('button').trigger('click'); await flushPromises()
  expect(wrapper.get('h1').text()).toBe('提交成功'); expect(posts()).toHaveLength(0)
})

it.each([404, 200])('失效或被覆盖回执%s不会伪恢复当前成功，允许重新填写', async status => {
  localStorage.setItem(key, JSON.stringify({ identity, submitted: true, receiptToken: receipt.receipt_token }))
  fetchMock.mockImplementation(url => Promise.resolve(response(url.endsWith('/real-token') ? metadata : status === 404 ? { error: { message: '提交回执不存在' } } : { ...receipt, active_version: false }, url.endsWith('/real-token') ? 200 : status)))
  const { wrapper } = await render()
  expect(wrapper.find('form').exists()).toBe(true)
  expect(wrapper.find('.success-card').exists()).toBe(false)
  expect(wrapper.find('[role=alert]').exists()).toBe(true)
  expect(JSON.parse(localStorage.getItem(key)).receiptToken).toBeUndefined()
})

it('再次提交保留字段并新建request_id，回执版本来自服务器', async () => {
  const { wrapper } = await render(); await fill(wrapper)
  await wrapper.get('form').trigger('submit'); await flushPromises()
  await wrapper.get('.success-card button').trigger('click')
  expect(wrapper.get('#student-no').element.value).toBe('0001')
  await wrapper.get('.upload-zone').trigger('drop', { dataTransfer: { files: [file('second.py')] } })
  fetchMock.mockResolvedValueOnce(response({ ...receipt, receipt_token: 'second-receipt', version_no: 2 }, 201))
  await wrapper.get('form').trigger('submit'); await flushPromises()
  expect(posts()[1][1].body.get('request_id')).not.toBe(posts()[0][1].body.get('request_id'))
  expect(JSON.parse(localStorage.getItem(key)).receiptToken).toBe('second-receipt')
})

it('路由切换取消旧metadata/提交响应，旧响应不会覆盖新页面或写到新token记录', async () => {
  const { wrapper, router } = await render(); await fill(wrapper)
  const gate = deferred(); fetchMock.mockReturnValueOnce(gate.promise)
  await wrapper.get('form').trigger('submit')
  await router.push('/s/new-token'); await flushPromises()
  gate.resolve(response(receipt)); await flushPromises()
  expect(wrapper.find('.success-card').exists()).toBe(false)
  expect(localStorage.getItem('homework-student-ui-new-token')).toBeNull()
  expect(JSON.parse(localStorage.getItem(key)).submitted).toBe(false)
})

it('较早metadata响应晚到时不覆盖新token页面', async () => {
  const gate = deferred()
  fetchMock.mockImplementation(url => url.endsWith('/first') ? gate.promise : Promise.resolve(response({ ...metadata, name: '新链接作业' })))
  const { wrapper, router } = await render(StudentPortal, '/s/first')
  await router.push('/s/second'); await flushPromises()
  gate.resolve(response({ ...metadata, name: '旧链接作业' })); await flushPromises()
  expect(wrapper.get('h1').text()).toBe('新链接作业')
})

it('回执确认期间切换项目会取消旧请求，迟到回执不改变新项目', async () => {
  localStorage.setItem(key, JSON.stringify({ identity, submitted: true, receiptToken: receipt.receipt_token }))
  const gate = deferred()
  fetchMock.mockImplementation(url => url.includes('/receipts/') ? gate.promise : Promise.resolve(response({ ...metadata, name: url.endsWith('/next-token') ? '新项目' : metadata.name })))
  const { wrapper, router } = await render()
  const receiptRequest = fetchMock.mock.calls.find(([url]) => url.includes('/receipts/'))
  await router.push('/s/next-token'); await flushPromises()
  expect(receiptRequest[1].signal.aborted).toBe(true)
  gate.resolve(response({ ...receipt, active_version: true })); await flushPromises()
  expect(wrapper.get('h1').text()).toBe('新项目')
  expect(wrapper.find('.success-card').exists()).toBe(false)
  expect(localStorage.getItem('homework-student-ui-next-token')).toBeNull()
  expect(JSON.parse(localStorage.getItem(key)).receiptToken).toBe(receipt.receipt_token)
})

it('离开学生页取消待提交请求，迟到结果不写入本地成功状态', async () => {
  const { wrapper } = await render(); await fill(wrapper)
  const gate = deferred(); fetchMock.mockReturnValueOnce(gate.promise)
  await wrapper.get('form').trigger('submit')
  const submittedRequest = posts()[0]
  wrapper.unmount(); wrappers = wrappers.filter(item => item !== wrapper)
  expect(submittedRequest[1].signal.aborted).toBe(true)
  gate.resolve(response(receipt)); await flushPromises()
  expect(JSON.parse(localStorage.getItem(key)).submitted).toBe(false)
  expect(JSON.parse(localStorage.getItem(key)).receiptToken).toBeUndefined()
})

it('公开请求超时取消请求且不发送管理员凭证', async () => {
  vi.useFakeTimers()
  fetchMock.mockImplementation((url, options) => new Promise((resolve, reject) => options.signal.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')))))
  const pending = publicRequest('real-token'); const assertion = expect(pending).rejects.toThrow('连接超时')
  await vi.advanceTimersByTimeAsync(30000); await assertion
  expect(fetchMock.mock.calls[0][1].headers).toBeUndefined()
})

it('管理员详情真实统计已交未交迟交，规范文件名仅使用服务器值，focus刷新', async () => {
  admin.state.projects = [admin.projectFromServer(adminProject)]
  const { wrapper } = await render(ProjectDetail, '/admin/projects/real-project')
  expect(wrapper.get('.detail-overview').text()).toContain('已提交1/ 2未提交1人迟交1人')
  expect(wrapper.get('.desktop-roster').text()).toContain('服务器最终文件.py')
  expect(wrapper.get('.desktop-roster').text()).not.toContain('20260920.py')
  fetchMock.mockResolvedValue(response({ ...adminProject, submissions: [] }))
  window.dispatchEvent(new Event('focus')); await flushPromises()
  expect(wrapper.get('.detail-overview').text()).toContain('已提交0/ 2未提交2人迟交0人')
})

it('管理员使用提交student_id关联项目快照，元数据和文件名均不能改变学生归属', async () => {
  const mismatchedMetadata = copy(adminProject)
  mismatchedMetadata.submissions[0].metadata = { 学号: '0002', 姓名: '李四', 日期: '20260920' }
  fetchMock.mockResolvedValue(response(mismatchedMetadata))
  const { wrapper } = await render(ProjectDetail, '/admin/projects/real-project')
  const rows = wrapper.findAll('.desktop-roster tbody tr')
  expect(rows[0].text()).toContain('张三0001迟交服务器最终文件.py')
  expect(rows[1].text()).toContain('李四0002未提交')
  expect(admin.state.projects[0].submissions[0]).toMatchObject({ studentId: 'student-1', no: '0001', name: '张三', custom: { 学号: '0002', 姓名: '李四' } })
})

it('管理员首页mount及visibility刷新真实数量，刷新失败显示错误并保留已确认数据', async () => {
  const { wrapper } = await render(ProjectHome, '/admin')
  expect(wrapper.get('.progress-caption').text()).toContain('已提交 1 / 2')
  fetchMock.mockRejectedValueOnce(new TypeError('offline'))
  window.dispatchEvent(new Event('focus')); await flushPromises()
  expect(wrapper.get('[role=alert]').text()).toContain('刷新失败')
  expect(wrapper.get('.progress-caption').text()).toContain('已提交 1 / 2')
  fetchMock.mockResolvedValue(response([{ ...adminProject, submissions: [] }]))
  vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible')
  document.dispatchEvent(new Event('visibilitychange')); await flushPromises()
  expect(wrapper.get('.progress-caption').text()).toContain('已提交 0 / 2')
  expect(wrapper.find('[role=alert]').exists()).toBe(false)
})

it('管理员较早刷新响应不能覆盖最新刷新或已确认关闭状态', async () => {
  const older = deferred(); fetchMock.mockReturnValueOnce(older.promise)
  const first = admin.refreshProjects(); await admin.refreshProjects()
  older.resolve(response([{ ...adminProject, submissions: [] }])); await first
  expect(admin.state.projects[0].submissions).toHaveLength(1)
  const refresh = deferred(); fetchMock.mockReturnValueOnce(refresh.promise)
  const updating = admin.refreshProject('real-project')
  fetchMock.mockResolvedValueOnce(response({ ...adminProject, status: 'closed' }))
  await admin.updateProjectStatus(admin.state.projects[0], 'closed')
  refresh.resolve(response(adminProject)); await updating
  expect(admin.state.projects[0].status).toBe('closed')
})

