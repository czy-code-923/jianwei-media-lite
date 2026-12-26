"""Image requests made by players whose image loader omits the Emby token."""
import hashlib
import hmac
import re
import time

from . import config,db

ITEM_ID=r'[A-Za-z0-9_-]{1,100}'
IMAGE=re.compile(r'Items/('+ITEM_ID+r')/Images/(Primary|Thumb|Backdrop|Banner|Logo|Art|Disc|Screenshot|Box|BoxRear|Menu|Chapter|Thumbnail|LogoLight|LogoLightColor)(?:/(\d{1,3}))?',re.I)
TAG=re.compile(r'([A-Za-z0-9_-]{1,128})\.jw(\d{1,10})\.([0-9a-f]{64})\.([0-9a-f]{32})')
ITEM_READ=re.compile(r'(?:Items(?:/[^/]+)?|Users/'+ITEM_ID+r'/(?:Views|Items(?:/[^/]+)*)|Shows/(?:NextUp|'+ITEM_ID+r'/(?:Seasons|Episodes))|Persons(?:/[^/]+)?|Search/Hints)',re.I)
LIFETIME=6*3600
THUMB_ALIAS='jw-thumb-'
WIDE_ALIAS='jw-wide-'
STILL_ALIAS='jw-still-'


def user_secret(secret,uid):
    version=db.setting('emby-image-acl:'+uid)
    return secret+':'+version if version else secret


def invalidate_user_grants(uid):
    import uuid
    db.save_setting('emby-image-acl:'+uid,uuid.uuid4().hex)


def cast_visibility(value):
    """Remove people from item DTOs and result lists while preserving other metadata."""
    if isinstance(value,list):
        return [cast_visibility(row) for row in value if not isinstance(row,dict) or row.get('Type')!='Person']
    if not isinstance(value,dict):return value
    if value.get('Type')=='Person':return None
    for key in ('People','Cast','Crew'):value.pop(key,None)
    for key in ('Items','SearchHints','Recommendations'):
        if isinstance(value.get(key),list):
            original=len(value[key])
            value[key]=cast_visibility(value[key])
            if isinstance(value.get('TotalRecordCount'),int):value['TotalRecordCount']-=original-len(value[key])
    return value


def signature(secret,connector,item,role,index,tag,expires,session):
    message='\n'.join(('emby-image-v1',str(connector),item,role.lower(),str(index),tag,str(expires),session))
    return hmac.new(secret.encode(),message.encode(),hashlib.sha256).hexdigest()[:32]


def image_tags(data,secret,connector,session):
    # Round the expiration so a client keeps the same cache key between lists.
    expires=(int(time.time())//3600+6)*3600
    def mark(item,role,index,tag):
        if (not isinstance(item,str) or not re.fullmatch(ITEM_ID,item)
                or not isinstance(tag,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}',tag)):return tag
        value=signature(secret,connector,item,role,index,tag,expires,session)
        return f'{tag}.jw{expires}.{session}.{value}'
    def rewrite(row):
        if isinstance(row,list):
            for item in row:rewrite(item)
            return
        if not isinstance(row,dict):return
        item=str(row.get('Id') or row.get('ItemId') or '')
        tags=row.get('ImageTags')
        if (row.get('Type')=='Movie' and not row.get('BackdropImageTags') and isinstance(tags,dict)
                and isinstance(tags.get('Thumb'),str) and re.fullmatch(r'[A-Za-z0-9_-]{1,110}',tags['Thumb'])):
            # Some clients only request Backdrop. Sign an alias to the
            # already stored landscape so Emby needs no second image file.
            row['BackdropImageTags']=[THUMB_ALIAS+tags['Thumb']]
        elif (row.get('Type') in ('Movie','Series') and isinstance(tags,dict) and not tags.get('Thumb')
                and isinstance(row.get('BackdropImageTags'),list) and row['BackdropImageTags']
                and isinstance(row['BackdropImageTags'][0],str)
                and re.fullmatch(r'[A-Za-z0-9_-]{1,110}',row['BackdropImageTags'][0])):
            tags['Thumb']=WIDE_ALIAS+row['BackdropImageTags'][0]
        elif (row.get('Type')=='Episode' and isinstance(tags,dict) and not tags.get('Thumb')
                and isinstance(tags.get('Primary'),str) and re.fullmatch(r'[A-Za-z0-9_-]{1,110}',tags['Primary'])):
            tags['Thumb']=STILL_ALIAS+tags['Primary']
        if isinstance(tags,dict):
            for role,tag in tags.items():tags[role]=mark(item,role,0,tag)
        for field,owner in (('BackdropImageTags',item),('ParentBackdropImageTags',str(row.get('ParentBackdropItemId','')))):
            tags=row.get(field)
            if isinstance(tags,list):row[field]=[mark(owner,'Backdrop',i,tag) for i,tag in enumerate(tags)]
        for field,owner,role in (('PrimaryImageTag',row.get('PrimaryImageItemId') or item,'Primary'),('SeriesPrimaryImageTag',row.get('SeriesId'),'Primary'),
                                 ('AlbumPrimaryImageTag',row.get('AlbumId'),'Primary'),('ParentThumbImageTag',row.get('ParentThumbItemId'),'Thumb'),
                                 ('ParentLogoImageTag',row.get('ParentLogoItemId'),'Logo')):
            if row.get(field):row[field]=mark(str(owner or ''),role,0,row[field])
        for key in ('Items','SearchHints','Recommendations'):
            if isinstance(row.get(key),list):rewrite(row[key])
    rewrite(data)
    return data


def claim(secret,connector,match,tag):
    value=TAG.fullmatch(tag)
    if not secret or not value:return None
    original,expires,session,proof=value.groups()
    now=time.time()
    if not now<=int(expires)<=now+LIFETIME:return None
    item,role,index=match.groups()
    with db.tx() as c:
        row=c.execute("""SELECT s.value AS version FROM emby_playback_sessions p
          LEFT JOIN settings s ON s.key='emby-image-acl:'||p.user_id
          WHERE p.connector_id=%s AND p.token_hash=%s AND p.expires_at>now()""",(connector,session)).fetchone()
    if not row:return None
    expected=signature(secret+':'+row['version'] if row['version'] else secret,connector,item,role,int(index or 0),original,expires,session)
    if not hmac.compare_digest(proof,expected):return None
    return original


def catalog_cover(match):
    """Only fixed category art can be read without an authenticated image tag."""
    from .libraries import CATALOG,automatic_target
    item,role,index=match.groups()
    if role.lower() not in ('primary','thumb','backdrop') or int(index or 0)!=0:return None
    catalog=db.setting('library_catalog_live',[])
    for key,_,_ in CATALOG:
        row=automatic_target(key,catalog)
        if row and row['id']==item:
            curated=config.ROOT/'metadata/library-covers-v2'/f'{key}.jpg'
            legacy=config.ROOT/'metadata/library-covers-v1'/(key+('-portrait' if role.lower()=='primary' else '')+'.jpg')
            return curated if curated.is_file() else legacy if legacy.is_file() else None
    return None
