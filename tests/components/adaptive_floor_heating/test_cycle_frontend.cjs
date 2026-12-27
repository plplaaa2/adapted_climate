// Verify dashboard cycle details moved to the learning analysis surface; related: panel.js.
const {chromium}=require(process.argv[2]||"playwright");
const assert=require("node:assert/strict"),path=require("node:path");
(async()=>{const browser=await chromium.launch({channel:"msedge",headless:true});try{
  const page=await browser.newPage(),errors=[];page.on("pageerror",error=>errors.push(error.message));
  await page.setContent("<adaptive-floor-heating-panel></adaptive-floor-heating-panel>");
  await page.addScriptTag({path:path.resolve(__dirname,"../../../custom_components/adaptive_floor_heating/frontend/panel.js")});
  await page.evaluate(()=>{window.panel=document.querySelector("adaptive-floor-heating-panel");window.hass={connection:{connected:true,subscribeEvents:async()=>()=>{}},config:{unit_system:{temperature:"°C"}},states:{"climate.room":{state:"auto",attributes:{current_temperature:22.5,temperature:23,last_peak_comparison:{actual_peak:23.4}}}},callWS:async request=>request.type==="config/entity_registry/list"?[{platform:"adaptive_floor_heating",entity_id:"climate.room",unique_id:"room"}]:{},callService:()=>{throw Error("read-only dashboard issued a command");}};window.panel.hass=window.hass;});
  const panel=page.locator("adaptive-floor-heating-panel");
  await page.waitForFunction(()=>window.panel.registryStatus==="ready");
  assert.equal(await panel.locator(".completed-cycle").count(),0);
  assert.equal(await panel.locator("#dashboard .details").count(),0);
  assert.equal(await panel.getByRole("tab",{name:"학습 분석",exact:true}).count(),1);
  await page.waitForFunction(()=>window.panel.predictionHistoryStatus==="unavailable");
  const dashboard = key => panel.locator(`[data-dashboard-history="${key}"]`);
  // Query five self-stored rounds and separate all-time accuracy without Recorder dependency.
  await page.evaluate(()=>{
    window.historyQueries=[];
    const original=window.hass.callWS;
    window.hass.callWS=async request=>{
      if(request.type!=="adaptive_floor_heating/curve_cycles")return original(request);
      window.historyQueries.push(request);
      if(window.rejectPredictions)throw Error("storage offline");
      if(window.holdPredictions)return await new Promise(resolve=>window.releasePredictions=resolve);
      const other=request.entity_id==="climate.other";
      return {status:"ready",cycle_retention_days:30,raw_retention_days:7,
        accuracy:other?{count:0,mean_absolute_error:null}:{count:123,mean_absolute_error:.25},accuracy_by_model:{hybrid:{count:2,mean_absolute_error:.3}},
        residual_coverage:{predicted:3,withheld:1},
        hybrid_summary_accuracy:{hybrid_paired:{count:1,mean_absolute_error:.3},hybrid_summary:{count:1,mean_absolute_error:.1}},cycles:Array.from({length:5},(_,i)=>({
        id:String(i),curve_type:"WARM_HEATING",accepted:true,started_at:"2026-11-08T00:00:00+00:00",
        off_at:"2026-11-08T01:00:00+00:00",ended_at:"2026-11-08T02:00:00+00:00",peak_at:"2026-11-08T01:30:00+00:00",
        heating_duration_minutes:other?30:60,peak_temperature:other?21.3:23.2,residual_rise:other?null:.45,
        analysis:other||i>1?{}:{prediction_comparison:i===0
          ? {off_model:"hybrid",actual_peak:23.2,hybrid_summary_peak:23.3,predictions:{curve:23.5}}
          : {actual_peak:23.2,off_control:{action:"base_control",comparable_cycles:0,forecast_available:false}}}
      }))};
    };
    window.panel.loadPredictionHistory();
  });
  await page.waitForFunction(()=>window.panel.predictionHistoryStatus==="ready");
  assert.equal(await dashboard("accuracy").textContent(),"123회 · 평균 절대오차 0.25 °C");
  assert.equal(await dashboard("duration").textContent(),"60.0분");
  assert.equal(await dashboard("peak").textContent(),"23.2 °C");
  assert.equal(await dashboard("difference").textContent(),"-0.30 °C");
  assert.equal(await dashboard("residual").textContent(),"0.45 °C");
  // Display an OFF-confirmation estimate without presenting it as a control prediction.
  // Related: runtime.py, storage.py, panel.js.
  await page.evaluate(()=>{
    const record=window.panel.predictionHistory.cycles[0].analysis.prediction_comparison;
    window.savedPrediction=record.predictions;
    record.predictions={};
    record.diagnostic_forecast={predicted_peak:23.6,generated_at:1790000000,target:23,source:"off_confirmation"};
    window.panel.drawPredictionHistory();
  });
  assert.equal(await dashboard("forecast").textContent(),"23.6 °C · 진단용");
  assert.match(await panel.locator(".prediction-history-rows details").first().textContent(),/OFF 확인 시 진단용/);
  await page.evaluate(()=>{
    window.panel.predictionHistory.cycles[0].analysis.prediction_comparison.diagnostic_forecast.source="stop_decision";
    window.panel.drawPredictionHistory();
  });
  assert.match(await panel.locator(".prediction-history-rows details").first().textContent(),/종료 판단 시 진단용/);
  assert.equal(await dashboard("accuracy").textContent(),"123회 · 평균 절대오차 0.25 °C");
  await page.evaluate(()=>{
    const record=window.panel.predictionHistory.cycles[0].analysis.prediction_comparison;
    record.predictions=window.savedPrediction;
    delete record.diagnostic_forecast;
    window.panel.drawPredictionHistory();
  });
  // Rejected runs stay visible without replacing measured accuracy. Related: panel.js, curve_storage.py.
  await page.evaluate(()=>{
    window.panel.predictionHistory.cycles.push({
      accepted:false, quality_reason:"INCOMPLETE_PEAK", end_reason:"NEXT_ON_BEFORE_PEAK",
      started_at:"2026-12-19T07:53:48Z",off_at:"2026-12-19T08:19:56Z",
      heating_duration_minutes:26.13,start_temperature:22.7,off_temperature:22.2,
      analysis:{off_snapshot:{predictions:{curve:23.05}}}
    });
    window.panel.drawPredictionHistory();
  });
  assert.equal(await dashboard("duration").textContent(),"26.1분");
  assert.equal(await dashboard("peak").textContent(),"미확정");
  assert.match(await dashboard("change").textContent(),/22.7 °C → 22.2 °C \(-0.5 °C\)/);
  assert.match(await dashboard("result").textContent(),/제외 · 최고점 확인 전 재난방/);
  assert.match(await panel.locator(".prediction-history-rows summary").first().textContent(),/최고점 확인 전 재난방.*예상23.1 °C실제미확정/);
  assert.match(await panel.locator('[data-cycle-chart="duration"]').textContent(),/26\.1/);
  // Verify heating colors without changing hit targets. Related: frontend/panel.js.
  const runtimeChart=panel.locator('[data-cycle-chart="duration"]');
  for(const [dark,color] of [[true,"rgb(255, 179, 122)"],[false,"rgb(207, 96, 13)"]]){
    await panel.locator("#dashboard").evaluate((el,on)=>el.classList.toggle("dark",on),dark);
    assert.deepEqual(await runtimeChart.evaluate(el=>[
      getComputedStyle(el.querySelector(".series")).stroke,
      getComputedStyle(el.querySelector("circle:not(.point-hit)")).fill,
      getComputedStyle(el.querySelector(".point-hit")).fill
    ]),[color,color,"rgba(0, 0, 0, 0)"]);
  }
  await page.evaluate(()=>{
    window.panel.predictionHistory.cycles.at(-1).analysis={sunrise_peak_excess:{predicted_peak:23.049044}};
    window.panel.drawPredictionHistory();
  });
  assert.equal(await dashboard("forecast").textContent(),"23.0 °C");
  assert.equal(await dashboard("peak").textContent(),"미확정");
  await page.evaluate(()=>{window.panel.predictionHistory.cycles.pop();window.panel.drawPredictionHistory();});
  await panel.getByRole("tab",{name:"예측 분석",exact:true}).click();
  // Count prediction rounds separately from the dashboard's 20-cycle learning query; related: loadPredictionHistory.
  assert.equal(await page.evaluate(()=>window.historyQueries.filter(query=>query.accepted!==true).length),1);
  assert.equal(await panel.locator(".prediction-history-rows details").count(),5);
  assert.match(await panel.locator(".history-retention").innerText(),/회차·진단 최근 30일 · 원시 5분 관측 최근 7일 보관.*누적 정확도는 별도로 보관/);
  assert.deepEqual(await page.evaluate(()=>window.historyQueries[0]),{type:"adaptive_floor_heating/curve_cycles",entity_id:"climate.room",limit:20,heating_only:true});
  assert.match(await panel.locator('[data-accuracy="count"]').innerText(),/123회/);
  assert.match(await panel.locator('[data-accuracy="mae"]').innerText(),/0.25 °C/);
  assert.equal(await panel.locator('dd[data-model-accuracy="residual_coverage"]').textContent(),"예측 3회 · 보류 1회");
  assert.equal(await panel.locator('dd[data-model-accuracy="hybrid"]').textContent(),"0.30 °C · 2회");
  assert.match(await panel.locator('dd[data-model-accuracy="hybrid_summary"]').textContent(),/기존 0.30 · 요약 학습 0.10 °C · 1회/);
  const columns=panel.locator(".prediction-history-rows summary").first().locator("span");
  assert.deepEqual((await columns.allTextContents()).slice(2),["예상23.5 °C","실제23.2 °C","오차+0.30 °C"]);
  assert.match(await panel.locator(".prediction-history-rows summary").nth(1).textContent(),/예상기록 없음/);
  assert.equal(await panel.locator("#prediction > article:last-child").getAttribute("class"),"box prediction-comparison");
  assert.equal(await panel.locator('[data-prediction="curve-peak"]').count(),0);
  await panel.locator(".prediction-history-rows summary").first().click();
  assert.equal(await panel.locator(".prediction-history-rows details").first().getAttribute("open"),"");
  assert.match(await panel.locator(".prediction-history-rows details").first().innerText(),/가동합산 모델/);
  assert.match(await panel.locator(".prediction-history-rows details").first().innerText(),/가동합산 요약 학습 예상 최고점\s+23.3 °C/);
  await panel.locator(".prediction-history-rows summary").nth(1).click();
  assert.match(await panel.locator(".prediction-history-rows details").nth(1).innerText(),/기본 온도 제어 · 유사 사례 0회 · 잔열 예측 보류/);
  await page.evaluate(()=>{
    Object.assign(window.hass.states["climate.room"].attributes,{heater_confirmed_on:false,last_off_prediction:{
      predictions:{curve:23.6},off_model:"runtime",off_control:{action:"plan_off",comparable_cycles:0,
        planned_minutes:98.9,forecast_available:false}}});
    window.panel.hass={...window.hass};
  });
  await panel.locator(".previous-stop > summary").click();
  assert.match(await panel.locator('[data-prediction="last-off-decision"]').innerText(),/98\.9분[\s\S]*기존 OFF 계획에 따라 정지[\s\S]*잔열 예측 보류/);
  await page.evaluate(()=>{
    window.savedOff=window.hass.states["climate.room"].attributes.last_off_prediction;
    window.hass.states["climate.room"].attributes.last_off_prediction={predictions:{},diagnostic_forecast:{predicted_peak:23.6,target:23,source:"stop_decision"}};
    window.panel.hass={...window.hass};
  });
  assert.match(await panel.locator('[data-prediction="last-off-decision"]').innerText(),/진단용 예상 최고 23.6 °C.*목표 23.0 °C/);
  await page.evaluate(()=>{window.hass.states["climate.room"].attributes.last_off_prediction=window.savedOff;window.panel.hass={...window.hass};});
  await panel.locator(".previous-stop > summary").click();
  await page.evaluate(()=>{
    const attributes=window.hass.states["climate.room"].attributes;
    Object.assign(attributes,{heater_confirmed_on:true,active_off_model:"hybrid",
      runtime_off_plan:{planned_minutes:98.9,planned_off_at:1795183237.6029797},
      heating_prediction_info:{model:"hybrid"},
      hybrid_control_support:{action:"early_off",comparable_cycles:3,forecast_available:true}});
    window.panel.hass={...window.hass};
  });
  await panel.locator('[data-direction="off"] > details').first().locator("summary").click();
  assert.match(await panel.locator('[data-prediction="planned-end"]').innerText(),/2026/);
  assert.match(await panel.locator('[data-prediction="off-decision"]').innerText(),/예정 시각보다 일찍 정지 · 유사 사례 3회/);
  await page.evaluate(()=>{window.hass.config.unit_system.temperature="°F";window.panel.hass={...window.hass};});
  assert.match(await panel.locator('[data-accuracy="mae"]').innerText(),/0.45 °F/);
  assert.equal(await dashboard("peak").textContent(),"73.8 °F");
  assert.equal(await dashboard("difference").textContent(),"-0.54 °F");
  assert.equal(await dashboard("residual").textContent(),"0.81 °F");
  await page.setViewportSize({width:390,height:844});
  assert.equal(await page.evaluate(()=>document.querySelector("adaptive-floor-heating-panel").shadowRoot.querySelector("main").scrollWidth<=390),true);
  if(process.argv[3])await page.screenshot({path:process.argv[3],fullPage:true});
  await page.evaluate(async()=>{
    window.holdPredictions=true;
    window.panel.loadPredictionHistory();
  });
  await page.waitForFunction(()=>!!window.releasePredictions);
  await page.evaluate(()=>{
    const releaseOldRoom=window.releasePredictions;
    window.holdPredictions=false;
    window.panel.registry.push({entity_id:"climate.other",unique_id:"other"});
    window.hass.states["climate.other"]={state:"auto",attributes:{}};
    window.panel.selectedEntry="other";
    window.panel.syncPredictionHistory();
    releaseOldRoom({status:"ready",cycles:[{id:"wrong-room"}]});
  });
  await page.waitForFunction(()=>window.panel.predictionHistoryStatus==="ready");
  assert.equal(await page.evaluate(()=>window.panel.predictionHistory.cycles.some(cycle=>cycle.id==="wrong-room")),false);
  assert.equal(await page.evaluate(()=>window.historyQueries.at(-1).entity_id),"climate.other");
  assert.equal(await dashboard("accuracy").textContent(),"비교 기록 없음");
  assert.equal(await dashboard("duration").textContent(),"30.0분");
  assert.equal(await dashboard("difference").textContent(),"비교 기록 없음");
  assert.equal(await dashboard("residual").textContent(),"기록 없음");
  await page.evaluate(async()=>{window.rejectPredictions=true;await window.panel.loadPredictionHistory();});
  assert.match(await panel.locator(".prediction-comparison-status").innerText(),/조회하지 못했습니다/);
  assert.equal(await panel.locator(".prediction-history-rows details").count(),0);
  await page.evaluate(()=>{window.rejectPredictions=false;window.holdPredictions=true;window.releasePredictions=null;window.panel.loadPredictionHistory();});
  await page.waitForFunction(()=>!!window.releasePredictions);
  await page.evaluate(()=>{window.panel.remove();window.releasePredictions({status:"ready",cycles:[{id:"late"}]});});
  await page.waitForTimeout(50);
  assert.equal(await page.evaluate(()=>window.panel.predictionHistory),null);
  assert.deepEqual(errors,[]);
  console.log("PASS: five self-stored prediction rounds, independent all-time MAE, missing forecasts, units, mobile layout, read failures and disconnected response isolation.");
}finally{await browser.close();}})().catch(error=>{console.error(error);process.exitCode=1;});
