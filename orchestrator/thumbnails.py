"""Small, authenticated dashboard images from existing metadata."""
import io
import json
import re
from pathlib import Path
from threading import BoundedSemaphore

import httpx
from PIL import Image, ImageOps

from . import config, db, media
from .security import GuardError, digest, local_path

NAME = re.compile(r'[A-Za-z0-9_-]{1,150}\.(?:jpg|png)')
MAX_BYTES = 384 * 1024
SLOTS = BoundedSemaphore(2)


def metadata_folders(identity):
    base = {k: identity[k] for k in ('source','media_type','media_id')}
    variants = [identity]
    if base['media_type']=='tv':
        # Whole-show metadata omits the season key. It is distinct from
        # season 0 in asset_key, even in an otherwise identical identity.
        variants.extend([base|{'season':identity.get('season',0)},base,base|{'season':0},base|{'season':1}])
    else:
        variants.append(base)
    visited=set()
    for item in variants:
        path=config.ROOT/'metadata'/digest(media.asset_key(item))
        if path not in visited:
            visited.add(path)
            yield path
    if base['media_type']=='tv':
        with db.tx() as c:
            mapped=c.execute("""SELECT identity,labels->>'metadata_path' art FROM resources WHERE available AND retired_at IS NULL
                AND identity->>'source'=%s AND identity->>'media_type'='tv' AND identity->>'media_id'=%s
                AND verified_at IS NOT NULL ORDER BY (identity->>'season'=%s) DESC NULLS LAST,verified_at DESC LIMIT 3""",
                (base['source'],str(base['media_id']),str(identity.get('season') or 1))).fetchall()
        for row in mapped:
            path=Path(row['art']) if row['art'] else config.ROOT/'metadata'/digest(media.asset_key(row['identity']))
            if path not in visited:visited.add(path);yield path


def shrink(source):
    with Image.open(source) as image:
        limit=8000000 if image.format=='JPEG' else 2000000
        if image.width*image.height>limit:return None
        image.draft('RGB',(96,144))
        image.thumbnail((96,144),Image.Resampling.LANCZOS)
        result=io.BytesIO()
        ImageOps.exif_transpose(image).convert('RGB').save(result,format='JPEG',quality=76)
        return result.getvalue()


def lookup(identity, poster=''):
    if not SLOTS.acquire(timeout=3):return None
    try:
        return _lookup(identity,poster)
    finally:
        SLOTS.release()


def _lookup(identity,poster):
    root=config.ROOT/'metadata'
    filenames=['poster.jpg']
    if identity['media_type']=='tv' and identity.get('season'):
        filenames.append('season%02d-poster.jpg'%int(identity['season']))
    for folder in metadata_folders(identity):
        for filename in filenames:
            try:
                image=local_path(folder/filename,[root])
                if image.stat().st_size<=8*1024*1024 and (data:=shrink(image)):
                    return data
            except (OSError,ValueError,GuardError,Image.DecompressionBombError):
                pass
        if not poster and identity['source']=='tmdb':
            try:
                path=local_path(folder/'metadata.json',[root])
                if path.stat().st_size<=4*1024*1024:
                    poster=str(json.loads(path.read_text(encoding='utf-8')).get('poster_path') or '').lstrip('/')
            except (OSError,ValueError,GuardError):
                pass
    if identity['source']!='tmdb' or not NAME.fullmatch(poster):return None
    # Public provider artwork only, bounded size and no remote redirects.
    try:
        with httpx.Client(timeout=5,follow_redirects=False,trust_env=False) as client:
            with client.stream('GET','https://image.tmdb.org/t/p/w92/'+poster) as response:
                if response.status_code!=200 or not response.headers.get('content-type','').startswith('image/'):return None
                data=bytearray()
                for chunk in response.iter_bytes():
                    if len(data)+len(chunk)>MAX_BYTES:return None
                    data.extend(chunk)
        return shrink(io.BytesIO(data))
    except (httpx.HTTPError,OSError,ValueError,Image.DecompressionBombError):
        return None
