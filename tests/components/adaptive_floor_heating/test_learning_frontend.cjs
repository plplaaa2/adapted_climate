// Verify actual five-minute learned deltas and separate layers; related: curve_api.py, frontend/panel.js.
// Usage: node test_learning_frontend.cjs <path-to-playwright-module> [screenshot-path]
const {chromium}=require(process.argv[2]||"playwright");
const assert=require("node:assert/strict");const path=require("node:path");
(async()=>{
  const browser=await chromium.launch({channel:"msedge",headless:true});
  try{
    const page=await browser.newPage(),errors=[];
    page.on("pageerror",error=>errors.push(error.message));
    await page.setViewportSize({width:1024,height:1400});
    await page.setContent("<adaptive-floor-heating-panel></adaptive-floor-heating-panel>");
    await page.addScriptTag({path:path.resolve(__dirname,"../../../custom_components/adaptive_floor_heating/frontend/panel.js")});
    await page.evaluate(()=>{
      window.panel=document.querySelector("adaptive-floor-heating-panel");window.requests=[];window.pending=[];
      const point=(index,delta,samples=8,promotions=0)=>({index,minutes:(index+1)*5,delta,samples,promotions,confidence:.8,updated_at:1791000000});
      window.data={status:"ready",unit:"°C",bucket_minutes:5,common_on:[{index:0,minutes:5,rise:.3,seed_rise:.4,samples:1,observed_mean:.2,minimum:.2,maximum:.2}],curves:{
        WARM_HEATING:{current:[point(0,0),point(1,.1),{...point(2,.16,2),confidence:0},point(3,.13)],long_term:[point(0,.02,8,4),point(1,.08,8,4),{...point(2,.12,8,4),confidence:.95}],current_confidence:0,long_term_confidence:.8,accepted:18,rejected:2,promotion:{threshold:.7,aggregate:{covered_buckets:4,weakest_index:2,reasons:["INSUFFICIENT_SAMPLES"]}}},
        PREDICTIVE_WARM_HEATING:{current:[],long_term:[],current_confidence:0,long_term_confidence:0,accepted:0,rejected:0},
        COOLING:{selection:{outdoor_temperature:0,outdoor_radius:1.5,minimum_samples:5},current:[],long_term:[point(0,-.05,8,3),point(1,-.1,8,3)],outdoor:[{group:"COLD",index:1,delta:-.2,samples:3,layer:"blended",current_samples:3,long_term_samples:8}],current_confidence:0,long_term_confidence:.9,accepted:8,rejected:0},
      }};
      window.serviceCalls=[];
      window.hass={config:{unit_system:{temperature:"°C"},time_zone:"Asia/Seoul"},connection:{connected:true,subscribeEvents:async()=>()=>{}},states:{
        "climate.living":{state:"auto",attributes:{friendly_name:"거실",current_temperature:22.6,temperature:23,heater_confirmed_on:false,heater_command_pending:null,
          heating_curve_preview:{curve_type:"WARM_HEATING",curve_weights:[
            {index:0,curve_type:"WARM_HEATING",current_weight:.35},
            {index:1,curve_type:"WARM_HEATING",current_weight:1},
            {index:2,curve_type:"WARM_HEATING",current_weight:0},
          ]}}},
        "climate.bedroom":{state:"off",attributes:{friendly_name:"침실",heater_confirmed_on:false,heater_command_pending:null}},
        "button.living_reset":{state:"unknown"},"button.renamed_bedroom_reset":{state:"unknown"},
      },callService:async (...args)=>{
        window.serviceCalls.push(args);
        if(window.rejectReset)throw Error("unauthorized");
        await new Promise(resolve=>window.completeReset=resolve);
      },callWS:async request=>{
        if(request.type==="config/entity_registry/list")return [
          {platform:"adaptive_floor_heating",entity_id:"climate.living",unique_id:"living",config_entry_id:"living-entry"},
          {platform:"adaptive_floor_heating",entity_id:"climate.bedroom",unique_id:"bedroom",config_entry_id:"bedroom-entry"},
          {platform:"adaptive_floor_heating",entity_id:"button.living_reset",unique_id:"living-entry_learning_reset",config_entry_id:"living-entry"},
          {platform:"adaptive_floor_heating",entity_id:"button.renamed_bedroom_reset",unique_id:"bedroom-entry_learning_reset",config_entry_id:"bedroom-entry"},
        ];
        if(request.type==="history/history_during_period")return {};
        if(request.type==="adaptive_floor_heating/curve_cycles")return {status:"ready",cycles:[],total:0};
        // Isolate curve-memory refresh promises from the independent cooling read. Related: panel.js.
        if(request.type==="adaptive_floor_heating/cooling_chart")return {status:"unavailable"};
        window.requests.push(request);
        if(window.failApi)throw Error("unauthorized");
        if(window.holdApi)return await new Promise(resolve=>window.pending.push(resolve));
        return structuredClone(window.data);
      }};window.panel.hass=window.hass;
    });
    const panel=page.locator("adaptive-floor-heating-panel");
    await page.waitForFunction(()=>window.panel.learningStatus==="ready");
    await panel.getByRole("tab",{name:"학습 분석",exact:true}).click();
    const card=panel.locator("#learning .analysis-curves");
    assert.equal(await panel.locator("#learning .common-on").count(),0);
    for(const width of [1024,390]){
      await page.setViewportSize({width,height:1400});
      const gaps=await panel.locator("#learning").evaluate(root=>{
        const cards=[root.querySelector(".analysis-summary"),root.querySelector(".analysis-curves"),root.querySelector(".analysis-workspace")];
        return cards.slice(1).map((card,index)=>card.getBoundingClientRect().top-cards[index].getBoundingClientRect().bottom);
      });
      assert.ok(gaps.every(gap=>Math.abs(gap-gaps[0])<1),`inconsistent learning card gaps at ${width}px: ${gaps}`);
    }
    await page.setViewportSize({width:1024,height:1400});
    await panel.locator("#tab-prediction").click();
    const common=panel.locator("#prediction .common-on details");
    assert.equal(await common.evaluate(element=>element.open),false);
    await common.locator("summary").click();
    assert.equal(await common.evaluate(element=>element.open),true);
    assert.match(await panel.locator(".common-on-content").textContent(),/5분.*0\.30 °C.*1.*0\.20 °C.*0\.40 °C/);
    assert.equal(await panel.locator(".common-on-content svg").count(),1);
    // Keep original elapsed positions and separate measured segments after a restart.
    // Related: curve_api.py _heating_rises and panel.js drawCommonHeating.
    const segments=await page.evaluate(()=>{
      const p=window.panel,original=p.learningData;
      p.learningData={...original,last_heating:{baseline:22.9,rises:[-.1,-.2,null,-.5,-.6]}};
      p.drawCommonHeating();
      const root=p.shadowRoot.querySelector(".common-on-content");
      const path=root.querySelector('path[stroke="var(--warning-color,#e78227)"]');
      const result={moves:(path.getAttribute("d").match(/M/g)||[]).length,
        titles:[...root.querySelectorAll("circle title")].map(n=>n.textContent),
        notice:p.shadowRoot.querySelector(".common-notice").textContent};
      p.learningData=original;p.drawCommonHeating();return result;
    });
    assert.equal(segments.moves,2);
    assert.ok(segments.titles.some(text=>/직전 난방.*25분.*−?\-0\.60/.test(text)));
    assert.ok(!segments.titles.some(text=>/직전 난방.*15분/.test(text)));
    assert.match(segments.notice,/누락된 관측/);
    await common.locator("summary").click();
    assert.equal(await common.evaluate(element=>element.open),false);
    await panel.locator("#tab-learning").click();
    assert.deepEqual(await page.evaluate(()=>window.requests[0]),{type:"adaptive_floor_heating/curve_memory",entity_id:"climate.living"});
    assert.equal(await card.locator("[data-learning=counts]").count(),0);
    assert.match(await panel.locator(".analysis-summary").textContent(),/학습 반영 18회제외 2회/);
    // Verify both means and keep weakest-bin evidence separate. Related: frontend/panel.js.
    const recentScore=card.locator("[data-learning=current-confidence]");
    assert.equal(await recentScore.textContent(),"60%");
    assert.equal(await recentScore.getAttribute("title"),"최저 0% · 10–15분 · 표본 2개 · 표본 부족");
    assert.ok(Math.abs(await recentScore.locator("progress").evaluate(el=>el.value)-.6)<1e-9);
    assert.equal(await card.locator("[data-learning=current-coverage]").textContent(),"3 / 4");
    assert.equal(await card.locator("[data-learning=long-confidence]").textContent(),"85%");
    assert.ok(Math.abs(await card.locator("[data-learning=long-confidence] progress").evaluate(el=>el.value)-.85)<1e-9);
    assert.match(await card.locator(".learning-weighting").textContent(), /최근 반영률 35% \/ 장기 반영률 65%/);
    await card.locator("[data-learning-point='current:1']").hover();
    assert.match(await card.locator(".learning-weighting").textContent(), /최근 반영률 100% \/ 장기 반영률 0%/);
    await card.locator("[data-learning-point='current:2']").hover();
    assert.match(await card.locator(".learning-weighting").textContent(), /최근 반영률 0% \/ 장기 반영률 100%/);
    assert.equal(await card.locator("[data-learning-series=current]").count(),1);
    assert.equal(await card.locator("[data-learning-point='current:0']").count(),1);
    await page.evaluate(() => {
      const preview = window.hass.states["climate.living"].attributes.heating_curve_preview;
      preview.curve_type = "PREDICTIVE_WARM_HEATING";
      window.panel.hass = {...window.hass};
    });
    await panel.locator('.analysis-stat[data-kind="PREDICTIVE_WARM_HEATING"]').click();
    await card.getByRole("combobox", {name:"예측 반영률 구간"}).selectOption("1");
    assert.match(await card.locator(".learning-weighting").textContent(), /5–10분.*100%.*Warm 사용/);
    await panel.locator('.analysis-stat[data-kind="WARM_HEATING"]').click();
    // Capture both themes, restoring the fixture before interaction checks. Related: frontend/panel.js.
    if(process.argv[3]){
      await page.screenshot({path:process.argv[3],fullPage:true});
      const original=await panel.evaluate(el=>{
        const style=el.style.cssText;
        el.style.cssText+=";--primary-background-color:#10151e;--card-background-color:#202020;--primary-text-color:#eee;--secondary-text-color:#bbb;--divider-color:#384252;--secondary-background-color:#292929";
        el.hass={...window.hass,themes:{darkMode:true}};
        return style;
      });
      await page.screenshot({path:process.argv[3]+".dark.png",fullPage:true,animations:"disabled"});
      await panel.evaluate((el,style)=>{el.style.cssText=style;el.hass=window.hass;},original);
    }
    // Keep post-heat and natural cooling adjacent. Related: panel.js cycleKind.
    assert.deepEqual(await panel.locator(".analysis-stat").evaluateAll(options=>options.map(option=>option.dataset.kind)),["WARM_HEATING","PREDICTIVE_WARM_HEATING","COOLING","NATURAL_COOLING","SOLAR_GAIN","SUNRISE_HEATING"]);
    assert.deepEqual((await panel.locator(".analysis-stat b").allTextContents()).slice(2,4),["난방 냉각","자연냉각"]);
    await page.evaluate(() => {
      const current = window.data.curves.WARM_HEATING.current;
      window.panel.learningData.curves.SOLAR_GAIN = {current, long_term:[], accepted:3};
      window.panel.learningData.curves.SUNRISE_HEATING = {current, long_term:[], accepted:4, residual_samples:2};
    });
    await panel.locator('.analysis-stat[data-kind="SOLAR_GAIN"]').click();
    assert.match(await card.locator("svg").textContent(), /상승 시작부터 경과시간/);
    assert.match(await card.locator(".sunrise-learning-samples").textContent(), /유효 일출 표본 3/);
    await panel.locator('.analysis-stat[data-kind="SUNRISE_HEATING"]').click();
    assert.match(await card.locator(".sunrise-learning-samples").textContent(), /유효 가동 표본 4.*유효 잔열 표본 2 \/ 10/);
    await panel.locator('.analysis-stat[data-kind="COOLING"]').click();
    assert.match(await card.locator("h2").textContent(),/난방 냉각/);
    assert.equal(await card.locator("[data-learning-point^='current:']").count(),0);
    assert.equal(await card.locator("[data-learning-point^='long_term:']").count(),2);
    assert.match(await card.locator("svg").textContent(),/최고점부터/);
    // Verify measured selection alongside legacy columns. Related: curve_api.py, panel.js.
    assert.match(await card.locator(".outdoor-cooling summary").textContent(),/0°C ±1\.5°C · n≥5/);
    await card.locator(".outdoor-cooling summary").click();
    assert.match(await card.locator(".outdoor-cooling tbody").textContent(),/5–10분.*-0\.20 °C \(최근 3회 · 장기 8회\) · 장기\+최근/);
    await panel.getByRole("tab",{name:"학습 분석",exact:true}).click();
    const full=panel.locator("#learning .analysis-curves");
    assert.equal(await panel.locator('.analysis-stat[aria-pressed=true]').getAttribute("data-kind"),"COOLING");
    await page.evaluate(()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve))));
    const rect=await full.locator("svg").boundingBox();
    await page.mouse.move(rect.x+rect.width*.8,rect.y+100);
    assert.match(await full.locator(".learning-detail").textContent(),/장기 학습 -0.100 °C/);
    assert.match(await full.locator(".learning-detail").textContent(),/장기 반영 3/);
    await page.evaluate(()=>{window.hass.config.unit_system.temperature="°F";window.panel.hass={...window.hass};});
    await page.waitForFunction(()=>window.panel.learningStatus==="ready");
    await page.evaluate(()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve))));
    const fahrenheit=await full.locator("svg").boundingBox();
    await page.mouse.move(fahrenheit.x+fahrenheit.width*.9,fahrenheit.y+110);
    assert.match(await full.locator(".learning-detail").textContent(),/-0.180 °F/);
    assert.match(await full.locator(".outdoor-cooling tbody").textContent(),/-0\.36 °F \(최근 3회 · 장기 8회\)/);
    await panel.locator('.analysis-stat[data-kind="PREDICTIVE_WARM_HEATING"]').click();
    assert.equal(await full.locator("[data-learning=current-confidence]").textContent(),"학습 데이터 없음");
    assert.equal(await full.locator("[data-learning=long-confidence]").textContent(),"학습 데이터 없음");
    assert.match(await full.locator(".learning-notice").textContent(),/5분 구간이 없습니다/);
    assert.equal(await full.locator("svg").count(),0);
    assert.equal(await full.locator(".learning-metrics").isVisible(),false);
    assert.equal(await full.locator("progress").count(),0);
    await panel.locator('.analysis-stat[data-kind="WARM_HEATING"]').click();
    for(const width of [1024,700,360,320]){
      await page.setViewportSize({width,height:1400});
      await page.waitForFunction(()=>{const chart=window.panel.shadowRoot.querySelector("#learning .learning-chart");return chart.querySelector("svg")?.viewBox.baseVal.width===chart.clientWidth;});
      assert.equal(await full.evaluate(element=>element.getBoundingClientRect().right<=innerWidth+1),true);
      const actions=panel.locator(".room-actions");
      const [downloadBox,resetBox]=await Promise.all([actions.locator(".learning-download").boundingBox(),actions.locator(".room-more").boundingBox()]);
      assert.ok(await panel.locator(".room-row").evaluate(el=>el.scrollWidth<=el.clientWidth+1));
      assert.ok(await panel.locator("nav").evaluate(el=>el.scrollWidth<=el.clientWidth+1));
      if(process.argv[3] && width===360)await page.screenshot({path:process.argv[3]+".mobile.png"});
      assert.equal(downloadBox.y,resetBox.y);
      assert.ok(resetBox.x>downloadBox.x);
    }
    assert.equal(await panel.locator(".analysis-refresh").isVisible(),false);
    // Verify the shared toolbar and five-minute timer; related: panel.js graph lifecycle.
    assert.equal(await page.evaluate(() => {
      const original = window.setInterval;
      let interval;
      window.setInterval = (callback, delay) => { interval = delay; return original(callback, delay); };
      try { window.panel.startGraphLifecycle(); } finally { window.setInterval = original; }
      return interval;
    }), 300000);
    assert.equal(await panel.locator(".room-actions .panel-refresh svg").count(),1);
    assert.equal(await panel.locator(".room-actions .learning-download svg").count(),1);
    assert.equal(await panel.locator(".room-actions .prediction-download").isVisible(),false);
    // Preserve learned SVG nodes during the automatic refresh; related: panel.js drawLearning.
    await page.evaluate(()=>{window.savedLearningPlot=window.panel.shadowRoot.querySelector("#learning .learning-chart svg");window.holdApi=true;});
    await page.evaluate(()=>{window.panel.refreshVisibleLearning();window.panel.refreshVisibleLearning();});
    assert.equal(await page.evaluate(()=>window.pending.length),1);
    assert.equal(await page.evaluate(()=>window.savedLearningPlot!==null && window.savedLearningPlot===window.panel.shadowRoot.querySelector("#learning .learning-chart svg")),true);
    await panel.locator("#room").selectOption("bedroom");
    assert.match(await full.locator(".learning-weighting").textContent(), /최근 반영률 — \/ 장기 반영률 —/);
    await page.waitForFunction(()=>window.pending.length===2);
    await page.evaluate(()=>{window.pending[1]({status:"unavailable",curves:{}});});
    await page.waitForFunction(()=>window.panel.learningStatus==="unavailable");
    await page.evaluate(()=>{window.pending[0](window.data);window.holdApi=false;});
    assert.equal(await full.locator("svg").count(),0);
    assert.match(await full.locator(".learning-notice").textContent(),/저장소를 사용할 수 없습니다/);
    assert.equal(await panel.getByRole("button",{name:"다시 시도",exact:true}).isVisible(),true);
    await page.evaluate(()=>{window.failApi=true;});
    await panel.locator(".analysis-refresh").click();
    await page.waitForFunction(()=>window.panel.learningStatus==="error");
    assert.match(await full.locator(".learning-notice").textContent(),/조회할 수 없습니다/);
    await page.evaluate(()=>{window.failApi=false;});
    await panel.locator(".analysis-refresh").click();
    await page.waitForFunction(()=>window.panel.learningStatus==="ready");
    assert.equal(await panel.locator(".analysis-refresh").isVisible(),false);
    // The reset must target the selected entry and require an explicit confirmation.
    // Confirm the disclosure closes on Escape and reset stays guarded. Related: panel.js.
    const more=panel.getByRole("button",{name:"학습 더보기",exact:true});
    const reset=panel.locator(".room-actions .learning-reset");
    assert.equal(await reset.isVisible(),false);
    await more.click();
    await page.keyboard.press("Tab");
    assert.ok(await reset.evaluate(el=>el.matches(":focus")));
    await page.keyboard.press("Escape");
    assert.equal(await reset.isVisible(),false);
    await more.click();
    const dialog=panel.getByRole("dialog",{name:"학습을 리셋할까요?"});
    await reset.click();
    assert.match(await dialog.textContent(),/침실의 학습 모델/);
    assert.equal(await dialog.evaluate(element=>element.getBoundingClientRect().width<=innerWidth-16),true);
    await dialog.getByRole("button",{name:"취소",exact:true}).click();
    assert.deepEqual(await page.evaluate(()=>window.serviceCalls),[]);
    await more.click();
    await reset.click();
    await page.evaluate(()=>{window.hass.states["climate.bedroom"].attributes.heater_confirmed_on=true;window.panel.hass={...window.hass};});
    await dialog.waitFor({state:"hidden"});
    assert.equal(await reset.isDisabled(),true);
    assert.deepEqual(await page.evaluate(()=>window.serviceCalls),[]);
    await page.evaluate(()=>{window.hass.states["climate.bedroom"].attributes.heater_confirmed_on=false;window.rejectReset=true;window.panel.hass={...window.hass};});
    await more.click();
    await reset.click();
    await dialog.getByRole("button",{name:"학습 리셋 실행"}).click();
    await page.waitForFunction(()=>window.panel.shadowRoot.querySelector(".learning-reset-status").textContent.includes("못했습니다"));
    await page.evaluate(()=>{window.rejectReset=false;});
    await more.click();
    await reset.click();
    await dialog.getByRole("button",{name:"학습 리셋 실행"}).click();
    await page.waitForFunction(()=>typeof window.completeReset==="function");
    assert.equal(await reset.isDisabled(),true);
    assert.deepEqual(await page.evaluate(()=>window.serviceCalls),[
      ["button","press",{entity_id:"button.renamed_bedroom_reset"}],
      ["button","press",{entity_id:"button.renamed_bedroom_reset"}],
    ]);
    await page.evaluate(()=>{window.data={status:"ready",curves:{}};window.completeReset();});
    await page.waitForFunction(()=>window.panel.learningStatus==="ready" && window.panel.shadowRoot.querySelector(".learning-reset-status").textContent.includes("초기화했습니다"));
    assert.equal(await full.locator("svg").count(),0);
    await page.evaluate(()=>{window.hass.connection.connected=false;window.panel.hass={...window.hass};});
    assert.equal(await full.locator("svg").count(),0);
    await page.evaluate(()=>window.panel.remove());
    assert.deepEqual(errors,[]);
    console.log("PASS: learning charts, responsive layout, stale-room isolation, and confirmed per-entry reset with retry and refreshed data.");
  }finally{await browser.close();}
})().catch(error=>{console.error(error);process.exitCode=1;});
