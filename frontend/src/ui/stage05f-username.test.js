import { mount, flushPromises } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { Blob as NodeBlob } from 'node:buffer'
import AuthPage from './AuthPage.vue'
import AccountSettings from './AccountSettings.vue'
import RecoveryCodePanel from './RecoveryCodePanel.vue'
import { auth, initializeAuth, login, logout, restoreSession } from './authClient'
import { configureAdminTransport, invalidateAdminRequests } from './adminApi'
import * as admin from './store'

const response = (data, status = 200) => ({ ok: status >= 200 && status < 300, status, json: async () => data })
const deferred = () => { let resolve; const promise = new Promise(done => { resolve = done }); return { promise, resolve } }
const password = 'Local synthetic password 2026!'
const recovery = 'R'.repeat(43), nextRecovery = 'N'.repeat(43)
const config = { auth_enabled: true, registration_enabled: true, auth_method: 'username', email_enabled: false,
  operations_enabled: false, privacy_version: 'local-review-v1', terms_version: 'local-review-v1' }
const session = username => ({ user: { id: `user-${username}`, username, email: null, identity_method: 'username' },
  workspace: { id: `workspace-${username}` }, csrf_token: `csrf-${username}`, scope: 'full' })
let fetchMock, owner, wrappers = [], copyMock, anchorClick, channels = [], savedBlob
function server(url, options = {}) {
  if (url === '/api/config') return response(config)
  if (url === '/api/auth/csrf') return response({ csrf_token: 'preauth-csrf' })
  if (url === '/api/auth/me') return owner ? response(session(owner)) : response({ error: { code: 'authentication_required', message: '请登录' } }, 401)
  if (url === '/api/auth/register') { owner = JSON.parse(options.body).username; return response({ ...session(owner), recovery_code: recovery }, 201) }
  if (url === '/api/auth/login') { owner = JSON.parse(options.body).username; return response(session(owner)) }
  if (url === '/api/auth/logout') { owner = ''; return response(null, 204) }
  if (url === '/api/auth/recovery/reset') { owner = ''; return response({ recovery_code: nextRecovery, next: 'login' }) }
  if (url === '/api/auth/recovery/rotate') return response({ recovery_code: nextRecovery })
  if (url === '/api/auth/sessions') return response([])
  if (url === '/api/admin/course-tables') return response([])
  if (url === '/api/admin/projects') return response([{ id: `project-${owner}`, name: '合成项目', public_token: `public-${owner}` }])
  if (url === '/api/admin/projects/drafts/current') return response(null)
  if (url === '/api/admin/storage') return response({ total_bytes: 0, student_upload_bytes: 0, excel_bytes: 0, export_bytes: 0, other_bytes: 0, project_upload_limit_bytes: 1024 ** 3 })
  return response({}, 404)
}
beforeEach(() => {
  owner = ''; savedBlob = null
  sessionStorage.clear(); localStorage.clear(); configureAdminTransport(false)
  Object.assign(auth, { mode: 'legacy', authMethod: 'username', configStatus: 'idle', status: 'idle', user: null, workspace: null,
    error: '', registrationEnabled: false, operationsEnabled: false })
  vi.stubGlobal('fetch', fetchMock = vi.fn(server))
  vi.stubGlobal('navigator', { clipboard: { writeText: copyMock = vi.fn().mockResolvedValue() } })
  vi.stubGlobal('BroadcastChannel', class { constructor() { channels.push(this) } postMessage = vi.fn() })
  vi.stubGlobal('Blob', NodeBlob)
  vi.stubGlobal('URL', class extends URL {
    static createObjectURL = vi.fn(blob => { savedBlob = blob; return 'blob:local-recovery' })
    static revokeObjectURL = vi.fn()
  })
  anchorClick = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
})
afterEach(async () => {
  wrappers.forEach(wrapper => wrapper.unmount()); wrappers = []
  invalidateAdminRequests(); await flushPromises(); vi.restoreAllMocks(); vi.unstubAllGlobals(); vi.useRealTimers()
})
async function render(path = '/auth/register', component = AuthPage) {
  const router = createRouter({ history: createMemoryHistory(), routes: [
    ...['login', 'register', 'verify-email', 'forgot-password', 'reset-password'].map(page => ({ path: `/auth/${page}`, component: AuthPage })),
    { path: '/admin', component: { template: '<p>管理首页</p>' } }, { path: '/admin/account', component: AccountSettings },
  ] })
  await router.push(path); await router.isReady()
  const wrapper = mount(component, { global: { plugins: [router] } }); wrappers.push(wrapper)
  await flushPromises(); return { wrapper, router }
}
const calls = path => fetchMock.mock.calls.filter(([url, options]) => url === `/api/auth${path}` && options?.method === 'POST')
const button = (wrapper, text) => wrapper.findAll('button').find(item => item.text() === text)
async function fillSetup(wrapper, username = '合成管理员') {
  await wrapper.get('#auth-username').setValue(username)
  await wrapper.get('#auth-password').setValue(password)
  await wrapper.get('#auth-confirmation').setValue(password)
}
async function submit(wrapper) { await wrapper.get('form').trigger('submit'); await flushPromises() }
async function registration() { const rendered = await render(); await fillSetup(rendered.wrapper); await submit(rendered.wrapper); return rendered }

