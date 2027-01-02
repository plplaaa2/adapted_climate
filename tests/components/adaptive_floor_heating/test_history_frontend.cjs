// Verify HA history decoding, gaps, selection races and responsive plots; related: frontend/panel.js.
// Usage: node test_history_frontend.cjs <path-to-playwright-module> [screenshot-path]
const {chromium} = require(process.argv[2] || "playwright");
const assert = require("node:assert/strict");
const path = require("node:path");
(async () => {
  const browser = await chromium.launch({channel:"msedge",headless:true});
  try {
    const page = await browser.newPage();
    const errors = [];page.on("pageerror",error => errors.push(error.message));
    await page.setViewportSize({width:1024,height:1300});
    await page.setContent("<adaptive-floor-heating-panel></adaptive-floor-heating-panel>");
    await page.addScriptTag({path:path.resolve(__dirname,"../../../custom_components/adaptive_floor_heating/frontend/panel.js")});
    await page.evaluate(() => {
      window.panel=document.querySelector("adaptive-floor-heating-panel");
      window.calls=[];window.pending=[];
      window.registry=[{platform:"adaptive_floor_heating",entity_id:"climate.living",unique_id:"living"},{platform:"adaptive_floor_heating",entity_id:"climate.bedroom",unique_id:"bedroom"}];
      const state={state:"auto",attributes:{current_temperature:22.6,temperature:23,heater_confirmed_on:false,heater_command_pending:null,faults:[]}};
      window.hass={config:{unit_system:{temperature:"°C"},time_zone:"Asia/Seoul"},connection:{connected:true,subscribeEvents:async callback => {window.registryEvent=callback;return ()=>{};}},states:{"climate.living":state,"climate.bedroom":state},callService:()=>{throw Error("history must not control heating");},callWS:async command => {
        if(command.type==="config/entity_registry/list")return window.registry;
        if(command.type==="adaptive_floor_heating/curve_memory")return {status:"unavailable",curves:{}};
        if(command.type==="adaptive_floor_heating/curve_cycles")return {status:"unavailable",cycles:[]};
        if(command.type==="adaptive_floor_heating/cooling_chart")return {status:"unavailable"};
        window.calls.push(command);
        if(window.failHistory)throw Error("unavailable API");
        if(window.holdHistory)return await new Promise(resolve=>window.pending.push({command,resolve}));
        if(window.emptyHistory)return {};
        const t=Date.parse(command.start_time)/1000;
        return {[command.entity_ids[0]]:[
          {s:"auto",lu:t,a:{current_temperature:21.8,temperature:23,heater_confirmed_on:false}},
          {s:"heat",lu:t+3600,a:{current_temperature:22,temperature:23,heater_confirmed_on:true}},
          {s:"auto",lu:t+7200,a:{current_temperature:22.5,temperature:23,heater_confirmed_on:false}},
          {s:"unavailable",lu:t+10800,a:{current_temperature:99,temperature:99,heater_confirmed_on:true}},
          {s:"auto",lu:t+14400,a:{current_temperature:22.8,temperature:23,heater_confirmed_on:false}},
          {s:"auto",lu:t+18000,a:{current_temperature:22.6,temperature:23,heater_confirmed_on:false}},
        ]};
      }};
      window.panel.hass=window.hass;
    });
    const panel=page.locator("adaptive-floor-heating-panel");
    const graph=panel.locator("#dashboard .graph");
    await page.waitForFunction(()=>window.panel.historyStatus==="ready");
    const command=await page.evaluate(()=>window.calls[0]);
    assert.equal(command.type,"history/history_during_period");
    assert.deepEqual(command.entity_ids,["climate.living"]);
    assert.equal(command.significant_changes_only,false);assert.equal(command.no_attributes,false);assert.equal(command.minimal_response,false);
    assert.equal(Date.parse(command.end_time)-Date.parse(command.start_time),12*3600000);
    assert.equal(await graph.locator("svg [data-heater=true]").count(),1);
    assert.equal(await graph.locator("svg [data-heater=unknown]").count(),1);
    const trace=await graph.locator("[data-series=current]").getAttribute("d");
    assert.equal((trace.match(/M/g)||[]).length,2);
    assert.equal(await page.evaluate(()=>window.panel.historyRows.some(row=>row.current===99)),false);
    await page.evaluate(()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve))));
    await graph.locator(".history-chart svg").scrollIntoViewIfNeeded();
    const bounds=await graph.locator(".history-chart svg").boundingBox();
    await page.mouse.move(bounds.x+bounds.width*.5,bounds.y+80);
    assert.match(await graph.locator(".graph-detail").textContent(),/실내/);
    // Check visible observations and independent tab periods. Related: panel.js.
    assert.match(await graph.locator(".plot-tip").innerText(),/실내.*\n목표.*\n히터/);
    assert.equal(await graph.locator('[data-edge]').count(),2);
    assert.equal(await graph.locator('[data-series="heating-span"]').count(),1);
    assert.equal(await graph.locator(".history-period").inputValue(),"12");
    assert.equal(await panel.locator("#dashboard .overview > article").count(),3);
    assert.ok(await graph.evaluate(el=>el.offsetWidth===el.parentElement.clientWidth));
    await panel.locator('[data-analysis="prediction"]').click();
    assert.equal(await panel.locator("#prediction .history-chart,#prediction .history-period").count(),0);
    assert.equal(await page.evaluate(()=>window.panel.historyHours),12);
    await panel.locator("#tab-dashboard").click();
    await page.waitForFunction(()=>window.panel.historyStatus==="ready" && window.panel.historyHours===12);
    // Forecast comes from the live predictor, never old OFF snapshots or inferred curves.
    await page.evaluate(()=>{
      const attrs=window.hass.states["climate.living"].attributes;
      attrs.heater_confirmed_on=true;
      attrs.off_prediction={model:"existing",generated_at:Date.now()/1000,temperature:22,predicted_peak:22.5,confidence:.6,accepted_cycles:1,trajectory:[[0,0],[10,.3],[30,.5]]};
      window.panel.hass={...window.hass};
    });
    assert.equal(await graph.locator('[data-series="forecast"]').count(),1);
    assert.match(await graph.locator(".graph-detail").textContent(),/지금 OFF 시 잔열 예측/);
    assert.match(await graph.locator(".graph-detail").textContent(),/22.5 °C/);
    assert.match(await graph.locator(".graph-detail").textContent(),/60%/);
    if(process.argv[3])await graph.screenshot({path:process.argv[3]+".forecast.png"});
    for(const change of [{accepted_cycles:0},{trajectory:[]},{generated_at:Date.now()/1000-3600}]){
      await page.evaluate(change=>{window.forecastSaved=window.hass.states["climate.living"].attributes.off_prediction;window.hass.states["climate.living"].attributes.off_prediction={...window.forecastSaved,...change};window.panel.hass={...window.hass};},change);
      assert.equal(await graph.locator('[data-series="forecast"]').count(),0);
      await page.evaluate(()=>{window.hass.states["climate.living"].attributes.off_prediction=window.forecastSaved;window.panel.hass={...window.hass};});
    }
    for(const on of [false,null]){
      await page.evaluate(on=>{window.hass.states["climate.living"].attributes.heater_confirmed_on=on;window.panel.hass={...window.hass};},on);
      assert.equal(await graph.locator('[data-series="forecast"]').count(),0);
    }
    await page.evaluate(()=>{window.hass.states["climate.living"].attributes.heater_confirmed_on=true;window.hass.config.unit_system={temperature:"°F"};window.panel.hass={...window.hass};});
    await page.waitForFunction(()=>window.panel.historyStatus==="ready");
    assert.match(await graph.locator(".graph-detail").textContent(),/72.5 °F/);
    await page.evaluate(()=>{window.hass.config.unit_system={temperature:"°C"};delete window.hass.states["climate.living"].attributes.off_prediction;window.panel.hass={...window.hass};});
    await page.waitForFunction(()=>window.panel.historyStatus==="ready");
    if(process.argv[3])await page.screenshot({path:process.argv[3],fullPage:true});
    await graph.getByRole("combobox",{name:"그래프 기간"}).selectOption("24");
    await page.waitForFunction(()=>window.panel.historyStatus==="ready");
    assert.equal(await page.evaluate(()=>{const c=window.calls.at(-1);return Date.parse(c.end_time)-Date.parse(c.start_time);}),24*3600000);
    assert.equal(await graph.locator(".history-chart svg").count(),1);
    assert.equal(await graph.locator(".history-period").inputValue(),"24");
    // Unrelated HA reports and refresh loading must preserve the actual SVG node.
    // Related: panel.js drawHistory and periodic history refresh.
    await page.evaluate(()=>{
      window.savedPlot=window.panel.shadowRoot.querySelector("#dashboard .history-chart svg");
      window.panel.hass={...window.hass,states:{...window.hass.states,"sensor.unrelated":{state:"1",attributes:{}}}};
    });
    assert.equal(await page.evaluate(()=>window.savedPlot===window.panel.shadowRoot.querySelector("#dashboard .history-chart svg")),true);
    await page.evaluate(()=>{window.holdHistory=true;});
    // Check the icon-only chart action and its accessible name. Related: frontend/panel.js.
    const refreshChart = graph.getByRole("button",{name:"새로고침",exact:true});
    assert.equal(await refreshChart.locator("svg").count(),1);
    await refreshChart.click();
    assert.equal(await page.evaluate(()=>window.panel.historyStatus==="loading" && window.savedPlot===window.panel.shadowRoot.querySelector("#dashboard .history-chart svg")),true);
    await panel.locator("#room").selectOption("bedroom");
    assert.equal(await graph.locator(".history-chart svg").count(),0);
    await page.waitForFunction(()=>window.pending.length===2);
    await page.evaluate(()=>{
      const request=window.pending[1];const t=Date.parse(request.command.start_time)/1000;
      request.resolve({"climate.bedroom":[{s:"auto",lu:t,a:{current_temperature:19,temperature:20,heater_confirmed_on:false}}]});
    });
    await page.waitForFunction(()=>window.panel.historyStatus==="ready");
    await page.evaluate(()=>{const request=window.pending[0];const t=Date.parse(request.command.start_time)/1000;request.resolve({"climate.living":[{s:"auto",lu:t,a:{current_temperature:28,temperature:29,heater_confirmed_on:true}}]});window.holdHistory=false;});
    assert.equal(await page.evaluate(()=>window.panel.historyRows[0].current),19);
    for(const width of [1024,700,360,320]){
      await page.setViewportSize({width,height:1300});
      await page.waitForFunction(()=>{const c=window.panel.shadowRoot.querySelector("#dashboard .graph .history-chart");return c.querySelector("svg")?.viewBox.baseVal.width===c.clientWidth;});
      assert.equal(await panel.evaluate(element=>[...element.shadowRoot.querySelectorAll("#dashboard .graph,#dashboard .history-chart svg")].every(item=>item.getBoundingClientRect().right<=innerWidth+1)),true);
    }
    await page.evaluate(()=>{window.emptyHistory=true;});
    await graph.locator(".history-refresh").click();
    await page.waitForFunction(()=>window.panel.historyStatus==="empty");
    assert.equal(await graph.locator(".history-chart svg").count(),0);
    await page.evaluate(()=>{window.failHistory=true;});
    await graph.locator(".history-refresh").click();
    await page.waitForFunction(()=>window.panel.historyStatus==="error");
    assert.match(await graph.locator(".history-notice").textContent(),/조회할 수 없습니다/);
    await page.evaluate(()=>{window.emptyHistory=false;window.failHistory=false;});
    await graph.locator(".history-refresh").click();
    await page.waitForFunction(()=>window.panel.historyStatus==="ready");
    assert.equal(await page.evaluate(()=>{
      const rows=window.panel.decodeHistory([
        {state:"auto",last_updated:new Date(500).toISOString(),attributes:{current_temperature:21,temperature:22,heater_confirmed_on:false}},
        {state:"auto",last_updated:new Date(1500).toISOString(),attributes:{current_temperature:21,temperature:22,heater_confirmed_on:false}},
        {state:"auto",last_updated:new Date(2000).toISOString(),attributes:{current_temperature:null,temperature:NaN,heater_confirmed_on:null}},
      ],1000,3000);return rows.length===2&&rows[0].time===1000&&rows[1].current===null;
    }),true);
    // Learned references coexist with the actual OFF forecast and convert Celsius deltas.
    // Related: climate.py heating_curve_preview and panel.js history overlays.
    await page.evaluate(()=>{
      const attrs=window.hass.states["climate.bedroom"].attributes;
      attrs.heater_confirmed_on=true;
      const forecast={model:"curve",accepted_cycles:8,generated_at:Date.now()/1000,temperature:22,predicted_peak:22.4,confidence:.8,trajectory:[[0,0],[5,.2],[10,.4]]};
      attrs.heating_curve_preview=forecast;attrs.off_prediction=forecast;
      window.panel.hass={...window.hass};
    });
    assert.equal(await graph.locator('[data-series="learned-preview"]').count(),0);
    assert.equal(await graph.locator('[data-series="forecast"]').count(),1);
    assert.match(await graph.locator(".graph-detail").textContent(),/냉각 예측 근거 부족/);
    await page.evaluate(()=>{window.panel._hass={...window.hass,config:{...window.hass.config,unit_system:{temperature:"°F"}}};window.panel.drawHistory();});
    assert.equal(await page.evaluate(()=>window.panel.displayedForecast("heating_curve_preview").points[0].value),71.6);
    assert.equal(await page.evaluate(()=>window.panel.displayedForecast("heating_curve_preview").points.at(-1).value),72.32);
    await page.evaluate(()=>{window.hass.states["climate.bedroom"].attributes.heater_confirmed_on=false;window.panel.hass={...window.hass};});
    assert.equal(await graph.locator('[data-series="learned-preview"]').count(),0);
    // Stored Peak values and confirmation-time Cooling remain visible after OFF and JSON restore.
    await page.evaluate(()=>{
      const attrs=window.hass.states["climate.bedroom"].attributes,t=Date.now()/1000;
      attrs.off_prediction=null;
      attrs.last_off_prediction={off_at:t-1800,off_model:"runtime",predictions:{curve:23.2}};
      attrs.last_peak_comparison={off_at:t-7200,peak_at:t-3600,off_model:"hybrid",actual_peak:23.4,predictions:{curve:23.2},errors:{curve:-.2}};
      attrs.last_cooling_prediction={model:"cooling",status:"ready",peak_at:t-600,generated_at:t,temperature:23.4,trajectory:[[0,0],[5,-.1],[10,-.2]]};
      attrs.heating_prediction_info={model:"runtime",planned_minutes:40,planned_off_at:t-1200};
      window.panel.hass={...window.hass};
    });
    assert.equal(await graph.locator('[data-series="peak-reference"]').count(),1);
    assert.equal(await graph.locator('[data-series="cooling-prediction"]').count(),1);
    assert.equal(await graph.locator('[data-point="actual-peak"]').count(),1);
    assert.match(await graph.locator(".graph-detail").textContent(),/최고점 확정 시 저장한 공통 냉각 예측/);
    assert.equal(await graph.locator('[data-series="forecast"]').count(),0);
    assert.match(await graph.locator(".graph-detail").textContent(),/실제−예상 0.20/);
    assert.match(await graph.locator(".graph-detail").textContent(),/OFF 당시 예상 Peak 23\.20 °C \(가동시간 모델\)/);
    assert.match(await graph.locator(".graph-detail").textContent(),/이전 회차 확정 예상 Peak 23\.20 °C \(가동합산 모델\)/);
    const info=panel.locator(".prediction-evidence");
    assert.equal(await info.locator("h2").textContent(),"마지막 난방 예약");
    // Missing legacy evidence must never appear as a measured zero grant. Related: panel.js.
    assert.match(await info.textContent(),/기록 없음/);
    assert.doesNotMatch(await info.textContent(),/재확인|이번 \d|누적 \d/);
    assert.match(await info.textContent(),/40.0분/);
    const frozen=await graph.locator('[data-series="cooling-prediction"]').getAttribute("d");
    // A live ON assessment must not redraw the saved cooling trajectory. Related: panel.js.
    await page.evaluate(()=>{
      const attrs=window.hass.states["climate.bedroom"].attributes;
      attrs.heater_confirmed_on=false;
      attrs.start_prediction={status:"start",command:"buffered",predicted_minimum:22.42,cooling_basis:"slope",cooling_source:"slope"};
      window.panel.hass={...window.hass};
    });
    assert.match(await graph.locator(".graph-detail").textContent(),/공통 냉각 예측.*비교용.*현재 예측 ON.*명령 보류.*22\.42.*최근 온도 변화율/);
    await page.evaluate(()=>{
      window.hass.states["climate.bedroom"].attributes.start_prediction.predicted_minimum=22.38;
      window.panel.hass={...window.hass};
    });
    assert.match(await graph.locator(".graph-detail").textContent(),/현재 예측 ON.*22\.38/);
    await page.evaluate(()=>{window.hass.states["climate.bedroom"].attributes=JSON.parse(JSON.stringify(window.hass.states["climate.bedroom"].attributes));window.panel.hass={...window.hass};});
    assert.equal(await graph.locator('[data-series="cooling-prediction"]').getAttribute("d"),frozen);
    await page.evaluate(()=>{window.hass.states["climate.bedroom"].attributes.heating_prediction_info={model:"additive"};window.panel.hass={...window.hass};});
    assert.equal(await info.getAttribute("hidden"),"");
    assert.doesNotMatch(await info.textContent(),/5분 연장/);
    if(process.argv[3])await graph.screenshot({path:process.argv[3]+".saved.png"});
    await graph.locator(".history-period").selectOption("12");
    await page.waitForFunction(()=>window.panel.historyStatus==="ready" && window.panel.historyHours===12);
    // A saved OFF peak ends at the next confirmed ON and a scalar hybrid forecast stays in the text summary.
    await page.evaluate(()=>{
      const attrs=window.hass.states["climate.bedroom"].attributes;
      const offTime=attrs.last_off_prediction.off_at*1000;
      attrs.heater_confirmed_on=true;
      attrs.active_off_model="hybrid";
      window.panel.historyRows=[
        {time:offTime,current:22.5,target:23,heater:false},
        {time:offTime+600000,current:22.4,target:23,heater:true},
      ];
      window.panel.hass={...window.hass};
    });
    assert.equal(await page.evaluate(()=>window.panel.savedPredictionSeries().reference.points.at(-1).time),
      await page.evaluate(()=>window.panel.historyRows.at(-1).time));
    assert.equal(await graph.locator('[data-series="peak-reference"]').count(),1);
    assert.match(await graph.locator(".graph-detail").textContent(),/이번 난방 \(가동합산 모델\)의 정지 예측값은 아직 없습니다/);
    await page.evaluate(()=>{
      const attrs=window.hass.states["climate.bedroom"].attributes;
      attrs.off_prediction={model:"curve",off_model:"hybrid",predicted_peak:23.1};
      attrs.runtime_off_plan={planned_off_at:window.panel.historyEnd/1000-60};
      attrs.last_off_prediction.advance_minutes=-1.5;
      window.panel.historyRows=window.panel.historyRows.slice(0,-1);
      window.panel.hass={...window.hass};
    });
    assert.equal(await graph.locator('[data-series="peak-reference"]').count(),0);
    assert.equal(await graph.locator('[data-series="forecast"]').count(),0);
    assert.match(await graph.locator(".graph-detail").textContent(),/이번 난방의 현재 정지 예측 23\.10 °C \(가동합산 모델\)/);
    assert.equal(await graph.locator('[data-series="initial-stop-plan"]').count(),1);
    assert.match(await graph.locator(".graph-detail").textContent(),/초기 예약.*마지막 정지 요청은 초기 예약보다 1\.5분 늦게/);
    await page.evaluate(()=>{
      const attrs=window.hass.states["climate.bedroom"].attributes;
      attrs.runtime_off_plan={planned_off_at:window.panel.historyEnd/1000+3600};
      attrs.hybrid_control_support={reason:"INSUFFICIENT_DURATION_SUPPORT"};
      window.panel.hass={...window.hass};
    });
    assert.equal(await graph.locator('[data-series="initial-stop-plan"]').count(),1);
    assert.match(await graph.locator(".graph-detail").textContent(),/초기 예약.*가동합산 보류/);
    // A future extension keeps the initial time fixed. Related: predictive_off_control.py.
    await page.waitForFunction(()=>window.panel.historyStatus==="ready");
    const initial = graph.locator('[data-series="initial-stop-plan"]');
    const revised = graph.locator('[data-series="revised-stop-plan"]');
    assert.equal(await revised.count(),0);
    const original = Number(await initial.getAttribute("data-time"));
    await page.evaluate(()=>{
      const attrs=window.hass.states["climate.bedroom"].attributes;
      attrs.runtime_off_plan={planned_off_at:window.panel.historyEnd/1000+4320,extension_minutes:12,original_planned_minutes:60,planned_minutes:72};
      attrs.off_prediction.peak_forecast={kind:"weighted_residual_v1",temperature:22.6,base_residual:.5,predicted_peak:23.1,nearby_samples:7};
      const t=window.panel.historyEnd;
      window.panel.historyRows=[
        [-720,22.9,false],[-650,22.7,false],[-580,22.5,true],[-550,22.6,true],[-520,22.8,false],
        [-480,23.1,false],[-430,23.3,false],[-360,23.2,false],[-310,23,false],[-250,22.8,false],
        [-180,22.6,false],[-120,22.4,true],[-90,22.5,true],[-60,22.7,false],[-30,22.8,false],[-12,22.6,true],
      ].map(([minute,current,heater])=>({time:t+minute*60000,current,heater,target:23}));
      attrs.last_peak_comparison={peak_at:t/1000-430*60,off_at:t/1000-520*60,actual_peak:23.3};
      attrs.last_cooling_prediction=null;
      window.panel.hass={...window.hass};
    });
    assert.equal(await graph.locator('[data-series="live-peak-level"]').count(),1);
    assert.match(await panel.locator(".forecast-values").textContent(),/예상 잔열 상승\+0.5 °C/);
    assert.equal(Number(await initial.getAttribute("data-time")),original);
    assert.equal(Number(await revised.getAttribute("data-time"))-original,720000);
    assert.match(await revised.textContent(),/수정.*\+12분/);
    for (const width of [1280,320]) {
      await page.setViewportSize({width,height:1200});
      await page.waitForFunction(()=>{const chart=window.panel.shadowRoot.querySelector("#dashboard .history-chart");return chart.querySelector("svg")?.viewBox.baseVal.width===chart.clientWidth;});
      const labels=await graph.locator("text.plot-label").evaluateAll(nodes=>nodes.map(n=>n.getBoundingClientRect().toJSON()));
      assert.ok(labels.every(r=>r.left>=0 && r.right<=width));
      assert.ok(labels[1].bottom<=labels[0].top);
      if(process.argv[3])await graph.screenshot({path:process.argv[3]+".plan-"+width+".png"});
    }
    assert.equal(await page.evaluate(()=>{
      const panel=window.panel;
      const decision=panel.historyEnd/1000-1200;
      const record={decision_forecast:{generated_at:decision},off_at:decision+20,advance_minutes:2,off_control:{planned_minutes:40,extension_minutes:3}};
      const [plan]=panel.stopPlans({last_off_prediction:record},false);
      return plan.final===(decision+120)*1000 && plan.final-plan.initial===180000;
    }),true);
    // Confirm actual OFF timing and localized labels. Related: panel.js stopPlans and drawStopPlans.
    // Runtime stops have no hybrid decision_forecast; keep both deadlines across delayed confirmation.
    // Related: runtime.py frozen off_control and storage.py _valid_off_control.
    const runtimeSchedules=await page.evaluate(()=>{
      const p=window.panel,end=p.historyEnd/1000-1200;
      const control={action:"plan_off",planned_minutes:62.7,extension_minutes:7.7,
        decision_at:end,initial_off_at:end-462,planned_off_at:end};
      const record={off_at:end+60,off_control:control};
      const frozen=p.stopPlans({last_off_prediction:record},false);
      const legacy={...record,off_control:{action:"plan_off",planned_minutes:62.7,extension_minutes:7.7,
        extension_history:{reviews:[{at:end,deadline_after:end,planned_minutes:62.7,extension_minutes:7.7},
          {at:end+120,deadline_after:end+1000,planned_minutes:62.7}]}}};
      const recovered=p.stopPlans({last_off_prediction:legacy},false);
      const unknown=p.stopPlans({last_off_prediction:{off_at:end+60,advance_minutes:0,
        off_control:{action:"plan_off",planned_minutes:62.7}}},false);
      return {frozen,recovered,unknown,end};
    });
    for(const plans of [runtimeSchedules.frozen,runtimeSchedules.recovered]){
      assert.equal(plans.length,1);
      assert.equal(plans[0].final,runtimeSchedules.end*1000);
      assert.equal(plans[0].initial,(runtimeSchedules.end-462)*1000);
      assert.equal(plans[0].early,null);
    }
    assert.deepEqual(runtimeSchedules.unknown,[]);
    // A thermostat stop can precede both stored deadlines, beyond the current history range.
    // Keep actual OFF separate from frozen initial/final reservations on desktop and mobile.
    for(const width of [1024,390]){
      await page.setViewportSize({width,height:1200});
      const futurePlans=await page.evaluate(()=>{
        const p=window.panel,state=p.selectedState(),attrs=state.attributes,events=p.operationEvents;
        const off=p.historyEnd/1000-10;
        state.attributes={...attrs,heater_confirmed_on:false,runtime_off_plan:null,
          last_off_prediction:{off_at:off,off_control:{action:"base_control",planned_minutes:null,
            decision_at:off-1,initial_off_at:off+300,planned_off_at:off+600}}};
        p.operationEvents=[];
        p.drawHistory();
        const chart=p.shadowRoot.querySelector("#dashboard .history-chart");
        const counts=Object.fromEntries(["initial-stop-plan","revised-stop-plan","early-stop"].map(name=>
          [name,chart.querySelectorAll('[data-series="'+name+'"]').length]));
        const early=chart.querySelector('[data-series="early-stop"]');
        const final=chart.querySelector('[data-series="revised-stop-plan"]');
        const result={counts,off:early?Number(early.dataset.time):null,expected:off*1000,
          finalVisible:!!final && Number(final.getAttribute("x1"))<=chart.clientWidth};
        state.attributes=attrs;p.operationEvents=events;p.drawHistory();
        return result;
      });
      assert.deepEqual(futurePlans.counts,{"initial-stop-plan":1,"revised-stop-plan":1,"early-stop":1});
      assert.equal(futurePlans.off,futurePlans.expected);
      assert.equal(futurePlans.finalVisible,true);
    }
    assert.equal(await graph.locator('[data-series="early-stop"]').count(),0);
    for (const english of [false,true]) {
      const result=await page.evaluate(english=>{
        const panel=window.panel, decision=panel.historyEnd/1000-1200;
        const record={decision_forecast:{generated_at:decision},off_at:decision+20,advance_minutes:366/60,
          off_control:{action:"early_off",planned_minutes:91,extension_minutes:10}};
        const plans=panel.stopPlans({last_off_prediction:record},false);
        const svg=document.createElementNS("http://www.w3.org/2000/svg","svg");
        const add=(tag,attrs,value="")=>{
          const node=document.createElementNS(svg.namespaceURI,tag);
          for(const [key,val] of Object.entries(attrs))node.setAttribute(key,val);
          node.textContent=value;svg.append(node);return node;
        };
        panel.drawStopPlans(plans,{add,x:t=>160+(t-record.off_at*1000)/60000,left:42,right:320,top:64,bottom:195,timeLabel:()=>"20:41",english});
        const line=svg.querySelector('[data-series="early-stop"]');
        return [Number(line.dataset.time)===record.off_at*1000,svg.querySelector('text[y="52"]').textContent];
      },english);
      assert.deepEqual(result,[true,english?"Early stop 20:41 (-5m 46s)":"조기 종료 20:41 (-5분 46초)"]);
    }
    // Keep primary peaks consistent across cards, chart references and units; preserve legacy records.
    // Related: runtime.py frozen snapshots, panel.js primary helpers and export whitelists.
    for(const unit of ["°C","°F"]){
      const result=await page.evaluate(unit=>{
        const p=window.panel,s=p.selectedState(),attrs=s.attributes,config=p._hass.config,events=p.operationEvents;
        const at=p.historyEnd/1000-600;
        const primary={model:"hybrid",source:"residual_preview",predicted_peak:23.4,generated_at:at};
        const runtime={model:"runtime",source:"prediction",predicted_peak:24.8,generated_at:at};
        const raw={model:"curve",off_model:"runtime",predicted_peak:24.8,generated_at:at,
          primary_forecast:primary,runtime_forecast:runtime};
        p._hass.config={...config,unit_system:{temperature:unit}};
        s.attributes={...attrs,heater_confirmed_on:true,active_off_model:"runtime",off_prediction:raw};
        p.operationEvents=[];p.renderPrediction(s,false,unit);p.drawHistory();
        const root=p.shadowRoot;
        const live=root.querySelector('[data-prediction="live-peak"]').textContent;
        const auxiliary=root.querySelector('[data-prediction="runtime-peak"]').textContent;
        const card=root.querySelector('[data-direction="off"]').textContent;
        const summary=root.querySelector('#dashboard .history-chart').parentElement.textContent;
        s.attributes={...s.attributes,heater_confirmed_on:false,last_off_prediction:{...raw,off_at:at,predictions:{curve:24.8}}};
        p.renderPrediction(s,false,unit);
        const stopped=root.querySelector('[data-prediction="live-peak"]').textContent;
        const reference=p.savedPredictionSeries().reference;
        const old={off_at:at,off_model:"runtime",predictions:{curve:24.8}};
        const legacy=p.savedPredictionSeries(old,null).reference;
        const invalid=p.savedPredictionSeries({...old,primary_forecast:{...primary,predicted_peak:null}},null).reference;
        const exported=p.compactPredictionHistory({test:[{s:"auto",lu:at,a:{off_prediction:raw,last_off_prediction:s.attributes.last_off_prediction}}]},"test").test[0].a;
        const view=p.predictionCycleView({peak_temperature:23.3},s.attributes.last_off_prediction,unit);
        const historical=JSON.stringify(view.groups);
        s.attributes=attrs;p._hass.config=config;p.operationEvents=events;p.renderPrediction(s,false,config.unit_system.temperature);p.drawHistory();
        return {live,auxiliary,card,summary,stopped,historical,exported,reference:reference?.points[0].value,legacy:legacy?.points[0].value,invalid:invalid?.points[0].value};
      },unit);
      const primary=unit==="°F"?74.12:23.4, runtime=unit==="°F"?76.64:24.8;
      assert.ok(result.live.includes(primary.toFixed(1)),JSON.stringify(result));
      assert.ok(result.stopped.includes(primary.toFixed(1)));
      assert.ok(result.auxiliary.includes(runtime.toFixed(1)));
      assert.ok(result.card.includes(primary.toFixed(1)));
      assert.ok(result.summary.includes(primary.toFixed(2)));
      assert.ok(Math.abs(result.reference-primary)<1e-8);
      assert.ok(Math.abs(result.legacy-runtime)<1e-8);
      assert.equal(result.invalid,result.legacy);
      assert.ok(result.historical.includes(primary.toFixed(1)));
      assert.ok(result.historical.includes(runtime.toFixed(1)));
      for(const key of ["off_prediction","last_off_prediction"]){
        assert.equal(result.exported[key].primary_forecast.predicted_peak,23.4);
        assert.equal(result.exported[key].runtime_forecast.predicted_peak,24.8);
      }
    }
    // Keep confirmed-stop model labels independent of live forecasts, missing data and language.
    // Related: panel.js renderPrediction, panel.en.js and runtime.py frozen OFF metadata.
    await page.addScriptTag({content:require("node:fs").readFileSync(path.resolve(__dirname,
      "../../../custom_components/adaptive_floor_heating/frontend/panel.en.js"),"utf8")
      .replace("export default", "window.offModelEnglishCopy =")});
    for (const language of ["ko", "en"]) {
      const results=await page.evaluate(async language=>{
        const p=window.panel,s=p.selectedState(),attrs=s.attributes,oldLanguage=p._hass.language;
        p.panelEnglishCopy=window.offModelEnglishCopy;
        p._hass.language=language;
        await p.syncPanelLanguage();
        const at=p.historyEnd/1000-600;
        const saved={off_model:"runtime",predictions:{curve:24.8},primary_forecast:{
          model:"hybrid",source:"peak_forecast",predicted_peak:23.5,generated_at:at}};
        const cases=[
          {heater_confirmed_on:true,active_off_model:"runtime",runtime_off_plan:{planned_minutes:60},last_off_prediction:saved},
          {heater_confirmed_on:false,active_off_model:"additive",runtime_off_plan:{planned_minutes:99},last_off_prediction:saved},
          {heater_confirmed_on:false,last_off_prediction:{off_model:"additive"}},
          {heater_confirmed_on:false,last_off_prediction:{peak_forecast:{kind:"hybrid_v1"}}},
          {heater_confirmed_on:false,last_off_prediction:{}},
          {heater_confirmed_on:false,last_off_prediction:saved,unavailable:true},
          {heater_confirmed_on:null,last_off_prediction:saved},
          {heater_confirmed_on:true,last_off_prediction:saved},
        ];
        const output=[];
        for(const item of cases){
          s.attributes={...attrs,off_prediction:null,active_off_model:null,runtime_off_plan:null,...item};
          p.renderPrediction(s,!!item.unavailable,"°C");
          await new Promise(resolve=>setTimeout(resolve,0));
          output.push({label:p.shadowRoot.querySelector('[data-prediction-label="off-model"]').textContent,
            model:p.shadowRoot.querySelector('[data-prediction="active-off-model"]').textContent});
        }
        s.attributes=attrs;p._hass.language=oldLanguage;await p.syncPanelLanguage();
        p.renderPrediction(s,false,"°C");
        return output;
      },language);
      const copy=language==="en";
      const current=copy?"Current predictive OFF model":"이번 난방의 OFF 모델";
      const previous=copy?"Previous heating OFF model":"직전 난방 OFF 모델";
      const missing=copy?"Not applicable":"해당 없음";
      assert.equal(results[0].label,current);
      assert.match(results[0].model,/60\.0/);
      assert.equal(results[1].label,previous);
      assert.equal(results[1].model,copy?"Hybrid runtime model":"가동합산 모델");
      assert.equal(results[2].model,copy?"Additive residual heat model":"합산 잔열 모델");
      assert.equal(results[3].model,results[1].model);
      for(const i of [4,5,6,7])assert.equal(results[i].model,missing);
      for(const i of [5,6,7])assert.equal(results[i].label,current);
    }
    await page.evaluate(()=>{window.hass.connection.connected=false;window.panel.hass={...window.hass};});
    assert.equal(await graph.locator(".history-chart svg").count(),0);
    await page.evaluate(()=>window.panel.remove());
    assert.deepEqual(errors,[]);
    console.log("PASS: full-attribute query, compressed/ordinary history, seed and dedup, unavailable gaps, ON/unknown bands, pointer details, 12/24-hour dashboard and no duplicate prediction graph, revised stops, dashboard history, stale-response race, responsive SVG, empty/error/retry and disconnect cleanup.");
  } finally {await browser.close();}
})().catch(error=>{console.error(error);process.exitCode=1;});
