import { publicConfig } from './publicConfig'

vi.mock('./store', async () => {
  const demo = await import('./demoStore')
  return { ...demo, createProject: async draft => demo.createMockProject(draft), flushDraft: async () => {},
    importCourseFile: async file => ({ ...demo.state.courses[0], filename: file.name }),
    downloadWorkbook: async () => {}, refreshProjects: async () => {}, refreshProject: async () => {}, rosterFor: project => demo.courseFor(project)?.students || [],
    sharePath: project => `/s/${project.id}`, connection: {ready:true}, storedCredential: () => '', connect: async () => {},
    creationStatus: { pending:false }, draftStatus: { dirty:false, saving:false, error:'' } }
})
import { mount, flushPromises } from '@vue/test-utils'
import { createRouter, createMemoryHistory } from 'vue-router'
import { beforeEach, afterEach, expect, it, vi } from 'vitest'
import { state, freshDraft, validateStep, namingPreview, createMockProject, submitMock, validateFile, storageWarning, writeLocal, addCustomField, customFieldError, pendingDraft } from './store'
import Wizard from './Wizard.vue'
import ProjectHome from './ProjectHome.vue'
import StudentPortal from './StudentPortal.vue'
import TokenComposer from './TokenComposer.vue'
import AdminLayout from './AdminLayout.vue'

const seed=JSON.parse(JSON.stringify(state))
let wrappers=[]
beforeEach(()=>{
  Object.assign(publicConfig, { status: 'ready', origin: location.origin, error: '' })
  Object.assign(state,JSON.parse(JSON.stringify(seed)));localStorage.clear();storageWarning.value=''
  vi.stubGlobal('matchMedia',vi.fn(()=>({matches:false,addEventListener:vi.fn(),removeEventListener:vi.fn()})))
})
afterEach(()=>{wrappers.forEach(w=>w.unmount());wrappers=[];vi.restoreAllMocks();vi.unstubAllGlobals();vi.useRealTimers()})
async function render(component,path='/admin/projects/new'){
  const router=createRouter({history:createMemoryHistory(),routes:[{path:'/admin',component:ProjectHome},{path:'/admin/tables',component:{template:'<div>收作业表</div>'}},{path:'/admin/projects/new',component:Wizard},{path:'/admin/projects/:id/share',component:{template:'<div>项目已创建</div>'}},{path:'/admin/projects/:id',component:{template:'<div>项目详情</div>'}},{path:'/s/:token',component:StudentPortal}]})
  await router.push(path);await router.isReady()
  const wrapper=mount(component,{global:{plugins:[router]}});wrappers.push(wrapper);return {wrapper,router}
}
const sampleFile=(name='main.py')=>new File(['print("hello")'],name)

