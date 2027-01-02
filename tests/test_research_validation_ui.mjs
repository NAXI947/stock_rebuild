import test from "node:test";
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import vm from "node:vm";

class Element {
  constructor(tag){ this.tag=tag; this.children=[]; this.textContent=""; }
  append(...elements){ this.children.push(...elements); }
  add(option){ this.value??=option.value; }
  replaceChildren(...items){ this.children=items; }
  get all(){ return [this,...this.children.flatMap(child=>child.all)]; }
}

test("matrix reads workspace data once and keeps fallback separate", async()=>{
  const window={},screen=new Element("main"),calls=[];
  const js=readFileSync(new URL("../web/research-validation.js",import.meta.url),"utf8");
  vm.runInNewContext(js,{window,document:{createElement:tag=>new Element(tag)},URLSearchParams,
    Option:class {constructor(text,value){this.value=value;}},
    FormData:class {constructor(form){return form.all.filter(el=>el.name).map(el=>[el.name,el.value||""]);}}});
  await window.renderResearchValidation({screen,apiRoot:"/api/v2/workspace",isCurrent:()=>true,
    api:async url=>{
      calls.push(url);
      return {enabled:true,evaluation_version:"v1",rows:[{slot:"14:50",regime:"UNKNOWN",schema_version:"light-observation-v2",
        tier:0,baseline:"WEAKENING",valid:1,samples:1,days:1,coverage:1,continuation:0.75}]};
    }});
  assert.equal(calls.length,1);
  assert.ok(calls[0].startsWith("/api/v2/workspace/research-validation/matrix?"));
  assert.ok(calls[0].includes("window=M30"));
  const table=screen.all.find(e=>e.className==="research-matrix");
  assert.equal(table.children.length,10);
  assert.equal(table.children[0].children.length,5);
  assert.ok(table.children[9].children[4].all.some(el=>el.textContent==="转弱延续 75.00%"));
});
