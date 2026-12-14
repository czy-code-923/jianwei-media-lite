"""Real-binary CI workloads; synthetic media and a local BT peer, no providers."""
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import time
import urllib.parse
import urllib.request


def http(url,body=None,headers=None):
    headers=headers or {}
    if isinstance(body,dict):
        body=json.dumps(body).encode();headers={'Content-Type':'application/json',**headers}
    with urllib.request.urlopen(urllib.request.Request(url,data=body,headers=headers),timeout=30) as response:
        raw=response.read()
        return json.loads(raw) if raw and raw[:1] in (b'{',b'[') else raw


def emby_library(manager,count=300):
    base='http://127.0.0.1:13296/emby'
    password=secrets.token_urlsafe(32)
    http(base+'/Startup/Configuration',{'UICulture':'zh-CN','MetadataCountryCode':'CN','PreferredMetadataLanguage':'zh'})
    http(base+'/Startup/User')
    http(base+'/Startup/User',{'Name':'ci-admin','Password':password})
    http(base+'/Startup/Complete',{})
    header={'X-Emby-Authorization':'MediaBrowser Client="Lite CI", Device="CI", DeviceId="lite-isolation", Version="0.1.0"'}
    auth=http(base+'/Users/AuthenticateByName',{'Username':'ci-admin','Pw':password},header)
    header={'X-Emby-Token':auth['AccessToken']}
    sample=manager.runtime/'data/library/ci-sample.mp4'
    manager.compose('exec','-T','lite','ffmpeg','-nostdin','-v','error','-f','lavfi','-i','color=c=blue:s=320x240:r=1','-frames:v','2','-threads','1','-c:v','mpeg4','/data/library/ci-sample.mp4')
    folder=sample.parent/'CIWorkload';folder.mkdir()
    for index in range(count):
        item=folder/('LiteFixture '+str(index)+' (2024)');item.mkdir()
        os.link(sample,item/'movie.mp4')
        (item/'movie.nfo').write_text('<movie><title>LiteFixture '+str(index)+'</title><year>2024</year><plot>Isolated local synthetic media fixture.</plot></movie>')
    opts={'ContentType':'movies','PreferredMetadataLanguage':'zh','MetadataCountryCode':'CN',
        'EnableRealtimeMonitor':False,'EnableChapterImageExtraction':False,'ExtractChapterImagesDuringLibraryScan':False,
        'EnableMarkerDetection':False,'EnableMarkerDetectionDuringLibraryScan':False,'AutoGenerateChapters':False,
        'SaveLocalThumbnailSets':False,'ThumbnailImagesIntervalSeconds':-1,'SaveLocalMetadata':False,
        'PathInfos':[{'Path':'/media/jianwei/CIWorkload'}],
        'TypeOptions':[{'Type':'Movie','MetadataFetchers':[],'ImageFetchers':[],'MetadataFetcherOrder':[],'ImageFetcherOrder':[]}]}
    http(base+'/Library/VirtualFolders',{'Name':'CIWorkload','CollectionType':'movies','RefreshLibrary':False,'Paths':['/media/jianwei/CIWorkload'],'LibraryOptions':opts},header)
    began=time.monotonic();http(base+'/Library/Refresh',{},header)
    total=0
    while time.monotonic()-began<240:
        result=http(base+'/Items?Recursive=true&IncludeItemTypes=Movie&Limit=1&EnableTotalRecordCount=true',headers=header)
        total=result.get('TotalRecordCount',0)
        if total>=count:break
        time.sleep(2)
    if total<count:raise RuntimeError('Emby local fixture index incomplete: '+str(total))
    return {'indexed_movies':total,'seconds':round(time.monotonic()-began,2),'media':'300 synthetic two-frame clips and local NFO; no real film or metadata-provider acceptance'},auth['AccessToken']


def bencode(value):
    if isinstance(value,int):return b'i'+str(value).encode()+b'e'
    if isinstance(value,bytes):return str(len(value)).encode()+b':'+value
    if isinstance(value,list):return b'l'+b''.join(bencode(x) for x in value)+b'e'
    return b'd'+b''.join(bencode(key)+bencode(value[key]) for key in sorted(value))+b'e'


PEER=r'''
import socket,struct,sys,threading,time
infohash=bytes.fromhex(sys.argv[1]);piece=bytes(range(256))*1024
def receive(s,n):
 data=b''
 while len(data)<n:
  part=s.recv(n-len(data))
  if not part:raise EOFError()
  data+=part
 return data
def serve(s):
 try:
  s.settimeout(60);hello=receive(s,68)
  if hello[28:48]!=infohash:return
  s.sendall(b'\x13BitTorrent protocol'+b'\0'*8+infohash+b'-JWCI01-123456789012')
  s.sendall(struct.pack('>IB',33,5)+b'\xff'*32+struct.pack('>IB',1,1))
  while True:
   size=struct.unpack('>I',receive(s,4))[0]
   if not size:continue
   if size>65536:raise ValueError('message too large')
   msg=receive(s,size)
   if msg[0]==6:
    index,begin,length=struct.unpack('>III',msg[1:])
    if index>=256 or not 0<length<=16384 or begin+length>len(piece):raise ValueError('range')
    s.sendall(struct.pack('>IBII',9+length,7,index,begin)+piece[begin:begin+length]);time.sleep(length/(2*1024**2))
 except (OSError,EOFError,ValueError):pass
 finally:s.close()
server=socket.socket();server.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);server.bind(('0.0.0.0',6881));server.listen()
print('FIXTURE_PEER_READY',flush=True)
while True:
 sock,_=server.accept();threading.Thread(target=serve,args=(sock,),daemon=True).start()
'''.replace(chr(92)*2,chr(92))


