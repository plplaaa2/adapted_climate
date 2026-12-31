// Verify pushed states, registry identity and Climate service dispatch; related: frontend/panel.js.
// Usage: node test_panel_frontend.cjs <path-to-playwright-module>
const { chromium } = require(process.argv[2] || "playwright");
const assert = require("node:assert/strict");
const path = require("node:path");
const fs = require("node:fs");

(async () => {
  const browser = await chromium.launch({ channel: "msedge", headless: true });
  try {
    const page = await browser.newPage();
    const errors = [];
    page.on("pageerror", error => errors.push(error.message));
    await page.setContent("<adaptive-floor-heating-panel></adaptive-floor-heating-panel>");
    await page.addScriptTag({ path: path.resolve(__dirname, "../../../custom_components/adaptive_floor_heating/frontend/panel.js") });
    const localePage = await browser.newPage();
    const englishCopy = fs.readFileSync(path.resolve(__dirname, "../../../custom_components/adaptive_floor_heating/frontend/panel.en.js"), "utf8");
    await localePage.route("http://floor-heating.test/**", route => {
      if (route.request().url().endsWith("/panel.en.js")) {
        return route.fulfill({contentType:"text/javascript", body:englishCopy});
      }
      return route.fulfill({contentType:"text/html", body:"<adaptive-floor-heating-panel></adaptive-floor-heating-panel>"});
    });
    await localePage.goto("http://floor-heating.test/");
    await localePage.addScriptTag({ path: path.resolve(__dirname, "../../../custom_components/adaptive_floor_heating/frontend/panel.js") });
    for (const [language, label] of [["en-GB","Prediction Analysis"], ["ko","예측 분석"]]) {
      await localePage.evaluate(language => {
        document.querySelector("adaptive-floor-heating-panel").hass = {language};
      }, language);
      await localePage.waitForFunction(label => (
        document.querySelector("adaptive-floor-heating-panel").shadowRoot.querySelector("#tab-prediction").textContent === label
      ), label);
    }
    await localePage.close();
    await page.evaluate(() => {
      window.panel = document.querySelector("adaptive-floor-heating-panel");
      window.registry = [
        {platform:"adaptive_floor_heating", entity_id:"climate.custom_living", unique_id:"living_climate",config_entry_id:"living"},
        {platform:"adaptive_floor_heating", entity_id:"climate.custom_bedroom", unique_id:"bedroom_climate",config_entry_id:"bedroom"},
        {platform:"adaptive_floor_heating",entity_id:"switch.bedroom_policy",unique_id:"bedroom_prediction_on",config_entry_id:"bedroom",hidden_by:"user"},
        {platform:"adaptive_floor_heating",entity_id:"select.bedroom_prediction_mode",unique_id:"bedroom_prediction_mode",config_entry_id:"bedroom"},
        {platform:"adaptive_floor_heating",entity_id:"select.renamed_off_model",unique_id:"bedroom_off_model",config_entry_id:"bedroom"},
        {platform:"other", entity_id:"climate.other", unique_id:"other"},
        {platform:"adaptive_floor_heating", entity_id:"climate.hidden", unique_id:"hidden",hidden_by:"user"},
        {platform:"adaptive_floor_heating",entity_id:"switch.bedroom_saving",unique_id:"bedroom_sunrise_saving",config_entry_id:"bedroom",hidden_by:"user"},
        {platform:"adaptive_floor_heating",entity_id:"number.hidden_setting",unique_id:"bedroom_peak_observation_hours",config_entry_id:"bedroom",hidden_by:"user"},
        {platform:"adaptive_floor_heating",entity_id:"switch.disabled_setting",unique_id:"bedroom_disabled_setting",config_entry_id:"bedroom",disabled_by:"user",hidden_by:"user"},
        {platform:"adaptive_floor_heating",entity_id:"time.departure",unique_id:"bedroom_departure_time",config_entry_id:"bedroom"},
        {platform:"adaptive_floor_heating",entity_id:"switch.bedroom_morning",unique_id:"bedroom_automatic_saving",config_entry_id:"bedroom"},
      ];
      const state = (name, temperature) => ({state:"auto",attributes:{friendly_name:name,current_temperature:temperature,temperature:23,min_temp:18,max_temp:30,target_temp_step:0.1,supported_features:17,hvac_modes:["off","heat","auto"],preset_modes:["home","away"],preset_mode:"home",heater_confirmed_on:true,heater_command_pending:false,control_state:"HEATING",faults:[]}});
      window.unsubscribed = 0;
      window.commands = [];
      window.hass = {connection:{connected:true,subscribeEvents:async callback => {window.registryUpdated=callback;return () => window.unsubscribed++;}},
        callWS:async command => {window.commands.push(command.type);if(window.failRegistry)throw Error("registry unavailable");return window.registry;},
        states:{"climate.custom_living":state("거실",22.6),"climate.custom_bedroom":state("침실",21.5),"climate.hidden":state("숨김",22)},
        callService:() => {throw Error("Read-only panel issued a command");}};
      window.panel.hass=window.hass;
      window.hass.states["switch.bedroom_policy"]={state:"on",attributes:{}};
      window.hass.states["select.bedroom_prediction_mode"]={state:"balanced",attributes:{options:["eco","balanced","comfort"]}};
      window.hass.states["switch.bedroom_saving"]={state:"off",attributes:{}};
      window.hass.states["time.departure"]={state:"08:00:00",attributes:{}};
      window.hass.states["climate.custom_bedroom"].attributes.morning_saving={
        kind:"holiday",status:"deferred",local_time:"09:20",minimum:22.56};
      window.hass.states["climate.custom_bedroom"].attributes.departure_observation={
        status:"observing",forecast:{minimum:22.5,predicted:22.6}};
      window.hass.states["switch.bedroom_morning"]={state:"off",attributes:{}};
      Object.assign(window.hass.states["climate.custom_bedroom"].attributes,
        {sunrise_saving_enabled:false,sunrise_saving_active:false});
      window.hass.states["select.renamed_off_model"]={state:"runtime",attributes:{options:["runtime","additive","hybrid"]}};
    });
    const panel = page.locator("adaptive-floor-heating-panel");
    await page.waitForFunction(() => window.panel.registryStatus === "ready");
    // Hidden settings remain addressable; disabled settings do not. Related: frontend/panel.js.
    assert.deepEqual(await page.evaluate(() => ({
      hiddenNumber:window.panel.settingRegistry.some(entry => entry.entity_id === "number.hidden_setting"),
      disabled:window.panel.settingRegistry.some(entry => entry.entity_id === "switch.disabled_setting"),
    })), {hiddenNumber:true,disabled:false});
    // Match prediction-card error signs while preserving Fahrenheit deltas and legacy gaps.
    // Related: frontend/panel.js drawDashboardCycleCharts and test_cycle_frontend.cjs.
    const errorsByCycle = await page.evaluate(() => {
      const panel = window.panel;
      const previousHistory = panel.dashboardCycleHistory;
      panel.dashboardCycleHistory = {cycles:[
        {off_at:"2026-11-24T01:00:00Z", peak_temperature:24, analysis:{
          off_setpoint:23, off_stop_tolerance:0.5, prediction_comparison:{predictions:{curve:23.5}},
        }},
        {off_at:"2026-11-25T01:00:00Z", peak_temperature:23, target_peak_temperature:23.5, analysis:{
          off_setpoint:23, prediction_comparison:{predictions:{curve:22}},
        }},
        {off_at:"2026-11-26T01:00:00Z", peak_temperature:22, analysis:{off_setpoint:23, off_stop_tolerance:0}},
      ]};
      panel.drawDashboardCycleCharts("ready", "°F", 1.8, value => value.slice(0, 10), Number.isFinite);
      panel.dashboardCycleHistory = previousHistory;
      const chart = panel.shadowRoot.querySelector('[data-cycle-chart="difference"]');
      return {
        labels:[...chart.querySelectorAll(".cycle-point")].map(point => point.getAttribute("aria-label")),
        pathCommands:chart.querySelector(".series-setpoint").getAttribute("d").match(/[ML]/g),
      };
    });
    assert.deepEqual(errorsByCycle, {
      labels:[
        "2026-11-24 · 예측 오차 (예상 − 실제) -0.90 °F · 정지 오차 (실제 − 기준) 0.90 °F",
        "2026-11-25 · 예측 오차 (예상 − 실제) -1.80 °F",
        "2026-11-26 · 정지 오차 (실제 − 기준) -1.80 °F",
      ],
      pathCommands:["M","M"],
    });
    // HA updates must preserve native picker options until their available values change.
    assert.deepEqual(await page.evaluate(() => {
      const root=window.panel.shadowRoot, mode=root.querySelector("[data-mode-selector]"), preset=root.querySelector("[data-preset-selector]");
      const originalMode=mode.firstChild, originalPreset=preset.firstChild;
      window.panel.hass={...window.hass};
      const stable=mode.firstChild===originalMode && preset.firstChild===originalPreset;
      const attrs=window.hass.states["climate.custom_living"].attributes;
      attrs.hvac_modes=["off","heat"];attrs.preset_modes=["home"];
      window.panel.hass={...window.hass};
      const updated=mode.firstChild!==originalMode && preset.firstChild!==originalPreset
        && [...mode.options].map(option=>option.value).join(",")==="off,heat"
        && [...preset.options].map(option=>option.value).join(",")==="home";
      attrs.hvac_modes=["off","heat","auto"];attrs.preset_modes=["home","away"];
      window.panel.hass={...window.hass};
      return {stable,updated};
    }), {stable:true,updated:true});
    const value = async key => {
      if (key === "current") return panel.locator("#dashboard .dial-current span").textContent();
      if (key === "target") return `${Number(await panel.locator("#dashboard .dial-target").textContent()).toFixed(1)} ${await panel.locator("#dashboard .target-unit").textContent()}`;
      if (key === "mode") return (await panel.locator('#dashboard [data-mode-selector]').inputValue()).toUpperCase();
      return panel.locator(`[data-value="${key}"]`).textContent();
    };
    assert.equal(await panel.locator('[data-value="current"],[data-value="target"],[data-value="mode"],[data-value="preset"]').count(),0);
    assert.equal(await panel.locator("#room option").count(), 2);
    assert.equal(await value("current"), "22.6 °C");
    assert.equal(await panel.locator('[data-value="pending"]').count(), 0);
    await panel.locator("#room").selectOption("bedroom_climate");
    assert.equal(await value("current"), "21.5 °C");
    await page.evaluate(() => {window.hass.states["climate.custom_bedroom"].attributes.current_temperature=22;window.hass.states["climate.custom_bedroom"].attributes.heater_command_pending=null;window.panel.hass={...window.hass};});
    assert.equal(await value("current"), "22.0 °C");
    await page.evaluate(() => {window.hass.config={unit_system:{temperature:"°F"}};window.hass.states["climate.custom_bedroom"].attributes.current_temperature=71.6;window.panel.hass={...window.hass};});
    assert.equal(await value("current"), "71.6 °F");
    await page.evaluate(() => {window.hass.config.unit_system.temperature="°C";window.hass.states["climate.custom_bedroom"].attributes.current_temperature=22;window.panel.hass={...window.hass};});
    await page.evaluate(async () => {window.registry[1].entity_id="climate.renamed";window.hass.states["climate.renamed"]=window.hass.states["climate.custom_bedroom"];delete window.hass.states["climate.custom_bedroom"];window.panel.hass={...window.hass};await window.registryUpdated();});
    assert.equal(await panel.locator("#room").inputValue(), "bedroom_climate");
    assert.equal(await value("current"), "22.0 °C");
    await page.evaluate(() => {
      window.serviceCalls=[];
      window.hass.callService=async (domain,service,data) => {window.serviceCalls.push({domain,service,data});if(window.rejectService)throw Error("private backend error");if(window.holdService)await new Promise(resolve=>window.finishService=resolve);};
      window.panel.hass={...window.hass};
    });
    const controls = panel.locator("#dashboard .controls");
    // Arc pointer gestures leave the target unchanged; related: frontend/panel.js.
    const arc = controls.locator(".temperature-arc");
    const arcBox = await arc.boundingBox();
    const topPoint = {x:arcBox.x+arcBox.width/2,y:arcBox.y+38/320*arcBox.width};
    const beforeArc = await page.evaluate(() => window.serviceCalls.length);
    await page.mouse.move(topPoint.x,topPoint.y); await page.mouse.down();
    assert.equal(await controls.locator(".dial-target").textContent(), "23.0");
    assert.equal(await page.evaluate(() => window.serviceCalls.length),beforeArc);
    await page.mouse.move(arcBox.x+284/320*arcBox.width,arcBox.y+162/320*arcBox.width,{steps:6});
    await page.mouse.up();
    await page.waitForFunction(() => !window.panel.commandBusy);
    assert.equal(await page.evaluate(() => window.serviceCalls.length),beforeArc);
    assert.equal(await controls.locator(".dial-target").textContent(),"23.0");
    assert.equal(await arc.locator(".arc-handle").isVisible(),true);
    await page.mouse.move(topPoint.x,topPoint.y);await page.mouse.down();
    await arc.dispatchEvent("pointercancel",{pointerId:1});await page.mouse.up();
    assert.equal(await page.evaluate(() => window.serviceCalls.length),beforeArc);
    assert.equal(await controls.locator(".dial-target").textContent(),"23.0");
    assert.equal(await arc.evaluate(element => getComputedStyle(element).touchAction), "auto");
    // Verify the replacement switch dispatches only to the owned entry.
    // Check display names against the unchanged control bindings. Related: frontend/panel.js.
    assert.equal(await controls.locator(".dial-settings-title").textContent(),"운전설정");
    const policy = controls.getByRole("switch",{name:"예측 ON",exact:true});
    assert.equal(await policy.getAttribute("data-selector"),"prediction_on");
    assert.equal(await controls.locator('[data-selector="temperature_hold"]').count(),0);
    const modeSelect = controls.getByRole("combobox",{name:"예측 모드",exact:true});
    assert.equal(await modeSelect.inputValue(),"balanced");
    assert.equal(await modeSelect.isDisabled(),false);
    await modeSelect.selectOption("comfort");
    await page.waitForFunction(() => !window.panel.commandBusy);
    assert.deepEqual(await page.evaluate(() => window.serviceCalls.at(-1)),
      {domain:"select",service:"select_option",data:{entity_id:"select.bedroom_prediction_mode",option:"comfort"}});
    const saving = controls.getByRole("switch",{name:"일출 절약",exact:true});
    const morning = controls.getByRole("switch",{name:"아침 절약",exact:true});
    const savingStatus = controls.locator(".sunrise-status");
    assert.match(await controls.locator(".departure-status").textContent(), /22\.60/);
    assert.match(await controls.locator(".departure-status").textContent(), /휴일 · 예측 ON 보류 · 09:20/);
    assert.equal(await controls.locator('[data-sunrise-time="departure_time"]').inputValue(), "08:00:00");
    assert.equal(await savingStatus.textContent(),"");
    await page.evaluate(() => {
      window.hass.states["climate.renamed"].attributes.start_prediction = {status:"disabled"};
      window.hass.states["climate.renamed"].attributes.morning_saving = {
        status:"saving_off",kind:"workday",local_time:"08:00",
        candidates:[{minutes:30,minimum:22.65,samples:4}]};
      window.panel.hass={...window.hass};
    });
    // Match the variable-OFF branch's existing candidate label; related: panel.js morning status.
    assert.match(await controls.locator(".departure-status").textContent(), /가동시간별 예상 최저.*30.0분 22.65°C \(4회\)/);
    assert.equal(await controls.locator(".start-prediction-info").isVisible(),false);
    await saving.click();
    await page.waitForFunction(() => !window.panel.commandBusy);
    assert.deepEqual(await page.evaluate(() => window.serviceCalls.at(-1)),
      {domain:"switch",service:"turn_on",data:{entity_id:"switch.bedroom_saving"}});
    await page.evaluate(() => {
      window.hass.states["switch.bedroom_saving"].state="on";
      window.panel.hass={...window.hass};
    });
    assert.equal(await savingStatus.textContent(),"일출 절약 대기 중");
    await page.evaluate(() => {
      window.hass.states["climate.renamed"].attributes.sunrise_saving_active=true;
      window.panel.hass={...window.hass};
    });
    assert.equal(await savingStatus.textContent(),"일출 절약 적용 중");
    await morning.click();
    await page.waitForFunction(() => !window.panel.commandBusy);
    assert.deepEqual(await page.evaluate(() => window.serviceCalls.at(-1)),
      {domain:"switch",service:"turn_on",data:{entity_id:"switch.bedroom_morning"}});
    assert.equal(await controls.getByRole("combobox",{name:"OFF 모델 선택",exact:true}).count(),0);
    assert.equal(await controls.getByRole("combobox",{name:"AUTO 학습 모델",exact:true}).count(),0);
    assert.equal(await policy.isChecked(), true);
    for (const option of ["off","on"]) {
      await policy.click();
      await page.waitForFunction(() => !window.panel.commandBusy);
      assert.deepEqual(await page.evaluate(() => window.serviceCalls.at(-1)), {domain:"switch",service:option==="on"?"turn_on":"turn_off",data:{entity_id:"switch.bedroom_policy"}});
      await page.evaluate(option=>{window.hass.states["switch.bedroom_policy"].state=option;window.panel.hass={...window.hass};},option);
      assert.equal(await modeSelect.isDisabled(), option !== "on");
    }
    await page.evaluate(() => {window.holdService=true;});
    await policy.click();
    assert.equal(await policy.isDisabled(), true);
    assert.equal(await panel.locator("#room").isDisabled(), true);
    await page.evaluate(() => {window.holdService=false;window.finishService();});
    await page.waitForFunction(() => !window.panel.commandBusy);
    assert.equal(await page.evaluate(() => window.serviceCalls.at(-1).data.entity_id), "switch.bedroom_policy");
    await page.evaluate(() => {window.rejectService=true;});
    await policy.click();
    await page.waitForFunction(() => !window.panel.commandBusy);
    assert.match(await controls.locator(".command-message").textContent(), /실패/);
    await page.evaluate(() => {window.rejectService=false;window.hass.states["switch.bedroom_policy"].state="unavailable";window.panel.hass={...window.hass};});
    assert.equal(await policy.isDisabled(), true);
    const beforeSelectInvalid = await page.evaluate(() => window.serviceCalls.length);
    await page.evaluate(async () => {await window.panel.sendCommand({command:"select",kind:"learning_model",option:"curve"});await window.panel.sendCommand({command:"select",kind:"prediction_mode",option:"invalid"});});
    assert.equal(await page.evaluate(() => window.serviceCalls.length), beforeSelectInvalid);
    await page.evaluate(() => {window.hass.states["switch.bedroom_policy"].state="on";window.panel.hass={...window.hass};});
    await panel.locator("#room").selectOption("living_climate");
    assert.equal(await panel.locator("#dashboard .controls").getByRole("switch",{name:"예측 ON",exact:true}).isDisabled(), true);
    assert.equal(await panel.locator("#dashboard .controls").getByRole("combobox",{name:"예측 모드",exact:true}).isDisabled(), true);
    assert.equal(await controls.locator(".sunrise-settings").isVisible(),false);
    await page.evaluate(() => {
      window.hass.states["climate.custom_living"].attributes.sunrise_saving_enabled=false;
      window.panel.hass={...window.hass};
    });
    assert.equal(await saving.isDisabled(),true);
    await panel.locator("#room").selectOption("bedroom_climate");
    await policy.click();
    await page.waitForFunction(() => !window.panel.commandBusy);
    assert.equal(await page.evaluate(() => window.serviceCalls.at(-1).data.entity_id), "switch.bedroom_policy");
    assert.equal(await controls.locator("input[type='time']").count(),1);
    await controls.locator('[data-sunrise-time="departure_time"]').fill("08:25:00");
    await controls.locator('[data-save-sunrise="departure_time"]').click();
    await page.waitForFunction(() => !window.panel.commandBusy);
    assert.deepEqual(await page.evaluate(() => window.serviceCalls.at(-1)),
      {domain:"time",service:"set_value",data:{entity_id:"time.departure",time:"08:25:00"}});
    assert.equal(await controls.getByRole("button",{name:"적용",exact:true}).count(),0);
    await controls.getByRole("button",{name:"목표온도 높이기",exact:true}).click();
    await page.waitForFunction(() => !window.panel.commandBusy);
    assert.deepEqual(await page.evaluate(() => window.serviceCalls.at(-1)), {domain:"climate",service:"set_temperature",data:{temperature:23.1,entity_id:"climate.renamed"}});
    assert.equal(await value("target"), "23.0 °C");
    await page.evaluate(()=>{window.rejectService=true;});
    await controls.getByRole("button",{name:"목표온도 낮추기",exact:true}).click();
    await page.waitForFunction(()=>!window.panel.commandBusy);
    assert.equal(await controls.locator(".dial-target").textContent(),"23.0");
    assert.match(await controls.locator(".command-message").textContent(),/실패/);
    await page.evaluate(()=>{window.rejectService=false;window.hass.states["climate.renamed"].attributes.temperature=30;window.panel.hass={...window.hass};});
    assert.equal(await controls.getByRole("button",{name:"목표온도 높이기",exact:true}).isDisabled(),true);
    await page.evaluate(()=>{window.hass.states["climate.renamed"].attributes.temperature=18;window.panel.hass={...window.hass};});
    assert.equal(await controls.getByRole("button",{name:"목표온도 낮추기",exact:true}).isDisabled(),true);
    await page.evaluate(()=>{window.hass.states["climate.renamed"].attributes.temperature=23;window.panel.hass={...window.hass};});
    await controls.getByRole("combobox",{name:"운전 모드",exact:true}).selectOption("heat");
    await page.waitForFunction(() => !window.panel.commandBusy);
    assert.deepEqual(await page.evaluate(() => window.serviceCalls.at(-1)), {domain:"climate",service:"set_hvac_mode",data:{hvac_mode:"heat",entity_id:"climate.renamed"}});
    assert.equal(await value("mode"), "AUTO");
    await controls.getByRole("combobox",{name:"재실 프리셋",exact:true}).selectOption("away");
    await page.waitForFunction(() => !window.panel.commandBusy);
    assert.deepEqual(await page.evaluate(() => window.serviceCalls.at(-1)), {domain:"climate",service:"set_preset_mode",data:{preset_mode:"away",entity_id:"climate.renamed"}});
    const beforeInvalid = await page.evaluate(() => window.serviceCalls.length);
    await page.evaluate(async () => {window.panel.targetDraft="31";await window.panel.sendCommand({command:"temperature"});});
    assert.equal(await page.evaluate(() => window.serviceCalls.length), beforeInvalid);
    assert.match(await controls.locator(".command-message").textContent(), /허용 범위/);
    await page.evaluate(async () => {window.panel.targetDraft="";await window.panel.sendCommand({command:"temperature"});window.panel.renderState();});
    assert.equal(await page.evaluate(() => window.serviceCalls.length), beforeInvalid);
    await page.evaluate(() => {window.holdService=true;});
    await controls.getByRole("combobox",{name:"운전 모드",exact:true}).selectOption("off");
    assert.equal(await controls.getByRole("combobox",{name:"운전 모드",exact:true}).isDisabled(), true);
    assert.equal(await panel.locator("#room").isDisabled(), true);
    await page.evaluate(async () => {await window.panel.sendCommand({command:"mode",mode:"heat"});window.holdService=false;window.finishService();});
    await page.waitForFunction(() => !window.panel.commandBusy);
    assert.equal(await page.evaluate(() => window.serviceCalls.length), beforeInvalid+1);
    await page.evaluate(() => {window.rejectService=true;});
    await controls.getByRole("combobox",{name:"운전 모드",exact:true}).selectOption("heat");
    await page.waitForFunction(() => !window.panel.commandBusy);
    assert.match(await controls.locator(".command-message").textContent(), /실패/);
    assert.equal(await controls.getByRole("combobox",{name:"운전 모드",exact:true}).isDisabled(), false);
    await page.evaluate(() => {window.rejectService=false;});
    await page.evaluate(() => {window.hass.config.unit_system.temperature="°F";Object.assign(window.hass.states["climate.renamed"].attributes,{temperature:73.4,min_temp:64.4,max_temp:86,target_temp_step:0.1});window.panel.hass={...window.hass};});
    await controls.getByRole("button",{name:"목표온도 낮추기",exact:true}).click();
    await page.waitForFunction(() => !window.panel.commandBusy);
    assert.equal(await page.evaluate(() => window.serviceCalls.at(-1).data.temperature), 73.3);
    await page.evaluate(() => {window.hass.config.unit_system.temperature="°C";Object.assign(window.hass.states["climate.renamed"].attributes,{temperature:23,min_temp:18,max_temp:30});window.panel.hass={...window.hass};});
    await controls.getByRole("combobox",{name:"재실 프리셋",exact:true}).selectOption("home");
    await page.waitForFunction(() => !window.panel.commandBusy);
    assert.equal(await page.evaluate(() => window.serviceCalls.at(-1).service), "set_preset_mode");
    if (process.argv[3]) {
      await page.setViewportSize({width:1024,height:1200});
      await page.screenshot({path:process.argv[3],fullPage:true});
    }
    await page.evaluate(() => {
      window.holdService=true;
      window.originalTimeout=window.setTimeout;
      window.setTimeout=(callback,delay,...args)=>window.originalTimeout(callback,delay===15000?1:delay,...args);
    });
    await controls.getByRole("combobox",{name:"운전 모드",exact:true}).selectOption("heat");
    await page.waitForFunction(() => !window.panel.commandBusy);
    assert.match(await controls.locator(".command-message").textContent(), /응답 확인 시간/);
    await page.evaluate(() => {window.setTimeout=window.originalTimeout;window.holdService=false;window.finishService();});
    await page.evaluate(() => {const s=window.hass.states["climate.renamed"];s.state="unavailable";s.attributes.faults=["sensor_fault"];window.panel.hass={...window.hass};});
    assert.equal(await value("current"), "—");
    assert.equal(await panel.locator("#dashboard .dial-status").textContent(), "사용할 수 없음");
    assert.equal(await controls.getByRole("combobox",{name:"운전 모드",exact:true}).isDisabled(), true);
    const beforeUnavailable = await page.evaluate(() => window.serviceCalls.length);
    await page.evaluate(() => window.panel.sendCommand({command:"mode",mode:"heat"}));
    assert.equal(await page.evaluate(() => window.serviceCalls.length), beforeUnavailable);
    await page.evaluate(() => {window.hass.states["climate.renamed"].state="auto";window.hass.states["climate.renamed"].attributes.current_temperature=NaN;window.panel.hass={...window.hass};});
    assert.equal(await value("current"), "—");
    await page.evaluate(() => {window.hass.connection.connected=false;window.panel.hass={...window.hass};});
    assert.equal(await value("current"), "—");
    assert.match(await panel.locator(".notice").textContent(), /연결이 끊어/);
    await page.evaluate(() => {window.hass.connection.connected=true;window.hass.states["climate.renamed"].attributes.current_temperature=22;window.panel.hass={...window.hass};});
    await page.waitForFunction(() => window.panel.registryStatus === "ready");
    await panel.locator("#room").selectOption("bedroom_climate");
    await panel.getByRole("tab",{name:"학습 분석",exact:true}).click();
    assert.equal(await panel.locator(".learning-migration").count(), 0);
    await panel.getByRole("tab",{name:"학습 분석",exact:true}).focus();
    await page.keyboard.press("ArrowRight");
    // Test keyboard navigation and admin option drafts. Related: panel.js, curve_api.py.
    const settings = panel.locator("#settings");
    assert.match(await settings.textContent(), /관리자/);
    await page.evaluate(() => {
      const callWS = window.hass.callWS;
      window.panel.hass = {...window.hass,user:{is_admin:true},callWS:async query => {
        if (query.type !== "adaptive_floor_heating/panel_options") return callWS(query);
        if (query.changes) {
          window.optionSave = query;
          if (!window.retrySave) return {error:"minimum_on_time"};
        }
        // Cover daylight offsets separately. Related: frontend/panel.js.
        const values={cold_tolerance:0.3,hot_tolerance:0.2,heat_hot_tolerance:0.4,
          peak_observation_hours:6,sunrise_delay_minutes:60,sunset_advance_minutes:60,
          minimum_on_time:query.changes?.minimum_on_time ?? 5,minimum_off_time:10,
          initial_maximum_on_minutes:90,minimum_off_multiplier:1.5,home_temperature:23,away_temperature:18,
          sensor_timeout:30,heater_unavailable_grace:5,climate_low:15,climate_high:28,climate_command_wait:5};
        const numbers=Object.keys(values).map(key=>[key,0,180,key.endsWith("_minutes")?1:.1,
          /time|minutes|grace/.test(key)?"min":key==="minimum_off_multiplier"?"×":key==="climate_command_wait"?"s":"°C"]);
        return {numbers,sensors:{temperature_sensor:{domain:"sensor"},outdoor_temperature_sensor:{domain:"sensor"}},
          values:{...values,temperature_sensor:"sensor.living_temperature",outdoor_temperature_sensor:null}};
      }};
    });
    await page.setViewportSize({width:320,height:800});
    const timer = settings.locator('[name="minimum_on_time"]');
    assert.equal(await settings.locator('[name^="hold_"]').count(),0);
    assert.equal(await settings.locator('[name="peak_observation_hours"]').inputValue(),"6");
    // Save the peak limit with its number entity hidden. Related: panel.js, curve_api.py.
    await settings.locator('[name="peak_observation_hours"]').fill("7");
    for(const key of ["sunrise_delay_minutes","sunset_advance_minutes"])
      assert.equal(await settings.locator('[name="'+key+'"]').inputValue(),"60");
    await settings.locator("label").filter({has:page.locator('[name="minimum_on_time"]')}).getByText("+",{exact:true}).click();
    assert.equal(await timer.inputValue(),"6");
    assert.ok(await settings.evaluate(el=>el.scrollWidth<=el.clientWidth+1));
    page.once("dialog",dialog=>dialog.dismiss());
    await panel.locator("#room").selectOption("living_climate");
    assert.equal(await panel.locator("#room").inputValue(),"bedroom_climate");
    assert.equal(await timer.inputValue(),"6");
    for (const retry of [false,true]) {
      await page.evaluate(value=>window.retrySave=value,retry);
      page.once("dialog",dialog=>dialog.accept());
      await settings.getByText("저장하기",{exact:true}).click();
      assert.equal(await timer.inputValue(),"6");
      assert.match(await settings.textContent(),retry ? /저장했습니다/ : /입력값/);
    }
    assert.equal(await page.evaluate(()=>window.optionSave.entry_id),"bedroom");
    assert.equal(await page.evaluate(()=>window.optionSave.changes.peak_observation_hours),7);
    for(const width of [320,360,768,1280]){
      await page.setViewportSize({width,height:1100});
      assert.equal(await settings.locator("article").count(),7);
      assert.ok(await settings.evaluate(el=>el.scrollWidth<=el.clientWidth+1));
    }
    if(process.argv[3]){
      await page.evaluate(()=>window.scrollTo(0,0));
      await page.screenshot({path:process.argv[3]+".light.png",fullPage:true,animations:"disabled"});
      const original=await panel.evaluate(el=>{
        const style=el.style.cssText;
        el.style.cssText+=";--primary-background-color:#10151e;--card-background-color:#202020;--primary-text-color:#eee;--secondary-text-color:#bbb;--divider-color:#384252;--secondary-background-color:#292929";
        el.hass={...el._hass,themes:{darkMode:true}};
        return style;
      });
      await page.screenshot({path:process.argv[3]+".dark.png",fullPage:true,animations:"disabled"});
      await panel.evaluate((el,style)=>{el.style.cssText=style;el.hass={...el._hass,themes:{darkMode:false}};},original);
    }
    await panel.locator("#room").selectOption("living_climate");
    assert.equal(await timer.inputValue(),"5");
    await panel.locator("#room").selectOption("bedroom_climate");
    await panel.locator("#tab-settings").focus();
    await page.keyboard.press("ArrowRight");
    assert.equal(await panel.getByRole("tabpanel").getAttribute("id"), "dashboard");
    await page.keyboard.press("Home");
    for (const width of [1024,700,360,320]) {
      await page.setViewportSize({width,height:1100});
      assert.equal(await panel.evaluate(element => [...element.shadowRoot.querySelectorAll("header,main,.box")].filter(item => item.getClientRects().length).every(item => item.getBoundingClientRect().right <= innerWidth+1)), true);
      // Verify the prediction controls and saving switches form two separate rows. Related: frontend/panel.js.
      const [on,mode,am,sunrise] = await Promise.all([policy,modeSelect,morning,saving].map(item=>item.locator("xpath=..").boundingBox()));
      assert.ok(Math.abs(on.y-mode.y)<1 && on.x+on.width<=mode.x);
      assert.ok(Math.abs(am.y-sunrise.y)<1 && am.x+am.width<=sunrise.x && am.y>on.y);
      for (const row of await controls.locator(".prediction-setting-row").all())
        assert.ok(await row.evaluate(el=>el.scrollWidth<=el.clientWidth+1));
    }
    await page.evaluate(async () => {window.registry=[];await window.registryUpdated();});
    assert.equal(await value("current"), "—");
    assert.match(await panel.locator(".notice").textContent(), /항목이 없습니다/);
    await page.evaluate(async () => {window.failRegistry=true;await window.registryUpdated();});
    assert.match(await panel.locator(".notice").textContent(), /불러올 수 없습니다/);
    await page.evaluate(() => window.panel.remove());
    assert.equal(await page.evaluate(() => window.unsubscribed), 2);
    // Include the existing independent read-only cooling chart endpoint. Related: panel.js.
    assert.equal(await page.evaluate(() => window.commands.every(command => ["config/entity_registry/list","history/history_during_period","adaptive_floor_heating/curve_memory","adaptive_floor_heating/curve_cycles","adaptive_floor_heating/cooling_chart"].includes(command))), true);
    assert.deepEqual(errors, []);
    console.log("PASS: room selection/state/rename, pending semantics, unit display, Climate service targets, draft preservation, range/empty validation, busy/double-click guard, rejection recovery, dashboard controls, unavailable guard, reconnect, cleanup, tabs and responsive layout.");
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode=1; });
