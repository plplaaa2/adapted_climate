// Verify cycle investigation, immutable evidence, compressed history and stale reads; related: panel.js, curve_api.py.
// Usage: node test_cycle_analysis_frontend.cjs <playwright-module-path> [screenshot-path]
const {chromium}=require(process.argv[2]||"playwright");
const assert=require("node:assert/strict"),path=require("node:path"),fs=require("node:fs");
(async()=>{
  const browser=await chromium.launch({channel:"msedge",headless:true});
  try{
    const page=await browser.newPage(),errors=[];
    page.on("pageerror",error=>errors.push(error.message));
    await page.setViewportSize({width:1280,height:1100});
    await page.setContent("<adaptive-floor-heating-panel></adaptive-floor-heating-panel>");
    await page.addScriptTag({path:path.resolve(__dirname,"../../../custom_components/adaptive_floor_heating/frontend/panel.js")});
    await page.evaluate(()=>{
      window.panel=document.querySelector("adaptive-floor-heating-panel");window.calls=[];window.pending=[];
      const before={diagnostics:{current_confidence:0,long_term_confidence:0,off_current_confidence:0,off_long_term_confidence:0},current:[]};
      const after={diagnostics:{current_confidence:.375,long_term_confidence:0,off_current_confidence:.3,off_long_term_confidence:0},current:[{index:0,delta:0,samples:3},{index:2,delta:.2,samples:3}]};
      // Preserve cycle-specific gates and render live blockers; related: panel.js, curve_memory.py.
      after.promotion={threshold:.7,effective_minimum_samples:6,minimum_prefix_buckets:2,stable_prefix_buckets:0,eligible_prefix:false,first_blocker:{index:0,reasons:["VARIABILITY"]},aggregate:{covered_buckets:3,weakest_index:2,reasons:["INSUFFICIENT_SAMPLES"]},buckets:[{index:0,samples:6,standard_deviation:.0428,score:.55,fresh_score:.58,reasons:["VARIABILITY"]}],response_groups:[{key:"2:0",samples:3,eligible:false,fields:{peak_minutes:{samples:3,score:.2,stable:false,reasons:["INSUFFICIENT_SAMPLES"]}}}]};
      const first=after.promotion.response_groups[0];
      first.key="2:0:rising:22:1:unknown:2";
      for(let i=0;i<=20;i++)first.fields[i]=first.fields.peak_minutes;
      after.promotion.response_groups.push(
        {key:"2:0:delayed:21:0:0:1",samples:8,eligible:false,fields:{duration:{samples:8,score:.5,stable:false,reasons:["VARIABILITY"]}}},
        {key:"3:1",samples:9,eligible:true,fields:{duration:{samples:9,score:.9,stable:true,reasons:[]}}});
      const base={id:"field",curve_type:"WARM_HEATING",accepted:false,quality_reason:"INVALID_RESIDUAL_RISE",end_reason:"PEAK_CONFIRMED",start_reason:"THRESHOLD_START",off_reason:"TARGET_REACHED",preset:"home",mode:"HEAT",
        started_at:"2026-10-05T11:20:00+00:00",off_at:"2026-10-05T13:40:00+00:00",peak_at:"2026-10-05T15:00:00+00:00",ended_at:"2026-10-05T15:15:00+00:00",
        start_temperature:23.2,off_temperature:24,peak_temperature:29.4,slope_at_off:2.363,residual_rise:5.4,peak_delay_minutes:80,heating_duration_minutes:140,bucket_count:3,raw_status:"available",
        buckets:[{index:0,delta:0},{index:1,delta:.1},{index:3,delta:.2}],analysis:{checks:[
          {code:"INVALID_RESIDUAL_RISE",actual:5.4,min:0,max:5,unit:"°C",passed:false},
          {code:"INVALID_PEAK_DELAY",actual:80,min:0,max:360,unit:"minutes",passed:true},
        ],peak_confirmation:{minimum_drop_c:.2,minimum_extra_drop_c:.1,minimum_reports:2,maximum_wait_minutes:360,observed_drop_c:.3,observed_extra_drop_c:.1,observed_reports:2},learning:{applied:false,promoted:false,before,after:before}}};
      // Exercise both an updated bin and a new bin. Related: frontend/panel.js.
      before.current=[{index:0,delta:.05,samples:2}];
      before.promotion={response_groups:[{key:first.key,samples:2},...after.promotion.response_groups.slice(1)]};
      window.cycles=[base,{...base,id:"accepted",accepted:true,quality_reason:"ACCEPTED",residual_rise:1.4,peak_temperature:25.4,analysis:{checks:[{code:"INVALID_RESIDUAL_RISE",actual:1.4,min:0,max:5,unit:"°C",passed:true}],learning:{applied:true,promoted:true,before,after}}},
        {...base,id:"legacy",quality_reason:"INCOMPLETE_PEAK",end_reason:"PEAK_TIMEOUT",analysis:null,off_at:null,peak_at:null,peak_delay_minutes:null,start_temperature:null,off_temperature:null,peak_temperature:null,slope_at_off:null,residual_rise:null,bucket_count:null,buckets:[],raw_status:"unavailable"},
        {...base,id:"field",curve_type:"COOLING",accepted:true,quality_reason:"ACCEPTED",bucket_count:8,buckets:[],raw_status:"expired",residual_rise:null,analysis:{
          checks:[],learning:{applied:true,promoted:false,before,after},
          cooling_decline:{status:"observed",onset_minutes:10,windows:[
            {start_minutes:10,end_minutes:25,drop_rate_c_per_hour:.4,drop_acceleration_c_per_hour2:null},
            {start_minutes:25,end_minutes:40,drop_rate_c_per_hour:.8,drop_acceleration_c_per_hour2:1.6}]}}},
        {...base,id:"cooling-rate",curve_type:"COOLING",accepted:false,quality_reason:"SUNRISE_SAVING",end_reason:"SUNRISE_COOLING_TARGET",target_peak_temperature:24,bucket_count:3,buckets:[{index:0,delta:-.05},{index:1,delta:-.1},{index:2,delta:-.15}],raw_status:"available",residual_rise:null,analysis:{sunrise_saving:true,checks:[],learning:{applied:false,promoted:false,before,after:before}}}];
      // Keep cooling as a legacy snapshot and supply explicit heating averages. Related: frontend/panel.js.
      const heating=window.cycles[1].analysis.learning;
      heating.before={...before,diagnostics:{...before.diagnostics,current_average_confidence:0,long_term_average_confidence:.8}};
      heating.after={...after,diagnostics:{...after.diagnostics,current_average_confidence:.625,long_term_average_confidence:.75}};
      before.promotion.buckets=[{index:0,score:0},{index:1,score:.8},{index:3,score:1}];
      // Compare a later sunrise with one inside the observation window. Related: frontend/panel.js.
      const comparison={predicted_peak:25,maximum_excess:0,sunrise_at:Date.parse(base.ended_at)/1000+60};
      window.cycles[0].analysis.sunrise_peak_excess=comparison;
      window.cycles[1].analysis.sunrise_peak_excess={...comparison,sunrise_at:Date.parse(base.off_at)/1000+60};
      const curves={};for(const kind of ["WARM_HEATING","PREDICTIVE_WARM_HEATING","COOLING"])curves[kind]={accepted:kind==="WARM_HEATING"?1:0,rejected:kind==="WARM_HEATING"?2:0,current_confidence:0,long_term_confidence:0,current:[],long_term:[]};
      curves.WARM_HEATING.promotion=after.promotion;
      window.hass={config:{unit_system:{temperature:"°C"},time_zone:"Asia/Seoul"},connection:{connected:true,subscribeEvents:async()=>()=>{}},states:{"climate.living":{state:"auto",attributes:{friendly_name:"거실",current_temperature:25,temperature:24}},"climate.bedroom":{state:"off",attributes:{friendly_name:"침실"}}},
        callService:()=>{throw Error("analysis dispatched a control command");},callWS:async query=>{
          if(query.type==="config/entity_registry/list")return [{platform:"adaptive_floor_heating",entity_id:"climate.living",unique_id:"living"},{platform:"adaptive_floor_heating",entity_id:"climate.bedroom",unique_id:"bedroom"}];
          if(query.type==="history/history_during_period")return {};
          // Exercise both exports without dispatching commands. Related: runtime.py, frontend/panel.js.
          if(query.type==="adaptive_floor_heating/operation_history")return {status:"ready",events:window.onEvents};
          if(query.type==="adaptive_floor_heating/curve_memory")return {status:"ready",curves};
          // Keep the independent cooling chart outside full cycle-query assertions. Related: panel.js.
          if(query.type==="adaptive_floor_heating/cooling_chart")return {status:"unavailable"};
          // Independent collection-only pages do not consume cycle-query assertions. Related: natural_cooling.py.
          if(query.natural_cooling)return {status:"ready",records:window.naturalRecords||[],total:(window.naturalRecords||[]).length,snapshot:1};
          window.calls.push(query);
          if(window.fail)throw Error("unauthorized");if(window.unavailable)return {status:"unavailable",cycles:[]};
          if(window.hold)return new Promise(resolve=>window.pending.push({query,resolve}));
          if(query.heating_holds)return {status:"ready",rows:[{cycle_id:"hold-1",outdoor_start:4,outdoor_end:2}],total:1,snapshot:1};
          const rows=(window.exportCycles||window.cycles).filter(cycle=>(!query.curve_type||query.curve_type===cycle.curve_type)&&(query.accepted===undefined||query.accepted===cycle.accepted));
          const offset=query.offset||0;return {status:"ready",cycles:structuredClone(rows.slice(offset,offset+(query.limit||30))),total:rows.length,offset,snapshot:query.snapshot??250,raw_retention_days:14,cycle_retention_days:30};
        }};window.panel.hass=window.hass;
    });
    const panel=page.locator("adaptive-floor-heating-panel"),analysis=panel.locator("#learning");
    await page.waitForFunction(()=>window.panel.learningStatus==="ready");
    assert.equal(await page.evaluate(()=>window.calls.filter(query=>!query.heating_only).length),0,"full cycle reads are lazy outside analysis");
    await panel.getByRole("tab",{name:"학습 분석",exact:true}).click();
    await page.waitForFunction(()=>window.panel.cyclesStatus==="ready");
    assert.match(await panel.locator(".cycle-retention").innerText(),/회차·진단 최근 30일 · 원시 5분 관측 최근 14일 보관/);
    await page.evaluate(()=>{window.exportCycles=Array.from({length:205},(_,index)=>({...window.cycles[0],id:`export-${index}`}));window.exports=[];window.panel.downloadJsonFile=(data,name)=>window.exports.push({data,name});});
    // Retain each recorded pattern/raw state and legacy omissions in the learning export.
    // Related: solar_observation.py, panel.js, panel.en.js.
    await page.evaluate(()=>{
      window.solarSamples=[
        {weather_pattern:"sunny",weather_state:"sunny",sunny:1},
        {weather_pattern:"cloudy",weather_state:"partlycloudy",sunny:0},
        {weather_pattern:"rain_snow",weather_state:"rainy",sunny:0},
        {weather_pattern:"rain_snow",weather_state:"snowy",sunny:0},
        {weather_pattern:null,weather_state:"unavailable",sunny:null},
        {weather_pattern:null,weather_state:"windy",sunny:0},
        {sunny:0},{sunny:1},{sunny:null},
      ].map((sample,i)=>({...sample,at:4900+i*300,temperature:22,elevation:10,outdoor_temperature:3}));
      window.exportCycles[2]={...window.exportCycles[2],curve_type:"SOLAR_GAIN",
        analysis:{solar_samples:window.solarSamples}};
      // Retain measured learning snapshots and preserve genuinely missing legacy fields.
      // Related: panel.js compactLearningCycles and curve_storage.py _learning_state.
      window.exportCycles[3]={...window.cycles[1],id:"export-3",analysis:structuredClone(window.cycles[1].analysis)};
      // Export the original confirmed stop without reconstructing it from the current model.
      // Related: runtime.py _record_peak_comparison, storage.py and test_curve_storage.py.
      const peak={kind:"hybrid_v1",temperature:23,base_residual:.5,outdoor_correction:0,reaction_correction:0,
        limit_correction:0,predicted_peak:23.5,sample_count:3,nearby_samples:3,outdoor_samples:3,
        calibration_samples:0,outdoor_status:"untrained",duration_extrapolated:false};
      window.exportCycles[3].analysis.prediction_comparison={off_at:1000,predictions:{curve:23.5},actual_peak:23.4,
        decision_target:23.3,advance_minutes:3,heating_start_temperature:22,peak_forecast:peak,
        decision_forecast:{cycle_id:"export-3",generated_at:998,forecast:peak}};
      window.exportCycles[4]={...window.cycles[2],id:"export-4"};
      window.exportCycles[104]={...window.cycles[2],id:"export-104",analysis:{learning:{applied:false}}};
    });
    // Verify comparison, unconfirmed OFF and legacy exports. Related: frontend/panel.js.
    await page.evaluate(()=>{
      const saving={applied:true,reason:"saving_off"};
      const [first,second]=window.exportCycles;
      first.id="hold-1";
      first.analysis={...first.analysis,prediction_comparison:{off_control:{automatic_saving:saving}}};
      // Optional extension evidence must survive both exports unchanged. Related: extension_history.py, runtime.py.
      window.extensionHistory={version:1,cycle_id:first.id,started_at:100,dropped:0,reviews:[
        {at:2860,elapsed_minutes:46,interval:9,status:"applied",reason:"DYNAMIC_EXTENSION",
          path:"dynamic",decision:"HEATING",previous_plan:46,planned_minutes:51,granted_minutes:5,
          forecast:{outdoor_correction:.1,reaction_correction:-.05},
          saving:{candidates:[{minutes:35,required_peak:23.1}]},common:{reason:"ELIGIBLE"},
          plan_changes:[{reason:"SUNRISE_REPRICED",before:{planned_minutes:65},after:{planned_minutes:30}}]}]};
      const attrs=window.hass.states["climate.living"].attributes;
      attrs.departure_observation={status:"compared",count:30,last:{actual:22.8}};
      attrs.departure_observation_history={status:"compared",history:Array.from({length:30},(_,i)=>({deadline:i+100,actual:22.8})),
        events:[{reason:"REPORT_GAP",at:100}],forecast:{deadline:200}};
      attrs.morning_saving={status:"ready",candidates:[{minutes:35,required_peak:23.1}]};
      first.analysis.prediction_comparison.off_control.extension_history=window.extensionHistory;
      const trace={cycle_id:first.id,trace_id:"trace-1",start_reason:"THRESHOLD_START",
        last_forecast:{predicted_minimum:22.6},request:{threshold:22.5}};
      first.analysis.start_trace=trace;
      // Keep shadow estimates and matched errors across both exports. Related: start_learning.py.
      trace.request.delay_estimate={mode:"shadow",baseline_minutes:18,estimated_minutes:25,source:"gap"};
      // Keep the shadow minimum separate from active control. Related: start_minimum.py, panel.js.
      trace.request.minimum_estimate={mode:"shadow",status:"hybrid",predicted_minimum:22.4,group_count:2};
      // Verify feedback and exclusions in both JSON exports. Related: start_feedback.py.
      trace.request.feedback={mode:"shadow",corrected_minimum:22.3,guard_margin:.1};
      first.analysis.start_result={actual_minimum:22.3,lower_shortfall:.2,delay_minutes:30,
        start_feedback:{status:"saving"},
        minimum_comparison:{candidate_error:-.1,baseline_error:null},
        delay_comparison:{baseline_error_minutes:12,candidate_error_minutes:5}};
      window.onEvents=[{kind:"on_decision",at:100,data:{trace_id:"trace-1",command:"buffered"}},
        {kind:"on_prediction",at:101,data:trace},
        {kind:"on_result",at:900,data:{cycle_id:first.id,start_result:first.analysis.start_result}},
        {kind:"off_extension_review",at:2860,data:{cycle_id:first.id,review:window.extensionHistory.reviews[0]}}];
      window.hass.states["climate.living"].attributes.operation_history_available=true;
      second.analysis={...second.analysis,off_snapshot:{off_control:{automatic_saving:{applied:false}}}};
      second.analysis.off_snapshot.off_control.extension_history=window.extensionHistory;
    });
    await page.evaluate(()=>{window.exportSourceBefore=JSON.stringify(window.exportCycles);});
    await panel.locator(".room-actions .learning-download").click();
    await page.waitForFunction(()=>window.exports.length===1);
    assert.equal(await page.evaluate(()=>window.exports[0].data.schema),"adaptive_floor_heating.learning_export.v1");
    assert.equal(await page.evaluate(()=>window.exports[0].data.natural_cooling.prediction_applied),false);
    assert.equal(await page.evaluate(()=>window.exports[0].data.cycles.included),205);
    assert.equal(await page.evaluate(()=>window.exports[0].data.cycles.rows[204].id),"export-204");
    assert.equal(await page.evaluate(()=>window.exports[0].data.heating_holds.rows[0].outdoor_end),2);
    assert.equal(await page.evaluate(()=>window.exports[0].data.heating_holds.rows[0].automatic_saving.reason),"saving_off");
    assert.equal(await page.evaluate(()=>window.exports[0].data.cycles.rows[1].analysis.off_snapshot.off_control.automatic_saving.applied),false);
    assert.equal(await page.evaluate(()=>window.exports[0].data.cycles.rows[2].analysis.prediction_comparison),undefined);
    assert.deepEqual(await page.evaluate(()=>window.exports[0].data.cycles.rows[2].analysis.solar_samples),await page.evaluate(()=>window.solarSamples));
    assert.deepEqual(await page.evaluate(()=>window.exports[0].data.cycles.rows[3].analysis.learning),
      await page.evaluate(()=>window.exportCycles[3].analysis.learning),"export retains before/after bins, sample counts and promotion gates");
    assert.deepEqual(await page.evaluate(()=>window.exports[0].data.cycles.rows[3].analysis.prediction_comparison),
      await page.evaluate(()=>window.exportCycles[3].analysis.prediction_comparison),"confirmed stop evidence remains exact in the learning JSON");
    assert.equal(await page.evaluate(()=>window.exports[0].data.cycles.rows[4].analysis),null);
    assert.deepEqual(await page.evaluate(()=>window.exports[0].data.cycles.rows[104].analysis.learning),{applied:false},"missing legacy stages remain absent on later pages");
    assert.deepEqual(await page.evaluate(()=>window.exports[0].data.cycles.rows[204].analysis.learning),
      await page.evaluate(()=>window.exportCycles[204].analysis.learning),"learning evidence survives every export page");
    assert.equal(await page.evaluate(()=>JSON.stringify(window.exportCycles)===window.exportSourceBefore),true,"export never changes source evidence");
    assert.equal(await page.evaluate(()=>{
      const exported=window.exports[0].data.cycles.rows[3].analysis.learning;
      exported.before.current[0].delta=999;
      return window.exportCycles[3].analysis.learning.before.current[0].delta;
    }),.05,"exported arrays are detached from the source");
    assert.match(await analysis.locator(".learning-download-status").textContent(),/205건/);
    await page.evaluate(()=>{window.exportCycles=window.cycles;});
    await page.evaluate(()=>window.panel.downloadPredictionData());
    const [cycle,events]=await page.evaluate(()=>[window.exports[0].data.cycles.rows[0],
      window.exports[1].data.operation_history.events]);
    assert.equal(events[0].data.command,"buffered");
    assert.equal(events[1].data.cycle_id,cycle.id);
    assert.deepEqual(events[1].data,cycle.analysis.start_trace);
    assert.deepEqual(events[2].data.start_result,cycle.analysis.start_result);
    const extension=await page.evaluate(()=>window.extensionHistory);
    // Render recorded grants, missing legacy values and cycle-matched changes. Related: panel.js reservationEvidence.
    const evidence=await page.evaluate(()=>{
      const control={extension_history:window.extensionHistory};
      const saved=window.panel.operationEvents;
      window.panel.operationEvents=[{kind:"off_plan_change",data:{changes:[
        {cycle_id:"unrelated",at:3000,reason:"TARGET_CHANGED",before:{planned_minutes:99},after:null},
        {cycle_id:window.extensionHistory.cycle_id,at:3001,reason:"TARGET_CHANGED",before:{planned_minutes:51},after:null}
      ]}}];
      const result=window.panel.reservationEvidence(control);
      const integrated=window.panel.predictionStopRows({off_control:control},"°C");
      const empty=window.panel.reservationEvidence({});
      const polling=window.panel.reservationEvidence({extension_history:{reviews:[
        {status:"not_evaluated",reason:"OUTSIDE_REVIEW_WINDOW",at:3000,granted_minutes:0}
      ]}});
      const language=window.panel._hass.language;
      window.panel._hass.language="en";
      const english=window.panel.reservationEvidence(control);
      window.panel._hass.language=language;
      window.panel.operationEvents=saved;
      return {result,integrated,empty,english,polling};
    });
    assert.match(evidence.result.latest,/51\.0분 → 예약 없음/);
    assert.ok(!JSON.stringify(evidence.result).includes("99.0"));
    assert.ok(evidence.integrated.some(row=>String(row[1]).includes("연장 검토")));
    assert.ok(JSON.stringify(evidence.result).includes("이번 5.0분"));
    assert.equal(evidence.empty.latest,"기록 없음");
    assert.ok(evidence.polling.rows.some(row=>String(row[0]).includes("검토 미실시")));
    assert.ok(!evidence.polling.rows.some(row=>String(row[0]).startsWith("연장 검토 ·")));
    assert.match(evidence.english.latest,/No reservation/);
    assert.equal(await page.evaluate(()=>window.exports[0].data.climate.attributes.departure_observation_history.history.length),30);
    assert.equal(await page.evaluate(()=>window.exports[1].data.climate.attributes.departure_observation_history.history.length),30);
    // Do not drop past saving/observation values already supplied by Recorder. Related: runtime.py, panel.js.
    const retained=await page.evaluate(()=>window.panel.compactPredictionHistory({"climate.living":[
      {s:"auto",lu:100,a:{morning_saving:{candidates:[{minutes:35}]},departure_observation:{status:"observing"},faults:["overheat"],startup_status:"waiting"}}
    ]},"climate.living")["climate.living"][0].a);
    assert.equal(retained.morning_saving.candidates[0].minutes,35);
    assert.equal(retained.departure_observation.status,"observing");
    assert.deepEqual(retained.faults,["overheat"]);
    assert.equal(retained.startup_status,"waiting");
    assert.deepEqual(cycle.analysis.prediction_comparison.off_control.extension_history,extension);
    assert.deepEqual(await page.evaluate(()=>window.exports[0].data.cycles.rows[1].analysis.off_snapshot
      .off_control.extension_history),extension);
    assert.deepEqual(events[3].data.review,extension.reviews[0]);
    assert.deepEqual(await page.evaluate(()=>window.panel.compactPredictionHistory({"climate.living":[
      {s:"auto",lu:2860,a:{off_prediction:{off_control:{extension_history:window.extensionHistory}},
        last_off_prediction:{off_control:{extension_history:window.extensionHistory}},
        hybrid_control_support:{extension_history:window.extensionHistory}}}
    ]},"climate.living")["climate.living"][0].a.off_prediction.off_control.extension_history),extension);
    assert.equal(events[1].data.request.delay_estimate.estimated_minutes,25);
    assert.equal(events[2].data.start_result.delay_comparison.candidate_error_minutes,5);
    assert.equal(events[1].data.request.minimum_estimate.predicted_minimum,22.4);
    assert.equal(events[1].data.request.feedback.corrected_minimum,22.3);
    assert.equal(events[2].data.start_result.start_feedback.status,"saving");
    assert.equal(events[2].data.start_result.minimum_comparison.baseline_error,null);
    // Include the pre-ON selector without adding a learned model. Related: panel.js drawCycleAnalysis.
    assert.equal(await analysis.locator(".analysis-stat").count(),6);
    assert.equal(await panel.locator(".accepted-counts dt").count(),5);
    // Verify the selected type drives history. Related: frontend/panel.js.
    assert.equal(await analysis.locator(".analysis-record").count(),3);
    assert.match(await analysis.locator(".analysis-stat").first().textContent(),/학습 반영 1회제외 2회/);
    const detail=analysis.locator(".analysis-detail-body");
    assert.match(await detail.textContent(),/INVALID_RESIDUAL_RISE/);
    assert.equal(await detail.locator("details[open]").count(),0);
    assert.match(await detail.textContent(),/품질 검사 근거/);
    assert.doesNotMatch(await detail.textContent(),/일출 이후 예상 최고점 초과/);
    assert.equal(await analysis.getByRole("button",{name:"다시 시도",exact:true}).count(),0);
    assert.match(await detail.textContent(),/5\.40 °C/);assert.match(await detail.textContent(),/0\.00 °C ~ 5\.00 °C/);
    assert.match(await detail.textContent(),/22:40/);assert.match(await detail.textContent(),/140\.00 분/);
    await detail.getByText("5분 관측 데이터",{exact:true}).click();
    assert.equal(await detail.locator(".analysis-bucket-chart path.actual").count(),1);
    assert.equal((await detail.locator(".analysis-bucket-chart path.actual").getAttribute("d")).split("M").length-1,2,"missing buckets are not connected");
    assert.match(await detail.textContent(),/반영하지 않았습니다/);
    assert.equal(await detail.locator(".learning-impact").count(),0);
    await analysis.locator(".analysis-record").nth(1).click();
    // Keep aggregate evidence in the model card only. Related: frontend/panel.js.
    const model=analysis.locator(".analysis-model-evidence");
    assert.doesNotMatch(await detail.textContent(),/첫 기준 미달 구간|이번 회차의 장기 학습 판정 근거/);
    assert.equal(await detail.locator(".off-condition").count(),0);
    assert.match(await model.textContent(),/첫 기준 미달 구간 0–5분 · 변동 기준 미충족/);
    assert.doesNotMatch(await detail.textContent(),/품질 검사 근거/);
    assert.match(await detail.textContent(),/일출 이후 예상 최고점 초과/);
    // Check the shared OFF summary and expanded explanation. Related: frontend/panel.js.
    const condition=model.locator(".off-condition").first();
    assert.match(await condition.locator("summary").textContent(),/가동 60~90분 · OFF 시 0~0.5°C\/h.*최소 3회 더 필요 · 현재 3회/);
    assert.match(await condition.textContent(),/항목마다 따로 난방할 필요는 없습니다/);
    assert.match(await condition.textContent(),/시작 온도 22~23°C/);
    assert.equal(await condition.locator("li").count(),0);
    assert.match(await model.locator(".off-condition").nth(1).textContent(),/기록 간 차이가 큼/);
    assert.match(await model.locator(".off-condition").nth(2).textContent(),/승격 가능/);
    assert.match(await analysis.locator(".analysis-model-evidence").textContent(),/예측 정확도를 뜻하지 않습니다/);
    assert.match(await detail.textContent(),/장기 학습 반영됨/);
    assert.match(await detail.textContent(),/최근 커브 평균 신뢰도0\.0%62\.5%\+62\.5%p/);
    assert.match(await detail.textContent(),/장기 커브 평균 신뢰도80\.0%75\.0%-5%p/);
    await detail.getByText("학습 반영 결과",{exact:true}).click();
    await detail.getByText("최근 학습 5분 구간 반영 전후",{exact:true}).click();
    assert.match(await detail.textContent(),/학습 횟수/);
    const impact=detail.locator(".learning-impact");
    assert.equal(await impact.isVisible(),true);
    assert.match(await impact.textContent(),/신규 1개 · 기존 갱신 1개/);
    assert.match(await impact.textContent(),/0–5분.*-0.050 °C/);
    assert.match(await impact.textContent(),/기록 2회 → 3회/);
    await page.evaluate(()=>window.panel.drawCycleAnalysis());
    assert.equal(await detail.getByText("학습 반영 결과",{exact:true}).evaluate(element=>element.parentElement.open),true,"refresh preserves expanded evidence");
    // Exercise the real asynchronous refresh, not just a direct redraw.
    // Related: panel.js loadCycles query context and language-independent disclosure IDs.
    await page.evaluate(()=>{window.hold=true;window.pending=[];window.panel.refreshVisibleLearning();});
    assert.equal(await page.evaluate(()=>window.panel.selectedCycle),'["accepted","WARM_HEATING"]');
    assert.equal(await detail.locator('details[data-disclosure-key="learning"]').evaluate(element=>element.open),true);
    assert.equal(await detail.locator('details[data-disclosure-key="learning-changes"]').evaluate(element=>element.open),true);
    assert.match(await analysis.locator(".analysis-notice").textContent(),/이전 조회 결과/);
    await page.evaluate(()=>{
      window.pending[0].resolve({status:"ready",cycles:structuredClone(window.cycles.filter(cycle=>cycle.curve_type==="WARM_HEATING")),total:3});
      window.hold=false;window.pending=[];
    });
    await page.waitForFunction(()=>window.panel.cyclesStatus==="ready");
    assert.equal(await page.evaluate(()=>window.panel.selectedCycle),'["accepted","WARM_HEATING"]');
    assert.equal(await detail.locator('details[data-disclosure-key="learning-changes"]').evaluate(element=>element.open),true);
    await page.evaluate(async()=>{window.fail=true;await window.panel.loadCycles();window.fail=false;});
    assert.equal(await page.evaluate(()=>window.panel.cyclesStatus),"error");
    assert.equal(await page.evaluate(()=>window.panel.selectedCycle),'["accepted","WARM_HEATING"]');
    assert.match(await analysis.locator(".analysis-notice").textContent(),/실패.*이전 조회 결과/);
    assert.equal(await detail.locator('details[data-disclosure-key="learning-changes"]').evaluate(element=>element.open),true);
    await page.evaluate(()=>window.panel.loadCycles());
    const refreshEnglishCopy=fs.readFileSync(path.resolve(__dirname,"../../../custom_components/adaptive_floor_heating/frontend/panel.en.js"),"utf8");
    await page.addScriptTag({content:refreshEnglishCopy.replace("export default","window.refreshEnglishCopy =")});
    for(const language of ["en","ko"]){
      await page.evaluate(async language=>{
        window.panel.panelEnglishCopy=window.refreshEnglishCopy;
        window.panel._hass.language=language;await window.panel.syncPanelLanguage();
      },language);
      if(language==="en"){
        await page.evaluate(async()=>{window.fail=true;await window.panel.loadCycles();window.fail=false;});
        assert.match(await analysis.locator(".analysis-notice").textContent(),/Showing results from the previous read/);
      }
      for(const unit of ["°C","°F"]){
        await page.evaluate(async unit=>{
          window.panel._hass.config.unit_system.temperature=unit;
          await window.panel.loadCycles();
        },unit);
        assert.equal(await page.evaluate(()=>window.panel.selectedCycle),'["accepted","WARM_HEATING"]');
        for(const key of ["learning","learning-changes"]){
          assert.equal(await detail.locator(`details[data-disclosure-key="${key}"]`).evaluate(element=>element.open),true,`${language}/${unit} preserves ${key}`);
        }
      }
    }
    await page.evaluate(()=>{window.panel._hass.config.unit_system.temperature="°C";});
    await panel.locator(".room-actions .panel-refresh").click();
    await page.waitForFunction(()=>window.panel.cyclesStatus==="ready");
    assert.equal(await page.evaluate(()=>window.panel.selectedCycle),'["accepted","WARM_HEATING"]',"toolbar refresh preserves the selected record");
    assert.equal(await detail.locator('details[data-disclosure-key="learning-changes"]').evaluate(element=>element.open),true);
    await page.evaluate(async()=>{
      window.retainedCycles=window.cycles;
      window.cycles=window.cycles.filter(cycle=>cycle.id!=="accepted");
      window.exportCycles=window.cycles;
      await window.panel.loadCycles();
    });
    assert.equal(await page.evaluate(()=>window.panel.selectedCycle),'["field","WARM_HEATING"]',"a removed selection falls back to the first remaining record");
    assert.equal(await detail.locator("details[open]").count(),0,"a different record does not inherit disclosure state");
    await page.evaluate(async()=>{window.cycles=window.retainedCycles;window.exportCycles=window.cycles;await window.panel.loadCycles();});
    await analysis.locator(".analysis-record").nth(2).click();
    assert.match(await detail.textContent(),/INCOMPLETE_PEAK/);assert.match(await detail.textContent(),/PEAK_TIMEOUT/);
    assert.match(await detail.textContent(),/구형 기록/);assert.equal(await detail.locator("svg").count(),0);
    await analysis.locator('[data-kind="COOLING"]').click();
    assert.equal(await analysis.locator(".analysis-record").count(),2);
    await analysis.locator(".analysis-record").first().click();
    assert.match(await detail.textContent(),/보존기간이 지나/);assert.match(await detail.textContent(),/냉각/);
    assert.match(await detail.textContent(),/최근 커브 평균 신뢰도40\.0%55\.0%\+15%p/);
    assert.match(await detail.textContent(),/장기 커브 평균 신뢰도기록 없음기록 없음—/);
    await detail.getByText("지속 하강 관측",{exact:true}).click();
    assert.match(await detail.innerText(),/최고점부터 지속 하강까지\s+10\.00 분/);
    assert.match(await detail.innerText(),/1\.60 °C\/h²/);
    await analysis.locator(".analysis-record").nth(1).click();
    assert.match(await detail.textContent(),/일출 절약 · 기록 전용/);
    assert.match(await detail.textContent(),/냉각 기록 종료 온도23\.50 °C/);
    assert.match(await detail.textContent(),/SUNRISE_COOLING_TARGET/);
    assert.match(await detail.textContent(),/최고점 이후 평균 변화율 \(저장 버킷 기준\)/);assert.match(await detail.textContent(),/-1\.20 °C\/h/);
    assert.match(await detail.textContent(),/최고점 이후 누적 변화량 \(저장 버킷 합계\)/);assert.match(await detail.textContent(),/-0\.30 °C/);
    await analysis.locator('[data-kind="WARM_HEATING"]').click();
    await analysis.locator(".analysis-accepted").selectOption("false");
    await page.waitForFunction(()=>window.panel.cyclesStatus==="ready"&&window.panel.cyclesData.cycles.length===2);
    const query=await page.evaluate(()=>window.calls.at(-1));
    assert.equal(query.curve_type,"WARM_HEATING");assert.equal(query.accepted,false);
    // A late response from the previous card must not repopulate an empty selection. Related: panel.js.
    await page.evaluate(()=>{window.hold=true;});
    await analysis.locator('[data-kind="COOLING"]').click();
    await analysis.locator('[data-kind="SOLAR_GAIN"]').click();
    assert.equal(await analysis.locator(".analysis-record").count(),0,"changed filters cannot display the previous query's records");
    assert.deepEqual(await page.evaluate(()=>window.pending.map(({query})=>[query.curve_type,query.accepted])),[["COOLING",false],["SOLAR_GAIN",false]]);
    await page.evaluate(()=>window.pending[1].resolve({status:"ready",cycles:[],total:0}));
    await page.waitForFunction(()=>window.panel.cyclesStatus==="ready");
    await page.evaluate(()=>{
      window.pending[0].resolve({status:"ready",cycles:[window.cycles[4]],total:1});
      window.pending=[];window.hold=false;
    });
    assert.equal(await analysis.locator(".analysis-record").count(),0);
    assert.equal(await analysis.locator(".analysis-detail").isVisible(),false);
    assert.match(await analysis.locator(".analysis-curves h2").textContent(),/일출 자연 상승/);
    await analysis.locator('[data-kind="WARM_HEATING"]').click();
    await analysis.locator(".analysis-record").first().click();
    await page.evaluate(()=>{window.hass.config.unit_system.temperature="°F";window.panel.hass={...window.hass};});
    await page.waitForFunction(()=>window.panel.cyclesStatus==="ready");
    assert.match(await detail.textContent(),/75\.20 °F/);assert.match(await detail.textContent(),/9\.72 °F/);
    assert.match(await detail.textContent(),/0\.00 °F ~ 9\.00 °F/);
    assert.match(await detail.textContent(),/0\.36 °F/);assert.match(await detail.textContent(),/0\.54 °F/);assert.match(await detail.textContent(),/0\.18 °F/);
    await page.evaluate(()=>{window.hass.config.unit_system.temperature="°C";window.panel.hass={...window.hass};});
    await page.waitForFunction(()=>window.panel.cyclesStatus==="ready");
    await analysis.locator(".analysis-model-state").evaluate(element=>{element.open=true;});
    if(process.argv[3])await page.screenshot({path:process.argv[3],fullPage:true});
    for(const width of [900,700,360,320]){
      await page.setViewportSize({width,height:1100});await page.waitForTimeout(120);
      assert.equal(await analysis.evaluate(element=>element.scrollWidth<=element.clientWidth+1),true,`overflow at ${width}`);
      assert.equal(await detail.evaluate(element=>element.closest(".analysis-detail").previousElementSibling?.getAttribute("aria-pressed")),"true","mobile detail follows selected record");
      assert.equal(await analysis.locator(".analysis-list").evaluate(element=>element.scrollHeight<=element.clientHeight+1),true,"mobile details are not clipped inside a scrolling list");
    }
    if(process.argv[3]){
      await page.evaluate(()=>{
        const colors={"--primary-text-color":"#e6e6e6","--secondary-text-color":"#a5abb4","--primary-background-color":"#111318","--card-background-color":"#1c2027","--secondary-background-color":"#293241","--divider-color":"#373d49","--primary-color":"#44b9ef","--warning-color":"#e9a743"};
        Object.entries(colors).forEach(([key,value])=>window.panel.style.setProperty(key,value));document.body.style.background="#111318";
      });
      await page.setViewportSize({width:360,height:1100});
      assert.equal(await detail.locator(".analysis-table td").first().evaluate(element=>getComputedStyle(element).color),"rgb(230, 230, 230)","dark-mode evidence remains readable");
      await page.screenshot({path:process.argv[3].replace(/\.png$/,"-mobile.png"),fullPage:true});
      await page.setViewportSize({width:1280,height:1100});
      await page.waitForTimeout(120);
      await page.screenshot({path:process.argv[3].replace(/\.png$/,"-dark.png"),fullPage:true});
    }
    const decoded=await page.evaluate(()=>window.panel.decodeHistory([
      {lu:1,s:"heat",a:{current_temperature:23,temperature:24,heater_confirmed_on:true}},
      {lu:2},{lu:3,s:"unavailable"},{lu:4,a:{current_temperature:24,temperature:24,heater_confirmed_on:true}},
      {lu:5,s:"heat"},{lu:6,a:{}},
    ],1000,6000));
    assert.deepEqual(decoded.map(row=>[row.time,row.heater,row.current]),[[1000,true,23],[3000,null,null],[5000,true,24],[6000,null,null]]);
    await page.evaluate(()=>{window.hold=true;});
    await page.evaluate(()=>window.panel.refreshVisibleLearning());
    await panel.locator("#room").selectOption("bedroom");
    await page.waitForFunction(()=>window.pending.length===2);
    await page.evaluate(()=>{window.pending[1].resolve({status:"ready",cycles:[],total:0});});
    await page.waitForFunction(()=>window.panel.cyclesStatus==="ready");
    await page.evaluate(()=>{window.pending[0].resolve({status:"ready",cycles:window.cycles,total:4});window.hold=false;});
    assert.equal(await analysis.locator(".analysis-record").count(),0);assert.match(await analysis.locator(".analysis-notice").textContent(),/없습니다/);
    await page.evaluate(()=>{window.fail=true;window.panel.refreshVisibleLearning();});
    await page.waitForFunction(()=>window.panel.cyclesStatus==="error");assert.match(await analysis.locator(".analysis-notice").textContent(),/실패/);
    await page.evaluate(()=>{window.fail=false;window.unavailable=true;});await analysis.locator(".analysis-refresh").click();
    await page.waitForFunction(()=>window.panel.cyclesStatus==="unavailable");
    await page.evaluate(()=>{window.unavailable=false;});await analysis.locator(".analysis-refresh").click();
    await page.waitForFunction(()=>window.panel.cyclesStatus==="ready");
    // Exercise the actual recorded sample table in both languages and temperature units.
    // Related: solar_observation.py, panel.en.js.
    await page.setViewportSize({width:320,height:1100});
    await page.evaluate(()=>{
      window.solarCycle={...window.cycles[0],id:"solar-weather",curve_type:"SOLAR_GAIN",
        analysis:{solar_samples:window.solarSamples}};
      window.panel.cyclesData={cycles:[window.solarCycle],total:1};
      window.panel.selectedCycle=window.panel.cycleKey(window.solarCycle);
      window.panel.drawCycleAnalysis();
    });
    let weatherTable=detail.locator("table").filter({hasText:"원본 날씨"});
    const column=async index=>weatherTable.locator("tbody tr").evaluateAll((rows,i)=>rows.map(row=>row.cells[i].textContent),index);
    assert.deepEqual(await column(5),["맑음","흐림","비·눈","비·눈","미상","미상","맑지 않음 (기존 기록)","맑음","미상"]);
    assert.deepEqual(await column(6),["sunny","partlycloudy","rainy","snowy","unavailable","windy","—","—","—"]);
    assert.match(await weatherTable.textContent(),/22\.00 °C/);
    await weatherTable.evaluate(table=>{table.closest("details").open=true;});
    assert.equal(await weatherTable.isVisible(),true);
    assert.equal(await analysis.evaluate(element=>element.scrollWidth<=element.clientWidth+1),true,"expanded solar weather table stays inside the mobile panel");
    assert.equal(await weatherTable.evaluate(table=>table.clientWidth>=1000&&table.rows[1].clientHeight<100),true,"solar evidence stays readable instead of wrapping one character per line");
    assert.equal(await weatherTable.evaluate(table=>{
      table.parentElement.scrollLeft=400;
      return table.parentElement.scrollLeft>0;
    }),true,"mobile solar evidence can be scrolled horizontally");
    if(process.argv[3])await page.screenshot({path:process.argv[3].replace(/\.png$/,"-solar-weather.png"),fullPage:true});
    const englishCopy=fs.readFileSync(path.resolve(__dirname,"../../../custom_components/adaptive_floor_heating/frontend/panel.en.js"),"utf8");
    await page.addScriptTag({content:englishCopy.replace("export default", "window.solarEnglishCopy =")});
    await page.evaluate(async()=>{
      window.panel.panelEnglishCopy=window.solarEnglishCopy;
      window.panel._hass.language="en";
      await window.panel.syncPanelLanguage();
    });
    weatherTable=detail.locator("table").filter({hasText:"Original weather"});
    assert.deepEqual(await column(5),["Sunny","Cloudy","Rain / Snow","Rain / Snow","Unknown","Unknown","Not sunny (legacy record)","Sunny","Unknown"]);
    assert.deepEqual(await column(6),["sunny","partlycloudy","rainy","snowy","unavailable","windy","—","—","—"]);
    await page.evaluate(()=>{
      window.panel._hass.config.unit_system.temperature="°F";
      window.panel.drawCycleDetail(window.solarCycle);
    });
    await page.waitForFunction(()=>document.querySelector("adaptive-floor-heating-panel").shadowRoot.querySelector(".analysis-detail-body").textContent.includes("Original weather"));
    assert.match(await weatherTable.textContent(),/71\.60 °F/);
    assert.deepEqual(await column(5),["Sunny","Cloudy","Rain / Snow","Rain / Snow","Unknown","Unknown","Not sunny (legacy record)","Sunny","Unknown"]);
    await page.evaluate(async()=>{
      window.panel._hass.language="ko";
      await window.panel.syncPanelLanguage();
    });
    await page.evaluate(()=>{window.hass.connection.connected=false;window.panel.hass={...window.hass};});
    assert.equal(await analysis.locator(".analysis-record").count(),0);assert.equal(await detail.locator("table").count(),0);
    assert.deepEqual(errors,[]);
    console.log("PASS: cycle summary/list, quality measurements/limits, timestamp timezone, accepted before/after/promotion, lossless detached paged exports, legacy omissions, actual refresh selection/disclosures, retained error evidence, bilingual Celsius/Fahrenheit, removed selection, raw expiry, filter isolation, gap-safe buckets, compressed state/attribute carry-forward, mobile layout, solar weather/raw states, stale room response, retry/unavailable/disconnect and no control commands.");
  }finally{await browser.close();}
})().catch(error=>{console.error(error);process.exitCode=1;});
