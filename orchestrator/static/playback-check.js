'use strict';

const root=document.querySelector('#playback-check');
const statusText=document.querySelector('#check-result');
const fields=document.querySelector('#check-fields');
const retry=document.querySelector('#check-retry');
const modes={direct:'仅 302 直链',proxy:'仅服务器代理',auto:'302 优先，代理兜底'};

async function request(mode,timeout){
  const controller=new AbortController();
  const timer=setTimeout(()=>controller.abort(),timeout);
  try{
    const response=await fetch(root.dataset.probe,{mode,credentials:'omit',cache:'no-store',redirect:'error',signal:controller.signal});
    if(mode==='no-cors')return response;
    if(!response.ok)return {status:response.status};
    const reader=response.body?.getReader();
    if(!reader)return {};
    const decoder=new TextDecoder();
    let text='',size=0;
    while(true){
      const {value,done}=await reader.read();
      if(done)break;
      size+=value.byteLength;
      if(size>16384){await reader.cancel();return {};}
      text+=decoder.decode(value,{stream:true});
    }
    try{return {data:JSON.parse(text+decoder.decode())};}catch{return {};}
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
    if(response.status){statusText.textContent=`检测接口返回 HTTP ${response.status}。请核对反代检测路径或确认线路已启用。`;return;}
    const data=response.data;
    if(!data||!Object.hasOwn(modes,data.regional_mode)){
      statusText.textContent='HTTPS 可连接，检测接口未返回可识别的播放规则。';return;
    }
    statusText.textContent='检测成功';fields.hidden=false;
    display('当前地区',data.province||'未识别');display('网络类型',data.address_family||'未识别');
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
