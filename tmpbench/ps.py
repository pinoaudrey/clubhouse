import sys,os,json,resource,subprocess,time
from pathlib import Path
sys.path.insert(0,sys.argv[1]); tree=Path(sys.argv[2]); import agents
n=[0]; real=subprocess.run
def run(*a,**k): n[0]+=1; return real(*a,**k)
agents.subprocess.run=run
def cpu():
    return sum(r.ru_utime+r.ru_stime for r in map(resource.getrusage,(resource.RUSAGE_SELF,resource.RUSAGE_CHILDREN)))
agents.running_agents([tree]); n[0]=0
c=cpu(); w=time.time(); N=50
for _ in range(N): out=agents.running_agents([tree])
print(sys.argv[3],'processes started per poll',n[0]/N,'cpu ms per poll',round((cpu()-c)*1000/N,1),'wall ms',round((time.time()-w)*1000/N,1))
print([(a.tool,a.surface,a.tty!="",Path(a.cwd).name,a.state) for a in out])
