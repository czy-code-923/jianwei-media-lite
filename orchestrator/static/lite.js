'use strict';
function uuid(){const b=crypto.getRandomValues(new Uint8Array(16));b[6]=(b[6]&15)|64;b[8]=(b[8]&63)|128;const h=[...b].map(x=>x.toString(16).padStart(2,'0')).join('');return h.slice(0,8)+'-'+h.slice(8,12)+'-'+h.slice(12,16)+'-'+h.slice(16,20)+'-'+h.slice(20);}
const $=s=>document.querySelector(s), esc=x=>String(x??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const pages={overview:'总览',requests:'求片',search:'资源检索',subscriptions:'追新入库',shares:'分享入库',feeds:'RSS',resources:'资源与映射',libraries:'媒体库与目录',drives:'网盘连接',sites:'下载来源',emby:'Emby',downloaders:'下载与保种',jobs:'任务',storage:'存储策略',automation:'自动化',metadata:'刮削资料源',gateway:'播放调度',users:'家庭账号',security:'账号安全',system:'域名与维护',audit:'错误与记录'};
const navGroups = [
  ['工作台', ['overview', 'jobs']],
  ['发现与获取', ['search', 'requests', 'subscriptions', 'shares', 'feeds']],
  ['媒体管理', ['resources', 'libraries', 'metadata', 'automation']],
  ['下载与存储', ['sites', 'downloaders', 'drives', 'storage']],
  ['播放与家庭', ['emby', 'gateway', 'users']],
  ['系统', ['audit', 'security', 'system']],
];
const familyViews=new Set(['overview','requests','search','gateway','security']);
const pageLabel=(view,role)=>view==='gateway'&&role!=='admin'?'播放线路':pages[view];
const descriptions = {
  overview: '查看媒体库、任务和主机预算。', requests: '提交求片，跟踪进度和处理结果。',
  search: '按作品身份查找可用资源。', subscriptions: '从指定集数开始追更，灵活选择下载来源。',
  shares: '把网盘分享纳入现有媒体库。', feeds: '配置 RSS 白名单和订阅规则。',
  resources: '核对已入库资源、映射和副本。', libraries: '设置 Emby 媒体库、分类和对应目录。',
  drives: '配置网盘连接并检查授权状态。', sites: '连接馒头、癫影和其他订阅来源。',
  emby: '管理 Emby 服务、播放账号和转码策略。', downloaders: '管理下载客户端与保种策略。',
  metadata: '配置识别季集与自动刮削时使用的资料源。', jobs: '查看任务状态，批量处理或重试。',
  automation: '设置自动检查、入库窗口和后台任务。', storage: '调整目标网盘、下载空间及本地清理策略。',
  gateway: '设置客户端地址、副本选择、直连与代理预算。', users: '用同一个家庭账号登录 Lite 和 Emby，管理播放权限与设备上限。',
  security: '管理登录密码、验证码和恢复方式。', system: '管理后台名称和图标、可选浏览器、证书和备份。',
  audit: '查看站点失败、任务错误和后台操作。',
};
const mobileNav = matchMedia('(max-width: 900px)');
let navOpener=null;
function setNav(open, restoreFocus = true) {
  const expanded = mobileNav.matches && open;
  document.body.classList.toggle('nav-open', expanded);
  if(expanded)navOpener=document.activeElement;
  $('#menu-toggle').setAttribute('aria-expanded', String(expanded));
  $('#more-nav')?.setAttribute('aria-expanded',String(expanded));
  $('#sidebar').inert=mobileNav.matches&&!expanded;
  $('#nav-backdrop').hidden = !expanded;
  $('#workspace').inert = expanded;
  if (expanded){
    const current=$('#nav a[aria-current=page]')||$('#nav a');
    const group=current?.closest('details');
    if(group)group.open=true;
    current?.focus();
  }else if(restoreFocus&&mobileNav.matches){
    (navOpener?.id==='more-nav'?navOpener:$('#menu-toggle'))?.focus();
  }
}
$('#menu-toggle').onclick = () => setNav(true);
$('#more-nav')?.addEventListener('click', () => setNav(true));
$('#nav-backdrop').onclick = () => setNav(false);
$('#sidebar').addEventListener('click', event => {
  if (event.target.closest('a') && document.body.classList.contains('nav-open')) setNav(false);
});
document.addEventListener('keydown', event => {
  if(event.isComposing||!me||$('#dialog').open)return;
  if(document.body.classList.contains('nav-open')){
    if(event.key==='Escape')setNav(false);
    return;
  }
  if(event.key==='Escape'){
    const expanded=document.querySelector('.row-more[open]');
    if(expanded){expanded.open=false;expanded.querySelector('summary')?.focus();}
    else if(event.target.id==='query'&&(!$('#clear-filters').hidden||event.target.value)){
      event.preventDefault();$('#clear-filters').click();
    }
    return;
  }
  if(event.target.closest('input,textarea,select,[contenteditable]')||event.altKey)return;
  if(event.key==='/'&&!event.ctrlKey&&!event.metaKey){
    const input=$('#global-search input');
    if(input&&input.getClientRects().length){event.preventDefault();input.focus();input.select();}
  }
});
mobileNav.addEventListener('change', () => setNav(false, false));
document.addEventListener('click',event=>{
  for(const menu of document.querySelectorAll('.row-more[open]')){
    if(!menu.contains(event.target)||event.target.closest('button,a'))menu.open=false;
  }
});
$('#global-search input')?.setAttribute('title','全局搜索片名 · 按 / 聚焦');
function renderNav(role) {
  if(window.JianweiUI){
    const groups=navGroups.map(([name,keys])=>({name,items:keys.filter(key=>role==='admin'||familyViews.has(key)).map(key=>({key,label:pageLabel(key,role)}))}));
    const visible=groups.filter(group=>group.items.length);
    $('#nav').style.setProperty('--nav-groups',visible.length);
    $('#nav').style.setProperty('--nav-items',visible.reduce((sum,g)=>sum+g.items.length,0));
    window.JianweiUI.showNavigation($('#nav'),visible);
  } else $('#nav').innerHTML = navGroups.map(([label, links]) => {
    const visible = links.filter(key => role === 'admin' || familyViews.has(key));
    return visible.length ? '<div class="nav-group"><div class="nav-group-title">' + esc(label) + '</div>' +
      visible.map(key => '<a href="#' + key + '" aria-label="' + esc(pageLabel(key,role)) + '" title="' + esc(pageLabel(key,role)) + '"><span class="nav-icon" aria-hidden="true"></span><span>' + esc(pageLabel(key,role)) + '</span></a>').join('') + '</div>' : '';
  }).join('');
  const shortcuts=role==='admin'?new Set(['overview','requests','search','subscriptions','jobs']):familyViews;
  document.querySelectorAll('#mobile-nav a').forEach(a=>a.hidden=!shortcuts.has(a.hash.slice(1)));
  $('#app').dataset.role=role;
  $('#more-nav')?.setAttribute('aria-controls','sidebar');
  setNav(false,false);
}
function syncPageControls(view){
  document.querySelectorAll('#mobile-nav a').forEach(a=>{
    if(a.hash==='#'+view)a.setAttribute('aria-current','page'); else a.removeAttribute('aria-current');
  });
  const more=$('#more-nav');
  if(more)more.classList.toggle('section-active',!$('#mobile-nav a[aria-current=page]:not([hidden])'));
  const section=$('.global-path .global-label');
  if(section)section.textContent=navGroups.find(([,keys])=>keys.includes(view))?.[0]||'工作台';
  const link=$('#nav a[aria-current="page"]');
  if(link?.closest('details'))link.closest('details').open=true;
}
const toggleLabel=value=>value?'已开启':'已关闭';
const list=rows=>'<dl class="settings-list">'+rows.map(([key,value])=>`<dt>${esc(key)}</dt><dd>${esc(value??'—')}</dd>`).join('')+'</dl>';
const box=(title,html)=>`<fieldset class="field-box"><legend>${esc(title)}</legend>${html}</fieldset>`;
const pair=(a,b)=>`<div class="field-pair">${a}${b}</div>`;
const showSource={auto:'自动选择',prefer:'优先指定来源',only:'仅用指定来源'};
function sourceSelection(policy,rows){
  const selected=new Set(policy.site_ids||[]);
  const options=[...rows,...[...selected].filter(id=>!rows.some(row=>row.id===id)).map(id=>({id,name:'已移除的来源',status:'取消勾选后可保存'}))];
  return select('source_mode','下载来源策略',Object.entries(showSource),policy.source_mode||(selected.size?'only':'auto'))+
    '<div data-source-choices><p class="muted">可选择多个来源。实际获取仍遵守连接状态、权限与额度。</p>'+
    (options.length?'<div class="source-options">'+options.map(x=>`<label class="source-option"><input name="site_ids" type="checkbox" value="${esc(x.id)}" ${selected.has(x.id)?'checked':''}><span>${esc(x.name)}${x.status?`<small>${esc(x.status)}</small>`:''}</span></label>`).join('')+'</div>':
      '<p class="notice">没有可选站点，请先添加下载来源。</p>')+'</div>';
}
async function hostStatus(read=api){
  try{return await read('system/status')}
  catch(error){
    if(error.name==='AbortError')throw error;
    return {hostError:error.message||'主机管理暂不可用'};
  }
}
function browserStatus(host){
  const browser=host.browser;
  if(host.hostError||typeof browser?.enabled!=='boolean'||browser.state==='unknown')return {note:'浏览器状态暂不可读',unknown:true};
  if(!browser.enabled)return {note:'浏览器已关闭'};
  return {note:browser.state==='stopped'?'浏览器未运行':''};
}
async function downloadSources(){
  const [d,h]=await Promise.all([api('connectors'),hostStatus()]);
  const {note}=browserStatus(h);
  return d.items.filter(x=>['mteam','torznab','rss','dianying'].includes(x.kind)&&!x.config.deleted&&!x.config.deleting).map(x=>({...x,
    status:!x.enabled?'连接已停用':x.kind==='dianying'&&note?note:x.kind==='mteam'&&x.config.search_only?'仅检索 · 下载来源可调整':x.config.download_enabled===false?'已暂停下载':x.kind==='mteam'?(x.config.torrent_storage_fallback?'可自动下载 · '+storageModes[x.config.torrent_storage_fallback]:'可自动下载'):''}));
}
function readSources(f){
  const mode=f.get('source_mode')||'auto',site_ids=mode==='auto'?[]:f.getAll('site_ids');
  if(mode!=='auto'&&!site_ids.length)throw Error('请选择至少一个下载来源');
  if(site_ids.some(id=>!(/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(id))))throw Error('下载来源记录已变更，请刷新后重选');
  return {source_mode:mode,site_ids};
}
function refreshFields(){
  const form=$('#editor');
  if(form.elements.resource_action){
    const organize=form.elements.resource_action.value==='organize';
    for(const name of ['all_pending','organize','source']){
      const input=form.elements[name];
      if(input){input.disabled=!organize;input.closest('label').hidden=!organize;}
    }
  }
  const choice=form.querySelector('[data-source-choices]');
  if(choice)choice.hidden=form.elements.source_mode.value==='auto';
  const kind=form.querySelector('[data-connector-credentials]');
  if(kind&&kind.dataset.kind!==form.elements.kind.value){kind.dataset.kind=form.elements.kind.value;renderConnectorCredentials();}
  const collection=form.querySelector('[data-collection-fields]');
  if(collection)collection.hidden=form.elements.subscription_mode.value!=='collection';
  const followWindow=form.querySelector('[data-follow-window]');
  if(followWindow){
    const enabled=form.elements.follow_schedule.value==='window';
    followWindow.hidden=!enabled;
    form.querySelector('[data-follow-interval]').hidden=enabled;
    form.querySelector('[data-window-hours]').hidden=form.elements.window_end_mode.value==='until_imported';
    form.querySelector('[data-window-count]').hidden=form.elements.subscription_mode.value==='collection';
  }
  const episodes=form.querySelector('[data-episode-fields]');
  if(episodes)episodes.hidden=form.elements.media_type.value!=='tv';
  const lookup=form.elements.preferred_lookup_source;
  if(lookup)updateLookupOptions(lookup,form.elements.media_type?.value||'tv');
  const regional=form.querySelector('[data-line-regional]');
  if(regional){
    const disabled=form.elements.mode.value!=='auto'||Boolean(form.elements.inherit_primary?.checked);
    form.elements.regional.disabled=disabled;
    regional.hidden=disabled||!form.elements.regional.checked;
    form.querySelector('[data-line-provinces]').hidden=form.elements.regional_source.value!=='line';
  }
  const accounts=form.querySelector('[data-line-accounts]');
  if(accounts){
    const all=form.elements.all_accounts.checked;
    accounts.querySelectorAll('input').forEach(input=>input.disabled=all);
  }
  const audience=form.querySelector('[data-entrance-members]');
  if(audience)audience.hidden=!['allow','exclude'].includes(form.elements.visibility_mode.value);
  if(form.elements.show_household_password)form.elements.password.type=form.elements.show_household_password.checked?'text':'password';
}
function refreshMetadataSource(form){
  const menu=form?.elements?.lookup_source;
  if(menu)updateLookupOptions(menu,form.elements.kind.value);
}
function updateLookupOptions(menu,kind){
  const value=menu.value;
  menu.replaceChildren(...metadataOptions(kind).map(([id,name])=>new Option(name,id)));
  menu.value=[...menu.options].some(option=>option.value===value)?value:'auto';
}
function budgetSummary(b){
  const mib=x=>Math.round(Number(x)/1048576);
  const used=mib(b.memory_current_bytes),total=mib(b.memory_limit_bytes);
  if(!b.shared_ready||!Number.isFinite(used)||!(total>0))return;
  return {used,total,percent:Math.round(100*used/total),
    working:mib(b.memory_working_set_bytes??b.memory_current_bytes),
    host:b.host_available_bytes==null?'—':mib(b.host_available_bytes),cpu:b.cpus??'—',
    sampled:date(b.at?Number(b.at)*1000:Date.now()).slice(-8)};
}
function resourceCard(b){
  const memory=budgetSummary(b);
  return card('共享资源预算',memory?
    `<div class="memory-reading"><strong>${memory.used} <small>/ ${memory.total} MiB</small></strong><span>${memory.percent}%</span></div>
     <progress max="${memory.total}" value="${memory.used}" aria-label="Lite 已用内存，含缓存"></progress>
     <dl><div><dt>工作集估算</dt><dd>${memory.working} MiB</dd></div><div><dt>宿主机可用内存</dt><dd>${memory.host} MiB</dd></div>
     <div><dt>服务组 CPU 限额</dt><dd>${esc(memory.cpu)} 核</dd></div></dl>
     <p class="memory-stamp">含缓存 · 采样于 ${esc(memory.sampled)}</p>`:
    '<p class="muted">等待主机管理器上报资源信息。</p>',memory?btn('调整预算','resource-budget'):'','overview-capacity');
}
function domainLinks(d){
  const setting=d.domain||{};
  if(!setting.enabled)return '<p class="muted">尚未配置域名。</p>';
  const link=(host,suffix='')=>host&&/^[a-z0-9.-]+$/.test(host)?`<a href="https://${host}${suffix}" target="_blank" rel="noopener">${esc('https://'+host+suffix)} ↗</a>`:'<span>未设置</span>';
  const aliases=(setting.playback_aliases||[]).map(x=>'<div><small>'+esc(x.line?'绑定线路 '+x.line:'默认播放策略与独立线路')+'</small>'+link(x.host)+'</div>').join('');
  return '<div class="domain-links"><div><small>管理后台</small>'+link(setting.domain)+'</div><div><small>主播放域名</small>'+link(setting.playback,'/emby')+'</div>'+aliases+'</div>';
}
const expiry=x=>x.expires_epoch?date(x.expires_epoch*1000):date(x.expires);
const certRows=d=>[...(d.certificates||[])].sort((a,b)=>(b.expires_epoch||0)-(a.expires_epoch||0));
const validHost=value=>/^[a-z0-9.-]+$/.test(value||'');
const rateMbps=kib=>Math.round(Number(kib)*8192/10000)/100;
function aliasFields(row={host:'',line:''}){
  return '<div class="domain-alias">'+field('alias_host','备用播放域名',row.host)+select('alias_line','从此域名使用的线路',[["",'默认策略及独立线路'],...domainLines],row.line)+btn('移除','domain-alias-remove')+'</div>';
}
function browserCard(browser) {
  const status = {off:'已关闭', running:'运行中', stopped:'未运行', unknown:'状态暂不可读'}[browser.state] || '状态暂不可读';
  const button = browser.enabled ? btn('关闭浏览器','browser-off') : browser.available ? btn('开启浏览器','browser-on') : '';
  const summary = '<p><span class="status-pill ' + esc(browser.state) + '">' + status + '</span></p>' +
    '<p class="muted">癫影检索和获取使用浏览器。关闭会停止采集服务，保留凭据和任务；Emby、网盘、PT 和 RSS 可继续使用。</p>';
  return card('癫影浏览器', summary + (browser.available ? '' :
    '<p class="notice">当前版本尚未导入浏览器离线镜像。按安装说明导入后即可开启。</p>'), button);
}
let connectorDraft=null, lookupTarget='request';
let lookupReturn=null,lookupSources=[];
let me, page='overview', pageNo=1, windowItems=[], callback, loading=0, windowConnectors=[], searchItems=[], metadataItems=[], driveSchemas={}, authSchema=null,gatewayRows=[],statePage='';
let sessionRevision=0, sessionProbe=null,logoutPending=false;
const pagedViews=new Set(['jobs','requests','resources','audit','subscriptions']);
const selectedRows=new Map();
const selectionLimit=100;
let archivedList=false;
let torrentRows=[], lookupQuery='', searchOptions={}, resourceQuery=null;
let titleResults=[],titleQuery='',familyPoll=false;
const lineModes={direct:'302 直连',proxy:'服务器代理',auto:'自动选择'};
let domainLines=[];
const stateNames={searching:'检索中',downloading:'下载中',uploading:'上传中',importing:'入库中',verifying:'核验中',completed:'已完成',failed:'失败',cancelled:'已取消',blocked:'等待确认',accepted:'已接收'};
const pageStates={jobs:['blocked','searching','downloading','uploading','verifying','importing','completed','failed','cancelled'],
  requests:['accepted','downloading','completed','failed','cancelled'],resources:['unmatched','pending','imported','damaged','missing']};
const mappingStates={pending:'待入库',unmatched:'待匹配',imported:'已入库',damaged:'片源异常',missing:'源文件缺失'};
function pathCheckStatus(x){
  if(x.labels?.primary_deleted)return '已安排清理';
  if(x.repair_error)return x.repair_error;
  if(x.labels?.mapping_quarantine)return x.available?'正在恢复媒体入口':'媒体入口已隔离';
  return ({queued:'等待核对原路径',review:'请核对网盘路径',missing:'原路径未找到文件'})[x.repair_state]||'请核对网盘路径';
}
const episodeStages={page:'来源页面读取失败',login:'来源需重新验证',budget:'等待解锁预算',waiting_source:'等待匹配来源',deferred:'等待来源重试',intake:'转存或入库中',checking:'待汇总核实',attention:'需要处理',searching:'检索中'};
function rangeStatus(range){
  const parts=['已核实资源 '+range.verified+'/'+range.total+' 集'];
  for(const [key,label] of Object.entries(episodeStages))if(range[key])parts.push(range[key]+' 集'+label);
  return parts.join(' · ');
}
const requestStatus=x=>['cancelled','failed','completed'].includes(x.status)?stateNames[x.status]:x.awaiting_dispatch?'等待管理员确认':x.retry_kind==='daily_rollover'?'每日预算不足 · 次日复查':x.range_status?rangeStatus(x.range_status):x.review_in_progress?'正在复查':x.awaiting_share?'等待可用分享 · 自动复查':x.waiting_source?'等待下载来源 · 自动复查':x.next_review_at?'等待重试':x.state==='blocked'?'等待管理员处理':stateNames[x.state]||stateNames[x.status]||'已接收';
const requestStatusCell=x=>esc(requestStatus(x))+(x.next_review_at?'<br><small>预计复查 <time datetime="'+esc(x.next_review_at)+'">'+esc(date(x.next_review_at))+'</time>（北京时间）</small>':'');
const btn=(label,action,id='')=>`<button type="button" data-action="${esc(action)}" data-id="${esc(id)}">${esc(label)}</button>`;
const more=actions=>actions?`<details class="row-more"><summary>更多</summary><div class="row-more-actions">${actions}</div></details>`:'';
function compactActions(root){
  for(const group of root.querySelectorAll('.row-actions')){
    const extra=group.querySelector(':scope > .row-more');
    const buttons=[...group.querySelectorAll(':scope > :is(button,.row-action-link), :scope > .row-more > .row-more-actions > :is(button,.row-action-link)')];
    if(!buttons.length||[...group.children].some(node=>!node.matches('button,.row-action-link,.row-more')))continue;
    if(buttons.length<=3){
      if(extra){group.append(...buttons);extra.remove();}
      continue;
    }
    if(!extra)group.insertAdjacentHTML('beforeend',more('<span></span>'));
    const menu=group.querySelector(':scope > .row-more');
    const tray=menu.querySelector('.row-more-actions');
    for(const button of buttons.slice(0,2))group.insertBefore(button,menu);
    tray.replaceChildren(...buttons.slice(2));
    menu.querySelector('summary').setAttribute('aria-label','更多操作');
  }
}
const connectionFields=(kind,config)=>kind==='dianying'
  ?Object.fromEntries(Object.entries(config).filter(([key])=>!['allow_unlock','daily_unlocks','daily_points','max_unlock_points'].includes(key)))
  :config;
const field=(name,label,value='',type='text',help='')=>{
  const key=esc(name), text=esc(label);
  if(type==='checkbox')return `<label class="settings-toggle"><span>${text}${help?`<small>${esc(help)}</small>`:''}</span><input name="${key}" type="checkbox" ${value?'checked':''}></label>`;
  const input=type==='textarea'?`<textarea name="${key}">${esc(typeof value==='object'?JSON.stringify(value,null,2):value)}</textarea>`:
    `<input name="${key}" type="${type}" ${type==='number'?'step="any"':''} value="${esc(value??'')}" ${type==='password'?'autocomplete="new-password"':''}>`;
  return `<label>${text}${input}${help?`<small class="field-help">${esc(help)}</small>`:''}</label>`;
};
const select=(name,label,options,value)=>`<label>${esc(label)}<select name="${esc(name)}">${options.map(([v,t])=>`<option value="${esc(v)}" ${String(v)===String(value)?'selected':''}>${esc(t)}</option>`).join('')}</select></label>`;
const backupModes={database:'仅数据库',core:'精简 · 核心资料',full:'完整 · 包含封面'};
const backupScope=(policy)=>policy?.scope||(policy?.include_artwork===false?'core':'full');
const backupMode=(policy)=>backupModes[backupScope(policy)]||backupModes.full;
function meterStatus(d){
  if(!d?.incremental)return '';
  const text=d.failed?'统计暂缓，后台将自动重试':d.checking?
    (d.pending_initial?'正在首次统计':'正在核对上次统计')+' · 已检查 '+Number(d.processed||0).toLocaleString('zh-CN')+' 个文件':
    d.pending?'正在同步 '+Number(d.pending)+' 项变动':'入库、换图和删除后自动更新';
  return `<p class="meter-status" role="status"><span>${esc(text)}</span>${d.measured_at?`<time>${esc(date(d.measured_at*1000))}</time>`:''}</p>`;
}
function mediaUsage(d){
  if(!d)return '';
  return (d.pending_initial?'':`<dl class="meter-values">
    <div><dt>图片、资料与映射</dt><dd>${esc(bytes(d.allocated))}</dd></div>
    <div><dt>其中可再生缓存</dt><dd>${esc(bytes(d.reclaimable_cache_bytes||0))}</dd></div>
    <div><dt>去重后文件</dt><dd>${Number(d.unique_files??d.files).toLocaleString('zh-CN')}</dd></div></dl>`)+meterStatus(d);
}
function artworkEstimate(d){
  if(d.pending_initial)return meterStatus(d)+'<p class="muted">完成后自动显示空间估算。播放期间暂停盘点，可先选择新入库档次。</p>';
  const roles=[['poster','海报 / 季封面'],['backdrop','背景'],['episode','分集横图']];
  const cards=Object.values(d.profiles).map(entry=>`
    <article class="artwork-profile-card">
      <div class="artwork-profile-heading">
        <h3>${esc(entry.label)}</h3>
        <strong class="artwork-profile-space">${esc(bytes(entry.forecast_bytes))}</strong>
      </div>
      <p class="muted">${esc(entry.detail)}</p>
      <dl class="artwork-profile-dimensions">${roles.map(([role,label])=>`
        <div><dt>${esc(label)}</dt><dd>${esc(entry.sizes[role].width)} × ${esc(entry.sizes[role].height)}</dd></div>
      `).join('')}</dl>
      <p class="artwork-profile-fit">${entry.projected_fit?'适合 30 GiB 磁盘预算':'超出 30 GiB 磁盘预算'}</p>
    </article>`).join('');
  const resourceCount=Number(d.target_count||30000).toLocaleString('zh-CN');
  return `<section class="artwork-profile-comparison" aria-labelledby="artwork-estimate-title">
      <h3 id="artwork-estimate-title">按 ${esc(resourceCount)} 条资源估算</h3>
      ${meterStatus(d)}
      <p class="muted">${esc(d.mapped)} 条已入库资源占用 ${esc(bytes(d.allocated_bytes))}，其中 ${esc(bytes(d.reclaimable_cache_bytes||0))} 可再生缓存。</p>
      <p class="muted">${d.basis==='measured'?'按本机实际文件占用、各档单图上限和当前资源构成推算。换档期间按已检查比例估算，原图尺寸和实际压缩率会影响结果。可再生缓存按磁盘预算计一次。':'入库样本较少，暂按默认媒体构成估算。'} 估算包含图片、资料和映射，视频原文件单独计算。</p>
      ${cards}
      <p class="muted">用 30 GiB 磁盘作比较，扣除现有其他数据和磁盘保底后，以上内容约有 ${esc(bytes(d.projected_room_bytes))} 可用。</p>
    </section>`;
}
function artworkProgress(data){
  const status=data?.refresh||{};
  if(!status.status)return '尚未排队';
  const state={running:'后台分批更新',paused:'已暂停',completed:'本轮已结束'}[status.status]||'等待更新';
  return state+' · 已检查 '+(status.checked||0)+' / '+(status.total||0)
    +' · 已更新 '+(status.updated||0)+' · 保留 '+(status.kept||0)
    +(status.errors?' · 待处理 '+status.errors:'')+(status.last_error?' · '+status.last_error:'');
}
function provinceChoices(options,selected){
  const current=new Set(selected);
  return '<div class="province-choices">'+options.map(name=>
    `<label class="settings-toggle"><span>${esc(name)}</span><input name="provinces" type="checkbox" value="${esc(name)}" ${current.has(name)?'checked':''}></label>`).join('')+'</div>';
}
function choiceBoxes(name,options,selected){
  const ids=new Set(selected);
  return options.length?'<div class="province-choices">'+options.map(([id,title])=>
    `<label class="settings-toggle"><span>${esc(title)}</span><input name="${esc(name)}" type="checkbox" value="${esc(id)}" ${ids.has(id)?'checked':''}></label>`).join('')+'</div>':'<p class="muted">暂无可选择的记录。</p>';
}
const visibilityLabels={all:'全部家庭用户',admin:'仅管理员',allow:'仅可见名单',exclude:'排除指定用户'};
const addressLabels={dual:'IPv4 / IPv6 均可',ipv4_only:'仅 IPv4',ipv6_only:'仅 IPv6',prefer_ipv4:'双栈 · 优先 IPv4',prefer_ipv6:'双栈 · 优先 IPv6'};
function addressHelp(mode){
  if(mode==='dual')return '两种网络都能连接，由播放器选择可用地址。';
  const family=mode.includes('ipv4')?'IPv4':'IPv6';
  return mode.startsWith('prefer_')?
    '两种网络都允许。服务端检测时优先尝试 '+family+'，并向支持此偏好的客户端提供提示。第三方播放器首次连接仍由设备和 DNS 决定。':
    '只接受来自 '+family+' 的播放请求，其他网络会收到 403。若设备、DNS 或反代不支持 '+family+'，请先保留可用的备用地址。';
}
const routeCheck=entry=>entry?.id?`<a class="playback-check-link" href="/playback-check/${encodeURIComponent(entry.id)}" target="_blank" rel="noopener noreferrer">检测线路</a>`:'';
function playbackAddress(entry,{admin=false,manage='',relative=false}={}){
  const scope=entry.visibility?.mode;
  const scopeLabel=admin&&scope?visibilityLabels[scope]+(entry.inherits_visibility?' · 继承域名':''):'';
  const notes=[scopeLabel,addressLabels[entry.address_policy]].filter(Boolean).join(' · ');
  return `<li class="playback-address-row"><div class="playback-address-value"><code class="playback-url">${esc(entry.url)}</code>${notes?`<small>${esc(notes)}</small>`:''}</div>
    ${relative?'':`<div class="playback-address-actions${admin?' is-admin':''}">${btn('复制','copy-playback-line',entry.url)}${routeCheck(entry)}${manage}</div>`}</li>`;
}
function playbackGroup(title,summary,addresses,manage=''){
  return `<section class="playback-entry"><header class="playback-entry-header"><div><h3>${esc(title)}</h3>${summary?`<p>${esc(summary)}</p>`:''}</div>${manage?`<div class="playback-entry-actions">${manage}</div>`:''}</header><ul class="playback-address-list">${addresses}</ul></section>`;
}
const deliveryLabel={off:'不参与播放',direct:'仅 302 直链',proxy:'仅服务器代理',auto:'双持 · 302 优先'};
function driveMode(c){
  if(Object.hasOwn(deliveryLabel,c.delivery_mode))return c.delivery_mode;
  return c.stream_proxy_enabled?(c.redirect_compatible?'auto':'proxy'):(c.redirect_compatible?'direct':'off');
}
const sharedSlots=c=>Math.max(1,(c.play_max_concurrent??2)-(c.play_reserved_slots??0));
const effectiveLimit=c=>Math.min(sharedSlots(c),Math.max(1,c.playback_limit??sharedSlots(c)));
function driveSettings(c){
  return select('delivery_mode','传输方式',Object.entries(deliveryLabel),driveMode(c))+
    box('单盘共享容量',
      pair(field('max_concurrent','总名额（1–100）',c.play_max_concurrent??2,'number'),
        field('playback_limit','同播上限',effectiveLimit(c),'number','302 和代理共用。'))+
      '<small class="field-help">总名额扣除预留的 '+esc(c.play_reserved_slots??0)+' 路后，供播放与后台共享。降低同播上限不打断当前播放。</small>'+
      pair(field('background_limit','后台上限',c.background_limit??1,'number'),field('probe_limit','探测上限（0–2）',c.probe_limit??1,'number','编码核验占用本盘后台名额。填 0 暂停本盘探测。'))) +
    box('代理传输',
      pair(field('relay_max_transfers','单盘连接上限（0–64）',c.relay_max_transfers??0,'number','0 沿用同播上限，同时受全局传输上限约束。'),
        field('relay_limit_mbps','每路限速（Mbps）',rateMbps(c.relay_limit_kib||0),'number','0 沿用全局速率。'))) +
    box('起播与取链',
      pair(field('max_starts','起播次数上限',c.play_max_starts??30,'number'),field('window_seconds','起播计数周期（秒）',c.play_window_seconds??60,'number'))+
      field('link_ttl','网盘链接缓存时间（秒）',c.link_ttl??180,'number','已知签名到期时间优先。')+
      (c.driver==='115 Cloud'?field('native_id_links','115 稳定编号快速取链',c.native_id_links??false,'checkbox','已有文件身份凭证时优先使用，未就绪时走 OpenList。'):''));
}
const playbackCapacityCard=()=>card('网盘实时同播',
  '<div id="playback-capacity" aria-live="off"><div class="capacity-heading"><div data-capacity-summary></div><small data-capacity-time>正在读取同播数据…</small></div>'+
  '<div class="drive-capacity-list"></div></div>'+
  '<p class="capacity-hint">302 和代理共用单盘名额，均含预占。收到播放进度后计入播放中，停止或超时释放。后台无法中途切断已发出的直链。</p>'+
  '<p class="capacity-hint"><a href="#users">家庭账号设备上限</a> 同时生效。代理还受单盘与全局传输限制，拖动时一个会话可能发起多条连接。</p>',
  btn('全局传输设置','relay-settings'),'playback-capacity-card');
function capacityState(x){
  if(!x.enabled)return ['muted','已停用'];
  if(!x.playback_enabled||x.delivery_mode==='off')return ['muted','未参与播放'];
  if(x.backoff_seconds>0)return ['limited','退避 '+x.backoff_seconds+' 秒'];
  if(x.active>x.limit)return ['limited','等待释放'];
  if(x.active===x.limit)return ['limited','同播已满'];
  if(x.starts>=x.max_starts)return ['limited','起播限频'];
  if(x.active+x.background>=x.total)return ['limited','共享已满'];
  if(!x.available&&x.delivery_mode==='proxy')return ['limited','传输已满'];
  if(!x.available)return ['limited','暂无空位'];
  return ['ready','可用 '+x.available+' 路'];
}
function driveMetrics(x){
  const [state,label]=capacityState(x);
  const usage=[['播放中',x.playing],['预占',x.reserved],['302 直链',x.direct],['服务器代理',x.proxy]];
  const notes=[...(x.unknown?['待分流 '+x.unknown]:[]),
    ...(x.delivery_mode==='auto'&&x.direct_available!==x.proxy_available?['可新开直链 '+x.direct_available+' 路或代理 '+x.proxy_available+' 路，共用名额']:[]),
    '代理连接 '+x.transfers+' / '+x.transfer_limit,
    x.window_seconds+' 秒内起播 '+x.starts+' / '+x.max_starts,'共享容量 '+x.total,'后台 '+x.background+'（下载 '+x.downloads+'，探测 '+x.probes+'）'];
  return `<div class="drive-capacity-body">
      <div class="drive-slots"><span>同播占用</span><strong>${esc(x.active)} <small>/ ${esc(x.limit)}</small></strong>
        <span class="drive-slots-state ${state}">${esc(label)}</span></div>
      <dl>${usage.map(([name,value])=>`<div><dt>${name}</dt><dd>${esc(value)}</dd></div>`).join('')}</dl>
    </div><div class="drive-capacity-notes">${notes.map(text=>`<span>${esc(text)}</span>`).join('')}</div>`;
}
function renderCapacity(panel,snapshot){
  const summary=panel.querySelector('[data-capacity-summary]');
  const stats=[['活跃设备',snapshot.active_devices],['播放作品',snapshot.groups],['全局传输',snapshot.active_transfers+' / '+snapshot.max_transfers]];
  const totals=stats.map(([name,value])=>`<span>${name} <b>${esc(value)}</b></span>`).join('');
  if(summary.innerHTML!==totals)summary.innerHTML=totals;
  const grid=panel.querySelector('.drive-capacity-list');
  const ids=JSON.stringify(snapshot.accounts.map(x=>x.id));
  // Keep all controls mounted while sampling. A poll never replaces a focused button or an open form.
  if(grid.dataset.ids!==ids){
    grid.innerHTML=snapshot.accounts.map(x=>`<article class="drive-capacity">
      <header><div><h3></h3><small></small></div><div class="drive-capacity-actions">
      ${btn('调整上限','drive-capacity',x.id)}${btn('网盘设置','gateway',x.id)}</div></header>
      <div data-capacity-stats></div></article>`).join('')||'<p class="muted">还没有可调度的网盘。<a href="#drives">前往网盘连接</a></p>';
    grid.dataset.ids=ids;
  }
  const query=page==='drives'?$('#query').value.trim().toLocaleLowerCase():'';
  snapshot.accounts.forEach((x,i)=>{
    const row=grid.children[i];
    const name=row.querySelector('h3'),mode=row.querySelector('header small'),metrics=row.querySelector('[data-capacity-stats]');
    const delivery=deliveryLabel[x.delivery_mode]||'未设定';
    if(name.textContent!==x.name)name.textContent=x.name;
    if(mode.textContent!==delivery)mode.textContent=delivery;
    const html=driveMetrics(x);
    if(metrics.innerHTML!==html)metrics.innerHTML=html;
    row.hidden=Boolean(query&&!x.name.toLocaleLowerCase().includes(query)&&!windowItems.some(d=>d.id===x.id&&String(d.config?.driver).toLocaleLowerCase().includes(query)));
  });
  panel.snapshot=snapshot;
  panel.dataset.state='live';
  panel.querySelector('[data-capacity-time]').textContent='每 4 秒更新 · '+new Date(snapshot.sampled_at).toLocaleTimeString('zh-CN',{hour12:false});
  const hint=$('#dialog[open] [data-limit-usage]');
  if(hint){
    const row=snapshot.accounts.find(x=>x.id===hint.dataset.limitUsage);
    hint.textContent=row?limitUsage(row):'该网盘已移除，请关闭并刷新列表。';
  }
}
const limitUsage=x=>'已占 '+x.active+' / '+x.limit+' 路，含 '+x.reserved+' 路预占';
let capacityReading=null;
async function refreshCapacity(){
  const panel=$('#playback-capacity');
  if(!panel||!['gateway','drives'].includes(page)||document.hidden||me?.role!=='admin'||$('#shell').hidden)return;
  if(panel===capacityReading||Date.now()<panel.nextRead)return;
  const owner=loadController.signal,request=new AbortController();
  if(owner.aborted)return;
  capacityReading=panel;
  const leave=()=>request.abort();
  owner.addEventListener('abort',leave,{once:true});
  const timer=setTimeout(leave,7500);
  try{
    const snapshot=await api('playback/capacity','GET',undefined,request.signal);
    if(!panel.isConnected||owner.aborted||document.hidden)return;
    renderCapacity(panel,snapshot);
    panel.failures=0;
    panel.nextRead=0;
    return true;
  }catch(error){
    if(!panel.isConnected||owner.aborted||document.hidden)return;
    panel.failures=Math.min(4,1+(panel.failures||0));
    const delay=Math.max(error.retryAfter||0,4*2**(panel.failures-1));
    panel.nextRead=Date.now()+delay*1000;
    reportCapacityDelay(panel,error.status===429?'请求受限，稍后自动重试':'数据暂不可用，稍后自动重试');
    return false;
  }finally{
    clearTimeout(timer);
    owner.removeEventListener('abort',leave);
    if(capacityReading===panel)capacityReading=null;
  }
}
function reportCapacityDelay(panel,reason){
  panel.dataset.state='stale';
  const last=panel.snapshot?.sampled_at;
  panel.querySelector('[data-capacity-time]').textContent=reason+(last?' · 上次 '+new Date(last).toLocaleTimeString('zh-CN',{hour12:false}):'');
  const hint=$('#dialog[open] [data-limit-usage]');
  if(hint)hint.textContent=reason;
}
setInterval(refreshCapacity,4000);
document.addEventListener('visibilitychange',()=>{
  const panel=$('#playback-capacity');
  if(panel&&!document.hidden){
    if(panel.snapshot&&panel.dataset.state==='live')reportCapacityDelay(panel,'正在重新核对占用');
    void refreshCapacity();
  }
});
const driveIds=line=>line?.connector_ids?.length?line.connector_ids:line?.connector_id?[line.connector_id]:[];
const driveNames=(line,names)=>driveIds(line).length?driveIds(line).map(id=>names.get(id)||'网盘已移除').join('、'):'所有符合条件的网盘';
function visibilityFields(value,members,inherit=null){
  const ids=value?.members||[];
  const options=members.items.map(u=>[u.id,u.name]);
  for(const id of ids)if(!options.some(option=>option[0]===id))options.push([id,'当前未能读取的家庭账号']);
  const modes=inherit===null?Object.entries(visibilityLabels):[['inherit','继承域名设置'],...Object.entries(visibilityLabels)];
  return select('visibility_mode','家庭用户可见范围',modes,inherit?'inherit':value?.mode||'all')+
    '<div data-entrance-members>'+box('家庭账号',choiceBoxes('visible_members',options,ids))+'</div>'+
    (members.partial?'<p class="muted">Emby 账号列表暂不可用，已设置的选择会保留。</p>':'');
}
const readVisibility=f=>({mode:f.get('visibility_mode'),members:f.getAll('visible_members')});
function table(headers,rows,options={}){
  if(!rows.length)return '<div class="empty">这里还没有记录。</div>';
  const mediaIndex=rows.some(row=>row.some(cell=>typeof cell==='string'&&cell.includes('class="media-cell"')))?headers.findIndex((_,i)=>rows.some(row=>typeof row[i]==='string'&&row[i].includes('class="media-cell"'))):-1;
  const columnClass=(name,i)=>name==='操作'?'action-cell':name==='选择'?'selection-cell':i===mediaIndex?'media-main-cell':'';
  return `<div class="table-wrap${mediaIndex>=0?' media-table':''}${options.compact?' media-table-compact':''}"><table role="table"><thead role="rowgroup"><tr role="row">${headers.map((x,i)=>`<th scope="col" role="columnheader" class="${x==='操作'?'action-column':columnClass(x,i)}">${esc(x)}</th>`).join('')}</tr></thead><tbody role="rowgroup">${rows.map(r=>`<tr role="row"${headers.includes('选择')?' class="selectable-row"':''}>${r.map((x,i)=>`<td role="cell" class="${columnClass(headers[i],i)}${options.mobileHidden?.includes(i)?' desktop-data':''}"><span class="cell-label" aria-hidden="true">${esc(headers[i])}</span><div class="cell-value${headers[i]==='操作'?' row-actions':''}">${x??''}</div></td>`).join('')}</tr>`).join('')}</tbody></table></div>`;
}
const card=(title,content,actions='',className='')=>`<section class="card${className?' '+className:''}"><div class="card-header"><h2>${esc(title)}</h2><div class="actions">${actions}</div></div>${content}</section>`;
const rowChoice=(id,label)=>`<input type="checkbox" data-row-select value="${esc(id)}" aria-label="选择 ${esc(label)}">`;
function selectionBar(action,label){
  return `<div class="selection-bar"><label class="select-page"><input type="checkbox" data-select-page> 本页全选</label><span data-selected-count aria-live="polite"></span><div class="actions">${btn('清空选择','clear-selection')}${btn(label,action)}</div></div>`;
}
function syncSelection(){
  const bar=$('#content .selection-bar');
  if(!bar)return;
  const rows=[...$('#content').querySelectorAll('[data-row-select]')];
  for(const input of rows)input.checked=selectedRows.has(input.value);
  const master=bar.querySelector('[data-select-page]');
  const checked=rows.filter(input=>input.checked).length;
  master.checked=!!rows.length&&checked===rows.length;
  master.indeterminate=checked>0&&checked<rows.length;
  master.disabled=!rows.length;
  bar.querySelector('[data-selected-count]').textContent='已选 '+selectedRows.size+' 项';
  for(const button of bar.querySelectorAll('button'))button.disabled=!selectedRows.size&&(button.dataset.action!=='resource-batch'||$('#state').value==='imported');
}
function selectRows(inputs,checked){
  for(const input of inputs){
    if(!checked){selectedRows.delete(input.value);continue;}
    if(selectedRows.size>=selectionLimit&&!selectedRows.has(input.value)){toast('每批最多可选 '+selectionLimit+' 项');break;}
    const label=input.getAttribute('aria-label').replace(/^选择 /,'');
    selectedRows.set(input.value,label);
  }
  syncSelection();
}
function paging(data,batch=''){
  const current=Number(data.page)||pageNo;
  const size=Number(data.page_size)||30;
  const total=Number.isFinite(data.total)?data.total:(current-1)*size+data.items.length;
  const limit=!batch&&['jobs','subscriptions'].includes(page)?100000:10000;
  const max=Math.max(1,Math.min(limit,Math.ceil(total/size)));
  const label=`第 ${Math.min(current,max)} / ${max} 页 · 共 ${total} 项`+(total>limit*size?'（已达翻页上限，请缩小筛选范围）':'');
  return {max,html:max>1?`<nav class="record-pager" aria-label="${batch?'批次结果':'列表'}分页" data-current="${current}" data-batch="${esc(batch)}">
    <button type="button" data-action="previous-page" ${current<=1?'disabled':''}>上一页</button>
    <span>${label}</span>
    <button type="button" data-action="next-page" ${current>=max?'disabled':''}>下一页</button>
    <div class="page-jump"><input type="number" min="1" max="${max}" step="1" inputmode="numeric" enterkeyhint="go" placeholder="页码" aria-label="跳转页码（1 至 ${max}）">
      ${btn('跳转','jump-page')}</div>
  </nav>`:''};
}
const detail=x=>`<pre>${esc(JSON.stringify(x,null,2))}</pre>`;
const timeDisplay=new Intl.DateTimeFormat('zh-CN',{timeZone:'Asia/Shanghai',year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit',hourCycle:'h23'});
const date=x=>{const value=x?new Date(x):null;return value&&Number.isFinite(+value)?timeDisplay.format(value):'—'};
let scanSnapshot=null;
function scanSummary(scan){
  const zone=scan.timezone==='Asia/Shanghai'?'北京时间（UTC+8）':scan.timezone||'后台时区';
  const cells=scan.items.map(x=>`<article class="scan-account" data-scan-next="${esc(x.id)}">
    <div class="scan-account-head"><h3>${esc(x.name)}</h3><span class="scan-pill" data-scan-state></span></div>
    <div class="scan-clock"><time></time><small data-scan-countdown></small></div>
    <div class="scan-path" data-scan-path></div>
    <div class="scan-account-meta"><span data-scan-last></span><span data-scan-used></span><span data-scan-due></span><span data-scan-page></span></div>
    <div class="actions scan-account-actions">${btn('扫描指定目录','resource-scan',x.id)}${btn('限流设置','resource-scan-limit',x.id)}</div>
  </article>`).join('');
  return `<section class="card scan-overview" aria-label="下次网盘扫描">
    <div class="card-header"><div><h2>下次网盘扫描</h2><p class="muted">${esc(zone)} · 自动入库${scan.auto_import?'已开启':'已关闭'}</p></div>
    <div class="actions">${btn('刷新扫描计划','resource-scan-refresh')}</div></div>
    ${cells?'<div class="scan-grid">'+cells+'</div>':'<p class="muted">接入可扫描网盘后，这里会显示目录计划。</p>'}
  </section>`;
}
function scanText(node,selector,value){
  const target=node.querySelector(selector);
  if(target.textContent!==value)target.textContent=value;
}
function updateScanTimes(data){
  if(data)scanSnapshot={data,received:performance.now(),format:new Intl.DateTimeFormat('zh-CN',{timeZone:data.timezone||'Asia/Shanghai',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit',hourCycle:'h23'})};
  if(!scanSnapshot||location.hash!=='#resources')return;
  const {data:scan,received,format}=scanSnapshot, current=(scan.now||Date.now())+performance.now()-received;
  for(const row of scan.items){
    const node=document.querySelector(`[data-scan-next="${CSS.escape(String(row.id))}"]`);
    if(!node)continue;
    const seconds=Math.max(0,Math.ceil((row.next_at-current)/1000));
    const countdown=seconds>=3600?Math.floor(seconds/3600)+' 小时 '+Math.floor(seconds%3600/60)+' 分':seconds>=60?Math.floor(seconds/60)+' 分 '+seconds%60+' 秒':seconds+' 秒';
    const state={disabled:'已停用',paused:'已暂停',running:'正在扫描'}[row.state]||
      (scan.playback_active?'播放优先':scan.host_busy?'主机繁忙':row.errors?'有目录退避':'等待调度');
    scanText(node,'[data-scan-state]',state);
    node.dataset.scanState=row.state;
    scanText(node,'time',row.next_at?format.format(row.next_at):state);
    scanText(node,'[data-scan-countdown]',row.next_at?(seconds?'约 '+countdown:'已到计划时间'):'');
    scanText(node,'[data-scan-path]',row.next_path||row.root||'');
    scanText(node,'[data-scan-last]',row.last_scan?'最近扫到 '+format.format(new Date(row.last_scan)):'还没有成功记录');
    scanText(node,'[data-scan-used]',row.used+' / '+row.effective.pages_per_hour+' 页 · 近一小时 · 每页最多 '+(row.effective.page_size??100)+' 项');
    const directoryLimit=row.effective.directory_limit;
    const directories=new Intl.NumberFormat('zh-CN');
    const indexed=directories.format(row.directories||0)+' / '+(directoryLimit?directories.format(directoryLimit):'不限');
    scanText(node,'[data-scan-due]',indexed+' 个已索引 · '+(row.due_count||0)+' 待扫'+(row.capacity_blocked?' · '+row.capacity_blocked+' 个父目录曾因上限延后':'')+(row.errors?' · '+row.errors+' 个退避':''));
    const last=row.last_page;
    scanText(node,'[data-scan-page]',last?'上次第 '+last.page+' 页 · '+last.entries+' / '+(last.page_size??100)+' 项 · '+last.media+' 个媒体文件':'');
  }
}
let scanRefreshing=false;
async function refreshScanTimes(){
  if(me?.role!=='admin'||page!=='resources'||document.hidden||$('#shell').hidden||scanRefreshing||!$('[data-panel="scan"] .scan-overview'))return;
  scanRefreshing=true;
  const generation=loading;
  try{const data=await api('resources/scan-settings');if(generation===loading)updateScanTimes(data)}catch{}finally{scanRefreshing=false}
}
setInterval(()=>{if(!document.hidden)updateScanTimes()},1000);
setInterval(refreshScanTimes,12000);
document.addEventListener('visibilitychange',()=>{if(!document.hidden)refreshScanTimes()});
let queueRefreshing=null;
function pacingInfo(pacing={},state='',stale=false){
  const {mode,reason,interval_seconds:interval,retry_seconds:retry,steps_10m:steps,last_step_at:last}=pacing;
  const now=Date.now(), today=date(now).slice(0,10);
  const clock=value=>{
    const stamp=date(value);
    return stamp.startsWith(today)?stamp.slice(-8):stamp;
  };
  const outdated=stale||pacing.stale||mode==='stale'||state==='worker_stale';
  const limited=mode==='direct'||mode==='proxy';
  let title='',policy='',review='';
  if(outdated)title='工作器状态已过期，等待重新上报';
  else if(mode==='paused')title=reason||'自动入库已暂停';
  else if(state==='paused')title='自动调度已暂停';
  else if(!['disabled','outside_window','follow_priority'].includes(state)){
    if(mode==='hold'){title='播放保护';policy=reason||'自动入库暂缓'}
    if(limited){
      title=(mode==='proxy'?'代理':'直连')+'播放保护';
      policy=interval>0?'每 '+interval+' 秒最多 1 步':'低速调度';
    }
    if(limited||mode==='hold')review=retry>0?'预计\u00a0'+clock(now+retry*1000)+'\u00a0再评估':limited?'等待下轮评估':'';
  }
  const activity=[];
  if(Number.isInteger(steps)&&(steps>0||limited||mode==='hold')){
    activity.push('低速推进 '+steps+' 步');
    if(Number.isInteger(pacing.mapping_checks_10m)&&Number.isInteger(pacing.completed_10m)){
      activity.push('核对映射 '+pacing.mapping_checks_10m+' 项','完成任务 '+pacing.completed_10m+' 项');
    }
  }
  return {title,policy,review,activity,limited,last:last?'最近推进\u00a0'+clock(last):''};
}
function pacingDescription(pacing,state='',stale=false){
  if(!pacing)return '';
  const {title,policy,review,activity,last,limited}=pacingInfo(pacing,state,stale);
  const lines=[];
  if(title)lines.push([title,policy].filter(Boolean).join(' · ')+(review?'　'+review:''));
  if(activity.length)lines.push('近 10 分钟 '+activity.join(' · ')+(last?'　'+last:''));
  if(limited)lines.push('已入库按映射版本去重，缺少编码信息的任务等播放空闲后核验。');
  return lines.join('\n');
}
function renderQueue(queue){
  const n=queue.stages||{},w=queue.waiting||{},s=queue.stale?{}:queue.stage_limits||queue.activity?.stage_limits||{};
  const lanes=queue.stale?{}:queue.effective||{};
  const codecReasons=queue.stale?[]:queue.codec_reasons??queue.activity?.codec_reasons??[];
  const codecStatus=['设置 '+(queue.codec_configured??'—'),s.codec_concurrency==null?'等待工作器上报':'准入 '+s.codec_concurrency];
  if(!queue.stale)codecStatus.push('运行 '+(n.codec??0),'读取媒体 '+(n.probes??0));
  const stages=[['检索',n.searching,w.ready,s.search_concurrency],['识别',n.identifying??n.recognition,w.recognition_queued,lanes.recognition_concurrency],
    ['检验文件',n.verifying,w.verify_ready,s.verify_concurrency],['刮削 / 入库',Math.max(0,(n.importing||0)-(n.codec||0)),Math.max(0,(w.import_ready||0)-(w.codec_ready||0)),s.import_concurrency],
    ['Emby 编码核验',n.codec,w.codec_ready,s.codec_concurrency],
    ['下载检查',n.downloading],['转存 / 上传',n.transfer,null,lanes.transfer_concurrency],['网盘扫描',n.scanning]];
  const effective=queue.stale?null:queue.effective_total;
  const throttled=effective!=null&&effective<queue.configured_total;
  const memory=queue.memory_budget||{};
  const intake=queue.intake;
  const pacing=pacingDescription(intake?.playback,intake?.state,queue.stale);
  const intakeLabel={paused:'全局已暂停',disabled:'自动入库已关闭',outside_window:'等待允许时段',worker_stale:'等待工作器上报',
    playback_priority:'播放优先，暂缓自动入库',playback_paced:'播放保护，低速调度',follow_priority:'追新优先，暂缓新批次，空闲后自动恢复',processing:'有识别或入库任务',ready:'有新资源，等待调度',retry:'等待上游复查',
    review:'待确认或需处理异常',scan_disabled:'网盘扫描已关闭',idle:'暂无符合条件的新资源'};
  const mib=value=>value==null?'—':`${Number(value)} MiB`;
  return (pacing?`<p class="pipeline-description">${esc(pacing)}</p>`:'')+
    `<div class="stats queue-stats">${stages.map(([label,count,pending,limit])=>{
    const detail=[];
    if(pending!=null)detail.push('排队 '+Number(pending));
    if(limit!=null||pending!=null)detail.push('准入 '+(limit==null?'—':Number(limit)));
    return `<div class="queue-stat${!queue.stale&&count?' is-running':''}"><span>${label}</span><strong>${queue.stale?'—':Number(count)||0}</strong>${detail.length?`<small>${detail.join(' · ')}</small>`:''}</div>`;
  }).join('')}</div>`+
    `<div class="queue-capacity"><section><h4>并发和队列</h4>${list([
      ['业务总并发',String(queue.configured_total??1)+' 设置 / '+(effective==null?'等待工作器上报':String(effective)+' 当前上限')],
      ['分项准入','任务 '+(lanes.workflow_concurrency??'—')+' · 识别 '+(lanes.recognition_concurrency??'—')+' · 转存 '+(lanes.transfer_concurrency??'—')],
      ['编码核验',codecStatus.join(' · ')],
      ...(codecReasons.length?[['核验限制',codecReasons.join('，')]]:[]),
      ['定时等待',(w.deferred||0)+' 项 · 等待 Emby 识别 '+(w.emby_wait||0)+' 项'],
      ['连接限流等待','任务 '+(w.account_wait||0)+' · 识别 '+(w.recognition_provider_wait||0)],
      ['入库阶段（含执行中）','文件检验 '+(w.file_pending||0)+' · 整理 '+(w.organize_pending||0)+' · Emby 映射 '+(w.mapping_pending||0)+' · 图片 '+(w.artwork_pending||0)+' · 编码核验 '+(w.codec_pending||0)],
      ['元数据配额等待','入库 '+(queue.waiting?.metadata_wait||0)+' · 识别 '+(queue.waiting?.recognition_metadata_wait||0)]])}</section>`+
    `<section><h4>资源余量</h4>${list([['宿主机可用',mib(memory.host_available_mib)],
      ['Lite 共享预算','可用 '+mib(memory.shared_available_mib)+' · 上限 '+mib(memory.shared_limit_mib)],
      ['工作容器可用',mib(memory.worker_available_mib)],['Emby 容器可用',mib(memory.emby_available_mib)]])}</section></div>`+
    (throttled?`<p class="queue-runtime is-limited">${esc('当前限流 · '+(queue.reasons?.join('，')||'等待资源释放'))}</p>`:'')+
    '<p class="queue-runtime">各阶段显示当前执行数，步骤间隙可能为 0。准入是当前并发上限。编码核验计入入库和业务总并发，播放优先。单盘额度可在<a href="#drives">网盘连接</a>的“网盘设置”中调整。</p>'+
    (intake?`<section class="queue-capacity"><section><h4>自动入库状态</h4>${list([
      ['当前',intakeLabel[intake.state]||'等待状态'],
      ...(intake.state==='playback_paced'&&!queue.stale&&!intake.playback?.stale&&intake.playback?.reason?
        [['播放让行',intake.playback.reason]]:[]),
      ['可识别与待确认',Number(intake.eligible)+' 项可识别 · '+Number(intake.review)+' 项待确认'],
      ...(intake.review_recovery?[['待确认复查',String(intake.review_recovery.examined||0)+' 项已评估 · '+String(intake.review_recovery.submitted||0)+' 项已送核（含目录资料 '+String(intake.review_recovery.nfo_submitted||0)+' 项）']]:[]),
      ['异常与复查',Number(intake.blocked)+' 项阻塞待处理 · '+Number(intake.waiting)+' 项待复查'],['下次上游复查',intake.retry_at?date(intake.retry_at*1000):'—']])}</section></section>`:'');
}
async function refreshQueueActivity(){
  if(me?.role!=='admin'||page!=='automation'||document.hidden)return;
  const region=$('#queue-live');
  if(!region||queueRefreshing===region)return;
  queueRefreshing=region;
  try{
    const data=await api('automation/activity','GET',undefined,loadController.signal);
    if(region.isConnected&&page==='automation')region.innerHTML=renderQueue(data);
  }catch{
    if(region.isConnected)region.innerHTML='暂未获取执行数，稍后自动重试。';
    return false;
  }finally{if(queueRefreshing===region)queueRefreshing=null;}
}
setInterval(refreshQueueActivity,10000);
document.addEventListener('visibilitychange',()=>{if(!document.hidden)refreshQueueActivity()});
const followEpisode=x=>x.follow_collection?`${mediaScope({media_type:'tv',season:x.follow_collection.season,episode_start:x.follow_collection.start,episode_end:x.follow_collection.end})} · ${x.follow_collection.remaining?'待入库 '+x.follow_collection.remaining+' 集':'已完成'}`:
  x.follow_target?mediaScope({media_type:'tv',...x.follow_target}):'待检查';
function followStatus(x){
  if(x.last_error||x.manual_requested)return x.last_error||'等待检查';
  if(!x.enabled)return x.last_checked?'上次 '+date(x.last_checked):'由你触发';
  const round=x.window_state,targets=round?.targets||[];
  if(x.policy.window&&round?.finished)return (round.finished==='imported'?'本轮已入库':'本轮含已取消集')+' · 下轮 '+date(x.next_run);
  const count=targets.filter(x=>x.status==='imported').length;
  return (targets.length?'本轮已入库 '+count+'/'+targets.length+' · ':'')+'下次 '+date(x.next_run);
}
function thumbnailUrl(identity,poster=''){
  const id=identity?.media_id, source=identity?.source, kind=identity?.media_type;
  if(me?.dashboard_thumbnails===false||!['tmdb','tvdb'].includes(source)||!['movie','tv','series'].includes(kind)||!/^\d+$/.test(String(id)))return '';
  const params=new URLSearchParams();
  for(const key of ['season','episode','episode_start','episode_end'])if(identity[key])params.set(key,identity[key]);
  if(poster&&source==='tmdb')params.set('poster',poster);
  const query=params.toString();
  return '/api/lite/thumbnail/'+source+'/'+(kind==='series'?'tv':kind)+'/'+id+(query?'?'+query:'');
}
function mediaCell(identity,content,poster=''){
  const url=thumbnailUrl(identity,poster);
  const image=url?'<img src="'+esc(url)+'" alt="" loading="lazy" decoding="async" width="42" height="63">':'';
  const cover=me?.dashboard_thumbnails===false?'':'<span class="media-thumbnail" aria-hidden="true">'+image+'</span>';
  return '<div class="media-cell">'+cover+'<div class="media-cell-text">'+content+'</div></div>';
}
const mediaRecord=(title,detail='',extra='')=>`<div class="record-content"><strong>${esc(title)}</strong>${detail?`<small>${esc(detail)}</small>`:''}${extra}</div>`;
const mobileRecord=html=>`<small class="mobile-record-detail">${html}</small>`;
const recordTime=value=>value?`<time datetime="${esc(value)}">${esc(date(value))}</time>`:'—';
function pipelinePresentation(data={}){
  const n=data.stages||{}, pace=pacingInfo(data.pacing||{});
  const stages=[['检索',n.searching||0],['下载',n.downloading||0],['上传',n.uploading||0],['文件校验',n.verifying||0]];
  // Codec verification is part of importing. Never count it twice.
  if(Number.isInteger(data.awaiting_codec)){
    const codec=Math.max(0,Math.min(n.importing||0,data.awaiting_codec));
    stages.push(['整理入库',(n.importing||0)-codec],['编码核验',codec]);
  }else stages.push(['入库阶段',n.importing||0]);
  const total=stages.reduce((sum,[,count])=>sum+count,n.blocked||0);
  const blocked=data.blocked??n.blocked??0;
  const queued=data.queued??(data.running!=null&&data.deferred!=null?Math.max(0,total-data.running-data.deferred-blocked):'—');
  const states=[['执行中',data.running??'—'],['排队',queued],['定时等待',data.deferred??'—'],['阻塞',blocked]];
  const notes=[pace.review,pace.last].filter(Boolean);
  notes.push('已入库资源按 Emby 映射版本去重，今日完成按已走完全部步骤的任务计数。');
  if(data.pacing?.mode==='direct')notes.push('直链播放稳定且资源充足时，优先检索和入库云端直存的单集求片与追新。');
  if(data.pacing?.mode==='proxy')notes.push('代理播放期间只做轻量识别和本地整理。');
  if(pace.limited||data.pacing?.mode==='hold')notes.push('整季检索、新增 PT 下载和需要读取视频的编码核验会等到播放空闲。');
  return {pipeline:stages,flow:{total,states,pace,notes,peak:Math.max(1,...stages.map(([,n])=>n))}};
}
function pipelineMarkup(data){
  const {pipeline,flow:{total,states,pace,notes,peak}}=pipelinePresentation(data);
  return `<div class="flow-summary"><span><strong>${total}</strong> 未结束</span>
      <dl>${states.map(([label,n])=>`<div><dt>${label}</dt><dd>${esc(n)}</dd></div>`).join('')}</dl></div>
    <ol class="flow-stages" aria-label="各阶段任务数，不含阻塞">
      ${pipeline.map(([label,n])=>`<li><span>${label}</span><strong>${esc(n)}</strong><progress aria-hidden="true" value="${esc(n)}" max="${peak}"></progress></li>`).join('')}
    </ol>
    <details class="flow-info"><summary>
      <span class="flow-mode"><b>${esc(pace.title||'调度说明')}</b>${esc(pace.policy)}</span>
      ${pace.activity.length?`<span class="flow-recent"><span>近 10 分钟</span>${pace.activity.map(line=>`<span>${esc(line)}</span>`).join('')}</span>`:''}
    </summary><p>${esc(notes.join('　'))}</p></details>`;
}
function resourceTitle(path){
  const parts=String(path||'').split('/');const name=parts.pop();
  return `<div class="record-content resource-title"><strong>${esc(name)}</strong><small title="${esc(path)}">${esc(parts.join('/')+'/')}</small></div>`;
}
// The member dashboard uses the current viewer's catalog and requests only.
function familyOverview(d){
  const c=d.counts||{};
  const recent=d.recent.map(x=>{
    const kind=({Movie:'电影',Series:'剧集',Episode:'单集'})[x.type]||x.type;
    const episodeIdentity={...x.identity,media_type:'tv',season:x.season??x.identity?.season,episode:x.episode??x.identity?.episode};
    const genericEpisode=/^(?:第\s*\d+\s*[集话]|Episode\s*\d+|S\d+E\d+)$/i.test(x.title||'');
    const subtitle=x.series?[mediaScope(episodeIdentity),genericEpisode?'':x.title].filter(Boolean).join(' · '):[kind,x.year].filter(Boolean).join(' · ');
    const title=esc(x.series||x.title);
    return `<article class="family-media">${mediaCell(x.identity,`<strong>${title}</strong><small>${esc(subtitle)}</small>`)}</article>`;
  }).join('');
  const requests=d.requests.map(x=>{
    const done=terminalJob.has(x.status);
    const tone=x.status==='completed'?'complete':x.status==='failed'||x.state==='blocked'?'warning':x.status==='cancelled'?'cancelled':'active';
    const clock=x.next_review_at?`复查 ${recordTime(x.next_review_at)}<span>（北京时间）</span>`:x.completed_at?recordTime(x.completed_at):'';
    const subtitle=[x.identity?.media_type?esc(mediaScope(x.identity)):'',clock].filter(Boolean).join(' · ');
    const status=requestStatus(x);
    const label=status===stateNames.importing&&Object.hasOwn(importStages,x.progress)?importStages[x.progress]:status;
    const detail=`<div class="family-request-title"><strong>${esc(x.title)}</strong><span class="family-status" data-tone="${tone}">${esc(label)}</span></div>
      ${subtitle?`<small>${subtitle}</small>`:''}
      ${!done?`<div class="family-progress">${progress(x.progress||0)}</div>`:''}`;
    return `<article class="family-request">${mediaCell(x.identity,detail)}</article>`;
  }).join('');
  const metrics=[
    ['已入库资源',d.library_total,'M3 4v16M8 4v16M13 4v16M17 5l4 14'],
    ['求片进行中',(c.accepted||0)+(c.downloading||0),'M12 7v5l3 2M21 12a9 9 0 1 1-9-9m5 1.5.1.1M20 8l.1.1'],
    ['已完成求片',c.completed||0,'M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0M8 12l3 3 5-6']
  ].map(([label,value,path])=>`<article class="card family-metric">
    <span>${label}</span><strong>${value==null?'—':esc(value)}</strong>
    <svg aria-hidden="true" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="${path}"/></svg>
  </article>`).join('');
  const panel=(label,content,action='')=>card(label,`<div class="family-panel-body" tabindex="0" aria-label="${label}列表">${content}</div>`,action);
  return `<section class="family-hero">
    <div><p class="family-kicker">家庭媒体库</p><h2 title="${esc(me.username)}">欢迎回来，${esc(me.username)}</h2></div>
    <div class="family-hero-actions"><a class="family-primary" href="#search">查找作品</a>${btn('提交求片','request')}</div>
  </section>
  <div class="family-metrics">${metrics}</div>
  <div class="family-dashboard">
    ${panel('最近入库',recent?`<div class="family-recent">${recent}</div>`:'<div class="empty">暂时没有新的入库作品。</div>')}
    ${panel('我的求片',requests?`<div class="family-requests">${requests}</div>`:'<div class="empty">暂时没有求片记录。</div>','<a href="#requests">查看全部 →</a>')}
  </div>`;
}

function refreshFamilyOverview(node,html){
  const focusable='.family-hero-actions > *, .family-panel-body, .family-dashboard a';
  const current=[...node.querySelectorAll(focusable)].indexOf(document.activeElement);
  const positions=[...node.querySelectorAll('.family-panel-body')].map(el=>[el.scrollLeft,el.scrollTop]);
  node.innerHTML=html;
  node.querySelectorAll('.family-panel-body').forEach((el,i)=>{
    if(positions[i])el.scrollTo(...positions[i]);
  });
  if(current>=0)node.querySelectorAll(focusable)[current]?.focus({preventScroll:true});
}
document.addEventListener('error',event=>{if(event.target instanceof HTMLImageElement&&event.target.closest('.media-thumbnail'))event.target.hidden=true},true);
const overviewThumbnail=x=>me?.dashboard_thumbnails===false?null:thumbnailUrl(x.identity,x.poster_path);
function overviewJobLabel(job){
  const status=job.awaiting_dispatch?'等待确认':jobStatus(job);
  const i=job.identity;
  if(!['tv','series'].includes(i?.media_type)||!(i.episode||i.episode_start))return status;
  const start=i.episode||i.episode_start;
  const range=i.joined_through?'–'+i.joined_through:!i.episode&&i.episode_end&&i.episode_end!==start?'–'+i.episode_end:'';
  return (i.season!=null?'S'+String(i.season).padStart(2,'0'):'')+'E'+String(start).padStart(2,'0')+range+' · '+status;
}
const overviewFollow=rows=>rows.map(x=>({...x,thumbnail:overviewThumbnail(x),
  detail:['追新 '+followEpisode(x).replace(/^第 (\d+) 季 · 第 (\d+) 集$/, '第$1季第$2集'),x.latest_episode!=null?'已入库 '+(x.latest_season!=null?'S'+String(x.latest_season).padStart(2,'0'):'')+'E'+String(x.latest_episode).padStart(2,'0'):'暂无已入库集数'].join(' · '),
  label:x.last_error?'需处理':x.enabled?'定时检查':'仅手动'}));
const overviewFollowRows=rows=>table(['剧集','追新进度','追新状态'],rows.map(x=>[mediaCell(x.identity,esc(x.title)),esc(x.detail),esc(x.label)]));
let overviewModel=null, followRefreshing=false, pipelineRefreshing=false;
function overviewConnections(data){
  return data.items.map(row=>{
    const age=row.last_test?data.now-Date.parse(row.last_test)/1000:Infinity;
    const stale=age>data.stale_seconds;
    return {...row,normal:row.ok===true&&!stale,status:!row.last_test||row.latency_ms==null?'待测量':stale?'上次检测已过期':row.ok?'连接正常':'需检查',
      latency:row.ok&&row.latency_ms!=null?`${row.latency_ms} ms`:'',checked:row.last_test?date(row.last_test):''};
  });
}
const connectionRows=rows=>table(['服务','状态','实测延迟','最后检测'],rows.map(x=>[esc(x.name),esc(x.status),esc(x.latency||'—'),esc(x.checked||'—')]));
async function refreshOverviewFollow(){
  if(me?.role!=='admin'||document.hidden||$('#shell').hidden||page!=='overview'||
    followRefreshing||$('#content').hasAttribute('aria-busy'))return;
  const generation=loading;
  followRefreshing=true;
  try{
    const [data,connections]=await Promise.all([api('overview/subscriptions'),api('overview/connections')]);
    if(page!=='overview'||generation!==loading)return;
    const rows=overviewFollow(data.items);
    if(overviewModel&&$('#content').hasAttribute('data-react-overview')){
      overviewModel.subscriptions=rows;
      overviewModel.connections=overviewConnections(connections);
      window.JianweiUI.showOverview($('#content'),overviewModel);
    }else if($('#overview-follow-rows')){
      $('#overview-follow-rows').innerHTML=overviewFollowRows(rows);
      $('#overview-connection-rows').innerHTML=connectionRows(overviewConnections(connections));
    }
  }catch{ /* Preserve the last available overview if refreshing fails. */ }
  finally{followRefreshing=false;}
}
async function refreshOverviewPipeline(){
  if(me?.role!=='admin'||document.hidden||page!=='overview'||pipelineRefreshing||$('#content').hasAttribute('aria-busy'))return;
  const generation=loading;
  pipelineRefreshing=true;
  try{
    const pipeline=await api('overview/task-pipeline','GET',undefined,loadController.signal);
    if(page!=='overview'||generation!==loading)return;
    if(overviewModel&&$('#content').hasAttribute('data-react-overview')){
      Object.assign(overviewModel,pipelinePresentation(pipeline),{completed:pipeline.completed_today});
      if(Number.isInteger(pipeline.resources))overviewModel.resources=pipeline.resources;
      window.JianweiUI.showOverview($('#content'),overviewModel);
    }else if($('#overview-pipeline')){
      const panel=$('#overview-pipeline'),expanded=panel.querySelector('details')?.open;
      const focused=document.activeElement===panel.querySelector('summary');
      panel.innerHTML=pipelineMarkup(pipeline);
      if(expanded)panel.querySelector('details').open=true;
      if(focused)panel.querySelector('summary').focus({preventScroll:true});
      for(const key of ['resources','completed_today']){
        const counter=$('#overview-'+key);
        if(counter&&Number.isInteger(pipeline[key]))counter.textContent=String(pipeline[key]);
      }
    }
  }catch{}finally{pipelineRefreshing=false}
}
setInterval(refreshOverviewPipeline,10000);
setInterval(refreshOverviewFollow,15000);
document.addEventListener('visibilitychange',()=>{if(!document.hidden){refreshOverviewFollow();refreshOverviewPipeline()}});
let subscriptionRefreshing=false;
async function refreshSubscriptionEpisodes(){
  if(me?.role!=='admin'||document.hidden||page!=='subscriptions'||archivedList||subscriptionRefreshing||$('#content').hasAttribute('aria-busy'))return;
  const generation=loading,path=payload('subscriptions');
  subscriptionRefreshing=true;
  try{
    const data=await api(path);
    if(page!=='subscriptions'||generation!==loading||path!==payload('subscriptions'))return;
    const values=new Map(data.items.map(x=>[x.id,x]));
    document.querySelectorAll('[data-follow-id]').forEach(node=>{
      const row=values.get(node.dataset.followId);
      const value=row&&followEpisode(row);
      if(value&&node.textContent!==value)node.textContent=value;
    });
    document.querySelectorAll('[data-follow-status]').forEach(node=>{
      const row=values.get(node.dataset.followStatus);
      const value=row&&followStatus(row);
      if(value&&node.textContent!==value)node.textContent=value;
    });
  }catch{ /* Keep the currently shown episodes while the network is unavailable. */ }
  finally{subscriptionRefreshing=false;}
}
setInterval(refreshSubscriptionEpisodes,10000);
document.addEventListener('visibilitychange',()=>{if(!document.hidden)refreshSubscriptionEpisodes()});
const bytes=n=>n>=1073741824?(n/1073741824).toFixed(2)+' GiB':(Number(n||0)/1048576).toFixed(1)+' MiB';
const storageModes={cloud_direct:'优先云端直存',local:'本地保留',upload_then_delete:'先下后传'};
const storageLabel=storage=>[storageModes[storage?.mode],storage?.primary].filter(Boolean).join(' · ');
function storageChoice(global, current='', help=''){
  return box('存储方式',select('storage_mode','入库位置',[['','沿用全局 · '+storageLabel(global)],...Object.entries(storageModes)],current)+
    `<p class="muted">${esc(help||'沿用全局时，新任务将使用提交时的设置。')}</p>`);
}
const qualityOptions=[['','沿用默认'],['any','不限'],['2160p','2160p'],['1080p','1080p'],['720p','720p']];
const automaticQualityOptions=[['highest','最高可用画质'],['4320p','优先 4320p（8K）'],['2160p','优先 2160p（4K）'],['1440p','优先 1440p'],['1080p','优先 1080p'],['720p','优先 720p'],['576p','优先 576p'],['480p','优先 480p']];
const automaticQualityHelp='<p class="muted">首选画质缺货时选最高可用画质。同档优先大文件，合集按每集平均体积比较。</p>';
const torrentStates={downloading:'下载中',stalledDL:'等待连接',queuedDL:'下载排队',stoppedDL:'已暂停',pausedDL:'已暂停',uploading:'保种中',stalledUP:'等待上传',stoppedUP:'已停止保种',pausedUP:'已停止保种',queuedUP:'保种排队',checkingDL:'校验中',checkingUP:'校验中',error:'下载错误',missingFiles:'文件缺失'};
const processStates={queued:'待处理',running:'处理中',pending:'待处理',detached:'正在清理',completed:'已完成',failed:'需处理',unmatched:'待确认',recognized:'已识别',submitted:'已提交',review:'待核对',skipped:'已跳过'};
Object.assign(processStates,{matched:'身份已确认',manual:'需要人工确认',waiting:'延后重试',merged:'已与现有媒体合并',cancelled:'已取消'});
const libraryTypes={movies:'电影',tvshows:'剧集',music:'音乐','':'混合媒体',mixed:'混合媒体'};
function viewerChoices(users,lid){
  if(!users.length)return '<p class="muted">还没有家庭账号。</p>';
  const current=lid?users.filter(x=>x.all_libraries||x.libraries.includes(lid)).map(x=>x.id):[];
  return '<div class="actions">'+btn('全选','library-viewers-all')+btn('全不选','library-viewers-none')+'</div>'+
    choiceBoxes('library_viewers',users.map(x=>[x.id,x.name+(!x.enabled?' · 已停用':'')+(x.all_libraries?' · 全部库':'')]),current);
}
const progress=value=>`<progress max="100" value="${Math.min(100,Math.max(0,Number(value)||0))}"></progress> ${Number(value)||0}%`;
const terminalJob=new Set(['completed','failed','cancelled']);
function subtitleSummary(row){
  if(!row.subtitle_enabled)return '';
  const saved=Object.keys(row.labels?.subtitles||{}).length;
  const matched=row.subtitle_priority===1;
  let status='';
  if(row.subtitle_state==='failed')status='字幕同步失败';
  else if(row.subtitle_state==='queued'){
    if(row.subtitle_running)status=matched?'正在同步外挂字幕':'正在检查外挂字幕';
    else if(row.subtitle_priority===-1)status='旧记录待核对字幕索引';
    else if(row.subtitle_error)status='字幕同步等待重试';
    else if(row.subtitle_priority===2)status='已预约重新检查字幕';
    else status=matched?'外挂字幕已匹配，等待同步':'等待扫描字幕目录';
  }else if(row.subtitle_state==='completed'&&!saved){
    status=row.connector_id?'同目录索引已核对，未匹配到外挂字幕':'已检查，未匹配到外挂字幕';
  }
  return [saved?'已保存外挂字幕 '+saved+' 个文件':'',status].filter(Boolean).join(' · ');
}
function mediaScope(identity={}){
  identity=identity||{};
  const season=identity.season?'第 '+identity.season+' 季':identity.season_start?'第 '+identity.season_start+'–'+identity.season_end+' 季':'全部季';
  if(!['tv','series'].includes(identity.media_type))return identity.media_type==='music'?'音乐':'电影';
  if(identity.episode)return season+' · 第 '+identity.episode+(identity.joined_through?'–'+identity.joined_through:'')+' 集';
  if(identity.episode_start)return season+' · 第 '+identity.episode_start+(identity.episode_end&&identity.episode_end!==identity.episode_start?'–'+identity.episode_end:'')+' 集';
  return season;
}
const importStages={90:'Emby 文件识别与映射',95:'Emby 封面同步',96:'Emby 编码核验',97:'Emby 编码核验'};
function jobStatus(job){
  if(job.archived_at)return '已归档';
  if(job.cancel_requested&&!terminalJob.has(job.state))return '正在取消';
  if(job.subscription_scope_excluded&&job.state==='blocked')return '已超出当前追新范围';
  if(job.awaiting_dispatch)return '等待选择来源并执行';
  if(job.retry_schedule?.kind==='daily_rollover'&&job.state==='searching')return '每日预算不足 · 次日复查';
  if(job.range_status&&job.state==='searching')return rangeStatus(job.range_status);
  if(job.waiting_sources&&job.state==='searching')return '等待可用来源';
  if(job.state==='importing'&&Object.hasOwn(importStages,job.progress))return importStages[job.progress];
  return stateNames[job.state]||'等待处理';
}
function jobActions(job){
  const view=btn('详情','job-detail',job.id);
  const resume=job.can_resume_cancelled?btn('恢复执行','resume-follow-job',job.id):'';
  if(job.archived_at)return view+btn('恢复记录','restore-job',job.id)+resume;
  if(terminalJob.has(job.state))return view+resume+(canRunJob(job)?btn('立即重试','retry-job',job.id):'')+btn('归档','archive-job',job.id);
  if(job.cancel_requested)return view;
  const next=job.awaiting_dispatch?job.request_linked?'<a class="row-action-link" href="#requests">前往求片</a>':btn('确认执行','execute',job.id):
    canRunJob(job)?btn('立即复查','retry-job',job.id):'';
  return view+next+btn('取消任务','cancel-job',job.id);
}
const canRunJob=x=>!x.archived_at&&!x.cancel_requested&&!x.worker_active&&!x.awaiting_dispatch&&
  (x.state==='failed'||x.state==='blocked'||!terminalJob.has(x.state)&&(x.last_error||x.waiting_sources||Date.parse(x.next_run)>Date.now()));
const jobOrigin=(p={})=>p._request_origin?'求片':p._subscription_id?'追新':p.collection_only?'合集':null;
function jobDetails(job){
  const i=job.identity||{},p=job.policy||{},source=job.candidate;
  const info=[['任务状态',jobStatus(job)],['媒体范围',mediaScope(i)],['创建于',date(job.created_at)],['最后更新',date(job.updated_at)]];
  if(!job.archived_at&&!terminalJob.has(job.state)&&!job.awaiting_dispatch)info.push(['下次尝试',date(job.next_run)]);
  if(!job.archived_at&&!['completed','cancelled'].includes(job.state)){
    info.push(['自动复查间隔',(p.retry_minutes?'本任务':'沿用全局')+' · '+job.retry_minutes+' 分钟']);
    if(job.daily_unlock_retry?.count)info.push(['每日预算复查',job.daily_unlock_retry.count+' / 3 次 · '+job.daily_unlock_retry.day]);
  }
  if(i.media_id)info.push(['资料编号',[i.source?.toUpperCase(),i.media_id].filter(Boolean).join(' ')]);
  if(job.emby_id)info.push(['Emby 媒体编号',job.emby_id]);
  if(job.expected_count)info.push(['预期覆盖',job.expected_count+' 集']);
  if(job.generation>1)info.push(['执行轮次','第 '+job.generation+' 次']);
  if(job.attempt)info.push(['当前重试次数',job.attempt]);
  const plan=[['任务来源',jobOrigin(p)||(source?'资源获取':'媒体处理')],['存储方式',storageModes[p.mode]],['下载来源策略',showSource[p.source_mode]||'自动选择']];
  if(p.quality&&p.quality!=='any')plan.push(['目标画质',p.quality]);
  if(job.share_fallback)plan.push(['来源调整',job.share_fallback+'；已优先检索缺失单集']);
  if(job.target_account)plan.push(['目标网盘',job.target_account]);
  if(job.download_added)plan.push(['下载器', '已提交种子']);
  if(job.preferred_sources?.length)plan.push(['指定来源',job.preferred_sources.join('、')]);
  const release=source?list([['来源标题',source.title],['资源站点',source.site],['来源体积',source.size?bytes(source.size):'—'],['当前做种',source.seeders??'—']]):'';
  const sliced=source?.collection&&i.episode;
  return `<h3 class="record-title">${esc(job.title)}</h3><div class="job-progress">${progress(job.progress)}</div>`+
    (job.last_error?`<p class="notice job-error">${esc(job.last_error)}</p>`:'')+
    box('任务进度',list(info))+box('入库与下载设置',list(plan))+
    (release?box(sliced?'来源合集 · 只取目标单集':'已匹配来源',release):'')+
    (job.file_count?box(job.state==='completed'?'已入库文件':'任务文件',`<p class="muted">共 ${esc(job.file_count)} 个文件${job.file_count>job.files.length?'，显示前 '+job.files.length+' 个':''}</p>`+
      table(['文件名','大小'],job.files.map(x=>[esc(x.name),bytes(x.size)]))):'')+
    (job.history?.length?box('近期执行记录',`<ol class="job-history">${job.history.map(x=>`<li><time>${esc(date(x.created_at))}</time><span>${esc(x.message)}</span></li>`).join('')}</ol>`):'');
}
let toastTimer;
function toast(msg,duration=6000){
  if(logoutPending)return;
  const node=$('#toast');
  clearTimeout(toastTimer);node.textContent=msg;node.hidden=false;
  toastTimer=setTimeout(()=>node.hidden=true,duration);
}
async function api(path,method='GET',body,signal){
  const revision=sessionRevision;
  const r=await fetch('/api/'+path,{signal,method,credentials:'same-origin',cache:'no-store',headers:{'Content-Type':'application/json','X-JW-Intent':'admin'},body:body===undefined?undefined:JSON.stringify(body)});
  const sessionEndpoint=path==='lite/me';
  if(r.status===401&&!sessionEndpoint&&me&&revision===sessionRevision&&!signal?.aborted&&!['lite/login','lite/recover'].includes(path)){
    confirmSession(revision);
  }
  let d;
  try{d=await r.json()}catch{if(r.status!==429)throw Error('服务未返回有效响应');d={detail:'请求过于频繁，请稍后重试'};}
  if(!r.ok){
    const error=Error(typeof d.detail==='string'?d.detail:JSON.stringify(d.detail||'操作未完成'));
    error.status=r.status;
    const retry=r.headers?.get('Retry-After');
    if(retry)error.retryAfter=Number(retry)||Math.max(0,Math.ceil((Date.parse(retry)-Date.now())/1000))||0;
    error.sessionExpired=sessionEndpoint&&r.status===401&&r.headers.get('X-JW-Session')==='expired';
    throw error;
  }
  if(method!=='GET')pageSnapshots.clear();
  return d;
}
function confirmSession(revision){
  if(sessionProbe?.revision===revision)return;
  const probe={revision};
  sessionProbe=probe;
  api('lite/me').catch(error=>{
    if(revision===sessionRevision&&error.sessionExpired)showLogin('登录会话已过期，请重新登录。');
  }).finally(()=>{if(sessionProbe===probe)sessionProbe=null});
}
function showLogin(message=''){
  sessionRevision++;
  me=null;
  loading++;
  loadController?.abort();
  titleController?.abort();
  setNav(false,false);
  titleResults=[];titleQuery=queuedTitle=lookupQuery='';titleKind='all';titleSource='auto';
  statePage='';pageNo=1;archivedList=false;selectedRows.clear();
  windowItems=[];windowConnectors=[];gatewayRows=[];domainLines=[];torrentRows=[];
  searchItems=[];metadataItems=[];lookupSources=[];lookupReturn=null;callback=null;
  driveSchemas={};authSchema=null;searchOptions={};resourceQuery=null;
  $('#fields').replaceChildren();$('#global-search')?.reset();$('.filters').reset();
  $('#identity').textContent='';$('#avatar').textContent='';
  $('#dialog-title').textContent='';$('#form-error').textContent='';
  pageSnapshots.clear();
  clearOverview();
  $('#content').replaceChildren();
  delete $('#content').dataset.view;
  $('#dialog').close();
  $('#toast').hidden=true;$('#toast').textContent='';
  $('#shell').hidden=true;
  sessionConnectionPanel.hidden=true;
  $('#login-form').hidden=false;
  $('#login-error').textContent=message;
  $('#login').hidden=false;
}
function modal(title,html,fn,options={}){
  if(logoutPending)return;
  const save=$('#save');$('#dialog-title').textContent=title;$('#fields').innerHTML=html;compactActions($('#fields'));$('#form-error').textContent='';save.hidden=!fn;save.textContent=options.label||'保存';save.dataset.pending=options.pending||'正在保存，请稍候…';callback=fn;refreshFields();if(!$('#dialog').open)$('#dialog').showModal();const body=$('#dialog .dialog-body');if(body)body.scrollTop=0
}
$('#cancel').onclick=()=>{lookupReturn=null;$('#dialog').close()};
$('#dialog').addEventListener('cancel',event=>{if($('#save').disabled)event.preventDefault();else lookupReturn=null});
$('#dialog').addEventListener('close',()=>{if(!$('#dialog').open){$('#revealed-family-password')?.remove();$('#revealed-recovery-code')?.remove()}});
$('#editor').onsubmit=async e=>{
  e.preventDefault();
  if(!callback||$('#save').disabled)return;
  const save=$('#save'), label=save.textContent, form=new FormData(e.target);
  if(!$('#form-status'))$('#form-error').insertAdjacentHTML('beforebegin','<p id="form-status" role="status" hidden></p>');
  const status=$('#form-status');
  save.disabled=$('#cancel').disabled=true;
  $('#fields').inert=true;$('#editor').setAttribute('aria-busy','true');$('#form-error').textContent='';
  save.textContent='处理中…';status.textContent=save.dataset.pending;status.hidden=false;
  try{
    const result=await callback(form);
    $('#dialog').close();
    if(result?.sign_in_again){showLogin(result.message);return;}
    if(result?.family_password){
      modal('已保存的家庭密码',`<p>${result.verified_current?'当前密码已验证，20 秒后自动隐藏。':'20 秒后隐藏。若在 Emby 原生界面改过密码，这里仍是 Lite 最后保存的版本。'}</p><p class="recovery-code" id="revealed-family-password"><code>${esc(result.family_password)}</code></p>`);
      const revealed=$('#revealed-family-password');setTimeout(()=>{if(revealed.isConnected)revealed.textContent='密码已隐藏'},20000);
      return;
    }
    if(result?.recovery_code){
      modal('账号恢复码',`<p>${result.recovery_view?'请妥善保管，仅在本人核验密码后显示。':'请妥善保管新的恢复码，旧码随即失效。'}</p><p class="recovery-code" id="revealed-recovery-code"><code>${esc(result.recovery_code)}</code></p>`);
      const revealed=$('#revealed-recovery-code');setTimeout(()=>{if(revealed.isConnected)revealed.textContent='恢复码已隐藏，可在账号安全中重新查看'},30000);
    }
    else if(result?.report)modal('批量操作结果',result.report);
    else if(!result?.silent)toast((result?.message||'已保存')+(result?.storage?' · '+storageLabel(result.storage):''));
    if(!result?.silent)void load();
  }catch(err){$('#form-error').textContent=err.message}
  finally{if(save.textContent==='处理中…')save.textContent=label;save.disabled=$('#cancel').disabled=false;status.hidden=true;$('#fields').inert=false;$('#editor').removeAttribute('aria-busy')}
};
const metadataNames={tmdb:'TMDB',tvdb:'TheTVDB',bangumi:'Bangumi',tvmaze:'TVmaze'};
const metadataOptions=kind=>[['auto','按优先级自动选择'],...lookupSources.filter(row=>kind==='all'||row.kinds.includes(kind)).map(row=>[row.id,row.canonical?row.name:row.name+' · 辅助资料'])];
async function readLookupSources(readSource=api){
  try{lookupSources=(await readSource('lite/metadata-sources')).items.filter(row=>row.configured)}catch{}
}
function showMetadataMatches(d,kind){
  metadataItems=d.items.map(x=>({title:x.title||x.name,original:x.original_title||x.original_name,source:x.source||d.source,
    media_id:x.id,media_type:kind,poster_path:x.poster_path,metadata_links:x.metadata_links,canonical:x.canonical!==false,
    year:Number(String(x.release_date||x.first_air_date||x.year||'').slice(0,4))||undefined}));
  return modal('确认作品身份',(d.message?`<p class="muted">${esc(d.message)}</p>`:'')+table(['作品','年份','资料源','操作'],metadataItems.map((x,i)=>[
    mediaCell(x,esc(x.title)+(x.original&&x.original!==x.title?'<br><small>'+esc(x.original)+'</small>':''),x.poster_path),esc(x.year||'—'),
    esc(metadataNames[x.source]||x.source),btn(x.canonical?'使用这部作品':'核对影视身份',x.canonical?'metadata-use':'metadata-resolve',String(i))]))+
    btn('重新查找','metadata-lookup')+(lookupReturn?btn('返回编辑','metadata-return'):''));
}
const linkedSources=links=>Object.keys(links).map(k=>metadataNames[k]||k).join('、');
const metadataLinks=x=>`<input type="hidden" name="metadata_links" value="${esc(JSON.stringify(x.metadata_links||{}))}" data-identity="${esc(`${x.source||'tmdb'}:${x.media_id||''}:${x.media_type||'movie'}`)}"><p class="muted" data-metadata-links ${Object.keys(x.metadata_links||{}).length?'':'hidden'}>已关联辅助资料 · ${esc(linkedSources(x.metadata_links||{}))}</p>`;
function metadataPicker(x,kind){
  const selected=Object.keys(x.metadata_links||{})[0]||'auto';
  return '<div class="metadata-picker">'+select('preferred_lookup_source','查找资料源',metadataOptions(kind),selected)+btn(kind==='tv'?'按剧名查找':'按片名查找','metadata-lookup')+'</div>'+metadataLinks(x)+
    `<details class="manual-identity"><summary>影视编号 <span data-selected-identity>${x.media_id?'· '+esc(metadataNames[x.source]||x.source)+' '+esc(x.media_id):'· 可手动填写'}</span></summary>`+pair(select('source','影视编号来源',[['tmdb','TMDB'],['tvdb','TheTVDB']],x.source||'tmdb'),field('media_id','影视编号',x.media_id||'','number'))+'</details>';
}
const identityFields=(x={},seasonRange=false)=>field('title','作品名',x.title||'')+select('media_type','类型',[['movie','电影'],['tv','剧集']],x.media_type||'movie')+metadataPicker(x,'movie')+field('year','年份（电影建议填写）',x.year||'','number')+'<div data-episode-fields>'+
  (seasonRange?field('season','季数（可选）',x.season||'','text','留空查全部季，填 1 查第 1 季，填 1-3 查第 1 至 3 季。填写集数时请先选一个具体的季。'):field('season','季数（电影留空）',x.season||'','number'))+
  field('episode','单集（整季留空）',x.episode||'','number')+field('episode_start','合集起始集（可选）',x.episode_start||'','number')+field('episode_end','合集结束集（可选）',x.episode_end||'','number')+'</div>';
function identity(f,seasonRange=false){
  const x={source:f.get('source'),media_id:Number(f.get('media_id')),media_type:f.get('media_type')||'tv'};
  if(!Number.isInteger(x.media_id)||x.media_id<1)throw Error('请先查找并选定作品，或填写已确认的影视编号。');
  const field=$('#editor [name=metadata_links]');
  const links=field?.dataset.identity===`${x.source}:${x.media_id}:${x.media_type}`?JSON.parse(f.get('metadata_links')||'{}'):{};
  if(Object.keys(links).length)x.metadata_links=links;
  for(const k of x.media_type==='tv'?['season','episode','episode_start','episode_end','year']:['year']){
    const value=f.get(k)?.trim();if(value)x[k]=seasonRange&&k==='season'?value:Number(value);
  }
  return x;
}
function payload(path){const state=$('#state').value;let extra=page==='jobs'?'&state='+encodeURIComponent(state):page==='requests'?'&status='+encodeURIComponent(state):page==='resources'?'&status='+encodeURIComponent(state||'all'):'';return path+(path.includes('?')?'&':'?')+'page='+pageNo+'&q='+encodeURIComponent($('#query').value)+extra+(['jobs','subscriptions'].includes(page)&&archivedList?'&archived=true':'')}
const pageSnapshots=new Map();
let loadController=null;
function rememberPage(key,result,view,keepMarkup=false,manual=false){
  if(result.partial)pageSnapshots.delete(key);
  else if(!['users','security'].includes(view)){
    pageSnapshots.delete(key);
    pageSnapshots.set(key,{...result,at:performance.now()});
    if(pageSnapshots.size>8)pageSnapshots.delete(pageSnapshots.keys().next().value);
  }
  return showPage(result,view,keepMarkup,manual);
}
// Keep secondary reads off the critical path. A response belongs to a
// single mounted panel and must never replace a newer page or edit form.
const panelNames={scan:'扫描计划',batches:'识别批次',deletions:'删除记录',alerts:'待处理事项',inventory:'实际占用',estimate:'图片空间估算'};
const panel=key=>`<div data-panel="${key}"><p class="muted" role="status">正在读取${panelNames[key]}…</p></div>`;
const panels={
  scan:['resources/scan-settings',scanSummary],
  alerts:['automation/alerts',d=>table(['事项','说明'],d.items.map(x=>[esc(x.title||x.kind),esc(x.message||x.reason)]))],
  batches:['resources/automation?summary=true',b=>card('自动识别批次',table(['状态','进度','最近更新','操作'],b.items.map(x=>[esc(processStates[x.state]||x.state),`${x.cursor}/${x.total}`,date(x.updated_at),btn('查看结果','resource-batch-result',x.id)+(['queued','running'].includes(x.state)?btn('取消剩余识别','resource-batch-cancel',x.id):'')])))],
  deletions:['resources/deletions/list',removals=>card('删除记录',table(['编号','状态','更新时间','说明'],removals.items.map(x=>[esc(x.resource_id),esc(processStates[x.state]||x.state),date(x.updated_at),esc(x.error||(x.origin==='iso'?'网盘 ISO 自动处理':''))])))],
  inventory:['storage/inventory',i=>card('实际占用',`<div id="media-usage">${mediaUsage(i.areas.metadata)}</div>`+
      list(Object.entries(i.areas).filter(([key])=>key!=='metadata').map(([key,value])=>[({downloads:'下载源',staging:'上传暂存'})[key]||key,`${bytes(value.allocated)} · ${value.unique_files??value.files} 个独立文件${value.bounded?'（部分统计）':''}`]))+
      table(['内容','状态','已占用','保留原因'],i.downloads.map(x=>[esc(x.title),esc(stateNames[x.state]||x.state),bytes(x.allocated),esc(x.reason)])))+
    card('失败副本的暂存',table(['内容','大小','检查结果','操作'],i.failed_replicas.map(x=>[esc(x.media_id),bytes(x.bytes),esc(x.reason),x.complete?btn('核验并清理','storage-replica-clean',x.id):'保留断点'])))],
  estimate:['lite/artwork-quality',artworkEstimate],
};
async function fillPanel(node,signal){
  const key=node.dataset.panel, [path,render]=panels[key];
  node.setAttribute('aria-busy','true');
  try{
    const data=await api(path,'GET',undefined,signal);
    if(!node.isConnected||signal?.aborted)return;
    node.innerHTML=render(data);
    if(key==='estimate')node.dataset.measured=String(data.measured_at||0);
    compactActions(node);
    if(key==='scan')updateScanTimes(data);
  }catch(error){
    if(node.isConnected&&!signal?.aborted)node.innerHTML=`<p role="alert">${panelNames[key]}读取失败 · ${esc(error.message)} ${btn('重试','retry-panel',key)}</p>`;
    return false;
  }finally{node.removeAttribute('aria-busy')}
}
let readingUsage=false;
async function refreshUsage(){
  if(readingUsage||me?.role!=='admin'||document.hidden||$('#shell').hidden)return;
  const usage=page==='storage'&&$('#media-usage');
  const estimate=$('#dialog').open&&$('#fields [data-panel="estimate"]');
  if(!usage&&!estimate)return;
  readingUsage=true;
  try{
    const d=await api('lite/storage-usage');
    if(!d.incremental)return;
    if(usage?.isConnected&&page==='storage')usage.innerHTML=mediaUsage(d);
    if(estimate?.isConnected&&$('#dialog').open&&!estimate.hasAttribute('aria-busy')){
      if(d.pending_initial)estimate.innerHTML=artworkEstimate(d);
      else if(estimate.dataset.measured!==String(d.measured_at))await fillPanel(estimate);
      else if(estimate.querySelector('.meter-status'))estimate.querySelector('.meter-status').outerHTML=meterStatus(d);
    }
  }catch{ /* Keep the previous timestamp and retry only while the panel is visible. */ }
  finally{readingUsage=false}
}
setInterval(refreshUsage,15000);
function showPage(result,view,keepMarkup=false,manual=false){
  const pending=[];
  const node=$('#content');
  node.dataset.view=view;
  windowItems=result.items;windowConnectors=result.connectors;torrentRows=result.downloads;
  if(result.model){
    if(!node.hasAttribute('data-react-overview')){node.replaceChildren();node.setAttribute('data-react-overview','');}
    overviewModel=result.model;
    window.JianweiUI.showOverview(node,overviewModel);
    return;
  }
  clearOverview();
  if(!keepMarkup){
    if(view==='overview'&&me.role!=='admin'&&node.querySelector('.family-dashboard'))refreshFamilyOverview(node,result.html);
    else node.innerHTML=result.html;
    compactActions(node);syncSelection();
  }
  for(const item of node.querySelectorAll('[data-panel]'))pending.push(fillPanel(item,loadController.signal));
  if(view==='automation')pending.push(refreshQueueActivity());
  if((view==='gateway'||view==='drives')&&me.role==='admin')pending.push(refreshCapacity());
  if(view==='resources')updateScanTimes();
  if(view==='search'){
    if(queuedTitle){
      const q=queuedTitle;queuedTitle='';
      pending.push(findTitles(q));
    }else if(titleQuery){
      if(manual)pending.push(findTitles(titleQuery,titleKind,titleSource));
      else{syncTitleForm();showTitleResults()}
    }
  }
  const query=$('#query').value.trim().toLocaleLowerCase();
  if(!keepMarkup&&query&&!pagedViews.has(view)){
    let visible=0;
    const rows=node.querySelectorAll('tbody tr');
    for(const row of rows){
      row.hidden=!row.textContent.toLocaleLowerCase().includes(query);
      if(!row.hidden)visible++;
    }
    if(rows.length&&!visible)node.insertAdjacentHTML('afterbegin','<p class="filter-empty" role="status">当前页面没有匹配的记录，请更换关键词或清空筛选。</p>');
  }
  if(manual)return Promise.allSettled(pending).then(done=>!result.partial&&done.every(x=>x.status==='fulfilled'&&x.value!==false));
}
async function load({navigate=false,passive=false,manual=false}={}){
if(!me||(passive&&$('#refresh').disabled))return;
const n=++loading;
page=location.hash.slice(1)||'overview';
if(!pages[page]||me.role!=='admin'&&!familyViews.has(page)){
  page='overview';
  history.replaceState(history.state,'','#overview');
}
const view=page;
$('#page-title').textContent=pageLabel(view,me.role);$('#section-label').textContent=pageLabel(view,me.role);
$('#description').textContent=me.role!=='admin'&&view==='overview'?'查看最近入库与我的求片进展。':me.role!=='admin'&&view==='gateway'?'复制客户端地址，或检测当前网络的播放规则。':descriptions[view];
const states=pageStates[view];
$('#state-label').hidden=!states;
if(statePage!==view){
  $('#state').replaceChildren(new Option(view==='resources'?'当前资源':'全部状态',''),...(states||[]).map(state=>new Option(mappingStates[state]||stateNames[state],state)));
  statePage=view;
}
$('.filters').hidden=['overview','search','system','storage','automation','security','gateway'].includes(view);
document.querySelectorAll('#nav a').forEach(a=>{if(a.hash==='#'+view)a.setAttribute('aria-current','page');else a.removeAttribute('aria-current')});
const content=$('#content'),key=JSON.stringify([view,pageNo,archivedList,$('#query').value,$('#state').value]);
loadController?.abort();
const controller=new AbortController();
loadController=controller;
const read=resource=>api(resource,'GET',undefined,controller.signal);
syncPageControls(view);
content.dataset.filtered=($('#query').value.trim()||$('#state').value)?'yes':'no';
syncFilterButton();
const previous=pageSnapshots.get(key);
if(navigate&&previous&&!(view==='gateway'&&me.role!=='admin')){
  showPage(previous,view);
  if(performance.now()-previous.at<15000){content.removeAttribute('aria-busy');delete content.dataset.refreshing;return;}
}else if(content.dataset.view!==view){
  clearOverview();
  content.innerHTML='<section class="card page-loading" role="status">正在加载'+esc(pages[view])+'…</section>';
}
content.dataset.view=view;
content.dataset.refreshing='';
content.setAttribute('aria-busy','true');
try{let html='',items=[],connectors=windowConnectors,listPaging=null,downloads=torrentRows,partial=false;
if(view==='overview'&&me.role!=='admin'){html=familyOverview(await read('lite/household'))}
else if(view==='overview'){
  const [d,r,connections]=await Promise.all([read('overview'),read('lite/status'),read('overview/connections')]);
  const links=overviewConnections(connections);
  if(n===loading&&window.JianweiUI){
    const model={
      paused:d.system.paused,worker:d.worker_seen?date(d.worker_seen*1000):'等待启动',resources:d.resources,free:d.free_gb,completed:d.completed_today,errors:d.errors,
      memory:budgetSummary(r.resource_budget||{}),
      ...pipelinePresentation(d.pipeline||{stages:d.counts,completed_today:d.completed_today}),
      jobs:d.recent_jobs.map(x=>({...x,thumbnail:overviewThumbnail(x),label:overviewJobLabel(x)})),
      subscriptions:overviewFollow(d.subscriptions),
      connections:links,
    };
    rememberPage(key,{model,connectors,items,downloads},view);
    return true;
  }
  html=`<section class="dashboard-banner"><div><small>媒体工作台</small><h2>媒体库与入库进度</h2><p>${d.system.paused?'自动调度已暂停，仍可手动处理。':'自动调度正在运行。'}<span>工作器 ${d.worker_seen?date(d.worker_seen*1000):'等待启动'}</span></p></div><div class="actions">${btn('创建求片','request')}${btn(d.system.paused?'恢复自动任务':'暂停自动任务','pause')}</div></section>`+
    `<div class="stats">${[['已入库资源',d.resources,'resources'],['可用空间',d.free_gb+' GiB'],['今日完成',d.completed_today,'completed_today'],['自动任务',d.system.paused?'已暂停':'运行中']].map(([k,v,key])=>`<div class="stat card"><span>${k}</span><strong${key?' id="overview-'+key+'"':''}>${esc(v)}</strong></div>`).join('')}</div>`+
    '<div class="overview-panels">'+
    card('任务流水线',`<div id="overview-pipeline">${pipelineMarkup(d.pipeline||{stages:d.counts})}</div>`,`<a href="#jobs">查看任务 ↗</a>`,'overview-queue')+
    resourceCard(r.resource_budget||{})+'</div><div class="dashboard-grid">'+
    card('近期任务',table(['任务','状态','进度'],d.recent_jobs.map(x=>[mediaCell(x.identity,esc(x.title)),x.awaiting_dispatch?'等待确认':esc(jobStatus(x)),progress(x.progress)])),`<a href="#jobs">查看全部</a>`)+
    card('近期追新','<div id="overview-follow-rows">'+overviewFollowRows(overviewFollow(d.subscriptions))+'</div>',`<a href="#subscriptions">查看追新</a>`)+
    card('连接与刮削','<div id="overview-connection-rows">'+connectionRows(links)+'</div>'+list([['SSD 元数据目录',d.metadata_writable?'可写':'不可写'],['24 小时内错误',d.errors]]),`<a href="#audit">查看记录</a>`)+`</div>`;
}
else if(view==='requests'){
  const d=await read(payload('lite/requests'));items=d.items;listPaging=paging(d);
  html=card('求片',table(['内容','提交者','状态','完成时间','操作'],items.map(x=>[
    mediaCell(x.payload.identity,mediaRecord(x.payload.title,mediaScope(x.payload.identity),mobileRecord(esc(requestStatus(x))+(x.completed_at?' · '+recordTime(x.completed_at):` · ${esc(x.progress??0)}%`)))),
    esc(x.requester),requestStatusCell(x)+(x.status==='completed'?'':`<br><small>${esc(x.progress??0)}%</small>`),recordTime(x.completed_at),
    (me.role==='admin'&&x.awaiting_dispatch?btn('选择来源并执行','request-execute',x.require_key):'')+btn('详情','detail',x.require_key)+(x.can_retry?btn(x.state==='failed'?'立即重试':'立即复查','retry-job',x.job_id):'')+more(['completed','failed','cancelled'].includes(x.status)?btn('归档','archive-request',x.require_key):['accepted','downloading'].includes(x.status)?btn('取消求片','cancel-request',x.require_key):'')
  ]),{compact:true,mobileHidden:[1,2,3]})+listPaging.html,btn('提交求片','request')+(me.role==='admin'?btn('求片规则','request-rules'):''));
}
else if(view==='search'){
  await readLookupSources(read);
  html=card('按片名搜索','<form id="title-discovery" class="title-discovery" role="search">'+
    field('q','片名',titleQuery,'search')+select('kind','类型',[['all','电影与剧集'],['movie','电影'],['tv','剧集']],titleKind)+select('lookup_source','查找资料源',metadataOptions(titleKind),titleSource)+
    '<button class="primary">搜索</button></form><div id="title-search-status" role="status"></div><div id="title-results"></div>',
    me.role==='admin'?btn('指定作品检索下载源','resource-search'):'');
}
else if(view==='downloaders'){
  const [d,c]=await Promise.all([read('downloads'),read('connectors')]);
  connectors=c.items;downloads=d.items;
  html=card('下载与保种',list([['新任务继续保种',toggleLabel(d.seed_enabled)],['保留下载源',toggleLabel(d.retain_source)]])+
    table(['种子','状态 / 进度','下载 / 上传','分享率','操作'],d.items.map(x=>{
      const key=x.connector_id+'/'+x.hash;
      return [esc(x.name)+'<br><small>'+bytes(x.size)+'</small>',esc(torrentStates[x.state]||'等待处理')+'<br>'+progress(Math.round((x.progress||0)*100)),
        esc(bytes(x.dlspeed)+'/s · '+bytes(x.upspeed)+'/s'),esc(Number(x.ratio||0).toFixed(2))+(x.ratio_limit>=0&&x.ratio_limit!=null?'<br><small>上限 '+esc(x.ratio_limit)+'</small>':''),x.owned&&x.job_id?
          (/^(paused|stopped|queued)/i.test(x.state)?btn('开始','torrent-start',key):btn('暂停','torrent-stop',key))+btn('保种设置','torrent-policy',key)+more(btn('种子分享率上限','torrent-ratio',key)+btn('清理选项','torrent-clean',key)):'只读'];
    })),btn('存储与保种设置','storage')+btn('PT 站分享率保护','source-ratios')+btn('应用 PT 连接设置','pt-settings'))+
    card('下载历史',table(['任务','状态','进度','更新时间','信息'],d.history.map(x=>[esc(x.title),esc(stateNames[x.state]||x.state),progress(x.progress),date(x.updated_at),esc(x.last_error)])))+
    card('本地源清理记录',table(['种子','操作','状态','说明'],d.cleanups.map(x=>[esc(x.name),esc(({keep:'删除种子、保留文件',auto:'凭证核验清理',all:'删除本地源'})[x.mode]),esc(processStates[x.state]||x.state),esc(x.error)+(x.state==='failed'?btn('核验后重试','torrent-clean-retry',x.id):'')])))+
    card('下载器连接',table(['名称','状态','操作'],connectors.filter(x=>x.kind==='qbittorrent').map(x=>[esc(x.name),toggleLabel(x.enabled),btn('设置','connector',x.id)+btn('测试','test',x.id)])),btn('添加连接','connector'));
}
else if(view==='metadata'){
  const [p,c,a,images]=await Promise.all([read('metadata/providers'),read('connectors'),read('automation/settings'),read('lite/artwork-quality?summary=true')]);
  connectors=c.items;
  html=card('刮削资料源',table(['资料源','授权要求','状态','操作'],p.items.map(x=>{
    const row=x.connections[0];
    return [esc(x.name),esc(x.credentials),row?(row.health?.ok?'验证通过':row.enabled?'已启用 · 待检测':'已停用'):'待配置',
      row?btn('配置','connector',row.id)+btn('实时检查','test',row.id)+btn(row.enabled?'停用':'启用','toggle-connector',row.id):btn('配置','metadata-connector',x.kind)];
  })),btn('启用公开资料源','metadata-public')+btn('调整优先级','metadata-order'))+
  card('封面与资料',list([['片库封面与剧照',toggleLabel(a.settings.media_artwork)],['图片档次',images.profiles?.[images.profile]?.label||'省空间'],['已有图片',artworkProgress(images)],['演员资料与头像',toggleLabel(a.settings.people_images)],['简介、厂牌等扩展资料',toggleLabel(a.settings.rich_metadata)]]),btn('设置刮削范围','metadata-assets')+btn('图片档次','artwork-profile'));
}
else if(['sites','emby','drives'].includes(view)){
  const [d,status]=await Promise.all([read('connectors'),view==='sites'?hostStatus(read):null]);
  const browser=status?browserStatus(status):{};
  connectors=d.items;
  const kinds={sites:['mteam','torznab','rss','dianying'],emby:['emby'],drives:['openlist']}[view];
  const labels={emby:'Emby',openlist:'OpenList',mteam:'馒头',torznab:'Torznab',rss:'RSS',dianying:'癫影'};
  items=connectors.filter(x=>kinds.includes(x.kind));
  html=card(pages[view],table(['名称','类型','状态','操作'],items.map(x=>{
    const drive=view==='drives',dian=x.kind==='dianying';
    const extras=btn(x.enabled?'停用':'启用','toggle-connector',x.id)+(drive?
      btn('播放能力测试','drive-probe',x.id)+btn('播放方式','gateway',x.id)+(['Quark','UC'].includes(x.config.driver)?btn('配对 TV 读取','tv-pair',x.id):'')+btn('更新凭据','credentials',x.id)+btn('删除连接','remove-drive',x.id):'');
    const primary=btn('设置','connector',x.id)+(drive?btn('浏览目录','browse',x.id):dian?btn('解锁预算','dian-budget',x.id):btn('实时测试','test',x.id));
    return [esc(x.name),esc(x.config.driver||labels[x.kind]),!x.enabled?'已停用':dian&&browser.note?browser.note:'已启用',primary+more((drive||dian?btn('实时测试','test',x.id):'')+extras)];
  })),btn('添加连接','connector')+(view==='drives'?btn('托管网盘驱动','mount-drive'):'')+
    (view==='emby'?'<a class="row-action-link" href="#users">管理家庭账号</a>'+btn('应用默认转码策略','server-policy'):'')+(view==='sites'?btn('PT 站分享率保护','source-ratios'):''));
  if(view==='emby')html+=card('Emby 显示设置','<p class="muted">服务器名称会显示在连接此服务器的客户端中，与 Lite 后台名称和连接备注相互独立。网页图标只影响支持自定义 CSS 的自托管 Emby 网页。</p>',
    btn('修改服务器名称','brand-name','emby')+btn('更换网页图标','brand-icon','emby'));
  if(view==='drives')html+=playbackCapacityCard()+card('授权与能力','<p class="muted">115 优先。其他网盘可通过 OpenList 驱动接入，授权方式以驱动实际支持为准。</p>',btn('扫码 / OAuth','drive-auth'));
  if(view==='sites'){
    partial=Boolean(browser.unknown);
    const message=partial?'<p class="notice" role="alert">'+browser.note+'。'+esc(status.hostError)+'</p>':
      '<p class="muted">'+(browser.note?browser.note+'。仍可编辑癫影连接和解锁预算。':'已开启。自动解锁只在账号允许时按独立的次数与积分预算执行。')+'</p>';
    html+=card('癫影浏览器',message,(partial?btn('重试','retry-page'):'')+'<a href="#system">浏览器服务设置</a>');
  }
}
else if(view==='jobs'){
  const d=await read(payload('jobs'));items=d.items;listPaging=paging(d);
  html=card(archivedList?'已归档的任务':'持久任务',selectionBar('batch-jobs','批量操作')+table(['选择','内容','状态 / 进度','最后更新','操作'],items.map(x=>[
    rowChoice(x.id,x.title),
    mediaCell(x.identity,mediaRecord(x.title,mediaScope(x.identity),`<small class="desktop-detail">${esc([jobOrigin(x.policy),x.source_name].filter(Boolean).join(' · '))}</small>${x.episode_file?`<small class="release-name desktop-detail">${x.state==='completed'?'已入库':'已选文件'} · ${esc(x.episode_file)}</small>`:x.release_title&&x.release_title!==x.title?`<small class="release-name desktop-detail">来源 · ${esc(x.release_title)}</small>`:''}${mobileRecord(esc(jobStatus(x))+' · '+esc(x.progress)+'% · '+recordTime(x.updated_at))}`)),
    `<div class="record-status"><span>${esc(jobStatus(x))}</span><div class="job-progress">${progress(x.progress)}</div>${x.last_error?`<small class="job-error-inline" title="${esc(x.last_error)}">${esc(x.last_error)}</small>`:''}</div>`,
    esc(date(x.updated_at)),jobActions(archivedList?{...x,archived_at:true}:x)
  ]),{compact:true,mobileHidden:[2,3]})+listPaging.html,btn(archivedList?'返回任务':'查看归档','toggle-archive-list'));
}
else if(view==='subscriptions'){
  const [d,storage]=await Promise.all([read(payload('subscriptions')),read('lite/storage-policy')]);items=d.items;listPaging=paging(d);
  html=card(archivedList?'已归档的追新':'追新订阅',selectionBar('batch-subscriptions','批量操作')+table(['选择','作品','检查方式','追新集','下载方式','状态','操作'],items.map(x=>[
    rowChoice(x.id,x.title),mediaCell(x.identity,mediaRecord(x.title,'',mobileRecord(`<span data-follow-id="${esc(x.id)}">${esc(followEpisode(x))}</span><br><span data-follow-status="${esc(x.id)}">${esc(followStatus(x))}</span>`))),x.enabled?(x.policy.window?'按时间窗口':'自动追新'):'仅手动检查',`<span data-follow-id="${esc(x.id)}">${esc(followEpisode(x))}</span>`,
    esc((x.policy.execution_mode?'':'沿用全局 · ')+(x.effective_execution_mode==='manual'?'找到后待确认':'自动下载'))+'<br><small>'+esc(x.policy.mode?storageModes[x.policy.mode]:'沿用全局 · '+storageLabel(storage))+'</small>',
    `<span data-follow-status="${esc(x.id)}">${esc(followStatus(x))}</span>`,
    archivedList?btn('恢复','restore-subscription',x.id):btn('立即追新','check-subscription',x.id)+btn('编辑','subscription',x.id)+more(btn('详情','subscription-detail',x.id)+btn(x.enabled?'关闭定时检查':'开启定时检查','toggle-subscription',x.id)+btn('归档','archive-subscription',x.id))
  ]),{compact:true,mobileHidden:[2,3,4,5]})+listPaging.html,(archivedList?'':btn('新建追新','subscription')+btn('默认下载方式','subscription-rules'))+btn(archivedList?'返回追新':'查看归档','toggle-archive-list'),'fill-panel');
}
else if(view==='shares'){items=(await read('feeds?kind=share')).items;html=card('分享即时入库',table(['名称','状态','错误'],items.map(x=>[esc(x.name),x.enabled?'持续检查':'仅本次',esc(x.last_error)])),btn('粘贴分享','share'))}
else if(view==='feeds'){items=(await read('feeds?kind=rss')).items;html=card('RSS 白名单追新',table(['订阅','状态','上次成功','操作'],items.map(x=>[esc(x.name),x.enabled?'启用':'停用',date(x.last_success),btn('编辑','feed',x.id)+btn('立即检查','check-feed',x.id)])),btn('添加 RSS','feed'))}
else if(view==='resources'){
  const scope=$('#state').value||'all',query=$('#query').value.slice(0,200);
  const [d,iso]=await Promise.all([read(payload('resources')),read('resources/iso-policy')]);
  const discLabels={process:'尝试识别正片',keep:'保留原盘 · 跳过入库',delete:'自动删除网盘 ISO'};
  const discSummary=`<p class="muted">${esc(discLabels[iso.mode])} · 网盘索引 ${iso.indexed.total} 项 · ${bytes(Number(iso.indexed.bytes))}${iso.mode==='delete'?` · 已完成 ${iso.queue.completed||0} · 排队 ${iso.queue.pending||0} · 待核对 ${iso.queue.failed||0}`:''}</p>`;
  const selectable=!['missing','damaged'].includes(scope);
  const hints={
    unmatched:'尚未确认作品。可自动识别，或在「更多」里指定资料。',
    pending:'已确认作品，还没有 Emby 映射。入库时沿用已确认的资料。',
    missing:'文件已移动时，可在「更多」里修复网盘路径。',
    damaged:'取流长度不符或源文件无法解码。请检查网盘原件，恢复后在任务页点立即处理。'
  };
  const controls=(hints[scope]?'<p class="muted">'+mappingStates[scope]+'共 '+Number(d.total)+' 项。'+hints[scope]+'</p>':'')+
    (selectable?'<div data-resource-scope="'+scope+'" data-resource-query="'+esc(query)+'">'+selectionBar('resource-batch','批量处理')+'</div>':'');
  items=d.items;listPaging=paging(d);html=panel('scan')+card('资源与映射',controls+table([...(selectable?['选择']:[]),'名称 / 路径','大小','映射状态','操作'],items.map(x=>{
    const pathHold=x.missing_since||x.labels?.mapping_quarantine||x.labels?.primary_deleted;
    const disc=x.labels?.disc_image||x.cloud_iso,discHold=x.cloud_iso&&iso.mode!=='process',recognized=x.labels?.recognition?.state;
    const canMatch=x.available&&!pathHold&&!discHold&&!x.expired&&!x.emby_item_id;
    const canImport=x.available&&!pathHold&&!discHold&&!x.expired&&!x.damaged&&(x.imported||x.queue_status);
    const state=x.source_missing?mappingStates.missing:x.damaged?mappingStates.damaged:pathHold?'源文件待核对':x.expired?'副本已过期':discHold?(iso.mode==='delete'?'等待 ISO 删除':'保留 ISO · 跳过入库'):x.imported?(disc?'原盘正片已入库':mappingStates.imported):!x.available?'待修复':mappingStates[x.queue_status]||'待核验';
    const subtitle=subtitleSummary(x);
    const detail=pathHold?pathCheckStatus(x):x.labels?.stream_mismatch?'网盘取流大小与原件不符，已保留映射':x.damaged?'无法解码，请核对源文件后重新扫描':recognized==='manual'&&x.queue_status?x.labels.recognition.reason:subtitle;
    const pathActions=x.connector_id&&!x.labels?.primary_deleted?((x.available&&!pathHold?btn('移动源文件','resource-move',x.id):'')+btn('修复网盘路径','relocate',x.id)):'';
    return [...(selectable?[canImport?rowChoice(x.id,x.path.split('/').pop()):'']:[]),mediaCell(x.identity,resourceTitle(x.path)),bytes(x.size),state+(detail?'<br><small>'+esc(detail)+'</small>':''),
      btn('位置与详情','resource-detail',x.id)+(canImport?btn(x.imported?'重刮资料':x.queue_status==='pending'?'提交入库':'识别入库',x.imported?'rescrape':'organize',x.id):'')+
      more((canMatch?btn('指定资料','resource-match',x.id):'')+pathActions+btn('删除','resource-delete',x.id))];
  }))+listPaging.html,btn('本地导入','import-local')+btn('ISO 原盘处理','resource-iso-policy'))+
    card('ISO 原盘处理',discSummary)+
    panel('batches')+panel('deletions');

}
else if(view==='libraries'){
  const [d,r]=await Promise.all([read('libraries'),read('libraries/folder-routes')]);
  items=d.items;
  const tracking=d.tracking||{},libs=new Map(d.emby.map(x=>[x.id,x])),drives=new Map(r.accounts.map(x=>[x.id,x]));
  html=card('Emby 原生库',table(['名称','类型','Emby 目录','封面状态','操作'],d.emby.map(x=>[
    esc(x.name)+(x.dedicated?'<br><small>专属库</small>':'')+(x.paused?'<br><small>已暂停入库</small>':''),
    esc(libraryTypes[x.type]||x.type),x.paths.map(esc).join('<br>')+(x.owned.length===1?'':'<br><small>请核对独占目录</small>'),
    x.cover?.done?(x.cover.variant==='curated'?'见微精选 · 已验证':'分类图 · 已验证'):x.cover?.error?esc(x.cover.error):x.cover?'等待生成':'未安排',
    btn('观看权限','library-viewers',x.id)+btn('绑定目录','folder-routes',x.id)+
    more(btn(x.paused?'恢复入库':'暂停入库','library-pause',x.id)+(!x.owned.length?btn('添加 SSD 目录','library-ssd',x.id):'')+
      (x.custom?btn('移除空库','library-remove',x.id):''))])),
    btn('新建媒体库','library-new')+btn('新建专属库','library-private')+btn('创建媒体库组','provision')+btn('补齐封面','library-covers')+btn('同步 Emby 排序','library-order')+
    (d.complete_catalog&&d.emby.some(x=>x.paths.some(p=>/^\/media\/jianwei\/basic\/(movies|tv|animation)$/.test(p)))?btn('收起重复空库','library-retire'):''))+
    card('专属目录规则','<p class="muted">同盘优先匹配最深的目录。暂停规则后，目录内的新文件会等待，不会回退到公共分类。</p>'+
      table(['网盘','网盘目录','目标媒体库','状态','操作'],r.items.map(x=>{
        const lib=libs.get(x.library_id),drive=drives.get(x.account_id);
        const state=!drive?'网盘已移除':!lib?'库已移除':!drive.enabled?'网盘已停用':lib.paused?'库已暂停':!x.enabled?'规则已暂停':lib.owned.length!==1?'待核对目录':'已启用';
        return [esc(drive?.name||x.account_id),esc(x.path),esc(lib?.name||x.library_id),state,
          btn('编辑','folder-edit',x.id)+btn(x.enabled?'暂停':'启用','folder-switch',x.id)+more(btn('解除绑定','folder-remove',x.id))];
      })),btn('绑定网盘目录','folder-routes'))+
    card('分类入库目标',table(['分类','目标 SSD 目录','Emby 媒体库','操作'],items.map(x=>[
      esc(x.name),x.compatible?esc(x.emby_path):'—',x.compatible?esc(x.library_name)+(libs.get(x.library_id)?.paused?' · 已暂停':x.explicit_library_id?' · 手动':' · 自动'):'待核对绑定',
      btn('分类绑定','bindings',x.key)])))+
    card('网盘分类目录','<p class="muted">'+esc(tracking.message||'可写网盘接入后会逐步建立公共分类目录。专属库仅使用已绑定的目录。')+'</p>'+
      ((tracking.errors||[]).length?table(['待处理的目录'],tracking.errors.map(x=>[esc(x)])):''),btn('同步分类目录','library-sync'));
}
else if(view==='storage'){
  const [d,s,c]=await Promise.all([read('settings'),read('storage/status'),read('connectors')]);
  const names=new Map(c.items.map(x=>[x.id,x.name])), p=d.policy;
  html=card('存储与空间',list([['可用于新任务',bytes(s.usable)],['磁盘保底',bytes(s.reserve)],['入库方式',storageModes[p.mode]],['主盘',names.get(p.primary_account||p.account_ids?.[0])||'未指定'],['副盘',p.secondary_accounts?.map(x=>(names.get(x.account_id)||'已移除')+' · '+(x.retention_days?x.retention_days+' 天':'永久')).join('、')||'未设置'],['本地单文件上限',p.local_max_file_gb+' GiB'],['继续保种',toggleLabel(p.seed_enabled)],['保留下载源',toggleLabel(p.retain_seeding)]]),btn('修改存储策略','storage')+btn('海报与缓存预算','storage-budget')+btn('图片档次','artwork-profile'))+
    panel('inventory')+
    card('文件保存位置',list([['索引、STRM、NFO 与封面','本机持久存储'],['新视频原文件',p.mode==='local'?'本机保留':p.mode==='upload_then_delete'?'先下载，再写入主盘并按保留源规则处理本机文件':'通过已授权的云端转存接口保存到主盘']]));
}
else if(view==='automation'){
  const d=await read('automation?summary=true'), a=d.settings;
  const hour=n=>String(n).padStart(2,'0')+':00';
  html=card('实时执行','<div id="queue-live" role="status">正在读取执行数…</div>',btn('并发设置','automation'))+
    card('自动任务',list([['全局调度',d.paused?'已暂停':'运行中'],['网盘增量扫描',toggleLabel(a.scan_enabled)],
    ['确认身份后自动入库',toggleLabel(a.auto_import)],['每日允许时段',a.window_enabled?hour(a.scan_window_start)+'–'+hour(a.scan_window_end):'全天'],
    ['目录重访',a.scan_seconds/3600+' 小时'],['任务自动复查',a.task_retry_minutes+' 分钟'],['每日预算不足','连续 3 次后北京时间次日复查'],['RSS',a.rss_seconds+' 秒'],['资料检查',a.api_seconds/3600+' 小时'],['演员资料与头像',toggleLabel(a.people_images)],['片库封面与剧照',toggleLabel(a.media_artwork)]]),
    btn('编辑自动化','automation')+btn(d.paused?'恢复自动任务':'暂停自动任务','pause'))+
    card('目录检查',table(['网盘','已索引目录','最近成功','异常目录'],d.accounts.map(x=>{
      const limit=x.directory_limit??d.settings.index_max_dirs;
      return [esc(x.name),esc(x.directories)+' / '+esc(limit||'不限')+(limit&&x.directories>=limit?'（已达上限）':''),date(x.last_success),esc(x.failed)];
    })),btn('增量扫描','resource-scan'))+
    card('待处理事项',panel('alerts'),`<a href="#resources">资源识别批次</a> <a href="#jobs">任务记录</a>`);
}
else if(view==='gateway'&&me.role!=='admin'){
  const available=await read('lite/playback-entrances');
  const groups=new Map();
  for(const entry of available.items){
    const group=entry.kind==='line'?entry.id.split(':').at(-1):entry.id;
    if(!groups.has(group))groups.set(group,[]);
    groups.get(group).push(entry);
  }
  html=card('可用播放地址',groups.size?`<div class="playback-entry-list household-playback">${[...groups.values()].map(items=>{
    const first=items[0];
    return playbackGroup(first.name,first.kind==='external'?'外部反代':'',items.map(entry=>playbackAddress(entry)).join(''));
  }).join('')}</div>`:'<div class="empty">管理员尚未向此账号开放播放地址。</div>');
}
else if(view==='gateway'){
  const [r,h,connections,lines,region,startup,replicas,entries]=await Promise.all([read('playback/relay'),hostStatus(read),read('connectors'),read('playback/lines'),read('playback/regions'),read('playback/startup'),read('replicas'),read('lite/playback-entrances')]);
  partial=Boolean(h.hostError);
  const names=new Map(connections.items.map(x=>[x.id,x.name]));
  const address=new Map(entries.items.map(x=>[x.id,x]));
  const host=h.domain?.enabled&&validHost(h.domain?.playback)?h.domain.playback:'';
  const aliases=h.domain?.enabled?h.domain.playback_aliases||[]:[];
  const inheritedLine=lines.items.find(x=>x.key===startup.default_line);
  const mainLine=lines.primary||inheritedLine;
  const lineRule=x=>x?.regional?((Array.isArray(x.provinces)?x.provinces.join('、')||'全部地区代理':'继承全局省份')+(x.regional_direct_only&&x.provinces?.length!==0?' · 选中省份仅 302':'')):lineModes[x?.mode]||
    (region.settings.enabled&&region.settings.apply_to_default?'依全局地区规则':'自动选择 · 302 优先');
  const audienceButton=entry=>entry?.id?btn('家庭可见','playback-visibility',entry.id):'';
  const domainEntries=[...(host?[{host,label:'主播放域名',editor:'@main',rule:mainLine,override:lines.primary}]:[]),
    ...aliases.filter(x=>validHost(x.host)).map(alias=>({host:alias.host,label:'独立播放域名',editor:'@'+alias.host,
      rule:lines.domain_defaults?.[alias.host]||lines.items.find(line=>line.key===alias.line),override:lines.domain_defaults?.[alias.host]}))];
  const domainCards=domainEntries.map(domain=>{
    const entry=address.get('host:'+domain.host)||{url:'https://'+domain.host};
    return playbackGroup(domain.label,[domain.override?'独立规则':'继承规则',lineRule(domain.rule),driveNames(domain.rule,names)].join(' · '),
      playbackAddress({...entry,address_policy:lines.address_policies?.[domain.host]||entry.address_policy},{admin:true,manage:audienceButton(entry)}),
      btn('IP 连接','address-policy',domain.host)+btn('编辑规则','playback-line',domain.editor));
  });
  // The playback API can still list saved addresses when the host service is down.
  if(partial)for(const entry of entries.items.filter(x=>x.kind==='domain')){
    domainCards.push(playbackGroup(entry.name,'已保存的域名，暂未核对主机配置',playbackAddress(entry,{admin:true,manage:audienceButton(entry)})));
  }
  const ruleCards=lines.items.map(line=>{
    const path='/emby/line/'+line.key;
    const hosts=[...(host?[host]:[]),...aliases.filter(a=>validHost(a.host)&&(!a.line||a.line===line.key)).map(a=>a.host)];
    const addresses=partial?entries.items.filter(x=>x.kind==='line'&&x.id.endsWith(':'+line.key)):
      hosts.map(entryHost=>address.get(`line:${entryHost}:${line.key}`)||{url:'https://'+entryHost+path});
    const paths=addresses.map(entry=>playbackAddress(entry,{admin:true,manage:audienceButton(entry)})).join('')||
      playbackAddress({url:path},{relative:true});
    return playbackGroup(line.name,[...(!line.enabled?['已停用']:[]),lineRule(line),driveNames(line,names)].join(' · '),paths,
      btn('编辑规则','playback-line',line.key)+btn('移除','remove-line',line.key));
  });
  const externalCards=entries.items.filter(entry=>entry.kind==='external').map(entry=>playbackGroup(entry.name,'',
    playbackAddress(entry,{admin:true,manage:audienceButton(entry)}),btn('编辑线路','playback-external',entry.id)+btn('移除','playback-external-remove',entry.id)));
  const domainInfo=partial?'<p class="notice" role="alert">暂时无法核对播放域名。'+esc(h.hostError)+'</p>':domainLinks(h);
  const domainActions=partial?btn('重试','retry-page'):btn('配置播放域名','domain')+btn('验证 HTTPS','domain-test')+routeCheck(address.get('host:'+host));
  html=playbackCapacityCard()+card('播放入口',domainInfo+list([['只填主播放域名',lineRule(mainLine)],['详情页类似作品',toggleLabel(startup.similar_items_enabled)]]),
    domainActions+btn('设置类似作品','playback-similar-items'))+
    card('起播与缓存',list([['播放链接预热',startup.warm_links?'开启 · 最长 '+startup.warm_seconds+' 秒':'已关闭'],
      ['四川本地取链',!startup.sichuan_signing?'已关闭':({ready:'已开启 · 最近由四川取链',fallback:'已开启 · 最近回到 RN 取链'}[startup.sichuan_signing_status?.outcome]||'已开启 · 等待首次播放')],
      ['Cloudflare CDN','播放接口、鉴权和视频请求绕过边缘缓存'],['网盘链接缓存','已验证的取源引用在 Lite 内复用'],['代理起播和拖动片段缓存',r.range_cache_mib?r.range_cache_mib+' MiB / '+r.range_cache_seconds+' 秒':'已关闭']]),
      btn('起播与默认线路','playback-startup')+btn('Cloudflare 播放缓存','playback-cloudflare'))+
    card('独立播放线路',`<div class="playback-entry-list">${[...domainCards,...ruleCards].join('')||'<div class="empty">还没有配置播放线路。</div>'}</div>`,btn('新建线路','playback-line'))+
    card('外部反代线路',`<div class="playback-entry-list">${externalCards.join('')||'<div class="empty">还没有登记外部反代地址。</div>'}</div>`,btn('添加外部反代','playback-external'))+
    card('地区分流',list([['状态',toggleLabel(region.settings.enabled)],['允许直链的省份',region.settings.provinces.join('、')||'尚未选择'],['未选省份、境外或未知地区','仅服务器代理'],['适用入口',region.settings.apply_to_default?'默认播放入口与地区线路':'使用地区规则的独立线路'],['离线 IP 数据',region.ipv4&&region.ipv6?'IPv4 与 IPv6 就绪':'待导入'],['IPv4 / IPv6 数据日期',Object.values(region.dataset?.source_dates||{}).map(x=>date(x)).join(' / ')||'安装包内置快照'],['更新状态',region.requested_at>(region.update?.checked_at||0)?'已排队':({current:'已确认最新',failed:'上次检查失败，继续使用当前数据'}[region.update?.status]||'待检查')],['自动更新',region.settings.auto_update?'每 30 天检查':'已关闭']]),btn('编辑地区规则','playback-regions')+btn('检查数据更新','playback-region-update'))+
    card('传输方式',list([['网盘代理流量','视频原文件经过服务器'],['本地文件传输',toggleLabel(r.local_enabled)],['每路传输限速',rateMbps(r.limit_kib)+' Mbps'],['同设备拖动等待',r.seek_wait_seconds+' 秒']]),btn('代理与本地传输','relay-settings'))+
    card('115 CDN 择优',list([['服务器侧自动择优',toggleLabel(r.native_cdn_auto)],['302 播放器直连','客户端 DNS 选择 115 公布的节点'],['样本来源','RN 实际签发校验与代理读取，保留近期 5 分钟']])+
      ((r.native_cdn_peers||[]).length?table(['115 节点','服务端响应','RN 上游读取','状态'],r.native_cdn_peers.slice(0,12).map(x=>[
        esc(x.host)+'<br><small>'+esc(x.address)+'</small>',x.header_ms==null?'—':esc(x.header_ms+' ms'),
        x.upstream_MB_s==null?'—':esc(x.upstream_MB_s+' MB/s'),x.retry_in?'短暂退避 '+esc(x.retry_in)+' 秒':'可用'])):
        '<p class="muted">等待下一次真实播放，不额外请求网盘。</p>'),btn('配置择优','relay-settings'))+
    card('播放副本',list([['播放压力分流',toggleLabel(replicas.policy.dynamic_enabled)],['热播副本池',toggleLabel(replicas.policy.hot_pool_enabled)],
      ['每个版本最多盘数',replicas.policy.max_replicas],['副本上限',replicas.policy.mirror_budget_gb+' GiB / 目标盘']])+
      table(['目标网盘','状态','更新时间'],replicas.items.slice(0,8).map(x=>[esc(x.target),esc(processStates[x.state]||x.state),date(x.updated_at)])),btn('编辑副本策略','replica-policy'));
}
else if(view==='users'){
  const [household,emby]=await Promise.all([read('lite/users'),read('lite/emby/users').catch(error=>({items:[],error:error.message}))]);
  items=household.items;
  partial=Boolean(emby.error);
  html=card('共享家庭账号',emby.error?'<p class="notice" role="alert">'+esc(emby.error)+'</p>':embyUsers(emby.items),emby.error?btn('重试','retry-page'):btn('创建家庭账号','emby-user','new'),'fill-panel account-panel')+
    (items.length?card('原有 Lite 账号',table(['账号','状态','密码','操作'],items.map(x=>[esc(x.username),toggleLabel(x.enabled),'已设置',btn('编辑账号','user',x.username)])),'','account-panel'):'');
}
else if(view==='security'){
  const [r,d]=await Promise.all([read('lite/account-recovery'),read(me.role==='admin'?'security':'lite/member-password')]);
  html=card('恢复码',list([['当前账号',r.username],['状态',r.configured?'已设置':'尚未生成'],['更新时间',r.configured?date(r.updated_at):'—']])+'<p class="muted">可自行设定恢复码或由系统随机生成。查看或更新时需验证密码，使用后自动轮换。</p>',(r.configured?btn('查看恢复码','recovery-view'):'')+btn(r.configured?'重新生成':'生成恢复码','recovery-rotate')+btn('自设恢复码','recovery-custom'));
  if(me.role==='admin'){
    const sync=d.emby_password_sync;
    const state=sync?(sync.pending?'待确认，请用相同的新密码重试':sync.enabled?'已开启':'已关闭'):'';
    html+=card('独立管理员',list([['当前账号',d.username],['动态验证码',d.totp_enabled?'已启用':'未启用'],
      ...(sync?[['Emby 管理员密码同步',state]]:[])]),btn('修改密码','password')+btn('设置动态验证码','totp')+
      (sync?btn('Emby 密码同步','emby-admin-sync'):''));
  }
  else{html=card('登录密码',list([['加密保存',d.saved?'已开启':'未开启']])+`<p class="muted">${d.shared?'Lite 与 Emby 共用此密码。':'此账号使用 Lite 独立密码。'}${d.saved?'本人验证当前密码后可查看。':'可选择加密保存，之后可在这里查看。'}</p>`,(d.saved?btn('查看密码','member-password-view'):'')+btn('修改密码','member-password-change',d.saved?'saved':'')+btn(d.saved?'停止保存':'保存当前密码','member-password-storage',d.saved?'remove':'keep'))+html;}
}
else if(view==='system'){
  const [d,identity]=await Promise.all([hostStatus(read),read('lite/branding')]);
  partial=Boolean(d.hostError);
  if(n===loading)applyBranding(identity);
  const certs=certRows(d);
  const certificates=certs.length?table(['域名','源站证书到期时间'],certs.map(x=>[esc(x.domain),esc(expiry(x))])):'<p class="muted">本机未发现可读的源站证书，可执行公网 HTTPS 检查。</p>';
  const domain=domainLinks(d)+list([['证书方式',d.domain?.mode==='external'?'现有反向代理 / Certbot':'Lite 托管 / Caddy'],
    ['Cloudflare DNS 验证',d.dns_certificate?.configured?'已配置':d.dns_certificate?.available?'可配置':'需安装主机 Certbot DNS 插件']]);
  html=card('后台名称与图标','<div class="brand-preview"><img src="'+esc(branding.icon_url)+'" alt=""><div><strong>'+esc(branding.name)+'</strong><p class="muted">登录页、管理员和家庭账号共用。名称与图标在登录前可见。</p></div></div>',
    btn('修改后台名称','brand-name','lite')+btn('更换后台图标','brand-icon','lite'));
  if(d.hostError)html+=card('主机管理暂不可用','<p role="alert">'+esc(d.hostError)+'</p>',btn('重试','retry-page'));
  else html+=browserCard(d.browser||{})+card('域名与证书',domain+certificates,
    btn('配置域名 / TLS','domain')+(d.domain?.enabled?btn('验证 HTTPS','domain-test'):'')+(d.domain?.enabled&&d.domain.mode!=='external' ? btn('刷新续期检查','certificate-renew')+btn('关闭公网入口','domain-disable') : '')+
    (certs.length&&d.domain?.mode!=='external' ? btn('删除证书','certificate-delete') : '')+(d.dns_certificate?.available?btn('Cloudflare DNS 验证','cloudflare-certificate'):''))+
    card('版本与数据','<dl class="settings-list"><dt>已安装版本</dt><dd>'+esc(d.version?.version)+'</dd><dt>加密备份</dt><dd>'+
      (d.backup_exists?'已有可用记录'+(d.backup_last?.bytes?' · '+bytes(d.backup_last.bytes):''):'尚未创建')+'</dd><dt>下次备份范围</dt><dd>'+backupMode(d.backup_policy)+'</dd></dl><p class="muted">升级使用同版本校验清单与离线安装包。只保留一份加密备份。</p>',btn('检查新版本','check-update')+btn('备份设置','backup-policy')+btn('备份','backup'))
}
else if(view==='audit'){const d=await read(payload('audit'));items=d.items;listPaging=paging(d);html=card('错误与审计',table(['时间','类别','信息'],items.map(x=>[date(x.created_at),esc(x.category),esc(x.message)]))+listPaging.html)}
if(n===loading){
  if(listPaging&&pageNo>listPaging.max){pageNo=listPaging.max;return load({manual});}
  return await rememberPage(key,{html,items,connectors,listPaging,downloads,partial},view,passive&&previous?.html===html,manual);
}
}catch(err){
  if(n===loading&&err.name!=='AbortError'){
    if(previous&&content.dataset.view===view&&!content.querySelector('.page-loading')){toast('刷新失败，保留上次结果。'+err.message);}
    else{clearOverview();content.innerHTML=card('暂未完成',`<p role="alert">${esc(err.message)}</p>`,btn('重试','retry-page'));}
  }
}finally{
  if(n===loading){content.removeAttribute('aria-busy');delete content.dataset.refreshing;}
}}
function clearOverview(){
  if($('#content').hasAttribute('data-react-overview')){window.JianweiUI.clearOverview();$('#content').removeAttribute('data-react-overview');}
}
function embyUsers(rows){return table(['账号','状态','密码','同播上限','当前设备','操作'],rows.map(x=>[
  `<strong>${esc(x.name)}</strong>${x.administrator?'<small class="account-role">Emby 管理员</small>':''}`,toggleLabel(x.enabled),x.password_saved?'已加密保存':x.has_password?'已设置':'未设置',x.device_limit?esc(x.device_limit)+' 台':'不限',
  x.active_devices?.length?x.active_devices.map(d=>esc(d.name)).join('、'):'无活跃设备',x.administrator?btn('原生管理说明','emby-native-admin'):btn('编辑账号','emby-user',x.id)+(x.password_saved?btn('查看密码','emby-user-password',x.id):'')+btn('删除','emby-user-delete',x.id),
]));}

const driverLabels={cookie:'登录 Cookie',root_folder_id:'根文件夹 ID',refresh_token:'刷新令牌',access_token:'访问令牌',client_id:'应用 Client ID',client_secret:'应用 Client Secret',link_method:'取源方式'};
function renderConnectorCredentials(){
  const form=$('#editor'), kind=form.elements.kind.value, x=connectorDraft||{config:{}};
  const region=form.querySelector('[data-connector-credentials]');
  form.elements.url.closest('label').hidden=kind==='dianying';
  form.elements.allow_private.closest('label').hidden=kind==='dianying';
  if(kind==='qbittorrent')region.innerHTML=pair(field('username','下载器账号'),field('password','下载器密码','','password'));
  else if(kind==='emby')region.innerHTML=field('token','访问令牌 / API Key','','password','留空保留此前凭据')+
    select('concurrency','Emby 请求并发',Array.from({length:8},(_,i)=>[i+1,String(i+1)]),x.config.concurrency??1)+
    '<small class="field-help">编码核验和资料同步共用连接。此处只控制 Lite 请求 Emby 的并发，不会提高网盘请求频率。</small>';
  else if(kind==='dianying')region.innerHTML=field('cookie','癫影登录 Cookie','','password','使用 name=value; name=value 格式。留空保留此前凭据。');
  else if(kind==='mteam')region.innerHTML=field('token','访问令牌 / API Key','','password','留空保留此前凭据')+field('search_only','仅检索，禁止下载',x.config.search_only??true,'checkbox')+
    select('torrent_storage_fallback','沿用云端直存时，馒头种子怎么处理',[['','等待选用其他存储方式'],['upload_then_delete','先下后传'],['local','本地保留']],x.config.torrent_storage_fallback||'');
  else if(kind==='openlist')region.innerHTML=field('root','挂载目录',x.config.root||'/')+field('token','OpenList 令牌','','password');
  else if(kind==='tvdb')region.innerHTML=field('token','TheTVDB 项目 API Key','','password','留空保留此前凭据')+field('pin','订阅 PIN（项目密钥一般留空）','','password');
  else if(['bangumi','musicbrainz','tvmaze','openlibrary','rss'].includes(kind))region.innerHTML='';
  else region.innerHTML=field('token','访问令牌 / API Key','','password','留空保留此前凭据');
}
function driverFields(driver){return (driveSchemas[driver]?.additional||[]).filter(x=>/^[A-Za-z0-9_]{1,80}$/.test(x.name)).map(x=>{const value=x.default??'',label=driverLabels[x.name]||x.name;let type=/cookie|token|password|secret|key|bduss|stoken/i.test(x.name)?'password':x.type==='bool'?'checkbox':x.type==='number'?'number':'text';if(x.options){const values=(Array.isArray(x.options)?x.options:String(x.options).split(',')).map(v=>[typeof v==='object'?v.value:v,typeof v==='object'?v.label||v.value:v]);return select('drive_'+x.name,label,values,value)}return field('drive_'+x.name,label,type==='password'?'':value,type,x.help||'')}).join('')}
function authFields(method){const selected=authSchema.methods.find(m=>m.id===method);return `<p class="muted">${esc(selected?.note||'')}</p>`+authSchema.fields.filter(x=>selected?.fields.includes(x.name)).map(x=>field('auth_'+x.name,x.label,'','password',x.configured?'已保存；留空保留原值':'')).join('')}

function showSearchResults(d){
  searchItems=d.items;
  const note=d.message||(d.inventory?`现库已覆盖 ${d.inventory.covered}/${d.inventory.expected} 个文件。`:'');
  const p=d.season_page;
  const pages=p?'<div class="selection-bar"><span>'+esc('第 '+p.seasons.join('、')+' 季 · '+p.number+' / '+p.count+' 页')+'</span><div class="actions">'+
    (p.number>1?btn('上一组季','search-season-page',p.number-1):'')+(p.number<p.count?btn('检索下一组季','search-season-page',p.number+1):'')+'</div></div>':'';
  return modal('检索结果',(note?`<p class="notice">${esc(note)}</p>`:'')+pages+
    table(['内容','来源','大小 / 做种','操作'],d.items.map(x=>[
      esc(x.title)+(x.season||x.collection?'<br><small>'+esc([x.season?'第 '+x.season+' 季':'',x.collection?'合集':''].filter(Boolean).join(' · '))+'</small>':''),
      esc(x.site),esc(bytes(x.size)+' · '+(x.seeders||0)+' 做种'),x.download_blocked?esc(x.download_blocked):btn('确认获取','search-execute',x.id)
    ])));
}
async function action(a,id,button){
  if(a==='brand-name'||a==='brand-icon'){
    const emby=id==='emby',target=a==='brand-name'?'name':'icon';
    const value=await api('lite/branding'+(emby?'/emby?target='+target:''));
    if(me?.role!=='admin'||page!==(emby?'emby':'system'))return;
    return target==='name'?editBrandName(value,emby):editBrandIcon(value,emby);
  }
  if(a==='retry-page'){await load();return;}
  if(a==='retry-panel'&&Object.hasOwn(panels,id)){
    const item=document.querySelector('[data-panel="'+id+'"]');
    if(item)await fillPanel(item,id==='estimate'?undefined:loadController.signal);
    return;
  }
if(a==='detail'){
  const x=windowItems.find(x=>x.require_key===id);
  if(!x)throw Error('这条求片记录已变化，请刷新列表');
  return modal('求片详情',`<h3 class="record-title">${esc(x.payload.title)}</h3>`+
    list([['提交者',x.requester],['范围',mediaScope(x.payload.identity)],...(me.role==='admin'?[['存储方式',storageModes[x.storage_mode]]]:[]),['状态',requestStatus(x)],
      ...(x.next_review_at?[['预计复查（北京时间）',date(x.next_review_at)]]:[]),...(x.completed_at?[['完成时间（北京时间）',date(x.completed_at)]]:[]),['最后更新',date(x.updated_at)],
      ...(x.episodes||[]).map(ep=>['第 '+ep.season+' 季 · 第 '+ep.episode+' 集',episodeStages[ep.stage]||'等待核实'])])+
    `<div class="job-progress">${progress(x.progress)}</div>`+(x.last_error?`<p class="notice job-error">${esc(x.last_error)}</p>`:''),
    x.can_retry?()=>api('jobs/'+x.job_id+'/retry','POST',{}):undefined,{label:x.state==='failed'?'立即重试':'立即复查',pending:'正在提交原任务…'});
}
if(a==='subscription-detail'){
  const x=windowItems.find(row=>row.id===id);
  if(!x)throw Error('这条追新已变化，请刷新列表');
  return modal('追新详情',`<h3 class="record-title">${esc(x.title)}</h3>`+list([['追新集',followEpisode(x)],['状态',followStatus(x)],
    ['检查方式',x.enabled?(x.policy.window?'按时间窗口':'自动追新'):'仅手动检查'],['执行方式',(x.policy.execution_mode?'':'沿用全局 · ')+(x.effective_execution_mode==='manual'?'找到后待确认':'自动下载')],['存储方式',x.policy.mode?storageModes[x.policy.mode]:'沿用全局'],['上次检查',date(x.last_checked)]]));
}
if(a==='title-result-detail'){
  const x=titleResults[Number(id)];if(!x)throw Error('检索结果已更新，请重新选择');
  return modal('作品资料',`<h3 class="record-title">${esc(x.title)}</h3>`+list([['原名',x.original||'—'],['年份',x.year||'—'],['类型',x.media_type==='tv'?'剧集':'电影'],['馆藏',discoveryAvailability(x)]]));
}
if(a==='request'||a==='title-request'){
  lookupTarget='request';
  const fromDiscovery=a==='title-request';
  const key=uuid(),x=fromDiscovery?titleResults[Number(id)]:id?metadataItems[Number(id)]:{};
  lookupQuery=x?.title||'';
  const canChoose=me.role==='admin';
  const [rows,rule]=await Promise.all([canChoose?downloadSources():[],canChoose?api('tracking/dispatch'):{},readLookupSources()]);
  return modal(canChoose&&fromDiscovery?'确认获取作品':'提交求片',identityFields(x,true)+
    (canChoose?box('下载来源',sourceSelection(rule,rows)):'<p class="muted">'+(fromDiscovery?'提交后等待管理员确认。':'提交后按管理员设定的求片规则处理。')+'可在「求片」查看进度。</p>')+
    '<p class="muted">相同作品和集数会合并处理。</p>',
    f=>api(fromDiscovery?'lite/discovery/request':'lite/requests','POST',{title:f.get('title'),...identity(f,true),idempotency_key:key,...(canChoose?readSources(f):{})}),
    {label:canChoose&&fromDiscovery?'提交入库任务':'提交求片',pending:'正在提交，可在求片列表查看进度。'});
}
if(a==='search-by-name'){lookupTarget='resource-search-picked';lookupQuery='';return action('metadata-lookup')}
if(a==='metadata-lookup'){
  const target=lookupTarget, tvOnly=target==='subscription-new'||target==='subscription-edit';
  const q=$('#editor [name=title]')?.value||lookupQuery;
  const kind=tvOnly?'tv':$('#editor [name=media_type]')?.value||'movie';
  const fixedType=tvOnly||target==='resource-rescrape';
  const chosen=$('#editor [name=preferred_lookup_source]')?.value||'auto';
  if($('#dialog').open&&$('#editor [name=media_id]'))lookupReturn={nodes:[...$('#fields').childNodes],title:$('#dialog-title').textContent,
    submit:callback,label:$('#save').textContent,pending:$('#save').dataset.pending};
  await readLookupSources();
  return modal('按作品名查找',field('q','作品名',q)+select('kind','类型',(fixedType?[[kind,kind==='tv'?'剧集':'电影']]:[['movie','电影'],['tv','剧集']]),kind)+
    select('lookup_source','查找资料源',metadataOptions(kind),chosen)+(lookupReturn?btn('返回编辑','metadata-return'):''),async f=>{
      const q=f.get('q').trim(),kind=f.get('kind'),source=f.get('lookup_source');
      const d=await api('lite/metadata-search?'+new URLSearchParams({q,kind,source}));
      lookupQuery=q;
      setTimeout(()=>showMetadataMatches(d,kind),0);
      return {silent:true};
    },{label:'查找作品',pending:'正在查询资料源，请稍候。'});
}
if(a==='metadata-resolve'||a==='title-metadata-resolve'){
  const x=(a==='title-metadata-resolve'?titleResults:metadataItems)[Number(id)];
  if(!x)throw Error('资料结果已更新，请重新查找');
  if(a==='title-metadata-resolve'){lookupReturn=null;lookupTarget='title-resolved-request';lookupQuery=x.title;}
  const canonical=lookupTarget==='resource-rescrape'?lookupReturn?.nodes.find(node=>node.classList?.contains('manual-identity'))?.querySelector('[name=source]')?.value:'';
  const d=await api('lite/metadata-resolve','POST',{source:x.source,kind:x.media_type,media_id:Number(x.media_id),...(canonical?{canonical_source:canonical}:{})});
  return showMetadataMatches(d,x.media_type);
}
if(a==='metadata-return'||a==='metadata-use'){
  const picked=a==='metadata-use'?metadataItems[Number(id)]:null;
  if(a==='metadata-use'&&!picked)throw Error('资料结果已更新，请重新查找');
  if(!lookupReturn){
    if(!picked)return;
    if(lookupTarget==='title-resolved-request'){titleResults.push(picked);return action('title-request',String(titleResults.length-1));}
    return action(lookupTarget,id);
  }
  const previous=lookupReturn;lookupReturn=null;
  modal(previous.title,'',previous.submit,previous);$('#fields').replaceChildren(...previous.nodes);
  if(picked){
    const f=$('#editor').elements;
    for(const k of ['title','source','media_id','media_type','year'])if(f[k]&&picked[k]!=null)f[k].value=picked[k];
    const links=picked.metadata_links||{};
    f.metadata_links.value=JSON.stringify(links);f.metadata_links.dataset.identity=`${picked.source}:${picked.media_id}:${picked.media_type}`;
    const note=$('#fields [data-metadata-links]');note.hidden=!Object.keys(links).length;note.textContent='已关联辅助资料 · '+linkedSources(links);
    $('#fields [data-selected-identity]').textContent=`· ${metadataNames[picked.source]||picked.source} ${picked.media_id}`;
  }
  refreshFields();return;
}

if(a==='archive-request')return api('lite/requests/'+id+'/archive','POST',{});
if(a==='cancel-request')return api('lite/requests/'+id+'/cancel','POST',{});
if(a==='request-rules'){
  const [policy,rows,connections]=await Promise.all([api('tracking/dispatch'),downloadSources(),api('connectors')]);
  const drives=connections.items.filter(x=>x.kind==='openlist'&&x.enabled&&!x.config.read_only&&!x.config.playback_helper_for&&!x.config.provider_capabilities?.no_upload);
  return modal('求片规则',select('mode','新求片如何处理',[['manual','先等管理员确认'],['auto','自动匹配并获取']],policy.mode)+
    select('quality','自动获取的首选画质',automaticQualityOptions,policy.quality==='any'?'highest':policy.quality||'highest')+automaticQualityHelp+
    box('存储方式',select('storage_mode','求片默认存储',[['','沿用全局存储策略'],...Object.entries(storageModes)],policy.storage_mode||'')+
      '<p class="muted">可选一个或多个网盘，多个按可用性与负载择优。留空沿用全局网盘；PT 种子优先先下后传。</p>'+
      choiceBoxes('storage_accounts',drives.map(x=>[x.id,x.name]),policy.storage_accounts||[]))+
    sourceSelection(policy,rows)+box('先查已入库资源',field('reconcile_enabled','匹配已入库的同版资源',policy.reconcile_enabled,'checkbox')+
    field('reconcile_seconds','现库检查间隔（秒）',policy.reconcile_seconds,'number'))+field('apply_unstarted','同时更新尚未选源且未下单的旧求片',false,'checkbox'),
    f=>api('tracking/dispatch','PUT',{...readSources(f),mode:f.get('mode'),reconcile_enabled:f.has('reconcile_enabled'),
      reconcile_seconds:Number(f.get('reconcile_seconds')),apply_unstarted:f.has('apply_unstarted'),storage_mode:f.get('storage_mode')||null,storage_accounts:f.getAll('storage_accounts'),quality:f.get('quality')}));
}
if(a==='request-execute'){
  const [policy,rows]=await Promise.all([api('tracking/dispatch'),downloadSources()]);
  return modal('确认求片与下载来源',sourceSelection(policy,rows),
    f=>api('requests/'+id+'/execute','POST',readSources(f)));
}
if(a==='execute')return api('jobs/'+id+'/execute','POST',{});
if(a==='pause'){const d=await api('settings');return api('settings','PUT',{system:{paused:!d.system.paused}})}
if(a==='search-season-page'&&resourceQuery){
  const d=await api('search/resources','POST',{...resourceQuery,season_page:Number(id)});
  return showSearchResults(d);
}
if(a==='resource-search'||a==='resource-search-picked'||a==='title-download-sources'){
  if(me.role!=='admin')return;
  const x=a==='resource-search-picked'?metadataItems[Number(id)]:a==='title-download-sources'?titleResults[Number(id)]:{};
  const [rows]=await Promise.all([downloadSources(),readLookupSources()]);
  lookupTarget='resource-search-picked';lookupQuery=x.title||'';
  return modal('检索资源',identityFields(x,true)+
    pair(select('quality','画质',qualityOptions.slice(1),'any'),select('scope','检索范围',[['any','合集与单集'],['collection','仅合集'],['episode','仅单集']],'any'))+
    sourceSelection({},rows)+field('upgrade','已有媒体时也检索替代版本',false,'checkbox'),async f=>{
      const quality=f.get('quality'),scope=f.get('scope'),policy={...readSources(f),upgrade:f.has('upgrade')};
      const query={title:f.get('title'),identity:identity(f,true),quality,scope,policy};
      const d=await api('search/resources','POST',query);
      resourceQuery=query;searchOptions=policy;
      setTimeout(()=>showSearchResults(d),0);
      return {silent:true};
    },{label:'开始检索',pending:'正在查询现库和所选来源。癫影网页检索可能需要几十秒。'});
}
if(a==='search-execute'){
  const x=searchItems.find(x=>x.id===id);
  if(!x)throw Error('该候选已变化，请重新检索');
  const storage=await api('lite/storage-policy');
  const share=x.delivery_kind==='cloud_share';
  const defaultStorage=!share&&storage.mode==='cloud_direct'&&x.storage_fallback?{...storage,mode:x.storage_fallback}:storage;
  return modal('确认获取资源',`<p>${esc(x.title)}</p>`+storageChoice(defaultStorage,'',share?'此网盘分享使用云端直存。':defaultStorage!==storage?
    '全局为云端直存。馒头种子使用本站设置的 '+storageModes[x.storage_fallback]+'。':'种子来源使用本地保留或先下后传。')+
    field('subscribe','同时开启追新（剧集需指定季）',false,'checkbox')+
    (x.collection?field('collection_only','只处理这一份合集范围',false,'checkbox'):''),
    f=>api('search/execute','POST',{result_id:id,upgrade:searchOptions.upgrade,subscribe:f.has('subscribe'),collection_only:f.has('collection_only'),policy:f.get('storage_mode')?{mode:f.get('storage_mode')}: {}}),
    {label:'确认并入队',pending:'正在提交。成功后可在任务列表查看进度。'});
}
if(a==='connector'||a==='metadata-connector'){
  const x=windowConnectors.find(x=>x.id===id)||{config:{},enabled:false};
  const options={sites:[['mteam','馒头'],['torznab','Torznab'],['dianying','癫影']],emby:[['emby','Emby']],drives:[['openlist','已有 OpenList 挂载']],downloaders:[['qbittorrent','qBittorrent']],metadata:[['tmdb','TMDB'],['tvdb','TVDB'],['musicbrainz','MusicBrainz'],['tvmaze','TVmaze'],['bangumi','Bangumi'],['openlibrary','OpenLibrary']]}[page];
  connectorDraft=x;
  const official={mteam:'https://api.m-team.cc',tmdb:'https://api.themoviedb.org',tvdb:'https://api4.thetvdb.com',bangumi:'https://api.bgm.tv',tvmaze:'https://api.tvmaze.com',openlibrary:'https://openlibrary.org',musicbrainz:'https://musicbrainz.org'};
  const requested=a==='metadata-connector'?id:'';
  return modal('配置连接',select('kind','类型',x.kind?[[x.kind,x.kind]]:options,x.kind||requested)+field('name','名称',x.name||options.find(([key])=>key===requested)?.[1]||'')+
    field('url','服务地址',x.config.url||'','url')+'<div data-connector-credentials></div>'+
    pair(field('interval_seconds','请求间隔（秒）',x.config.interval_seconds||30,'number'),field('enabled','启用连接',x.enabled||!!requested,'checkbox'))+
    field('allow_private','允许连接可信内网服务',x.config.allow_private,'checkbox'),
    f=>{
      const kind=f.get('kind'), credentials={};
      for(const k of ['token','username','password','cookie','pin'])if(f.get(k))credentials[k]=f.get(k);
      const cfg={...connectionFields(kind,x.config),url:kind==='dianying'?'https://m.dian115.com':f.get('url')||official[kind]||'',interval_seconds:Number(f.get('interval_seconds')),allow_private:kind!=='dianying'&&f.has('allow_private')};
      if(kind==='mteam'){cfg.search_only=f.has('search_only');cfg.torrent_storage_fallback=f.get('torrent_storage_fallback')||'';}
      if(kind==='openlist'&&f.has('root'))cfg.root=f.get('root')||'/';
      if(kind==='emby'&&f.has('concurrency'))cfg.concurrency=Number(f.get('concurrency'));
      return api('connectors/'+(x.id||uuid()),'PUT',{kind,name:f.get('name'),enabled:f.has('enabled'),config:cfg,credentials:Object.keys(credentials).length?credentials:undefined});
    });
}
if(a==='test'){
  const d=await api('connectors/'+id+'/test','POST',{});
  const caps={search:'检索资源',torrent:'获取种子',instant_transfer:'云端转存',list:'浏览目录',upload:'上传文件',copy:'复制文件',download_link:'获取播放地址',index:'读取媒体库',targeted_refresh:'刷新指定项目'};
  const rows=[['连接状态',d.ok?'连接正常':'需检查']];
  if(d.entries!==undefined)rows.push(['检测到的条目',d.entries]);
  for(const [key,value] of Object.entries(d.capabilities||{}))if(caps[key])rows.push([caps[key],value?'支持':'未启用或不支持']);
  return modal('实时测试结果',list(rows)+(d.message?'<p class="muted">'+esc(d.message)+'</p>':''));
}
if(a==='toggle-connector'){const x=windowConnectors.find(x=>x.id===id);return api('connectors/'+id,'PUT',{kind:x.kind,name:x.name,enabled:!x.enabled,config:connectionFields(x.kind,x.config)})}
if(a==='metadata-public')return api('metadata/providers/enable-public','POST',{});
if(a==='metadata-order'){
  const d=await api('metadata/policy'), names=new Map(d.sources.map(x=>[x.id,x.name]));
  return modal('资料源匹配优先级',d.priority.map((key,i)=>field('order_'+key,names.get(key)||key,i+1,'number')).join('')+
    '<p>序号越小越先尝试。辅助资料必须核实影视身份，存在多部同名作品时进入人工确认。</p>',
    f=>api('metadata/policy','PUT',{priority:[...d.priority].sort((a,b)=>Number(f.get('order_'+a))-Number(f.get('order_'+b)))}));
}
if(a==='metadata-assets'){
  const d=(await api('automation/settings')).settings;
  return modal('封面与元数据',field('media_artwork','自动生成海报、背景和剧照',d.media_artwork,'checkbox')+
    field('people_images','启用演员资料和头像',d.people_images,'checkbox')+field('rich_metadata','写入简介、厂牌等扩展资料',d.rich_metadata,'checkbox')+
    field('people_budget_mib','演员头像预算（MiB）',d.people_budget_mib,'number')+
    '<p>关闭演员资料后，播放入口会立即隐藏演员，已入库条目会在后台逐步清理。重新开启后会逐步补齐演员资料和可用头像。</p>',
    f=>api('automation','PUT',{...d,media_artwork:f.has('media_artwork'),people_images:f.has('people_images'),rich_metadata:f.has('rich_metadata'),people_budget_mib:Number(f.get('people_budget_mib'))}));
}
if(a==='pt-settings')return modal('应用 PT 私有站连接设置','<p>关闭下载器的 DHT、PeX 和 LSD，并保留本站保种规则。</p>'+field('confirm','确认应用',false,'checkbox'),f=>{
  if(!f.has('confirm'))throw Error('请确认后应用');
  return api('downloads/pt-settings','POST',{});
});
if(a==='source-ratios'){
  const d=await api('sources');
  return modal('PT 站分享率保护','<p class="muted">低于下限时暂停本站新下载。已加入下载器的种子继续执行各自的保种设置。</p>'+
    table(['站点','最近分享率','下载下限','状态','操作'],d.items.filter(x=>['mteam','torznab','rss'].includes(x.kind)).map(x=>[
      esc(x.name),esc(x.accounting?.ratio??x.settings.ratio_current??'未记录'),esc(x.settings.ratio_floor||'不限'),
      esc(x.blocked_reason||'可用'),btn('设置','source-ratio',x.id)])));
}
if(a==='source-ratio'){
  const d=await api('sources'),x=d.items.find(row=>row.id===id);if(!x)throw Error('下载来源已移除');
  const p=x.settings;
  return modal('分享率保护 · '+x.name,field('download_enabled','允许下单',p.download_enabled,'checkbox')+
    (x.kind==='mteam'?field('ratio_auto','下单前核对站点分享率',p.ratio_auto,'checkbox','使用馒头账户统计，最多每 15 分钟刷新一次。'):'')+
    pair(field('ratio_current','手工登记当前分享率',p.ratio_current??'','number','开启自动核对时以站点统计为准。'),field('ratio_floor','最低下载分享率',p.ratio_floor||0,'number','0 表示不设下限。'))+
    (x.kind==='rss'?select('download_site_id','继承站点下载规则',[['','单独设置'],...d.items.filter(row=>['mteam','torznab'].includes(row.kind)).map(row=>[row.id,row.name])],p.download_site_id||''):''),
    f=>api('sources/'+id,'PUT',{...p,download_enabled:f.has('download_enabled'),ratio_auto:f.has('ratio_auto'),
      ratio_current:f.get('ratio_current')===''?null:Number(f.get('ratio_current')),ratio_floor:Number(f.get('ratio_floor')),download_site_id:f.get('download_site_id')||null}));
}
if(a==='dian-budget'){
  const q=await api('connectors/'+id+'/dian-budget');
  return modal('癫影解锁预算',list([['Lite 今日已新增解锁',q.completed+' 份'],['免费新增',q.free_completed+' 份'],['付费新增',q.paid_completed+' 份'],['待确认',q.pending+' 份'],['已确认消耗',q.points_confirmed+' 积分'],['待确认预留',q.points_reserved+' 积分']])+
    field('allow_unlock','允许自动解锁',q.allow_unlock,'checkbox')+
    pair(field('daily_unlocks','每日最多新增（份）',q.daily_unlocks,'number','可填 0–1000000。0 禁止新增。'),
      field('daily_points','每日最多消耗积分',q.daily_points,'number','可填 0–1000000000。'))+
    field('max_unlock_points','每份最多消耗积分',q.max_unlock_points,'number','填 0 时只接受站点确认免费的新解锁，已解锁资源仍可复用。')+
    '<p class="muted">按北京时间零点换日。免费与付费新增均占 1 次新增额度，已解锁资源重复查看不占次数。新解锁前按站点确认页的实际费用判断是否扣积分。站点跨客户端总额度仍须满足。</p>',
    f=>api('connectors/'+id+'/dian-budget','PUT',{allow_unlock:f.has('allow_unlock'),...Object.fromEntries(['daily_unlocks','daily_points','max_unlock_points'].map(k=>[k,Number(f.get(k))]))}));
}
if(['torrent-start','torrent-stop'].includes(a))return api('downloads/'+id+'/'+(a==='torrent-start'?'start':'stop'),'POST',{});
if(a==='torrent-ratio'){
  const x=torrentRows.find(row=>row.connector_id+'/'+row.hash===id);
  if(!x)throw Error('种子已从下载器移除');
  return modal('单种子分享率上限',`<p>${esc(x.name)}</p>`+
    field('ratio_limit','达到此分享率后停止保种',x.ratio_limit!=null&&x.ratio_limit>=0?x.ratio_limit:'','number','留空取消此种子的分享率上限。')+
    '<p class="muted">设上限前请核对站点要求的保种时长和单种子规则。此上限与 PT 站下载前检查的账户分享率是两项设置。</p>',
    f=>api('downloads/'+id+'/ratio','POST',{ratio_limit:f.get('ratio_limit')===''?null:Number(f.get('ratio_limit'))}));
}
if(a==='torrent-policy'){
  const x=torrentRows.find(row=>row.connector_id+'/'+row.hash===id);
  const opts=[['','沿用全局'],['yes','开启'],['no','关闭']], value=v=>v==null?'':v?'yes':'no';
  return modal('单个种子的保种策略',`<p>${esc(x.name)}</p>`+select('seed','继续保种',opts,value(x.seed_override))+select('retain','保留下载源',opts,value(x.retain_override)),f=>{
    const read=name=>f.get(name)?f.get(name)==='yes':null;
    return api('downloads/'+id+'/policy','POST',{seed_enabled:read('seed'),retain_source:read('retain')});
  });
}
if(a==='torrent-clean'){
  const x=torrentRows.find(row=>row.connector_id+'/'+row.hash===id);
  return modal('处理种子和本地源',`<p>${esc(x.name)}</p>`+
    select('kind','处理方式',[['delete','删除种子，保留本地文件'],['cleanup','满足入库与远端校验后清理'],['delete-all','永久删除种子和本地源']],'delete')+
    field('confirm_name','永久删除时输入完整种子名称')+field('confirm','确认所选操作',false,'checkbox'),
    f=>api('downloads/'+id+'/'+f.get('kind'),'POST',{confirm:f.has('confirm'),confirm_name:f.get('confirm_name')}));
}
if(a==='torrent-clean-retry'||a==='storage-replica-clean')return modal('核验后处理暂存',field('confirm','确认仅处理该记录对应的暂存或原凭证范围',false,'checkbox'),
  f=>api(a==='torrent-clean-retry'?'download-cleanup/'+id+'/retry':'storage/replicas/'+id+'/cleanup','POST',{confirm:f.has('confirm')}));
if(a==='mount-drive'){const d=await api('cloud/drivers');driveSchemas=d.drivers;const driver=driveSchemas['115 Cloud']?'115 Cloud':Object.keys(d.drivers)[0];return modal('添加托管网盘',field('name','名称')+select('driver','驱动',Object.keys(d.drivers).map(x=>[x,x]),driver)+field('mount_path','挂载目录','/115')+`<div id="driver-fields">${driverFields(driver)}</div>`,f=>{const addition={};for(const x of driveSchemas[f.get('driver')]?.additional||[]){const value=f.get('drive_'+x.name);if(x.type==='bool')addition[x.name]=f.has('drive_'+x.name);else if(value!==null&&value!=='')addition[x.name]=x.type==='number'?Number(value):value}return api('cloud/accounts','POST',{name:f.get('name'),driver:f.get('driver'),mount_path:f.get('mount_path'),addition})})}
if(a==='drive-auth')return modal('添加网盘授权',select('provider','方式',[['115','115 App 扫码'],['aliyun','阿里云盘扫码'],['google','Google OAuth'],['onedrive','OneDrive OAuth'],['quarktv','夸克TV扫码（只读）'],['uctv','UC TV扫码（只读）']],'115')+field('name','账号显示名称')+field('mount_path','挂载目录','/115')+field('client_id','OAuth Client ID（Google/OneDrive）')+field('client_secret','OAuth Client Secret（Google/OneDrive）','','password')+field('redirect_uri','OAuth 回调 URL（与官方应用登记一致）',location.origin+'/api/cloud/oauth/callback')+field('accept_exchange','接受所选驱动声明的公共授权或兑换服务',false,'checkbox','阿里云盘公共应用、夸克TV和UC TV需要此选择；也可使用驱动配置填写自己的令牌。TV驱动仅用于读取与播放。'),async f=>{const provider=f.get('provider'),d=await api(provider==='115'?'cloud/auth/115/start':['quarktv','uctv'].includes(provider)?'cloud/auth/driver/start':'cloud/oauth/start','POST',{provider,create_only:true,driver:provider==='quarktv'?'QuarkTV':'UCTV',accept_driver_exchange:f.has('accept_exchange'),online_app:f.has('accept_exchange'),name:f.get('name'),mount_path:f.get('mount_path'),client_id:f.get('client_id'),client_secret:f.get('client_secret'),callback_uri:f.get('redirect_uri')});setTimeout(()=>modal('请完成官方授权',`<p>${esc(d.message||'请用对应官方 App 扫码并确认')}</p>`+(d.image?`<img alt="授权二维码" src="${esc(d.image)}" width="240">`:'')+(d.authorize_url?`<a href="${esc(d.authorize_url)}" target="_blank" rel="noopener noreferrer">打开官方授权页</a>`:'')+btn('已确认，检查授权','auth-check',provider+':'+(d.id||d.connector_id))),0)});
if(a==='auth-check'){const [provider,sid]=id.split(':'),d=await api(provider==='115'?'cloud/auth/115/'+sid+'/check':['quarktv','uctv'].includes(provider)?'cloud/auth/driver/'+sid+'/finish':'cloud/oauth/'+sid,'POST',{accept_driver_exchange:['quarktv','uctv'].includes(provider)});if(d.state==='ready'||d.stage==='ready'){$('#dialog').close();await load()}return toast(d.message||d.state)}
if(a==='credentials'){authSchema=await api('cloud/accounts/'+id+'/authorization');const method=authSchema.default_method||authSchema.methods[0]?.id;return modal('更新网盘授权',select('auth_method','授权方式',authSchema.methods.map(x=>[x.id,x.label]),method)+`<div id="auth-fields">${authFields(method)}</div>`,f=>{const addition={};for(const x of authSchema.fields){const value=f.get('auth_'+x.name);if(value)addition[x.name]=value}return api('cloud/accounts/'+id+'/credentials','POST',{addition})})}
if(a==='remove-drive')return modal('删除网盘连接','<p>先停用连接，检查关联资源和播放状态。删除过程保留安全凭证，不直接删除网盘内容。</p>'+field('confirm','输入连接显示名称确认'),async f=>{const x=windowConnectors.find(x=>x.id===id);if(f.get('confirm')!==x.name)throw Error('名称不一致');return api('connectors/'+id+'/delete','POST',{confirm:true})});
if(a==='drive-probe')return modal('验证实际文件播放能力',field('path','本账号内的样本媒体路径')+select('kind','测试类型',[['playback','原文件302 / Range / HEAD'],['proxy','已显式启用的服务器代理'],['directory','实时目录授权']],'playback')+field('enable_redirect','原文件验证通过后启用302播放',false,'checkbox')+'<p>只测试一个用户指定样本，不递归扫盘，也不把HLS清单冒充原文件302。</p>',async f=>{const d=await api('cloud/accounts/'+id+'/probe','POST',{path:f.get('path'),kind:f.get('kind'),enable_redirect:f.has('enable_redirect')});setTimeout(()=>modal('实际播放能力结果',detail(d)),0)});
if(a==='tv-pair'){const rows=(await api('connectors')).items.filter(x=>['QuarkTV','UCTV'].includes(x.config.driver));return modal('为Cookie账号配对TV读取',select('playback_id','同一账号的TV只读挂载',rows.map(x=>[x.id,x.name]),rows[0]?.id)+field('path','Cookie挂载中的样本媒体路径')+field('confirm_same_account','确认两个挂载属于同一网盘账号',false,'checkbox')+'<p>需先完成TV扫码。配对会核对同一原文件、大小和播放能力；不会生成第二份STRM。</p>',f=>api('cloud/accounts/'+id+'/playback','POST',{playback_id:f.get('playback_id'),path:f.get('path'),confirm_same_account:f.has('confirm_same_account')}))}
if(a==='browse'){
  const result=await api('cloud/browse?account='+id);
  return modal('网盘根目录',list([['当前路径',result.path],['条目数',result.total]])+
    table(['名称','类型','大小','修改时间'],result.items.map(x=>[esc(x.name),x.is_dir?'文件夹':'文件',x.is_dir?'—':bytes(x.size),date(x.modified)])));
}
if(a==='job-detail'){
  const x=await api('jobs/'+id);
  const editable=!x.archived_at&&!x.cancel_requested&&!['completed','cancelled'].includes(x.state);
  return modal('任务详情',jobDetails(x)+(editable?'<div class="actions">'+btn('设置自动复查','job-retry-policy',id)+'</div>':''),canRunJob(x)?()=>api('jobs/'+id+'/retry','POST',{}):undefined,
    {label:x.state==='failed'?'立即重试':'立即复查',pending:'正在提交原任务…'});
}
if(a==='job-retry-policy'){
  const x=await api('jobs/'+id);
  return modal('任务自动复查',field('minutes','自定义复查间隔（分钟）',x.policy?.retry_minutes||0,'number','0 沿用全局，1–10080 分钟。每日预算连续 3 次不足后，自动等到北京时间次日。短时播放、限流和传输状态按实际等待时间复查。'),
    f=>api('jobs/'+id+'/retry-policy','PUT',{minutes:Number(f.get('minutes'))}));
}
if(a==='archive-job'||a==='restore-job'){
  const result=await api('jobs/'+id+'/'+(a==='archive-job'?'archive':'restore'),'POST',{});
  selectedRows.delete(id);
  return result;
}
if(a==='resume-follow-job')return modal('恢复执行此追新单集',
  '<p class="muted">该集将按订阅的当前规则重新检查。若匹配到需解锁的癫影分享，仍按已设置的积分预算处理。旧任务记录保留。</p>',
  ()=>api('jobs/'+id+'/resume-follow','POST',{}),{label:'恢复该集',pending:'正在重新排队…'});
if(a==='cancel-job')return api('jobs/'+id+'/cancel','POST',{});
if(a==='retry-job')return api('jobs/'+id+'/retry','POST',{});
if(a==='batch-jobs'||a==='batch-subscriptions'){
  const checked=new Map(selectedRows);
  if(!checked.size)throw Error('请先勾选记录');
  const jobs=a==='batch-jobs',kind=jobs?'jobs':'subscriptions';
  const ops=archivedList?[['restore','恢复归档记录']]:jobs?
    [['','选择处理方式'],['cancel','取消未结束的任务'],['archive','归档已结束的任务'],['retry','重试可恢复的任务']]:
    [['','选择处理方式'],['check','立即检查'],['pause','暂停定时追新'],['resume','开启定时追新'],['archive','归档追新']];
  return modal(jobs?'批量处理任务':'批量处理追新',`<p>已勾选 ${checked.size} 项，包含其他页保留的选择。</p>`+
    select('batch_action','处理方式',ops,ops[0][0])+field('confirm','确认处理所选记录',false,'checkbox'),async f=>{
      if(!f.get('batch_action')||!f.has('confirm'))throw Error('请选择处理方式并确认');
      const result=await api('batch/'+kind,'POST',{ids:[...checked.keys()],action:f.get('batch_action')});
      for(const row of result.items)if(row.state==='submitted')selectedRows.delete(row.id);
      const summary=`已提交 ${result.submitted} 项，跳过 ${result.skipped} 项，失败 ${result.failed} 项`;
      return {message:summary,report:result.skipped||result.failed?`<p>${esc(summary)}</p>`+
        table(['记录','结果','说明'],result.items.filter(x=>x.state!=='submitted').map(x=>[esc(checked.get(x.id)),x.state==='skipped'?'已跳过':'失败',esc(x.message)])):null};
    });
}
if(a==='clear-selection'){selectedRows.clear();syncSelection();return}
if(a==='toggle-archive-list'){archivedList=!archivedList;$('#state').value='';return resetPage()}
if(a==='previous-page'||a==='next-page'||a==='jump-page')return turnPage(button);
if(a==='subscription'||a==='subscription-new'){
  const picked=a==='subscription-new'?metadataItems[Number(id)]:null;
  const x=(!picked&&windowItems.find(x=>x.id===id))||{title:picked?.title||'',identity:{source:picked?.source||'tmdb',media_type:'tv',media_id:picked?.media_id,metadata_links:picked?.metadata_links,season:1},policy:{},enabled:true};
  const d=x.policy, y=x.identity, sid=x.id||uuid();
  const windowRule=d.window||{};
  const [rows,storage]=await Promise.all([downloadSources(),api('lite/storage-policy'),readLookupSources()]);
  lookupTarget=x.id?'subscription-edit':'subscription-new';lookupQuery=x.title||'';
  return modal(x.id?'编辑追新':'新建追新',
    box('剧集资料',field('title','剧名',x.title)+metadataPicker(y,'tv')+
    pair(field('season','季数（留空表示全部季）',y.season,'number'),field('start_episode','从第几集开始',d.start_episode||1,'number')))+
    box('检查和入库',select('subscription_mode','追新范围',[['episodes','逐集追更'],['collection','指定已确定的合集']],d.subscription_mode||'episodes')+
    '<div data-collection-fields>'+pair(field('episode_start','合集从第几集开始',y.episode_start,'number'),field('episode_end','合集截至第几集',y.episode_end,'number'))+'</div>'+
    field('enabled','开启自动追新',x.enabled,'checkbox','关闭后仍可手动点「立即追新」')+
    select('execution_mode','匹配到资源后',[['','沿用全局默认'],['auto','按规则自动下载入库'],['manual','找到后等我确认']],d.execution_mode||''))+
    box('自动查询时间',select('follow_schedule','查询模式',[['interval','固定间隔'],['window','按日期和时段循环']],d.window?'window':'interval')+
    '<div data-follow-interval>'+field('check_hours','每隔几小时检查',Math.round((x.interval_seconds||21600)/3600*100)/100,'number')+'</div>'+
    '<div data-follow-window>'+field('window_start','首次开始日期和时间',windowRule.start_local||'','datetime-local',windowRule.timezone||'按后台时区')+
    pair(field('window_minutes','每隔几分钟检查',windowRule.check_minutes??10,'number'),field('window_days','每隔几天排下一轮',windowRule.repeat_days??7,'number'))+
    '<div data-window-count>'+field('window_count','每轮追几集',windowRule.episode_count??1,'number','可填 1–12。进行中的轮次保留已安排的集数。')+'</div>'+
    select('window_end_mode','本轮时限',[['limited','最多持续指定小时'],['until_imported','不限时，入库后结束']],d.window&&windowRule.duration_hours===null?'until_imported':'limited')+
    '<div data-window-hours>'+field('window_hours','最长持续小时',windowRule.duration_hours??24,'number','例如 25 或 48，可设至 8760 小时，且须在下一轮前结束。')+'</div>'+
    '<p class="muted">目标集全部入库后结束本轮。到时限后暂停新检索，已开始的转存可继续。不限时模式不会在未完成时重开一轮。查询仍遵守来源间隔、网盘限流和播放优先。</p></div>')+
    box('下载来源',pair(select('quality','首选画质',[['','沿用追新默认画质'],...automaticQualityOptions],d.quality==='any'?'highest':d.quality||''),field('api_hours','资料刷新（小时）',d.api_interval_seconds?d.api_interval_seconds/3600:'','number','留空使用自动化页面的默认间隔'))+sourceSelection(d,rows))+storageChoice(storage,d.mode),
    f=>{
      const info={...identity(f),media_type:'tv'};
      const season=Number(f.get('season')),first=Number(f.get('start_episode')),interval=Math.round(Number(f.get('check_hours'))*3600);
      if(!f.get('title').trim()||!Number.isInteger(info.media_id)||info.media_id<1)throw Error('请输入剧名与有效资料编号');
      if(!Number.isInteger(first)||first<1||first>10000||interval<600||interval>604800)throw Error('起始集为 1–10000，检查间隔为 10 分钟至 7 天');
      if(season)info.season=season;
      const mode=f.get('subscription_mode');
      if(mode==='collection'){info.episode_start=Number(f.get('episode_start'));info.episode_end=Number(f.get('episode_end'));}
      const p={...d,...readSources(f),start_episode:first,subscription_mode:mode,execution_mode:f.get('execution_mode')||null};
      if(f.get('follow_schedule')==='window'){
        const start_local=f.get('window_start'),check_minutes=Number(f.get('window_minutes')),repeat_days=Number(f.get('window_days'));
        const duration_hours=f.get('window_end_mode')==='until_imported'?null:Number(f.get('window_hours'));
        const episode_count=mode==='collection'?1:Number(f.get('window_count'));
        if(!start_local||![check_minutes,repeat_days,episode_count].every(Number.isInteger)||check_minutes<10||repeat_days<1||episode_count<1||episode_count>12||duration_hours!==null&&(!Number.isInteger(duration_hours)||duration_hours<1))throw Error('请选择首次运行时间，并输入有效的间隔、时限和集数');
        p.window={start_local,check_minutes,duration_hours,repeat_days,episode_count};
      }else delete p.window;
      if(f.get('storage_mode'))p.mode=f.get('storage_mode');else delete p.mode;
      if(f.get('quality'))p.quality=f.get('quality');else delete p.quality;
      if(f.get('api_hours'))p.api_interval_seconds=Math.round(Number(f.get('api_hours'))*3600);else delete p.api_interval_seconds;
      return api('subscriptions/'+sid,'PUT',{title:f.get('title').trim(),identity:info,enabled:f.has('enabled'),interval_seconds:interval,policy:p});
    },{label:'保存追新',pending:'正在保存追新。开启自动追新时，保存后会检查缺集。'});
}
if(a==='subscription-rules'){
  const d=await api('subscriptions/dispatch-policy');
  return modal('追新默认执行规则',select('mode','匹配到资源后',[['auto','按规则自动下载入库'],['manual','找到后等我确认']],d.mode)+
    select('quality','默认首选画质',automaticQualityOptions,d.quality==='any'?'highest':d.quality||'highest')+
    automaticQualityHelp+'<p class="field-help">执行方式同时应用于当前追新范围内尚未开始下载的任务；立即检查不会改变执行方式。</p>',
    f=>api('subscriptions/dispatch-policy','PUT',{mode:f.get('mode'),quality:f.get('quality')}));
}
if(a==='check-subscription'||a==='toggle-subscription'){const x=windowItems.find(x=>x.id===id);return api('subscriptions/'+id+'/'+(a==='check-subscription'?'check':x.enabled?'pause':'resume'),'POST',{})}
if(a==='archive-subscription'||a==='restore-subscription'){
  const result=await api('subscriptions/'+id+'/'+(a==='archive-subscription'?'archive':'restore'),'POST',{});
  selectedRows.delete(id);
  return result;
}
if(a==='share'){const d=await api('shares/accounts'),all=(await api('connectors')).items.filter(x=>x.kind==='openlist'&&x.enabled);return modal('分享即时入库',field('url','分享链接及提取码','','password')+select('account_id','接收网盘',d.items.map(x=>[x.id,x.name]),d.items[0]?.id)+field('path','目标目录（留空使用 Inbox）')+field('title_hint','作品名提示')+field('season_hint','季数提示','','number')+field('watch','持续检查此分享',false,'checkbox')+`<details><summary>非原生分享的来源挂载</summary>`+select('source_account','已授权的分享来源挂载',[['','不使用'],...all.map(x=>[x.id,x.name])],'')+field('source_path','来源挂载内的目录')+field('allow_server_copy','明确允许可能消耗服务器流量的复制',false,'checkbox')+'</details>',f=>api('shares','POST',{url:f.get('url'),account_id:f.get('account_id'),path:f.get('path'),title_hint:f.get('title_hint'),season_hint:f.get('season_hint')?Number(f.get('season_hint')):null,watch:f.has('watch'),source_account:f.get('source_account')||null,source_path:f.get('source_path'),allow_server_copy:f.has('allow_server_copy')}))}
if(a==='feed'){const x=windowItems.find(x=>x.id===id)||{config:{},enabled:false};return modal('RSS 订阅',field('name','名称',x.name)+field('url','RSS 地址（编辑时留空保留）','','password')+field('enabled','启用',x.enabled,'checkbox')+field('config','白名单与存储规则',x.config,'textarea','rules 数组或已启用追新订阅控制接收范围；未匹配作品不会自动下载。'),f=>api('feeds/'+(id||uuid()),'PUT',{name:f.get('name'),url:f.get('url'),enabled:f.has('enabled'),config:JSON.parse(f.get('config')||'{}')}))}
if(a==='check-feed')return api('feeds/'+id+'/check','POST',{});
if(a==='organize'){
  const status=windowItems.find(row=>row.id===id)?.queue_status;
  if(!status)throw Error('请刷新列表后重新选择待处理资源');
  return api('resources/auto-organize','POST',{ids:[id],organize:true,status});
}
if(a==='resource-iso-policy'){
  const policy=await api('resources/iso-policy');
  return modal('ISO 原盘处理',select('mode','处理方式',[
    ['process','尝试识别正片并入库'],['keep','保留网盘原盘 · 跳过识别和入库'],['delete','自动删除已扫描的网盘 ISO']],policy.mode)+
    `<p class="muted">当前索引 ${policy.indexed.total} 个网盘 ISO。自动删除逐个核对文件身份，遵守网盘限流，并在播放时等待。</p>`+
    '<label class="check"><input type="checkbox" name="confirm"> 我确认自动删除现有和今后被扫描到的网盘 ISO 原文件</label>',
    form=>api('resources/iso-policy','PUT',{mode:form.get('mode'),confirm:form.has('confirm')}));
}
if(a==='resource-detail'){
  const x=windowItems.find(row=>row.id===id), l=x.labels||{}, art=x.artwork||{};
  const subtitles=Object.values(l.subtitles||{}).map(entry=>(entry.source_path||'').split('/').pop()).filter(Boolean);
  return modal('资源位置与识别结果',list([['源文件',x.path],['存储账号',x.account||'本地'],['SSD 媒体入口',l.library_path||'尚未入库'],['元数据目录',l.metadata_path||'尚未生成'],['Emby 媒体 / 版本',[x.emby_item_id,x.emby_source_id].filter(Boolean).join(' / ')||'待识别'],['文件识别',l.recognition?.reason||'等待识别结果'],
    ...(x.missing_since?[['首次发现缺失',date(x.missing_since)]]:[]),
    ...(x.missing_since||l.mapping_quarantine||l.primary_deleted?[['路径核对',pathCheckStatus(x)]]:[]),
    ...(x.subtitle_enabled?[['字幕状态',subtitleSummary(x)||'暂无已导入字幕'],
      ...(subtitles.length?[['外挂文件',subtitles.join('、')]]:[]),
      ...(x.subtitle_error?[['字幕检查说明',x.subtitle_error]]:[])]:[]),
    ['副盘到期',date(x.expires_at)],...Object.entries(art).map(([key,source])=>[({poster:'竖版海报',backdrop:'横版背景',season:'季海报',episode:'单集图'})[key]||key,source]) ]),
    x.subtitle_enabled?()=>api('resources/subtitles','POST',{ids:[x.id]}):undefined,
    {label:'重新检查外挂字幕',pending:'正在预约检查…'});
}
if(a==='resource-match'||a==='rescrape'){
  const x=windowItems.find(row=>row.id===id), name=x.labels?.title||x.path.split('/').pop();
  if(a==='rescrape'){
    await readLookupSources();
    const current=x.identity;
    lookupTarget='resource-rescrape';lookupQuery=name;
    const video=['movie','tv'].includes(current.media_type);
    return modal('刷新已入库媒体资料',field('title','作品名',name)+(video?`<input type="hidden" name="media_type" value="${esc(current.media_type)}">`+metadataPicker(current,current.media_type):'')+field('confirm','确认刷新所选资源的资料和封面',false,'checkbox'),f=>{
    if(!f.has('confirm'))throw Error('请确认刷新范围');
    const picked=video?identity(f):current;
    if(picked.source!==current.source||String(picked.media_id)!==String(current.media_id))throw Error('请选与当前作品一致的影视编号。');
    const refresh_identity=video?{...current,metadata_links:picked.metadata_links||{}}:undefined;
    return api('resources/auto-organize','POST',{ids:[id],rescrape_mapped:true,refresh_identity});
    },{label:'预约重刮'});
  }
  lookupTarget='resource-match';lookupQuery=name;
  await readLookupSources();
  return modal('为文件指定资料',identityFields({...x.identity,title:name}),async f=>{
    const result=await api('resources/'+id+'/match','POST',{identity:identity(f)});
    if(!result.skipped)selectedRows.delete(id);
    return result;
  });
}
if(a==='resource-scan'){
  const d=await api('resources/scan-settings'),rows=d.items.filter(x=>x.effective.enabled);
  if(!d.enabled||!rows.length)throw Error('请先启用目录扫描，至少选择一个允许扫描的网盘');
  const account=rows.find(x=>x.id===id)||rows[0];
  return modal('预约目录扫描',`<p class="muted">网盘 ${esc(account.name)}</p>`+
    select('scan_scope','常用目录',[['','挂载根目录'],...(account.media_roots||[]).map(path=>[path,path.split('/').pop()])],'')+
    field('path','其他盘内目录','','text','填写后优先检查此目录，例如 /见微媒体库/欧美剧/片名。')+
    '<p class="muted">指定目录会刷新一次列表，子目录继续限速扫描。播放、账号退避和滚动小时额度优先。</p>',
    f=>api('resources/scan','POST',{account_id:account.id,path:f.get('path').trim()||f.get('scan_scope')}),
    {label:'加入扫描队列',pending:'正在预约目录扫描…'});
}
if(a==='resource-scan-refresh'){await refreshScanTimes();return;}
if(a==='resource-scan-limit'){
  const d=await api('resources/scan-settings'),x=d.items.find(row=>row.id===id);
  if(!x)throw Error('网盘连接已变化，请刷新。');
  const p=x.limits;
  return modal('网盘扫描限流 · '+x.name,field('enabled','允许扫描此网盘',x.effective.enabled,'checkbox')+
    field('spacing_seconds','最短分页间隔（秒）',p.spacing_seconds??'','number','15–3600，当前生效 '+x.effective.spacing_seconds+' 秒')+
    field('pages_per_hour','任意连续一小时最多分页',p.pages_per_hour??'','number','1–120，当前生效 '+x.effective.pages_per_hour+' 页')+
    field('page_size','每页最多抓取条数',p.page_size??'','number','20–200，留空继承全局。当前 '+(x.effective.page_size??100)+' 条，正在分页的目录会继续使用原值。')+
    field('directory_limit','此网盘索引目录上限',p.directory_limit??'','number','留空继承全局，填 0 不限，或填 100–100000。当前 '+(x.effective.directory_limit||'不限')+'，已索引 '+x.directories+' 个。')+
    field('revisit_hours','单个目录重访间隔（小时）',p.revisit_hours??'','number','1–168，当前生效 '+x.effective.revisit_seconds/3600+' 小时')+
    field('media_revisit_minutes','媒体库目录重访间隔（分钟）',p.media_revisit_minutes??'','number','30–1440，当前生效 '+x.effective.media_revisit_seconds/60+' 分钟')+
    '<p class="muted">已绑定媒体目录使用独立重访间隔，两类目录共用网盘分页额度。</p>',f=>api('resources/scan-settings/'+id,'PUT',{
      enabled:f.has('enabled'),...Object.fromEntries(['spacing_seconds','pages_per_hour','page_size','directory_limit','revisit_hours','media_revisit_minutes'].map(k=>[k,f.get(k)===''?null:Number(f.get(k))]))}));
}
if(a==='resource-batch'){
  const ids=[...selectedRows.keys()];
  const {resourceScope:status,resourceQuery:query}=$('#content [data-resource-scope]').dataset;
  const imported=status==='imported',pending=status==='pending',all=status==='all';
  const providers=pending||imported?[]:(await api('lite/metadata-sources')).items.filter(row=>row.configured);
  const label=mappingStates[status]||'待匹配和待入库';
  const hint=all||imported?(all?'识别与入库只处理待匹配和待入库资源。':'')+'刷新资料和检查外挂字幕仅处理勾选的已入库资源，每次最多 '+selectionLimit+' 项。':pending?'入库时沿用已确认的资料。':'仅处理尚未确认作品的资源。';
  return modal('批量处理资源',`<p>已勾选 ${ids.length} 项。${hint}</p>`+
    (all||imported?select('resource_action','操作',[...(all?[['organize','识别与入库']]:[]),['rescrape','刷新已入库资料'],['subtitles','检查外挂字幕']],all?'organize':'rescrape'):'')+
    (imported?'':field('all_pending','处理当前筛选下的全部'+label+'资源（最多 1000 项）',!ids.length,'checkbox'))+
    (pending||imported?'':field('organize','识别通过后自动入库',true,'checkbox')+
      select('source','匹配资料源',[['','按现有优先级'],...providers.map(row=>[row.id,row.name+(row.canonical?'':' · 辅助确认')])],''))+
    field('confirm','确认提交此批次',false,'checkbox'),f=>{
      if(!f.has('confirm')||(!f.has('all_pending')&&!ids.length))throw Error('请选择处理范围并确认');
      const all_pending=f.has('all_pending');
      if(f.get('resource_action')==='subtitles'){
        if(!ids.length||ids.length>selectionLimit||all_pending)throw Error('请明确勾选 1 至 '+selectionLimit+' 项已入库资源');
        return api('resources/subtitles','POST',{ids}).then(result=>{if(!result.skipped)selectedRows.clear();return result});
      }
      if(imported||f.get('resource_action')==='rescrape'){
        if(!ids.length||all_pending)throw Error('重刮只接受明确勾选的资源，请关闭所有待处理项');
        return api('resources/auto-organize','POST',{ids,rescrape_mapped:true}).then(result=>{if(!result.skipped)selectedRows.clear();return result});
      }
      return api('resources/auto-organize','POST',{ids:all_pending?[]:ids,all_pending,status,organize:pending||f.has('organize'),source:f.get('source')||'',q:all_pending?query:''}).then(result=>{
        if(!result.skipped)selectedRows.clear();
        return result;
      });
    });
}
if(a==='resource-batch-result'){
  return batchResult(id,1,button);
}
if(a==='resource-batch-cancel')return api('resources/automation/'+id+'/cancel','POST',{});
if(a==='relocate'){
  const x=windowItems.find(row=>row.id===id);
  return modal('修复移动后的网盘路径',`<p>${esc(x.path)}</p>`+field('path','同一网盘内的新完整路径',x.path)+field('confirm','已核对原文件和新位置属于同一版本',false,'checkbox'),
    f=>api('resources/'+id+'/relocate','POST',{path:f.get('path'),confirm_same_version:f.has('confirm')}));
}
if(a==='resource-move'){
  const x=windowItems.find(row=>row.id===id);
  return modal('在同一网盘移动源文件',`<p>${esc(x.path)}</p>`+field('directory','已存在的目标完整目录',x.labels?.relocation?.target?.split('/').slice(0,-1).join('/')||'')+
    field('confirm','确认移动此源文件，文件名保持原样',false,'checkbox'),
    f=>api('resources/'+id+'/move','POST',{directory:f.get('directory'),confirm:f.has('confirm')}));
}
if(a==='resource-delete'){
  const x=windowItems.find(row=>row.id===id), name=x.path.split('/').pop();
  return modal('永久删除媒体资源',`<p class="notice">确认后会排队删除实际文件及其独占映射和资料，正在播放时等待结束。操作不可撤销。</p><p>${esc(name)}</p>`+
    field('name','输入完整文件名确认')+field('all_copies','同时删除同版本的所有副本',false,'checkbox'),f=>api('resources/'+id+'/delete','POST',{confirm_name:f.get('name'),all_copies:f.has('all_copies')}));
}
if(a==='import-local'){lookupTarget='import-local';lookupQuery='';await readLookupSources();return modal('导入本地媒体',field('path','应用 downloads 目录内的绝对文件路径')+identityFields(),f=>api('resources/import-local','POST',{path:f.get('path'),title:f.get('title'),identity:identity(f)}));}
if(a==='provision'){
  const d=await api('libraries');
  return modal('创建媒体库组',select('scope','建立范围',[['full','完整分类 · 16 个'],...(d.complete_catalog?[]:[['basic','快速开始 · 6 个基础库']])],'full')+
    field('cover','补齐竖版封面与横版背景',true,'checkbox')+field('switch_default_bindings','后续按完整分类自动入库',true,'checkbox','接管由 Lite 初始化的通用绑定。已有媒体与手动专属目录保留。'),
    f=>api('libraries/provision','POST',{basic:f.get('scope')==='basic',cover:f.has('cover'),switch_default_bindings:f.has('switch_default_bindings')}));
}
if(a==='library-retire')return modal('收起重复空库','<p>逐一核对电影、剧集、动画基础库。只有目录为空、Emby 无条目、无资源映射且无绑定或单独授权的入口才会从 Emby 移除。</p>',
  async()=>{const d=await api('libraries/retire-empty-basic','POST',{});return {...d,message:[d.message,...d.retained.map(x=>x.name+' · '+x.reason)].join('。')};});
if(a==='library-new'||a==='library-private'){
  const dedicated=a==='library-private';
  const users=dedicated?(await api('lite/emby/users')).items.filter(x=>!x.administrator):[];
  return modal(dedicated?'新建专属媒体库':'新建 Emby 媒体库',field('name','媒体库名称')+
    select('kind','内容类型',Object.entries(libraryTypes).filter(([key])=>key),'movies')+
    field('cover','生成竖版封面与横版背景',true,'checkbox')+
    (dedicated?'<p>新库只接收绑定目录。未勾选的家庭账号将看不到该库，原生管理员仍可管理。原来允许全部库的未选账号将改为仅允许现有其他库。</p>'+
       box('允许观看的家庭账号',viewerChoices(users)):'<p>新库使用独立 SSD 目录。允许全部库的家庭账号将同时看到新库。</p>'),
    f=>api('libraries/custom','POST',{name:f.get('name').trim(),kind:f.get('kind'),cover:f.has('cover'),dedicated,user_ids:f.getAll('library_viewers')}),
    {label:'创建',pending:'正在建立独立目录并核对 Emby 设置…'});
}
if(a==='library-covers')return api('libraries/covers','POST',{});
if(a==='library-viewers'){
  const [accounts,libraries]=await Promise.all([api('lite/emby/users'),api('libraries')]);
  const library=libraries.emby.find(x=>x.id===id);
  if(!library)throw Error('媒体库已移除，请刷新列表');
  const users=accounts.items.filter(x=>!x.administrator);
  return modal('观看权限 · '+library.name,'<p class="muted">取消勾选会将该账号的全部库权限改为仅允许当前其他库。原生管理员不受影响。</p>'+viewerChoices(users,id),
    users.length?f=>api('lite/emby/libraries/'+encodeURIComponent(id)+'/viewers','PUT',{user_ids:f.getAll('library_viewers')}):undefined);
}
if(a==='library-viewers-all'||a==='library-viewers-none'){
  document.querySelectorAll('#editor [name=library_viewers]').forEach(input=>input.checked=a==='library-viewers-all');return;
}
if(a==='library-sync')return api('libraries/tracking','POST',{});
if(a==='library-order'){
  return modal('同步 Emby 服务端排序','<p>按地区排列电影、剧集和动画，最后依次为综艺、纪录片、演唱会、音乐。</p><p class="muted">将覆盖各账号现有的媒体库顺序，仅调整该账号可见的库。保留权限、观看记录和媒体文件。</p>',()=>api('libraries/order','POST',{}));
}
if(a==='bindings'){
  const d=await api('libraries'),item=d.items.find(x=>x.key===id);
  if(!item)throw Error('分类已更新，请刷新列表');
  const available=d.emby.filter(x=>!x.dedicated&&(x.owned.length===1||x.owned.includes('/media/jianwei/catalog/'+id))&&
      (item.type===x.type||!x.type&&item.type!=='music'));
  const options=[['','按分类默认目录自动匹配'],...available.map(x=>[x.id,x.name+' · '+libraryTypes[x.type]+(x.paused?' · 已暂停':'')])];
  return modal('分类绑定 · '+item.name,select('library_id','Emby 媒体库',options,item.explicit_library_id)+
    '<p class="muted">仅列出类型兼容且有独占 SSD 目录的普通库。默认目录不存在时会等待绑定。已入库文件保持原位置。</p>',
    f=>api('libraries/bindings','PUT',{category:id,library_id:f.get('library_id')}));
}
if(['library-pause','library-ssd','library-remove','folder-routes','folder-edit','folder-remove','folder-switch'].includes(a)){
  const d=await api('libraries/folder-routes');
  const save=(items,paused_library_ids)=>api('libraries/folder-routes','PUT',{items,paused_library_ids,revision:d.revision});
  if(a.startsWith('library-')){
    const lib=d.libraries.find(x=>x.id===id);
    if(!lib)throw Error('媒体库已移除，请刷新列表');
    const paused=d.paused_library_ids.includes(id);
    if(a==='library-pause')return modal((paused?'恢复':'暂停')+'入库 · '+lib.name,
      paused?'<p>恢复所有指向该库的已启用规则。请先核对观看权限。</p>':'<p>新文件会等待该库恢复。保留现有文件、目录绑定和账号观看权限。</p>',
      ()=>save(d.items,paused?d.paused_library_ids.filter(x=>x!==id):[...d.paused_library_ids,id]));
    if(a==='library-ssd')return modal('添加独占 SSD 目录 · '+lib.name,'<p>为该库新增独占入库目录，保留原有路径及观看权限。</p>',
      ()=>api('libraries/'+encodeURIComponent(id)+'/ssd-directory','POST',{}));
    return modal('移除空库 · '+lib.name,'<p>仅移除 Emby 空库入口。保留 SSD 目录和网盘文件。有绑定、单独授权、文件、映射或未完成任务时会阻止移除。</p>'+
      field('name','输入完整媒体库名称确认'),f=>api('libraries/'+encodeURIComponent(id)+'/remove-empty','POST',{name:f.get('name')}),{label:'核对并移除空库'});
  }
  const before=a==='folder-routes'?null:d.items.find(x=>x.id===id);
  if(a!=='folder-routes'&&!before)throw Error('目录规则已更新，请刷新列表');
  if(a==='folder-remove'||a==='folder-switch'){
    const remove=a==='folder-remove',drive=d.accounts.find(x=>x.id===before.account_id);
    return modal(remove?'解除目录绑定':before.enabled?'暂停目录入库':'启用目录入库',
      list([['网盘',drive?.name||before.account_id],['目录',before.path]])+
      (remove?'<p class="notice">解除后，新文件可能进入上级绑定目录或公共分类。只想暂时停止入库时，请改用暂停。已有媒体文件不移动、不删除。</p>':
        '<p>保留现有文件和观看权限。</p>'),
      ()=>save(remove?d.items.filter(x=>x.id!==id):d.items.map(x=>x.id===id?{...x,enabled:!x.enabled}:x)),{label:remove?'确认解除':'确认'});
  }
  if(!d.accounts.length)throw Error('请先添加网盘连接');
  if(!d.libraries.length)throw Error('请先创建 Emby 媒体库');
  const drive=d.accounts.find(x=>x.id===before?.account_id);
  const root=drive?.root?.replace(/\/$/,'')||'';
  const current=before?.path||'';
  const path=root&&current.startsWith(root+'/')?current.slice(root.length):current;
  return modal(before?'编辑专属目录绑定':'绑定网盘目录',
    select('account_id','网盘及挂载根目录',[['','请选择网盘'],...d.accounts.map(x=>[x.id,x.name+' · '+x.root+(x.enabled?'':' · 已停用')])],before?.account_id||'')+
    field('path','盘内子目录',path,'text','例如 /家庭/旅行。不能绑定整个网盘或副本目录。')+
    select('library_id','目标媒体库',[['','请选择媒体库'],...d.libraries.map(x=>[x.id,x.name+' · '+(libraryTypes[x.type]||x.type)+(x.dedicated?' · 专属库':'')])],before?.library_id||id)+
    field('enabled','启用此规则',before?.enabled??true,'checkbox')+
    field('prepare','缺少独占 SSD 目录时为目标库添加',false,'checkbox')+
    '<p class="muted">按网盘分别绑定。同一路径只能绑定一次，已有文件和观看权限保持不变。</p>',
    async f=>{
      const account_id=f.get('account_id'),library_id=f.get('library_id'),path=f.get('path').trim();
      if(!account_id||!library_id||!path.startsWith('/')||path==='/')throw Error('请选择网盘、媒体库并填写盘内子目录');
      const value={...before,account_id,library_id,path,enabled:f.has('enabled')};
      if(f.has('prepare'))await api('libraries/'+encodeURIComponent(library_id)+'/ssd-directory','POST',{});
      return save(before?d.items.map(x=>x.id===id?value:x):[...d.items,value]);
    });
}

if(a==='storage-budget'){const d=await api('lite/storage');return modal('海报与缓存预算',field('metadata_budget_mib','SSD 元数据总预算 MiB',d.metadata_budget_mib,'number','0 为自动按实际磁盘余量使用，保留磁盘保底；手动可填 64–32768。')+field('image_cache_mib','可再生图片缓存 MiB',d.image_cache_mib,'number','仅计算可以单独回收的图片缓存。')+'<p>到达磁盘保底或手动预算时暂停新增。Emby 自身缓存及备份计入磁盘可用空间。</p>',f=>api('lite/storage','PUT',{metadata_budget_mib:Number(f.get('metadata_budget_mib')),image_cache_mib:Number(f.get('image_cache_mib'))}))}
if(a==='artwork-profile'){
  const d=await api('lite/artwork-quality?summary=true');
  modal('图片档次与现有媒体',select('profile','新入库图片档次',Object.entries(d.profiles).map(([key,entry])=>[key,entry.label]),d.profile)+
    panel('estimate')+
    field('refresh_existing','同时分批更新已入库的图片',d.refresh?.status==='running','checkbox','升档时补齐有更清晰原图的封面，默认保留已有高清图。播放优先，遇到磁盘保底暂停。')+
    field('compress_existing','同时压缩超出此档的已有图片',d.refresh?.status==='running'&&d.refresh?.compress_existing,'checkbox','仅在同时更新已入库图片时生效。降档需要回收空间时可勾选，手工图片保留。')+
    '<p class="muted" role="status">'+esc(artworkProgress(d))+'</p>',
    f=>api('lite/artwork-quality','PUT',{profile:f.get('profile'),refresh_existing:f.has('refresh_existing'),compress_existing:f.has('compress_existing')}));
  void fillPanel($('#fields [data-panel="estimate"]'));
  return;
}
if(a==='storage'){
  const [d,c]=await Promise.all([api('settings'),api('connectors')]), p=d.policy;
  const accounts=c.items.filter(x=>x.kind==='openlist');
  const numeric=[['min_free_gb','磁盘保底（GiB）',5],['local_max_file_gb','本地单文件上限（GiB）',4],
    ['max_size_gb','单任务容量上限（GiB）',1000],['max_active','同时下载任务（1–4）',1],
    ['download_limit_kib','下载限速（KiB/s）',4096],['upload_limit_kib','上传限速（KiB/s）',p.download_limit_kib||4096]];
  const mirrors=accounts.map(x=>{
    const copy=(p.secondary_accounts||[]).find(row=>row.account_id===x.id);
    return pair(field('mirror_'+x.id,x.name,!!copy,'checkbox'),field('days_'+x.id,'保存天数（0 为永久）',copy?.retention_days??0,'number'));
  }).join('');
  return modal('存储策略',box('入库位置',select('mode','方式',Object.entries(storageModes),p.mode)+
    select('primary_account','主盘',[['','未指定'],...accounts.map(x=>[x.id,x.name])],p.primary_account||p.account_ids?.[0]||'')+mirrors)+
    box('空间与传输',numeric.map(([key,label,value])=>field(key,label,p[key]??value,'number')).join('')+select('quality','默认画质',qualityOptions.slice(1),p.quality))+
    box('保种和源文件',field('seed_enabled','继续保种',p.seed_enabled,'checkbox')+field('retain_seeding','保留本地下载源',p.retain_seeding,'checkbox')),
    f=>{
      const primary=f.get('primary_account');
      const secondary_accounts=accounts.filter(x=>x.id!==primary&&f.has('mirror_'+x.id)).map(x=>({account_id:x.id,retention_days:Number(f.get('days_'+x.id))}));
      if(secondary_accounts.length&&!primary)throw Error('配置副盘前请选择主盘');
      return api('settings','PUT',{policy:{...Object.fromEntries(numeric.map(([key])=>[key,Number(f.get(key))])),mode:f.get('mode'),quality:f.get('quality'),
        primary_account:primary||null,account_ids:primary?[primary]:[],secondary_accounts,delete_after_upload:f.get('mode')==='upload_then_delete',
        seed_enabled:f.has('seed_enabled'),retain_seeding:f.has('retain_seeding')}});
    });
}

if(a==='automation'){
  const d=(await api('automation/settings')).settings;
  const binary=['scan_enabled','auto_import','window_enabled','people_images','dashboard_thumbnails'];
  const integers=['scan_window_start','scan_window_end','scan_spacing_seconds','scan_pages_per_hour','scan_page_size','index_max_dirs','people_budget_mib','task_retry_minutes',
    'background_concurrency','workflow_concurrency','recognition_concurrency','transfer_concurrency','codec_concurrency'];
  const stages=['search_concurrency','verify_concurrency','import_concurrency'];
  return modal('编辑自动化',box('入库和检查',field('scan_enabled','定时检查网盘目录',d.scan_enabled,'checkbox')+
    field('auto_import','身份确认后自动入库',d.auto_import,'checkbox')+
    pair(field('scan_hours','目录重访间隔（小时）',d.scan_seconds/3600,'number'),field('api_hours','站点检索间隔（小时）',d.api_seconds/3600,'number'))+
    pair(field('rss_minutes','RSS 检查间隔（分钟）',d.rss_seconds/60,'number'),field('download_slots','下载任务上限（1–4）',d.max_downloads,'number'))+
    field('task_retry_minutes','任务自动复查间隔（分钟）',d.task_retry_minutes,'number','1–10080 分钟。每日预算连续 3 次不足后按北京时间次日复查。'))+
    box('执行并发',field('background_concurrency','业务总并发（1–8）',d.background_concurrency??1,'number','按宿主机和 Lite 的实际余量动态准入。已开始的任务正常完成，网盘扫描独立。')+
      pair(field('workflow_concurrency','任务执行合计（1–8）',d.workflow_concurrency,'number'),field('recognition_concurrency','资源识别上限（1–6）',d.recognition_concurrency,'number'))+
      pair(field('search_concurrency','检索并发（1–8）',d.search_concurrency,'number','留空继承任务执行上限。'),field('verify_concurrency','文件检验并发（1–8）',d.verify_concurrency,'number','留空继承任务执行上限。'))+
      pair(field('import_concurrency','刮削与入库并发（1–8）',d.import_concurrency,'number','留空继承任务执行上限。'),field('transfer_concurrency','转存与上传上限（1–4）',d.transfer_concurrency,'number'))+
      select('codec_concurrency','Emby 编码核验并发',[[1,'1（默认）'],[2,'2'],[3,'3（需多盘）']],d.codec_concurrency??1)+
      '<small class="field-help">核验占用入库、任务和业务总并发，播放优先。实际准入还受内存、Emby 连接并发及各盘后台和探测上限限制。单盘最多同时探测 2 个文件。</small>')+
    box('运行时间',field('window_enabled','按北京时间限制后台任务',d.window_enabled,'checkbox')+
      pair(field('scan_window_start','开始小时（0–23）',d.scan_window_start,'number'),field('scan_window_end','结束小时（0–24）',d.scan_window_end,'number')))+
    box('网盘与缓存',pair(field('scan_spacing_seconds','同账号分页间隔（秒）',d.scan_spacing_seconds,'number'),field('scan_pages_per_hour','单盘每小时最多翻页次数',d.scan_pages_per_hour,'number'))+
    field('scan_page_size','默认每页最多抓取条数',d.scan_page_size??100,'number','20–200。修改后从各目录下一轮首页开始生效。')+
    field('index_max_dirs','每个网盘的默认索引目录上限',d.index_max_dirs??30000,'number','填 0 不限，或填 100–100000。降低上限会保留现有索引。播放优先、限速和时间窗口继续生效。')+
      field('people_images','启用演员资料和头像',d.people_images,'checkbox')+field('people_budget_mib','演员头像最多占用（MiB）',d.people_budget_mib,'number')+
      field('dashboard_thumbnails','后台列表显示作品缩略图',d.dashboard_thumbnails,'checkbox','仅按需加载小图，浏览器缓存，不额外保留服务器图片文件。')),
    async f=>{if(f.get('index_max_dirs')==='')throw Error('请填写 0（不限）或 100–100000。');
      const result=await api('automation','PUT',{...d,...Object.fromEntries(binary.map(k=>[k,f.has(k)])),...Object.fromEntries(integers.map(k=>[k,Number(f.get(k))])),
      ...Object.fromEntries(stages.map(k=>[k,f.get(k)===''?null:Number(f.get(k))])),
      scan_seconds:Math.round(Number(f.get('scan_hours'))*3600),api_seconds:Math.round(Number(f.get('api_hours'))*3600),
      rss_seconds:Math.round(Number(f.get('rss_minutes'))*60),max_downloads:Number(f.get('download_slots'))});me.dashboard_thumbnails=f.has('dashboard_thumbnails');return result;});
}

if(a==='relay-settings'){
  const d=await api('playback/relay');
  return modal('服务器媒体传输',field('local_enabled','允许本地文件通过公网播放',d.local_enabled,'checkbox')+
    field('native_cdn_auto','服务器侧自动择优 115 CDN',d.native_cdn_auto,'checkbox','按本机真实请求记录优先选择当前 DNS 公告的健康节点，适用于签发校验和代理。302 后的视频由客户端网络直连。')+
    pair(field('max_transfers','全局传输并发（1–64）',d.max_transfers,'number','降低时已有传输继续，新的连接按新上限排队。'),
      field('seek_wait_seconds','同设备拖动等待（0–10 秒）',d.seek_wait_seconds,'number'))+
    field('limit_mbps','每路代理限速（Mbps）',rateMbps(d.limit_kib),'number','1 Gbps 填 1000，10 Gbps 填 10000；网盘有单独速率时取较低值。')+
    pair(field('range_cache_mib','起播与拖动片段内存（0–16 MiB）',d.range_cache_mib,'number','保留已核实资源真实取流的首段及短小范围，重复请求直接命中。0 关闭。'),
      field('range_cache_seconds','片段时效（15–900 秒）',d.range_cache_seconds,'number')),
    f=>api('playback/relay','PUT',{local_enabled:f.has('local_enabled'),max_transfers:Number(f.get('max_transfers')),seek_wait_seconds:Number(f.get('seek_wait_seconds')),limit_kib:Math.round(Number(f.get('limit_mbps'))*1000000/8192),
      range_cache_mib:Number(f.get('range_cache_mib')),range_cache_seconds:Number(f.get('range_cache_seconds')),native_cdn_auto:f.has('native_cdn_auto')}));
}
if(a==='playback-startup'){
  const [p,lines]=await Promise.all([api('playback/startup'),api('playback/lines')]);
  return modal('起播与默认线路',select('default_line','只填主播放域名时走这条线路',[['','自动选择（应用已开启的全局地区规则）'],...lines.items.filter(x=>x.enabled).map(x=>[x.key,x.name])],p.default_line)+
    field('warm_links','播放时提前解析网盘链接',p.warm_links,'checkbox','按当前会话上一次实际取流的客户端标识预热。新会话由第一次正式取流签发。')+
    field('warm_on_details','打开单集或影片详情时预热线路',p.warm_on_details,'checkbox','提前解析直链或代理地址；网盘正在播放时跳过。')+
    field('warm_seconds','预热最长等待（2–12 秒）',p.warm_seconds,'number')+
    field('sichuan_signing','四川规则命中 302 时优先本地取链',p.sichuan_signing,'checkbox','同一四川 IPv4 出口才启用。节点失败时由 RN 取链，视频仍走 302。')+
    field('sichuan_signing_proxy','Lite 可访问的私网取链地址',p.sichuan_signing_proxy,'text','填写四川取链程序的私网 HTTP 地址。')+
    field('sichuan_signing_ip','四川节点和播放器共享的公网 IPv4',p.sichuan_signing_ip,'text','公网地址变化或改用其他网络时，继续使用 RN 取链。'),
    f=>api('playback/startup','PUT',{default_line:f.get('default_line'),warm_links:f.has('warm_links'),warm_on_details:f.has('warm_on_details'),warm_seconds:Number(f.get('warm_seconds')),
      sichuan_signing:f.has('sichuan_signing'),sichuan_signing_proxy:String(f.get('sichuan_signing_proxy')||'').trim(),sichuan_signing_ip:String(f.get('sichuan_signing_ip')||'').trim()}));
}
if(a==='playback-similar-items'){
  const settings=await api('playback/startup');
  return modal('详情页类似作品',field('enabled','显示类似作品',settings.similar_items_enabled,'checkbox','应用到所有播放线路。'),
    f=>api('playback/similar-items','PUT',{enabled:f.has('enabled')}));
}
if(a==='replica-policy'){
  const [replicas,connections]=await Promise.all([api('replicas'),api('connectors')]);
  const p=replicas.policy;
  const drives=connections.items.filter(x=>x.kind==='openlist'&&x.enabled&&!x.config.playback_helper_for);
  const flags={dynamic_enabled:'播放槽位紧张时准备副本',warm_on_play:'只有一盘可播时提前准备副本',hot_pool_enabled:'滚动保留热播副本',baseline_enabled:'低频准备基础覆盖',auto_targets:'自动选择目标网盘',allow_server_copy:'允许服务器中转跨盘复制'};
  const numbers={pressure_ratio:'开始分流的槽位使用率（0.25–1）',spillover_wait_seconds:'播放等待副本的最长秒数',max_replicas:'每个版本最多盘数',
    min_free_gb:'目标网盘保底空间（GiB）',mirror_budget_gb:'每个目标盘副本预算（GiB）',daily_budget_gb:'每日复制预算（GiB）',
    hot_retention_days:'热播副本保留天数',cold_retention_days:'普通副本保留天数',hot_pool_limit:'热播作品上限',hot_pool_budget_gb:'热播池容量（GiB）'};
  return modal('播放副本策略',Object.entries(flags).map(([key,label])=>field(key,label,p[key],'checkbox')).join('')+
    Object.entries(numbers).map(([key,label])=>key==='pressure_ratio'?field(key,label,p[key]):field(key,label,p[key],'number')).join('')+
    box('手动指定可接收副本的网盘',drives.map(x=>field('target_accounts',x.name,p.target_accounts.includes(x.id),'checkbox')).join('')||'<p class="muted">没有可选择的网盘。</p>'),
    f=>api('gateway/policy','PUT',{...p,...Object.fromEntries(Object.keys(flags).map(key=>[key,f.has(key)])),
      ...Object.fromEntries(Object.keys(numbers).map(key=>[key,Number(f.get(key))])),target_accounts:f.getAll('target_accounts')}));
}
if(a==='playback-visibility'||a==='playback-external'){
  const [d,members]=await Promise.all([api('lite/playback-entrances'),api('playback/entrance-members')]);
  const row=d.items.find(x=>x.id===id);
  if(id&&!row)throw Error('此播放地址已移除，请刷新列表。');
  if(a==='playback-visibility'){
    const named=row.kind==='line';
    const external=row.kind==='external';
    const endpoint=external?'external/'+encodeURIComponent(id.slice(9))+'/visibility':named?'line/'+id.split(':').slice(1).map(encodeURIComponent).join('/'):'domain/'+encodeURIComponent(id.slice(5));
    return modal(external?'设置外部反代的可见范围':named?'设置此规则地址的可见范围':'设置此域名的可见范围',
      `<p class="playback-url">${esc(row.url)}</p>`+visibilityFields(row.visibility,members,named?Boolean(row.inherits_visibility):null),
      f=>api('playback/entrances/'+endpoint,'PUT',f.get('visibility_mode')==='inherit'?null:readVisibility(f)));
  }
  return modal(row?'编辑外部反代线路':'添加外部反代线路',
    field('name','线路名称',row?.name||'')+field('url','客户端 HTTPS 地址',row?.url||'','url')+
    field('probe_path','检测路径',row?.probe_path||'','text','留空使用标准 Emby 检测路径。自定义反代前缀时可填写对应路径。')+
    visibilityFields(row?.visibility,members),f=>api('playback/entrances/external','PUT',{
      id:row?row.id.slice(9):null,name:f.get('name'),url:f.get('url'),probe_path:f.get('probe_path').trim(),visibility:readVisibility(f)
    }));
}
if(a==='playback-external-remove')return modal('移除此播放地址','<p>从后台和家庭用户的线路列表移除此地址。</p>',
  ()=>api('playback/entrances/external/'+encodeURIComponent(id.slice(9)),'DELETE'));
if(a==='playback-cloudflare'){
  const value=await api('playback/cloudflare');
  const summary=table(['播放域名','Cloudflare 规则','上次验证'],value.hosts.map(host=>{
    const check=value.checks?.[host];
    return [esc(host),check?.configured?(check.last?'已确认旁路':'已找到旁路，规则后仍有其他规则'):check?.checked_at?'未找到对应旁路规则':'尚未通过 Cloudflare API 检查',date(check?.checked_at*1000)];
  }));
  return modal('Cloudflare 播放缓存','<p class="notice">源站已禁止缓存播放响应。Cloudflare 规则可进一步确保 HEAD 和 Range 直接传到源站。</p>'+(value.hosts.length?
    summary+'<p class="muted">令牌仅用于本次验证或保存。也可直接在 Cloudflare 控制台管理规则。</p>'+
    select('host','播放域名',value.hosts.map(x=>[x,x]),value.hosts[0])+
    field('zone_id','Cloudflare 区域 ID','','text','在对应网站的 Cloudflare 概览中查看。')+
    field('token','区域 Cache Rules 编辑令牌','','password')+
    select('operation','操作',[['check','检查现有规则'],['apply','保存缓存旁路']],'check'):
    '<p>请先在「域名与维护」配置播放域名。</p>'),value.hosts.length?async f=>{
      const result=await api('playback/cloudflare/'+f.get('operation'),'POST',{host:f.get('host'),zone_id:f.get('zone_id').trim(),token:f.get('token').trim()});
      toast(result.configured?(result.last?'播放域名已启用缓存旁路':'已找到旁路规则，仍有更靠后的规则'):'尚未设置 Lite 播放缓存旁路');
      setTimeout(()=>action('playback-cloudflare').catch(error=>toast(error.message)),0);
      return {silent:true};
    }:undefined,{label:'执行检查或保存',pending:'正在查询 Cloudflare 规则，请稍候。'});
}
if(a==='address-policy'){
  const lines=await api('playback/lines');
  if(!validHost(id)||!Object.hasOwn(lines.address_policies||{},id))throw Error('该播放域名已变更，请刷新后重试。');
  const mode=lines.address_policies[id];
  return modal('播放域名的 IP 连接',`<p class="playback-url">${esc(id)}</p>`+
    select('address_policy','允许的客户端网络',Object.entries(addressLabels),mode)+
    `<p class="notice" id="address-policy-help" role="status">${esc(addressHelp(mode))}</p>`+
    '<p class="muted">适用于这个域名的全部播放线路，按服务端识别的客户端地址判断。此设置不会修改 DNS，也不改变 302 后播放器到网盘的连接。</p>',
    f=>api('playback/address-policy/'+encodeURIComponent(id),'PUT',{mode:f.get('address_policy')}));
}
if(a==='drive-capacity'){
  const panel=$('#playback-capacity');
  const x=panel?.snapshot?.accounts.find(x=>x.id===id);
  if(!x||panel.dataset.state!=='live')throw Error('请等同播状态更新后再调整。');
  return modal('调整单盘同播上限',
    `<h3 class="limit-drive-name">${esc(x.name)}</h3><p class="muted" data-limit-usage="${esc(id)}">${esc(limitUsage(x))}</p>`+
    `<label>同时播放上限（1–${esc(x.total)}）<input name="limit" type="number" inputmode="numeric" min="1" max="${esc(x.total)}" step="1" value="${esc(x.limit)}" required>
      <small class="field-help">302 和代理共同计数。扣除预留后，本盘可供播放和后台共享 ${esc(x.total)} 路。</small></label>`+
    '<p class="notice">保存后立即限制新起播。若将上限调至当前占用以下，已开始的播放可继续，等空位释放后再接收新会话。</p>'+
    '<p class="muted">需要更高上限或调整代理连接数，请前往网盘设置。</p>'+btn('网盘设置','gateway',id),
    async f=>{
      const limit=Number(f.get('limit'));
      if(!Number.isInteger(limit)||limit<1||limit>x.total)throw Error('请输入 1 到 '+x.total+' 之间的整数。');
      const saved=await api('playback/capacity/'+encodeURIComponent(id),'PUT',{limit});
      return {message:x.name+' 的同播上限已更新为 '+saved.limit+' 路'};
    },{label:'保存上限',pending:'正在更新单盘同播上限…'});
}
if(a==='gateway'){
  gatewayRows=(await api('connectors')).items.filter(x=>x.kind==='openlist'&&!x.config.playback_helper_for);
  const selected=id?gatewayRows.find(x=>x.id===id):gatewayRows[0];
  if(!selected)throw Error('网盘已移除或由主账号管理，请刷新后选择主网盘。');
  return modal('网盘播放与并发',select('gateway_id','网盘',gatewayRows.map(x=>[x.id,x.name]),selected.id)+
    '<div id="drive-play-settings">'+driveSettings(selected.config)+'</div>',f=>{
      const current=gatewayRows.find(x=>x.id===f.get('gateway_id'))?.config||{};
      const room=Number(f.get('max_concurrent'))-(current.play_reserved_slots??0);
      for(const k of ['max_concurrent','playback_limit','background_limit','probe_limit','relay_max_transfers','max_starts','window_seconds','link_ttl']){
        if(!f.get(k)||!Number.isInteger(Number(f.get(k))))throw Error('名额、上限和时间请填整数。');
      }
      if(room<1||Number(f.get('max_concurrent'))>100)throw Error('总名额需大于预留数量且不超过 100。');
      if(['playback_limit','background_limit'].some(k=>Number(f.get(k))<1||Number(f.get(k))>room))throw Error('同播上限和后台上限应在 1 到 '+room+' 之间。');
      if(Number(f.get('probe_limit'))<0||Number(f.get('probe_limit'))>Math.min(2,Number(f.get('background_limit'))))throw Error('探测上限应在 0 到 2 之间，且不超过后台上限。');
      if(Number(f.get('relay_max_transfers'))<0||Number(f.get('relay_max_transfers'))>64)throw Error('单盘代理连接上限应在 0 到 64 之间。');
      if(Number(f.get('max_starts'))<1||Number(f.get('max_starts'))>1000)throw Error('起播次数上限应在 1 到 1000 之间。');
      if(Number(f.get('window_seconds'))<10||Number(f.get('window_seconds'))>3600)throw Error('起播计数周期应在 10 到 3600 秒之间。');
      if(Number(f.get('link_ttl'))<5||Number(f.get('link_ttl'))>600)throw Error('网盘链接缓存时间应在 5 到 600 秒之间。');
      return api('gateway/accounts/'+f.get('gateway_id'),'PUT',{
        ...Object.fromEntries(['max_concurrent','playback_limit','background_limit','probe_limit','relay_max_transfers','max_starts','window_seconds','link_ttl'].map(k=>[k,Number(f.get(k))])),
        reserved_slots:current.play_reserved_slots??0,background_reserved_slots:current.background_reserved_slots??1,
        mirror_trigger:current.mirror_trigger??0,weight:current.weight??1,native_id_links:current.driver==='115 Cloud'?f.has('native_id_links'):null,
        relay_limit_kib:Math.round(Number(f.get('relay_limit_mbps'))*1000000/8192),delivery_mode:f.get('delivery_mode')});
    });
}
if(a==='playback-line'){
  const [lines,connections,regions]=await Promise.all([api('playback/lines'),api('connectors'),api('playback/regions')]);
  const main=id==='@main';
  const host=!main&&id.startsWith('@')?id.slice(1):'';
  const bare=main||Boolean(host);
  if(host&&!Object.hasOwn(lines.domain_defaults||{},host))throw Error('此独立播放域名已移除，请刷新列表。');
  const override=main?lines.primary:lines.domain_defaults?.[host];
  const row=(bare?override:lines.items.find(x=>x.key===id))||{};
  const drives=connections.items.filter(x=>x.kind==='openlist'&&!x.config.playback_helper_for);
  return modal(main?'主播放域名规则':host?'编辑 '+host+' 的无后缀规则':id?'编辑播放线路':'新建播放线路',
    (bare?field('inherit_primary','沿用默认入口设置',!override,'checkbox','取消勾选后可配置无后缀地址。带后缀的线路使用各自的规则。'):field('name','显示名称',row.name||'','text','例如 家庭直连、服务器代理'))+
    (id?'':field('key','线路标识','','text','使用小写英文字母开头，可包含数字和连字符，例如 home-direct'))+
    select('mode','取源方式',Object.entries(lineModes),row.mode||'auto')+
    field('regional','自动线路使用地区规则',row.regional,'checkbox','仅自动选择可启用。其他地区与无法识别的 IP 走代理。')+
    '<div data-line-regional>'+
    field('regional_direct_only','选定省份仅使用 302',row.regional_direct_only,'checkbox','开启后，选定省份遇到直链不可用会提示切换线路。')+
    select('regional_source','省份名单来源',[['global','继承全局地区规则'],['line','此线路独立多选']],Array.isArray(row.provinces)?'line':'global')+
    '<div data-line-provinces>'+box('此线路允许直连的省份','<p class="muted">可随时勾选或取消。全部取消时，此线路只走代理。</p>'+provinceChoices(regions.provinces,row.provinces??regions.settings.provinces))+'</div></div>'+
    box('可用网盘',field('all_accounts','使用全部符合条件的网盘',!driveIds(row).length,'checkbox','包含以后添加且支持本线路的网盘。')+
      '<div data-line-accounts>'+choiceBoxes('connector_ids',drives.map(x=>[x.id,x.name+(x.enabled?'':' · 已停用')]),driveIds(row))+'</div>')+
    (bare?'':field('enabled','启用线路',row.enabled??true,'checkbox')),f=>{
      const key=id||f.get('key').trim().toLowerCase();
      const regional=f.has('regional')&&f.get('mode')==='auto';
      if(bare&&f.has('inherit_primary'))return api('playback/default-line'+(host?'/'+encodeURIComponent(host):''),'PUT',null);
      const connector_ids=f.has('all_accounts')?[]:f.getAll('connector_ids');
      if(!f.has('all_accounts')&&!connector_ids.length)throw Error('请选择至少一个网盘，或开启使用全部网盘。');
      const value={key:main?'primary-domain':host?'domain-default':key,name:main?'主播放域名':host||f.get('name'),mode:f.get('mode'),regional,
        regional_direct_only:regional&&f.has('regional_direct_only'),provinces:regional&&f.get('regional_source')==='line'?f.getAll('provinces'):null,
        connector_ids,enabled:bare||f.has('enabled')};
      return bare?api('playback/default-line'+(host?'/'+encodeURIComponent(host):''),'PUT',value):api('playback/lines/'+encodeURIComponent(key),'PUT',value);
    });
}
if(a==='copy-playback-line'){
  await navigator.clipboard.writeText(id);
  toast('已复制客户端地址');
  return;
}
if(a==='playback-regions'){
  const d=await api('playback/regions'),p=d.settings;
  return modal('播放地区规则',field('enabled','开启地区分流',p.enabled,'checkbox')+
    field('auto_update','自动检查离线 IP 数据',p.auto_update,'checkbox','每 30 天向上游检查一次；下载或校验失败时沿用当前数据。')+
    field('apply_to_default','同时用于默认播放入口',p.apply_to_default,'checkbox','开启后默认入口也只允许选中的省份走 302')+
    '<p class="muted">全局名单适用于选择「继承全局」的地区线路。勾选的省份可用 302，其他地区走代理。全不选时，采用该名单的入口只走代理。</p>'+
    box('允许直连的省份',provinceChoices(d.provinces,p.provinces)),
    f=>api('playback/regions','PUT',{enabled:f.has('enabled'),apply_to_default:f.has('apply_to_default'),auto_update:f.has('auto_update'),provinces:f.getAll('provinces')}));
}
if(a==='playback-region-update')return api('playback/regions/update','POST',{});
if(a==='remove-line')return modal('移除这条播放线路','<p>使用这条地址的客户端需要切换到其他线路。</p>',()=>api('playback/lines/'+encodeURIComponent(id),'DELETE'));

if(a==='user')return modal('家庭求片账号',(id?'<p>账号 '+esc(id)+'</p>':field('username','账号'))+field('password','新密码（至少12位）','','password',id?'留空保留原密码':'新账号必填')+field('enabled','启用账号',windowItems.find(x=>x.username===id)?.enabled??true,'checkbox'),f=>api('lite/users','PUT',{username:id||f.get('username'),password:f.get('password'),enabled:f.has('enabled')}));
if(['recovery-view','recovery-rotate','recovery-custom'].includes(a)){
  const operation=a==='recovery-view'?'view':'rotate';
  const custom=a==='recovery-custom';
  const rules='20–64 位，仅限英文字母、数字和 _ - .。大写、小写、数字、符号至少选用三类，且须与账号密码不同。';
  return modal(operation==='view'?'查看恢复码':custom?'设定自己的恢复码':'生成新的恢复码',field('password','当前账号密码','','password')+(me.role==='admin'?field('otp','动态验证码（已启用时）'):'')+(custom?field('custom_code','自定义恢复码','','password',rules):'')+(operation==='rotate'?'<p class="muted">更新成功后，之前的恢复码将失效。</p>':''),f=>{
    if(custom&&!f.get('custom_code'))throw Error('请输入自定义恢复码');
    return api('lite/account-recovery/'+operation,'POST',Object.fromEntries(f.entries()));
  });
}
if(a==='member-password-view')return modal('查看我的密码',field('password','当前账号密码','','password'),f=>api('lite/member-password/view','POST',{password:f.get('password')}));
if(a==='member-password-storage')return modal(id==='remove'?'停止保存密码':'加密保存当前密码',field('password','当前账号密码','','password'),f=>api('lite/member-password/storage?save='+(id==='keep'),'POST',{password:f.get('password')}));
if(a==='member-password-change')return modal('修改我的密码',field('password','当前账号密码','','password')+field('new_password','新密码（至少 12 位）','','password')+field('confirm_password','再次输入新密码','','password')+field('save_password','加密保存，方便本人以后查看',id==='saved','checkbox'),f=>{
  if(f.get('new_password')!==f.get('confirm_password'))throw Error('两次输入的新密码不一致');
  return api('lite/member-password','PUT',{password:f.get('password'),new_password:f.get('new_password'),save_password:f.has('save_password')});
});
if(a==='password'){
  const d=await api('security'),sync=d.emby_password_sync;
  return modal('修改管理员密码',
    (sync?.enabled?'<p class="notice">'+(sync.pending?'上一次同步待确认，请使用相同的新密码重试。':'新密码也会更新到 rn-media-admin，并验证 Emby 登录。')+'</p>':'')+
    field('username','账号',d.username)+field('password','当前密码','','password')+
    field('new_password','新密码（至少 12 位）','','password')+
    (d.totp_enabled?field('otp','当前动态验证码'):''),f=>api('security/account','PUT',Object.fromEntries(f.entries())),
    {pending:'正在更新密码并核对登录…'});
}
if(a==='emby-admin-sync'){
  const d=await api('security'),sync=d.emby_password_sync;
  return modal('Emby 管理员密码同步',
    field('enabled','同步到 rn-media-admin',sync?.enabled,'checkbox','开启时会验证两个账号当前密码一致。使用恢复码重置 Lite 密码后，同步自动关闭。')+
    field('password','Lite 当前管理员密码','','password')+
    (d.totp_enabled?field('otp','当前动态验证码'):''),
    f=>api('security/emby-admin-sync','PUT',{enabled:f.has('enabled'),password:f.get('password'),otp:f.get('otp')||''}));
}
if(a==='totp')return modal('准备动态验证码',field('password','当前密码','','password'),async f=>{const d=await api('security/totp/prepare','POST',{password:f.get('password')});setTimeout(()=>modal('绑定验证器',detail(d)+field('password','当前密码','','password')+field('otp','验证器中的验证码'),f=>api('security/totp/enable','POST',{password:f.get('password'),otp:f.get('otp')})),0)});
if(a==='emby-native-admin')return modal('维护 Emby 原生管理员','<p>请使用 SSH 隧道打开 Emby 原生管理台。进入「设置 → 用户」，选择原生管理员，在「个人资料」修改名称，在「密码」修改密码。</p><p>若按 Lite 的默认端口映射，可在本机打开 <a href="http://127.0.0.1:13296/web/index.html" target="_blank" rel="noopener noreferrer">Emby 原生管理台</a>。</p>');
if(a==='emby-user'){
  const [d,libraries]=await Promise.all([api('lite/emby/users'),api('libraries')]);
  const x=d.items.find(x=>x.id===id)||{enabled:true,libraries:[]};
  const known=choiceBoxes('libraries',libraries.emby.map(lib=>[lib.id,lib.name+(lib.dedicated?' · 专属库':'')]),x.libraries);
  return modal('共享家庭账号',field('name','账号名称',x.name||'')+field('password','新密码（至少12位）','','password',id==='new'?'用于 Lite 后台和 Emby 播放':'留空保留现有账号密码。')+
    field('show_household_password','显示本次输入的密码',false,'checkbox')+
    field('store_password','加密保存密码，允许管理员日后查看',x.password_saved||false,'checkbox','只可保存本次设置的密码。取消勾选会清除已保存副本。')+
    field('device_limit','同时播放设备上限',x.device_limit??0,'number','0 表示不限，范围 0–30')+field('enabled','启用账号',x.enabled,'checkbox')+
    box('媒体库权限',field('all_libraries','允许全部媒体库',x.all_libraries,'checkbox','包含专属库及今后新增的媒体库。仅允许部分库时请关闭。')+known),
    f=>api('lite/emby/users/'+id,'PUT',{name:f.get('name'),password:f.get('password'),store_password:f.has('store_password'),device_limit:Number(f.get('device_limit')),enabled:f.has('enabled'),all_libraries:f.has('all_libraries'),libraries:f.getAll('libraries')}));
}
if(a==='emby-user-password')return modal('验证管理员身份',field('password','当前管理员密码','','password')+field('otp','动态验证码（已启用时）'),
  async f=>({family_password:(await api('lite/emby/users/'+id+'/password','POST',Object.fromEntries(f.entries()))).password}));
if(a==='emby-user-delete'){
  const d=await api('lite/emby/users'),x=d.items.find(user=>user.id===id);
  if(!x||x.administrator)throw Error('家庭账号不存在，或原生管理员不能删除。');
  return modal('删除共享家庭账号','<p class="notice">账号从 Emby 删除，后台和播放会话退出。历史求片记录保留。</p><p>'+esc(x.name)+'</p>'+
    field('confirm_name','输入完整账号名确认'),f=>api('lite/emby/users/'+id+'/delete','POST',{name:f.get('confirm_name')}));
}
if(a==='server-policy')return modal('关闭服务器转码与 remux',field('password','当前 Lite 管理员密码','','password')+'<p>将策略应用到现有 Emby 用户；新增用户后请再次应用。硬件编码保持关闭。</p>',f=>api('playback/server','PUT',{password:f.get('password'),video:false,audio:false,remux:false,hardware:false}));
if(a==='resource-budget'){
  const b=(await api('lite/status')).resource_budget;
  if(!b?.shared_ready)throw Error('请等待本机管理服务上报资源');
  return modal('调整共享资源预算',pair(field('memory_mib','内存上限（MiB）',Math.round(b.memory_limit_bytes/1048576),'number'),field('cpus','CPU 上限（核）',b.cpus,'number'))+
    '<p class="notice">实时应用，无需重启。系统会在内存不足时拒绝上调，也会拒绝低于当前工作集的危险限额。</p>',f=>
    api('system/action','POST',{action:'resources_set',body:{memory_mib:Number(f.get('memory_mib')),cpus:Number(f.get('cpus'))}}));
}
if(a==='domain'){
  const [h,lines]=await Promise.all([api('system/status'),api('playback/lines')]),d=h.domain||{};
  domainLines=lines.items.filter(x=>x.enabled).map(x=>[x.key,x.name]);
  const live=certRows(h);
  const summary=live.length?'<div class="certificate-summary">'+live.map(x=>'<small>'+esc(x.domain)+' · 到期 '+esc(expiry(x))+'</small>').join('')+'</div>':'';
  return modal('后台与播放域名',field('domain','管理后台域名',d.domain)+field('playback','主播放域名',d.playback)+
    box('独立播放域名','<p class="muted">各域名可独立绑定线路。橙云和仅 DNS 需分别在 Cloudflare 的 DNS 记录中设置，并可通过「验证 HTTPS」确认实际连接方式。</p><div id="domain-aliases">'+(d.playback_aliases||[]).map(aliasFields).join('')+'</div>'+btn('添加播放域名','domain-alias-add'))+
    select('cert_method','证书申请与验证方式',[['managed_http','Lite 托管 · HTTP 验证（需要空闲 80/443）'],['cloudflare_dns','Cloudflare DNS 验证 · Certbot 与现有反代'],['external','现有反向代理 · 自行管理证书']],d.cert_method||(h.dns_certificate?.configured?'cloudflare_dns':d.mode==='external'?'external':'managed_http'))+
    field('email','证书通知邮箱',d.email||'','email')+summary+
    (h.dns_certificate?.available?btn('Cloudflare DNS 签发 / 续期','cloudflare-certificate'):'')+
    '<p class="muted">绑定独立线路后，客户端可直接填该域名。现有反代模式需在反代中添加该域名并加载对应证书。</p>',f=>{
      const names=f.getAll('alias_host'),keys=f.getAll('alias_line'),cert_method=f.get('cert_method');
      const playback_aliases=names.map((host,i)=>({host:host.trim().toLowerCase(),line:keys[i]})).filter(x=>x.host);
      return api('system/action','POST',{action:'domain_apply',body:{domain:f.get('domain'),playback:f.get('playback'),playback_aliases,mode:cert_method==='managed_http'?'managed':'external',cert_method,email:f.get('email')}});
    });
}
if(a==='domain-alias-add'){
  const holder=$('#domain-aliases');
  if(holder.children.length>=8)throw Error('最多设置 8 个备用播放域名');
  holder.insertAdjacentHTML('beforeend',aliasFields());holder.lastElementChild.querySelector('input').focus();
}
if(a==='domain-test'){
  const d=await api('system/domain-check');
  return modal('公网 HTTPS 验证','<p class="muted">这里检测服务器到域名的连接。请在播放设备上使用「检测线路」核对设备实际使用的网络。</p>'+
    table(['入口','域名','连接方式','公网证书到期','结果'],d.items.map(x=>[x.role==='admin'?'管理后台':'播放',esc(x.domain)+
      (x.role==='playback'&&addressLabels[x.address_policy]?'<br><small>'+esc(addressLabels[x.address_policy])+'</small>':''),
    x.connection==='cloudflare'?'Cloudflare 橙云'+(x.edge_location?' · '+esc(x.edge_location):'')+(x.http3_advertised?' · 提供 HTTP/3':''):x.connection==='origin'?'直达反代':'未验证',
    x.expires_epoch?esc(expiry(x)):'—',esc(x.message)])));
}
if(a==='cloudflare-certificate'){
  const d=await api('system/status');
  const operations=[['test','测试 DNS 签发'],['apply',d.dns_certificate?.lineage?'改用 DNS 验证并保存续期':'申请证书']];
  if(d.dns_certificate?.configured||Object.values(d.dns_certificate?.aliases||{}).some(x=>x.configured))operations.push(['renew','按续期窗口检查并续签']);
  return modal('Cloudflare DNS 证书',select('operation','操作',operations,'test')+
    select('host','证书域名',[['','后台及主播放域名'],...(d.domain?.playback_aliases||[]).map(x=>[x.host,x.host])],'')+
    field('token','限当前区域的 Cloudflare API Token','','password','测试可使用临时令牌。已保存时留空沿用。')+
    field('email','首次签发的联系邮箱',d.domain?.email||'','email')+
    (certRows(d).length?list(certRows(d).map(x=>[x.domain,expiry(x)])):'')+
    '<p>DNS 验证只创建并清理 ACME TXT 记录。Certbot 处理验证和续期，现有反代继续使用自身配置。</p>',
    f=>api('system/action','POST',{action:'certificate_cloudflare',body:{operation:f.get('operation'),host:f.get('host'),token:f.get('token'),email:f.get('email')}}));
}
if(a==='browser-on'||a==='browser-off'){
  const enabled=a==='browser-on';
  return modal(enabled?'开启癫影浏览器':'关闭癫影浏览器',enabled?'<p>开启后采集时才启动 Chromium。</p>':'<p>停止接收新采集。若当前有任务，正常收尾后停止，最长约 90 秒。</p>',()=>api('system/action','POST',{action:'browser_set',body:{enabled}}));
}
if(a==='backup-policy'){
  const d=await api('system/status');
  return modal('备份设置',select('scope','备份范围',Object.entries(backupModes),backupScope(d.backup_policy))+
    '<p class="muted">仅数据库适合同一数据盘恢复。只备份 Lite 数据库、实例解密密钥和少量恢复配置，可在播放期间创建。STRM、NFO、字幕、资料文本、封面和 Emby 原生观看记录保留在当前数据盘。换盘恢复这些内容需使用核心资料或完整备份。</p>'+
    '<p class="muted">核心资料省略封面，完整备份同时保留封面和原生资料。选择从下一次备份开始生效。</p>',
    f=>api('system/action','POST',{action:'backup_policy',body:{scope:f.get('scope')}}));
}
if(['domain-disable','certificate-delete','certificate-renew','backup','check-update'].includes(a))return api('system/action','POST',{action:{'domain-disable':'domain_disable','certificate-delete':'certificate_delete','certificate-renew':'certificate_renew',backup:'backup','check-update':'check'}[a]});
}
document.addEventListener('change',e=>{
  if(e.target.name==='all_libraries'&&e.target.checked){
    document.querySelectorAll('#editor [name=libraries]').forEach(input=>input.checked=true);
  }
  if(e.target.name==='libraries'&&!e.target.checked){
    const all=document.querySelector('#editor [name=all_libraries]');
    if(all)all.checked=false;
  }
  if(['kind','resource_action','source_mode','subscription_mode','follow_schedule','window_end_mode','media_type','mode','regional','regional_source','inherit_primary','show_household_password','all_accounts','visibility_mode'].includes(e.target.name))refreshFields();
  if(e.target.name==='gateway_id'){
    const drive=gatewayRows.find(x=>x.id===e.target.value);
    if(drive)$('#drive-play-settings').innerHTML=driveSettings(drive.config);
  }
  if(e.target.name==='address_policy')$('#address-policy-help').textContent=addressHelp(e.target.value);
  if(e.target.name==='driver'&&$('#driver-fields'))$('#driver-fields').innerHTML=driverFields(e.target.value);
  if(e.target.name==='auth_method'&&$('#auth-fields'))$('#auth-fields').innerHTML=authFields(e.target.value);
});
document.addEventListener('click',async e=>{const b=e.target.closest('[data-action]');if(!b||b.disabled)return;if(b.dataset.action==='domain-alias-remove'){b.closest('.domain-alias').remove();return;}b.disabled=true;
  const pending=setTimeout(()=>b.setAttribute('aria-busy','true'),180);
  try{const d=await action(b.dataset.action,b.dataset.id,b);if(d&&!$('#dialog').open){toast(d.message||'操作已记录');await load()}}catch(err){toast(err.message)}finally{clearTimeout(pending);b.removeAttribute('aria-busy');b.disabled=false}});
$('#login-form').onsubmit=async e=>{e.preventDefault();const b=e.target.querySelector('button');b.disabled=true;try{await api('lite/login','POST',Object.fromEntries(new FormData(e.target)));e.target.elements.password.value='';await boot()}catch(err){$('#login-error').textContent=err.message}finally{b.disabled=false}};
const sessionConnectionPanel=document.createElement('section');
sessionConnectionPanel.className='login-card';
sessionConnectionPanel.hidden=true;
sessionConnectionPanel.setAttribute('aria-labelledby','session-check-title');
sessionConnectionPanel.innerHTML='<h1 id="session-check-title">暂时无法确认登录状态</h1>'+
  '<p>请检查网络，或稍等片刻再试。</p><button type="button" class="primary">重新连接</button>';
$('#login').prepend(sessionConnectionPanel);
sessionConnectionPanel.querySelector('button').onclick=async e=>{
  const button=e.currentTarget;
  button.disabled=true;
  try{if(logoutPending)await signOut();else await boot()}finally{button.disabled=false}
};
$('#recover').onclick=()=>modal('通过一次性恢复码找回',field('username','账号')+field('recovery_code','恢复码','','password')+field('new_password','新密码（至少12位）','','password')+field('otp','动态验证码（管理员已启用时）')+'<p>管理员也可在服务器使用 lite-manager reset-admin 通过本机恢复。</p>',f=>api('lite/recover','POST',Object.fromEntries(f.entries())));
const logoutMarker='jw-logout-pending';
async function signOut(){
  // Never redisplay private content while a failed logout could leave the cookie valid.
  logoutPending=true;
  try{sessionStorage.setItem(logoutMarker,'1')}catch{}
  showLogin();
  $('#login-form').reset();$('#login-form').hidden=true;
  const panel=sessionConnectionPanel, retry=panel.querySelector('button');
  panel.hidden=false;
  $('#session-check-title').textContent='正在退出';
  panel.querySelector('p').textContent='正在结束服务器会话…';
  retry.hidden=true;
  const controller=new AbortController(),timeout=setTimeout(()=>controller.abort(),12000);
  try{
    await api('lite/logout','POST',{},controller.signal);
    try{sessionStorage.removeItem(logoutMarker)}catch{}
    location.reload();
  }catch{
    $('#session-check-title').textContent='退出尚未完成';
    panel.querySelector('p').textContent='本页内容已隐藏，服务器会话可能仍有效。请检查网络后重试退出。';
    retry.textContent='重试退出';retry.hidden=false;
  }finally{clearTimeout(timeout)}
}
$('#logout').onclick=signOut;
function resetPage(){pageNo=1;selectedRows.clear();return load()}
async function batchResult(batch,next,source){
  const result=await api('resources/automation/'+batch+'?page='+next);
  if(!source.isConnected||Boolean(source.closest('#dialog'))!==$('#dialog').open)return;
  const pager=paging({...result,total:result.result_total},batch);
  if(next>pager.max)return batchResult(batch,pager.max,source);
  modal('自动识别与入库结果',list([['处理进度',`${result.cursor}/${result.total}`],['结果数',result.result_total]])+
    table(['文件','结果','说明'],result.items.map(x=>[esc(x.path),esc(processStates[x.state]||x.state),esc(x.reason)]))+pager.html);
}
async function turnPage(button){
  const pager=button.closest('.record-pager');
  if(pager.closest('[aria-busy=true]'))return;
  const input=pager.querySelector('input'),current=Number(pager.dataset.current),max=Number(input.max);
  const jump=button.dataset.action==='jump-page';
  const next=jump?input.valueAsNumber:current+(button.dataset.action==='next-page'?1:-1);
  if(!Number.isSafeInteger(next)||next<1||next>max||(jump&&!/^\d+$/.test(input.value))){
    input.setCustomValidity('请输入 1 至 '+max+' 之间的整数页码');
    input.reportValidity();input.select();return;
  }
  if(next===current)return;
  pager.setAttribute('aria-busy','true');
  try{
    if(pager.dataset.batch)await batchResult(pager.dataset.batch,next,pager);
    else{pageNo=next;await load();}
    const mounted=pager.dataset.batch?$('#dialog[open] .record-pager'):$('#content .record-pager');
    if(mounted&&mounted!==pager&&mounted.dataset.current===String(next)&&mounted.dataset.batch===pager.dataset.batch){
      const title=mounted.closest('dialog,.card')?.querySelector('h2');
      if(title){title.tabIndex=-1;title.focus({preventScroll:true});title.scrollIntoView({block:'start'});}
    }
  }finally{pager.removeAttribute('aria-busy')}
}
document.addEventListener('input',event=>{
  if(event.target.matches('.page-jump input'))event.target.setCustomValidity('');
});
document.addEventListener('keydown',event=>{
  if(event.key!=='Enter'||event.isComposing||!event.target.matches('.page-jump input'))return;
  event.preventDefault();
  event.target.closest('.page-jump').querySelector('button').click();
});
$('#content').addEventListener('change',event=>{
  const input=event.target;
  if(input.matches('[data-row-select]'))selectRows([input],input.checked);
  if(input.matches('[data-select-page]'))selectRows([...$('#content').querySelectorAll('[data-row-select]')],input.checked);
});
function syncFilterButton(){
  $('#clear-filters').hidden=!($('#query').value.trim()||$('#state').value||$('#content').dataset.filtered==='yes');
}
$('#query').oninput=syncFilterButton;
$('#query').addEventListener('search',()=>{
  if(!$('#query').value&&$('#content').dataset.filtered==='yes')void resetPage();
});
$('#clear-filters').onclick=()=>{
  $('#query').value='';$('#state').value='';$('#query').focus();void resetPage();
};
$('#state').onchange=resetPage;
$('#refresh').onclick=async()=>{
  const button=$('#refresh');
  if(button.disabled||!me)return;
  const original=button.innerHTML,view=page;
  button.disabled=true;button.setAttribute('aria-busy','true');button.textContent='刷新中…';
  try{
    const reading=load({manual:true}),revision=loading;
    const ok=await reading;
    if(me&&revision===loading&&view===page&&ok!==undefined){
      toast(ok?pageLabel(view,me.role)+'已刷新 · '+new Date().toLocaleTimeString('zh-CN'):'部分内容暂未更新，请查看本页提示。',ok?2400:6000);
    }
  }finally{button.disabled=false;button.removeAttribute('aria-busy');button.innerHTML=original;}
};
$('.filters').onsubmit=event=>{event.preventDefault();resetPage()};
window.onhashchange=()=>{
  titleController?.abort();archivedList=false;$('#query').value='';pageNo=1;selectedRows.clear();
  if(!me)return;
  if(document.body.classList.contains('nav-open'))setNav(false,false);
  window.scrollTo({top:0,behavior:'instant'});
  void load({navigate:true});
};
let titleController=null;
let queuedTitle='',titleSource='auto',titleKind='all';
const discoveryAvailability=x=>x.available===true?'已入库':x.available===false?'可见库未入库':'馆藏暂未核对';
function showTitleResults(){
  const out=$('#title-results');
  if(!out)return;
  out.innerHTML=titleResults.length?table(['作品','类型','馆藏','操作'],titleResults.map((x,i)=>[
    mediaCell(x,mediaRecord(x.title,x.year?String(x.year):'',(x.original&&x.original!==x.title?`<small class="desktop-detail">${esc(x.original)}</small>`:'')+mobileRecord(esc([x.media_type==='tv'?'剧集':'电影',discoveryAvailability(x)].join(' · ')))),x.poster_path),
    x.media_type==='tv'?'剧集':'电影',discoveryAvailability(x),
    (x.canonical===false?btn('核对影视身份','title-metadata-resolve',String(i)):x.available===true||!x.media_id?'':btn(me.role==='admin'?'提交入库任务':'填写求片','title-request',String(i))+
      (me.role==='admin'?btn('查下载源','title-download-sources',String(i)):''))+btn('详情','title-result-detail',String(i))
  ]),{compact:true,mobileHidden:[1,2]}):'<p class="muted">未找到匹配的作品。</p>';
}
function syncTitleForm(){
  const form=$('#title-discovery');
  form.elements.q.value=titleQuery;
  form.elements.kind.value=titleKind;
  refreshMetadataSource(form);
  form.elements.lookup_source.value=titleSource;
}
async function findTitles(q,kind='all',source='auto'){
  const node=$('#title-search-status'),out=$('#title-results');
  if(!node||!out||!q)return;
  titleController?.abort();
  const controller=titleController=new AbortController();
  titleQuery=q;titleKind=kind;titleSource=source;titleResults=[];
  syncTitleForm();
  node.textContent='正在查询媒体库与资料源…';out.replaceChildren();
  try{
    const d=await api('lite/discovery?'+new URLSearchParams({q,kind,source}),'GET',undefined,controller.signal);
    if(controller.signal.aborted||node!==$('#title-search-status')||q!==titleQuery||kind!==titleKind||source!==titleSource)return;
    titleResults=d.items;
    node.textContent=d.catalog_partial?'部分资料源暂时不可用，已显示查到的结果。':'';
    showTitleResults();
    return !d.catalog_partial;
  }catch(error){if(!controller.signal.aborted&&node===$('#title-search-status'))node.textContent=error.message;return false;}
}
$('#content').addEventListener('submit',event=>{
  if(event.target.id!=='title-discovery')return;
  event.preventDefault();
  const f=new FormData(event.target);
  void findTitles(f.get('q').trim(),f.get('kind'),f.get('lookup_source'));
});
document.addEventListener('change',event=>{
  if(event.target.name==='kind')refreshMetadataSource(event.target.form);
});
$('#global-search')?.addEventListener('submit',event=>{
  event.preventDefault();
  const title=new FormData(event.target).get('title').trim();
  if(!title)return;
  if(page==='search'&&$('#title-discovery')){
    void findTitles(title);
  }else{
    queuedTitle=title;
    if(page!=='search')location.hash='search';
    else if(!$('#content').hasAttribute('aria-busy'))void load();
  }
});
setInterval(async()=>{
  if(familyPoll||document.hidden||!me||$('#shell').hidden||$('#dialog').open||$('#content').hasAttribute('aria-busy')||$('.record-pager:focus-within'))return;
  if((['overview','gateway'].includes(page)&&me.role!=='admin')||page==='requests'){
    familyPoll=true;
    try{await load({passive:true})}finally{familyPoll=false;}
  }
},10000);
const defaultBrand={name:'见微 · 媒体管家 Lite',icon_url:'/static/jianwei-icon.svg',custom_icon:false};
let branding=defaultBrand;
function applyBranding(value){
  const standard=value.name===defaultBrand.name;
  branding=value;
  document.title=value.name;
  $('#brand-footer').textContent=value.name;
  $('#home-link').title=value.name;
  $('#home-link').setAttribute('aria-label',value.name);
  for(const name of document.querySelectorAll('[data-brand-name]')){
    name.textContent=standard?'见微':value.name;
    name.nextElementSibling.hidden=!standard;
  }
  for(const icon of document.querySelectorAll('img.brand-mark'))icon.src=value.icon_url;
  for(const link of document.querySelectorAll('link[rel=icon],link[rel=apple-touch-icon]'))link.href=value.icon_url;
}
async function saveBrand(emby,state,patch){
  if(emby)return api('lite/branding/emby','PUT',{revision:state.revision,...patch});
  applyBranding(await api('lite/branding','PUT',patch));
}
function editBrandName(state,emby){
  const label=emby?'Emby 服务器名称':'后台名称';
  modal('修改'+label,'<label>'+label+'<input name="display_name" maxlength="40" value="'+esc(state.name)+'" required></label>'+
    (emby?'<p class="muted">将直接保存到当前启用的 Emby 服务器。不会修改 Lite 名称、地址或连接备注。</p>':
      '<button type="button" id="brand-reset-name">填入默认名称</button><p class="muted">所有人都能在登录前看到此名称，请勿使用私人信息。</p>'),
    form=>saveBrand(emby,state,{name:form.get('display_name')}),{label:emby?'保存到 Emby':'保存'});
  if(!emby)$('#brand-reset-name').onclick=()=>$('#editor [name=display_name]').value=defaultBrand.name;
}
async function brandPng(file){
  let source;
  if(typeof file==='string'){
    source=new Image();
    source.src=file;
    await source.decode();
  }else{
    if(!file?.size||file.size>5*1024*1024||!['image/png','image/jpeg','image/webp'].includes(file.type)){
      throw Error('请选择 5 MB 以内的 PNG、JPEG 或 WebP 图片。');
    }
    try{source=await createImageBitmap(file)}catch{throw Error('无法读取图片，请换一张再试。')}
  }
  try{
    const w=source.naturalWidth||source.width,h=source.naturalHeight||source.height;
    if(!w||!h||Math.max(w,h)>4096)throw Error('图片长宽请控制在 4096 像素以内。');
    const canvas=document.createElement('canvas');
    canvas.width=canvas.height=128;
    const scale=128/Math.max(w,h);
    canvas.getContext('2d').drawImage(source,(128-w*scale)/2,(128-h*scale)/2,w*scale,h*scale);
    return canvas.toDataURL('image/png').split(',')[1];
  }finally{source.close?.()}
}
function editBrandIcon(state,emby){
  const editable=!emby||state.can_write;
  const reset=emby?state.icon_url:state.custom_icon;
  const preview=state.icon_url||'';
  const help=emby?'只更新自托管 Emby 网页的顶部与侧栏标志，效果取决于版本和主题。保留其他自定义样式。不会更改浏览器标签图标、手机或电视 App 图标。':
    '登录页、导航和浏览器标签都会更新。图标在登录前公开可见。';
  let encoded,loadingImage=false;
  modal(emby?'更换 Emby 网页图标':'更换后台图标','<p class="muted">'+help+'</p>'+
    '<div class="brand-preview"><img id="brand-preview" alt="图标预览" '+(preview?'src="'+esc(preview)+'"':'hidden')+'>'+
    '<span id="brand-preview-status" role="status">'+(preview?'当前图标':'沿用 Emby 原有样式')+'</span></div>'+
    '<label>选择图片<input type="file" name="brand_icon" accept="image/png,image/jpeg,image/webp">'+
    '<small>PNG、JPEG 或 WebP，限 5 MB。按比例缩放至 128 × 128 像素。</small></label>'+
    (emby?'<button type="button" id="brand-reuse">使用当前后台图标</button>':'')+
    (reset&&editable?'<button type="button" id="brand-reset-icon">'+(emby?'移除 Lite 添加的网页图标':'恢复默认图标')+'</button>':'')+
    (!editable?'<p>未确认服务器支持网页样式写入。可生成样式，在支持自定义 CSS 的 Emby 网页中手动添加。</p>'+
      '<button type="button" id="brand-css">生成 CSS</button><textarea readonly class="brand-css" aria-label="网页图标 CSS" hidden></textarea>':''),
    editable?()=>{
      if(loadingImage||encoded===undefined)throw Error('请先选择图标或恢复默认图标。');
      return saveBrand(emby,state,{icon:encoded});
    }:null,{label:emby?'应用到 Emby':'保存'});
  const image=$('#brand-preview'),status=$('#brand-preview-status'),input=$('[name=brand_icon]');
  const fields=$('#fields'),error=$('#form-error'),output=$('.brand-css');
  async function selectIcon(file){
    if(loadingImage)return;
    loadingImage=true;
    encoded=undefined;
    error.textContent='';
    if(output)output.hidden=true;
    if(typeof file==='string')input.value='';
    fields.inert=true;
    try{
      const png=file===''?'':await brandPng(file);
      if(!image.isConnected)return;
      encoded=png;
      image.hidden=!png&&emby;
      if(!image.hidden)image.src=png?'data:image/png;base64,'+png:defaultBrand.icon_url;
      status.textContent=png?'新图标预览':emby?'将恢复 Emby 原有样式':'将恢复默认图标';
    }catch(err){
      if(image.isConnected){error.textContent=err.message;input.value='';image.hidden=true;status.textContent='请重新选择图片';}
    }finally{
      if(image.isConnected)fields.inert=false;
      loadingImage=false;
    }
  }
  input.onchange=()=>selectIcon(input.files[0]);
  if($('#brand-reuse'))$('#brand-reuse').onclick=()=>selectIcon(branding.icon_url);
  if($('#brand-reset-icon'))$('#brand-reset-icon').onclick=()=>selectIcon('');
  if(output)$('#brand-css').onclick=async event=>{
    const button=event.currentTarget;
    button.disabled=true;
    try{
      if(!encoded)throw Error('请先选择一张图片。');
      const icon=encoded,result=await api('lite/branding/emby/css','POST',{icon});
      if(output.isConnected&&icon===encoded){output.value=result.css;output.hidden=false;output.select();}
    }catch(err){if(output.isConnected)error.textContent=err.message}
    finally{button.disabled=false}
  };
}
async function boot(){
  const prior=branding;
  api('lite/branding').then(value=>{if(prior===branding)applyBranding(value)}).catch(()=>{});
  let viewer;
  try{
    viewer=await api('lite/me');
  }catch(error){
    if(error.sessionExpired)showLogin(me?'登录会话已过期，请重新登录。':'');
    else if(me)toast('暂时无法确认登录状态，请稍后重试。');
    else{
      $('#login-form').hidden=true;
      sessionConnectionPanel.hidden=false;
      $('#login').hidden=false;
    }
    return;
  }
  sessionRevision++;
  me=viewer;
  $('#identity').textContent=me.username;
  $('#avatar').textContent=Array.from(me.username)[0]?.toUpperCase()||'·';
  $('#version').textContent='v'+me.version;
  $('#home-link').hash='overview';
  document.querySelector('.aside-foot a').href='https://github.com/czy-code-923/jianwei-media-lite/tree/v'+encodeURIComponent(me.version);
  renderNav(me.role);
  $('#login').hidden=true;
  $('#shell').hidden=false;
  await load();
}
try{logoutPending=sessionStorage.getItem(logoutMarker)==='1'}catch{}
if(logoutPending)void signOut();else void boot();