def qbit(cookie,path,fields=None):
    base='http://127.0.0.1:13201'
    body=urllib.parse.urlencode(fields).encode() if fields is not None else None
    return http(base+'/api/v2/'+path,body,{'Cookie':cookie,'Referer':base,'Content-Type':'application/x-www-form-urlencoded'})


def start_torrent(manager,cookie,external_peer=None):
    folder=manager.runtime/'ci-fixture';folder.mkdir(mode=0o755,exist_ok=True)
    (folder/'peer.py').write_text(PEER)
    piece=bytes(range(256))*1024
    info={b'name':b'fixture.bin',b'piece length':len(piece),b'length':64*1024**2,b'pieces':hashlib.sha1(piece).digest()*256,b'private':1}
    key=hashlib.sha1(bencode(info)).hexdigest();torrent=bencode({b'info':info})
    if external_peer is None:
        subprocess.run(['docker','run','-d','--name','jw-validation-peer','--network','jianwei-lite_default','--memory','96m','--cpus','0.2','--read-only','--cap-drop','ALL','--security-opt','no-new-privileges:true','--user','10004:10004','-v',str(folder)+':/fixture:ro','--entrypoint','python',manager.env()['JW_IMAGE'],'/fixture/peer.py',key],check=True,stdout=subprocess.DEVNULL)
        for _ in range(30):
            logs=subprocess.run(['docker','logs','jw-validation-peer'],capture_output=True,text=True,check=True)
            if 'FIXTURE_PEER_READY' in logs.stdout:break
            time.sleep(.1)
        else:raise RuntimeError('local peer fixture failed to boot')
        peer=json.loads(subprocess.run(['docker','inspect','jw-validation-peer'],capture_output=True,text=True,check=True).stdout)[0]['NetworkSettings']['Networks']['jianwei-lite_default']['IPAddress']+':6881'
    else:peer=external_peer
    boundary='LiteCI'+secrets.token_hex(8)
    body=b''
    for name,value in {'savepath':'/data/downloads/ci-bt','autoTMM':'false','stopped':'false'}.items():
        body+=('--'+boundary+'\r\nContent-Disposition: form-data; name="'+name+'"\r\n\r\n'+value+'\r\n').encode()
    body+=('--'+boundary+'\r\nContent-Disposition: form-data; name="torrents"; filename="fixture.torrent"\r\nContent-Type: application/x-bittorrent\r\n\r\n').encode()+torrent+('\r\n--'+boundary+'--\r\n').encode()
    http('http://127.0.0.1:13201/api/v2/torrents/add',body,{'Cookie':cookie,'Referer':'http://127.0.0.1:13201','Content-Type':'multipart/form-data; boundary='+boundary})
    time.sleep(1)
    qbit(cookie,'torrents/addPeers',{'hashes':key,'peers':peer})
    return {'hash':key,'piece':piece,'started':time.monotonic(),'owns_peer':external_peer is None}


def finish_torrent(manager,cookie,fixture):
    state=[]
    for _ in range(90):
        state=qbit(cookie,'torrents/info?hashes='+fixture['hash'])
        if state and state[0]['progress']==1:break
        time.sleep(1)
    else:raise RuntimeError('local BT payload incomplete: '+str([(x.get('state'),x.get('progress')) for x in state]))
    digest=hashlib.sha256()
    for _ in range(256):digest.update(fixture['piece'])
    check="import hashlib;from pathlib import Path;p=Path('/data/downloads/ci-bt/fixture.bin');h=hashlib.sha256();f=p.open('rb');\nwhile chunk:=f.read(1024*1024):h.update(chunk)\nassert p.stat().st_size==64*1024**2 and h.hexdigest()=="+repr(digest.hexdigest())+";print('PAYLOAD_VERIFIED')"
    assert 'PAYLOAD_VERIFIED' in manager.compose('exec','-T','lite','python','-c',check,capture_output=True,text=True).stdout
    if fixture.get('owns_peer',True):subprocess.run(['docker','rm','-f','jw-validation-peer'],check=True,stdout=subprocess.DEVNULL)
    return {'bytes':64*1024**2,'sha256_verified':True,'seconds':round(time.monotonic()-fixture['started'],2),'state':state[0]['state'],
        'scope':'real qBittorrent protocol/hash/disk IO against an external local CI peer; no PT-site authorization or real media acquisition'}
