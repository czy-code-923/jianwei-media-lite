"""Named playback entry points, each constrained by the account's capabilities."""
from typing import Literal
from uuid import UUID

from fastapi import Depends,HTTPException
from pydantic import BaseModel,Field
from psycopg.types.json import Jsonb

from . import db


class Line(BaseModel):
    key:str=Field(pattern=r'^[a-z][a-z0-9-]{1,29}$')
    name:str=Field(min_length=1,max_length=60)
    mode:Literal['direct','proxy','auto']='auto'
    connector_id:UUID|None=None
    enabled:bool=True
    regional:bool=False
    regional_direct_only:bool=False
    provinces:list[str]|None=Field(default=None,max_length=31)


def match(path,host=None):
    domain=db.setting('domain',{}) if host else {}
    pinned=next((item['line'] for item in domain.get('playback_aliases',[]) if item['host']==host),'') if domain.get('enabled') else ''
    if not path.startswith('line/') and not pinned and host and domain.get('enabled') and domain.get('playback')==host:
        primary=db.setting('playback_primary_line')
        if primary:return primary,path,'/emby/'
        pinned=db.setting('playback_startup',{}).get('default_line','')
    if not path.startswith('line/') and not pinned:return None,path,'/emby/'
    if not path.startswith('line/'):
        label=pinned;prefix='/emby/'
    else:
        parts=path.split('/',2)
        if len(parts)!=3 or not parts[2]:raise HTTPException(404,'播放线路或地址不存在')
        label,path=parts[1:];prefix='/emby/line/'+label+'/'
        if pinned and pinned!=label:raise HTTPException(404,'此播放域名已经绑定独立线路')
    line=next((x for x in db.setting('playback_lines',[]) if x['key']==label and x['enabled']),None)
    if line is None:raise HTTPException(404,'播放线路未开启或已移除')
    return line,path,prefix


def install(app,admin):
    @app.get('/api/playback/lines',dependencies=[Depends(admin)])
    def view():
        return {'items':db.setting('playback_lines',[]),'primary':db.setting('playback_primary_line')}

    def select_locked(conn):
        conn.execute('SELECT pg_advisory_xact_lock(67922128)')
        row=conn.execute("SELECT value FROM settings WHERE key='playback_lines'").fetchone()
        return row['value'] if row else []

    def write(conn,items):
        conn.execute("INSERT INTO settings(key,value) VALUES('playback_lines',%s) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=now()",(Jsonb(items),))
        db.audit('playback_lines','已保存独立播放入口和线路策略',conn=conn)

    def validate(line):
        from .drive_capabilities import mode
        line.name=line.name.strip()
        if not line.name:raise HTTPException(400,'请填写有效的线路名称')
        if line.regional and line.mode!='auto':raise HTTPException(400,'地区策略需选择自动线路')
        if line.regional_direct_only and not line.regional:raise HTTPException(400,'仅地区线路可设置省内严格直链')
        if line.provinces is not None:
            from .playback_regions import PROVINCES
            if not line.regional or set(line.provinces)-set(PROVINCES):raise HTTPException(400,'请选择有效的线路省份')
            line.provinces=[x for x in PROVINCES if x in line.provinces]
        if line.connector_id is not None:
            row=next((x for x in db.connectors('openlist',enabled=False) if x['id']==line.connector_id),None)
            if not row or row['config'].get('playback_helper_for'):
                raise HTTPException(400,'请选择存在的网盘主连接')
            allowed=mode(row['config'])
            if line.enabled and (not row['enabled'] or allowed=='off' or line.mode!='auto' and allowed not in (line.mode,'auto') or line.regional and allowed!='auto'):
                raise HTTPException(409,'指定网盘没有启用这种传输方式，请先检查网盘播放设置')
        return line.model_dump(mode='json')

    @app.put('/api/playback/default-line',dependencies=[Depends(admin)])
    def save_default(line:Line|None=None):
        domain=db.setting('domain',{})
        if not domain.get('enabled') or not domain.get('playback'):
            raise HTTPException(409,'请先配置主播放域名')
        value=validate(line.model_copy(update={'key':'primary-domain','enabled':True})) if line else None
        db.save_setting('playback_primary_line',value)
        db.audit('playback_lines','已保存主播放域名的独立规则' if value else '主播放域名已恢复继承规则')
        return {'ok':True,'message':'已保存主播放域名规则' if value else '主播放域名已恢复继承规则'}

    @app.put('/api/playback/lines/{key}',dependencies=[Depends(admin)])
    def save(key:str,line:Line):
        if key!=line.key:raise HTTPException(400,'请填写有效的线路标识')
        if not line.enabled and (db.setting('playback_startup',{}).get('default_line')==key
                or any(x['line']==key for x in db.setting('domain',{}).get('playback_aliases',[]))):
            raise HTTPException(409,'请先解除默认入口或播放域名的线路绑定')
        replacement=validate(line)
        with db.tx() as conn:
            items=select_locked(conn)
            for index,item in enumerate(items):
                if item['key']==key:
                    items[index]=replacement
                    break
            else:
                if len(items)>=24:raise HTTPException(409,'最多设置24条独立播放线路')
                items.append(replacement)
            write(conn,items)
        return {'ok':True}

    @app.delete('/api/playback/lines/{key}',dependencies=[Depends(admin)])
    def remove(key:str):
        if db.setting('playback_startup',{}).get('default_line')==key:raise HTTPException(409,'请先解除默认入口绑定')
        if any(x['line']==key for x in db.setting('domain',{}).get('playback_aliases',[])):raise HTTPException(409,'此线路已绑定播放域名，请先解除绑定')
        with db.tx() as conn:
            items=select_locked(conn)
            write(conn,[item for item in items if item['key']!=key])
        return {'ok':True}
