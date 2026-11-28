import { mount, flushPromises } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { createHash, webcrypto } from 'node:crypto'
import { Blob as NodeBlob } from 'node:buffer'
import AccountSettings from './AccountSettings.vue'
import StorageOverview from './StorageOverview.vue'
import { auth, initializeAuth, login, logout } from './authClient'
import { configureAdminTransport, invalidateAdminRequests } from './adminApi'
import { accountRequest, accountJsonRequest } from './adminApi'
import { downloadAccountExport, getAccountExport } from './accountApi'

const response = (data, status = 200) => ({ ok: status >= 200 && status < 300, status, json: async () => data })
const deferred = () => { let resolve; const promise = new Promise(done => { resolve = done }); return { promise, resolve } }
const password = 'Synthetic account password 2026!'
const policy = { version: 'stage05e-local-draft-v1', automatic_deletion: false, retention_days: null, backup_retention_days: null, message: '注销确认后立即冻结访问，数据与备份保留；实际清理期限待 Leader 批准。' }
const storage = { total_bytes: 4096, student_upload_bytes: 1024, excel_bytes: 1024, export_bytes: 2048, other_bytes: 0, project_upload_limit_bytes: 1073741824, remaining_bytes: 1024 ** 3 - 4096, quota: { max_storage_bytes: 1024 ** 3, max_projects: 10, max_active_projects: 3 }, projects: { total: 2, active: 1 } }
const zipBytes = new Uint8Array([80, 75, 3, 4, 50, 48, 50, 54])
const ready = { id: 'export-a', status: 'ready', filename: '我的数据.zip', size_bytes: zipBytes.length, sha256: createHash('sha256').update(zipBytes).digest('hex'), download_url: 'https://untrusted.invalid/private.zip' }
let fetchMock, wrappers = [], owner, exportState, anchorClick
const session = user => ({ user: { id: `user-${user}`, email: `${user}@example.test`, email_verified: true }, workspace: { id: `workspace-${user}` }, scope: 'full', csrf_token: `csrf-${user}` })
function server(url, options = {}) {
  if (url === '/api/config') return response({ auth_enabled: true, auth_method: 'email', registration_enabled: false, operations_enabled: true })
  if (url === '/api/auth/csrf') return response({ csrf_token: 'csrf-preauth' })
  if (url === '/api/auth/login') { owner = JSON.parse(options.body).email.split('@')[0]; return response(session(owner)) }
  if (url === '/api/auth/logout' || url === '/api/auth/logout-all' || url === '/api/auth/password/change') return response(null, 204)
  if (url === '/api/auth/reauthenticate') return response(null, 204)
  if (url === '/api/auth/sessions') return response([
    { id: `session-${owner}-current`, current: true, device_label: '浏览器会话', created_at: 1792810000, last_seen_at: 1792810060 },
    { id: `session-${owner}-other`, current: false, device_label: '另一浏览器', created_at: 1792800000, last_seen_at: 1792810000 },
  ])
  if (url.startsWith('/api/auth/sessions/')) return response(null, 204)
  if (url === '/api/admin/storage') return response(storage)
  if (url === '/api/account/summary') return response({ email: `${owner}@example.test`, workspace_id: `workspace-${owner}`, status: 'active', usage: storage, retention_policy: policy })
  if (url === '/api/account/exports') return response(exportState === 'ready' ? ready : { id: `export-${owner}`, status: 'queued' }, 202)
  if (url === '/api/account/exports/export-a') return response(exportState === 'ready' ? ready : { id: 'export-a', status: 'running' })
  if (url === '/api/account/exports/export-a/download') return { ok: true, status: 200, blob: async () => new Blob([zipBytes]) }
  if (url === '/api/account/closure/request') return response({ request_id: 'request-a', confirmation: '注销并冻结', retention_policy: policy })
  if (url === '/api/account/closure/confirm') return response({ status: 'frozen' }, 202)
  return response({}, 404)
}
beforeEach(async () => {
  owner = ''; exportState = 'queued'
  configureAdminTransport(false)
  Object.assign(auth, { mode: 'legacy', configStatus: 'idle', status: 'idle', user: null, workspace: null, error: '', registrationEnabled: false, operationsEnabled: false })
  vi.stubGlobal('fetch', fetchMock = vi.fn(server))
  vi.stubGlobal('crypto', webcrypto); vi.stubGlobal('Blob', NodeBlob)
  vi.stubGlobal('URL', class extends URL { static createObjectURL = vi.fn(() => 'blob:account-data'); static revokeObjectURL = vi.fn() })
  anchorClick = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
  await initializeAuth(); await login('a@example.test', password)
})
afterEach(async () => {
  wrappers.forEach(wrapper => wrapper.unmount()); wrappers = []
  invalidateAdminRequests(); await flushPromises(); vi.restoreAllMocks(); vi.unstubAllGlobals(); vi.useRealTimers()
})
async function render(component = AccountSettings) {
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/admin/account', component: AccountSettings }, { path: '/auth/login', component: { template: '<p>登录</p>' } }] })
  await router.push('/admin/account'); await router.isReady()
  const wrapper = mount(component, { global: { plugins: [router] } }); wrappers.push(wrapper); await flushPromises()
  return { wrapper, router }
}
const button = (wrapper, text) => wrapper.findAll('button').find(item => item.text() === text)
const calls = (path, method = 'POST') => fetchMock.mock.calls.filter(([url, options]) => url === path && options?.method === method)

