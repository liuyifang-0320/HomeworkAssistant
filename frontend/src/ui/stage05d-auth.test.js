import { mount, flushPromises } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import AuthPage from './AuthPage.vue'
import AdminLayout from './AdminLayout.vue'
import { auth, initializeAuth, login, logout, resetPassword } from './authClient'
import { configureAdminTransport, request, jsonRequest, invalidateAdminRequests } from './adminApi'
import * as admin from './store'
import { publicRequest } from './studentApi'

const response = (data, status = 200) => ({ ok: status >= 200 && status < 300, status, json: async () => data })
const deferred = () => { let resolve; const promise = new Promise(done => { resolve = done }); return { promise, resolve } }
const password = 'Local review password 2026!'
const mailToken = 'synthetic_token_for_local_review_1234567890123'
const config = { auth_enabled: true, auth_method: 'email', registration_enabled: true, privacy_version: 'local-review-v1', terms_version: 'local-review-v1', public_base_url: null }
const session = owner => ({ user: { id: `user-${owner}`, email: `${owner}@example.test`, email_verified: true }, workspace: { id: `workspace-${owner}` }, scope: 'full', csrf_token: `csrf-${owner}`, session_expires_at: '2099-01-01T00:00:00Z' })
let fetchMock, owner, wrappers = [], channels = []
function server(url, options = {}) {
  if (url === '/api/config') return response(config)
  if (url === '/api/auth/csrf') return response({ csrf_token: 'csrf-preauth', authenticated: !!owner })
  if (url === '/api/auth/me') return owner ? response(session(owner)) : response({ error: { code: 'authentication_required', message: '请登录' } }, 401)
  if (url === '/api/auth/login') { owner = JSON.parse(options.body).email.split('@')[0]; return response(session(owner)) }
  if (url === '/api/auth/logout' || url === '/api/auth/password/reset') { owner = ''; return response(null, 204) }
  if (url === '/api/auth/register' || url === '/api/auth/verification/resend') return response({ message: '如符合条件，验证邮件将发送' }, 202)
  if (url === '/api/auth/password/forgot') return response({ message: '如符合条件，重置邮件将发送' }, 202)
  if (url === '/api/auth/verify-email') return response({ verified: true, next: 'login' })
  if (url === '/api/admin/course-tables') return response([])
  if (url === '/api/admin/projects') return response(owner ? [{ id: `project-${owner}`, name: `项目${owner}`, status: 'active', public_token: `public-${owner}` }] : [])
  if (url === '/api/admin/projects/drafts/current') return response(null)
  if (url.startsWith('/api/public/')) return response({ public: true })
  return response({}, 204)
}
beforeEach(() => {
  owner = ''
  sessionStorage.clear(); localStorage.clear()
  configureAdminTransport(false)
  Object.assign(auth, { mode: 'legacy', configStatus: 'idle', status: 'idle', user: null, workspace: null, error: '', registrationEnabled: false })
  fetchMock = vi.fn(server); vi.stubGlobal('fetch', fetchMock)
  vi.stubGlobal('BroadcastChannel', class { constructor() { channels.push(this) } postMessage = vi.fn() })
})
afterEach(async () => {
  wrappers.forEach(wrapper => wrapper.unmount()); wrappers = []
  invalidateAdminRequests(); await flushPromises(); vi.restoreAllMocks(); vi.unstubAllGlobals(); vi.useRealTimers()
})
async function render(path, component = AuthPage) {
  const router = createRouter({ history: createMemoryHistory(), routes: [
    ...['login', 'register', 'verify-email', 'forgot-password', 'reset-password'].map(page => ({ path: `/auth/${page}`, component: AuthPage })),
    { path: '/admin', component: { template: '<p>管理首页</p>' } },
  ] })
  await router.push(path); await router.isReady()
  const wrapper = mount(component, { global: { plugins: [router] } }); wrappers.push(wrapper)
  await flushPromises(); return { wrapper, router }
}
const writes = path => fetchMock.mock.calls.filter(([url, options]) => url === `/api/auth${path}` && options.method === 'POST')
const submit = async wrapper => { await wrapper.get('form').trigger('submit'); await flushPromises() }
async function signIn(value = 'a') { await initializeAuth(); await login(`${value}@example.test`, password); await admin.connectSession() }

