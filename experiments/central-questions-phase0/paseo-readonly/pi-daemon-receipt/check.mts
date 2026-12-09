import {createRequire} from "node:module";
const require=createRequire(import.meta.url);
'use strict';
const assert = require('node:assert/strict');
const { createServer } = require('node:http');
const { spawn } = require('node:child_process');
const { writeFileSync, mkdirSync } = require('node:fs');
const { createInterface } = require('node:readline');
const { join } = require('node:path');
const home = process.env.HOME, agent = join(home, 'agent');
mkdirSync(agent, {recursive:true});
let calls=0, sawTool=false;
const question='Which fictional tree?';
const toolId='call_fixture_tree_1';
const app=createServer((req,res)=>{
  if (req.method!=='POST'||req.url!=='/v1/chat/completions') { res.writeHead(404).end(); return; }
  let raw='';
  req.on('data', x=>{raw+=x; if(raw.length>200000) req.destroy();});
  req.on('end',()=>{
    let q; try {q=JSON.parse(raw);} catch {res.writeHead(400).end();return;}
    calls++; sawTool=(q.tools??[]).some(t=>t.function?.name==='ask_user_question');
    res.writeHead(200, {'Content-Type':'text/event-stream','Connection':'close'});
    const emit=(delta, finish_reason=null)=>res.write('data: '+JSON.stringify({id:'chatcmpl-fixture',object:'chat.completion.chunk',created:1000000000,model:'fixture',choices:[{index:0,delta,finish_reason}]})+'\n\n');
    emit({role:'assistant'});
    if(calls===1&&sawTool) {
      emit({tool_calls:[{index:0,id:toolId,type:'function',function:{name:'ask_user_question',arguments:JSON.stringify({questions:[{question,header:'Tree',multiSelect:false,options:[{label:'Cedar',description:'A fictional cedar'},{label:'Maple',description:'A fictional maple'}]}]})}}]});
      emit({},'tool_calls');
    } else { emit({content:'Fixture complete'}); emit({},'stop'); }
    res.end('data: [DONE]\n\n');
  });
});
import {readFileSync} from 'node:fs';
import {pathToFileURL} from 'node:url';
import {setTimeout as delay} from 'node:timers/promises';
const s=process.argv[2], root=join(s,'fork12');
const source=(name:string)=>import(pathToFileURL(join(root,'packages/server/src/server',name)).href);
const logger=createRequire(join(root,'package.json'))('pino')({level:'silent'});
let ctx:any, child:any, childExit:any, treeDialog:any, handshake=false, launched=false, witness='', wire:any, pendingTurn:any;
const children:any[]=[]; let producer:any;
try {
 await new Promise<void>((resolve,reject)=>{app.once('error',reject);app.listen(0,'127.0.0.1',resolve);});
 writeFileSync(join(agent,'models.json'),JSON.stringify({providers:{testloop:{baseUrl:'http://127.0.0.1:'+app.address().port+'/v1',api:'openai-completions',apiKey:'synthetic-not-a-credential',models:[{id:'fixture',name:'Fixture',reasoning:false}]}}}),{mode:0o600});
 const {createDaemonTestContext}=await source('test-utils/daemon-test-context.ts');
 const {PiRpcAgentClient}=await source('agent/providers/pi/agent.ts');
 const {PiCliRuntime}=await source('agent/providers/pi/cli-runtime.ts');
 const binary=join(s,'node_modules/.bin/pi');
 const runtime=new PiCliRuntime({logger,command:[binary],requestTimeoutMs:5000,spawnProcess:(spec:any)=>{
   assert.equal(spec.argv[0],binary); assert(spec.argv.includes('rpc'));
   assert(!spec.wrap,'Unexpected launch wrapper');
   child=spawn(binary,[...spec.argv.slice(1),'--provider','testloop','--model','fixture','--extension',join(s,'node_modules/@juicesharp/rpiv-ask-user-question/index.ts'),'--extension',join(s,'observe-question.ts')],{cwd:spec.cwd,env:{PATH:process.env.PATH,HOME:home,TMPDIR:process.env.TMPDIR,PI_CODING_AGENT_DIR:agent},stdio:['pipe','pipe','pipe']});
   const c=child; const rec={child:c,launched:false,handshake:false,stderr:""}; children.push(rec);
   childExit=new Promise(resolve=>c.once('close',resolve));
   c.once('spawn',()=>{rec.launched=true;});
   createInterface({input:child.stdout}).on('line',(line:string)=>{
     let f;try{f=JSON.parse(line);}catch{return;}
     if(f.type==='response'&&f.command==='get_state'&&f.success)rec.handshake=true;
     if(f.type==='extension_ui_request'&&f.method==='select'){treeDialog=f; producer=rec;}
   });
   child.stderr.on('data',(b:any)=>{witness=(witness+b).slice(-4000);rec.stderr=(rec.stderr+b).slice(-4000);});
   return child;
 }});
 const pi=new PiRpcAgentClient({logger,runtime});
 ctx=await createDaemonTestContext({agentClients:{pi},daemonVersion:'0.20.1',mcpEnabled:false,isDev:true,pluginsEnabled:false,relayEnabled:false,resumeOnStartup:false,lazyTerminalWorker:true});
 assert.equal(ctx.daemon.daemon.getListenTarget()?.host,'127.0.0.1');
 ctx.client.subscribeRawMessages((m:any)=>{if(m.type==='agent_permission_request')wire=m.payload;});
 const {workspace}=await ctx.client.createWorkspace({source:{kind:'directory',path:ctx.daemon.staticDir}});
 const row=await ctx.client.createAgent({workspaceId:workspace.id,cwd:ctx.daemon.staticDir,provider:'pi',model:'testloop/fixture'});
 const mgr=ctx.daemon.daemon.agentManager;
 mgr.subscribe((e:any)=>{if(e.type==='agent_stream'&&e.event.type==='permission_requested')pendingTurn=e.event.turnId;},{agentId:row.id,replayState:false});
 await ctx.client.sendMessage(row.id,'Use the question tool for the synthetic test.');
 for(let i=0;i<200&&!(treeDialog&&pendingTurn);i++)await delay(40);
 const view=await ctx.client.fetchAgentTimeline(row.id,{direction:'tail',limit:1});
 const q=view.agent?.pendingPermissions?.[0];
 assert(producer?.launched&&producer.handshake&&producer.child.pid,'Missing independent child or handshake');
 assert(treeDialog&&pendingTurn,JSON.stringify({dialog:!!treeDialog,wire:!!wire,turn:!!pendingTurn,calls,sawTool,observer:witness.includes('RPIV_FIXTURE ')}));
 assert.equal(q?.id,'rpiv-question:'+toolId); assert.equal(q?.kind,'question'); assert.equal(q?.provider,'pi');
 for(const label of ['Cedar','Maple'])assert(JSON.stringify(q.input).includes(label));
 assert(producer.stderr.includes(toolId)); assert.notEqual(treeDialog.id,toolId); assert(sawTool); assert.equal(calls,1);
 console.log(JSON.stringify({childPid:producer.child.pid,handshake:producer.handshake,launches:children.length,fixtureToolId:toolId,rpcDialogId:treeDialog.id,wirePermissionId:q.id,pushSeen:!!wire,turnId:pendingTurn,choices:['Cedar','Maple'],answersSent:0,viewerAuthVerified:false}));
} finally {
 try { if(ctx) await ctx.cleanup(); } finally {
   for(const {child:c} of children) if(c.exitCode===null && c.signalCode===null) c.kill('SIGKILL');
   if(childExit)await Promise.race([childExit,delay(1500)]);
   app.closeAllConnections(); app.close();
 }
}