it('账号页显示当前邮箱、独立容量与设备，不显示跨租户入口或虚假删除期限', async () => {
  const { wrapper } = await render()
  expect(wrapper.text()).toContain('a@example.test'); expect(wrapper.text()).toContain('邮箱已验证')
  expect(wrapper.text()).toContain('4.0 KB / 1.00 GB'); expect(wrapper.text()).toContain('项目 2 / 10'); expect(wrapper.text()).toContain('进行中 1 / 3')
  expect(wrapper.text()).toContain('当前设备'); expect(wrapper.text()).toContain('另一浏览器')
  expect(wrapper.text()).toContain('实际删除期限待批准'); expect(wrapper.text()).toContain('数据与备份仍保留')
  expect(wrapper.findAll('a').some(item => /[?&]workspace/.test(item.attributes('href') || ''))).toBe(false)
})

it('未启用运营时仍有改密和会话，不请求或展示注销导出能力', async () => {
  auth.operationsEnabled = false
  const { wrapper } = await render()
  expect(wrapper.text()).toContain('修改密码'); expect(wrapper.text()).toContain('退出所有设备')
  expect(wrapper.text()).not.toContain('导出我的数据'); expect(wrapper.text()).not.toContain('申请注销')
  expect(fetchMock.mock.calls.some(([url]) => url.startsWith('/api/account/'))).toBe(false)
})

it('配额错误不虚构正常额度，兼容旧版无quota响应', async () => {
  fetchMock.mockImplementation((url, options) => url === '/api/admin/storage' ? response({ ...storage, quota: { ...storage.quota, max_projects: -1 } }) : server(url, options))
  const { wrapper } = await render(StorageOverview)
  expect(wrapper.get('[role=alert]').text()).toContain('容量配额未能确认'); expect(wrapper.find('dl').exists()).toBe(false)
  fetchMock.mockImplementation((url, options) => {
    if (url !== '/api/admin/storage') return server(url, options)
    const { quota, projects, remaining_bytes, ...legacy } = storage
    return response(legacy)
  })
  await button(wrapper, '刷新').trigger('click'); await flushPromises()
  expect(wrapper.text()).toContain('文件总占用4.0 KB'); expect(wrapper.find('progress').exists()).toBe(false)
})

it('零额度是有效政策，临时权益包独立列示且不重复算入其他文件', async () => {
  fetchMock.mockImplementation((url, options) => url === '/api/admin/storage' ? response({ ...storage, total_bytes: 8192, other_bytes: 4096, account_export_bytes: 4096, ordinary_used_bytes: 4096, remaining_bytes: 0, quota: { ...storage.quota, max_storage_bytes: 0, max_projects: 0, max_active_projects: 0 } }) : server(url, options))
  const { wrapper } = await render(StorageOverview)
  expect(wrapper.find('[role=alert]').exists()).toBe(false)
  expect(wrapper.text()).toContain('4.0 KB / 0 B'); expect(wrapper.text()).toContain('文件总占用8.0 KB')
  expect(wrapper.text()).toContain('临时数据导出4.0 KB'); expect(wrapper.text()).not.toContain('其他文件')
  expect(wrapper.get('progress').attributes('max')).toBe('1'); expect(wrapper.text()).toContain('独立预算')
})

