"""Convert sorted ip2region ranges to the compact playback table."""
from ipaddress import ip_address

MAGIC=b'JWIP1\0'


def compact(rows,target,family,provinces):
    width=4 if family==4 else 16
    codes={name:i for i,name in enumerate(provinces)}
    aliases=('壮族自治区','回族自治区','维吾尔自治区','自治区','省','市')
    count=0
    previous=None
    with target.open('wb') as table:
        table.write(MAGIC)

        def emit(record):
            start,end,province=record
            table.write(start.to_bytes(width,'big')+end.to_bytes(width,'big')+bytes((province,)))

        for row in rows:
            parts=row.strip().split('|')
            if len(parts)!=7 or parts[6]!='CN':
                continue
            name=parts[3]
            for suffix in aliases:name=name.removesuffix(suffix)
            code=codes.get(name)
            if code is None:
                continue
            lo,hi=map(ip_address,parts[:2])
            start,end=int(lo),int(hi)
            if lo.version!=family or hi.version!=family or end<start or previous and start<=previous[1]:
                raise ValueError('IP data ranges are inconsistent')
            if previous and previous[2]==code and previous[1]+1==start:
                previous=(previous[0],end,code)
                continue
            if previous:
                emit(previous)
                count+=1
            previous=(start,end,code)
        if previous:
            emit(previous)
            count+=1
    if count<1000:raise ValueError('Unexpectedly few mainland IP ranges')
    return count
