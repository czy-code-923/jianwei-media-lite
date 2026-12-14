"""Public MADREEL navigation format v1 (not an authentication protocol)."""
import base64
import re
from urllib.parse import parse_qs,urlencode,urlsplit,urlunsplit

def route(media_type,media_id,season=0):
    if media_type not in ('movie','tv') or type(media_id) is not int or not 0<media_id<2**53 or type(season) is not int or not 0<=season<=1000:raise ValueError('请提供有效TMDB类型、编号和季数')
    raw=f'1|tmdb|{media_type}|{media_id}|{season}'.encode();mask=bytes((55,161,92,233))
    key=base64.urlsafe_b64encode(bytes(v^mask[i%4] for i,v in enumerate(raw))).decode().rstrip('=')
    return 'https://m.dian115.com/r/'+key


def share_url(text,hrefs=()):
    """Preserve a 115 extraction code supplied separately in the share dialog."""
    found=re.search(r'https://(?:115cdn|115)\.com/s/[A-Za-z0-9]+(?:\?[^\s<>"\[\]\\()，。；]+)?',text+'\n'+'\n'.join(hrefs))
    if not found:raise ValueError('已打开详情但没有有效115链接，请人工核对')
    parts=urlsplit(found[0]);query=parse_qs(parts.query)
    if not any(query.get(k) for k in ('password','receive_code','pwd')):
        codes=set(re.findall(r'(?:提取码|访问码|密码)\s*[:：]?\s*([A-Za-z0-9]{4,12})(?![A-Za-z0-9])',text))
        if len(codes)>1:raise ValueError('分享中出现多个提取码，请人工核对')
        if codes:query['password']=[codes.pop()]
    return urlunsplit((parts.scheme,parts.netloc,parts.path,urlencode(query,doseq=True),''))
