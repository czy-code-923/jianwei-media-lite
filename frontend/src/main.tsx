import { flushSync } from 'react-dom'
import { createRoot, type Root } from 'react-dom/client'
import { Activity, ArrowUpRight, ChevronDown, CircleHelp, Clapperboard, Cloud, Download, FolderOpen, Globe2, HardDrive, LayoutDashboard, ListTodo, Menu, Moon, PanelLeft, Plus, Radio, RefreshCw, Route, Search, Shield, SlidersHorizontal, Sparkles, Sun, Tv, Users, WandSparkles } from 'lucide-react'
import './styles.css'

const nav = [
  ['overview', '总览', LayoutDashboard], ['requests', '求片', Clapperboard], ['search', '检索', Search],
  ['subscriptions', '追新', Tv], ['jobs', '任务', ListTodo],
  ['gateway', '线路', Route], ['security', '安全', Shield],
] as const

const pageIcons = {
  overview: LayoutDashboard, requests: Clapperboard, search: Search, subscriptions: Tv, shares: Cloud, feeds: Radio,
  resources: FolderOpen, libraries: FolderOpen, drives: HardDrive, sites: Globe2, emby: Tv, downloaders: Download,
  jobs: ListTodo, storage: HardDrive, automation: WandSparkles, metadata: Sparkles, gateway: Route,
  users: Users, security: Shield, system: SlidersHorizontal, audit: Activity,
}
type Group = { name: string; items: { key: string; label: string }[] }

function Navigation({ groups }: { groups: Group[] }) {
  const current = location.hash.slice(1) || 'overview'
  return <>{groups.map(group => <details className="nav-group" open key={group.name}>
    <summary className="nav-group-title">{group.name}<ChevronDown size={13}/></summary>
    <div>{group.items.map(({ key, label }) => {
      const Icon = pageIcons[key as keyof typeof pageIcons] || FolderOpen
      return <a href={'#'+key} key={key} title={label} aria-label={label} aria-current={key===current ? 'page' : undefined}><Icon size={16} strokeWidth={1.7} className="nav-symbol"/><span>{label}</span></a>
    })}</div>
  </details>)}</>
}

let navigation: Root | undefined
export function showNavigation(node:HTMLElement, groups:Group[]) {
  navigation ??= createRoot(node)
  flushSync(() => navigation?.render(<Navigation groups={groups}/>))
}

function Brand() {
  return <><img className="brand-mark" src="/static/jianwei-icon.svg" alt=""/><span className="brand-copy"><span data-brand-name="">见微</span><small>媒体管家 Lite</small></span></>
}

function Workspace() {
  return <>
    <a className="skip-link" href="#content">跳转至内容</a>
    <section id="login" hidden><form id="login-form" className="login-card">
      <div className="brand"><Brand/></div>
      <h1>登录</h1>
      <label>账号<input name="username" autoComplete="username" required /></label>
      <label>密码<input name="password" type="password" autoComplete="current-password" required /></label>
      <details><summary>使用动态验证码</summary><label>动态验证码<input name="otp" inputMode="numeric" autoComplete="one-time-code"/></label></details>
      <button className="primary">登录</button><button type="button" className="quiet" id="recover">使用恢复码找回密码</button><p id="login-error" role="alert"/>
    </form></section>
    <div id="shell" hidden>
      <aside id="sidebar" aria-label="工作区导航">
        <a className="brand" id="home-link" href="#overview" aria-label="见微 · 媒体管家 Lite"><Brand/></a>
        <nav id="nav" aria-label="主导航"/>
        <div className="aside-foot"><a href="https://github.com/czy-code-923/jianwei-media-lite" target="_blank" rel="noopener" aria-label="使用说明"><CircleHelp size={17}/><span>使用说明</span><ArrowUpRight size={14}/></a></div>
      </aside>
      <button type="button" id="nav-backdrop" aria-label="关闭导航" tabIndex={-1} hidden/>
      <div className="workspace" id="workspace">
        <header className="global-bar">
          <div className="global-path">
            <button type="button" id="menu-toggle" className="icon-button" aria-label="打开导航" aria-controls="sidebar" aria-expanded="false"><Menu size={19}/></button>
            <button type="button" id="sidebar-collapse" className="icon-button" aria-label="折叠侧边栏" aria-controls="sidebar" aria-expanded="true"><PanelLeft size={18}/></button>
            <span className="global-label">工作台</span><span aria-hidden="true" className="global-label">/</span><span id="section-label">总览</span>
          </div>
          <div className="global-actions">
            <form id="global-search" role="search" aria-label="全局片名检索" className="global-search"><Search size={16}/><input aria-label="搜索片名" name="title" placeholder="全局搜索片名" type="search" required maxLength={180}/></form>
            <button type="button" id="theme-toggle" className="icon-button" aria-label="切换为深色模式" title="切换主题"><Sun size={17}/><Moon size={17}/></button>
            <div className="account"><a href="#security" id="avatar" aria-label="账号安全" title="账号安全"/><span id="identity"/><button className="quiet" id="logout">退出</button></div>
          </div>
        </header>
        <main>
          <header className="page-header"><div><h1 id="page-title">总览</h1><p id="description"/></div><button id="refresh"><RefreshCw size={15}/>刷新</button></header>
          <form className="card filters" role="search" aria-label="当前页面筛选">
            <label>搜索<input id="query" type="search" placeholder="按名称查找"/></label>
            <button type="submit" id="search"><Search size={15}/>查找</button>
            <label id="state-label" hidden>状态筛选<select id="state"/></label>
            <button type="button" id="clear-filters" hidden>清空筛选</button>
          </form>
          <div id="content" aria-live="polite" tabIndex={-1}/>
          <footer><span><span id="brand-footer">见微 · 媒体管家 Lite</span> <span id="version"/></span><span>AGPL-3.0</span></footer>
        </main>
        <nav id="mobile-nav" aria-label="快捷导航">
          {nav.map(([key, label, Icon]) => <a key={key} href={'#'+key}><Icon size={19}/><span>{label}</span></a>)}
          <button type="button" id="more-nav"><Menu size={19}/><span>全部</span></button>
        </nav>
      </div>
    </div>
    <dialog id="dialog" aria-labelledby="dialog-title"><form id="editor">
      <h2 id="dialog-title"/><div className="dialog-body"><div id="fields"/><p id="form-status" role="status" hidden/><p id="form-error" role="alert"/></div>
      <div className="dialog-actions"><button type="button" id="cancel">关闭</button><button id="save" className="primary">保存</button></div>
    </form></dialog>
    <div id="toast" hidden role="status"/>
  </>
}

