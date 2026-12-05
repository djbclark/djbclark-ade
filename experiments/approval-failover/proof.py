"""Loopback-only Raft proof. Synthetic inputs, inert effect markers, no NATS/Paseo."""
import base64, concurrent.futures, http.client, json, pathlib, signal, socket
import subprocess, tempfile, time

ROOT=pathlib.Path(__file__).resolve().parent
enc=lambda v: base64.b64encode((v if isinstance(v,str) else json.dumps(v,sort_keys=True)).encode()).decode()
dec=lambda v: json.loads(base64.b64decode(v))
P='/demo/policy'; A='/demo/approval/one'; B='/demo/approval/two'; C='/demo/approval/three'
def put(k,v): return {'request_put': {'key':enc(k),'value':enc(v)}}
def mod(k,r): return {'key':enc(k),'target':'MOD','result':'EQUAL','mod_revision':str(r)}
def absent(k): return {'key':enc(k),'target':'VERSION','result':'EQUAL','version':'0'}
def reserve():
    s=socket.socket(); s.bind(('127.0.0.1',0)); return s

class Lab:
    def __init__(self,place,members=3):
        with concurrent.futures.ThreadPoolExecutor() as ex:
            sockets=list(ex.map(lambda _:reserve(),range(members*2)))
        self.client,self.peer=[[s.getsockname()[1] for s in part] for part in (sockets[:members],sockets[members:])]
        for s in sockets:s.close()
        self.place=pathlib.Path(place); self.ps={}; self.logs={}
        self.urls=[f'http://127.0.0.1:{p}' for p in self.peer]
        self.initial=','.join(f'n{i}={url}' for i,url in enumerate(self.urls))
    def start(self,i):
        if i not in self.logs: self.logs[i]=(self.place/f'{i}.log').open('wb')
        c=f'http://127.0.0.1:{self.client[i]}'; p=self.urls[i]
        cmd=[str(ROOT/'etcd'),'--name',f'n{i}','--data-dir',str(self.place/f'n{i}'),
             '--listen-client-urls',c,'--advertise-client-urls',c,
             '--listen-peer-urls',p,'--initial-advertise-peer-urls',p,
             '--initial-cluster',self.initial,'--initial-cluster-token','isolated-approval-lab',
             '--heartbeat-interval','100','--election-timeout','1000','--log-level','warn']
        self.ps[i]=subprocess.Popen(cmd,stdout=self.logs[i],stderr=subprocess.STDOUT)
    def stop(self,i):
        p=self.ps[i]
        if p.poll() is None:p.kill()
        p.wait(timeout=4)
    def close(self):
        for i in self.ps:self.stop(i)
        for f in self.logs.values():f.close()
    def call(self,i,path,payload, timeout=2.0):
        c=http.client.HTTPConnection('127.0.0.1',self.client[i],timeout=timeout)
        try:
            c.request('POST',path,json.dumps(payload),{'Content-Type':'application/json'})
            r=c.getresponse(); d=json.loads(r.read())
            if r.status!=200 or 'error' in d: raise RuntimeError((r.status,d))
            return d
        finally:c.close()
    def read(self,i,key,serializable=False,timeout=2):
        d=self.call(i,'/v3/kv/range',{'key':enc(key),'serializable':serializable},timeout)
        if 'kvs' not in d:return None,0
        v=d['kvs'][0];return dec(v['value']),int(v['mod_revision'])
    def txn(self,i,comp,ops,timeout=2):
        return self.call(i,'/v3/kv/txn',{'compare':comp,'success':ops},timeout).get('succeeded',False)
    def add(self,i,k,v):
        assert self.txn(i,[absent(k)],[put(k,v)])
    def leader(self,allowed):
        end=time.monotonic()+12
        while time.monotonic()<end:
            for i in allowed:
                try:
                    s=self.call(i,'/v3/maintenance/status',{},0.5)
                    if s.get('leader')==s['header']['member_id'] and s.get('leader'):
                        self.read(i,P,timeout=.6)
                        return i
                except (OSError,RuntimeError,http.client.HTTPException):pass
            time.sleep(.08)
        raise RuntimeError('no live linearizable leader')
    def attempt(self,i,key,ap,policy,answer,route,timeout=2):
        # Inputs are synthetic; no claim that route authenticates an operator.
        item,ar=ap; epoch,pr=policy
        assert item=={'state':'pending','epoch':epoch['epoch']} and epoch['enabled']
        value={'state':'accepted','answer':answer,'epoch':epoch['epoch']}
        return self.txn(i,[mod(key,ar),mod(P,pr),absent(key+'/effect')],
                     [put(key,value),put(key+'/effect',{'action':'inert-marker','answer':answer})],timeout)

