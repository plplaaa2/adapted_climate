// Verify read-only natural cooling pages, quality, export, localization and stale reads. Related: panel.js, curve_api.py.
const {chromium}=require(process.argv[2]||"playwright");
const assert=require("node:assert/strict"),path=require("node:path");
(async()=>{
  const browser=await chromium.launch({channel:"msedge",headless:true});
  try{
    const page=await browser.newPage(),errors=[];
    page.on("pageerror",e=>errors.push(e.message));
    await page.setContent("<adaptive-floor-heating-panel></adaptive-floor-heating-panel>");
    await page.addScriptTag({path:path.resolve(__dirname,"../../../custom_components/adaptive_floor_heating/frontend/panel.js")});
    await page.evaluate(()=>{
      window.panel=document.querySelector("adaptive-floor-heating-panel");window.calls=[];window.pending=[];window.exports=[];
      const at=1798441200;
      window.rows=Array.from({length:31},(_,i)=>({cycle_id:`natural-${i}`,confirmed_at:at-i*7200,started_at:at-i*7200-3600,
        status:i?"complete":"incomplete",mode:"auto",preset:"home",drop:.24,outdoor_mean:0,start_reason:"PREDICTIVE_START",
        reasons:i?[]:["MISSING_TEMPERATURE","TEMPERATURE_REBOUND"],prediction_applied:false,outdoor_radius_limit:5,
        points:Array.from({length:13},(_,j)=>({at:at-i*7200-3600+j*300,temperature:!i&&j===6?null:23-j*.02,outdoor:0,report_at:at-i*7200-3600+j*300}))}));
      window.hass={language:"ko",connection:{connected:true,subscribeEvents:async()=>()=>{}},config:{unit_system:{temperature:"°C"},time_zone:"Asia/Seoul"},states:{
        "climate.room":{state:"auto",attributes:{temperature:23,current_temperature:22.6,heater_confirmed_on:false,heater_command_pending:null}},
        "climate.other":{state:"auto",attributes:{temperature:23,current_temperature:22.6,heater_confirmed_on:false,heater_command_pending:null}}
      },callService:()=>{throw Error("read-only natural cooling issued a command");},callWS:async q=>{
        if(q.type==="config/entity_registry/list")return ["room","other"].map(id=>({platform:"adaptive_floor_heating",entity_id:`climate.${id}`,unique_id:id}));
        if(q.type==="history/history_during_period")return {};
        if(q.type==="adaptive_floor_heating/curve_memory")return {status:"ready",curves:{}};
        if(q.type==="adaptive_floor_heating/cooling_chart")return {status:"unavailable"};
        if(q.curve_type==="NATURAL_COOLING")window.invalidCurve=true;
        if(q.natural_cooling){
          window.calls.push(q);
          if(window.fail)throw Error("storage unavailable");
          if(window.hold)return await new Promise(resolve=>window.pending.push(resolve));
          const rows=q.entity_id==="climate.other"?[]:window.rows;
          return {status:"ready",records:rows.slice(q.offset,q.offset+q.limit),total:rows.length,snapshot:31,prediction_applied:false};
        }
        if(q.heating_holds)return {status:"ready",rows:[],total:0,snapshot:0};
        if(q.type==="adaptive_floor_heating/curve_cycles")return {status:"ready",cycles:[],total:0,snapshot:0};
        return {};
      }};window.panel.hass=window.hass;
      window.panel.downloadJsonFile=(data,name)=>window.exports.push({data,name});
    });
    await page.waitForFunction(()=>window.panel.naturalStatus==="ready");
    const panel=page.locator("adaptive-floor-heating-panel");
    await panel.locator("#tab-learning").click();
    // Select a stored observation in the common chart/list/detail workspace. Related: panel.js.
    const card=panel.locator("#learning"),natural=card.locator('[data-kind="NATURAL_COOLING"]');
    const records=card.locator(".analysis-record"),detail=card.locator(".analysis-detail");
    assert.equal(await panel.locator(".natural-cooling").count(),0);
    assert.match(await natural.textContent(),/자연냉각수집 31건수집 전용/);
    await natural.click();
    assert.equal(await records.count(),30);
    assert.equal(await card.locator(".analysis-filters").isVisible(),false);
    assert.equal(await card.locator(".learning-metrics").isVisible(),false);
    assert.match(await card.textContent(),/수집 전용.*예측·학습에 사용하지 않음/);
    assert.match(await card.textContent(),/온전한 1시간.*기존 난방 후 관측과 겹치는 구간 제외/);
    assert.match(await detail.textContent(),/온도 누락·관측 공백.*온도 반등/);
    await detail.locator("summary").click();
    assert.equal(await detail.locator("table tr").count(),14);
    const segments=()=>card.locator('[data-learning-series="observed"]').getAttribute("d").then(s=>(s.match(/M/g)||[]).length);
    assert.equal(await segments(),2);
    await records.nth(1).click();
    assert.equal(await segments(),1);
    assert.match(await detail.textContent(),/수집 완료/);
    if(process.argv[3])await card.screenshot({path:process.argv[3],style:"header{position:static!important}"});
    // Preserve the selected observation and its expanded evidence across same-room refreshes. Related: panel.js.
    await records.nth(18).click();
    assert.ok(await card.locator(".analysis-list").evaluate(list=>list.scrollTop>0));
    await detail.locator("summary").click();
    await page.evaluate(()=>window.panel.loadNaturalCooling(true));
    assert.equal(await records.nth(18).getAttribute("aria-pressed"),"true");
    assert.equal(await detail.locator("details").evaluate(node=>node.open),true);
    assert.ok(await card.locator(".analysis-list").evaluate(list=>list.scrollTop>0));
    await card.locator('[data-kind="COOLING"]').click();
    assert.equal(await card.locator(".analysis-filters").isVisible(),true);
    assert.equal(await card.locator('[data-learning-series="observed"]').count(),0);
    await natural.click();
    await card.getByRole("button",{name:"다음",exact:true}).click();
    await page.waitForFunction(()=>window.panel.naturalOffset===30&&window.panel.naturalStatus==="ready");
    assert.equal(await records.count(),1);
    assert.equal(await records.first().getAttribute("data-cycle-key"),"natural-30");
    assert.equal(await page.evaluate(()=>window.calls.at(-1).snapshot),31);
    await panel.locator(".learning-download").click();
    await page.waitForFunction(()=>window.exports.length===1);
    assert.equal(await page.evaluate(()=>window.exports[0].data.natural_cooling.records.length),31);
    assert.equal(await page.evaluate(()=>window.exports[0].data.natural_cooling.prediction_applied),false);
    const copy=require("node:fs").readFileSync(path.resolve(__dirname,"../../../custom_components/adaptive_floor_heating/frontend/panel.en.js"),"utf8");
    await page.addScriptTag({content:copy.replace("export default","window.panel.panelEnglishCopy =")});
    await page.evaluate(async()=>{
      window.hass.language="en";window.hass.config.unit_system.temperature="°F";
      await window.panel.syncPanelLanguage();window.panel.drawCycleAnalysis();
    });
    assert.match(await natural.textContent(),/Natural coolingCollected 31Collection only/);
    assert.equal(await card.locator('[data-kind="COOLING"] b').textContent(),"Post-heating cooling");
    assert.match(await card.textContent(),/Not used for prediction/);
    await detail.locator("summary").click();
    assert.match(await card.textContent(),/32.00 °F/);
    for(const width of [1200,920,390,360]){
      await page.setViewportSize({width,height:1000});
      await page.waitForFunction(inline=>window.panel.shadowRoot.querySelector(".analysis-detail").classList.contains("inline-detail")===inline,width<900);
      assert.ok(await card.evaluate(e=>e.scrollWidth<=e.clientWidth+2));
    }
    await page.evaluate(()=>{window.fail=true;window.panel.loadNaturalCooling(true);});
    await page.waitForFunction(()=>window.panel.naturalStatus==="error");
    assert.match(await card.textContent(),/Could not read/);
    await page.evaluate(()=>{window.fail=false;window.hold=true;});
    await panel.locator(".analysis-refresh").click();
    await page.waitForFunction(()=>window.pending.length===1);
    await page.evaluate(()=>{window.hold=false;window.panel.selectedEntry="other";window.panel.renderState();});
    await page.waitForFunction(()=>window.panel.naturalStatus==="ready"&&window.panel.naturalData.total===0);
    await page.evaluate(()=>window.pending.shift()({status:"ready",records:window.rows,total:31,snapshot:31}));
    assert.equal(await records.count(),0);
    assert.equal(await detail.isVisible(),false);
    assert.equal(await page.evaluate(()=>!!window.invalidCurve),false);
    // The new option is bounded in the browser as well as on the server. Related: config_flow.py.
    await page.evaluate(()=>{
      const root=document.createElement("div");root.className="natural-options-test";window.panel.shadowRoot.append(root);
      window.panel.drawOptions(root,{}, {numbers:[["natural_cooling_start_hour",12,18,1,"h"]],sensors:{},values:{natural_cooling_start_hour:15}},false);
    });
    const option=panel.locator('.natural-options-test input[name="natural_cooling_start_hour"]');
    assert.equal(await option.inputValue(),"15");
    assert.equal(await option.getAttribute("min"),"12");
    assert.equal(await option.getAttribute("max"),"18");
    assert.equal(await option.getAttribute("step"),"1");
    for(const value of ["11","19","15.5"]){await option.fill(value);assert.equal(await option.evaluate(el=>el.checkValidity()),false);}
    await option.fill("18");assert.equal(await option.evaluate(el=>el.checkValidity()),true);
    assert.deepEqual(errors,[]);
    console.log("PASS: natural cooling storage-only pages, gap-safe chart, quality, pagination, full export, Fahrenheit/English, mobile, retry and stale-room isolation; no control commands.");
  }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exit(1);});