it('新服务明确声明用户名默认方式，不出现邮箱、手机号或验证码字段', async () => {
  const { wrapper } = await render()
  expect(auth.authMethod).toBe('username'); expect(wrapper.find('#auth-username').exists()).toBe(true)
  expect(wrapper.find('input[type=email]').exists()).toBe(false); expect(wrapper.find('#auth-confirmation').exists()).toBe(true)
  expect(wrapper.text()).not.toContain('验证邮件'); expect(wrapper.text()).not.toContain('验证码')
})

it('缺省auth_method保留真实旧邮箱合同，新用户名服务器必须明确声明', async () => {
  fetchMock.mockImplementation((url, options) => url === '/api/config' ? response({ ...config, auth_method: undefined }) : server(url, options))
  const { wrapper } = await render('/auth/login')
  expect(auth.authMethod).toBe('email'); expect(wrapper.find('#auth-email').exists()).toBe(true)
  expect(wrapper.find('#auth-username').exists()).toBe(false)
})

it('注册保留简明隐私说明，不编造主体或物理删除承诺，也不增加邮箱或复选框', async () => {
  const { wrapper } = await render()
  const details = wrapper.get('details.privacy-note')
  expect(details.get('summary').text()).toBe('隐私说明')
  expect(details.text()).toContain('学生姓名、学号及提交文件')
  expect(details.text()).toContain('注销后账号无法访问，已存数据会继续保留')
  expect(details.text()).toContain('请向部署者确认联系渠道和数据保留期限')
  expect(wrapper.find('input[type=email]').exists()).toBe(false); expect(wrapper.find('input[type=checkbox]').exists()).toBe(false)
})

it('注册提交用户名、密码确认与版本，成功已有会话但保存恢复码前不请求业务', async () => {
  const { wrapper, router } = await registration()
  expect(JSON.parse(calls('/register')[0][1].body)).toEqual({ username: '合成管理员', password, confirm_password: password,
    privacy_version: 'local-review-v1', terms_version: 'local-review-v1' })
  expect(auth.status).toBe('authenticated'); expect(auth.user.username).toBe('合成管理员')
  expect(wrapper.get('[data-testid=recovery-code]').text()).toBe(recovery)
  expect(wrapper.text()).toContain('恢复码遗失后无法自动找回')
  expect(button(wrapper, '进入项目').element.disabled).toBe(true); expect(router.currentRoute.value.path).toBe('/auth/register')
  expect(fetchMock.mock.calls.some(([url]) => url.startsWith('/api/admin/'))).toBe(false)
  await wrapper.get('input[type=checkbox]').setValue(true); await button(wrapper, '进入项目').trigger('click'); await flushPromises()
  expect(admin.connection.ready).toBe(true); expect(router.currentRoute.value.path).toBe('/admin')
  expect(calls('/login')).toHaveLength(0)
})