def verify(l):
    flags=[]
    for i in range(3):l.start(i)
    old=l.leader(range(3))
    l.add(old,P,{'epoch':1,'enabled':True})
    for k in [A,B,C]:l.add(old,k,{'state':'pending','epoch':1})
    aa=l.read(old,A); pp=l.read(old,P)
    # Parallel copies of one decision through two stand-in routes. Deliberately
    # ignore the winning response as an application and recover from the ledger.
    with concurrent.futures.ThreadPoolExecutor() as ex:
        requests=[ex.submit(l.attempt,i,A,aa,pp,'allow','nats' if i==old else 'peer') for i in (old,(old+1)%3)]
        assert sum(f.result() for f in requests)==1
    flags.append('dual-route concurrent duplicate: one commit')
    l.stop(old)
    rem=[i for i in range(3) if i!=old]
    successor=l.leader(rem)
    stored=l.read(successor,A)[0]; effect=l.read(successor,A+'/effect')
    assert stored['answer']=='allow' and effect[0]=={'action':'inert-marker','answer':'allow'}
    assert not l.attempt(successor,A,aa,pp,'allow','peer')
    assert not l.attempt(successor,A,aa,pp,'deny','nats')
    assert l.read(successor,A+'/effect')==effect
    flags.append('SIGKILL leader: existing receipt recovered, retries cannot overwrite or fire again')
    assert l.attempt(successor,B,l.read(successor,B),pp,'deny','peer')
    flags.append('two surviving members accept a new decision')
    l.start(old)
    stale=l.read(successor,C)
    assert l.txn(successor,[mod(P,pp[1])],[put(P,{'epoch':2,'enabled':False})])
    assert not l.attempt(successor,C,stale,pp,'allow','peer')
    assert l.read(successor,C+'/effect')==(None,0)
    flags.append('revoked epoch fences a stale approval')
    # Add a fresh, enabled test epoch so lack of quorum is the gate, not revocation.
    now=l.read(successor,P)
    assert l.txn(successor,[mod(P,now[1]),mod(C,stale[1])],
                 [put(P,{'epoch':3,'enabled':True}),put(C,{'state':'pending','epoch':3})])
    current=l.read(successor,P); pending=l.read(successor,C)
    for i in range(3):
        if i!=successor:l.stop(i)
    assert l.read(successor,C,serializable=True)[0]==pending[0]
    try:
        value=l.attempt(successor,C,pending,current,'allow','peer',1.8)
        assert value is False,'minority accepted'
    except (TimeoutError,RuntimeError):pass
    assert l.read(successor,C+'/effect',serializable=True)==(None,0)
    flags.append('one surviving member can show cached pending state but cannot confirm or apply')
    for i in range(3):
        if i!=successor:l.start(i)
    final=l.leader(range(3))
    # An unacknowledged request could commit on recovery in a real system.
    # In this test, reconcile both possibilities and ensure the marker is singular.
    recovered=l.read(final,C)
    if recovered[0]['state']=='pending':
        assert l.attempt(final,C,recovered,l.read(final,P),'allow','peer')
    original=l.read(final,C+'/effect')
    assert original[0]['answer']=='allow'
    assert not l.attempt(final,C,pending,current,'deny','nats')
    assert l.read(final,C+'/effect')==original
    flags.append('quorum recovery reconciles uncertain result; conflicting retry does not reapply')
    return flags

def verify_two(l):
    l.start(0); l.start(1)
    leader=l.leader(range(2))
    l.add(leader,P,{'epoch':1,'enabled':True})
    l.add(leader,A,{'state':'pending','epoch':1})
    l.add(leader,B,{'state':'pending','epoch':1})
    assert l.attempt(leader,A,l.read(leader,A),l.read(leader,P),'allow','nats')
    peer=1-leader
    # A two-voter deployment has service when both cooperate, not one-outage HA.
    l.stop(peer)
    stale=l.read(leader,B,serializable=True)
    policy=l.read(leader,P,serializable=True)
    assert all(stale)
    try:
        assert not l.attempt(leader,B,stale,policy,'allow','peer',1.8)
    except (TimeoutError,RuntimeError):pass
    assert l.read(leader,B+'/effect',serializable=True)==(None,0)
    assert l.read(leader,A+'/effect',serializable=True)[0]['answer']=='allow'

if __name__=='__main__':
    for n in range(3):
        with tempfile.TemporaryDirectory(prefix='approval-failover-') as d:
            l=Lab(d)
            try:
                for case in verify(l):print(f'PASS run {n+1}: {case}',flush=True)
            except Exception:
                for f in l.logs.values():f.flush()
                for p in pathlib.Path(d).glob('*.log'):
                    print(p.name,p.read_text()[-5000:])
                raise
            finally:l.close()

    for n in range(3):
        with tempfile.TemporaryDirectory(prefix='approval-two-voter-') as d:
            l=Lab(d,2)
            try:
                verify_two(l)
                print(f'PASS two-voter run {n+1}: healthy pair accepted; one loss prevented new acceptance',flush=True)
            finally:l.close()