it('修改密码校验确认值，成功后清空身份和所有密码并返回登录', async () => {
  const { wrapper, router } = await render()
  await wrapper.get('#account-current-password').setValue(password)
  await wrapper.get('#account-new-password').setValue('weak'); await wrapper.get('#account-password-confirmation').setValue('weak')
  await wrapper.get('form').trigger('submit'); await flushPromises()
  expect(wrapper.get('[role=alert]').text()).toContain('15–128'); expect(calls('/api/auth/password/change')).toHaveLength(0)
  await wrapper.get('#account-new-password').setValue(`${password} changed`); await wrapper.get('#account-password-confirmation').setValue(`${password} changed`)
  await wrapper.get('form').trigger('submit'); await flushPromises()
  expect(JSON.parse(calls('/api/auth/password/change')[0][1].body)).toEqual({ current_password: password, new_password: `${password} changed` })
  expect(auth.user).toBeNull(); expect(router.currentRoute.value.path).toBe('/auth/login')
  expect(wrapper.find('input[type=password]').exists()).toBe(false)
})

it('当前密码错误不能误报成功或清空仍有效的登录，输入密码会清理', async () => {
  fetchMock.mockImplementation((url, options) => url === '/api/auth/password/change' ? response({ error: { code: 'invalid_credentials', message: '密码不正确' } }, 401) : server(url, options))
  const { wrapper } = await render()
  await wrapper.get('#account-current-password').setValue('wrong')
  await wrapper.get('#account-new-password').setValue(password); await wrapper.get('#account-password-confirmation').setValue(password)
  await wrapper.get('form').trigger('submit'); await flushPromises()
  expect(wrapper.get('[role=alert]').text()).toContain('密码不正确'); expect(auth.user.id).toBe('user-a')
  expect(wrapper.get('#account-current-password').element.value).toBe(''); expect(wrapper.get('#account-new-password').element.value).toBe('')
})

it('退出所有设备先现场密码验证，失败不得调用logout-all', async () => {
  fetchMock.mockImplementation((url, options) => url === '/api/auth/reauthenticate' ? response({ error: { code: 'invalid_credentials', message: '密码不正确' } }, 401) : server(url, options))
  const { wrapper } = await render()
  await wrapper.get('#account-all-password').setValue('wrong'); await wrapper.findAll('form')[1].trigger('submit'); await flushPromises()
  expect(calls('/api/auth/logout-all')).toHaveLength(0); expect(auth.user.id).toBe('user-a')
  fetchMock.mockImplementation(server)
  await wrapper.get('#account-all-password').setValue(password); await wrapper.findAll('form')[1].trigger('submit'); await flushPromises()
  expect(calls('/api/auth/reauthenticate')).toHaveLength(2); expect(calls('/api/auth/logout-all')).toHaveLength(1); expect(auth.user).toBeNull()
})

it('撤销其他会话后刷新列表，撤销当前会话退出本页', async () => {
  const { wrapper, router } = await render()
  await wrapper.findAll('.session-list button')[1].trigger('click'); await flushPromises()
  expect(calls('/api/auth/sessions/session-a-other', 'DELETE')).toHaveLength(1)
  expect(wrapper.text()).toContain('该会话已退出'); expect(auth.user.id).toBe('user-a')
  await wrapper.findAll('.session-list button')[0].trigger('click'); await flushPromises()
  expect(auth.user).toBeNull(); expect(router.currentRoute.value.path).toBe('/auth/login')
})

