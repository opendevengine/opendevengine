import {test} from 'node:test';
import assert from 'node:assert/strict';
import {execFileSync} from 'node:child_process';
import {mkdtempSync,readFileSync,rmSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {fileURLToPath} from 'node:url';
import {createBrowser,install,input,settle,visibleText} from './dom.mjs';
import {createAskPanel} from '../../opendevengine/web/ask.js';

const bridge=fileURLToPath(new URL('./ask-service-bridge.py',import.meta.url));
const html=readFileSync(new URL('../../opendevengine/web/index.html',import.meta.url),'utf8');

async function exercise(fn) {
  const dir=mkdtempSync(join(tmpdir(),'ask-inline-'));
  const call=(path,method='GET',body)=>{
    const url=new URL(path,'http://localhost');
    return JSON.parse(execFileSync(process.env.OPENDEVENGINE_TEST_PYTHON || 'python3',
      [bridge,dir],{input:JSON.stringify({path:url.pathname,query:url.search.slice(1),method,body}),encoding:'utf8'}));
  };
  try {
    const seed=call('/test/seed','POST').body;
    const hash=`#/ask/${seed.conversation.id}`;
    const b=createBrowser(html,{hash,respond:(m,u,o)=>call(u,m,o.body?JSON.parse(o.body):undefined)});
    install(b);b.window.confirm=()=>true;
    const ui=await createAskPanel({host:b.document.getElementById('view-ask')});
    await settle(30);
    const button=(name)=>{
      if(name==='Advanced plan editor') ui.panel.querySelector('.prompt-advanced')?.setAttribute('open','');
      return ui.panel.querySelectorAll('button').find(n=>n.textContent===name);
    };
    const editor=()=>ui.panel.querySelector('.inline-plan-editor');
    const goal=()=>editor().querySelectorAll('label').find(n=>n.textContent.startsWith('goal')).querySelector('textarea');
    await fn({seed,hash,b,ui,call,button,editor,goal});
  } finally {rmSync(dir,{recursive:true,force:true});}
}

test('inline plan edits save an immutable version without leaving the conversation', async()=>exercise(async({seed,hash,b,ui,call,button,editor,goal})=>{
  assert.equal(editor().hidden,true);
  assert.ok(button('Advanced plan editor'));
  button('Advanced plan editor').click();await settle(30);
  assert.equal(b.window.location.hash,hash);
  assert.equal(editor().hidden,false);
  assert.equal(goal().value,seed.plan.version.content.goal);
  assert.equal(button('Start session').disabled,true);
  assert.equal(ui.panel.querySelector('.composer-v2').hidden,true);
  input(goal(),'Inline edited goal');
  button('Save immutable version').click();await settle(30);
  const latest=call(`/api/plans/${seed.plan.id}`).body;
  assert.equal(latest.version.version,seed.plan.version.version+1);
  assert.equal(latest.version.content.goal,'Inline edited goal');
  assert.equal(call(`/api/plans/${seed.plan.id}?version_id=${seed.plan.version.id}`).body.version.content.goal,seed.plan.version.content.goal);
  assert.equal(b.window.location.hash,hash);
  assert.equal(editor().hidden,true);
  assert.equal(ui.panel.querySelector('.composer-v2').hidden,false);
  assert.match(visibleText(ui.panel),/Inline edited goal/);
}));

test('inline version conflict keeps edits and discard reloads the latest saved version', async()=>exercise(async({seed,hash,b,call,button,editor,goal})=>{
  button('Advanced plan editor').click();await settle(30);
  input(goal(),'Unsaved local edit');
  const external=structuredClone(seed.plan.version.content);
  external.goal='Other tab edit';
  const saved=call(`/api/plans/${seed.plan.id}/versions`,'POST',{content:external,parent_version_id:seed.plan.version.id});
  assert.equal(saved.status,201);
  button('Save immutable version').click();await settle(30);
  assert.equal(goal().value,'Unsaved local edit');
  assert.equal(editor().hidden,false);
  assert.equal(call(`/api/plans/${seed.plan.id}`).body.version.content.goal,'Other tab edit');
  button('Discard plan edits').click();await settle(30);
  assert.equal(b.window.location.hash,hash);
  assert.equal(editor().hidden,true);
  button('Advanced plan editor').click();await settle(30);
  assert.equal(goal().value,'Other tab edit');
}));

test('inline editing does not discard an unsent conversation draft', async()=>exercise(async({ui,button,editor})=>{
  const prompt=ui.panel.querySelector('.composer-v2 textarea');
  input(prompt,'Keep this unsent request');
  button('Advanced plan editor').click();await settle(30);
  assert.equal(editor().hidden,true);
  assert.equal(prompt.value,'Keep this unsent request');
  assert.match(visibleText(ui.panel),/Finish or resolve the current message/);
}));


test('normal conversation presents a readable prompt and refines through one composer', async()=>exercise(async({ui,b,button,editor})=>{
  const card=ui.panel.querySelector('.prompt-card');
  assert.ok(card);
  assert.match(visibleText(card),/Implementation prompt/);
  assert.match(visibleText(card),/Bound delivery retries/);
  assert.match(visibleText(card),/Preserve mail/);
  const advanced=card.querySelector('.prompt-advanced');
  assert.ok(advanced);assert.equal(advanced.getAttribute('open'),null);
  assert.ok(advanced.querySelectorAll('button').find(n=>n.textContent==='Advanced plan editor'));
  assert.equal(editor().hidden,true);
  button('Refine prompt').click();await settle();
  assert.equal(editor().hidden,true);
  assert.equal(ui.panel.querySelector('.composer-v2').hidden,false);
  assert.match(visibleText(ui.panel),/Describe the changes you want/);
  assert.equal(b.document.activeElement,ui.panel.querySelector('.composer-v2 textarea'));
}));


test('Edit prompt shows a single document and queues a pinned refinement', async()=>exercise(async({seed,hash,b,ui,call,button,editor})=>{
  button('Edit prompt').click();await settle();
  assert.equal(b.window.location.hash,hash);
  assert.equal(editor().hidden,false);
  assert.equal(editor().querySelectorAll('textarea').length,1);
  assert.equal(ui.panel.querySelector('.composer-v2').hidden,true);
  const field=editor().querySelector('textarea');
  assert.match(field.value,/Bound delivery retries/);
  assert.match(field.value,/Preserve mail/);
  assert.equal(button('Start session').disabled,true);
  const edited='Bound delivery retries\n\n- Preserve mail\n- Add backoff';
  input(field,edited);
  button('Save prompt').click();await settle(30);
  const conversation=call(`/api/conversations/${seed.conversation.id}`).body;
  assert.equal(conversation.runs.length,1);
  assert.equal(conversation.runs[0].intent,'refine');
  assert.equal(conversation.messages.find(m=>m.role==='user').content,edited);
  assert.equal(call(`/api/plans/${seed.plan.id}`).body.version.id,seed.plan.version.id);
  assert.equal(b.window.location.hash,hash);
  assert.equal(editor().hidden,true);
  assert.equal(button('Start session').disabled,true);
  call(`/api/answer-runs/${conversation.runs[0].id}/cancel`,'POST',{});
}));

test('Edit prompt preserves text when the version changed, and can discard safely', async()=>exercise(async({seed,hash,b,ui,call,button,editor})=>{
  button('Edit prompt').click();await settle();
  const field=editor().querySelector('textarea');
  input(field,'Unsaved prompt edits');
  const newer=structuredClone(seed.plan.version.content);newer.goal='Newer saved goal';
  assert.equal(call(`/api/plans/${seed.plan.id}/versions`,'POST',{content:newer,parent_version_id:seed.plan.version.id}).status,201);
  button('Save prompt').click();await settle(30);
  assert.equal(field.value,'Unsaved prompt edits');
  assert.equal(editor().hidden,false);
  assert.equal(call(`/api/conversations/${seed.conversation.id}`).body.runs.length,0);
  button('Discard prompt edits').click();await settle();
  assert.equal(editor().hidden,true);
  assert.equal(b.window.location.hash,hash);
  assert.match(visibleText(ui.panel),/Newer saved goal/);
}));
