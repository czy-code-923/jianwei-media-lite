"""Subscription defaults are independent of approved media request dispatch."""
from typing import Literal
from fastapi import Depends
from pydantic import BaseModel
from . import db

Quality=Literal['highest','4320p','2160p','1440p','1080p','720p','576p','480p','any']


def policy():return {'mode':'auto','quality':'highest'}|db.setting('subscription_dispatch',{})

def mode(value):return value.get('execution_mode') or policy()['mode']

class Policy(BaseModel):
    mode:Literal['auto','manual']='auto'
    quality:Quality|None=None

def install(app,admin):
    @app.get('/api/subscriptions/dispatch-policy',dependencies=[Depends(admin)])
    def get():return policy()
    @app.put('/api/subscriptions/dispatch-policy',dependencies=[Depends(admin)])
    def save(body:Policy):
        db.save_setting('subscription_dispatch',policy()|body.model_dump(exclude_none=True));db.audit('subscription_dispatch','已保存追新执行方式和首选画质')
        return {'ok':True,'message':'已保存。新任务使用新默认值，已有等待确认的任务需单独执行。'}