it('明确关闭认证才保留旧凭证连接，配置失败不能回退旧连接', async () => {
  sessionStorage.setItem('homework-admin-credential', 'legacy-local-review')
  fetchMock.mockImplementation((url, options) => url === '/api/config' ? response({ ...config, auth_enabled: false, registration_enabled: false }) : server(url, options))
  await initializeAuth(); await admin.connect()
  expect(auth.mode).toBe('legacy'); expect(admin.connection.ready).toBe(true)
  expect(fetchMock.mock.calls.find(([url]) => url === '/api/admin/projects')[1]).toMatchObject({ credentials: 'omit', headers: { Authorization: 'Bearer legacy-local-review' } })
  auth.configStatus = 'idle'; fetchMock.mockResolvedValue(response({}, 500))
  await expect(initializeAuth()).rejects.toThrow('登录配置')
  const { wrapper } = await render('/admin', AdminLayout)
  expect(wrapper.find('#admin-credential').exists()).toBe(false); expect(wrapper.text()).toContain('无法读取登录配置')
})

it.each([{}, { auth_enabled: true }, { auth_enabled: 'false', registration_enabled: false }])('缺少或错误认证配置%j不得开放旧凭证入口', async value => {
  fetchMock.mockImplementation((url, options) => url === '/api/config' ? response(value) : server(url, options))
  await expect(initializeAuth()).rejects.toThrow('登录配置')
  expect(auth.mode).toBe('unavailable'); expect(auth.configStatus).toBe('error')
  const { wrapper } = await render('/auth/login')
  expect(wrapper.find('form').exists()).toBe(false); expect(wrapper.text()).toContain('无法读取登录配置')
  expect(fetchMock.mock.calls.some(([url]) => url.startsWith('/api/admin/'))).toBe(false)
})

it('Cookie认证不在JS存储保存密码、session或CSRF，并清除旧Bearer', async () => {
  sessionStorage.setItem('homework-admin-credential', 'legacy-secret'); localStorage.setItem('homework-admin-credential', 'legacy-secret')
  await signIn()
  expect(auth.user.id).toBe('user-a'); expect(auth.workspace.id).toBe('workspace-a')
  expect(sessionStorage.length).toBe(0); expect(localStorage.length).toBe(0)
  await jsonRequest('/projects/drafts', 'POST', {})
  const call = fetchMock.mock.calls.at(-1)[1]
  expect(call).toMatchObject({ credentials: 'same-origin', cache: 'no-store', headers: { 'X-CSRF-Token': 'csrf-a' } })
  expect(call.headers.Authorization).toBeUndefined()
  await expect(admin.connect('legacy-secret')).rejects.toThrow('邮箱和密码')
})

it('匿名登录、注册与找回同样使用内存preauth CSRF和同源Cookie', async () => {
  const { wrapper } = await render('/auth/login')
  await wrapper.get('#auth-email').setValue('a@example.test'); await wrapper.get('#auth-password').setValue(password); await submit(wrapper)
  const call = writes('/login')[0][1]
  expect(call).toMatchObject({ credentials: 'same-origin', headers: { 'X-CSRF-Token': 'csrf-preauth' } })
  expect(call.headers.Authorization).toBeUndefined()
})

it('管理员已登录时学生公开请求仍不携带Cookie或管理认证头', async () => {
  await signIn(); await publicRequest('synthetic-public')
  expect(fetchMock.mock.calls.at(-1)[1].credentials).toBe('omit')
  expect(fetchMock.mock.calls.at(-1)[1].headers).toBeUndefined()
})

it('401立即清空旧账号项目、课程、草稿和待创建状态', async () => {
  await signIn(); admin.state.courses = [{ id: 'private-a' }]; admin.saveDraft({ ...admin.freshDraft(), name: 'A草稿' }); admin.creationStatus.pending = true
  fetchMock.mockResolvedValueOnce(response({ error: { code: 'authentication_required', message: '登录失效' } }, 401))
  await expect(request('/projects')).rejects.toMatchObject({ status: 401 })
  expect(admin.state).toMatchObject({ courses: [], projects: [], draft: null, draftId: null })
  expect(admin.connection.ready).toBe(false); expect(admin.draftStatus.dirty).toBe(false); expect(admin.creationStatus.pending).toBe(false)
  expect(auth.user).toBeNull(); expect(auth.status).toBe('anonymous')
  await new Promise(resolve => setTimeout(resolve, 250))
  expect(fetchMock.mock.calls.filter(([url, options]) => url === '/api/admin/projects/drafts' && options.method === 'POST')).toHaveLength(0)
})