it('默认命名无空格，显式分隔符按顺序拼装',()=>{
  expect(namingPreview(['学号','姓名'])).toBe('24001234张三.py')
  expect(namingPreview(['学号','空格','姓名'])).toBe('24001234 张三.py')
  expect(namingPreview(['学号','_','姓名'])).toBe('24001234_张三.py')
})
it('重复列名阻止，退出预览不会修改课程列',()=>{
  const draft={...freshDraft(),name:'第二周作业',assignment:'第一周'}
  expect(validateStep(draft,3)).toContain('同名')
  expect(()=>createMockProject(draft)).toThrow('同名')
  expect(state.courses[0].columns).toEqual(['第一周'])
})
it('完整五步创建，仅最后确认更新 Mock 列与项目',async()=>{
  const {wrapper,router}=await render(Wizard)
  await wrapper.get('#project-name').setValue('第二周数据结构')
  await wrapper.get('#note').setValue('请提交源文件')
  await wrapper.get('form').trigger('submit')
  expect(wrapper.get('h2').text()).toBe('关联收作业表')
  await wrapper.get('form').trigger('submit')
  await wrapper.get('#assignment').setValue('第二周')
  expect(state.courses[0].columns).toEqual(['第一周'])
  await wrapper.get('form').trigger('submit')
  await wrapper.get('form').trigger('submit')
  expect(wrapper.get('[data-testid=filename-preview]').text()).toBe('24001234张三.py')
  await wrapper.get('form').trigger('submit');await flushPromises()
  expect(state.projects[0].name).toBe('第二周数据结构')
  expect(state.projects[0].note).toBe('请提交源文件')
  expect(state.courses[0].columns).toEqual(['第一周','第二周'])
  expect(state.draft.completedProjectId).toBe(state.projects[0].id);expect(pendingDraft()).toBeNull()
  expect(router.currentRoute.value.path).toContain(state.projects[0].id)
})
it('草稿自动保存并恢复备注与当前步骤',async()=>{
  const {wrapper}=await render(Wizard)
  await wrapper.get('#project-name').setValue('未完成作业')
  await wrapper.get('#note').setValue('保留这段要求')
  await wrapper.get('form').trigger('submit')
  expect(state.draft.step).toBe(2)
  const next=await render(Wizard)
  expect(next.wrapper.text()).toContain('已恢复草稿')
  expect(next.wrapper.get('h2').text()).toBe('关联收作业表')
  expect(JSON.parse(localStorage.getItem('homework-ui-v1')).draft.note).toBe('保留这段要求')
})
it('Token 可添加、排序、移除，未选字段不能用于命名',async()=>{
  state.draft={...freshDraft(),step:5,name:'作业',assignment:'第二周'}
  const {wrapper}=await render(Wizard)
  const addSpace=wrapper.get('[data-pool-token="空格"]')
  await addSpace.trigger('click')
  await wrapper.get('[data-token-index="2"]').trigger('keydown',{key:'ArrowLeft',altKey:true})
  expect(wrapper.find('[aria-label="左移第3个Token"]').exists()).toBe(false)
  expect(wrapper.get('[data-testid=filename-preview]').text()).toBe('24001234 张三.py')
  await wrapper.get('[aria-label="移除第2个Token"]').trigger('click')
  expect(wrapper.get('[data-testid=filename-preview]').text()).toBe('24001234张三.py')
  expect(validateStep({...freshDraft(),tokens:['班级']},5)).toContain('必填字段')
})
it('至少选择一种格式，空名称不能进入下一步',async()=>{
  expect(validateStep({...freshDraft(),extensions:[]},4)).toContain('至少')
  const {wrapper}=await render(Wizard)
  await wrapper.get('form').trigger('submit')
  expect(wrapper.get('[role=alert]').text()).toContain('名称')
})
it('学生拖拽选择文件，普通文本粘贴保持原生行为',async()=>{
  const {wrapper}=await render(StudentPortal,'/s/demo')
  await wrapper.get('.upload-zone').trigger('drop',{dataTransfer:{files:[sampleFile()]}})
  expect(wrapper.text()).toContain('main.py')
  const event=new Event('paste',{cancelable:true});Object.defineProperty(event,'clipboardData',{value:{files:[]}})
  window.dispatchEvent(event);expect(event.defaultPrevented).toBe(false)
})
it('桌面文件粘贴可选择，卸载后清理监听器',async()=>{
  const remove=vi.spyOn(window,'removeEventListener')
  const {wrapper}=await render(StudentPortal,'/s/demo')
  const event=new Event('paste',{cancelable:true});Object.defineProperty(event,'clipboardData',{value:{files:[sampleFile('pasted.py')]}})
  window.dispatchEvent(event);await wrapper.vm.$nextTick()
  expect(event.defaultPrevented).toBe(true);expect(wrapper.text()).toContain('pasted.py')
  wrapper.unmount();expect(remove).toHaveBeenCalledWith('paste',expect.any(Function))
})
it('手机无剪贴板能力不展示粘贴提示，有能力时显示入口',async()=>{
  vi.stubGlobal('matchMedia',()=>({matches:true,addEventListener(){},removeEventListener(){}}))
  vi.stubGlobal('isSecureContext',false)
  const first=await render(StudentPortal,'/s/demo')
  expect(first.wrapper.text()).not.toContain('Ctrl+V')
  expect(first.wrapper.text()).not.toContain('粘贴文件')
  vi.stubGlobal('isSecureContext',true);vi.stubGlobal('ClipboardItem',class {})
  vi.stubGlobal('navigator',{clipboard:{read:vi.fn()}})
  const second=await render(StudentPortal,'/s/demo')
  expect(second.wrapper.text()).toContain('粘贴文件')
})
it('学生信息恢复不恢复文件句柄，成功恢复不暴露内部命名',async()=>{
  localStorage.setItem('homework-student-ui-demo',JSON.stringify({identity:{no:'24001234',name:'张三',className:''},submitted:false}))
  const first=await render(StudentPortal,'/s/demo')
  expect(first.wrapper.text()).toContain('你的填写内容已恢复，请重新选择文件')
  expect(first.wrapper.get('#student-no').element.value).toBe('24001234')
  expect(first.wrapper.text()).not.toMatch(/重命名|规范文件名|数据库|Excel|ZIP/)
  submitMock(state.projects[0],{no:'24001234',name:'张三'},sampleFile())
  localStorage.setItem('homework-student-ui-demo',JSON.stringify({identity:{no:'24001234',name:'张三',className:''},submitted:true}))
  const second=await render(StudentPortal,'/s/demo')
  expect(second.wrapper.text()).toContain('提交成功')
  expect(second.wrapper.text()).not.toContain('main.py')
})
it('学生提交通过后显示成功与再次提交入口',async()=>{
  vi.useFakeTimers()
  const {wrapper}=await render(StudentPortal,'/s/demo')
  await wrapper.get('#student-no').setValue('24001234');await wrapper.get('#student-name').setValue('张三')
  await wrapper.get('.upload-zone').trigger('drop',{dataTransfer:{files:[sampleFile()]}})
  await wrapper.get('form').trigger('submit');await vi.advanceTimersByTimeAsync(500)
  expect(wrapper.text()).toContain('提交成功')
  expect(wrapper.text()).not.toMatch(/main.py|重命名|规范文件名/)
  expect(JSON.parse(localStorage.getItem('homework-student-ui-demo')).submitted).toBe(true)
  await wrapper.findAll('button').find(b=>b.text()==='再次提交').trigger('click')
  expect(wrapper.get('#student-no').element.value).toBe('24001234')
})
it('错身份、错后缀、空文件、重复提交拒绝与覆盖',()=>{
  const project=state.projects[0], identity={no:'24001234',name:'张三'}
  expect(()=>submitMock(project,{...identity,name:'其他人'},sampleFile())).toThrow('不匹配')
  expect(validateFile(sampleFile('bad.exe'),['py'])).toContain('格式')
  expect(validateFile(new File([],'empty.py'),['py'])).toContain('为空')
  submitMock(project,identity,sampleFile());const count=project.submissions.length
  submitMock(project,identity,sampleFile('second.py'));expect(project.submissions.length).toBe(count)
  project.allowResubmit=false;expect(()=>submitMock(project,identity,sampleFile())).toThrow('不允许')
})
it('关闭项目或未知链接不出现提交表单',async()=>{
  const first=await render(StudentPortal,'/s/closed');expect(first.wrapper.text()).toContain('已结束');expect(first.wrapper.find('form').exists()).toBe(false)
  const second=await render(StudentPortal,'/s/missing');expect(second.wrapper.text()).toContain('提交暂未开放')
})
it('浏览器存储失败给出提示，不显示保存成功',()=>{
  vi.spyOn(Storage.prototype,'setItem').mockImplementation(()=>{throw new Error('full')})
  expect(writeLocal('x',{})).toBe(false);expect(storageWarning.value).toContain('无法保存')
})
it('不同标签页的数据变更同步到当前演示页面',()=>{
  const next=JSON.parse(JSON.stringify(state));next.projects[0].status='closed'
  window.dispatchEvent(new StorageEvent('storage',{key:'homework-ui-v1',newValue:JSON.stringify(next)}))
  expect(state.projects[0].status).toBe('closed')
})

