import { Blob as NodeBlob } from 'node:buffer'
import { webcrypto, createHash } from 'node:crypto'
import { publicConfig } from './publicConfig'
import { mount, flushPromises } from '@vue/test-utils'
import { createRouter, createMemoryHistory } from 'vue-router'
import { beforeEach, afterEach, expect, it, vi } from 'vitest'
import ProjectDetail from './ProjectDetail.vue'
import { state, projectFromServer } from './store'
import { setCredential } from './adminApi'

const clone = value => JSON.parse(JSON.stringify(value))
const response = (data, status = 200) => ({ ok: status >= 200 && status < 300, status, json: async () => clone(data) })
const deferred = () => { let resolve, reject; const promise = new Promise((a, b) => { resolve = a; reject = b }); return { promise, resolve, reject } }
const project = { id: 'project-one', name: '第四周 · 实验', course_table_id: 'table', public_token: 'public-token',
  deadline: '2026-12-20T15:59:00Z', status: 'active', allowed_extensions: ['py'], allow_resubmit: true,
  roster_snapshot: [{ student_id: 's1', student_no: '0001', name: '张伟', extra_fields: {} },
    { student_id: 's2', student_no: '0002', name: '张伟', extra_fields: {} }, { student_id: 's3', student_no: '0003', name: '李四', extra_fields: {} }],
  submissions: [], naming_tokens: ['姓名'], submission_fields: ['学号', '姓名'], schema_snapshot: [], custom_fields: [],
}
const preview = { project_id: project.id, zip_name: '第四周 · 实验.zip', excel_name: '第四周 · 实验_提交情况.xlsx',
  mode: 'preview', as_of: '2026-09-17T06:30:12Z', snapshot_id: 'snapshot-1',
  submitted_count: 2, missing_count: 1, late_count: 1, file_count: 2, collision_count: 1,
  files: [{ student_id: 's1', student_no: '0001', name: '张伟', normalized_filename: '张伟.py', zip_filename: '张伟.py', submitted_at: '2026-09-16T06:30:12Z', late: false },
    { student_id: 's2', student_no: '0002', name: '张伟', normalized_filename: '张伟.py', zip_filename: '张伟__0002.py', submitted_at: '2026-09-17T06:30:12Z', late: true }],
}
const generated = { ...preview, export_id: 'export-1', sha256: createHash('sha256').update('ZIPDATA').digest('hex'), size_bytes: 7 }
let wrappers = [], fetchMock, clickDownload
beforeEach(() => {
  Object.assign(publicConfig, { status: 'ready', origin: location.origin, error: '' })
  state.projects = [projectFromServer(project)]; state.courses = []
  setCredential('stage03d-admin')
  vi.stubGlobal('crypto', webcrypto); vi.stubGlobal('Blob', NodeBlob)
  fetchMock = vi.fn(async (url, options = {}) => {
    if (url === '/api/admin/projects/project-one') return response(project)
    if (url === '/api/admin/projects/project-two') return response({ ...project, id: 'project-two', name: '另一个项目' })
    if (url.endsWith('/exports/preview')) return response(preview)
    if (url.endsWith('/exports') && options.method === 'POST') return response(generated, 201)
    if (url.endsWith('/exports/export-1/file')) return { ok: true, status: 200, blob: async () => new Blob(['ZIPDATA'], { type: 'application/zip' }) }
    return response({ error: { message: '未找到项目' } }, 404)
  })
  vi.stubGlobal('fetch', fetchMock)
  vi.stubGlobal('URL', class extends URL { static createObjectURL = vi.fn(() => 'blob:teacher-zip'); static revokeObjectURL = vi.fn() })
  clickDownload = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
})
afterEach(() => { wrappers.forEach(wrapper => wrapper.unmount()); wrappers = []; vi.useRealTimers(); vi.restoreAllMocks(); vi.unstubAllGlobals() })
async function render() {
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/admin/projects/:id', component: ProjectDetail }, { path: '/admin', component: { template: '<p>首页</p>' } },
    { path: '/s/:token', component: { template: '<p>学生页</p>' } },
  ] })
  await router.push('/admin/projects/project-one'); await router.isReady()
  const wrapper = mount(ProjectDetail, { global: { plugins: [router] } }); wrappers.push(wrapper)
  await flushPromises(); return { wrapper, router }
}
const button = (wrapper, text) => wrapper.findAll('button').find(item => item.text() === text)
async function open(wrapper) { await button(wrapper, '打包预览').trigger('click'); await flushPromises() }
async function generate(wrapper) { await button(wrapper, '生成教师 ZIP').trigger('click'); await flushPromises() }
const posts = () => fetchMock.mock.calls.filter(([, options]) => options?.method === 'POST')