it.each([['short', 'short', '15–128'], [password, `${password}!`, '不一致']])('注册拒绝无效密码或确认：%s', async (value, confirmation, message) => {
  const { wrapper } = await render()
  await wrapper.get('#auth-username').setValue('合成管理员'); await wrapper.get('#auth-password').setValue(value); await wrapper.get('#auth-confirmation').setValue(confirmation)
  await submit(wrapper)
  expect(wrapper.get('[role=alert]').text()).toContain(message); expect(calls('/register')).toHaveLength(0)
})

it('用户名登录仅提交用户名与密码，并继续既有业务连接', async () => {
  const { wrapper, router } = await render('/auth/login')
  await wrapper.get('#auth-username').setValue('管理员A'); await wrapper.get('#auth-password').setValue(password); await submit(wrapper)
  const request = calls('/login')[0][1]
  expect(JSON.parse(request.body)).toEqual({ username: '管理员A', password })
  expect(request).toMatchObject({ credentials: 'same-origin', cache: 'no-store', headers: { 'X-CSRF-Token': 'preauth-csrf' } })
  expect(auth.user.username).toBe('管理员A'); expect(router.currentRoute.value.path).toBe('/admin')
  expect(sessionStorage.length).toBe(0); expect(localStorage.length).toBe(0)
})

it('关闭注册的用户名预生产页面仍禁止创建账号', async () => {
  fetchMock.mockImplementation((url, options) => url === '/api/config' ? response({ ...config, registration_enabled: false }) : server(url, options))
  const { wrapper } = await render()
  expect(wrapper.text()).toContain('当前未开放注册'); expect(wrapper.find('form').exists()).toBe(false)
})

it('恢复码仅在页面内存，复制与下载由明确操作触发且释放Blob URL', async () => {
  const { wrapper, router } = await registration()
  expect(copyMock).not.toHaveBeenCalled(); expect(anchorClick).not.toHaveBeenCalled()
  await button(wrapper, '复制恢复码').trigger('click'); await flushPromises()
  expect(copyMock).toHaveBeenCalledWith(recovery)
  await button(wrapper, '下载恢复码').trigger('click'); await flushPromises()
  expect(anchorClick).toHaveBeenCalledTimes(1); expect((await savedBlob.text())).toContain(`恢复码：${recovery}`)
  expect(sessionStorage.length).toBe(0); expect(localStorage.length).toBe(0)
  expect(router.currentRoute.value.fullPath).not.toContain(recovery)
  wrapper.unmount(); expect(URL.revokeObjectURL).toHaveBeenCalledWith('blob:local-recovery')
})

it('复制失败有可执行提示且不虚称已复制', async () => {
  const { wrapper } = await registration(); copyMock.mockRejectedValueOnce(new Error('denied'))
  await button(wrapper, '复制恢复码').trigger('click'); await flushPromises()
  expect(wrapper.get('[role=alert]').text()).toContain('复制未能完成'); expect(wrapper.text()).not.toContain('恢复码已复制')
})

it('离开后恢复码消失，刷新组件不能从session或storage取回', async () => {
  const { wrapper, router } = await registration()
  await router.push('/auth/login'); await flushPromises()
  expect(wrapper.find('[data-testid=recovery-code]').exists()).toBe(false)
  await router.push('/auth/register'); await flushPromises()
  expect(wrapper.find('[data-testid=recovery-code]').exists()).toBe(false)
  wrapper.unmount(); const remounted = await render('/auth/register')
  expect(remounted.wrapper.find('[data-testid=recovery-code]').exists()).toBe(false)
})

