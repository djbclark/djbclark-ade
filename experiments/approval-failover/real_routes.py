"""Repeatable loopback JetStream + pinned Holepunch proof, synthetic effects only."""
import asyncio, json, os, pathlib, sqlite3, subprocess, sys, tempfile, uuid
from proof import Lab, P, reserve

ROOT=pathlib.Path(__file__).resolve().parent
SUBJECT='fixture.approval'
MODE=os.environ.get('ADE_PEER_MODE','loopback-udx')
if MODE not in {'loopback-udx','loopback-noise'}:
    raise SystemExit('explicit loopback fixture required')

def sink(db, key, effect, drop):
    with sqlite3.connect(db,timeout=4) as c:
        c.execute('PRAGMA synchronous=FULL')
        c.execute('CREATE TABLE IF NOT EXISTS effects(id TEXT PRIMARY KEY, effect TEXT NOT NULL, receipt TEXT NOT NULL)')
        c.execute('BEGIN IMMEDIATE')
        row=c.execute('SELECT effect,receipt FROM effects WHERE id=?',(key,)).fetchone()
        if row is None:
            row=(effect,uuid.uuid4().hex)
            c.execute('INSERT INTO effects VALUES(?,?,?)',(key,*row))
        assert row[0]==effect
    # SQLite has committed; deliberately produce no acknowledgment.
    if drop: raise SystemExit(17)
    print(row[1])

def emit_effect(db,key,decision,drop=False):
    return subprocess.run([sys.executable,__file__,'--sink',str(db),key,decision,str(int(drop))],
                           capture_output=True,text=True,timeout=5)

class Peer:
    def __init__(self, process, config, logs, all_children):
        self.ps=process; self.config=config; self.logs=logs; self.all_children=all_children; self.serial=0
    @classmethod
    async def start(cls,file,args,config,log,all_children):
        f=log.open('ab')
        ps=await asyncio.create_subprocess_exec('node',str(config/file),*args,'--transport',MODE,
              stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE,stderr=f,
              env={**os.environ,'ADE_PRIVATE_TEST_NODES':'2'})
        own=cls(ps,config,f,all_children)
        all_children.append(own)
        own.ready=await own.reply()
        assert own.ready['event']=='ready'
        return own
    async def reply(self):
        raw=await asyncio.wait_for(self.ps.stdout.readline(),time_limit())
        assert raw,'peer pipe closed'
        return json.loads(raw)
    async def call(self,op,**fields):
        self.serial+=1
        self.ps.stdin.write((json.dumps({'requestId':str(self.serial),'op':op,**fields})+'\n').encode())
        await self.ps.stdin.drain()
        r=await self.reply()
        assert r.get('requestId')==str(self.serial) and r.get('ok') is True,r
        return r
    async def received(self,key):
        for _ in range(240):
            rows=[x for x in (await self.call('inbox'))['messages'] if x['id']==key]
            assert len(rows)<=1
            if rows:
                assert rows[0]['status']=='recorded',rows
                return rows[0]['body']
            await asyncio.sleep(.075)
        raise AssertionError(f'peer timed out receiving {key}')
    async def kill(self):
        if self.ps.returncode is None:
            self.ps.kill()
        await asyncio.wait_for(self.ps.wait(),4)
        self.logs.close()

def time_limit(): return 22

class Bus:
    def __init__(self,place):
        self.place=place; self.ps=None; self.nc=None
        s=reserve(); self.port=s.getsockname()[1]; s.close()
    async def start(self):
        import nats
        with (self.place/'nats.log').open('ab') as f:
            self.ps=subprocess.Popen([str(ROOT/'nats-server'),'-a','127.0.0.1','-p',str(self.port),
                   '-js','-sd',str(self.place/'js')],stdout=f,stderr=f)
        for _ in range(100):
            assert self.ps.poll() is None
            try:
                rd,wr=await asyncio.wait_for(asyncio.open_connection('127.0.0.1',self.port),.2)
                await rd.readline(); wr.close(); await wr.wait_closed()
                break
            except OSError: await asyncio.sleep(.04)
        self.nc=await nats.connect(f'nats://127.0.0.1:{self.port}',allow_reconnect=False,
                                   connect_timeout=1,error_cb=self.on_error)
        self.js=self.nc.jetstream()
        await self.js.add_stream(name='APPROVALS',subjects=[SUBJECT],max_msg_size=512,max_msgs=64)
        self.pull=await self.js.pull_subscribe(SUBJECT,'fixture-recipient')
    async def on_error(self,error):
        if self.ps and self.ps.poll() is None: print('NATS callback:',type(error).__name__,file=sys.stderr)
    async def publish(self,body):
        ack=await self.js.publish(SUBJECT,body.encode(),timeout=3)
        assert ack.stream=='APPROVALS' and ack.seq>0
    async def get(self):
        msgs=await self.pull.fetch(1,timeout=4)
        assert len(msgs)==1
        return msgs[0]
    async def stop_server(self):
        if self.ps and self.ps.poll() is None:
            self.ps.kill(); self.ps.wait(timeout=5)
        if self.nc and not self.nc.is_closed: await self.nc.close()

def env_body(key,answer):
    return json.dumps({'id':key,'answer':answer,'epoch':1},sort_keys=True,separators=(',',':'))

def accept(l,index,body,snapshot):
    d=json.loads(body)
    assert set(d)=={'id','answer','epoch'} and d['id'] in {'a','b','c','d'}
    assert d['answer'] in {'allow','deny'} and d['epoch']==1
    key='/real/approval/'+d['id']
    prior,policy=snapshot[d['id']]
    return l.attempt(index,key,prior,policy,d['answer'],'transport-result')

