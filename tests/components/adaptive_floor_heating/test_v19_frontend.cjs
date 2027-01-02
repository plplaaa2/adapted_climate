// Read-only daily comparisons with fake HA. Related: panel.js, morning_optimizer.py.
const {chromium}=require(process.argv[2]||"playwright");
const assert=require("node:assert/strict");
const path=require("node:path");
(async()=>{
  const browser=await chromium.launch({...(process.env.CHROMIUM_PATH?{executablePath:process.env.CHROMIUM_PATH}:{channel:"msedge"}),headless:true});
  try {
    const page=await browser.newPage({viewport:{width:1100,height:1000}});
    const errors=[];page.on("pageerror",e=>errors.push(e.message));
    await page.setContent("<adaptive-floor-heating-panel></adaptive-floor-heating-panel>");
    await page.addScriptTag({path:path.resolve(__dirname,"../../../custom_components/adaptive_floor_heating/frontend/panel.js")});
    await page.evaluate(()=>{
      window.panel=document.querySelector("adaptive-floor-heating-panel");
      window.commands=0;
      window.hass={language:"ko",config:{time_zone:"Asia/Seoul",unit_system:{temperature:"°C"}},
        connection:{connected:true,subscribeEvents:async()=>()=>{}},
        states:{"climate.room":{state:"auto",attributes:{temperature:23,current_temperature:22.7,operation_history_available:true}}},
        callService:()=>{window.commands++},callWS:async q=>{
          if(q.type==="config/entity_registry/list")return [{platform:"adaptive_floor_heating",entity_id:"climate.room",unique_id:"room"}];
          if(q.type==="adaptive_floor_heating/operation_history"){
            if(q.end-q.start<86399)return {status:"ready",events:[]};
            window.query=q;
            if(window.mode==="empty")return {status:"ready",events:[]};
            const start=q.start+7200,at=start+3600;
            const data={applied:false,heating:false,cycle_id:"a",action:"extend",extra:.4,
              started_at:start,deadline:start+21600,temperature:22.7,target:23,floor:22.5,
              support:14,restart_minutes:51.28,penalty:10,candidates:[0,.2,.3,.4,.5].map((extra,i)=>({
                extra,minutes:60+extra*40,risk:.35-i*.07,peak:23.7+extra,end:22.8+extra,low:22.8+extra,
                reason:i===4?"above_target":"ok",trace:window.mode==="legacy"?null:[[0,22.7],[60,23.7+extra],[300,22.8+extra]]}))};
            if(window.mode==="live")Object.assign(data,{heating:true,actual_heating:true,simulation:{
              action:"continue",reason:"coverage",base:"PREDICTIVE_OFF",elapsed:60,review_seconds:118,seconds:118,
              evaluated_at:at,peak_at:at+3600,departure_at:start+21600,peak:23.5,lower:22.5,target:23,upper:23.7,
              departure:22.4,minimum:22.4,cooling_minutes:240,projected_peak:23.58,trace:[[at+3600,23.5],[start+21600,22.4]]}});
            return {status:"ready",events:[{kind:"heater",at:start,data:{on:true}},
              {kind:"morning_v19",at:at-300,data:{...data,heating:true,action:"abstain",reason:"insufficient",candidates:[]}},
              // Exercise both live and legacy reviews. Related: runtime.py, frontend/panel.js.
              {kind:"morning_v19",at,data:{...data,applied:window.mode!=="legacy",until:at+960}},
              {kind:"heater",at:at+2,data:{on:false}},
              {kind:"heater",at:start+21240,data:{on:true}}]};
          }
          if(q.type==="history/history_during_period"){
            if(window.mode==="legacy")throw Error("no recorder");
            const t=Date.parse(q.start_time)/1000;
            return {"climate.room":Array.from({length:73},(_,i)=>({lu:t+300*i,s:"auto",a:{current_temperature:22.6+Math.sin(i/23)}}))};
          }
          return {status:"unavailable",cycles:[],curves:{}};
        }};
      panel.hass=hass;
    });
    await page.waitForFunction(()=>window.panel.v19Id);
    const root=page.locator(".v19");
    await page.locator("#tab-prediction").click();
    // Use the prediction palette and header actions in both themes. Related: panel.js.
    for(const dark of [true,false]){
      assert.ok(await root.evaluate((card,dark)=>{
        const tab=card.closest("#prediction");
        tab.classList.toggle("dark",dark);
        const style=getComputedStyle(card),icon=getComputedStyle(card.querySelector("h2"),"::after");
        return style.getPropertyValue("--accent")===getComputedStyle(tab.querySelector("[data-direction=on]")).getPropertyValue("--accent")
          && icon.maskImage!=="none" && !!card.querySelector(".graph-heading .v-load");
      },dark));
    }
    await root.locator("input").fill("2025-12-27");
    await root.locator(".v-load").click();
    await root.locator("tbody").waitFor({timeout:4000});
    assert.equal(await page.evaluate(()=>query.start),Date.parse("2025-12-26T15:00:00Z")/1000);
    assert.equal(await root.locator("tbody tr").count(),5);
    assert.equal(await root.locator("[data-series]").count(),2);
    assert.match(await root.locator(".v-summary").innerText(),/07:54/);
    assert.match(await root.locator(".v-summary").innerText(),/제어 적용.*03:16/);
    assert.match(await root.locator("tr.selected").innerText(),/84\.58/);
    const line=()=>root.locator('[data-series="forecast"]').getAttribute("d");
    const first=await line();
    await root.locator("tbody button").first().click();
    assert.notEqual(await line(),first);
    assert.match(await root.locator("tbody").innerText(),/V19 선택/);
    await root.locator("select").selectOption({index:0});
    assert.equal(await root.locator("table").count(),0);
    await root.locator("select").selectOption({index:1});
    if(process.argv[3]){
      await page.setViewportSize({width:1100,height:1700});
      await root.evaluate(n=>n.scrollIntoView({block:"center"}));
      await root.screenshot({path:process.argv[3]});
    }
    await page.setViewportSize({width:360,height:800});
    assert.ok(await root.evaluate(n=>n.scrollWidth<=n.clientWidth+2));
    await page.evaluate(async()=>{window.mode="legacy";await panel.loadV19()});
    assert.equal(await root.locator('[data-series="forecast"]').count(),0);
    assert.equal(await root.locator("tbody tr").count(),5);
    await page.evaluate(async()=>{window.mode="live";await panel.loadV19()});
    const card=root.locator(".morning-result");
    assert.match(await card.innerText(),/가동 연장/);
    assert.match(await card.innerText(),/1분 58초/);
    assert.match(await card.innerText(),/22.40 °C/);
    assert.equal(await root.locator("table").count(),0);
    assert.equal(await root.locator('[data-series="forecast"]').count(),1);
    assert.ok(await root.evaluate(n=>n.scrollWidth<=n.clientWidth+2));
    await page.evaluate(async()=>{window.mode="empty";await panel.loadV19()});
    assert.equal(await root.locator("table").count(),0);
    assert.equal(await page.evaluate(()=>commands),0);
    assert.deepEqual(errors,[]);
    console.log("PASS: V19 day, reviews, costs, chart selection, heater observations, legacy, empty, mobile and isolation");
  } finally {await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