it('切换B登录会中止A请求，迟到列表不能回填B视图', async () => {
  await signIn(); const gate = deferred()
  fetchMock.mockReturnValueOnce(gate.promise)
  const stale = admin.refreshProjects().catch(error => error)
  await login('b@example.test', password); await admin.connectSession()
  gate.resolve(response([{ id: 'private-a', name: 'A私有项目' }])); const error = await stale
  expect(error.cancelled).toBe(true); expect(admin.state.projects.map(item => item.id)).toEqual(['project-b'])
  expect(auth.user.id).toBe('user-b')
})

it('旧账号草稿创建响应迟到时不得在B账号继续PUT或生成项目', async () => {
  await signIn(); const gate = deferred()
  fetchMock.mockImplementation((url, options) => url === '/api/admin/projects/drafts' ? gate.promise : server(url, options))
  admin.saveDraft({ ...admin.freshDraft(), name: 'A尚未保存' })
  const stale = admin.flushDraft().catch(error => error); await flushPromises()
  await login('b@example.test', password); await admin.connectSession()
  gate.resolve(response({ id: 'draft-a', payload: {}, updated_at: '2026-10-23T00:00:00Z' })); expect((await stale).cancelled).toBe(true)
  expect(admin.state.draft).toBeNull(); expect(admin.state.draftId).toBeNull(); expect(admin.draftStatus.error).toBe('')
  expect(fetchMock.mock.calls.some(([, options]) => options.method === 'PUT')).toBe(false)
})

it('退出后迟到的下载Blob被丢弃，不能触发A文件下载', async () => {
  await signIn(); const gate = deferred(), createObjectURL = vi.fn()
  vi.stubGlobal('URL', class extends URL { static createObjectURL = createObjectURL })
  fetchMock.mockResolvedValueOnce({ ok: true, status: 200, blob: () => gate.promise })
  const download = admin.downloadWorkbook({ id: 'table-a', name: 'A名单' }).catch(error => error); await flushPromises()
  await logout(); gate.resolve(new Blob(['private-a'])); expect((await download).cancelled).toBe(true)
  expect(createObjectURL).not.toHaveBeenCalled(); expect(admin.state.projects).toEqual([]); expect(auth.user).toBeNull()
})

it('其他标签页的会话变化会立即清理当前账号数据', async () => {
  await signIn()
  const channel = channels[0]
  expect(channel).toBeDefined()
  channel.onmessage({ data: { type: 'session-changed' } }); expect(admin.state.projects).toEqual([]); expect(auth.user).toBeNull()
})

it('注册第一步只发送邮箱和本地同意版本，统一邮件提示并保留重发入口', async () => {
  const { wrapper } = await render('/auth/register')
  expect(wrapper.find('input[type=password]').exists()).toBe(false)
  await wrapper.get('#auth-email').setValue('a@example.test'); await submit(wrapper)
  expect(writes('/register')).toHaveLength(0); expect(wrapper.text()).toContain('请确认邮箱')
  await wrapper.get('input[type=checkbox]').setValue(true); await submit(wrapper)
  expect(JSON.parse(writes('/register')[0][1].body)).toEqual({ email: 'a@example.test', privacy_version: 'local-review-v1', terms_version: 'local-review-v1' })
  expect(wrapper.text()).toContain('如符合条件，验证邮件将发送')
  await wrapper.findAll('button').find(item => item.text() === '重新发送验证邮件').trigger('click'); await flushPromises()
  expect(writes('/verification/resend')).toHaveLength(1)
})

it('验证链接GET只展示设密码，立即清fragment；明确提交后验证且不自动登录', async () => {
  const { wrapper, router } = await render(`/auth/verify-email#token=${mailToken}`)
  expect(router.currentRoute.value.hash).toBe(''); expect(writes('/verify-email')).toHaveLength(0)
  await wrapper.get('#auth-password').setValue(password); await wrapper.get('#auth-confirmation').setValue(password)
  await wrapper.get('input[type=checkbox]').setValue(true); await submit(wrapper)
  expect(JSON.parse(writes('/verify-email')[0][1].body)).toMatchObject({ token: mailToken, new_password: password })
  expect(wrapper.text()).toContain('邮箱已验证，请登录'); expect(writes('/login')).toHaveLength(0); expect(auth.user).toBeNull()
  expect(wrapper.find('input[type=password]').exists()).toBe(false)
})

