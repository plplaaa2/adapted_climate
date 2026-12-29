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
  const dashboard = key => panel.locator(`.previous-stop [data-cycle-value="${key}"]`);
  const history=panel.locator(".prediction-history-rows > details");
  const assertUnified=async()=>assert.equal(await panel.locator(".previous-stop .prediction-cycle").textContent(),
    await history.first().locator(".prediction-cycle").textContent());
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
        id:String(i),curve_type:"WARM_HEATING",accepted:true,
        started_at:new Date(Date.parse("2026-11-08T00:00:00Z")-i*86400000).toISOString(),
        off_at:new Date(Date.parse("2026-11-08T01:00:00Z")-i*86400000).toISOString(),
        ended_at:new Date(Date.parse("2026-11-08T02:00:00Z")-i*86400000).toISOString(),
        peak_at:new Date(Date.parse("2026-11-08T01:30:00Z")-i*86400000).toISOString(),
        start_temperature:other?20.2:22,off_temperature:other?20.8:22.75,
        heating_duration_minutes:other?30:60,peak_temperature:other?21.3:23.2,residual_rise:other?null:.45,
        analysis:other||i>1?{}:{prediction_comparison:i===0
          ? {off_model:"hybrid",actual_peak:23.2,hybrid_summary_peak:23.3,predictions:{curve:23.5}}
          : {actual_peak:23.2,off_control:{action:"base_control",comparable_cycles:0,forecast_available:false}}}
      }))};
    };
    window.panel.loadPredictionHistory();
  });
  await page.waitForFunction(()=>window.panel.predictionHistoryStatus==="ready");
  assert.equal(await panel.locator('[data-accuracy="count"]').textContent(),"123회");
  assert.equal(await panel.locator(".prediction-cycle [data-accuracy]").count(),0);
  assert.equal(await panel.locator(".prediction-cycle").getByText("누적 예측 정확도",{exact:true}).count(),0);
  assert.equal(await dashboard("duration").textContent(),"60.0분");
  assert.equal(await dashboard("peak").textContent(),"23.2 °C");
  assert.equal(await dashboard("difference").textContent(),"+0.30 °C");
  assert.equal(await dashboard("residual").textContent(),"0.45 °C");
  await assertUnified();
  // Match signed graph/card errors for the same measurements in both languages and units.
  // Related: panel.js drawDashboardCycleCharts/predictionCycleView and panel.en.js.
  const signEnglishCopy=(await import("data:text/javascript;base64,"+Buffer.from(require("node:fs").readFileSync(
    path.resolve(__dirname,"../../../custom_components/adaptive_floor_heating/frontend/panel.en.js"),"utf8")).toString("base64"))).default;
  await page.evaluate(copy=>{
    window.panel.panelEnglishCopy=copy;
    window.originalErrorHistory=window.panel.predictionHistory;
    window.originalAcceptedHistory=window.panel.dashboardCycleHistory;
  },signEnglishCopy);
  for(const language of ["ko","en"]){
    for(const unit of ["°C","°F"]){
      for(const [predicted,actual] of [[23.5,23.2],[23.2,23.5],[23.2,23.2],[23.5,22.8],[23.5,23.1],[null,23.2],[23.5,null]]){
        const result=await page.evaluate(async({language,unit,predicted,actual})=>{
          const panel=window.panel;
          panel._hass.language=language;panel._hass.config.unit_system.temperature=unit;
          await panel.syncPanelLanguage();
          const cycle=structuredClone(window.originalErrorHistory.cycles[0]);
          cycle.peak_temperature=actual;
          cycle.target_peak_temperature=23.1;
          cycle.stop_target_error=Number.isFinite(actual)?actual-23.1:null;
          cycle.stop_target_outcome="within";
          cycle.analysis.off_setpoint=23;cycle.analysis.off_stop_tolerance=.1;
          cycle.analysis.prediction_comparison.predictions=Number.isFinite(predicted)?{curve:predicted}:{};
          cycle.analysis.prediction_comparison.actual_peak=actual;
          const before=JSON.stringify(cycle);
          panel.predictionHistory={...window.originalErrorHistory,cycles:[cycle]};
          panel.dashboardCycleHistory={...window.originalAcceptedHistory,cycles:[cycle]};
          panel.drawPredictionHistory();
          const root=panel.shadowRoot;
          return {prediction:root.querySelector('.previous-stop [data-cycle-value="difference"]').textContent,
            stop:root.querySelector('.previous-stop [data-cycle-value="stop_error"]').textContent,
            point:root.querySelector('[data-cycle-chart="difference"] .cycle-point')?.getAttribute('aria-label')||"",
            unchanged:JSON.stringify(cycle)===before,count:panel.predictionHistory.accuracy.count};
        },{language,unit,predicted,actual});
        const factor=unit==="°F"?1.8:1;
        const check=(value,card,label)=>{
          if(!Number.isFinite(value))return;
          const number=(value*factor).toFixed(2)+" "+unit;
          assert.ok(card.startsWith((value>0?"+":"")+number),`${language}/${unit}: ${card}`);
          assert.ok(result.point.includes(label+" "+number),`${language}/${unit}: ${result.point}`);
        };
        if(Number.isFinite(predicted)&&Number.isFinite(actual)){
          check(predicted-actual,result.prediction,language==="en"?"Prediction error (predicted − measured)":"예측 오차 (예상 − 실제)");
        }else assert.doesNotMatch(result.point,/예측 오차|Prediction error/);
        if(Number.isFinite(actual)){
          check(actual-23.1,result.stop,language==="en"?"Stop error (measured − threshold)":"정지 오차 (실제 − 기준)");
        }else assert.equal(result.point,"");
        assert.equal(result.unchanged,true,"display conversions do not rewrite saved measurements");
        assert.equal(result.count,123,"signed display changes do not alter cumulative MAE comparisons");
      }
    }
  }
  await page.evaluate(async()=>{
    window.panel._hass.language="ko";window.panel._hass.config.unit_system.temperature="°C";
    await window.panel.syncPanelLanguage();
    window.panel.predictionHistory=window.originalErrorHistory;
    window.panel.dashboardCycleHistory=window.originalAcceptedHistory;
    const old=window.panel.predictionHistory.cycles[2];
    old.analysis.prediction_comparison={off_model:"hybrid",actual_peak:23.2,predictions:{curve:23.5},
      decision_target:23.3,advance_minutes:3,heating_start_temperature:22,
      off_control:{action:"early_off",original_planned_minutes:33,planned_minutes:33,extension_minutes:0}};
    window.panel.drawPredictionHistory();
  });
  const older=history.nth(2).locator(".prediction-cycle");
  assert.equal(await older.locator('[data-cycle-value="target"]').textContent(),"23.3 °C");
  assert.match(await older.locator(".cycle-decision").textContent(),/초기 예약 대비3\.0분 일찍 정지 요청/);
  assert.doesNotMatch(await history.last().locator(".cycle-decision").textContent(),/초기 예약 대비/);
  await assertUnified();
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
  assert.equal(await panel.locator('[data-accuracy="count"]').textContent(),"123회");
  await assertUnified();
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
  assert.match(await history.first().locator(":scope > summary").textContent(),/최고점 확인 전 재난방.*예상23.1 °C실제미확정/);
  assert.match(await panel.locator('[data-cycle-chart="duration"]').textContent(),/26\.1/);
  await assertUnified();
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
  assert.equal(await history.count(),5);
  assert.match(await panel.locator(".history-retention").innerText(),/회차·진단 최근 30일 · 원시 5분 관측 최근 7일 보관.*누적 정확도는 별도로 보관/);
  assert.deepEqual(await page.evaluate(()=>window.historyQueries[0]),{type:"adaptive_floor_heating/curve_cycles",entity_id:"climate.room",limit:20,heating_only:true});
  assert.match(await panel.locator('[data-accuracy="count"]').innerText(),/123회/);
  assert.match(await panel.locator('[data-accuracy="mae"]').innerText(),/0.25 °C/);
  assert.equal(await panel.locator('dd[data-model-accuracy="residual_coverage"]').textContent(),"예측 3회 · 보류 1회");
  assert.equal(await panel.locator('dd[data-model-accuracy="hybrid"]').textContent(),"0.30 °C · 2회");
  assert.match(await panel.locator('dd[data-model-accuracy="hybrid_summary"]').textContent(),/기존 0.30 · 요약 학습 0.10 °C · 1회/);
  const columns=history.first().locator(":scope > summary span");
  assert.deepEqual((await columns.allTextContents()).slice(2),["예상23.5 °C","실제23.2 °C","오차+0.30 °C"]);
  assert.match(await history.nth(1).locator(":scope > summary").textContent(),/예상기록 없음/);
  assert.equal(await panel.locator("#prediction > article:last-child").getAttribute("class"),"box prediction-comparison");
  assert.equal(await panel.locator('[data-prediction="curve-peak"]').count(),0);
  await history.first().locator(":scope > summary").click();
  assert.equal(await history.first().getAttribute("open"),"");
  assert.match(await history.first().innerText(),/가동합산 모델/);
  assert.match(await history.first().innerText(),/가동합산 요약 학습 예상 최고점\s+23.3 °C/);
  // Keep both disclosure levels and the same DOM nodes after fresh data and list reordering. Related: panel.js.
  await history.first().locator(".cycle-decision > summary").click();
  await page.evaluate(()=>{
    window.firstHistoryRow=window.panel.shadowRoot.querySelector(".prediction-history-rows > details");
    window.firstHistoryDecision=window.firstHistoryRow.querySelector(".cycle-decision");
    window.panel.predictionHistory=structuredClone(window.panel.predictionHistory);
    window.panel.predictionHistory.cycles.reverse();
    window.panel.drawPredictionHistory();
  });
  assert.equal(await page.evaluate(()=>window.firstHistoryRow===window.panel.shadowRoot.querySelector(".prediction-history-rows > details")),true);
  assert.equal(await history.first().getAttribute("open"),"");
  assert.equal(await history.first().locator(".cycle-decision").getAttribute("open"),"");
  assert.equal(await page.evaluate(()=>window.firstHistoryDecision===window.firstHistoryRow.querySelector(".cycle-decision")),true);
  await assertUnified();
  await history.nth(1).locator(":scope > summary").click();
  await history.nth(1).locator(".cycle-decision > summary").click();
  assert.match(await history.nth(1).innerText(),/기본 온도 제어/);
  assert.match(await history.nth(1).innerText(),/잔열 예측 보류/);
  await page.evaluate(()=>{
    Object.assign(window.hass.states["climate.room"].attributes,{heater_confirmed_on:false,last_off_prediction:{
      off_at:Date.parse("2026-11-08T01:00:00Z")/1000,predictions:{curve:23.6},off_model:"runtime",off_control:{action:"plan_off",comparable_cycles:0,
        planned_minutes:98.9,forecast_available:false}}});
    window.panel.hass={...window.hass};
  });
  await panel.locator(".previous-stop > summary").click();
  // Separate run metrics, forecast results, optional decision rows and cumulative learning. Related: panel.js, panel.en.js.
  const previous=panel.locator(".previous-stop"),decision=previous.locator(".cycle-decision");
  assert.deepEqual(await previous.locator("h3").allTextContents(),["운전 요약","예측 결과","학습 정보"]);
  assert.equal(await previous.locator('[data-cycle-value="forecast"]').count(),1);
  assert.equal(await decision.getAttribute("open"),null);
  await decision.locator("summary").click();
  assert.match(await decision.innerText(),/초기 가동 계획\s+98\.90분/);
  assert.match(await decision.innerText(),/기존 OFF 계획에 따라 정지/);
  assert.match(await decision.innerText(),/잔열 예측 보류/);
  await page.evaluate(()=>{window.panel.hass={...window.hass};});
  assert.equal(await decision.getAttribute("open"),"");
  // Preserve every extension field while keeping a single forecast and consistent error sign. Related: panel.js.
  await page.evaluate(()=>{
    const record=window.hass.states["climate.room"].attributes.last_off_prediction;
    Object.assign(record,{off_model:"hybrid",decision_target:23.5,advance_minutes:1,
      off_control:{action:"early_off",reason:"EXTENSION_LIMIT",comparable_cycles:4,forecast_available:true,
        original_planned_minutes:42,planned_minutes:47,extension_minutes:5,extension_limit:8.4,extension_remaining:3.4,
        common_gap:.1,common_extension:1.2,dynamic_extension:2.3,peak_deficit:.2,
        reserved_runtime_shutdown_limits:{model_minutes:40,planned_by:"measured_support",accepted_cycles:18}}});
    window.panel.hass={...window.hass};
  });
  const decisionValue=label=>decision.locator("dt").filter({hasText:new RegExp("^"+label+"$")}).locator("xpath=following-sibling::dd[1]");
  assert.equal(await decisionValue("초기 가동 계획").textContent(),"42.00분");
  assert.equal(await decisionValue("최종 가동 계획").textContent(),"47.00분");
  assert.equal(await decisionValue("누적 연장").textContent(),"5.00분");
  assert.equal(await decisionValue("남은 연장").textContent(),"3.40분");
  assert.equal(await decisionValue("초기 예약 대비").textContent(),"4.0분 늦게 정지 요청");
  assert.equal(await decisionValue("최종 예약 대비").textContent(),"1.0분 일찍 정지 요청");
  assert.equal(await dashboard("difference").textContent(),"+0.40 °C");
  await assertUnified();
  for(const width of [320,390,1280]){
    await page.setViewportSize({width,height:1000});
    assert.equal(await previous.evaluate(el=>el.scrollWidth<=el.clientWidth+1),true);
    assert.equal(await history.first().evaluate(el=>el.scrollWidth<=el.clientWidth+1),true);
    if(process.argv[3] && width!==390){
      await previous.screenshot({path:process.argv[3]+`.previous-${width}.png`,style:"header{position:static!important}"});
      await history.first().screenshot({path:process.argv[3]+`.history-${width}.png`,style:"header{position:static!important}"});
    }
  }
  const englishCopy=(await import("data:text/javascript;base64,"+Buffer.from(require("node:fs").readFileSync(
    path.resolve(__dirname,"../../../custom_components/adaptive_floor_heating/frontend/panel.en.js"),"utf8")).toString("base64"))).default;
  await page.evaluate(copy=>{
    window.panel.panelEnglishCopy=copy;
    window.hass.language="en";
    window.panel.hass={...window.hass};
  },englishCopy);
  await page.waitForFunction(()=>window.panel.shadowRoot.querySelector(".previous-stop h3").textContent==="Run summary");
  assert.deepEqual(await previous.locator("h3").allTextContents(),["Run summary","Prediction results","Learning information"]);
  assert.equal(await decisionValue("Final runtime").textContent(),"47.00 min");
  assert.equal(await decisionValue("Stop decision").textContent(),"Stopped before schedule");
  await assertUnified();
  await page.evaluate(()=>{window.hass.language="ko";window.panel.hass={...window.hass};});
  await page.waitForFunction(()=>window.panel.shadowRoot.querySelector(".previous-stop h3").textContent==="운전 요약");
  // A newer OFF snapshot must not inherit the previous stored run's actual Peak or runtime. Related: runtime.py, curve_storage.py.
  await page.evaluate(()=>{
    window.previousSnapshot=window.hass.states["climate.room"].attributes.last_off_prediction;
    window.hass.states["climate.room"].attributes.last_off_prediction={
      off_at:Date.parse("2026-11-09T01:00:00Z")/1000,off_model:"runtime",predictions:{curve:24.1}};
    window.panel.hass={...window.hass};
  });
  assert.equal(await dashboard("forecast").textContent(),"24.1 °C");
  assert.equal(await dashboard("peak").textContent(),"기록 없음");
  assert.equal(await dashboard("duration").textContent(),"기록 없음");
  assert.equal(await dashboard("difference").textContent(),"비교 기록 없음");
  assert.equal(await decision.locator("dt").count(),1);
  await page.evaluate(()=>{
    window.hass.states["climate.room"].attributes.last_off_prediction={
      off_at:Date.parse("2026-11-07T01:00:00Z")/1000,off_model:"runtime",predictions:{curve:99},
      off_control:{action:"early_off",original_planned_minutes:999,planned_minutes:999}};
    window.panel.hass={...window.hass};
  });
  assert.equal(await dashboard("forecast").textContent(),"23.5 °C");
  assert.equal(await previous.locator('[data-cycle-value="model"]').textContent(),"가동합산 모델");
  assert.doesNotMatch(await decision.textContent(),/999/);
  await page.evaluate(()=>{
    window.hass.states["climate.room"].attributes.last_off_prediction=window.previousSnapshot;
    window.panel.hass={...window.hass};
  });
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
  assert.equal(await dashboard("difference").textContent(),"+0.72 °F");
  assert.equal(await dashboard("residual").textContent(),"0.81 °F");
  await assertUnified();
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
  assert.equal(await panel.locator('[data-accuracy="mae"]').textContent(),"비교 기록 없음");
  assert.equal(await dashboard("duration").textContent(),"30.0분");
  assert.equal(await dashboard("difference").textContent(),"비교 기록 없음");
  assert.equal(await dashboard("residual").textContent(),"기록 없음");
  await page.evaluate(async()=>{window.rejectPredictions=true;await window.panel.loadPredictionHistory();});
  assert.match(await panel.locator(".prediction-comparison-status").innerText(),/조회하지 못했습니다/);
  assert.equal(await history.count(),0);
  await page.evaluate(()=>{window.rejectPredictions=false;window.holdPredictions=true;window.releasePredictions=null;window.panel.loadPredictionHistory();});
  await page.waitForFunction(()=>!!window.releasePredictions);
  await page.evaluate(()=>{window.panel.remove();window.releasePredictions({status:"ready",cycles:[{id:"late"}]});});
  await page.waitForTimeout(50);
  assert.equal(await page.evaluate(()=>window.panel.predictionHistory),null);
  assert.deepEqual(errors,[]);
  console.log("PASS: unified latest/history details, stable cycle disclosures, five stored rounds, independent accuracy, missing forecasts, bilingual units/mobile layout and stale response isolation.");
}finally{await browser.close();}})().catch(error=>{console.error(error);process.exitCode=1;});