it('找回使用用户名、一次性恢复码和新密码确认，返回新码且不自动登录', async () => {
  await initializeAuth(); await login('管理员A', password); await admin.connectSession()
  const { wrapper, router } = await render('/auth/forgot-password')
  await fillSetup(wrapper, '管理员A'); await wrapper.get('#auth-recovery-code').setValue(recovery); await submit(wrapper)
  expect(JSON.parse(calls('/recovery/reset')[0][1].body)).toEqual({ username: '管理员A', recovery_code: recovery, new_password: password, confirm_password: password })
  expect(auth.user).toBeNull(); expect(admin.state.projects).toEqual([])
  expect(wrapper.get('[data-testid=recovery-code]').text()).toBe(nextRecovery); expect(calls('/login')).toHaveLength(1)
  await wrapper.get('input[type=checkbox]').setValue(true); await button(wrapper, '返回登录').trigger('click'); await flushPromises()
  expect(router.currentRoute.value.path).toBe('/auth/login'); expect(wrapper.find('[data-testid=recovery-code]').exists()).toBe(false)
})

it('错误恢复码使用中性错误，不清除仍有效的账号或虚构新恢复码', async () => {
  await initializeAuth(); await login('管理员A', password)
  fetchMock.mockImplementation((url, options) => url === '/api/auth/recovery/reset' ? response({ error: { code: 'recovery_invalid', message: '用户名或恢复码不正确' } }, 400) : server(url, options))
  const { wrapper } = await render('/auth/forgot-password'); await fillSetup(wrapper, '管理员A')
  await wrapper.get('#auth-recovery-code').setValue('wrong'); await submit(wrapper)
  expect(wrapper.get('[role=alert]').text()).toContain('用户名或恢复码不正确'); expect(auth.user.username).toBe('管理员A')
  expect(wrapper.find('[data-testid=recovery-code]').exists()).toBe(false)
  expect(wrapper.get('#auth-password').element.value).toBe(''); expect(wrapper.get('#auth-recovery-code').element.value).toBe('')
})

it('URL 中恢复码不回填字段，清除hash和query且不触发写请求', async () => {
  const { wrapper, router } = await render(`/auth/forgot-password?recovery_code=${recovery}#token=${recovery}`)
  expect(router.currentRoute.value.fullPath).toBe('/auth/forgot-password')
  expect(wrapper.get('#auth-recovery-code').element.value).toBe(''); expect(calls('/recovery/reset')).toHaveLength(0)
})

it('切页后迟到注册响应不能把恢复码显示在新页面', async () => {
  const gate = deferred()
  fetchMock.mockImplementation((url, options) => url === '/api/auth/register' ? gate.promise : server(url, options))
  const { wrapper, router } = await render(); await fillSetup(wrapper)
  await wrapper.get('form').trigger('submit'); await flushPromises()
  await router.push('/auth/login'); await flushPromises(); await wrapper.get('#auth-password').setValue('new page value')
  gate.resolve(response({ ...session('迟到用户'), recovery_code: recovery }, 201)); await flushPromises()
  expect(wrapper.find('[data-testid=recovery-code]').exists()).toBe(false)
  expect(wrapper.get('#auth-password').element.value).toBe('new page value')
})

it('离开登录页后迟到登录响应不能清除注册页正在填写的密码', async () => {
  const gate = deferred()
  fetchMock.mockImplementation((url, options) => url === '/api/auth/login' ? gate.promise : server(url, options))
  const { wrapper, router } = await render('/auth/login')
  await wrapper.get('#auth-username').setValue('迟到用户'); await wrapper.get('#auth-password').setValue(password)
  await wrapper.get('form').trigger('submit'); await flushPromises()
  await router.push('/auth/register'); await flushPromises(); await wrapper.get('#auth-password').setValue('new registration value')
  gate.resolve(response(session('迟到用户'))); await flushPromises()
  expect(auth.user).toBeNull(); expect(wrapper.get('#auth-password').element.value).toBe('new registration value')
  expect(wrapper.find('[data-testid=recovery-code]').exists()).toBe(false)
})

