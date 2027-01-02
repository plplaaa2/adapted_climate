// Verify dashboard layout and diagnostic states against analysis. Related: panel.js and sensor.py.
const {chromium}=require(process.argv[2]||"playwright");
const assert=require("node:assert/strict"),path=require("node:path");
(async()=>{const browser=await chromium.launch({channel:"msedge",headless:true});try{
  const page=await browser.newPage(),errors=[];page.on("pageerror",e=>errors.push(e.message));
  await page.setContent("<adaptive-floor-heating-panel></adaptive-floor-heating-panel>");
  await page.addScriptTag({path:path.resolve(__dirname,"../../../custom_components/adaptive_floor_heating/frontend/panel.js")});
  await page.evaluate(()=>{
    window.panel=document.querySelector("adaptive-floor-heating-panel");
    const sensor=(key,id)=>({platform:"adaptive_floor_heating",entity_id:`sensor.${id}`,unique_id:`room_${key}`,config_entry_id:"room"});
    window.registry=[
      {platform:"adaptive_floor_heating",entity_id:"climate.room",unique_id:"room_climate",config_entry_id:"room"},
      sensor("prediction_status","prediction"),
      {platform:"adaptive_floor_heating",entity_id:"select.policy",unique_id:"room_prediction_mode",config_entry_id:"room"},
    ];
    window.hass={connection:{connected:true,subscribeEvents:async()=>()=>{}},config:{unit_system:{temperature:"°C"}},
      states:{"climate.room":{state:"auto",attributes:{temperature:23,current_temperature:22.4,min_temp:18,max_temp:30,target_temp_step:.1,supported_features:17,hvac_modes:["off","heat","auto"],preset_modes:["home","away"],preset_mode:"home",heater_confirmed_on:true,heater_command_pending:false,control_state:"HEATING",faults:[],off_prediction:{model:"curve",predicted_peak:24.1,confidence:.72,generated_at:1791000000}}},
        "sensor.prediction":{state:"heating_response",attributes:{device_class:"enum",learning_status:"heating",observation_status:"heating_response",prediction_status:"ready"}},
        "select.policy":{state:"balanced",attributes:{options:["eco","balanced","comfort"]}}},
      callWS:async command=>command.type==="config/entity_registry/list"?window.registry
        : command.type==="adaptive_floor_heating/curve_cycles"&&window.previousRuns
          ? {status:"ready",cycles:window.previousRuns} : {status:"unavailable",curves:{}},
      callService:()=>{throw Error("read-only panel issued a command");}};
    // The overview must not request a separate history for the room thermometer.
    window.hass.states["sensor.indoor"]={state:"22.4",attributes:{unit_of_measurement:"°C"}};
    window.hass.states["climate.room"].attributes.temperature_sensor_entity_id="sensor.indoor";
    window.historyRequests=[];
    const send=window.hass.callWS;
    window.hass.callWS=command=>{
      if(command.type==="history/history_during_period")window.historyRequests.push(command.entity_ids);
      return send(command);
    };
    window.panel.hass=window.hass;
    window.hass.states["climate.room"].attributes.learning_summary={normal_heating_cycles:6,cooling_segments:6,excluded_heating_records:12,base_samples:6,base_minimum:3,outdoor_samples:2,outdoor_minimum:4,outdoor_range:[-5,10],reaction_samples:6,reaction_minimum:4,comparison_count:2,mean_absolute_error:.3,last_normal_learning_at:1791000000,last_quality_reason:"INCOMPLETE_PEAK"};
    window.panel.hass={...window.hass};
  });
  const panel=page.locator("adaptive-floor-heating-panel");
  await page.waitForFunction(()=>window.panel.registryStatus==="ready");
  await panel.getByRole("tab",{name:"예측 분석",exact:true}).click();
  // Replay a scheduled stop independently of unrelated dashboard controls. Related: panel.js, runtime.py.
  if(process.argv.includes("--common-curve")){
    const sum=panel.locator(".prediction-additive");
    for(const unit of ["°C","°F"]){
      await page.evaluate(unit=>{
        window.hass.config.unit_system.temperature=unit;
        const attrs=window.hass.states["climate.room"].attributes;
        const forecast={kind:"hybrid_v1",temperature:22.6,base_residual:.806,outdoor_correction:0,
          reaction_correction:-.048,limit_correction:0,predicted_peak:23.153,common_curve_minutes:45,
          common_curve_correction:-.205,common_curve_samples:21,common_curve_actual_rise:0,common_curve_expected_rise:.205};
        Object.assign(attrs,{heater_confirmed_on:false,control_state:"IDLE",off_prediction:null,
          last_off_prediction:{off_at:Date.now()/1000,off_model:"hybrid",predictions:{curve:23.153},
            peak_forecast:forecast,off_control:{action:"plan_off",reason:"EXTENSION_LIMIT",comparable_cycles:18,
              workday_target:23.2,normal_target:23.5,
              extension_minutes:10.33,extension_limit:10.33,extension_remaining:0,planned_minutes:51.35,dynamic_extension:5}}});
        window.panel.hass={...window.hass};
      },unit);
      assert.match(await sum.textContent(),unit==="°C"?/공통 곡선 보정 \(45분\)-0\.205 °C/:/-0\.369 °F/);
    }
    // Confirm the incremental grant is distinct from the full extension. Related: panel.js.
    assert.match(await panel.locator('.previous-stop .cycle-decision dl').textContent(),/동적 역산 누적 연장5\.00분/);
    assert.match(await panel.locator('.previous-stop .cycle-decision dl').textContent(),/출근 전 목표73\.8 °F일반 목표74\.3 °F/);
    assert.deepEqual(errors,[]);
    console.log("PASS scheduled Hybrid correction in C and F and dynamic grant");
    return;
  }
  // Verify saved ON baselines independently of legacy dashboard assertions. Related: runtime.py, storage.py, panel.js.
  if(process.argv.includes("--start-temperature")){
    const sum=panel.locator(".prediction-additive");
    for(const kind of ["hybrid_v1","weighted_residual_v1","additive_v1"]){
      for(const unit of ["°C","°F"]){
        await page.evaluate(({kind,unit})=>{
          const attrs=window.hass.states["climate.room"].attributes;
          window.hass.config.unit_system.temperature=unit;
          Object.assign(attrs,{heater_confirmed_on:false,off_prediction:null,
            last_off_prediction:{off_at:1791000000,predictions:{curve:23.9},heating_start_temperature:21.8,
              peak_forecast:{kind,temperature:23,base_residual:.9,predicted_peak:23.9}}});
          window.panel.learningData={active_heating:{baseline:19}};
          window.panel.hass={...window.hass};
        },{kind,unit});
        const expected=unit==="°C" ? /난방 시작 온도21\.8 °C기준 실내온도23\.0 °C/
          : /난방 시작 온도71\.2 °F기준 실내온도73\.4 °F/;
        assert.match(await sum.textContent(),expected);
        assert.match(await panel.locator("#dashboard .forecast-values").textContent(),expected);
        await page.evaluate(()=>{
          delete window.hass.states["climate.room"].attributes.last_off_prediction.heating_start_temperature;
          window.panel.hass={...window.hass};
        });
        assert.match(await sum.textContent(),/난방 시작 온도—기준 실내온도/);
      }
    }
    // Check the existing English starting-temperature label. Related: panel.en.js, panel.js.
    await page.evaluate(()=>{
      window.panel.panelEnglishCopy={"난방 시작 온도":"Starting temperature"};
      window.hass.language="en";
      window.hass.states["climate.room"].attributes.last_off_prediction.heating_start_temperature=21.8;
      window.panel.hass={...window.hass};
    });
    assert.match(await sum.textContent(),/Starting temperature71\.2 °F/);
    for(const width of [320,1280]){
      await page.setViewportSize({width,height:1100});
      assert.equal(await sum.evaluate(element=>element.scrollWidth<=element.clientWidth+1),true);
    }
    // The saved baseline must not appear as a new heating cycle's temperature. Related: panel.js.
    await page.evaluate(()=>{
      const attrs=window.hass.states["climate.room"].attributes;
      attrs.heater_confirmed_on=true;
      attrs.off_prediction={model:"curve",peak_forecast:attrs.last_off_prediction.peak_forecast};
      window.panel.hass={...window.hass};
    });
    assert.doesNotMatch(await sum.textContent(),/난방 시작 온도|Starting temperature/);
    assert.deepEqual(errors,[]);
    console.log("PASS saved heating start temperature, missing legacy values, three forecast models, C/F and dashboard parity");
    return;
  }
  assert.equal(await panel.locator("#dashboard [data-value=initialLearning]").count(),0);
  assert.equal(await panel.locator("#dashboard [data-value=learning]").textContent(),"난방 곡선 관측 중");
  assert.equal(await panel.locator("#dashboard [data-value=observation]").count(),0);
  assert.equal(await panel.locator("#dashboard [data-value=predictionStatus]").count(),0);
  assert.equal(await panel.locator("#prediction [data-prediction=status]").textContent(),"예측 가능");
  assert.equal(await panel.locator("#prediction [data-prediction=initial-learning]").count(),0);
  assert.equal(await panel.locator("#prediction [data-prediction=learning]").count(),0);
  assert.equal(await panel.locator("#prediction [data-prediction=observation]").textContent(),"가동 중 반응 관측");
  assert.equal(await panel.getByRole("combobox",{name:"AUTO 학습 모델",exact:true}).count(),0);
  assert.equal(await panel.locator(".sensor-choice").count(),0);
  assert.equal(await panel.locator(".sensor-period,.sensor-observation,.sensor-chart").count(),0);
  assert.equal(await panel.locator(".forecast-status").textContent(),"예측 가능");
  assert.equal(await panel.locator('input[role="switch"][aria-label="온도 유지"]').count(),0);
  // Dashboard counts use the same accepted records as learning analysis. Related: panel.js.
  await page.evaluate(()=>{
    window.panel.learningData={curves:{WARM_HEATING:{accepted:6,rejected:99},COOLING:{accepted:0,rejected:20}}};
    window.panel.drawCycleAnalysis(true);
  });
  assert.deepEqual(await panel.locator(".accepted-counts dd").allTextContents(),["6회","—","0회","—","—"]);
  assert.equal(await panel.locator("#dashboard .prediction-cycle").count(),0);
  assert.equal(await panel.locator(".forecast-phase").textContent(),await panel.locator('#prediction [data-prediction=observation]').textContent());
  const checkForecast = async () => {
    for (const [dashboard,analysis] of [["status","status"],["phase","observation"]]) {
      assert.equal(await panel.locator(".forecast-"+dashboard).textContent(),
        await panel.locator('#prediction [data-prediction="'+analysis+'"]').textContent());
    }
  };
  await checkForecast();
  await page.evaluate(()=>{window.hass.states["sensor.prediction"].attributes.observation_status="idle";window.hass.states["sensor.prediction"].attributes.learning_status="applied";window.hass.states["sensor.prediction"].attributes.prediction_status="completed";window.panel.hass={...window.hass};});
  await checkForecast();
  assert.equal(await panel.locator("#prediction [data-prediction=status]").textContent(),"관측 완료");
  assert.equal(await panel.locator("#dashboard [data-value=learning]").textContent(),"학습 반영 완료");
  await page.evaluate(()=>{window.hass.states["sensor.prediction"].attributes.observation_status="fault";window.hass.states["sensor.prediction"].attributes.learning_status="storage_error";window.panel.hass={...window.hass};});
  assert.equal(await panel.locator("#prediction [data-prediction=observation]").textContent(),"오류");
  assert.equal(await panel.locator("#dashboard [data-value=learning]").textContent(),"학습 저장 오류");
  await page.evaluate(()=>{window.hass.connection.connected=false;window.panel.hass={...window.hass};});
  await checkForecast();
  await page.evaluate(()=>{window.hass.connection.connected=true;window.hass.states["sensor.prediction"].attributes.observation_status="heating_response";window.hass.states["sensor.prediction"].attributes.learning_status="heating";window.hass.states["sensor.prediction"].attributes.prediction_status="ready";window.panel.hass={...window.hass};});
  // Check both desktop columns and the mobile reading order. Related: panel.js.
  await panel.getByRole("tab",{name:"대시보드",exact:true}).click();
  await page.waitForFunction(()=>window.panel.registryStatus==="ready");
  await checkForecast();
  assert.equal(await page.evaluate(()=>window.historyRequests.flat().includes("sensor.indoor")),false);
  // Exercise a populated forecast and all five accepted counts across breakpoints. Related: panel.js.
  await page.evaluate(()=>{
    window.panel.learningData={curves:{
      WARM_HEATING:{accepted:32,rejected:7}, PREDICTIVE_WARM_HEATING:{accepted:12,rejected:2},
      COOLING:{accepted:41,rejected:3}, SOLAR_GAIN:{accepted:8,rejected:1}, SUNRISE_HEATING:{accepted:5,rejected:0},
    }};
    window.panel.drawCycleAnalysis(true);
    const attrs=window.hass.states["climate.room"].attributes;
    attrs.off_prediction.peak_forecast={kind:"weighted_residual_v1",temperature:22.4,base_residual:.7,predicted_peak:23.1,nearby_samples:7};
    window.panel.hass={...window.hass};
  });
  assert.deepEqual(await panel.locator(".accepted-counts dd").allTextContents(),["32회","12회","41회","8회","5회"]);
  for(const width of [1280,768,360]){
    await page.setViewportSize({width,height:1200});
    const [control,prediction,learning,history,duration,error]=await panel.evaluate(el=>
      [...el.shadowRoot.querySelectorAll("#dashboard .overview > article,#dashboard .dashboard-charts > article")]
        .map(item=>item.getBoundingClientRect().toJSON()));
    assert.equal(await panel.locator(".overview article:nth-child(2) .forecast-status").count(),1);
    assert.equal(await panel.locator(".overview article:nth-child(3) .accepted-counts").count(),1);
    assert.ok(learning.top>=prediction.bottom && history.top>=learning.bottom);
    if(width>700){
      assert.equal(control.top,prediction.top);
      assert.ok(Math.abs(control.width-prediction.width)<1);
      assert.equal(prediction.left,learning.left);
      assert.equal(duration.top,error.top);
      assert.ok(duration.right<error.left && Math.abs(duration.width-error.width)<1);
    } else {
      assert.ok(prediction.top>=control.bottom && error.top>=duration.bottom);
    }
    if(process.argv[3] && width===1280)await panel.locator(".overview").screenshot({path:process.argv[3]+".overview.png"});
  }
  await page.setViewportSize({width:1280,height:1100});
  await page.evaluate(()=>{
    delete window.hass.states["climate.room"].attributes.off_prediction.peak_forecast;
    window.panel.learningData=null;
  });
  // Keep the selected, current, and saved models distinct and show only their applicable outputs.
  const field=key=>panel.locator(key==="last-off-model"?'.previous-stop [data-cycle-value="model"]'
    :key==="last-off-decision"?'.previous-stop .cycle-decision dl':`[data-prediction="${key}"]`);
  await page.evaluate(()=>{
    const attrs=window.hass.states["climate.room"].attributes;
    Object.assign(attrs,{off_model:"hybrid",active_off_model:"runtime",prediction_on:false,
      heating_prediction_info:{model:"runtime",planned_minutes:45,planned_off_at:1791002700},
      runtime_off_plan:{planned_minutes:45},
      hybrid_control_support:{reason:"INSUFFICIENT_DURATION_SUPPORT",early_minimum_minutes:39.5,shorter_cycles:1,longer_cycles:2}});
    Object.assign(attrs.off_prediction,{off_model:"runtime",runtime_control_minimum:37,shortfall_minimum:42,required_heating_minutes:40,runtime_extrapolated:true});
    window.panel.hass={...window.hass};
  });
  await panel.getByRole("tab",{name:"예측 분석",exact:true}).click();
  assert.equal(await field("active-off-model").textContent(),"가동시간 모델 · 초기 가동 계획 45.0분");
  assert.match(await field("off-decision").textContent(),/가동시간 예약 유지.*짧은 쪽 1\/2회 · 긴 쪽 2\/2회/);
  assert.equal(await field("mode").textContent(),"꺼짐");
  assert.equal(await field("live-runtime").textContent(),"45분");
  assert.equal(await panel.locator('[data-prediction-label="live-runtime"]').textContent(),"예상 총 가동시간");
  assert.notEqual(await field("planned-end").textContent(),"해당 없음");
  assert.equal(await panel.locator(".runtime-details").isVisible(),true);
  assert.match(await panel.locator("[data-runtime-details]").textContent(),/예측 정지 최소 가동시간39\.5분 이후/);
  assert.equal(await panel.locator(".peak-details").isVisible(),false);
  assert.match(await panel.locator(".prediction-explanation").textContent(),/종료 예약은 유지/);
  await page.evaluate(()=>{
    const attrs=window.hass.states["climate.room"].attributes;
    attrs.active_off_model="hybrid";
    const forecast={kind:"hybrid_v1",temperature:23,base_residual:1,outdoor_correction:-.2,reaction_correction:.1,limit_correction:0,predicted_peak:23.9,sample_count:6,nearby_samples:3,outdoor_samples:4,outdoor_status:"extrapolated"};
    attrs.off_prediction={model:"curve",off_model:"hybrid",predicted_peak:23.9,peak_forecast:forecast};
    window.panel.hass={...window.hass};
  });
  const sum=panel.locator(".prediction-additive");
  assert.equal(await field("live-peak").textContent(),"23.9 °C");
  assert.equal(await panel.locator('[data-prediction-label="live-runtime"]').textContent(),"직전 난방 가동시간");
  assert.equal(await field("live-runtime").textContent(),"기록 없음");
  assert.equal(await field("planned-end").isVisible(),false);
  await page.evaluate(()=>{
    window.previousRuns=[
      {id:"incomplete",curve_type:"WARM_HEATING",off_at:null,heating_duration_minutes:null},
      {id:"older",curve_type:"WARM_HEATING",off_at:"2026-10-02T10:00:00+00:00",heating_duration_minutes:18},
      {id:"previous",curve_type:"WARM_HEATING",off_at:"2026-10-03T10:00:00+00:00",heating_duration_minutes:31.7},
    ];
  });
  await panel.locator(".prediction-history-refresh").click();
  await page.waitForFunction(()=>window.panel.predictionHistoryStatus==="ready");
  assert.equal(await field("live-runtime").textContent(),"31.7분");
  assert.equal(await panel.locator(".runtime-details").isVisible(),false);
  assert.match(await sum.textContent(),/가동시간별 잔열/);
  assert.equal(await panel.locator("#prediction > article").first().getAttribute("class"),"box prediction-summary");
  assert.match(await sum.textContent(),/외기 보정/);
  assert.doesNotMatch(await sum.textContent(),/최근 오차 보정/);
  assert.match(await sum.textContent(),/최종 예상 Peak23\.9 °C/);
  assert.match(await sum.textContent(),/해당 기온의 정확도는 미검증/);
  // Preserve legacy records and convert signed common curve deltas. Related: panel.js.
  assert.doesNotMatch(await sum.textContent(),/공통 곡선 보정/);
  await page.evaluate(()=>{
    const forecast=window.hass.states["climate.room"].attributes.off_prediction.peak_forecast;
    Object.assign(forecast,{base_residual:1.205,common_curve_minutes:45,common_curve_correction:-.205,
      common_curve_samples:21,common_curve_actual_rise:0,common_curve_expected_rise:.205});
    window.panel.hass={...window.hass};
  });
  assert.match(await sum.textContent(),/공통 곡선 보정 \(45분\)-0\.205 °C/);
  await page.evaluate(()=>{window.hass.config.unit_system.temperature="°F";window.panel.hass={...window.hass};});
  assert.match(await sum.textContent(),/-0\.369 °F/);
  assert.match(await sum.textContent(),/75\.0 °F/);
  assert.match(await sum.textContent(),/-0\.4 °F/);
  await page.evaluate(()=>{window.hass.config.unit_system.temperature="°C";window.panel.hass={...window.hass};});
  assert.match(await sum.textContent(),/최종 예상 Peak23\.9 °C/);
  for(const width of [320,1280]){
    await page.setViewportSize({width,height:1100});
    assert.equal(await sum.evaluate(element=>element.scrollWidth<=element.clientWidth+1),true);
  }
  // Preserve actual OFF evidence and distinguish a missing runtime from a pending forecast; related: runtime.py.
  await page.evaluate(()=>{
    const attrs=window.hass.states["climate.room"].attributes;
    window.hass.states["sensor.prediction"].attributes.prediction_status="minimum_on";
    window.panel.hass={...window.hass};
  });
  assert.equal(await field("live-runtime").textContent(),"31.7분");
  assert.match(await panel.locator('.prediction-explanation').textContent(),/최소 가동시간/);
  await page.evaluate(()=>{
    const attrs=window.hass.states["climate.room"].attributes;
    attrs.last_off_prediction={off_at:Date.parse("2026-10-03T10:00:00Z")/1000,off_model:"hybrid",decision_target:23.5,advance_minutes:-1.5,predictions:{curve:23.9},peak_forecast:attrs.off_prediction.peak_forecast,confidences:{curve:.8},comparison_counts:{curve:4}};
    attrs.off_model="additive";
    attrs.active_off_model="additive";
    attrs.heater_confirmed_on=false;
    attrs.runtime_off_plan=null;
    attrs.hybrid_control_support=null;
    attrs.off_prediction=null;
    attrs.heating_prediction_info={model:"hybrid"};
    window.hass.states["sensor.prediction"].attributes.prediction_status="waiting_peak";
    window.panel.hass={...window.hass};
  });
  assert.match(await panel.locator('[data-prediction="live-peak"]').textContent(),/23.9 °C · 마지막 정지 예측/);
  assert.match(await sum.textContent(),/최종 예상 Peak23\.9 °C/);
  // A confirmed stop retains its saved model despite stale active attributes; related: panel.js.
  assert.equal(await field("active-off-model").textContent(),"가동합산 모델");
  assert.equal(await panel.locator('[data-prediction-label="off-model"]').textContent(),"직전 난방 OFF 모델");
  assert.equal(await field("last-off-model").textContent(),"가동합산 모델");
  assert.equal(await field("last-off-decision").textContent(),"초기 예약 대비1.5분 늦게 정지 요청");
  assert.equal(await field("comparison-count").textContent(),"4회");
  // Verify initial and final deadlines independently; related: panel.js, runtime.py.
  await page.evaluate(()=>{
    const last=window.hass.states["climate.room"].attributes.last_off_prediction;
    last.advance_minutes=1;
    last.off_control={action:"early_off",forecast_available:true,comparable_cycles:4,original_planned_minutes:42,
      planned_minutes:47,extension_minutes:5,extension_limit:8.4,extension_remaining:3.4};
    window.panel.hass={...window.hass};
  });
  assert.match(await field("last-off-decision").textContent(),/남은 연장3\.40분.*초기 예약 대비4\.0분 늦게.*최종 예약 대비1\.0분 일찍/);
  await page.evaluate(()=>{
    const attrs=window.hass.states["climate.room"].attributes;
    delete attrs.last_off_prediction.off_control;
    attrs.last_off_prediction.off_learning_source="long_term";
    attrs.start_prediction={status:"waiting",predicted_minimum:22.6,threshold:22.5,response_delay_minutes:15,
      cooling_delta:-.25,cooling_source:"outdoor",outdoor_group:"COLD",cooling_layers:["blended"]};
    window.panel.hass={...window.hass};
  });
  assert.match(await field("comparison-count").textContent(),/장기 학습 적용 · 최근 보정 미사용/);
  const start = field("start-evidence");
  assert.match(await start.textContent(),/예상 최저 22\.60 °C · 시작 기준 22\.50 °C · 반응 지연 15분 · 외기별 냉각 \(추움\) · 장기\+최근 학습/);
  assert.equal(await panel.locator("#dashboard .start-prediction-info").textContent(),await start.textContent());
  // Check that the panel distinguishes the ON basis from the peak graph. Related: panel.js.
  await page.evaluate(()=>{
    const attrs=window.hass.states["climate.room"].attributes;
    Object.assign(attrs.start_prediction,{cooling_basis:"below_target",delay_source:"minimum",outdoor_radius:1.5,minimum_samples:5,cooling_layers:["below_target"]});
    attrs.start_learning={comparisons:2,mae:.15,last:{actual_minimum:22.5,request:{predicted_minimum:22.4}}};
    window.panel.hass={...window.hass};
  });
  assert.match(await start.textContent(),/최저점 도달 기준.*목표 이하 냉각.*±1.5 °C.*최소 5회.*22.40 °C → 22.50 °C.*0.15 °C/);
  await page.evaluate(()=>{
    const attrs=window.hass.states["climate.room"].attributes;
    delete attrs.start_learning;
    delete attrs.start_prediction.cooling_basis;
    delete attrs.start_prediction.delay_source;
    Object.assign(attrs.start_prediction,{status:"no_cooling",cooling_delta:.1,cooling_source:"global",cooling_layers:["current","long_term"]});
    window.hass.config.unit_system.temperature="°F";
    window.panel.hass={...window.hass};
  });
  assert.match(await start.textContent(),/추가 하락 예측 없음.*시작 기준 72\.50 °F.*공통 냉각 \(외기 추움 구간 근거 부족\).*최근 학습 \/ 장기 학습 \(5분 구간별\)/);
  assert.doesNotMatch(await start.textContent(),/예상 하락/);
  await page.evaluate(()=>{
    window.hass.states["climate.room"].attributes.start_prediction={status:"insufficient_data",reason:"peak_unconfirmed",threshold:22.5};
    window.hass.config.unit_system.temperature="°C";
    window.panel.hass={...window.hass};
  });
  assert.equal(await start.textContent(),"이번 정지 구간의 최고점 확인 대기 · 기본 시작 기준 사용 · 시작 기준 22.50 °C");
  await page.evaluate(()=>{
    const attrs=window.hass.states["climate.room"].attributes;
    attrs.heater_confirmed_on=true;
    attrs.curve_fallback_reason="INSUFFICIENT_OFF_MODEL_DATA";
    window.hass.states["sensor.prediction"].attributes.prediction_status="insufficient_evidence";
    window.panel.hass={...window.hass};
  });
  assert.equal(await field("active-off-model").textContent(),"합산 잔열 모델");
  assert.equal(await field("last-off-model").textContent(),"가동합산 모델 · 장기 학습");
  assert.equal(await field("comparison-count").textContent(),"기록 없음");
  assert.equal(await field("live-peak").textContent(),"예측 대기");
  assert.match(await panel.locator(".prediction-explanation").textContent(),/기본 온도 제어/);
  const compact=await page.evaluate(()=>{
    // Preserve per-cycle saving evidence through compact export. Related: frontend/panel.js.
    const attrs=structuredClone(window.hass.states["climate.room"].attributes);
    attrs.last_off_prediction.off_control={automatic_saving:{applied:true,reason:"deferred_start"}};
    return window.panel.compactPredictionHistory({"climate.room":[{s:"auto",lu:1,a:attrs}]},"climate.room")["climate.room"][0].a;
  });
  assert.equal(compact.active_off_model,"additive");
  assert.equal(compact.last_off_prediction.off_model,"hybrid");
  assert.equal(compact.last_off_prediction.off_control.automatic_saving.reason,"deferred_start");
  await page.evaluate(()=>{
    const attrs=window.hass.states["climate.room"].attributes;
    attrs.curve_fallback_reason=null;
    attrs.off_prediction={model:"curve",off_model:"additive",predicted_peak:23.9,
      peak_forecast:{...attrs.last_off_prediction.peak_forecast,kind:"additive_v1"}};
    window.hass.states["sensor.prediction"].attributes.prediction_status="ready";
    window.panel.hass={...window.hass};
  });
  assert.match(await sum.textContent(),/기본 잔열/);
  assert.doesNotMatch(await sum.textContent(),/가동시간별 잔열/);
  assert.equal(await field("planned-end").textContent(),"해당 없음");
  assert.match(await panel.locator(".prediction-explanation").textContent(),/가중평균/);
  // Cover a new installation, inactive predictions and interrupted learning. Related: curve_api.py, panel.js.
  const prediction=panel.locator("#prediction");
  const on=prediction.locator('[data-direction="on"]'),off=prediction.locator('[data-direction="off"]');
  await page.evaluate(()=>{
    const attrs=window.hass.states["climate.room"].attributes;
    Object.assign(attrs,{heater_confirmed_on:false,heater_command_pending:null,prediction_on:true,off_prediction:null,last_off_prediction:null,
      runtime_off_plan:null,heating_prediction_info:null,hybrid_control_support:null,learning_summary:{normal_heating_cycles:0},
      start_prediction:{status:"insufficient_data",reason:"insufficient_regular_samples",sample_count:0,required_runtime_samples:3,threshold:22.5}});
    const call=window.hass.callWS;
    window.snapshot={status:"ready",common_on:[],curves:{}};
    window.hass.callWS=async request=>{
      if(request.type==="adaptive_floor_heating/curve_memory"){
        if(window.failLearning)throw Error("read failure");
        return window.snapshot;
      }
      if(request.type==="adaptive_floor_heating/curve_cycles")return {status:"ready",cycles:[],accuracy:{count:0,mean_absolute_error:0}};
      return call(request);
    };
    window.panel.hass={...window.hass};
  });
  await page.waitForFunction(()=>window.panel.learningStatus==="ready" && window.panel.predictionHistoryStatus==="ready");
  assert.match(await on.innerText(),/학습 부족/);
  assert.match(await on.innerText(),/0 \/ 3회/);
  assert.doesNotMatch(await on.innerText(),/예상 최저 온도/);
  assert.match(await off.innerText(),/난방 시작 후 판단/);
  assert.match(await prediction.locator(".common-notice").innerText(),/아직 공통/);
  assert.equal(await prediction.locator(".common-on svg").count(),0);
  assert.equal(await prediction.locator("[data-accuracy=mae]").innerText(),"비교 기록 없음");
  assert.doesNotMatch(await prediction.innerText(),/NaN|undefined|23\.9 °C/);
  await page.evaluate(async()=>{window.failLearning=true;await window.panel.loadLearning();});
  assert.match(await prediction.locator(".common-notice").innerText(),/조회 실패/);
  await page.evaluate(async()=>{
    window.failLearning=false;
    window.snapshot={status:"unavailable"};
    await window.panel.loadLearning();
    window.hass.states["climate.room"].attributes.prediction_on=false;
    window.panel.hass={...window.hass};
  });
  assert.match(await prediction.locator(".common-notice").innerText(),/저장소/);
  assert.match(await on.innerText(),/꺼짐/);
  await page.evaluate(()=>{
    const attrs=window.hass.states["climate.room"].attributes;
    attrs.current_temperature=null;
    window.panel.hass={...window.hass};
  });
  assert.match(await on.innerText(),/온도 확인 불가/);
  await page.evaluate(()=>{
    const attrs=window.hass.states["climate.room"].attributes;
    Object.assign(attrs,{current_temperature:22.7,prediction_on:true,control_state:"WAIT_MIN_OFF",
      start_prediction:{status:"start",command:"buffered",predicted_minimum:22.4,threshold:22.5,cooling_delta:-.3,response_delay_minutes:15}});
    window.panel.hass={...window.hass};
  });
  assert.match(await on.innerText(),/시작 조건 충족/);
  assert.match(await on.innerText(),/22.70 °C − 0.30 °C ≈ 22.40 °C/);
  assert.match(await on.innerText(),/시작 명령 보류/);
  await page.evaluate(()=>{
    const attrs=window.hass.states["climate.room"].attributes;
    Object.assign(attrs,{heater_confirmed_on:true,control_state:"HEATING",prediction_on:true,current_temperature:22.7,
      start_prediction:{status:"heating"},active_off_model:"hybrid",
      start_learning:{comparisons:6,mae:.12,last:{actual_minimum:22.35,request:{predicted_minimum:22.4}}},
      off_prediction:{model:"curve",off_model:"hybrid",predicted_peak:23.2,elapsed_heating_minutes:30,
        outdoor_temperature:0,outdoor_conditioned:true,outdoor_radius:1.5,outdoor_selected_samples:7,
        peak_forecast:{kind:"weighted_residual_v1",temperature:22.7,base_residual:.5,predicted_peak:23.2,nearby_samples:6}},
      runtime_off_plan:{planned_off_at:1791002700,planned_minutes:45,original_planned_minutes:40,extension_minutes:5,common_extension:5,common_gap:.22},
      hybrid_control_support:{action:"extend_plan",comparable_cycles:6,forecast_available:true}});
    window.snapshot={status:"ready",curves:{},active_heating:{baseline:22.4,rises:[0,0,.1,.2,.3,.3]},
      common_on:[.02,.05,.16,.28,.42,.52,.69,.77,.88].map((rise,index)=>({index,rise:rise+.02,observed_mean:rise,samples:6}))};
    window.panel.hass={...window.hass};
  });
  await page.waitForFunction(()=>window.panel.learningStatus==="ready");
  assert.match(await off.innerText(),/예약 연장/);
  // Keep zero Celsius distinct from missing weather. Related: predictive_off_control.py, panel.js.
  assert.match(await prediction.textContent(),/0\.0°C · ±1\.5°C · 7회/);
  assert.match(await off.innerText(),/수정 종료 예약/);
  assert.match(await prediction.locator(".common-result").textContent(),/− 평균-0.22 °C/);
  assert.equal(await prediction.locator(".common-on svg path").count(),3);
  for(const width of [360,1280]){
    await page.setViewportSize({width,height:1200});
    assert.ok(await prediction.evaluate(el=>el.scrollWidth<=el.clientWidth+1));
    if(process.argv[3])await prediction.screenshot({path:process.argv[3]+".prediction-"+width+".png",style:"header{position:static!important}"});
  }
  await panel.getByRole("tab",{name:"대시보드",exact:true}).click();
  for(const width of [320,1280]){await page.setViewportSize({width,height:1100});assert.equal(await panel.locator("#dashboard").evaluate(el=>el.scrollWidth<=el.clientWidth+1),true);}
  if(process.argv[3]){
    await page.screenshot({path:process.argv[3],fullPage:true});
    await page.evaluate(()=>{window.panel.style.setProperty("--card-background-color","#202020");window.panel.style.setProperty("--secondary-background-color","#292929");window.panel.style.setProperty("--primary-text-color","#eee");window.panel.style.setProperty("--secondary-text-color","#bbb");});
    // Render a settled HA dark theme for dashboard review. Related: frontend/panel.js.
    await page.evaluate(()=>{
      window.panel.style.setProperty("--primary-background-color","#10151e");
      window.panel.style.setProperty("--divider-color","#384252");
      window.panel.hass={...window.hass,themes:{darkMode:true}};
      window.scrollTo(0,0);
    });
    await page.screenshot({path:process.argv[3].replace(/\.png$/,"-dark.png"),fullPage:true,animations:"disabled"});
    // Review the same analysis cards under both themes. Related: frontend/panel.js.
    await panel.locator("#tab-prediction").click();
    await prediction.screenshot({path:process.argv[3]+".prediction-dark.png",animations:"disabled",style:"header{position:static!important}"});
  }
  assert.deepEqual(errors,[]);
  console.log("PASS dashboard columns, mobile order, shared forecast states, accepted counts and sensor history removal.");
}finally{await browser.close();}})().catch(e=>{console.error(e);process.exitCode=1;});