it('自由字段去重，并拒绝收作业表同名字段',()=>{
  const draft=freshDraft()
  expect(customFieldError(draft,'姓名')).toContain('收作业表')
  expect(customFieldError(draft,'班级')).toBe('')
  expect(customFieldError({...draft,courseId:'c2'},'班级')).toContain('同名')
  expect(customFieldError(draft,'__proto__')).toContain('字段名')
  addCustomField(draft,' 日期 ')
  expect(customFieldError(draft,'日期')).toContain('已存在')
  expect(draft.customFields[0].name).toBe('日期')
  draft.tokens=['日期']
  expect(validateStep(draft,5)).toBe('')
  expect(namingPreview(['学号','日期'], 'py', undefined, {'日期':'20260911'}, draft.customFields)).toBe('2400123420260911.py')
})

it('创建自由字段后可成为 Token，删除字段同步移除 Token',async()=>{
  state.draft={...freshDraft(),step:5}
  const {wrapper}=await render(Wizard)
  await wrapper.findAll('button').find(b=>b.text()==='＋ 自由字段').trigger('click')
  await wrapper.get('#custom-field-name').setValue('日期')
  await wrapper.findAll('button').find(b=>b.text()==='添加').trigger('click')
  await wrapper.get('[data-pool-token="日期"]').trigger('click')
  expect(wrapper.get('[data-testid=filename-preview]').text()).toBe('24001234张三20260915.py')
  expect(state.draft.customFields[0].name).toBe('日期')
  await wrapper.get('[aria-label="删除自由字段日期"]').trigger('click')
  expect(state.draft.customFields).toEqual([])
  expect(state.draft.tokens).toEqual(['学号','姓名'])
})