it('切换账号或其他标签页退出会清掉已展示的恢复码', async () => {
  const { wrapper } = await registration()
  await login('管理员B', password); await flushPromises()
  expect(wrapper.find('[data-testid=recovery-code]').exists()).toBe(false)
  expect(auth.user.username).toBe('管理员B')
  const second = await registration()
  channels[0].onmessage({ data: { type: 'session-changed' } }); await flushPromises()
  expect(second.wrapper.find('[data-testid=recovery-code]').exists()).toBe(false); expect(auth.user).toBeNull()
})

it('用户名会话返回旧email身份而无username时按失败关闭', async () => {
  await initializeAuth(); owner = '管理员A'
  fetchMock.mockImplementation((url, options) => url === '/api/auth/me' ? response({ ...session(owner), user: { id: 'A', email: 'a@example.test' } }) : server(url, options))
  expect(await restoreSession()).toBe(false); expect(auth.user).toBeNull(); expect(auth.status).toBe('error')
})

it('账号页显示用户名，密码验证后生成新恢复码且保留登录', async () => {
  await initializeAuth(); await login('管理员A', password)
  const { wrapper } = await render('/admin/account', AccountSettings)
  expect(wrapper.text()).toContain('用户名'); expect(wrapper.text()).toContain('管理员A'); expect(wrapper.text()).not.toContain('邮箱已验证')
  await wrapper.get('#account-recovery-password').setValue(password)
  await wrapper.get('.recovery-settings').trigger('submit'); await flushPromises()
  expect(JSON.parse(calls('/recovery/rotate')[0][1].body)).toEqual({ password })
  expect(wrapper.get('[data-testid=recovery-code]').text()).toBe(nextRecovery); expect(auth.user.username).toBe('管理员A')
  await wrapper.get('input[type=checkbox]').setValue(true); await button(wrapper, '完成').trigger('click'); await flushPromises()
  expect(wrapper.find('[data-testid=recovery-code]').exists()).toBe(false); expect(wrapper.get('#account-recovery-password').element.value).toBe('')
})

it('恢复码轮换密码错误不误退出，旧页面不展示成功', async () => {
  await initializeAuth(); await login('管理员A', password)
  fetchMock.mockImplementation((url, options) => url === '/api/auth/recovery/rotate' ? response({ error: { code: 'invalid_credentials', message: '密码不正确' } }, 401) : server(url, options))
  const { wrapper } = await render('/admin/account', AccountSettings)
  await wrapper.get('#account-recovery-password').setValue('wrong'); await wrapper.get('.recovery-settings').trigger('submit'); await flushPromises()
  expect(wrapper.get('[role=alert]').text()).toContain('密码不正确'); expect(auth.user.username).toBe('管理员A')
  expect(wrapper.find('[data-testid=recovery-code]').exists()).toBe(false); expect(wrapper.get('#account-recovery-password').element.value).toBe('')
})

it('轮换响应在切换B后迟到，不能回填A的恢复码', async () => {
  await initializeAuth(); await login('管理员A', password)
  const gate = deferred(); fetchMock.mockImplementation((url, options) => url === '/api/auth/recovery/rotate' ? gate.promise : server(url, options))
  const { wrapper } = await render('/admin/account', AccountSettings)
  await wrapper.get('#account-recovery-password').setValue(password); await wrapper.get('.recovery-settings').trigger('submit'); await flushPromises()
  await login('管理员B', password); gate.resolve(response({ recovery_code: recovery })); await flushPromises()
  expect(wrapper.find('[data-testid=recovery-code]').exists()).toBe(false); expect(auth.user.username).toBe('管理员B')
})

it('恢复码复制任务在面板卸载后不显示成功或重新泄漏码', async () => {
  const gate = deferred(); copyMock.mockReturnValueOnce(gate.promise)
  const wrapper = mount(RecoveryCodePanel, { props: { code: recovery, username: '管理员A' } }); wrappers.push(wrapper)
  await button(wrapper, '复制恢复码').trigger('click'); wrapper.unmount(); gate.resolve(); await flushPromises()
  expect(wrapper.exists()).toBe(false)
})