type Job = { id?: string; title: string; label: string; progress?: number; thumbnail?: string | null }
type Subscription = { id?: string; title: string; detail: string; label: string; thumbnail?: string | null }
type Connection = { id: string; name: string; status: string; normal?: boolean; latency?: string; checked?: string }
type Summary = {
  paused: boolean; worker: string; resources: number; free: number; completed: number; errors: number;
  memory?: { used: number; working?: number; total: number; percent: number; host: number | string; cpu: string; sampled: string };
  pipeline: [string, number][];
  flow: {
    total: number; states: [string, number | string][]; peak: number; notes: string[];
    pace: { title: string; policy: string; activity: string[] };
  };
  jobs: Job[]; subscriptions: Subscription[]; connections: Connection[];
}

function OverviewMedia({ title, thumbnail, detail }: { title: string; thumbnail?: string | null; detail?: string }) {
  return <span className="media-cell">
    {thumbnail !== null && <span className="media-thumbnail" aria-hidden="true">
      {thumbnail && <img key={thumbnail} src={thumbnail} loading="lazy" decoding="async" alt="" width={42} height={63} onError={event => { event.currentTarget.hidden = true }}/>}
    </span>}
    <span className="media-cell-text"><strong>{title}</strong>{detail&&<small>{detail}</small>}</span>
  </span>
}