it('真实预览使用管理员接口，展示 ZIP、全部文件、Excel、计数、碰撞和数据截至时间', async () => {
  const { wrapper } = await render(); await open(wrapper)
  const modal = wrapper.get('[role=dialog]')
  expect(modal.text()).toContain('第四周 · 实验.zip')
  expect(modal.text()).toContain('2 份学生文件 ＋ 1 份提交情况 Excel')
  expect(modal.text()).toContain('已提交 2 人 · 未提交 1 人 · 迟交 1 人')
  expect(modal.text()).toContain('存在 1 个重名，打包时已自动消歧')
  expect(modal.text()).toContain('当前预览包 · 数据截至')
  expect(modal.text()).toContain('项目仍在收集中，后续提交需重新生成。')
  expect(modal.findAll('.export-files li').map(row => row.get('strong').text())).toEqual(['张伟.py', '张伟__0002.py', '第四周 · 实验_提交情况.xlsx'])
  expect(modal.text()).toContain('规范文件名：张伟.py')
  const request = fetchMock.mock.calls.find(([url]) => url.endsWith('/exports/preview'))
  expect(request[1].headers.Authorization).toBe('Bearer stage03d-admin')
  expect(posts()).toHaveLength(0)
  expect(modal.text()).not.toContain('暂未开放')
})

it('0 提交和已关闭项目显示正式包，仍允许生成包含 Excel 的教师包', async () => {
  const original = fetchMock.getMockImplementation()
  fetchMock.mockImplementation((url, options) => url.endsWith('/exports/preview') ? Promise.resolve(response({ ...preview, mode: 'formal', submitted_count: 0, missing_count: 3, late_count: 0, file_count: 0, collision_count: 0, files: [] })) : original(url, options))
  const { wrapper } = await render(); await open(wrapper)
  expect(wrapper.get('[role=dialog]').text()).toContain('正式包 · 数据截至')
  expect(wrapper.text()).toContain('暂无学生提交，ZIP 仅包含提交情况 Excel。')
  expect(wrapper.get('.export-files').findAll('li')).toHaveLength(1)
  expect(wrapper.text()).not.toContain('打包时已自动消歧')
  expect(button(wrapper, '生成教师 ZIP').element.disabled).toBe(false)
})

it('生成中禁止重复请求；确认服务器结果后显示成功，下载发送管理员凭证与真实文件', async () => {
  const { wrapper } = await render(); await open(wrapper)
  const gate = deferred(); fetchMock.mockReturnValueOnce(gate.promise)
  await button(wrapper, '生成教师 ZIP').trigger('click')
  expect(button(wrapper, '正在生成…').element.disabled).toBe(true)
  await button(wrapper, '正在生成…').trigger('click')
  expect(button(wrapper, '刷新预览').element.disabled).toBe(true)
  expect(posts()).toHaveLength(1)
  expect(JSON.parse(posts()[0][1].body)).toEqual({ snapshot_id: 'snapshot-1' })
  gate.resolve(response(generated, 201)); await flushPromises()
  expect(wrapper.text()).toContain('教师 ZIP 已生成，可下载。')
  vi.useFakeTimers()
  await button(wrapper, '下载 ZIP').trigger('click'); await flushPromises()
  await vi.waitFor(() => expect(clickDownload).toHaveBeenCalledTimes(1))
  const anchor = clickDownload.mock.instances[0]
  expect(anchor.download).toBe(preview.zip_name)
  expect(anchor.href).toBe('blob:teacher-zip')
  const download = fetchMock.mock.calls.find(([url]) => url.endsWith('/exports/export-1/file'))
  expect(download[1].headers.Authorization).toBe('Bearer stage03d-admin')
  expect(wrapper.text()).toContain('已开始下载，请在浏览器下载列表中查看。')
  await vi.advanceTimersByTimeAsync(1000)
  expect(URL.revokeObjectURL).toHaveBeenCalledWith('blob:teacher-zip')
})

