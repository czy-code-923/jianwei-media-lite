'use strict';
function uuid(){const b=crypto.getRandomValues(new Uint8Array(16));b[6]=(b[6]&15)|64;b[8]=(b[8]&63)|128;const h=[...b].map(x=>x.toString(16).padStart(2,'0')).join('');return h.slice(0,8)+'-'+h.slice(8,12)+'-'+h.slice(12,16)+'-'+h.slice(16,20)+'-'+h.slice(20);}
const $=s=>document.querySelector(s), esc=x=>String(x??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const pages={overview:'总览',requests:'求片',search:'资源检索',subscriptions:'追新入库',shares:'分享入库',feeds:'RSS',resources:'资源与映射',libraries:'媒体库与目录',drives:'网盘连接',sites:'下载来源',emby:'Emby',downloaders:'下载与保种',jobs:'任务',storage:'存储策略',automation:'自动化',metadata:'刮削资料源',gateway:'播放调度',users:'家庭账号',security:'账号安全',system:'域名与维护',audit:'错误与记录'};
const navGroups = [
  ['工作台', ['overview', 'requests', 'search', 'subscriptions', 'shares', 'feeds']],
  ['媒体与来源', ['resources', 'libraries', 'drives', 'sites', 'emby', 'downloaders', 'metadata']],
  ['运行与维护', ['jobs', 'automation', 'storage', 'gateway', 'users', 'security', 'system', 'audit']],
];
const descriptions = {
  overview: '查看媒体库、任务和主机预算。', requests: '提交求片，跟踪进度和处理结果。',
  search: '按作品身份查找可用资源。', subscriptions: '从指定集数开始追更，灵活选择下载来源。',
  shares: '把网盘分享纳入现有媒体库。', feeds: '配置 RSS 白名单和订阅规则。',
  resources: '核对已入库资源、映射和副本。', libraries: '设置 Emby 媒体库、分类和对应目录。',
  drives: '配置网盘连接并检查授权状态。', sites: '连接馒头、癫影和其他订阅来源。',
  emby: '管理 Emby 服务、播放账号和转码策略。', downloaders: '管理下载客户端与保种策略。',
  metadata: '配置识别季集与自动刮削时使用的资料源。', jobs: '查看任务状态，批量处理或重试。',
  automation: '设置自动检查、入库窗口和后台任务。', storage: '调整目标网盘、下载空间及本地清理策略。',
  gateway: '设置副本选择、直连与代理预算。', users: '管理家庭求片账号。',
  security: '管理登录密码、验证码和恢复方式。', system: '管理可选浏览器、证书和备份。',
  audit: '查看站点失败、任务错误和后台操作。',
};
const mobileNav = matchMedia('(max-width: 900px)');
function setNav(open, restoreFocus = true) {
  const expanded = mobileNav.matches && open;
  document.body.classList.toggle('nav-open', expanded);
  $('#menu-toggle').setAttribute('aria-expanded', String(expanded));
  $('#nav-backdrop').hidden = !expanded;
  $('#workspace').inert = expanded;
  if (expanded) ($('#nav a[aria-current=page]') || $('#nav a'))?.focus();
  else if (restoreFocus && mobileNav.matches) $('#menu-toggle').focus();
}
$('#menu-toggle').onclick = () => setNav(true);
$('#nav-backdrop').onclick = () => setNav(false);
$('#sidebar').addEventListener('click', event => {
  if (event.target.closest('a') && document.body.classList.contains('nav-open')) setNav(false);
});
document.addEventListener('keydown', event => {
  if (event.key === 'Escape' && document.body.classList.contains('nav-open')) setNav(false);
});
mobileNav.addEventListener('change', () => setNav(false, false));
function renderNav(role) {
  $('#nav').innerHTML = navGroups.map(([label, links]) => {
    const visible = links.filter(key => role === 'admin' || key === 'requests');
    return visible.length ? '<div class="nav-group"><div class="nav-group-title">' + esc(label) + '</div>' +
      visible.map(key => '<a href="#' + key + '">' + esc(pages[key]) + '</a>').join('') + '</div>' : '';
  }).join('');
}
const toggleLabel=value=>value?'已开启':'已关闭';
const list=rows=>'<dl class="settings-list">'+rows.map(([key,value])=>`<dt>${esc(key)}</dt><dd>${esc(value??'—')}</dd>`).join('')+'</dl>';
const box=(title,html)=>`<fieldset class="field-box"><legend>${esc(title)}</legend>${html}</fieldset>`;
const pair=(a,b)=>`<div class="field-pair">${a}${b}</div>`;
const showSource={auto:'自动选择',prefer:'优先指定来源',only:'仅用指定来源'};
const sourceSelection=(policy,rows)=>select('source_mode','下载来源策略',Object.entries(showSource),policy.source_mode||'auto')+
  '<div data-source-choices><p class="muted">可以选择多个来源。停用或配额不足的来源仍会跳过。</p>'+
  (rows.length?rows.map(x=>field('site_ids',x.name,(policy.site_ids||[]).includes(x.id),'checkbox')).join(''):'<p class="notice">没有可选站点，请先添加下载来源。</p>')+'</div>';
async function downloadSources(){
  const [d,h]=await Promise.all([api('connectors'),api('system/status').catch(()=>({}))]);
  return d.items.filter(x=>x.enabled&&['mteam','torznab','rss','dianying'].includes(x.kind)&&!x.config.deleted&&!x.config.deleting&&(x.kind!=='dianying'||h.browser?.enabled));
}
function readSources(f){
  const mode=f.get('source_mode')||'auto',site_ids=mode==='auto'?[]:f.getAll('site_ids');
  if(mode!=='auto'&&!site_ids.length)throw Error('请选择至少一个下载来源');
  return {source_mode:mode,site_ids};
}
function refreshFields(){
  const form=$('#editor');
  const choice=form.querySelector('[data-source-choices]');
  if(choice)choice.hidden=form.elements.source_mode.value==='auto';
  const kind=form.querySelector('[data-connector-credentials]');
  if(kind&&kind.dataset.kind!==form.elements.kind.value){kind.dataset.kind=form.elements.kind.value;renderConnectorCredentials();}
  const collection=form.querySelector('[data-collection-fields]');
  if(collection)collection.hidden=form.elements.subscription_mode.value!=='collection';
  const episodes=form.querySelector('[data-episode-fields]');
  if(episodes)episodes.hidden=form.elements.media_type.value!=='tv';
}
function resourceCard(b){
  const active=b.shared_ready;
  const used=Math.round(Number(b.memory_current_bytes)/1048576), limit=Math.round(Number(b.memory_limit_bytes)/1048576);
  return card('共享资源预算',active?
    `<div class="capacity-row"><b>${used} <small>/ ${limit} MiB</small></b><span>${esc(b.cpus)} 核</span></div><progress max="${limit}" value="${used}" aria-label="Lite 已用内存"></progress><p class="muted">宿主机可用约 ${Math.round(Number(b.host_available_bytes)/1048576)} MiB。限额只作用于 Lite 服务组。</p>`:
    '<p class="muted">等待主机管理器上报资源信息。</p>',active?btn('调整预算','resource-budget'):'');
}
function domainLinks(d){
  const setting=d.domain||{};
  if(!setting.enabled)return '<p class="muted">尚未配置域名。</p>';
  const link=(host,suffix='')=>host&&/^[a-z0-9.-]+$/.test(host)?`<a href="https://${host}${suffix}" target="_blank" rel="noopener">${esc('https://'+host+suffix)} ↗</a>`:'<span>未设置</span>';
  return '<div class="domain-links"><div><small>管理后台</small>'+link(setting.domain)+'</div><div><small>播放客户端地址</small>'+link(setting.playback,'/emby')+'</div></div>';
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
let me, page='overview', pageNo=1, windowItems=[], callback, loading=0, windowConnectors=[], searchItems=[], metadataItems=[], driveSchemas={}, authSchema=null,gatewayRows=[],statePage='';
const stateNames={searching:'检索中',downloading:'下载中',uploading:'上传中',importing:'入库中',verifying:'核验中',completed:'已完成',failed:'失败',cancelled:'已取消',blocked:'等待确认',accepted:'已接收'};
const btn=(label,action,id='')=>`<button type="button" data-action="${esc(action)}" data-id="${esc(id)}">${esc(label)}</button>`;
const field=(name,label,value='',type='text',help='')=>{
  const key=esc(name), text=esc(label);
  if(type==='checkbox')return `<label class="settings-toggle"><span>${text}${help?`<small>${esc(help)}</small>`:''}</span><input name="${key}" type="checkbox" ${value?'checked':''}></label>`;
  const input=type==='textarea'?`<textarea name="${key}">${esc(typeof value==='object'?JSON.stringify(value,null,2):value)}</textarea>`:
    `<input name="${key}" type="${type}" ${type==='number'?'step="any"':''} value="${esc(value??'')}" ${type==='password'?'autocomplete="new-password"':''}>`;
  return `<label>${text}${input}${help?`<small class="field-help">${esc(help)}</small>`:''}</label>`;
};
const select=(name,label,options,value)=>`<label>${esc(label)}<select name="${esc(name)}">${options.map(([v,t])=>`<option value="${esc(v)}" ${String(v)===String(value)?'selected':''}>${esc(t)}</option>`).join('')}</select></label>`;
const table=(headers,rows)=>rows.length?`<div class="table-wrap"><table role="table"><thead role="rowgroup"><tr role="row">${headers.map(x=>`<th scope="col" role="columnheader">${esc(x)}</th>`).join('')}</tr></thead><tbody role="rowgroup">${rows.map(r=>`<tr role="row">${r.map((x,i)=>`<td role="cell"><span class="cell-label" aria-hidden="true">${esc(headers[i])}</span><div class="cell-value">${x??''}</div></td>`).join('')}</tr>`).join('')}</tbody></table></div>`:'<div class="empty">这里还没有记录。</div>';
const card=(title,content,actions='')=>`<section class="card"><div class="card-header"><h2>${esc(title)}</h2><div class="actions">${actions}</div></div>${content}</section>`;
const detail=x=>`<pre>${esc(JSON.stringify(x,null,2))}</pre>`;
const date=x=>x?new Date(x).toLocaleString('zh-CN'):'—';
function toast(msg){$('#toast').textContent=msg;$('#toast').hidden=false;setTimeout(()=>$('#toast').hidden=true,7000)}
async function api(path,method='GET',body){const r=await fetch('/api/'+path,{method,credentials:'same-origin',cache:'no-store',headers:{'Content-Type':'application/json','X-JW-Intent':'admin'},body:body===undefined?undefined:JSON.stringify(body)});let d;try{d=await r.json()}catch{throw Error('服务未返回有效响应')}if(!r.ok){if(r.status===401){$('#shell').hidden=true;$('#login').hidden=false}throw Error(typeof d.detail==='string'?d.detail:JSON.stringify(d.detail||'操作未完成'))}return d}
function modal(title,html,fn){$('#dialog-title').textContent=title;$('#fields').innerHTML=html;$('#form-error').textContent='';$('#save').hidden=!fn;callback=fn;refreshFields();if(!$('#dialog').open)$('#dialog').showModal()}
$('#cancel').onclick=()=>$('#dialog').close();
$('#dialog').addEventListener('cancel',event=>{if($('#save').disabled)event.preventDefault()});
$('#editor').onsubmit=async e=>{
  e.preventDefault();
  if(!callback||$('#save').disabled)return;
  $('#save').disabled=$('#cancel').disabled=true;
  try{
    const result=await callback(new FormData(e.target));
    $('#dialog').close();
    await load();
    if(result?.recovery_code)modal('请保存恢复码',`<p>恢复码只显示这一次；找回密码后会轮换。</p>${detail(result.recovery_code)}`);
    else toast(result?.message||'已保存');
  }catch(err){$('#form-error').textContent=err.message}
  finally{$('#save').disabled=$('#cancel').disabled=false}
};
const identityFields=(x={})=>field('title','作品名',x.title||'')+select('source','资料源',[['tmdb','TMDB'],['tvdb','TVDB']],x.source||'tmdb')+field('media_id','资料编号',x.media_id||'','number','请先在资料源确认，未知作品不按片名盲猜。')+field('year','年份（电影建议填写）',x.year||'','number')+select('media_type','类型',[['movie','电影'],['tv','剧集']],x.media_type||'movie')+'<div data-episode-fields>'+field('season','季数（电影留空）',x.season||'','number')+field('episode','单集（整季留空）',x.episode||'','number')+field('episode_start','合集起始集（可选）',x.episode_start||'','number')+field('episode_end','合集结束集（可选）',x.episode_end||'','number')+'</div>';
function identity(f){const x={source:f.get('source'),media_id:Number(f.get('media_id')),media_type:f.get('media_type')};for(const k of x.media_type==='tv'?['season','episode','episode_start','episode_end','year']:['year'])if(f.get(k))x[k]=Number(f.get(k));return x}
function payload(path){const state=$('#state').value;let extra=page==='jobs'?'&state='+encodeURIComponent(state):page==='requests'?'&status='+encodeURIComponent(state):page==='resources'?'&status='+encodeURIComponent(state||'all'):'';return path+(path.includes('?')?'&':'?')+'page='+pageNo+'&q='+encodeURIComponent($('#query').value)+extra}
async function load(){const n=++loading;page=location.hash.slice(1)||'overview';if(me?.role!=='admin'&&!['requests'].includes(page))page='requests';if(!pages[page])page='overview';const view=page;$('#page-title').textContent=pages[view];$('#section-label').textContent=pages[view];$('#description').textContent=descriptions[view];const states={jobs:['searching','downloading','uploading','importing','completed','failed','cancelled','blocked'],requests:['accepted','downloading','completed','failed','cancelled'],resources:['pending','unmatched','imported']}[view];$('#state-label').hidden=!states;if(statePage!==view){$('#state').innerHTML='<option value="">全部</option>'+(states||[]).map(x=>'<option value="'+x+'">'+esc(({pending:'待入库',unmatched:'待匹配',imported:'已入库'})[x]||stateNames[x]||x)+'</option>').join('');statePage=view;}$('#page').textContent=pageNo;$('.filters').hidden=['overview','search','system','storage','automation','security','gateway'].includes(view);$('#prev').hidden=$('#next').hidden=$('#page').hidden=!['jobs','requests','resources','audit','subscriptions'].includes(view);document.querySelectorAll('#nav a').forEach(a=>{if(a.hash==='#'+view)a.setAttribute('aria-current','page');else a.removeAttribute('aria-current')});$('#content').setAttribute('aria-busy','true');try{let html='',items=[],connectors=windowConnectors;
if(view==='overview'){
  const [d,r]=await Promise.all([api('overview'),api('lite/status')]);
  html=`<section class="dashboard-banner"><div><small>媒体工作台</small><h2>媒体库与入库进度</h2><p>${d.system.paused?'自动调度已暂停，仍可手动处理。':'自动调度正在运行。'}<span>工作器 ${d.worker_seen?date(d.worker_seen*1000):'等待启动'}</span></p></div><div class="actions">${btn('创建求片','request')}${btn(d.system.paused?'恢复自动任务':'暂停自动任务','pause')}</div></section>`+
    `<div class="stats">${[['已入库资源',d.resources],['可用空间',d.free_gb+' GiB'],['今日完成',d.completed_today],['自动任务',d.system.paused?'已暂停':'运行中']].map(([k,v])=>`<div class="stat card"><span>${k}</span><strong>${esc(v)}</strong></div>`).join('')}</div>`+
    resourceCard(r.resource_budget||{})+card('最近任务',table(['内容','状态','进度'],d.recent_jobs.map(x=>[esc(x.title),esc(stateNames[x.state]||x.state),x.progress+'%'])));
}
else if(view==='requests'){const d=await api(payload('lite/requests'));items=d.items;html=card('求片',table(['内容','提交者','状态','进度','操作'],items.map(x=>[esc(x.payload.title),esc(x.requester),esc(x.awaiting_dispatch?'等待管理员确认':stateNames[x.status]||x.status),esc(x.progress??0)+'%',btn('详情','detail',x.require_key)+(['completed','failed','cancelled'].includes(x.status)?btn('归档','archive-request',x.require_key):'')+(['accepted','downloading'].includes(x.status)?btn('取消','cancel-request',x.require_key):'')+(me.role==='admin'&&x.awaiting_dispatch?btn('选择来源并执行','request-execute',x.require_key):'')])),btn('提交求片','request')+(me.role==='admin'?btn('求片规则','request-rules'):''))}
else if(view==='search'){html=card('按明确身份检索',`<p class="muted">先核对现库和已解锁资源。检索不执行付费解锁或下载；选择结果后单独确认。</p>`,btn('检索资源','resource-search'))}
else if(['sites','emby','downloaders','metadata','drives'].includes(view)){connectors=(await api('connectors')).items;const availableBrowser=view==='sites'?(await api('system/status').catch(()=>({}))).browser?.enabled:false;const kinds={sites:['mteam','torznab','rss',...(availableBrowser?['dianying']:[])],emby:['emby'],downloaders:['qbittorrent'],metadata:['tmdb','tvdb','musicbrainz','bangumi','tvmaze','openlibrary'],drives:['openlist']}[view];items=connectors.filter(x=>kinds.includes(x.kind));html=card(pages[view],table(['名称','类型','状态','操作'],items.map(x=>[esc(x.name),esc(x.config.driver||x.kind),x.enabled?'已启用':'已停用',btn('设置','connector',x.id)+btn('实时测试','test',x.id)+btn('停用 / 启用','toggle-connector',x.id)+(view==='drives'?btn('浏览目录','browse',x.id)+btn('播放能力测试','drive-probe',x.id)+(['Quark','UC'].includes(x.config.driver)?btn('配对TV读取','tv-pair',x.id):'')+btn('更新凭据','credentials',x.id)+btn('删除连接','remove-drive',x.id):'')])),btn('添加连接','connector')+(view==='drives'?btn('托管网盘驱动','mount-drive'):'')+(view==='emby'?btn('家庭Emby账号','emby-users')+btn('应用默认转码策略','server-policy'):''));if(view==='drives')html+=card('授权与能力',`<p class="muted">115 优先。其他网盘由 OpenList 驱动接入；Cookie、OAuth、扫码以驱动实际能力为准。实时测试失败后不会使用旧缓存冒充正常。托管驱动需先启用 OpenList 可选组件。</p>`,btn('扫码 / OAuth','drive-auth'));if(view==='sites'&&availableBrowser)html+=card('癫影与 PT','<p>癫影使用正常站方登录。付费解锁默认关闭，次数与积分分别限额；馒头使用访问令牌。</p><p><a href="#system">前往浏览器服务设置</a></p>')}
else if(view==='jobs'){const d=await api(payload('jobs'));items=d.items;html=card('持久任务',table(['选择','内容','状态','进度','错误','操作'],items.map(x=>[`<input type="checkbox" class="job-check" value="${esc(x.id)}" aria-label="选择${esc(x.title)}">`,esc(x.title),esc(stateNames[x.state]||x.state),x.progress+'%',esc(x.last_error),btn('详情','job-detail',x.id)+btn('取消','cancel-job',x.id)+btn('重试','retry-job',x.id)+(['completed','failed','cancelled'].includes(x.state)?btn('归档','archive-job',x.id):'')])),btn('批量取消','batch-cancel'))}
else if(view==='subscriptions'){
  items=(await api(payload('subscriptions'))).items;
  html=card('追新订阅',table(['作品','检查方式','起始集','下载方式','状态','操作'],items.map(x=>[
    esc(x.title),x.enabled?'自动追新':'仅手动检查',esc(x.policy.start_episode||1),
    esc(x.policy.execution_mode==='manual'?'找到后待确认':x.policy.execution_mode==='auto'?'自动下载':'沿用默认'),
    esc(x.last_error?x.last_error:x.manual_requested?'等待检查':x.enabled?'下次 '+date(x.next_run):'由你触发'),
    btn('编辑','subscription',x.id)+btn('立即追新','check-subscription',x.id)+btn(x.enabled?'关闭定时检查':'开启定时检查','toggle-subscription',x.id)
  ])),btn('新建追新','subscription')+btn('默认下载方式','subscription-rules'));
}
else if(view==='shares'){items=(await api('feeds?kind=share')).items;html=card('分享即时入库',table(['名称','状态','错误'],items.map(x=>[esc(x.name),x.enabled?'持续检查':'仅本次',esc(x.last_error)])),btn('粘贴分享','share'))}
else if(view==='feeds'){items=(await api('feeds?kind=rss')).items;html=card('RSS 白名单追新',table(['订阅','状态','上次成功','操作'],items.map(x=>[esc(x.name),x.enabled?'启用':'停用',date(x.last_success),btn('编辑','feed',x.id)+btn('立即检查','check-feed',x.id)])),btn('添加 RSS','feed'))}
else if(view==='resources'){items=(await api(payload('resources'))).items;html=card('资源与映射',table(['名称 / 路径','大小','映射','操作'],items.map(x=>[esc(x.path),Math.round(x.size/1048576)+' MiB',esc(x.emby_item_id||'待入库'),btn('详情','detail',x.id)+btn('识别入库','organize',x.id)])),btn('本地导入','import-local'))}
else if(view==='libraries'){const d=await api('libraries');items=d.items;html=card('媒体库分类',table(['分类','本地目录','原生库'],items.map(x=>[esc(x.name||x.title||x.category||x.key),esc(x.path||x.ssd_path),esc(x.emby_id||x.library_id)])),btn('创建缺少的媒体库','provision')+btn('分类绑定','bindings')+btn('专属目录规则','folder-routes'))+card('Emby 原生库',detail(d.emby))}
else if(view==='storage'){const d=await api('settings'),s=await api('storage/status');html=card('存储与空间',`<p>可用 ${(s.usable/1073741824).toFixed(2)} GiB · 保底 ${(s.reserve/1073741824).toFixed(2)} GiB</p><p class="muted">超大影片优先云端转存。本地下载会预留源文件、独立上传暂存和安全空间；只有远端大小、入库和元数据凭证齐全才允许清理。</p>`+detail(d.policy),btn('修改策略','storage')+btn('海报与缓存预算','storage-budget'))}
else if(view==='automation'){
  const d=await api('automation'), a=d.settings;
  const hour=n=>String(n).padStart(2,'0')+':00';
  html=card('自动任务',list([['全局调度',d.paused?'已暂停':'运行中'],['网盘增量扫描',toggleLabel(a.scan_enabled)],
    ['确认身份后自动入库',toggleLabel(a.auto_import)],['每日允许时段',a.window_enabled?hour(a.scan_window_start)+'–'+hour(a.scan_window_end):'全天'],
    ['目录重访',a.scan_seconds/3600+' 小时'],['RSS',a.rss_seconds+' 秒'],['站点检索',a.api_seconds/3600+' 小时'],['人物头像抓取',toggleLabel(a.people_images)]]),
    btn('编辑自动化','automation')+btn(d.paused?'恢复自动任务':'暂停自动任务','pause'))+
    card('目录检查',table(['网盘','目录数','最近成功','异常目录'],d.accounts.map(x=>[esc(x.name),esc(x.directories),date(x.last_success),esc(x.failed)])));
}
else if(view==='gateway'){
  const [d,r,h,connections]=await Promise.all([api('gateway/status'),api('playback/relay'),api('system/status'),api('connectors')]);
  const names=new Map(connections.items.map(x=>[x.id,x.name]));
  const titles={direct:'302 直连',proxy:'经服务器传输',auto:'直连优先',off:'不参与播放'};
  html=card('播放入口',domainLinks(h),btn('配置播放域名','domain')+btn('验证 HTTPS','domain-test'))+
    card('传输方式',list([['本地文件传输',toggleLabel(r.local_enabled)],['同时传输',r.max_transfers+' 路'],['每路传输限速',r.limit_kib+' KiB/s'],['拥挤时等待',d.settings.retry_after+' 秒']]),btn('代理与本地传输','relay-settings'))+
    card('网盘分配',table(['网盘','取源策略','近期播放启动','后台任务','探测','操作'],d.account_load.map(x=>{
      const row=connections.items.find(cx=>cx.id===x.id);
      return [esc(names.get(x.id)||'已移除网盘'),esc(titles[row?.config.delivery_mode||'off']),esc(x.starts),esc(x.downloads),esc(x.probes),btn('调整','gateway',x.id)];
    })),connections.items.some(x=>x.kind==='openlist')?btn('调整账号预算','gateway'):'')+
    card('当前播放',d.leases.length?list([['活跃资源组',d.leases.length],['正在播放人数',d.hot.reduce((sum,x)=>sum+Number(x.viewers||0),0)]]):'<p class="muted">当前没有播放会话。</p>');
}
else if(view==='users'){items=(await api('lite/users')).items;html=card('家庭求片账号',table(['账号','状态','操作'],items.map(x=>[esc(x.username),x.enabled?'启用':'停用',btn('重设密码 / 状态','user',x.username)])),btn('添加账号','user'))}
else if(view==='security'){const d=await api('security');html=card('独立管理员',`<p>当前账号：${esc(d.username)} · 动态验证码：${d.totp_enabled?'已启用':'未启用'}</p>`,btn('修改密码','password')+btn('设置动态验证码','totp'))}
else if(view==='system'){
  const d=await api('system/status');
  const certs=d.certificates || [];
  const certificates=certs.length ? table(['域名','到期时间'],certs.map(x=>[esc(x.domain),esc(x.expires)])) : '<p class="muted">暂无托管证书。</p>';
  const domain=domainLinks(d)+list([['证书方式',d.domain?.mode==='external'?'现有反向代理 / Certbot':'Lite 托管 / Caddy']]);
  html=browserCard(d.browser||{})+card('域名与证书',domain+certificates,
    btn('配置域名 / TLS','domain')+(d.domain?.enabled?btn('验证 HTTPS','domain-test'):'')+(d.domain?.enabled&&d.domain.mode!=='external' ? btn('刷新续期检查','certificate-renew')+btn('关闭公网入口','domain-disable') : '')+
    (certs.length&&d.domain?.mode!=='external' ? btn('删除证书','certificate-delete') : ''))+
    card('版本与数据','<dl class="settings-list"><dt>已安装版本</dt><dd>'+esc(d.version?.version)+'</dd><dt>加密备份</dt><dd>'+
      (d.backup_exists?'已有可用记录':'尚未创建')+'</dd></dl><p class="muted">升级使用同版本校验清单与离线安装包。只保留一份加密备份。</p>',btn('检查新版本','check-update')+btn('备份','backup'))
}
else if(view==='audit'){items=(await api(payload('audit'))).items;html=card('错误与审计',table(['时间','类别','信息'],items.map(x=>[date(x.created_at),esc(x.category),esc(x.message)])))}
if(n===loading){windowItems=items;windowConnectors=connectors;$('#content').innerHTML=html;const q=$('#query').value.trim().toLocaleLowerCase();if(q&&!['jobs','requests','resources','subscriptions'].includes(view))document.querySelectorAll('#content tbody tr').forEach(r=>r.hidden=!r.textContent.toLocaleLowerCase().includes(q));}
}catch(err){if(n===loading)$('#content').innerHTML=card('暂未完成',`<p role="alert">${esc(err.message)}</p>`)}finally{if(n===loading)$('#content').removeAttribute('aria-busy')}}

const driverLabels={cookie:'登录 Cookie',root_folder_id:'根文件夹 ID',refresh_token:'刷新令牌',access_token:'访问令牌',client_id:'应用 Client ID',client_secret:'应用 Client Secret',link_method:'取源方式'};
function renderConnectorCredentials(){
  const form=$('#editor'), kind=form.elements.kind.value, x=connectorDraft||{config:{}};
  const region=form.querySelector('[data-connector-credentials]');
  form.elements.url.closest('label').hidden=kind==='dianying';
  form.elements.allow_private.closest('label').hidden=kind==='dianying';
  if(kind==='qbittorrent')region.innerHTML=pair(field('username','下载器账号'),field('password','下载器密码','','password'));
  else if(kind==='dianying')region.innerHTML=field('cookie','癫影登录 Cookie','','password','仅浏览器已启用时可配置。留空保留此前凭据。');
  else if(kind==='openlist')region.innerHTML=field('root','挂载目录',x.config.root||'/')+field('token','OpenList 令牌','','password');
  else if(['bangumi','musicbrainz','tvmaze','openlibrary','rss'].includes(kind))region.innerHTML='';
  else region.innerHTML=field('token','访问令牌 / API Key','','password','留空保留此前凭据');
}
function driverFields(driver){return (driveSchemas[driver]?.additional||[]).filter(x=>/^[A-Za-z0-9_]{1,80}$/.test(x.name)).map(x=>{const value=x.default??'',label=driverLabels[x.name]||x.name;let type=/cookie|token|password|secret|key|bduss|stoken/i.test(x.name)?'password':x.type==='bool'?'checkbox':x.type==='number'?'number':'text';if(x.options){const values=(Array.isArray(x.options)?x.options:String(x.options).split(',')).map(v=>[typeof v==='object'?v.value:v,typeof v==='object'?v.label||v.value:v]);return select('drive_'+x.name,label,values,value)}return field('drive_'+x.name,label,type==='password'?'':value,type,x.help||'')}).join('')}
function authFields(method){const selected=authSchema.methods.find(m=>m.id===method);return `<p class="muted">${esc(selected?.note||'')}</p>`+authSchema.fields.filter(x=>selected?.fields.includes(x.name)).map(x=>field('auth_'+x.name,x.label,'','password',x.configured?'已保存；留空保留原值':'')).join('')}

async function action(a,id){
if(a==='detail'){const x=windowItems.find(x=>(x.require_key||x.id)===id);return modal('记录详情',detail(x))}
if(a==='request'){
  lookupTarget='request';
  const key=uuid(), x=id?metadataItems[Number(id)]:{};
  return modal('提交求片',btn('按片名查找','metadata-lookup')+identityFields(x)+
    '<p class="muted">相同作品和集数会合并处理，不会重复下载。</p>',
    f=>api('lite/requests','POST',{title:f.get('title'),...identity(f),idempotency_key:key}));
}
if(a==='metadata-lookup')return modal('按作品名查找',field('q','作品名')+select('kind','类型',lookupTarget==='subscription-new'?[['tv','剧集']]:[['movie','电影'],['tv','剧集']],lookupTarget==='subscription-new'?'tv':'movie'),async f=>{const d=await api('lite/metadata-search?q='+encodeURIComponent(f.get('q'))+'&kind='+f.get('kind'));metadataItems=d.items.map(x=>({title:x.title||x.name,source:x.source||'tmdb',media_id:x.id,media_type:f.get('kind'),year:Number((x.release_date||x.first_air_date||'').slice(0,4))||undefined}));setTimeout(()=>modal('请选择准确的作品',table(['作品','年份','操作'],metadataItems.map((x,i)=>[esc(x.title),esc(x.year),btn('选择',lookupTarget,String(i))]))),0)});

if(a==='archive-request')return api('lite/requests/'+id+'/archive','POST',{});
if(a==='cancel-request')return api('lite/requests/'+id+'/cancel','POST',{});
if(a==='request-rules'){
  const [policy,rows]=await Promise.all([api('tracking/dispatch'),downloadSources()]);
  return modal('求片规则',select('mode','新求片如何处理',[['manual','先等管理员确认'],['auto','自动匹配并获取']],policy.mode)+
    sourceSelection(policy,rows)+'<p class="muted">更新规则只影响新求片。已有求片可打开记录单独选择来源。</p>',
    f=>api('tracking/dispatch','PUT',{...policy,...readSources(f),mode:f.get('mode')}));
}
if(a==='request-execute'){
  const [policy,rows]=await Promise.all([api('tracking/dispatch'),downloadSources()]);
  return modal('确认求片与下载来源',sourceSelection(policy,rows),
    f=>api('requests/'+id+'/execute','POST',readSources(f)));
}
if(a==='execute')return api('jobs/'+id+'/execute','POST',{});
if(a==='pause'){const d=await api('settings');return api('settings','PUT',{system:{paused:!d.system.paused}})}
if(a==='resource-search')return modal('检索资源',identityFields(),async f=>{const d=await api('search/resources','POST',{title:f.get('title'),identity:identity(f),quality:'any'});searchItems=d.items;setTimeout(()=>modal('检索结果',table(['内容','来源 / 大小','操作'],d.items.map(x=>[esc(x.title),esc(x.site)+' / '+(x.size/1073741824).toFixed(2)+' GiB',x.download_blocked?esc(x.download_blocked):btn('确认获取','search-execute',x.id)]))),0)});
if(a==='search-execute'){const x=searchItems.find(x=>x.id===id);return modal('确认获取资源',`<p>${esc(x.title)}</p><p>将按存储策略获取这份资源，收费来源仍受预算限制。</p>`+field('subscribe','同时追新',false,'checkbox')+field('collection_only','只处理这一份合集范围',false,'checkbox'),f=>api('search/execute','POST',{result_id:id,subscribe:f.has('subscribe'),collection_only:f.has('collection_only')}))}
if(a==='connector'){
  const x=windowConnectors.find(x=>x.id===id)||{config:{},enabled:false};
  const browser=page==='sites'?(await api('system/status').catch(()=>({}))).browser?.enabled:false;
  const options={sites:[['mteam','馒头'],['torznab','Torznab'],...(browser?[['dianying','癫影']]:[])],emby:[['emby','Emby']],drives:[['openlist','已有 OpenList 挂载']],downloaders:[['qbittorrent','qBittorrent']],metadata:[['tmdb','TMDB'],['tvdb','TVDB'],['musicbrainz','MusicBrainz'],['tvmaze','TVmaze'],['bangumi','Bangumi'],['openlibrary','OpenLibrary']]}[page];
  if(x.kind==='dianying'&&!browser)throw Error('请先在「域名与维护」开启癫影浏览器');
  connectorDraft=x;
  return modal('配置连接',select('kind','类型',x.kind?[[x.kind,x.kind]]:options,x.kind)+field('name','名称',x.name)+
    field('url','服务地址',x.config.url||'','url')+'<div data-connector-credentials></div>'+
    pair(field('interval_seconds','请求间隔（秒）',x.config.interval_seconds||30,'number'),field('enabled','启用连接',x.enabled,'checkbox'))+
    field('allow_private','允许连接可信内网服务',x.config.allow_private,'checkbox'),
    f=>{
      const kind=f.get('kind'), credentials={};
      for(const k of ['token','username','password','cookie'])if(f.get(k))credentials[k]=f.get(k);
      const cfg={...x.config,url:kind==='dianying'?'https://m.dian115.com':f.get('url'),interval_seconds:Number(f.get('interval_seconds')),allow_private:kind!=='dianying'&&f.has('allow_private')};
      if(kind==='openlist'&&f.has('root'))cfg.root=f.get('root')||'/';
      return api('connectors/'+(id||uuid()),'PUT',{kind,name:f.get('name'),enabled:f.has('enabled'),config:cfg,credentials:Object.keys(credentials).length?credentials:undefined});
    });
}
if(a==='test'){const d=await api('connectors/'+id+'/test','POST',{});return modal('实时测试结果',detail(d))}
if(a==='toggle-connector'){const x=windowConnectors.find(x=>x.id===id);return api('connectors/'+id,'PUT',{kind:x.kind,name:x.name,enabled:!x.enabled,config:x.config})}
if(a==='mount-drive'){const d=await api('cloud/drivers');driveSchemas=d.drivers;const driver=driveSchemas['115 Cloud']?'115 Cloud':Object.keys(d.drivers)[0];return modal('添加托管网盘',field('name','名称')+select('driver','驱动',Object.keys(d.drivers).map(x=>[x,x]),driver)+field('mount_path','挂载目录','/115')+`<div id="driver-fields">${driverFields(driver)}</div>`,f=>{const addition={};for(const x of driveSchemas[f.get('driver')]?.additional||[]){const value=f.get('drive_'+x.name);if(x.type==='bool')addition[x.name]=f.has('drive_'+x.name);else if(value!==null&&value!=='')addition[x.name]=x.type==='number'?Number(value):value}return api('cloud/accounts','POST',{name:f.get('name'),driver:f.get('driver'),mount_path:f.get('mount_path'),addition})})}
if(a==='drive-auth')return modal('添加网盘授权',select('provider','方式',[['115','115 App 扫码'],['aliyun','阿里云盘扫码'],['google','Google OAuth'],['onedrive','OneDrive OAuth'],['quarktv','夸克TV扫码（只读）'],['uctv','UC TV扫码（只读）']],'115')+field('name','账号显示名称')+field('mount_path','挂载目录','/115')+field('client_id','OAuth Client ID（Google/OneDrive）')+field('client_secret','OAuth Client Secret（Google/OneDrive）','','password')+field('redirect_uri','OAuth 回调 URL（与官方应用登记一致）',location.origin+'/api/cloud/oauth/callback')+field('accept_exchange','接受所选驱动声明的公共授权或兑换服务',false,'checkbox','阿里云盘公共应用、夸克TV和UC TV需要此选择；也可使用驱动配置填写自己的令牌。TV驱动仅用于读取与播放。'),async f=>{const provider=f.get('provider'),d=await api(provider==='115'?'cloud/auth/115/start':['quarktv','uctv'].includes(provider)?'cloud/auth/driver/start':'cloud/oauth/start','POST',{provider,driver:provider==='quarktv'?'QuarkTV':'UCTV',accept_driver_exchange:f.has('accept_exchange'),online_app:f.has('accept_exchange'),name:f.get('name'),mount_path:f.get('mount_path'),client_id:f.get('client_id'),client_secret:f.get('client_secret'),callback_uri:f.get('redirect_uri')});setTimeout(()=>modal('请完成官方授权',`<p>${esc(d.message||'请用对应官方 App 扫码并确认')}</p>`+(d.image?`<img alt="授权二维码" src="${esc(d.image)}" width="240">`:'')+(d.authorize_url?`<a href="${esc(d.authorize_url)}" target="_blank" rel="noopener noreferrer">打开官方授权页</a>`:'')+btn('已确认，检查授权','auth-check',provider+':'+(d.id||d.connector_id))),0)});
if(a==='auth-check'){const [provider,sid]=id.split(':'),d=await api(provider==='115'?'cloud/auth/115/'+sid+'/check':['quarktv','uctv'].includes(provider)?'cloud/auth/driver/'+sid+'/finish':'cloud/oauth/'+sid,'POST',{accept_driver_exchange:['quarktv','uctv'].includes(provider)});if(d.state==='ready'||d.stage==='ready'){$('#dialog').close();await load()}return toast(d.message||d.state)}
if(a==='credentials'){authSchema=await api('cloud/accounts/'+id+'/authorization');const method=authSchema.default_method||authSchema.methods[0]?.id;return modal('更新网盘授权',select('auth_method','授权方式',authSchema.methods.map(x=>[x.id,x.label]),method)+`<div id="auth-fields">${authFields(method)}</div>`,f=>{const addition={};for(const x of authSchema.fields){const value=f.get('auth_'+x.name);if(value)addition[x.name]=value}return api('cloud/accounts/'+id+'/credentials','POST',{addition})})}
if(a==='remove-drive')return modal('删除网盘连接','<p>先停用连接，检查关联资源和播放状态。删除过程保留安全凭证，不直接删除网盘内容。</p>'+field('confirm','输入连接显示名称确认'),async f=>{const x=windowConnectors.find(x=>x.id===id);if(f.get('confirm')!==x.name)throw Error('名称不一致');return api('connectors/'+id+'/delete','POST',{confirm:true})});
if(a==='drive-probe')return modal('验证实际文件播放能力',field('path','本账号内的样本媒体路径')+select('kind','测试类型',[['playback','原文件302 / Range / HEAD'],['proxy','已显式启用的服务器代理'],['directory','实时目录授权']],'playback')+field('enable_redirect','原文件验证通过后启用302播放',false,'checkbox')+'<p>只测试一个用户指定样本，不递归扫盘，也不把HLS清单冒充原文件302。</p>',async f=>{const d=await api('cloud/accounts/'+id+'/probe','POST',{path:f.get('path'),kind:f.get('kind'),enable_redirect:f.has('enable_redirect')});setTimeout(()=>modal('实际播放能力结果',detail(d)),0)});
if(a==='tv-pair'){const rows=(await api('connectors')).items.filter(x=>['QuarkTV','UCTV'].includes(x.config.driver));return modal('为Cookie账号配对TV读取',select('playback_id','同一账号的TV只读挂载',rows.map(x=>[x.id,x.name]),rows[0]?.id)+field('path','Cookie挂载中的样本媒体路径')+field('confirm_same_account','确认两个挂载属于同一网盘账号',false,'checkbox')+'<p>需先完成TV扫码。配对会核对同一原文件、大小和播放能力；不会生成第二份STRM。</p>',f=>api('cloud/accounts/'+id+'/playback','POST',{playback_id:f.get('playback_id'),path:f.get('path'),confirm_same_account:f.has('confirm_same_account')}))}
if(a==='browse'){const d=await api('cloud/browse?account='+id);return modal('网盘根目录',detail(d))}
if(a==='job-detail')return modal('任务详情',detail(await api('jobs/'+id)));
if(a==='archive-job')return api('jobs/'+id+'/archive','POST',{});
if(a==='cancel-job')return api('jobs/'+id+'/cancel','POST',{});
if(a==='retry-job')return api('jobs/'+id+'/retry','POST',{});
if(a==='batch-cancel'){for(const x of document.querySelectorAll('.job-check:checked'))await api('jobs/'+x.value+'/cancel','POST',{});return}
if(a==='subscription'||a==='subscription-new'){
  const picked=a==='subscription-new'?metadataItems[Number(id)]:null;
  const x=(!picked&&windowItems.find(x=>x.id===id))||{title:picked?.title||'',identity:{source:picked?.source||'tmdb',media_type:'tv',media_id:picked?.media_id,season:1},policy:{},enabled:true};
  const d=x.policy, y=x.identity, rows=await downloadSources(), sid=x.id||uuid();
  lookupTarget='subscription-new';
  return modal(x.id?'编辑追新':'新建追新',(!x.id?btn('按剧名查找','metadata-lookup'):'')+
    box('剧集资料',field('title','剧名',x.title)+pair(select('source','资料来源',[['tmdb','TMDB'],['tvdb','TVDB']],y.source),field('media_id','资料编号',y.media_id,'number'))+
    pair(field('season','季数（留空表示全部季）',y.season,'number'),field('start_episode','从第几集开始',d.start_episode||1,'number')))+
    box('检查和入库',select('subscription_mode','追新范围',[['episodes','逐集追更'],['collection','指定已确定的合集']],d.subscription_mode||'episodes')+
    '<div data-collection-fields>'+pair(field('episode_start','合集从第几集开始',y.episode_start,'number'),field('episode_end','合集截至第几集',y.episode_end,'number'))+'</div>'+
    field('enabled','开启自动追新',x.enabled,'checkbox','关闭后仍可手动点「立即追新」')+
    pair(field('check_hours','每隔几小时检查',Math.round((x.interval_seconds||21600)/3600*100)/100,'number'),
    select('execution_mode','匹配到资源后',[['','沿用全局默认'],['auto','按规则自动下载入库'],['manual','找到后等我确认']],d.execution_mode||'')))+
    box('下载来源',sourceSelection(d,rows)),
    f=>{
      const info={source:f.get('source'),media_type:'tv',media_id:Number(f.get('media_id'))};
      const season=Number(f.get('season')),first=Number(f.get('start_episode')),interval=Math.round(Number(f.get('check_hours'))*3600);
      if(!f.get('title').trim()||!Number.isInteger(info.media_id)||info.media_id<1)throw Error('请输入剧名与有效资料编号');
      if(!Number.isInteger(first)||first<1||first>10000||interval<600||interval>604800)throw Error('起始集为 1–10000，检查间隔为 10 分钟至 7 天');
      if(season)info.season=season;
      const mode=f.get('subscription_mode');
      if(mode==='collection'){info.episode_start=Number(f.get('episode_start'));info.episode_end=Number(f.get('episode_end'));}
      return api('subscriptions/'+sid,'PUT',{title:f.get('title').trim(),identity:info,
        enabled:f.has('enabled'),interval_seconds:interval,policy:{...d,...readSources(f),start_episode:first,subscription_mode:mode,execution_mode:f.get('execution_mode')||null}});
    });
}
if(a==='subscription-rules'){
  const d=await api('subscriptions/dispatch-policy');
  return modal('追新默认下载方式',select('mode','匹配到资源后',[['auto','按规则自动下载入库'],['manual','找到后等我确认']],d.mode),f=>api('subscriptions/dispatch-policy','PUT',{mode:f.get('mode')}));
}
if(a==='check-subscription'||a==='toggle-subscription'){const x=windowItems.find(x=>x.id===id);return api('subscriptions/'+id+'/'+(a==='check-subscription'?'check':x.enabled?'pause':'resume'),'POST',{})}
if(a==='share'){const d=await api('shares/accounts'),all=(await api('connectors')).items.filter(x=>x.kind==='openlist'&&x.enabled);return modal('分享即时入库',field('url','分享链接及提取码','','password')+select('account_id','接收网盘',d.items.map(x=>[x.id,x.name]),d.items[0]?.id)+field('path','目标目录（留空使用 Inbox）')+field('title_hint','作品名提示')+field('season_hint','季数提示','','number')+field('watch','持续检查此分享',false,'checkbox')+`<details><summary>非原生分享的来源挂载</summary>`+select('source_account','已授权的分享来源挂载',[['','不使用'],...all.map(x=>[x.id,x.name])],'')+field('source_path','来源挂载内的目录')+field('allow_server_copy','明确允许可能消耗服务器流量的复制',false,'checkbox')+'</details>',f=>api('shares','POST',{url:f.get('url'),account_id:f.get('account_id'),path:f.get('path'),title_hint:f.get('title_hint'),season_hint:f.get('season_hint')?Number(f.get('season_hint')):null,watch:f.has('watch'),source_account:f.get('source_account')||null,source_path:f.get('source_path'),allow_server_copy:f.has('allow_server_copy')}))}
if(a==='feed'){const x=windowItems.find(x=>x.id===id)||{config:{},enabled:false};return modal('RSS 订阅',field('name','名称',x.name)+field('url','RSS 地址（编辑时留空保留）','','password')+field('enabled','启用',x.enabled,'checkbox')+field('config','白名单与存储规则',x.config,'textarea','rules 数组或已启用追新订阅控制接收范围；未匹配作品不会自动下载。'),f=>api('feeds/'+(id||uuid()),'PUT',{name:f.get('name'),url:f.get('url'),enabled:f.has('enabled'),config:JSON.parse(f.get('config')||'{}')}))}
if(a==='check-feed')return api('feeds/'+id+'/check','POST',{});
if(a==='organize')return api('resources/'+id+'/organize','POST',{});
if(a==='import-local')return modal('导入本地媒体',field('path','应用 downloads 目录内的绝对文件路径')+identityFields(),f=>api('resources/import-local','POST',{path:f.get('path'),title:f.get('title'),identity:identity(f)}));
if(a==='provision')return api('libraries/provision','POST',{});
if(a==='bindings'){const d=await api('libraries');return modal('分类绑定到原生库',select('category','分类',d.items.map(x=>[x.key||x.category,x.name]),d.items[0]?.key||d.items[0]?.category)+select('library_id','Emby媒体库',[['','解除绑定'],...d.emby.map(x=>[x.id,x.name])],''),f=>api('libraries/bindings','PUT',{category:f.get('category'),library_id:f.get('library_id')}))}
if(a==='folder-routes'){const d=await api('libraries/folder-routes'),c=(await api('connectors')).items.filter(x=>x.kind==='openlist');return modal('添加专属目录绑定',select('account_id','网盘',c.map(x=>[x.id,x.name]),c[0]?.id)+field('path','网盘目录','/')+select('library_id','目标专属媒体库',d.libraries.map(x=>[x.id,x.name]),d.libraries[0]?.id)+field('prepare','为目标库添加独占SSD目录',false,'checkbox')+'<p>旧规则保留；同一网盘目录不能重复。不会扩大该库的观看权限。</p>',async f=>{if(f.has('prepare'))await api('libraries/'+f.get('library_id')+'/ssd-directory','POST',{});return api('libraries/folder-routes','PUT',{items:[...d.items,{account_id:f.get('account_id'),path:f.get('path'),library_id:f.get('library_id'),enabled:true}]})})}

if(a==='storage-budget'){const d=await api('lite/storage');return modal('海报与缓存预算',field('metadata_budget_mib','SSD元数据总预算 MiB',d.metadata_budget_mib,'number')+field('image_cache_mib','可再生图片缓存 MiB',d.image_cache_mib,'number')+'<p>预算不足会暂停新增；不自动删除已有NFO、STRM或封面。Emby自身缓存不在这个预算内。</p>',f=>api('lite/storage','PUT',{metadata_budget_mib:Number(f.get('metadata_budget_mib')),image_cache_mib:Number(f.get('image_cache_mib'))}))}
if(a==='storage'){const d=await api('settings'),accounts=(await api('connectors')).items.filter(x=>x.kind==='openlist');return modal('存储策略',select('mode','方式',[['cloud_direct','优先云端直存'],['local','本地保留'],['upload_then_delete','先下后传（空间预检）']],d.policy.mode)+select('primary_account','主盘',[['','未指定'],...accounts.map(x=>[x.id,x.name])],d.policy.primary_account||d.policy.account_ids?.[0]||'')+field('min_free_gb','磁盘保底 GiB',d.policy.min_free_gb,'number')+field('local_max_file_gb','本地单文件上限 GiB',d.policy.local_max_file_gb||4,'number')+field('seed_enabled','继续保种',d.policy.seed_enabled,'checkbox')+field('retain_seeding','保留下载源',d.policy.retain_seeding,'checkbox')+`<details><summary>副盘与独立保存期</summary>${accounts.map(x=>{const existing=(d.policy.secondary_accounts||[]).find(r=>r.account_id===x.id);return field('mirror_'+x.id,x.name,!!existing,'checkbox')+field('days_'+x.id,'保存天数（0为永久）',existing?.retention_days||0,'number')}).join('')}</details>`+field('advanced','其他高级策略',d.policy,'textarea'),f=>{const primary=f.get('primary_account'),secondary_accounts=accounts.filter(x=>x.id!==primary&&f.has('mirror_'+x.id)).map(x=>({account_id:x.id,retention_days:Number(f.get('days_'+x.id))}));if(secondary_accounts.length&&!primary)throw Error('配置副盘前请选择主盘');return api('settings','PUT',{policy:{...JSON.parse(f.get('advanced')),mode:f.get('mode'),primary_account:primary||null,account_ids:primary?[primary]:[],secondary_accounts,min_free_gb:Number(f.get('min_free_gb')),local_max_file_gb:Number(f.get('local_max_file_gb')),max_active:1,seed_enabled:f.has('seed_enabled'),retain_seeding:f.has('retain_seeding')}})})}

if(a==='automation'){
  const d=(await api('automation')).settings;
  const binary=['scan_enabled','auto_import','window_enabled','people_images'];
  const integers=['scan_window_start','scan_window_end','scan_spacing_seconds','scan_pages_per_hour','people_budget_mib'];
  return modal('编辑自动化',box('入库和检查',field('scan_enabled','定时检查网盘目录',d.scan_enabled,'checkbox')+
    field('auto_import','身份确认后自动入库',d.auto_import,'checkbox')+
    pair(field('scan_hours','目录重访间隔（小时）',d.scan_seconds/3600,'number'),field('api_hours','站点检索间隔（小时）',d.api_seconds/3600,'number'))+
    pair(field('rss_minutes','RSS 检查间隔（分钟）',d.rss_seconds/60,'number'),field('download_slots','下载任务上限（1–4）',d.max_downloads,'number')))+
    box('运行时间',field('window_enabled','按北京时间限制后台任务',d.window_enabled,'checkbox')+
      pair(field('scan_window_start','开始小时（0–23）',d.scan_window_start,'number'),field('scan_window_end','结束小时（0–24）',d.scan_window_end,'number')))+
    box('网盘与缓存',pair(field('scan_spacing_seconds','同账号分页间隔（秒）',d.scan_spacing_seconds,'number'),field('scan_pages_per_hour','单盘每小时最多翻页次数',d.scan_pages_per_hour,'number'))+
      field('people_images','下载人物头像',d.people_images,'checkbox')+field('people_budget_mib','人物头像最多占用（MiB）',d.people_budget_mib,'number')),
    f=>api('automation','PUT',{...d,...Object.fromEntries(binary.map(k=>[k,f.has(k)])),...Object.fromEntries(integers.map(k=>[k,Number(f.get(k))])),
      scan_seconds:Math.round(Number(f.get('scan_hours'))*3600),api_seconds:Math.round(Number(f.get('api_hours'))*3600),
      rss_seconds:Math.round(Number(f.get('rss_minutes'))*60),max_downloads:Number(f.get('download_slots')),
      workflow_concurrency:1,recognition_concurrency:1,transfer_concurrency:1}));
}

if(a==='relay-settings'){const d=await api('playback/relay');return modal('服务器媒体传输',field('local_enabled','明确允许本地文件通过服务器传输',d.local_enabled,'checkbox')+field('max_transfers','全局传输并发（1–2）',d.max_transfers,'number')+field('limit_kib','每连接限速 KiB/s',d.limit_kib,'number')+'<p>这会消耗VPS流量。网盘代理还需要逐账号显式开启；默认优先302。</p>',f=>api('playback/relay','PUT',{local_enabled:f.has('local_enabled'),max_transfers:Number(f.get('max_transfers')),limit_kib:Number(f.get('limit_kib'))}))}
if(a==='gateway'){gatewayRows=(await api('connectors')).items.filter(x=>x.kind==='openlist');const c=(gatewayRows.find(x=>x.id===id)||gatewayRows[0])?.config||{};return modal('账号调度与取源策略',select('gateway_id','网盘',gatewayRows.map(x=>[x.id,x.name]),(id||gatewayRows[0]?.id))+field('max_concurrent','总槽位',c.play_max_concurrent||2,'number')+field('playback_limit','播放上限',c.playback_limit||2,'number')+field('background_limit','后台上限',c.background_limit||1,'number')+field('probe_limit','探测上限',c.probe_limit??1,'number')+select('delivery_mode','取源方式',[['off','不参与播放'],['direct','已通过验证的302直链'],['proxy','明确允许VPS代理（消耗流量）'],['auto','302优先，明确允许代理回退']],c.delivery_mode||'off')+'<p>302需先用样本验证；代理会同步开启挂载的对应能力，并受全局并发和限速约束。</p>',f=>api('gateway/accounts/'+f.get('gateway_id'),'PUT',{max_concurrent:Number(f.get('max_concurrent')),reserved_slots:0,background_reserved_slots:0,playback_limit:Number(f.get('playback_limit')),background_limit:Number(f.get('background_limit')),probe_limit:Number(f.get('probe_limit')),delivery_mode:f.get('delivery_mode')}))}

if(a==='user')return modal('家庭求片账号',field('username','账号',id)+field('password','新密码（至少12位）','','password')+field('enabled','启用账号',windowItems.find(x=>x.username===id)?.enabled??true,'checkbox'),f=>api('lite/users','PUT',{username:f.get('username'),password:f.get('password'),enabled:f.has('enabled')}));
if(a==='password')return modal('修改管理员密码',field('username','账号',me.username)+field('password','当前密码','','password')+field('new_password','新密码（至少12位）','','password')+field('otp','当前动态验证码（已启用时）'),f=>api('security/account','PUT',Object.fromEntries(f.entries())));
if(a==='totp')return modal('准备动态验证码',field('password','当前密码','','password'),async f=>{const d=await api('security/totp/prepare','POST',{password:f.get('password')});setTimeout(()=>modal('绑定验证器',detail(d)+field('password','当前密码','','password')+field('otp','验证器中的验证码'),f=>api('security/totp/enable','POST',{password:f.get('password'),otp:f.get('otp')})),0)});
if(a==='emby-users'){const d=await api('lite/emby/users');return modal('家庭 Emby 账号',table(['账号','状态','操作'],d.items.map(x=>[esc(x.name),x.enabled?'启用':'停用',x.administrator?'原生管理员':btn('修改权限 / 密码','emby-user',x.id)]))+btn('创建 Emby 账号','emby-user','new'))}
if(a==='emby-user'){const d=await api('lite/emby/users'),x=d.items.find(x=>x.id===id)||{enabled:true,libraries:[]};return modal('Emby 家庭用户',(id==='new'?field('name','账号名称',x.name):'<p>账号：'+esc(x.name)+'</p><input type="hidden" name="name" value="'+esc(x.name)+'">')+field('password','新密码（新建必填，至少12位）','','password')+field('enabled','启用账号',x.enabled,'checkbox')+field('all_libraries','允许全部媒体库',x.all_libraries,'checkbox')+field('libraries','允许的媒体库编号（逗号分隔）',x.libraries.join(',')),f=>api('lite/emby/users/'+id,'PUT',{name:f.get('name'),password:f.get('password'),enabled:f.has('enabled'),all_libraries:f.has('all_libraries'),libraries:f.get('libraries').split(',').map(x=>x.trim()).filter(Boolean)}))}
if(a==='server-policy')return modal('关闭服务器转码与 remux',field('password','当前 Lite 管理员密码','','password')+'<p>将策略应用到现有 Emby 用户；新增用户后请再次应用。硬件编码保持关闭。</p>',f=>api('playback/server','PUT',{password:f.get('password'),video:false,audio:false,remux:false,hardware:false}));
if(a==='resource-budget'){
  const b=(await api('lite/status')).resource_budget;
  if(!b?.shared_ready)throw Error('请等待本机管理服务上报资源');
  return modal('调整共享资源预算',pair(field('memory_mib','内存上限（MiB）',Math.round(b.memory_limit_bytes/1048576),'number'),field('cpus','CPU 上限（核）',b.cpus,'number'))+
    '<p class="notice">实时应用，无需重启。系统会在内存不足时拒绝上调，也会拒绝低于当前工作集的危险限额。</p>',f=>
    api('system/action','POST',{action:'resources_set',body:{memory_mib:Number(f.get('memory_mib')),cpus:Number(f.get('cpus'))}}));
}
if(a==='domain'){
  const h=await api('system/status'), d=h.domain||{};
  return modal('后台与播放域名',field('domain','管理后台域名',d.domain)+field('playback','播放域名',d.playback)+
    select('mode','证书由谁申请',[['managed','由 Lite 申请并续签（需要空闲的 80/443）'],['external','使用现有反向代理和证书（同机已有站点）']],d.mode||'managed')+
    field('email','证书通知邮箱（Lite 托管时必填）',d.email||'','email')+'<p class="muted">使用现有反代时，先为新域名布置证书和入口，再到这里保存。播放域名仅转发 /emby/ 与 /health。</p>',f=>
    api('system/action','POST',{action:'domain_apply',body:{domain:f.get('domain'),playback:f.get('playback'),mode:f.get('mode'),email:f.get('email')}}));
}
if(a==='domain-test'){
  const d=await api('system/domain-check');
  return modal('公网 HTTPS 验证',table(['入口','域名','结果'],d.items.map(x=>[x.role==='admin'?'管理后台':'播放',esc(x.domain),esc(x.message)])));
}
if(a==='browser-on'||a==='browser-off'){
  const enabled=a==='browser-on';
  return modal(enabled?'开启癫影浏览器':'关闭癫影浏览器',enabled?'<p>开启后采集时才启动 Chromium。</p>':'<p>停止接收新采集。若当前有任务，正常收尾后停止，最长约 90 秒。</p>',()=>api('system/action','POST',{action:'browser_set',body:{enabled}}));
}
if(['domain-disable','certificate-delete','certificate-renew','backup','check-update'].includes(a))return api('system/action','POST',{action:{'domain-disable':'domain_disable','certificate-delete':'certificate_delete','certificate-renew':'certificate_renew',backup:'backup','check-update':'check'}[a]});
}
document.addEventListener('change',e=>{if(['kind','source_mode','subscription_mode','media_type'].includes(e.target.name))refreshFields();if(e.target.name==='gateway_id'){const c=gatewayRows.find(x=>x.id===e.target.value)?.config||{};for(const [name,value] of Object.entries({max_concurrent:c.play_max_concurrent||2,playback_limit:c.playback_limit||2,background_limit:c.background_limit||1,probe_limit:c.probe_limit??1,delivery_mode:c.delivery_mode||'off'})){const input=$('#editor [name='+name+']');if(input)input.value=value;}}if(e.target.name==='driver'&&$('#driver-fields'))$('#driver-fields').innerHTML=driverFields(e.target.value);if(e.target.name==='auth_method'&&$('#auth-fields'))$('#auth-fields').innerHTML=authFields(e.target.value)});
document.addEventListener('click',async e=>{const b=e.target.closest('[data-action]');if(!b||b.disabled)return;b.disabled=true;try{const d=await action(b.dataset.action,b.dataset.id);if(d&&!$('#dialog').open){toast(d.message||'操作已记录');await load()}}catch(err){toast(err.message)}finally{b.disabled=false}});
$('#login-form').onsubmit=async e=>{e.preventDefault();const b=e.target.querySelector('button');b.disabled=true;try{await api('lite/login','POST',Object.fromEntries(new FormData(e.target)));await boot()}catch(err){$('#login-error').textContent=err.message}finally{b.disabled=false}};
$('#recover').onclick=()=>modal('通过一次性恢复码找回',field('username','账号')+field('recovery_code','恢复码','','password')+field('new_password','新密码（至少12位）','','password')+'<p>管理员也可在服务器使用 lite-manager reset-admin 通过本机恢复。</p>',f=>api('lite/recover','POST',Object.fromEntries(f.entries())));
$('#logout').onclick=async()=>{await api('lite/logout','POST',{});location.reload()};
$('#state').onchange=()=>{pageNo=1;load()};$('#refresh').onclick=load;$('.filters').onsubmit=event=>{event.preventDefault();pageNo=1;load()};$('#prev').onclick=()=>{pageNo=Math.max(1,pageNo-1);load()};$('#next').onclick=()=>{pageNo++;load()};window.onhashchange=()=>{pageNo=1;$('#query').value='';load()};
async function boot(){
  try{
    me=await api('lite/me');
    $('#identity').textContent=me.username;
    $('#avatar').textContent=Array.from(me.username)[0]?.toUpperCase()||'·';
    $('#version').textContent='v'+me.version;
    $('#home-link').hash=me.role==='admin'?'overview':'requests';
    document.querySelector('.aside-foot a').href='https://github.com/czy-code-923/jianwei-media-lite/tree/v'+encodeURIComponent(me.version);
    renderNav(me.role);
    $('#login').hidden=true;
    $('#shell').hidden=false;
    await load();
  }catch{$('#shell').hidden=true;$('#login').hidden=false}
}
boot();