it('导出先显示排队，显式刷新就绪后校验同域下载，不接受响应任意download_url', async () => {
  const { wrapper } = await render()
  await button(wrapper, '申请数据导出').trigger('click'); await flushPromises()
  expect(wrapper.text()).toContain('等待导出'); expect(button(wrapper, '申请数据导出').element.disabled).toBe(true)
  expect(button(wrapper, '下载数据 ZIP')).toBeUndefined()
  exportState = 'ready'; await button(wrapper, '刷新状态').trigger('click'); await flushPromises()
  expect(wrapper.text()).toContain('导出已就绪')
  await button(wrapper, '下载数据 ZIP').trigger('click'); await vi.waitFor(() => expect(anchorClick).toHaveBeenCalledOnce())
  expect(fetchMock.mock.calls.some(([url]) => url === ready.download_url)).toBe(false)
  const call = fetchMock.mock.calls.find(([url]) => url === '/api/account/exports/export-a/download')
  expect(call[1]).toMatchObject({ credentials: 'same-origin', cache: 'no-store' }); expect(call[1].headers.Authorization).toBeUndefined()
  expect(wrapper.text()).toContain('浏览器下载列表'); expect(URL.createObjectURL).toHaveBeenCalledOnce()
})

it.each(['size', 'sha'])('数据包%s不匹配时拒绝下载，不能提示已保存', async invalid => {
  const receipt = { ...ready, ...(invalid === 'size' ? { size_bytes: 999 } : { sha256: '0'.repeat(64) }) }
  await expect(downloadAccountExport(receipt)).rejects.toThrow(invalid === 'size' ? '完整获取' : '校验失败')
  expect(URL.createObjectURL).not.toHaveBeenCalled(); expect(anchorClick).not.toHaveBeenCalled()
})

it('不能用另一导出id的响应替换本任务', async () => {
  fetchMock.mockImplementation((url, options) => url === '/api/account/exports/export-a' ? response({ ...ready, id: 'export-b' }) : server(url, options))
  await expect(getAccountExport('export-a')).rejects.toThrow('状态未能确认')
})

it('任务刷新不重叠，较早状态不能覆盖已经就绪的结果', async () => {
  const gate = deferred()
  fetchMock.mockImplementation((url, options) => url === '/api/account/exports/export-a' ? gate.promise : server(url, options))
  const { wrapper } = await render()
  await button(wrapper, '申请数据导出').trigger('click'); await flushPromises()
  await button(wrapper, '刷新状态').trigger('click'); await button(wrapper, '刷新状态').trigger('click'); await flushPromises()
  expect(fetchMock.mock.calls.filter(([url]) => url === '/api/account/exports/export-a')).toHaveLength(1)
  gate.resolve(response(ready)); await flushPromises()
  expect(wrapper.text()).toContain('导出已就绪'); expect(button(wrapper, '下载数据 ZIP')).toBeDefined()
})

it('注销申请只展示冻结告知，正确文字和再次密码确认后才撤销身份', async () => {
  const { wrapper, router } = await render()
  await button(wrapper, '申请注销').trigger('click'); await flushPromises()
  expect(calls('/api/account/closure/confirm')).toHaveLength(0)
  expect(wrapper.text()).toContain('再次验证当前密码'); expect(wrapper.text()).toContain('数据与备份保留')
  await wrapper.get('#account-closure-password').setValue(password)
  await wrapper.get('#account-closure-confirmation').setValue('删除')
  expect(button(wrapper, '确认注销并冻结').element.disabled).toBe(true)
  await wrapper.get('#account-closure-confirmation').setValue('注销并冻结')
  await wrapper.get('.closure-form').trigger('submit'); await flushPromises()
  const call = calls('/api/account/closure/confirm')[0][1]
  expect(JSON.parse(call.body)).toEqual({ request_id: 'request-a', password, confirmation: '注销并冻结' })
  expect(call.headers['X-CSRF-Token']).toBe('csrf-a'); expect(auth.user).toBeNull(); expect(router.currentRoute.value.path).toBe('/auth/login')
})

it('取消注销会清除密码与确认文字且不发确认请求', async () => {
  const { wrapper } = await render()
  await button(wrapper, '申请注销').trigger('click'); await flushPromises()
  await wrapper.get('#account-closure-password').setValue(password); await wrapper.get('#account-closure-confirmation').setValue('注销并冻结')
  await button(wrapper, '取消').trigger('click'); await flushPromises()
  expect(wrapper.find('#account-closure-password').exists()).toBe(false); expect(calls('/api/account/closure/confirm')).toHaveLength(0)
  await button(wrapper, '申请注销').trigger('click'); await flushPromises()
  expect(wrapper.get('#account-closure-password').element.value).toBe(''); expect(wrapper.get('#account-closure-confirmation').element.value).toBe('')
})