async def verify(peer_project):
    with tempfile.TemporaryDirectory(prefix='ade-two-real-routes-') as work:
        place=pathlib.Path(work); children=[]
        l=Lab(place); n=Bus(place)
        try:
            for i in range(3): l.start(i)
            leader=l.leader(range(3))
            l.add(leader,P,{'epoch':1,'enabled':True})
            snapshot={}
            for ident in ('a','b','c','d'):
                k='/real/approval/'+ident
                l.add(leader,k,{'state':'pending','epoch':1})
                snapshot[ident]=(l.read(leader,k),l.read(leader,P))
            await n.start()
            boot=await Peer.start('bootstrap.mjs',[],peer_project,place/'boot.log',children)
            topic=uuid.uuid4().hex*2
            async def peer(name):
                return await Peer.start('peer.mjs',['--store',str(place/name),'--bootstrap',
                    boot.ready['bootstrap'],'--topic',topic],peer_project,place/f'{name}.log',children)
            a=await peer('sender'); b=await peer('recipient')
            for p,q in [(a,b),(b,a)]:
                await p.call('pair',peerKey=q.ready['peerKey'],feedKey=q.ready['feedKey'])
            # Both actual routes carry exactly the same serialized decision.
            body=env_body('a','allow')
            await asyncio.gather(n.publish(body),a.call('send',id='a',body=body))
            nm,pm=await asyncio.gather(n.get(),b.received('a'))
            assert nm.data.decode()==pm==body
            one,two=await asyncio.gather(asyncio.to_thread(accept,l,leader,nm.data.decode(),snapshot),
                    asyncio.to_thread(accept,l,(leader+1)%3,pm,snapshot))
            assert sorted([one,two])==[False,True]
            await nm.ack_sync(timeout=3)
            assert l.read(leader,'/real/approval/a/effect')[0]['answer']=='allow'
            print('PASS identical JetStream and peer deliveries committed one ledger decision',flush=True)
            # Lose only the receipt from an independent sink, then repeat identical effect.
            k='/real/approval/a'
            decision=l.read(leader,k)[0]['answer']; db=place/'sink.db'
            dropped=emit_effect(db,k,decision,True)
            assert dropped.returncode==17 and dropped.stdout==''
            with sqlite3.connect(db) as c:
                original=c.execute('SELECT receipt FROM effects WHERE id=?',(k,)).fetchone()[0]
            replay=emit_effect(db,k,decision)
            assert replay.returncode==0 and replay.stdout.strip()==original
            conflict=emit_effect(db,k,'deny')
            assert conflict.returncode!=0
            with sqlite3.connect(db) as c:
                assert c.execute('SELECT count(*) FROM effects WHERE id=?',(k,)).fetchone()[0]==1
                assert c.execute('SELECT effect,receipt FROM effects WHERE id=?',(k,)).fetchone()==(decision,original)
            print('PASS independent sink committed before dropped reply; retry recovered the original receipt',flush=True)
            # Pause the peer recipient. JetStream accepts independently, then
            # the restarted peer's real replicated log replays the same bytes.
            ids={k:b.ready[k] for k in ('peerKey','feedKey')}
            await b.kill()
            body=env_body('b','allow')
            await asyncio.gather(n.publish(body),a.call('send',id='b',body=body))
            nm=await n.get(); assert nm.data.decode()==body
            assert accept(l,leader,nm.data.decode(),snapshot)
            await nm.ack_sync(timeout=3)
            b=await peer('recipient')
            assert {k:b.ready[k] for k in ids}==ids
            pm=await b.received('b'); assert pm==body and not accept(l,leader,pm,snapshot)
            print('PASS JetStream alone committed while peer was down; replicated replay deduped after peer restart',flush=True)
            # Kill broker and Raft leader, but keep an independent shared majority.
            await n.stop_server()
            try:
                rd,wr=await asyncio.open_connection('127.0.0.1',n.port)
            except ConnectionRefusedError:pass
            else:
                wr.close(); await wr.wait_closed(); raise AssertionError('broker still listening')
            l.stop(leader); nxt=l.leader([i for i in range(3) if i!=leader])
            body=env_body('c','deny'); await a.call('send',id='c',body=body)
            pm=await b.received('c')
            assert pm==body and accept(l,nxt,pm,snapshot)
            assert l.read(nxt,'/real/approval/c')[0]['answer']=='deny'
            print('PASS peer alone committed with broker and previous authority leader killed',flush=True)
            before=l.read(nxt,P)
            from proof import mod,put
            assert l.txn(nxt,[mod(P,before[1])],[put(P,{'epoch':2,'enabled':False})])
            body=env_body('d','allow'); await a.call('send',id='d',body=body)
            pm=await b.received('d')
            assert pm==body and not accept(l,nxt,pm,snapshot)
            assert l.read(nxt,'/real/approval/d/effect')==(None,0)
            print('PASS peer replay cannot authorize after owner epoch is revoked',flush=True)
        except BaseException:
            for f in place.glob('*.log'):
                print(f.name,f.read_text()[-1800:],file=sys.stderr)
            raise
        finally:
            for c in reversed(children): await c.kill()
            await n.stop_server()
            l.close()

if __name__=='__main__':
    if sys.argv[1]=='--sink':
        sink(pathlib.Path(sys.argv[2]),sys.argv[3],sys.argv[4],sys.argv[5]=='1')
    else:
        asyncio.run(verify(pathlib.Path(sys.argv[1]).resolve()))
