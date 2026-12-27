// Verify the four distinct cooling series and missing-data notices; related: panel.js, curve_api.py.
const assert = require("node:assert/strict"), fs = require("node:fs"), path = require("node:path"), vm = require("node:vm");
class Element {
  constructor(tag) { this.tag=tag;this.children=[];this.style={};this.attributes={};this.clientWidth=700;this.textContent=""; }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children=children; }
  setAttribute(key,value) { this.attributes[key]=value; }
}
let Panel;
const context={HTMLElement:class {},document:{createElement:tag=>new Element(tag),createElementNS:(_,tag)=>new Element(tag)},
  customElements:{get:()=>null,define:(_,cls)=>{Panel=cls;}},console,setTimeout,clearTimeout};
vm.runInNewContext(fs.readFileSync(path.resolve(__dirname,"../../../custom_components/adaptive_floor_heating/frontend/panel.js"),"utf8"),context);
const root=new Element("root"),notice=new Element("p"),button=new Element("button");
const box={querySelector:selector=>({".common-cooling-content":root,".cooling-notice":notice,"button":button})[selector]};
const panel=Object.create(Panel.prototype);
panel.shadowRoot={querySelector:selector=>selector==="#prediction .common-cooling"?box:null};
panel.learningKey="room";panel.learningStatus="ready";panel.panelEnglish=false;
panel._hass={config:{unit_system:{temperature:"°C"}}};
panel.learningData={cooling_chart:{status:"ready",raw_retention_days:120,
  common:[[0,0],[5,-.1],[10,-.2]],mean:[{index:0,value:-.15,samples:3},{index:1,value:-.25,samples:2}],
  current:{values:[-.2,-.4]},previous:{accepted:false,values:[-.1,-.3]}}};
panel.drawCommonCooling();
const chart=root.children[0], paths=chart.children.filter(node=>node.tag==="path");
assert.deepEqual(paths.map(node=>node.attributes["data-cooling-series"]),["공통 곡선","실측 평균","현재 냉각","직전 냉각"]);
assert.match(notice.textContent,/120일/);assert.match(notice.textContent,/학습에서 제외/);
assert.equal(root.children[2].tag,"details");
panel._hass.config.unit_system.temperature="°F";
panel.drawCommonCooling();
assert.equal(root.children[2].children[1].children[1].children[1].textContent,"-0.27 °F");
panel._hass.config.unit_system.temperature="°C";
panel.learningData.cooling_chart={status:"ready",raw_retention_days:120,common:[[0,0]],mean:[],current:null,
  previous:{raw_status:"expired",values:[]}};
panel.drawCommonCooling();
assert.match(notice.textContent,/연속 원본 관측이 없습니다/);
assert.match(notice.textContent,/근거가 부족/);
assert.equal(root.children.length,0);

// A missing cooling endpoint must not hide the existing learning panel.
(async()=>{
  panel.learningRequest=0;panel.isConnected=true;panel.selectedEntry="room";
  panel.registry=[{unique_id:"room",entity_id:"climate.room"}];
  panel.drawLearning=()=>{};panel.renderStateAfterLearning=()=>{};
  panel._hass.callWS=async query=>{
    if(query.type.endsWith("cooling_chart"))throw new Error("old backend");
    return {status:"ready",curves:{}};
  };
  await panel.loadLearning();
  assert.equal(panel.learningStatus,"ready");
  assert.equal(panel.learningData.cooling_chart,null);
  panel._hass.callWS=query=>query.type.endsWith("cooling_chart")
    ? new Promise(()=>{}) : Promise.resolve({status:"ready",curves:{}});
  await panel.loadLearning();
  assert.equal(panel.learningStatus,"ready");
  assert.equal(panel.learningData.cooling_chart.status,"loading");
  console.log("common cooling frontend: ok");
})().catch(error=>{console.error(error);process.exitCode=1;});
