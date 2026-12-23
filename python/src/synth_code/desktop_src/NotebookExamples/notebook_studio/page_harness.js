// The packaged Studio page over the real owner bridge, without a browser.
// argv: page html, python, bridge script, project root, owner root, scenario script.
"use strict";
const fs=require("fs"),vm=require("vm"),assert=require("assert/strict"),{spawnSync}=require("child_process");
const [,,pagePath,python,bridge,root,owner,scenarioPath]=process.argv;

class Node {
  constructor(tag="#text",text="") {
    Object.assign(this,{tag,children:[],attrs:{},events:{},style:{},dataset:{},parent:null,own:text,scrollTop:0,
      hidden:false,disabled:false});
    const names=()=>new Set(String(this.className).split(/\s+/).filter(Boolean));
    this.classList={add:name=>{this.className=[...names().add(name)].join(" ");},contains:name=>names().has(name)};
    this.className="";
  }
  append(...items) { for (const item of items.flat(Infinity)) {
    const node=item instanceof Node ? item : new Node("#text",String(item));
    node.parent=this; this.children.push(node); } }
  appendChild(item) { this.append(item); return item; }
  replaceChildren(...items) { this.children=[]; this.append(...items); }
  addEventListener(name,callback) { (this.events[name] ||= []).push(callback); }
  setAttribute(name,value) {
    this.attrs[name]=String(value);
    if (name==="class") this.className=String(value);
    if (name.startsWith("data-")) this.dataset[name.slice(5)]=String(value);
  }
  getAttribute(name) { return this.attrs[name] ?? null; }
  hasAttribute(name) { return name in this.attrs; }
  removeAttribute(name) { delete this.attrs[name]; }
  set textContent(text) { this.children=[]; this.own=String(text); }
  get textContent() { return this.own+this.children.map(child=>child.textContent).join(""); }
  get options() { return this.children.filter(child=>child.tag==="option"); }
  get isConnected() { return true; }
  walk(match) { return this.children.flatMap(child=>[...(match(child) ? [child]:[]),...child.walk(match)]); }
  querySelector(rule) { const tag=/^[a-z]+/.exec(rule)?.[0]; return this.walk(node=>node.tag===tag && !rule.includes("["))[0] || null; }
  querySelectorAll() { return []; }
  matches() { return false; }
  click() { void this.fire("click"); }
  focus() {} select() {} scrollIntoView() {}
  setSelectionRange(start,end) { this.selectionStart=start; this.selectionEnd=end; }
  async fire(name,event={}) {
    for (const callback of this.events[name] || []) callback({target:this,preventDefault(){},...event});
    await settled();
  }
}
const fixed={main:new Node("main"),notice:new Node("div"),toolbar:new Node("header")};
const calls=[],posts=[];
let pending=0;
async function settled() { do { await new Promise(done=>setTimeout(done,0)); } while (pending>0); await new Promise(done=>setTimeout(done,0)); }
function rpc(action,params,project_id) {
  const request={action,params,...(project_id ? {project_id}:{})};
  const reply=spawnSync(python,["-B",bridge,root,owner],{input:JSON.stringify(request),encoding:"utf8"});
  assert.equal(reply.error,undefined);
  calls.push({action,params});
  return JSON.parse(reply.stdout);
}
const drafts=new Map();
global.Node=Node;
global.document={getElementById:id=>fixed[id],createElement:tag=>new Node(tag),createElementNS:(_,tag)=>new Node(tag),
  createTextNode:text=>new Node("#text",text),createDocumentFragment:()=>new Node("#fragment"),compatMode:"CSS1Compat",
  body:new Node("body"),activeElement:new Node("body"),hasFocus:()=>false,addEventListener(){}};
Object.assign(globalThis,{window:globalThis,addEventListener(){},
  requestAnimationFrame:paint=>setTimeout(paint,0),webkit:{messageHandlers:{notebook:{postMessage:async message=>{
  posts.push(message); pending+=1;
  try {
    await new Promise(done=>setTimeout(done,0));
    if (message.type==="saveDraft") { drafts.set(message.key,message.value); return {data:null}; }
    if (message.type==="loadDraft") return {data:drafts.get(message.key) ?? null};
    if (message.type!=="request") return {data:null};
    const reply=rpc(message.action,message.params,message.projectID);
    return reply.error ? reply : {data:reply};
  } finally { pending-=1; }
}}}}});
const page=fs.readFileSync(pagePath,"utf8");
const script=page.slice(page.indexOf("<script>")+8,page.lastIndexOf("</script>"));
vm.runInThisContext(script,{filename:"studio.html"});
const {main,notice}=fixed;
const text=node=>node.textContent;
const find=(match,within=main)=>within.walk(match);
const one=(match,label,within=main)=>{ const hits=find(match,within); assert.equal(hits.length,1,label+" matched "+hits.length); return hits[0]; };
const byLabel=(label,within=main)=>one(node=>node.tag==="button" && text(node)===label,"button "+label,within);
const press=async(label,within=main)=>{ await byLabel(label,within).fire("click"); await settled(); };
const change=async(node,value,name="change")=>{
  node[typeof value==="boolean" ? "checked":"value"]=value;
  await node.fire(name,{target:node}); await settled();
};
const control=label=>one(node=>["select","input"].includes(node.tag) && node.attrs["aria-label"]===label,"control "+label);
const rows=(within=main)=>find(node=>node.tag==="tr" && node.dataset.row,within).map(node=>node.dataset.row);
const rowNode=key=>one(node=>node.tag==="tr" && node.dataset.row===key,"row "+key);
let generation=0;
async function start(panel,patch={},selection=null) {
  const project=rpc("project/overview",{});
  const id="g"+(++generation);
  await Studio.receive({type:"init",position:"inspector",generation:id,project,selection}); await settled();
  await Studio.receive({type:"show",name:panel,patch,generation:id}); await settled();
  return project;
}
const scenario=vm.runInThisContext("(async function(t){"+fs.readFileSync(scenarioPath,"utf8")+"\n})",{filename:"scenario.js"});
scenario({assert,fs,root,main,notice,calls,posts,rpc,start,settled,text,find,one,press,change,control,rows,rowNode,byLabel})
  .then(()=>{ process.stdout.write(JSON.stringify({calls:calls.map(call=>call.action)})); })
  .catch(error=>{ console.error(error.stack+"\nnotice: "+text(notice)+"\npage: "+text(main).slice(0,1500)); process.exitCode=1; });