function Overview({ value }: { value: Summary }) {
  const { memory, flow, pipeline } = value
  const metrics = [
    { Icon: Clapperboard, label: '已入库资源', count: value.resources, link: '#resources' },
    { Icon: HardDrive, label: '可用空间', count: `${value.free} GiB`, link: '#storage' },
    { Icon: ListTodo, label: '今日完成', count: value.completed, link: '#jobs' },
    { Icon: Activity, label: '24 小时错误', count: value.errors, link: '#audit' },
  ]
  return <div className="overview-grid grid grid-cols-12">
    <section className="card overview-status col-span-12">
      <div><h2>自动调度 <span className="overview-badge" data-paused={value.paused}>{value.paused ? '已暂停' : '运行中'}</span></h2><p className="muted">工作器上报 {value.worker}</p></div>
      <div className="actions"><button data-action="request" className="primary"><Plus size={16}/>创建求片</button><button data-action="pause">{value.paused ? '恢复自动任务' : '暂停自动任务'}</button></div>
    </section>
    {metrics.map(({ Icon, label, count, link }) => <a className="card overview-metric" href={link} key={label}>
      <span><Icon size={16}/>{label}<ArrowUpRight size={14} className="metric-arrow"/></span><strong>{count}</strong>
    </a>)}
    <section className="card overview-queue">
      <div className="card-header"><h2>任务流水线</h2><a href="#jobs">查看任务 <ArrowUpRight size={14}/></a></div>
      <div className="flow-summary">
        <span><strong>{flow.total}</strong> 未结束</span>
        <dl>{flow.states.map(([label, n]) => <div key={label}><dt>{label}</dt><dd>{n}</dd></div>)}</dl>
      </div>
      <ol className="flow-stages" aria-label="各阶段任务数，不含阻塞">
        {pipeline.map(([label, count]) => <li key={label}>
          <span>{label}</span><strong>{count}</strong>
          <progress aria-hidden="true" value={count} max={flow.peak}/>
        </li>)}
      </ol>
      <details className="flow-info">
        <summary>
          <span className="flow-mode"><b>{flow.pace.title||'调度说明'}</b>{flow.pace.policy}</span>
          {flow.pace.activity.length>0 && <span className="flow-recent"><span>近 10 分钟</span>
            {flow.pace.activity.map(line => <span key={line}>{line}</span>)}
          </span>}
        </summary>
        <p>{flow.notes.join('　')}</p>
      </details>
    </section>
    <section className="card overview-capacity">
      <div className="card-header"><h2>共享资源预算</h2>{memory && <button data-action="resource-budget"><SlidersHorizontal size={14}/>调整预算</button>}</div>
      {memory ? <>
        <div className="memory-reading"><strong>{memory.used} <small>/ {memory.total} MiB</small></strong><span>{memory.percent}%</span></div>
        <progress value={memory.used} max={memory.total} aria-label="Lite 已用内存，含缓存"/>
        <dl>
          {memory.working!=null && <div><dt title="工作集扣除非活跃文件页和可回收内核缓存。">工作集估算</dt><dd>{memory.working} MiB</dd></div>}
          <div><dt>宿主机可用内存</dt><dd>{memory.host} MiB</dd></div>
          <div><dt>服务组 CPU 限额</dt><dd>{memory.cpu} 核</dd></div>
        </dl>
        <p className="memory-stamp">含缓存 · 采样于 {memory.sampled}</p>
      </> : <p className="overview-empty">等待主机管理器上报。</p>}
    </section>
    <section className="card overview-list">
      <div className="card-header"><h2>近期任务</h2><a href="#jobs">查看全部 <ArrowUpRight size={14}/></a></div>
      {value.jobs.length ? <ul>{value.jobs.slice(0,5).map((x,i) => <li key={x.id ?? i}><OverviewMedia title={x.title} thumbnail={x.thumbnail} detail={x.label+(Number.isFinite(x.progress) ? ` · ${x.progress}%` : '')}/></li>)}</ul> : <p className="overview-empty">还没有任务。创建求片后可在这里查看进度。</p>}
    </section>
    <section className="card overview-list">
      <div className="card-header"><h2>近期追新</h2><a href="#subscriptions">查看追新 <ArrowUpRight size={14}/></a></div>
      {value.subscriptions.length ? <ul>{value.subscriptions.slice(0,5).map((x,i) => <li key={x.id ?? i}><OverviewMedia title={x.title} thumbnail={x.thumbnail} detail={x.detail+' · '+x.label}/></li>)}</ul> : <p className="overview-empty">还没有追新规则。</p>}
    </section>
    <section className="card overview-list">
      <div className="card-header"><h2>连接与刮削</h2><a href="#audit">查看记录 <ArrowUpRight size={14}/></a></div>
      {value.connections.length ? <ul>{value.connections.map(x => <li key={x.id}><span>{x.name}</span><span className="connection-reading" title={x.checked ? `检测于 ${x.checked}` : undefined}><small className={x.normal ? 'connection-ok' : ''}>{x.status}</small>{x.latency && <strong>{x.latency}</strong>}</span></li>)}</ul> : <p className="overview-empty">还没有启用服务连接。</p>}
    </section>
    {!value.jobs.length && <details className="card overview-example col-span-12">
      <summary>查看任务显示示例</summary><p>以下是示例数据，不会写入媒体库或触发任务。</p>
      <ul><li>《宇宙时空之旅》S01E02 · 等待选择来源</li><li>《海洋》 · 已入库</li></ul>
    </details>}
  </div>
}

let overview: Root | undefined

export function showOverview(node: HTMLElement, value: Summary) {
  overview ??= createRoot(node)
  overview.render(<Overview value={value}/>)
}

export function clearOverview() {
  overview?.unmount()
  overview = undefined
}

export function mount(node: HTMLElement) {
  const root = createRoot(node)
  flushSync(() => root.render(<Workspace/>))
  node.classList.add('modern-ui')
  const themeButton = document.getElementById('theme-toggle')!
  const scheme = matchMedia('(prefers-color-scheme: dark)')
  const theme = () => localStorage.getItem('jw-theme') || (scheme.matches ? 'dark' : 'light')
  function applyTheme() {
    document.documentElement.dataset.theme = theme()
    themeButton.setAttribute('aria-label', theme() === 'dark' ? '切换为浅色模式' : '切换为深色模式')
  }
  applyTheme()
  scheme.addEventListener('change', applyTheme)
  themeButton.addEventListener('click', () => { localStorage.setItem('jw-theme', theme() === 'dark' ? 'light' : 'dark'); applyTheme() })
  const collapse = document.getElementById('sidebar-collapse')!
  function setCollapsed(value: boolean) {
    node.classList.toggle('sidebar-collapsed', value)
    collapse.setAttribute('aria-expanded', String(!value))
    collapse.setAttribute('aria-label', value ? '展开侧边栏' : '折叠侧边栏')
  }
  setCollapsed(localStorage.getItem('jw-sidebar') === 'compact')
  collapse.addEventListener('click', () => {
    const value = !node.classList.contains('sidebar-collapsed')
    localStorage.setItem('jw-sidebar', value ? 'compact' : 'expanded')
    setCollapsed(value)
  })
}
