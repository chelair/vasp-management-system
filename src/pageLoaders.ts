// 导航预取与 React.lazy 使用同一模块。此处只加载页面代码，不发业务请求。
export const pageLoaders = {
  '/automation': () => import('./pages/Automation'),
  '/': () => import('./pages/Dashboard'),
  '/inspection': () => import('./pages/Inspection'),
  '/jobs': () => import('./pages/Jobs'),
  '/report': () => import('./pages/Report'),
  '/ssh': () => import('./pages/SSH'),
  '/ai': () => import('./pages/AI'),
};