it.each([[401, '管理员凭证无效'], [500, '文件对象读取失败，未生成 ZIP']])('生成失败%s不出现下载/成功，身份失效清空旧数据', async (status, message) => {
  const { wrapper } = await render(); await open(wrapper)
  fetchMock.mockResolvedValueOnce(response({ error: { message } }, status))
  await generate(wrapper)
  if (status === 401) { expect(state.projects).toEqual([]); expect(wrapper.text()).toContain('项目不存在'); return }
  expect(wrapper.get('[role=alert]').text()).toBe(message)
  expect(button(wrapper, '下载 ZIP')).toBeUndefined()
  expect(wrapper.text()).not.toContain('教师 ZIP 已生成')
  expect(button(wrapper, '生成教师 ZIP').element.disabled).toBe(false)
})

it('网络结果未确认时重试保持相同快照，不误报成功', async () => {
  const { wrapper } = await render(); await open(wrapper)
  fetchMock.mockRejectedValueOnce(new TypeError('response lost'))
  await generate(wrapper)
  expect(wrapper.get('[role=alert]').text()).toContain('无法连接')
  expect(button(wrapper, '下载 ZIP')).toBeUndefined()
  await generate(wrapper)
  expect(posts()).toHaveLength(2)
  expect(posts()[1][1].body).toBe(posts()[0][1].body)
  expect(wrapper.text()).toContain('教师 ZIP 已生成')
})

it('服务器拒绝过期快照后必须刷新预览，不能直接再次生成旧数据', async () => {
  const { wrapper } = await render(); await open(wrapper)
  fetchMock.mockResolvedValueOnce(response({ error: { message: '预览已过期，请刷新后重试' } }, 409))
  await generate(wrapper)
  expect(button(wrapper, '生成教师 ZIP').element.disabled).toBe(true)
  fetchMock.mockResolvedValueOnce(response({ ...preview, snapshot_id: 'snapshot-2' }))
  await button(wrapper, '重新读取预览').trigger('click'); await flushPromises()
  expect(button(wrapper, '生成教师 ZIP').element.disabled).toBe(false)
  fetchMock.mockResolvedValueOnce(response({ ...generated, snapshot_id: 'snapshot-2' }))
  await generate(wrapper)
  expect(JSON.parse(posts()[1][1].body).snapshot_id).toBe('snapshot-2')
})

it('预览请求失败可以重试，非法回包不能成为可生成的预览', async () => {
  const { wrapper } = await render()
  fetchMock.mockResolvedValueOnce(response({ error: { message: '项目不存在' } }, 404))
  await open(wrapper)
  expect(wrapper.get('[role=alert]').text()).toBe('项目不存在')
  expect(button(wrapper, '生成教师 ZIP')).toBeUndefined()
  fetchMock.mockResolvedValueOnce(response({ ...preview, files: null }))
  await button(wrapper, '重新读取预览').trigger('click'); await flushPromises()
  expect(wrapper.get('[role=alert]').text()).toContain('未能确认')
  expect(button(wrapper, '生成教师 ZIP')).toBeUndefined()
  await button(wrapper, '重新读取预览').trigger('click'); await flushPromises()
  expect(button(wrapper, '生成教师 ZIP')).toBeTruthy()
})

