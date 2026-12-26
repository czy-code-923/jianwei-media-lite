'use strict';

const root=document.querySelector('#playback-check');
const statusText=document.querySelector('#check-result');
const fields=document.querySelector('#check-fields');
const retry=document.querySelector('#check-retry');
const modes={direct:'仅 302 直链',proxy:'仅服务器代理',auto:'302 优先，代理兜底'};
const networks={dual:'IPv4 / IPv6 均可',ipv4_only:'仅 IPv4',ipv6_only:'仅 IPv6',prefer_ipv4:'双栈 · 优先 IPv4',prefer_ipv6:'双栈 · 优先 IPv6'};

async function request(mode,timeout){
  const controller=new AbortController();
  const timer=setTimeout(()=>controller.abort(),timeout);
  try{
    const response=await fetch(root.dataset.probe,{mode,credentials:'omit',cache:'no-store',redirect:'error',signal:controller.signal});
    if(mode==='no-cors')return response;
    if(!response.ok&&response.status!==403)return {status:response.status};
    const status=response.ok?0:response.status;
    const reader=response.body?.getReader();
    if(!reader)return {status};
    const decoder=new TextDecoder();
    let text='',size=0;
    while(true){
      const {value,done}=await reader.read();
      if(done)break;
      size+=value.byteLength;
      if(size>16384){await reader.cancel();return {status};}
      text+=decoder.decode(value,{stream:true});
    }
    try{return {status,data:JSON.parse(text+decoder.decode())};}catch{return {status};}
  }finally{clearTimeout(timer);}
}

function display(key,value){
  const title=document.createElement('dt');title.textContent=key;
  const data=document.createElement('dd');data.textContent=typeof value==='string'?value.slice(0,100):'—';
  fields.append(title,data);
}

async function check(){
  retry.disabled=true;
  fields.replaceChildren();fields.hidden=true;
  statusText.textContent='正在从当前设备检测 HTTPS 和地区规则…';
  const begin=performance.now();
  try{
    const response=await request('cors',8500);
    const data=response.data;
    if(response.status===403&&data?.address_allowed===false){
      statusText.textContent='当前网络不符合此域名的 IP 连接要求（403）。请选择支持的网络，或改用其他播放地址。';
      fields.hidden=false;
      display('实际连接',data.address_family||'未识别');
      display('域名要求',networks[data.address_policy]||'受限');
      return;
    }
    if(response.status){statusText.textContent=`检测接口返回 HTTP ${response.status}。请核对反代检测路径或确认线路已启用。`;return;}
    if(!data||!Object.hasOwn(modes,data.regional_mode)){
      statusText.textContent='HTTPS 可连接，检测接口未返回可识别的播放规则。';return;
    }
    statusText.textContent='检测成功';fields.hidden=false;
    display('当前地区',data.province||'未识别');display('网络类型',data.address_family||'未识别');
    if(Object.hasOwn(networks,data.address_policy)){
      display('域名要求',networks[data.address_policy]);
      if(data.address_policy.startsWith('prefer_'))display('优先级说明','两种网络都允许，实际连接由当前设备与 DNS 决定。');
    }
    display('播放策略',modes[data.regional_mode]);display('实际线路',data.line||'默认入口');
    display('离线地区数据',data.dataset||'—');display('接口用时',`${Math.round(performance.now()-begin)} ms`);
  }catch{
    try{
      await request('no-cors',5500);
      statusText.textContent='目标域名已响应 HTTPS，当前反代未开放诊断结果读取。可打开线路诊断查看。';
    }catch{
      statusText.textContent='当前设备未能连接检测地址。请核对 DNS、网络分流及目标域名的 HTTPS 证书。';
    }
  }finally{retry.disabled=false;}
}

retry.addEventListener('click',check);
check();