it.each([['弱口令', 'weak', 'weak', '15–128'], ['确认不一致', password, `${password}不同`, '不一致']])('设置密码先校验%s，不发无效验证请求', async (_, value, confirmation, message) => {
  const { wrapper } = await render(`/auth/verify-email#token=${mailToken}`)
  await wrapper.get('#auth-password').setValue(value); await wrapper.get('#auth-confirmation').setValue(confirmation); await wrapper.get('input[type=checkbox]').setValue(true); await submit(wrapper)
  expect(wrapper.text()).toContain(message); expect(writes('/verify-email')).toHaveLength(0)
})

it('未开放注册同时拦注册页和已收到的验证链接', async () => {
  fetchMock.mockImplementation((url, options) => url === '/api/config' ? response({ ...config, registration_enabled: false }) : server(url, options))
  const registration = await render('/auth/register'); expect(registration.wrapper.text()).toContain('当前未开放注册'); expect(registration.wrapper.find('form').exists()).toBe(false)
  const verification = await render(`/auth/verify-email#token=${mailToken}`); expect(verification.wrapper.text()).toContain('当前未开放注册'); expect(verification.router.currentRoute.value.hash).toBe('')
  expect(writes('/register')).toHaveLength(0); expect(writes('/verify-email')).toHaveLength(0)
})

it('找回密码使用统一提示，不显示账号是否存在', async () => {
  const { wrapper } = await render('/auth/forgot-password')
  await wrapper.get('#auth-email').setValue('unknown@example.test'); await submit(wrapper)
  expect(wrapper.text()).toContain('如符合条件，重置邮件将发送')
  expect(JSON.parse(writes('/password/forgot')[0][1].body)).toEqual({ email: 'unknown@example.test' })
})

it('切换认证页面后旧注册响应不能清除新页面正在输入的密码', async () => {
  const gate = deferred()
  fetchMock.mockImplementation((url, options) => url === '/api/auth/register' ? gate.promise : server(url, options))
  const { wrapper, router } = await render('/auth/register')
  await wrapper.get('#auth-email').setValue('a@example.test'); await wrapper.get('input[type=checkbox]').setValue(true)
  await wrapper.get('form').trigger('submit'); await flushPromises()
  await router.push('/auth/login'); await flushPromises()
  await wrapper.get('#auth-password').setValue(password)
  gate.resolve(response({ message: '如符合条件，验证邮件将发送' }, 202)); await flushPromises()
  expect(wrapper.get('#auth-password').element.value).toBe(password)
  expect(wrapper.text()).not.toContain('验证邮件将发送')
  expect(wrapper.get('button').element.disabled).toBe(false)
})

it('重置链接GET不消费，POST成功撤本页旧身份并要求重新登录', async () => {
  await signIn()
  const { wrapper, router } = await render(`/auth/reset-password#token=${mailToken}`)
  expect(router.currentRoute.value.hash).toBe(''); expect(writes('/password/reset')).toHaveLength(0)
  await wrapper.get('#auth-password').setValue(password); await wrapper.get('#auth-confirmation').setValue(password); await submit(wrapper)
  expect(wrapper.text()).toContain('密码已重置，请重新登录'); expect(auth.user).toBeNull(); expect(admin.state.projects).toEqual([])
  expect(writes('/login')).toHaveLength(1)
})

it('失效验证或重置令牌显示中性错误，不能误报成功', async () => {
  const { wrapper } = await render(`/auth/reset-password#token=${mailToken}`)
  await wrapper.get('#auth-password').setValue(password); await wrapper.get('#auth-confirmation').setValue(password)
  fetchMock.mockImplementation((url, options) => url === '/api/auth/password/reset' ? response({ error: { code: 'token_invalid_or_expired', message: '链接无效或已失效' } }, 400) : server(url, options))
  await submit(wrapper)
  expect(wrapper.get('[role=alert]').text()).toContain('链接无效或已失效'); expect(wrapper.text()).not.toContain('密码已重置')
  expect(wrapper.get('#auth-password').element.value).toBe('')
})

it('CSRF拒绝不自动重放写操作，退出网络失败仍清理本页账号数据', async () => {
  await signIn()
  fetchMock.mockResolvedValueOnce(response({ error: { code: 'csrf_failed', message: '请刷新后重试' } }, 403))
  await expect(resetPassword(mailToken, password)).rejects.toMatchObject({ status: 403 })
  expect(writes('/password/reset')).toHaveLength(1)
  fetchMock.mockImplementation((url, options) => url === '/api/auth/logout' ? Promise.reject(new TypeError('offline')) : server(url, options))
  await expect(logout()).rejects.toThrow('无法连接'); expect(auth.user).toBeNull(); expect(admin.state.projects).toEqual([])
})