it.each([{ export_id: '' }, { snapshot_id: 'different' }, { sha256: '' }, { size_bytes: 0 }])('缺失或不匹配生成回执%j不会误报成功', async invalid => {
  const { wrapper } = await render(); await open(wrapper)
  fetchMock.mockResolvedValueOnce(response({ ...generated, ...invalid }))
  await generate(wrapper)
  expect(wrapper.get('[role=alert]').text()).toContain('未能确认')
  expect(button(wrapper, '下载 ZIP')).toBeUndefined()
})

it('下载失败或不完整文件不得触发假下载，允许重新下载', async () => {
  const { wrapper } = await render(); await open(wrapper); await generate(wrapper)
  fetchMock.mockResolvedValueOnce(response({ error: { message: '文件暂时无法读取' } }, 500))
  await button(wrapper, '下载 ZIP').trigger('click'); await flushPromises()
  expect(wrapper.get('[role=alert]').text()).toBe('文件暂时无法读取')
  expect(clickDownload).not.toHaveBeenCalled()
  fetchMock.mockResolvedValueOnce({ ok: true, status: 200, blob: async () => new Blob([]) })
  await button(wrapper, '下载 ZIP').trigger('click'); await flushPromises()
  expect(wrapper.get('[role=alert]').text()).toContain('未能完整获取')
  expect(clickDownload).not.toHaveBeenCalled()
})

it('关闭并重开预览时旧响应不能覆盖当前预览', async () => {
  const { wrapper } = await render()
  const gate = deferred(); fetchMock.mockReturnValueOnce(gate.promise)
  await open(wrapper)
  expect(wrapper.get('[role=dialog]').text()).toContain('正在读取最新提交')
  await wrapper.get('[aria-label="关闭打包预览"]').trigger('click')
  await open(wrapper)
  gate.resolve(response({ ...preview, zip_name: '过期名称.zip' })); await flushPromises()
  expect(wrapper.get('[role=dialog]').text()).toContain(preview.zip_name)
  expect(wrapper.text()).not.toContain('过期名称')
})

it('生成期间换项目，旧响应不污染新项目也不会自动下载', async () => {
  const { wrapper, router } = await render(); await open(wrapper)
  const gate = deferred(); fetchMock.mockReturnValueOnce(gate.promise)
  await button(wrapper, '生成教师 ZIP').trigger('click')
  await router.push('/admin/projects/project-two'); await flushPromises()
  gate.resolve(response(generated)); await flushPromises()
  expect(wrapper.get('h1').text()).toBe('另一个项目')
  expect(wrapper.find('[role=dialog]').exists()).toBe(false)
  expect(wrapper.text()).not.toContain('教师 ZIP 已生成')
  expect(clickDownload).not.toHaveBeenCalled()
})

it('下载中关闭预览，迟到文件不会触发浏览器下载', async () => {
  const { wrapper } = await render(); await open(wrapper); await generate(wrapper)
  const gate = deferred(); fetchMock.mockReturnValueOnce(gate.promise)
  await button(wrapper, '下载 ZIP').trigger('click')
  expect(button(wrapper, '正在下载…').element.disabled).toBe(true)
  await wrapper.get('[aria-label="关闭打包预览"]').trigger('click')
  gate.resolve({ ok: true, status: 200, blob: async () => new Blob(['ZIPDATA']) }); await flushPromises()
  expect(clickDownload).not.toHaveBeenCalled()
})

it('手机入口不再隐藏，长文件清单在独立可滚动对话框内且能键盘关闭', async () => {
  const { wrapper } = await render()
  expect(button(wrapper, '打包预览').classes()).not.toContain('desktop-only')
  await open(wrapper)
  expect(wrapper.get('[role=dialog]').classes()).toContain('export-modal')
  expect(wrapper.get('[aria-label="教师 ZIP 文件清单"]').findAll('li')).toHaveLength(3)
  await wrapper.get('[role=dialog]').trigger('keydown', { key: 'Escape' })
  expect(wrapper.find('[role=dialog]').exists()).toBe(false)
})


