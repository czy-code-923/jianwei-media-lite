"""Child-only decode limits, separate from the API/worker process."""
import os,resource,sys

def main():
    os.nice(15)
    # Modern FFmpeg starts a muxer thread even for one JPEG. glibc's default
    # 8MiB thread stacks can exhaust RLIMIT_DATA before actual pixels use RAM.
    resource.setrlimit(resource.RLIMIT_STACK,(2*1024**2,2*1024**2))
    resource.setrlimit(resource.RLIMIT_DATA,(192*1024**2,192*1024**2))
    resource.setrlimit(resource.RLIMIT_CPU,(20,20))
    if hasattr(os,'sched_getaffinity'):
        allowed=os.sched_getaffinity(0)
        if allowed:os.sched_setaffinity(0,{min(allowed)})
    os.environ['OMP_NUM_THREADS']='1'
    os.environ['OPENBLAS_NUM_THREADS']='1'
    os.execvp('ffmpeg',['ffmpeg',*sys.argv[1:]])

if __name__=='__main__':main()