it('注销密码错误保留有效会话，清空密码且允许重新确认', async () => {
  fetchMock.mockImplementation((url, options) => url === '/api/account/closure/confirm' ? response({ error: { code: 'invalid_credentials', message: '密码或确认文字不正确' } }, 401) : server(url, options))
  const { wrapper } = await render()
  await button(wrapper, '申请注销').trigger('click'); await flushPromises()
  await wrapper.get('#account-closure-password').setValue('wrong'); await wrapper.get('#account-closure-confirmation').setValue('注销并冻结')
  await wrapper.get('.closure-form').trigger('submit'); await flushPromises()
  expect(auth.user.id).toBe('user-a'); expect(wrapper.get('[role=alert]').text()).toContain('密码或确认文字不正确')
  expect(wrapper.get('#account-closure-password').element.value).toBe(''); expect(wrapper.get('#account-closure-confirmation').element.value).toBe('注销并冻结')
})

it('账号summary错误归属时不能开启导出与注销', async () => {
  fetchMock.mockImplementation((url, options) => url === '/api/account/summary' ? response({ email: 'b@example.test', workspace_id: 'workspace-b', status: 'active', retention_policy: policy }) : server(url, options))
  const { wrapper } = await render()
  expect(wrapper.get('[role=alert]').text()).toContain('账号信息未能确认')
  expect(button(wrapper, '申请数据导出').element.disabled).toBe(true); expect(button(wrapper, '申请注销').element.disabled).toBe(true)
})

it('切换账号立即清理会话、密码、额度和待导出状态，迟到summary不可回填', async () => {
  const gate = deferred()
  fetchMock.mockImplementation((url, options) => url === '/api/account/summary' ? gate.promise : server(url, options))
  const { wrapper } = await render()
  await wrapper.get('#account-current-password').setValue(password)
  await login('b@example.test', password)
  expect(wrapper.get('#account-current-password').element.value).toBe(''); expect(wrapper.findAll('.session-list li')).toHaveLength(0)
  expect(wrapper.text()).not.toContain('4.0 KB'); expect(wrapper.text()).not.toContain('另一浏览器')
  gate.resolve(response({ email: 'a@example.test', workspace_id: 'workspace-a', status: 'active', retention_policy: policy })); await flushPromises()
  expect(button(wrapper, '申请数据导出').element.disabled).toBe(true); expect(wrapper.text()).not.toContain('a@example.test')
})

it('下载响应读取中退出后不生成Blob链接或触发下载', async () => {
  exportState = 'ready'
  const gate = deferred()
  fetchMock.mockImplementation((url, options) => url.endsWith('/exports/export-a/download') ? { ok: true, status: 200, blob: () => gate.promise } : server(url, options))
  const { wrapper } = await render(); await button(wrapper, '申请数据导出').trigger('click'); await flushPromises()
  await button(wrapper, '下载数据 ZIP').trigger('click'); await flushPromises()
  await logout(); gate.resolve(new Blob([zipBytes])); await flushPromises()
  expect(anchorClick).not.toHaveBeenCalled(); expect(URL.createObjectURL).not.toHaveBeenCalled(); expect(wrapper.text()).not.toContain('导出已就绪')
})

it('账号API写入复用CSRF，401清除身份且不自动重放申请', async () => {
  await accountJsonRequest('/exports', 'POST', {})
  expect(calls('/api/account/exports')[0][1]).toMatchObject({ credentials: 'same-origin', headers: { 'X-CSRF-Token': 'csrf-a' } })
  fetchMock.mockResolvedValueOnce(response({ error: { code: 'authentication_required', message: '登录已失效' } }, 401))
  await expect(accountRequest('/summary')).rejects.toMatchObject({ status: 401 })
  expect(auth.user).toBeNull(); expect(calls('/api/account/exports')).toHaveLength(1)
})
