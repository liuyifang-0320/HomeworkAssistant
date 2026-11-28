import { createApp } from 'vue'
import { createRouter, createWebHistory } from 'vue-router'
import App from './App.vue'
import './style.css'
import './ui/product.css'
import './ui/r1.css'
import AdminLayout from './ui/AdminLayout.vue'
import ProjectHome from './ui/ProjectHome.vue'
import Wizard from './ui/Wizard.vue'
import ProjectDetail from './ui/ProjectDetail.vue'
import CourseTables from './ui/CourseTables.vue'
import StudentPortal from './ui/StudentPortal.vue'
import ProjectShare from './ui/ProjectShare.vue'
import AuthPage from './ui/AuthPage.vue'
import AccountSettings from './ui/AccountSettings.vue'
import { initializeAuth } from './ui/authClient'
import { captureAuthLink } from './ui/authLink'

captureAuthLink()

const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/', redirect: '/admin' },
    { path: '/admin', component: AdminLayout, children: [
      { path: '', component: ProjectHome },
      { path: 'projects/new', component: Wizard },
      { path: 'projects/:id/share', component: ProjectShare },
      { path: 'projects/:id', component: ProjectDetail },
      { path: 'tables', component: CourseTables },
      { path: 'account', component: AccountSettings },
    ] },
    { path: '/s/:token', component: StudentPortal },
    ...['login', 'register', 'verify-email', 'forgot-password', 'reset-password'].map(page => ({ path: `/auth/${page}`, component: AuthPage })),
    { path: '/:pathMatch(.*)*', component: StudentPortal },
  ],
})
// Public submissions never initialize or attach an administrator session.
const mount = () => createApp(App).use(router).mount('#app')
if (location.pathname.startsWith('/s/')) mount()
else initializeAuth().catch(() => {}).then(mount)