it('自由字段学生必填、可恢复、值进入元数据且不参与身份核验',async()=>{
  const project=state.projects[0]
  const custom=addCustomField(project,'实验编号')
  project.tokens=['学号','实验编号']
  const {wrapper}=await render(StudentPortal,'/s/demo')
  await wrapper.get('#student-no').setValue('24001234')
  await wrapper.get('#student-name').setValue('张三')
  await wrapper.get(`#student-custom-${custom.id}`).setValue('第八组-实验二')
  const next=await render(StudentPortal,'/s/demo')
  expect(next.wrapper.get(`#student-custom-${custom.id}`).element.value).toBe('第八组-实验二')
  expect(next.wrapper.text()).not.toMatch(/文件名|Token|重命名/)
  expect(()=>submitMock(project,{no:'24001234',name:'张三'},sampleFile())).toThrow('请填写实验编号')
  const receipt=submitMock(project,{no:'24001234',name:'张三',custom:{实验编号:'任意自由值'}},sampleFile())
  expect(receipt.custom.实验编号).toBe('任意自由值')
  expect(namingPreview(project.tokens,'py',undefined,receipt.custom,project.customFields)).toBe('24001234任意自由值.py')
})

it('R1 产品页面无装饰性小字、营销语和内部说明',async()=>{
  for (const component of [ProjectHome,Wizard,AdminLayout,StudentPortal]) {
    const {wrapper}=await render(component,component===StudentPortal?'/s/demo':'/admin/projects/new')
    expect(wrapper.find('.overline').exists()).toBe(false)
    expect(wrapper.text()).not.toMatch(/让每|交给助手|更重要|井然有序|管理工作台|Stage|交互演示|数据保存在本机|把时间|每一份努力|轻松收齐/)
  }
})

function pointer(target,type,x,y,id=1){
  const event=new Event(type,{bubbles:true,cancelable:true})
  for(const [key,value] of Object.entries({button:0,pointerId:id,clientX:x,clientY:y}))Object.defineProperty(event,key,{value})
  target.dispatchEvent(event)
}
function rectangles(wrapper){
  wrapper.get('[data-testid=composition-zone]').element.getBoundingClientRect=()=>({left:0,top:0,right:500,bottom:100})
  wrapper.findAll('[data-token-index]').forEach((chip,i)=>{chip.element.getBoundingClientRect=()=>({left:20+i*110,top:20,right:120+i*110,bottom:70,width:100})})
}
it('Token 真正 pointer 拖入、插入指示、重排和区外取消',async()=>{
  let wrapper
  wrapper=mount(TokenComposer,{props:{modelValue:['学号','姓名'],available:['学号','姓名','日期'],'onUpdate:modelValue':value=>wrapper.setProps({modelValue:value})}})
  wrappers.push(wrapper);rectangles(wrapper)
  pointer(wrapper.get('[data-pool-token="日期"]').element,'pointerdown',250,180)
  pointer(window,'pointermove',490,50);await wrapper.vm.$nextTick()
  expect(wrapper.findAll('.insertion-marker.visible')).toHaveLength(1)
  pointer(window,'pointerup',490,50);await wrapper.vm.$nextTick()
  expect(wrapper.props('modelValue')).toEqual(['学号','姓名','日期'])
  rectangles(wrapper)
  pointer(wrapper.get('[data-token-index="2"]').element,'pointerdown',275,45)
  pointer(window,'pointermove',5,45);pointer(window,'pointerup',5,45);await wrapper.vm.$nextTick()
  expect(wrapper.props('modelValue')).toEqual(['日期','学号','姓名'])
  pointer(wrapper.get('[data-pool-token="空格"]').element,'pointerdown',150,180)
  pointer(window,'pointermove',600,300);pointer(window,'pointerup',600,300);await wrapper.vm.$nextTick()
  expect(wrapper.props('modelValue')).toEqual(['日期','学号','姓名'])
})

