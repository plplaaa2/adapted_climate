// Display HA Climate states and dispatch validated Climate services; related: panel.py, climate.py.
const AFH_OFF_MODEL_LABELS = {runtime:"가동시간 모델",additive:"합산 잔열 모델",hybrid:"가동합산 모델"};
// Use only explicit frozen selection metadata; legacy records retain their original representative.
// Related: peak_prediction.py valid_peak_snapshot, runtime.py, storage.py and export whitelists.
function afhPeakSnapshot(value) {
  return value && Object.keys(value).length===4 && Object.hasOwn(AFH_OFF_MODEL_LABELS,value.model)
    && ["peak_forecast","residual_preview","prediction"].includes(value.source)
    && Number.isFinite(value.predicted_peak) && Math.abs(value.predicted_peak)<=100
    && Number.isFinite(value.generated_at) && value.generated_at>=0 && value.generated_at<=253402300799 ? value : null;
}
function afhPrimaryPeak(forecast) {
  return afhPeakSnapshot(forecast?.primary_forecast)?.predicted_peak
    ?? forecast?.predictions?.curve ?? forecast?.peak_forecast?.predicted_peak ?? forecast?.predicted_peak;
}
// Legacy OFF snapshots identify residual algorithms by breakdown kind; related: runtime.py, peak_prediction.py.
function afhForecastModel(forecast) {
  if(afhPeakSnapshot(forecast?.primary_forecast))return forecast.primary_forecast.model;
  if (Object.hasOwn(AFH_OFF_MODEL_LABELS, forecast?.off_model)) return forecast.off_model;
  if (["hybrid_v1", "weighted_residual_v1"].includes(forecast?.peak_forecast?.kind)) return "hybrid";
  if (forecast?.peak_forecast?.kind === "additive_v1") return "additive";
  return Number.isFinite(forecast?.required_heating_minutes) || forecast?.runtime_curve_range ? "runtime" : null;
}
// Explain the same stored OFF decision in live and completed views; related: runtime.py and storage.py.
function afhOffControlText(control, english) {
  if (!control || !Number.isInteger(control.comparable_cycles)) return [];
  const actions = english
    ? {extend_plan:"Schedule extended",buffered:"Command deferred",override_off:"Control override OFF",early_off:"Stopped before schedule",plan_off:"Stopped on schedule",keep_plan:"Scheduled stop retained",base_control:"Basic temperature control"}
    : {extend_plan:"예약 연장",buffered:"명령 대기",override_off:"우선 제어로 정지",early_off:"예정 시각보다 일찍 정지",plan_off:"기존 OFF 계획에 따라 정지",keep_plan:"기존 OFF 계획 유지",base_control:"기본 온도 제어"};
  const reasons = english
    ? {EXTENSION_LIMIT:"Extension limit reached",MAXIMUM_RUNTIME_LIMIT:"Maximum runtime limit",BELOW_MEASURED_RUNTIME:"Waiting for the measured runtime floor",NO_RUNTIME_PLAN:"No runtime plan",BELOW_TARGET:"Predicted peak below target"}
    : {EXTENSION_LIMIT:"누적 연장 한도 도달",MAXIMUM_RUNTIME_LIMIT:"최대 연속 가동시간 제한",BELOW_MEASURED_RUNTIME:"실측 근거의 최소 가동시간 대기",NO_RUNTIME_PLAN:"가동시간 계획 없음",BELOW_TARGET:"예상 최고온도가 목표 미만"};
  const count = control.comparable_cycles;
  const comparable = english ? `Comparable cycles: ${count}` : `유사 사례 ${count}회`;
  // Explain missing interpolation from the actual forecast; related: peak_prediction.py.
  const withheld = english
    ? {INVALID_DURATION_OR_INPUT:"Duration or input unavailable",TOO_FEW_CYCLES:"Fewer than three cycles",NO_NEARBY_CYCLES:"No similar durations",NO_DURATION_BRACKET:"Cannot interpolate at this duration"}
    : {INVALID_DURATION_OR_INPUT:"가동시간 또는 입력 조건 미충족",TOO_FEW_CYCLES:"완료 표본 3회 미만",NO_NEARBY_CYCLES:"유사 가동시간 표본 없음",NO_DURATION_BRACKET:"현재 가동시간에서 공통곡선 보간 불가"};
  const reason = reasons[control.reason] || (!control.forecast_available && (withheld[control.reason] ||
    (english ? "Residual prediction withheld" : "잔열 예측 보류")));
  // Use the exact budget considered by control; related: predictive_off_control.py.
  const parts = [actions[control.action], comparable, reason].filter(Boolean);
  // Show both goals for workday extension reviews. Related: predictive_off_control.py, storage.py.
  if (Number.isFinite(control.workday_target) && Number.isFinite(control.normal_target))
    parts.push(english ? `Workday peak ${control.workday_target.toFixed(1)}°C · regular ${control.normal_target.toFixed(1)}°C`
      : `출근 전 목표 ${control.workday_target.toFixed(1)}°C · 일반 목표 ${control.normal_target.toFixed(1)}°C`);
  const countAccepted = control.reserved_runtime_shutdown_limits?.accepted_cycles;
  if (Number.isFinite(control.extension_minutes) && Number.isFinite(control.extension_limit) && Number.isFinite(control.extension_remaining)) {
    const countText = Number.isInteger(countAccepted) ? countAccepted : "—";
    const budget = [control.extension_minutes, control.extension_limit, control.extension_remaining].map(n => n.toFixed(2));
    parts.push(english ? `Accepted cycles ${countText} · extension ${budget[0]} / ${budget[1]} min · remaining ${budget[2]} min`
      : `누적 학습 ${countText}회 · 연장 ${budget[0]} / 한도 ${budget[1]}분 · 잔여 ${budget[2]}분`);
    // Explain measured lag separately from peak deficits. Related: predictive_off_control.py, storage.py.
    if (Number.isFinite(control.common_gap)) parts.push(english
      ? `Common curve lag ${control.common_gap.toFixed(2)}°C · extended ${control.common_extension.toFixed(2)} min`
      : `공통곡선 대비 ${control.common_gap.toFixed(2)}°C 부족 · 누적 ${control.common_extension.toFixed(2)}분 연장`);
    // Separate incremental runtime estimates from ordinary grants. Related: predictive_off_control.py.
    if (Number.isFinite(control.dynamic_extension)) parts.push(english
      ? `Dynamic extension ${control.dynamic_extension.toFixed(2)} min`
      : `동적 역산 누적 연장 ${control.dynamic_extension.toFixed(2)}분`);
    if (Number.isFinite(control.peak_deficit)) parts.push((english ? "Peak deficit " : "예상 미달 ") + control.peak_deficit.toFixed(2) + "°C");
    if (control.extension_minutes > 0) parts.push((english ? "Final plan " : "연장 후 예약 ") + control.planned_minutes.toFixed(2) + (english ? " min" : "분"));
  }
  return parts;
}

// Stored advance is relative to the final deadline; related: runtime.py, storage.py.
function afhStopTiming(record, english) {
  const used = record.off_control?.extension_minutes || 0;
  const describe = (name, delta) => {
    const amount = Math.abs(delta).toFixed(1);
    if (!Number(amount)) return english ? `Stop requested on ${name} schedule` : `${name} 예약과 동일`;
    return english ? `Stop requested ${amount} min ${delta > 0 ? "before" : "after"} ${name} schedule`
      : `${name} 예약보다 ${amount}분 ${delta > 0 ? "일찍" : "늦게"} 정지 요청`;
  };
  const initial = describe(english ? "initial" : "초기", record.advance_minutes - used);
  return used ? initial + " · " + describe(english ? "final" : "최종", record.advance_minutes) : initial;
}
// Format the same live ON evidence on both tabs; related: runtime.py, climate.py.
function afhStartPredictionText(start, unit, learning, english) {
  if (!start) return "확인 불가";
  const status = {
    disabled:"꺼짐", inactive:"AUTO 운전 대기", heating:"난방 중", blocked:"가동 조건 충족 대기",
    insufficient_data:"학습 근거 부족 · 기본 시작 기준 사용",
    no_cooling:"추가 하락 예측 없음 · 기본 시작 기준 사용",
    start:"시작 조건 충족", waiting:"시작 기준 도달 대기",
  };
  const reasons = {
    learning_unavailable:"학습 저장소 사용 불가", temperature_unavailable:"실내 온도 확인 불가",
    peak_unconfirmed:"이번 정지 구간의 최고점 확인 대기", observation_invalid:"이번 정지 구간의 관측 중단",
    response_delay_missing:"난방 반응 지연 근거 부족", cooling_coverage_missing:"반응 지연 전체를 덮는 냉각 학습 부족", slope_unavailable:"최근 온도 변화 관측 부족",
  };
  const reason = start.status === "insufficient_data" ? reasons[start.reason] : null;
  const parts = [reason ? `${reason} · 기본 시작 기준 사용` : status[start.status] || "대기"];
  // Display the actuator gate separately from the threshold result. Related: runtime.py.
  const commands = english
    ? {requested:"ON requested", pending:"Awaiting ON confirmation", buffered:"ON deferred", overridden:"ON suppressed"}
    : {requested:"난방 시작 요청", pending:"난방 시작 확인 대기", buffered:"난방 시작 명령 보류", overridden:"난방 시작 취소"};
  if (commands[start.command]) parts.push(commands[start.command]);
  const factor = unit === "°F" ? 1.8 : 1, offset = unit === "°F" ? 32 : 0;
  const temperature = value => `${(value * factor + offset).toFixed(2)} ${unit}`;
  if (Number.isFinite(start.predicted_minimum)) parts.push(`예상 최저 ${temperature(start.predicted_minimum)}`);
  if (Number.isFinite(start.threshold)) parts.push(`시작 기준 ${temperature(start.threshold)}`);
  if (Number.isFinite(start.response_delay_minutes)) parts.push(`반응 지연 ${Number(start.response_delay_minutes.toFixed(1))}분`);
  const groups = {WARM:"온화", NORMAL:"보통", COLD:"추움", VERY_COLD:"매우 추움"};
  const group = groups[start.outdoor_group];
  // Show the selected cooling basis and widest interval radius. Related: start_learning.py.
  if (start.delay_source === "minimum") parts.push(english ? "Time to minimum" : "최저점 도달 기준");
  if (start.cooling_basis === "below_target" || (start.cooling_basis === "peak" && start.cooling_source === "outdoor" && Number.isFinite(start.outdoor_radius))) {
    parts.push(start.cooling_basis === "below_target" ? (english ? "Below-target cooling" : "목표 이하 냉각")
      : (english ? "Cooling from peak" : "최고점 기준 냉각"));
    const radius = Number.isFinite(start.outdoor_radius) ? (start.outdoor_radius * factor).toFixed(1) : null;
    parts.push(radius ? (english ? `Outdoor up to ±${radius} ${unit}` : `외기 최대 ±${radius} ${unit}`)
      : (english ? "Common curve" : "공통 냉각"));
    if (Number.isInteger(start.minimum_samples)) parts.push(english ? `At least ${start.minimum_samples} cycles per interval` : `구간별 최소 ${start.minimum_samples}회`);
    if (start.cooling_basis === "peak") parts.push(english ? "Cooling from peak" : "최고점 기준 냉각");
  } else {
    if (start.cooling_source === "outdoor") parts.push(`외기별 냉각 (${group || "현재 구간"})`);
    if (start.cooling_source === "global") parts.push(group ? `공통 냉각 (외기 ${group} 구간 근거 부족)` : "공통 냉각");
  }
  if (start.cooling_source === "slope") parts.push("최근 온도 변화율");
  const layers = {blended:"장기+최근 학습", long_term:"장기 학습", current:"최근 학습", legacy:"기존 평균"};
  const used = Array.isArray(start.cooling_layers) ? start.cooling_layers.map(layer => layers[layer]).filter(Boolean) : [];
  if (used.length) parts.push(`${used.join(" / ")}${used.length > 1 ? " (5분 구간별)" : ""}`);
  if (Number.isFinite(start.cooling_delta) && start.cooling_delta < 0) parts.push(`예상 하락 ${(-start.cooling_delta * factor).toFixed(2)} ${unit}`);
  // Report paired ON observations without applying feedback. Related: climate.py, curve_storage.py.
  const last = learning?.last;
  if (Number.isFinite(last?.request?.predicted_minimum) && Number.isFinite(last.actual_minimum)) {
    const pair = `${temperature(last.request.predicted_minimum)} → ${temperature(last.actual_minimum)}`;
    parts.push(english ? `Last predicted → observed minimum ${pair}` : `직전 예상 → 실제 최저 ${pair}`);
    if (Number.isFinite(learning.mae) && learning.comparisons>0) {
      const error = (learning.mae * factor).toFixed(2);
      parts.push(english ? `MAE ${error} ${unit} over ${learning.comparisons} starts` : `평균 절대오차 ${error} ${unit} (${learning.comparisons}회)`);
    }
  }
  return parts.join(" · ");
}

// Read retention from the cycle API; related: curve_storage.py, curve_api.py.
function afhRetentionText(history) {
  const periods = [];
  if (Number.isInteger(history?.cycle_retention_days)) periods.push(`회차·진단 최근 ${history.cycle_retention_days}일`);
  if (Number.isInteger(history?.raw_retention_days)) periods.push(`원시 5분 관측 최근 ${history.raw_retention_days}일`);
  return periods.length ? `${periods.join(" · ")} 보관. 학습 요약과 누적 정확도는 별도로 보관합니다.` : "";
}

class AdaptiveFloorHeatingPanel extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this.activeTab = "dashboard";
    this.registry = [];
    this.selectedEntry = null;
    this.registryStatus = "loading";
    this.generation = 0;
    this.commandBusy = false;
    this.commandMessage = "";
    this.targetDirty = false;
    // Recorder history belongs to the dashboard. Related: test_history_frontend.cjs.
    this.historyHours = 12;
    this.historyRows = [];
    this.historyStatus = "idle";
    this.historyRequest = 0;
    this.learningKind = "WARM_HEATING";
    this.learningStatus = "idle";
    this.learningData = null;
    this.learningRequest = 0;
    this.cyclesRequest = 0;
    this.cyclesStatus = "idle";
    this.cyclesData = null;
    // Track the query owning retained results; related: loadCycles and syncLearning.
    this.cyclesQueryKey = null;
    this.cyclesAccepted = "";
    this.cyclesLimit = 30;
    this.selectedCycle = null;
    this.learningExportBusy = false;
    this.predictionExportBusy = false;
    this.predictionHistory = null;
    this.predictionHistoryRequest = 0;
  }

  connectedCallback() {
    this.syncPanelLanguage();
    if (this.shadowRoot.childElementCount) {
      this.startGraphLifecycle();
      this.startConnection();
      return;
    }
    this.shadowRoot.innerHTML = `
      <style>
        :host { display: block; color: var(--primary-text-color, #253549); background: var(--primary-background-color, #f5f6f8); min-height: 100%; font-family: var(--paper-font-body1_-_font-family, sans-serif); --panel-radius: 16px; --panel-space: 18px; }
        * { box-sizing: border-box; }
        header { position: sticky; top: 0; z-index: 2; display: flex; align-items: center; gap: 16px; flex-wrap: wrap; padding: 12px max(24px, calc((100vw - 1280px) / 2)); background: var(--card-background-color, #fff); border-bottom: 1px solid var(--divider-color, #e1e6ec); box-shadow: 0 2px 10px rgb(0 0 0 / 4%); }
        .brand { font-weight: 600; letter-spacing: .01em; margin-right: 12px; }
        /* Room options and mobile editing. Related: config_flow.py, panel.en.js. */
        .option-grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,365px),1fr)); gap:16px; }
        .option-grid label { display:flex; align-items:center; justify-content:space-between; gap:6px; flex-wrap:wrap; padding:9px 0; font-size:14px; }
        .option-grid label+label { border-top:1px solid var(--divider-color,#eee); }
        .option-grid label.changed { color:var(--primary-color,#0288d1); font-weight:600; }
        .option-grid select { width:100%; }
        .option-grid input { width:72px; font:inherit; color:inherit; text-align:center; background:transparent; border:1px solid var(--divider-color,#ddd); border-radius:8px; padding:9px 0; appearance:textfield; }
        .option-grid input::-webkit-inner-spin-button { appearance:none; }
        .option-grid small { display:block; color:var(--secondary-text-color,#657588); line-height:1.5; }
        .option-actions { position:sticky; bottom:0; display:flex; flex-wrap:wrap; align-items:center; gap:8px; margin-top:16px; padding:12px; }
        .option-actions span { flex:1 1 140px; }
        .option-actions button:last-child { background:var(--primary-color,#0288d1); color:var(--text-primary-color,white); }
        #settings button:disabled { opacity:.5; cursor:default; }
        /* A single blue accent for option groups, even when some fields are omitted. Related: curve_api.py, test_panel_frontend.cjs. */
        #settings { --accent:#348be5; }
        #settings.dark { --accent:#84bdff; }
        #settings .option-grid article {
          --symbol:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='1.8' stroke-linejoin='round' stroke-linecap='round'%3E%3Cpath d='M10 14V5a3 3 0 0 1 6 0v9a5 5 0 1 1-6 0ZM13 10v8M4 6h2M4 10h2'/%3E%3C/svg%3E");
        }
        #settings .option-grid article:has([name=minimum_on_time]) {
          --symbol:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='1.8' stroke-linejoin='round' stroke-linecap='round'%3E%3Cpath d='M21 12a9 9 0 1 1-18 0a9 9 0 1 1 18 0ZM12 7v5l4 2'/%3E%3C/svg%3E");
        }
        #settings .option-grid article:has([name=home_temperature]) {
          --symbol:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='1.8' stroke-linejoin='round' stroke-linecap='round'%3E%3Cpath d='M3 11l9-8 9 8M5 10v11h5v-7h4v7h5V10'/%3E%3C/svg%3E");
        }
        #settings .option-grid article:has([name=sensor_timeout]) {
          --symbol:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='1.8' stroke-linejoin='round' stroke-linecap='round'%3E%3Cpath d='M12 2l8 3v6q0 7-8 11-8-4-8-11V5ZM8 12l3 3 5-6'/%3E%3C/svg%3E");
        }
        #settings .option-grid article:has([name=climate_low]) {
          --symbol:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='1.8' stroke-linejoin='round' stroke-linecap='round'%3E%3Cpath d='M5 3h14q2 0 2 2v14q0 2-2 2H5q-2 0-2-2V5q0-2 2-2ZM7 8h10M7 15h3M14 15h4M16 13v4'/%3E%3C/svg%3E");
        }
        #settings .option-grid article:has([name=temperature_sensor]) {
          --symbol:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='1.8' stroke-linejoin='round' stroke-linecap='round'%3E%3Cpath d='M2 9Q12-1 22 9M5 13q7-7 14 0M8 17q4-4 8 0M12 20v.1'/%3E%3C/svg%3E");
        }
        #settings .option-grid { gap:var(--panel-space); }
        #settings h2 { margin-bottom:8px; }
        #settings small { margin-bottom:10px; min-height:3em; word-break:keep-all; overflow-wrap:anywhere; }
        #settings label > span:has(input) > span { min-width:26px; font-size:13px; color:var(--secondary-text-color,#657588); }
        #settings label > span:has(input) { display:flex; gap:4px; align-items:center; font-variant-numeric:tabular-nums; }
        #settings label button { width:38px; padding:0; font-size:19px; color:color-mix(in srgb,var(--accent) 65%,var(--ink)); }
        #settings label button:hover:not(:disabled), #settings label.changed input { background:var(--tint); }
        #settings label.changed :is(input,select), #settings label :focus-visible { border-color:var(--accent); }
        #settings label :is(input,select) { min-width:0; max-width:100%; border-radius:10px; }
        #settings .option-actions { z-index:2; border-radius:16px; box-shadow:0 -4px 18px #0001; }
        #settings.dark .option-actions { background:#1c2532; border-color:#374557; }
        #settings.dark .option-actions button:last-child { background:var(--accent); color:#10223b; }
        @media(max-width:440px) { #settings article.box { padding:15px; } }
        /* Segmented navigation and compact device actions. Related: panel.en.js, test_panel_frontend.cjs. */
        header,.room-row { --bar-blue:#2169c9; --bar-tint:#eaf2fe; --bar-bg:var(--card-background-color,#fff); }
        header.dark,.room-row.dark { --bar-blue:#96c5ff; --bar-tint:#273a54; --bar-bg:#1d2735; color-scheme:dark; }
        header { background:var(--bar-bg); }
        header nav { display:grid; grid-template-columns:repeat(4,minmax(0,1fr)); gap:4px; padding:4px; border-radius:16px; background:var(--secondary-background-color,#eef2f8); }
        header nav button { display:flex; align-items:center; justify-content:center; gap:7px; padding:6px 14px; font-size:14px; min-width:0; border-radius:12px; }
        header nav button[aria-selected=true],header nav button[aria-selected=true]:hover { background:#2169c9; color:white; font-weight:600; box-shadow:0 2px 6px #135aa32b; }
        header.dark nav button[aria-selected=true] { background:#305f99; color:white; }
        header nav button::before { content:""; width:18px; height:18px; flex:none; background:currentColor; mask:var(--tab-icon) center/contain no-repeat; }
        #tab-dashboard { --tab-icon:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='1.9' stroke-linejoin='round' stroke-linecap='round'%3E%3Cpath d='M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z'/%3E%3C/svg%3E"); }
        #tab-prediction { --tab-icon:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='1.9' stroke-linejoin='round' stroke-linecap='round'%3E%3Cpath d='M3 18l7-7 4 4 7-9M14 6h7v7'/%3E%3C/svg%3E"); }
        #tab-learning { --tab-icon:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='1.9' stroke-linejoin='round' stroke-linecap='round'%3E%3Cpath d='M2 6l10-4 10 4-10 4zM2 12l10 4 10-4M2 18l10 4 10-4'/%3E%3C/svg%3E"); }
        #tab-settings { --tab-icon:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='1.9' stroke-linejoin='round' stroke-linecap='round'%3E%3Cpath d='M3 7h5m4 0h9M3 17h9m4 0h5M12 7a2 2 0 1 1-4 0 2 2 0 1 1 4 0M16 17a2 2 0 1 1-4 0 2 2 0 1 1 4 0'/%3E%3C/svg%3E"); }
        .room-row { display:flex; align-items:center; gap:6px; margin-bottom:var(--panel-space); padding:9px 14px; border:1px solid var(--divider-color,#dae4ef); border-radius:18px; background:var(--bar-bg); box-shadow:0 4px 14px #162d4b0a; }
        .room-row label,.room-actions > button { display:grid; place-items:center; width:44px; height:44px; padding:0; border-radius:14px; color:var(--bar-blue); background:var(--bar-tint); flex:none; }
        .room-row label { cursor:pointer; }
        #room { min-width:0; padding:6px; border:0; background:var(--bar-bg); font-size:17px; font-weight:600; text-overflow:ellipsis; }
        .room-actions { position:relative; margin-left:auto; display:flex; gap:6px; }
        .room-actions > button { border-radius:50%; }
        .room-actions > button:hover:not(:disabled),.room-actions > button[aria-expanded=true] { background:var(--bar-blue); color:var(--bar-bg); }
        #dashboard .history-refresh { display:grid; place-items:center; width:44px; padding:0; border-radius:50%; color:color-mix(in srgb,var(--accent) 70%,var(--ink)); background:var(--tint); }
        #dashboard .history-refresh svg { width:21px; height:21px; }
        #dashboard .history-refresh:hover:not(:disabled) { background:#2169c9; color:white; }
        .room-actions svg { width:21px; height:21px; }
        .room-actions .learning-reset { position:absolute; top:calc(100% + 6px); right:0; z-index:2; white-space:nowrap; width:auto; padding:0 18px; border-radius:12px; background:var(--bar-bg); border:1px solid var(--divider-color,#dae4ef); box-shadow:0 6px 20px #142a4933; }
        .room-actions .learning-reset:hover:not(:disabled) { background:var(--error-color,#b3261e); color:white; }
        .room-row.dark .learning-reset { color:#ffaba8; }
        @media(max-width:820px) { header nav { width:100%; } }
        @media(max-width:540px) {
          header nav { gap:2px; }
          header nav button { flex-direction:column; gap:4px; padding:6px 1px; font-size:12px; overflow-wrap:anywhere; }
          .room-row { padding:7px; gap:2px; }
          .room-actions { gap:2px; }
          .room-row label,.room-actions > button { width:38px; height:38px; min-height:38px; }
          #room { font-size:15px; padding-inline:2px; }
        }
        button { font: inherit; color: var(--secondary-text-color, #657588); border: 0; border-radius: 10px; padding: 10px 14px; background: transparent; cursor: pointer; min-height: 44px; transition: background-color .16s ease, color .16s ease, border-color .16s ease; }
        button:hover:not(:disabled) { color: var(--primary-text-color, #253549); background: var(--secondary-background-color, #edf3f8); }
        button[aria-selected="true"] { color: var(--primary-color, #03a9f4); background: var(--secondary-background-color, #edf3f8); font-weight: 600; }
        button:focus-visible { outline: 2px solid var(--primary-color, #03a9f4); outline-offset: 2px; }
        main { max-width: 1280px; padding: 28px 24px 40px; margin: auto; }
        h1 { font-size: 26px; font-weight: 600; letter-spacing: -.02em; margin: 0 0 6px; }
        h2 { font-size: 16px; font-weight: 600; margin: 0 0 14px; }
        p { margin: 0; color: var(--secondary-text-color, #657588); font-size: 14px; line-height: 1.6; }
        /* Show the decision before its evidence. Related: panel.en.js, test_sensor_frontend.cjs. */
        #prediction { display:grid; grid-template-columns:minmax(0,1fr); gap:var(--panel-space); }
        .morning-result {margin:12px 0;line-height:1.5;min-width:0}
        .morning-result > strong {display:block;color:var(--primary-text-color);font-size:15px}
        .morning-result .morning-values {display:grid;grid-template-columns:repeat(auto-fit,minmax(min(125px,100%),1fr));gap:8px;margin:10px 0}
        .morning-values div {padding:10px;background:var(--tint,var(--secondary-background-color));border-radius:10px}
        .morning-values span,.morning-result small {display:block;color:var(--secondary-text-color);font-size:12px}
        .morning-values b {font-size:17px;font-variant-numeric:tabular-nums}
        .departure-settings .morning-result {grid-column:1/-1;width:100%}
        /* Read-only V19 comparison. Related: morning_optimizer.py, test_v19_frontend.cjs. */
        /* Align the date action with prediction headers. Related: test_v19_frontend.cjs. */
        .v19 .graph-heading .v-tools {gap:8px;margin:0;max-width:100%}
        .v19 .graph-heading h2 {margin:0}
        .v19 .v-tools,.v19 .v-key {display:flex;flex-wrap:wrap;gap:10px 18px;align-items:center;margin:12px 0}
        .v19 input,.v19 select {color:inherit;background:var(--card-background-color,#fff);font:inherit;
          border:1px solid var(--divider-color,#ccd5de);border-radius:8px;padding:8px;max-width:100%;box-sizing:border-box}
        .v19 .v-scroll {overflow:auto;margin:12px 0}
        .v19 svg {display:block;width:100%;min-width:560px;color:var(--secondary-text-color,#586a7b)}
        .v19 table {width:100%;min-width:680px;font-size:13px;font-variant-numeric:tabular-nums;border-collapse:collapse}
        .v19 th,.v19 td {text-align:right;white-space:nowrap;padding:8px;border-bottom:1px solid var(--divider-color,#ddd)}
        .v19 :is(th,td):first-child {text-align:left}
        .v19 tr.selected {background:var(--tint)}
        .v19 .v-key span::before {content:"";display:inline-block;width:20px;border-top:3px solid var(--line);margin-right:6px;vertical-align:middle}
        .v19 .v-key span:nth-child(2)::before {border-top-style:dashed}
        .v19 .v-summary {padding:12px;background:var(--tint);border-radius:10px;line-height:1.65}
        #prediction summary { cursor:pointer; padding:12px 0; line-height:1.5; color:var(--primary-color,#0288d1); font-size:14px; }
        #prediction dl { gap:10px 16px; font-size:14px; font-variant-numeric:tabular-nums; }
        #prediction :is(dd,dt,strong,p,summary) { overflow-wrap:anywhere; }
        #prediction details { border-top:1px solid var(--divider-color,#e1e6ec); }
        #prediction details[open] { padding-bottom:12px; }
        #prediction details p { margin-top:10px; }
        .prediction-summary dl,.prediction-accuracy>dl,.common-result { display:flex; flex-wrap:wrap; align-items:baseline; }
        #prediction .prediction-summary dd,#prediction .prediction-accuracy>dl dd,.common-result dd { margin:0 auto 0 0; font-weight:600; }
        .prediction-accuracy>dl,.common-result:not(:empty) { margin:12px 0; }
        .decision-grid { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:var(--panel-space); align-items:start; }
        .decision-card .decision-result { padding:12px 14px; font-weight:600; color:var(--primary-text-color,#253549); border-left:4px solid var(--secondary-text-color,#657588); border-radius:8px; background:var(--secondary-background-color,#edf3f8); }
        .decision-card[data-level=ready] .decision-result { border-color:var(--success-color,#43a047); }
        .decision-card[data-level=wait] .decision-result { border-color:var(--warning-color,#ed8a3b); }
        .decision-card[data-level=error] .decision-result { border-color:var(--error-color,#db4437); }
        .decision-card ol { padding:0; margin:12px 0; list-style:none; counter-reset:step; }
        .decision-card li { counter-increment:step; display:grid; grid-template-columns:24px minmax(0,1fr) minmax(0,1fr); gap:8px; align-items:center; padding:6px 0; font-size:14px; }
        .decision-card li:before { content:counter(step); text-align:center; border-radius:50%; line-height:24px; font-size:12px; background:var(--secondary-background-color,#edf3f8); }
        .decision-card li strong { text-align:right; font-variant-numeric:tabular-nums; }
        .decision-card li.equation { grid-template-columns:24px minmax(0,1fr); }
        .decision-card li.equation strong { grid-column:2; text-align:left; color:var(--primary-color,#0288d1); font-size:16px; }
        .decision-card details+details { margin-top:0; }
        .decision-card .prediction-highlight + p { font-size:13px; }
        .decision-command:not(:empty),.prediction-comparison-status:not(:empty) { margin:10px 0; }
        .prediction-highlight { display:flex; flex-wrap:wrap; justify-content:space-between; gap:8px; font-size:14px; margin-top:10px; }
        .prediction-models .box { border:0; padding:0; box-shadow:none; }
        .prediction-models h2 { font-size:14px; margin:12px 0; }
        .common-on svg, .common-cooling svg { display:block; width:100%; margin-top:10px; }
        .common-on text, .common-cooling text { font-size:12px; fill:var(--secondary-text-color,#657588); }
        .common-on table, .common-cooling table { min-width:490px; }
        .common-on .graph-legend, .common-cooling .graph-legend { margin:8px 0 14px; }
        #prediction .prediction-history-rows > details > summary { color:inherit; display:grid; grid-template-columns:1.5fr repeat(4,1fr); gap:8px; font-variant-numeric:tabular-nums; }
        .prediction-history-rows > details > summary span:first-child:before { content:"▸ "; }
        .prediction-history-rows > details[open] > summary span:first-child:before { content:"▾ "; }
        .prediction-history-rows > details > summary small { display:block; color:var(--secondary-text-color,#657588); }
        /* Share one detail layout across the latest and historical runs. Related: panel.en.js, test_cycle_frontend.cjs. */
        .cycle-summary-grid { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:20px; padding:4px 0 16px; }
        .prediction-cycle h3 { font-size:14px; margin:8px 0 12px; }
        .prediction-cycle section,.prediction-cycle dd { min-width:0; }
        #prediction .prediction-cycle dl { grid-template-columns:minmax(0,1fr) minmax(0,1.2fr); gap:8px 14px; line-height:1.6; }
        .cycle-learning { border-top:1px solid var(--divider-color,#e1e6ec); padding-top:8px; }
        #prediction .cycle-decision dl { grid-template-columns:minmax(0,1fr) minmax(0,2fr); max-width:760px; }
        .cycle-learning dl { max-width:760px; }
        @media(max-width:740px) {
          .decision-grid { grid-template-columns:minmax(0,1fr); }
          .cycle-summary-grid { grid-template-columns:minmax(0,1fr); gap:12px; }
          #prediction .cycle-decision dl { grid-template-columns:minmax(0,1fr) minmax(0,1.2fr); }
          #prediction .prediction-history-rows > details > summary { grid-template-columns:repeat(2,minmax(0,1fr)); }
          .prediction-history-rows > details > summary span:first-child { grid-column:1/-1; }
          #prediction .prediction-summary dl,#prediction .prediction-accuracy>dl,#prediction .common-result:not(:empty) { display:grid; }
        }
        @media(max-width:480px) {
          #prediction .prediction-cycle dl { grid-template-columns:minmax(0,1fr); gap:4px; }
          .prediction-cycle dt { font-size:12px; }
          .prediction-cycle dd { text-align:left; margin-bottom:8px; }
        }
        select { max-width: 100%; min-height: 44px; padding: 8px 12px; font: inherit; color: var(--primary-text-color, #253549); background: var(--card-background-color, #fff); border: 1px solid var(--divider-color, #e1e6ec); border-radius: 8px; }
        .temperature { font-size: 42px; font-variant-numeric: tabular-nums; margin: 16px 0; }
        dl { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); gap: 12px; margin: 0; }
        dt { color: var(--secondary-text-color, #657588); }
        dd { margin: 0; text-align: right; overflow-wrap: anywhere; }
        .notice { margin: 0 0 16px; padding: 10px 12px; border-radius: 10px; background: var(--secondary-background-color, #edf3f8); }
        .controls { margin-top: 18px; }
        .control-row { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; margin: 10px 0; }
        .controls input { width: 100px; min-height: 44px; font: inherit; padding: 8px; color: var(--primary-text-color, #253549); background: var(--card-background-color, #fff); border: 1px solid var(--divider-color, #e1e6ec); border-radius: 8px; }
        .controls button { border: 1px solid var(--divider-color, #e1e6ec); }
        .controls button[aria-pressed="true"] { background: var(--primary-color, #03a9f4); color: var(--text-primary-color, #fff); }
        button:disabled, input:disabled { opacity: .5; cursor: default; }
        .command-message { margin-top: 12px; }
        .overview, .details { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: var(--panel-space); }
        .box { min-width: 0; padding: 22px; background: var(--card-background-color, #fff); border: 1px solid var(--divider-color, #e1e6ec); border-radius: var(--panel-radius); box-shadow: 0 2px 8px rgb(0 0 0 / 3%); }
        /* Stack live predictions above learning beside the thermostat. Related: panel.en.js, test_sensor_frontend.cjs. */
        @media (min-width:701px) { .overview > :first-child { grid-row:span 2; } }
        .overview .status-section { padding-block:14px 18px; }
        .overview .status-section h2 { display:flex; align-items:center; justify-content:space-between; gap:6px; margin-bottom:6px; }
        .status-section h2 button { color:var(--primary-color,#0288d1); font-size:13px; padding:0 4px; }
        .status-section .phase { display:grid; grid-template-columns:auto minmax(0,1fr); align-items:center; gap:6px 12px; padding:10px 12px; background:var(--secondary-background-color,#edf3f8); border-radius:10px; }
        .phase small { color:var(--secondary-text-color,#657588); }
        .phase strong { text-align:right; font-size:14px; overflow-wrap:anywhere; }
        .status-section h3 { margin:14px 0 10px; font-size:14px; }
        .status-section dl { grid-template-columns:minmax(0,1fr) minmax(0,1fr); gap:8px 12px; font-size:14px; font-variant-numeric:tabular-nums; }
        .status-section .accepted-counts { grid-template-columns:repeat(2,minmax(0,1fr) auto); }
        .accepted-counts dd { font-weight:600; }
        @media (min-width:841px), (min-width:431px) and (max-width:700px) {
          .accepted-counts dd:nth-child(4n+2) { padding-right:16px; border-right:1px solid var(--divider-color,#e1e6ec); }
        }
        @media (max-width:430px), (min-width:701px) and (max-width:840px) {
          .status-section .accepted-counts { grid-template-columns:minmax(0,1fr) auto; }
        }
        .status-section dt { word-break:keep-all; overflow-wrap:anywhere; }
        .overview .dial-settings summary { flex-wrap:wrap; }
        .status-section dd { overflow-wrap:anywhere; }
        .dashboard-charts > .graph { grid-column:1/-1; }
        .graph .graph-detail { position:absolute; width:1px; height:1px; min-height:0; margin:0; overflow:hidden; clip-path:inset(50%); }
        .history-chart .plot-tip { position:absolute; z-index:1; pointer-events:none; top:42px; max-width:90%; box-sizing:border-box; white-space:pre-line; padding:10px 14px; font-size:13px; line-height:1.6; border-radius:10px; background:var(--card-background-color,#fff); box-shadow:0 2px 12px #0003; }
        .history-chart .plot-label { paint-order:stroke; stroke:var(--card-background-color,#fff); stroke-width:4px; stroke-linejoin:round; font-weight:600; }
        .empty { display: grid; place-items: center; min-height: 150px; text-align: center; }
        /* Shared card palette and heading icons. Related: test_sensor_frontend.cjs, test_learning_frontend.cjs. */
        #dashboard .overview > :first-child, #prediction :is([data-direction=on],.v19), #learning [data-kind=WARM_HEATING] {
          --accent:#ef803a;
          --symbol:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='1.8' stroke-linejoin='round' stroke-linecap='round'%3E%3Cpath d='M12 2C14 7 9 8 16 13Q18 11 18 8C25 19 14 25 7 20Q1 16 7 8L8 12Q12 9 12 2ZM12 14Q6 21 12 22Q18 21 12 14Z'/%3E%3C/svg%3E");
        }
        #dashboard .overview > :nth-child(2), #prediction :is(.prediction-summary,[data-direction=off]), #learning [data-kind=PREDICTIVE_WARM_HEATING] {
          --accent:#8964e9;
          --symbol:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='1.8' stroke-linejoin='round' stroke-linecap='round'%3E%3Cpath d='M3 19L10 12L14 16L21 9M15 9H21V15M7 2Q7 6 3 6Q7 6 7 10Q7 6 11 6Q7 6 7 2Z'/%3E%3C/svg%3E");
        }
        #dashboard .overview > :nth-child(3), #prediction .prediction-accuracy, #learning :is(.analysis-curves,.analysis-detail) {
          --accent:#0da88c;
          --symbol:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='1.8' stroke-linejoin='round' stroke-linecap='round'%3E%3Cpath d='M2 6L12 2L22 6L12 10ZM2 12L12 16L22 12M2 18L12 22L22 18'/%3E%3C/svg%3E");
        }
        #dashboard .graph, #prediction .common-on, #prediction .common-cooling, #learning [data-kind=COOLING] {
          --accent:#348be5;
          --symbol:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='1.8' stroke-linejoin='round' stroke-linecap='round'%3E%3Cpath d='M2 13H6L10 4L14 20L18 11H22'/%3E%3C/svg%3E");
        }
        #dashboard .dashboard-charts > :nth-child(2), #prediction .prediction-comparison {
          --accent:#e57948;
          --symbol:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='1.8' stroke-linejoin='round' stroke-linecap='round'%3E%3Cpath d='M21 13A9 9 0 1 1 3 13A9 9 0 1 1 21 13ZM12 8V13L15 15M9 1H15M19 6L21 4'/%3E%3C/svg%3E");
        }
        #dashboard .dashboard-charts > :nth-child(3), #learning .analysis-records {
          --accent:#6974de;
          --symbol:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='1.8' stroke-linejoin='round' stroke-linecap='round'%3E%3Cpath d='M3 12H21M7 8V2M4 5L7 2L10 5M17 16V22M14 19L17 22L20 19'/%3E%3C/svg%3E");
        }
        :is(#dashboard,#prediction,#learning,#settings) :is(article.box,.analysis-stat) {
          --surface:var(--card-background-color,#fff);
          --ink:var(--primary-text-color,#253549);
          --tint:color-mix(in srgb,var(--accent) 12%,var(--surface));
          position:relative; isolation:isolate; border-radius:20px;
          border-color:color-mix(in srgb,var(--accent) 22%,var(--surface));
          background-image:radial-gradient(ellipse 94% 260px at 100% 0%,var(--tint),transparent),
            linear-gradient(155deg,color-mix(in srgb,var(--accent) 5%,transparent),transparent 62%);
          box-shadow:0 5px 18px rgb(28 44 76 / 5%);
        }
        /* Keep dark cards neutral and concentrate color in labels. Related: test_sensor_frontend.cjs. */
        :is(#dashboard,#prediction,#learning,#settings).dark { color-scheme:dark; }
        #dashboard.dark .overview > :first-child, #prediction.dark :is([data-direction=on],.v19), #learning.dark [data-kind=WARM_HEATING] { --accent:#ffb37a; }
        #dashboard.dark .overview > :nth-child(2), #prediction.dark :is(.prediction-summary,[data-direction=off]), #learning.dark [data-kind=PREDICTIVE_WARM_HEATING] { --accent:#afa4ff; }
        #dashboard.dark .overview > :nth-child(3), #prediction.dark .prediction-accuracy, #learning.dark :is(.analysis-curves,.analysis-detail) { --accent:#5cdaca; }
        :is(#dashboard,#prediction,#learning,#settings).dark :is(article.box,.analysis-stat) {
          --surface:color-mix(in srgb,var(--card-background-color,#202020) 58%,#1c2a40);
          --ink:var(--primary-text-color,#edf3fa);
          --divider-color:color-mix(in srgb,var(--surface) 85%,var(--ink));
          --secondary-text-color:color-mix(in srgb,var(--ink) 73%,var(--surface));
          background:linear-gradient(125deg,color-mix(in srgb,var(--accent) 5%,var(--surface)),var(--surface) 68%);
          border-color:var(--divider-color);
          box-shadow:0 5px 16px #0002;
        }
        :is(#dashboard,#prediction,#learning,#settings).dark .phase, :is(#dashboard,#prediction,#learning,#settings).dark select, :is(#dashboard,#prediction,#learning,#settings).dark input[type=number] {
          background:color-mix(in srgb,var(--surface) 76%,#080f1b);
          border-color:var(--divider-color);
        }
        #dashboard.dark h2 button { background:var(--tint); color:var(--accent); }
        #dashboard.dark h2 button:hover { background:color-mix(in srgb,var(--accent) 22%,var(--surface)); }
        #dashboard.dark .arc-track { stroke:var(--divider-color); }
        #dashboard.dark .heating .arc-value, #dashboard.dark .heating .arc-handle { stroke:var(--accent); }
        :is(#dashboard,#prediction,#learning,#settings) :is(article.box > h2,article.box > :is(.graph-heading,.learning-heading) > h2) { display:flex; align-items:center; justify-content:flex-start; gap:10px; font-size:17px; }
        :is(#dashboard,#prediction,#learning,#settings) :is(article.box > h2,article.box > :is(.graph-heading,.learning-heading) > h2)::before {
          content:""; flex:none; width:36px; height:36px; border-radius:12px;
          background:var(--tint);
        }
        :is(#dashboard,#prediction,#learning,#settings) :is(article.box > h2,article.box > :is(.graph-heading,.learning-heading) > h2)::after {
          content:""; position:absolute; width:36px; height:36px;
          mask:var(--symbol) center/22px no-repeat;
          background:color-mix(in srgb,var(--accent) 82%,var(--ink));
        }
        #dashboard h2 button {
          margin-inline-start:auto; padding:0 10px; border-radius:12px;
          background:var(--surface); color:color-mix(in srgb,var(--accent) 50%,var(--ink));
        }
        #dashboard .phase { background:color-mix(in srgb,var(--surface) 75%,transparent); border:1px solid var(--tint); margin-top:12px; }
        #dashboard .phase strong, #dashboard .accepted-counts dd { color:color-mix(in srgb,var(--accent) 47%,var(--ink)); }
        #dashboard .dial-adjust button { background:var(--tint); border:0; color:var(--ink); }
        #dashboard .dial-target { letter-spacing:-.035em; }
        #dashboard .dial-selectors select { border-radius:12px; }
        #dashboard .accepted-counts dt::before { content:""; display:inline-block; width:7px; height:7px; margin-inline-end:7px; border-radius:50%; background:var(--dot,#ef803a); }
        #dashboard .accepted-counts dt:nth-of-type(2) { --dot:#8964e9; }
        #dashboard .accepted-counts dt:nth-of-type(3) { --dot:#348be5; }
        #dashboard .accepted-counts dt:nth-of-type(4) { --dot:#eab32e; }
        #dashboard .accepted-counts dt:nth-of-type(5) { --dot:#ef7769; }
        /* Keep status and selection cues distinct from decorative accents. Related: panel.en.js. */
        #learning [data-kind=NATURAL_COOLING] { --accent:#129dad; }
        #learning [data-kind=SOLAR_GAIN] { --accent:#eab32e; }
        #learning [data-kind=SUNRISE_HEATING] { --accent:#ef7769; }
        :is(#prediction,#learning) :is(article.box,.analysis-stat) {
          --label:color-mix(in srgb,var(--accent) 46%,var(--ink));
        }
        :is(#prediction,#learning) article.box > :is(.graph-heading,.learning-heading) > h2 { flex-wrap:wrap; }
        #prediction .decision-card li::before, #prediction .graph-heading button, #learning .analysis-badge {
          background:var(--tint); color:var(--label); font-weight:600;
        }
        #prediction :is(summary,.decision-card li.equation strong,.prediction-summary dd,.prediction-accuracy > dl dd) { color:var(--label); }
        #prediction .decision-result { background:color-mix(in srgb,var(--surface) 80%,transparent); }
        #prediction.dark .decision-result { background:color-mix(in srgb,var(--surface) 76%,#080f1b); }
        #learning .analysis-stat strong { color:var(--label); font-size:16px; font-variant-numeric:tabular-nums; }
        #learning .analysis-summary .analysis-stat:is(:hover,[aria-pressed=true]) { border-color:var(--accent); background-color:var(--tint); }
        #learning .analysis-summary .analysis-stat[aria-pressed=true] { box-shadow:inset 0 0 0 1px var(--accent); }
        #learning .analysis-stat[aria-pressed=true] b::before { color:var(--label); }
        #learning .analysis-record[aria-pressed=true] { border-color:var(--accent); background:var(--tint); }
        #learning .analysis-timeline div { border-color:var(--accent); }
        #learning .learning-metrics progress::-webkit-progress-value { background:var(--accent); }
        #learning .learning-metrics progress { accent-color:var(--accent); }
        @media (max-width:440px) {
          :is(#learning,#prediction) article.box { padding:15px; }
        }
        @media (hover:hover) and (prefers-reduced-motion:no-preference) {
          :is(#dashboard,#prediction,#learning,#settings) article.box { transition:box-shadow .2s,border-color .2s; }
          :is(#dashboard,#prediction,#learning,#settings) article.box:hover { border-color:color-mix(in srgb,var(--accent) 45%,var(--surface)); box-shadow:0 7px 22px rgb(28 44 76 / 9%); }
          #dashboard h2 button:hover { background:var(--tint); }
        }
        @media(max-width:440px) {
          #dashboard .box { padding:15px; }
          :is(#dashboard,#prediction,#learning,#settings) :is(article.box > h2,article.box > :is(.graph-heading,.learning-heading) > h2) { font-size:15px; gap:6px; }
          #dashboard h2 button { padding:0 6px; font-size:12px; }
        }
        /* Dashboard chart layout. Related file: frontend/panel.js (dashboard markup). */
        .dashboard-charts { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: var(--panel-space); margin: var(--panel-space) 0; }
        .dashboard-charts > .box { min-width: 0; }
        .cycle-chart svg { display: block; width: 100%; }
        .cycle-chart text { fill: var(--secondary-text-color, #657588); font-size: 12px; }
        .cycle-chart .grid { stroke: var(--divider-color, #e1e6ec); }
        /* Match runtime strokes and markers to heating. Related: test_cycle_frontend.cjs. */
        #dashboard [data-cycle-chart="duration"] { --primary-color:#cf600d; }
        #dashboard.dark [data-cycle-chart="duration"] { --primary-color:#ffb37a; }
        .cycle-chart .series { fill: none; stroke: var(--primary-color, #03a9f4); stroke-width: 2; }
        .cycle-chart circle { fill: var(--primary-color, #03a9f4); }
        .cycle-chart .series-setpoint { stroke: var(--warning-color, #b45f06); stroke-dasharray: 5 3; }
        .cycle-chart .point-setpoint { fill: var(--warning-color, #b45f06); }
        .cycle-legend { display: flex; flex-wrap: wrap; gap: 4px 16px; }
        .cycle-legend span::before { content: ""; display: inline-block; width: 18px; margin-inline-end: 6px; vertical-align: middle; border-top: 2px solid var(--primary-color, #03a9f4); }
        .cycle-legend span:last-child::before { border-top: 2px dashed var(--warning-color, #b45f06); }
        /* Reveal the point value within the SVG. Related: drawDashboardCycleCharts in panel.js. */
        .cycle-chart .point-hit { fill: transparent; }
        .cycle-chart .point-value { visibility: hidden; pointer-events: none; paint-order: stroke; stroke: var(--card-background-color, #fff); stroke-width: 4px; stroke-linejoin: round; fill: var(--primary-text-color, #253549); font-weight: 700; }
        .cycle-chart .cycle-point:hover .point-value, .cycle-chart .cycle-point:focus .point-value { visibility: visible; }
        @media (max-width: 700px) { .dashboard-charts { grid-template-columns: minmax(0, 1fr); } }
        .graph .empty { min-height: 230px; }
        .graph-heading, .graph-legend { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
        .graph-legend { justify-content: flex-start; margin-top: 10px; font-size: 12px; color: var(--secondary-text-color, #657588); }
        .graph-legend span { display: inline-flex; align-items: center; gap: 6px; }
        .swatch { width: 20px; height: 3px; background: var(--primary-color, #03a9f4); }
        .swatch.target { background: transparent; border-top: 2px dashed var(--primary-text-color, #253549); }
        .swatch.heater { height: 9px; background: var(--warning-color, #ed8a3b); opacity: .5; }
        .swatch.forecast { background: transparent; border-top: 2px dashed var(--warning-color, #ed8a3b); }
        .swatch.learned { background: transparent; border-top: 2px dotted var(--info-color, #039be5); }
        .history-chart { position: relative; min-width: 0; }
        .history-chart svg { display: block; width: 100%; height: 285px; touch-action: pan-y; }
        .history-chart svg text { font-size: 12px; fill: var(--secondary-text-color, #657588); }
        .history-chart .grid { stroke: var(--divider-color, #e1e6ec); stroke-width: 1; }
        .history-chart .actual { stroke: var(--primary-color, #03a9f4); stroke-width: 2.5; fill: none; }
        .history-chart .target { stroke: var(--primary-text-color, #253549); stroke-width: 1.5; stroke-dasharray: 5 4; fill: none; }
        .graph-detail { min-height: 42px; margin-top: 8px; font-variant-numeric: tabular-nums; }
        .cycle-actual { font-size: 28px; font-variant-numeric: tabular-nums; margin: 8px 0 16px; }
        .cycle-times { font-size: 12px; gap: 6px; margin-bottom: 16px; }
        .cycle-table { width: 100%; border-collapse: collapse; table-layout: fixed; font-size: 12px; }
        .cycle-table th, .cycle-table td { padding: 8px 3px; text-align: right; border-bottom: 1px solid var(--divider-color, #e1e6ec); overflow-wrap: anywhere; font-variant-numeric: tabular-nums; }
        .cycle-table th:first-child, .cycle-table td:first-child { text-align: left; }
        .cycle-note { font-size: 12px; margin-top: 12px; }
        .learning-heading { display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; }
        .learning-heading select { min-width: 0; }
        .thermostat { max-width: 440px; margin: 0 auto; }
        .temperature-dial { position: relative; width: min(100%, 320px); margin: 12px auto 0; }
        .temperature-arc { display:block; width:100%; height:auto; }
        .arc-track,.arc-value { fill:none; stroke-width:18; stroke-linecap:round; }
        .arc-track { stroke:var(--divider-color, #ddd); }
        .arc-value { stroke:var(--primary-color, #03a9f4); }
        .heating .arc-value,.heating .arc-handle { stroke:var(--state-climate-heat-color, #ff9800); }
        .arc-handle { fill:var(--card-background-color, #fff); stroke:var(--primary-color, #03a9f4); stroke-width:6; }
        .arc-hit { fill:transparent; }
        .dial-center { position:absolute; top:25%; left:18%; right:18%; text-align:center; pointer-events:none; }
        .target-label { font-size:13px; color:var(--secondary-text-color); }
        .dial-target { display:block; font-size:44px; color:var(--primary-text-color); font-variant-numeric:tabular-nums; }
        .dial-current { font-size:14px; color:var(--secondary-text-color); }
        .dial-adjust { justify-content:center; gap:28px; margin-top:12px; pointer-events:auto; }
        .dial-adjust button { border-radius:50%; width:44px; padding:0; background:var(--secondary-background-color); font-size:24px; }
        .dial-apply,.dial-modes,.dial-presets { justify-content:center; }
        .dial-status { text-align:center; margin:8px 0 14px; }
        .dial-selectors { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:12px; margin:14px 0 10px; }
        .dial-selectors label { min-width:0; display:grid; gap:6px; color:var(--secondary-text-color,#657588); font-size:12px; }
        .dial-selectors select { width:100%; }
        .thermostat .command-message { margin-top:16px; }
        .dial-settings { border-top:1px solid var(--divider-color); margin-top:16px; padding-top:16px; }
        .dial-settings summary { display:flex; align-items:baseline; gap:8px; cursor:pointer; min-height:32px; list-style:none; }
        .dial-settings summary::-webkit-details-marker { display:none; }
        .dial-settings-title::before { content:"" / ""; display:inline-block; width:.65em; height:.55em; background:currentColor; clip-path:polygon(0 0,100% 0,50% 100%); }
        .dial-settings-title::before { margin-inline-end:6px; }
        .dial-settings:not([open]) .dial-settings-title::before { transform:rotate(-90deg); }
        .dial-setting-grid { display:grid; grid-template-columns:minmax(0,1fr); gap:12px; }
        .dial-setting-grid .control-row { display:grid; grid-template-columns:minmax(0,1fr); gap:5px; margin:8px 0; }
        .dial-setting-grid label { color:var(--secondary-text-color,#657588); font-size:12px; }
        /* Present the existing prediction switch as a keyboard-accessible toggle; related: renderControls. */
        .dial-setting-grid label { display:flex; align-items:center; gap:12px; cursor:pointer; }
        /* Two controls per row, including narrow screens. Related: switch.py, panel.en.js. */
        .prediction-setting-row { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:4px 10px; }
        .prediction-setting-row label { min-height:44px; gap:4px; justify-content:space-between; white-space:nowrap; }
        .prediction-saving-row { border-top:1px solid var(--divider-color,#d9e0e7); padding-top:8px; }
        .prediction-mode-control select { width:auto; flex:1; min-width:0; max-width:110px; }
        .dial-settings-title { flex:none; }
        .sunrise-settings { border-top:1px solid var(--divider-color,#d9e0e7); padding-top:6px; }
        .sunrise-status { color:var(--secondary-text-color,#657588); font-size:12px; }
        .sunrise-status[data-active="true"] { color:var(--primary-text-color,#152536); font-weight:600; }
        .sunrise-times { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,224px),1fr)); gap:8px; }
        .sunrise-time-row { display:flex; align-items:center; gap:6px; }
        .sunrise-time-row label { display:grid; grid-template-columns:auto minmax(0,1fr); flex:1; gap:4px; min-width:0; }
        .sunrise-time-row button { box-sizing:border-box; flex:0 0 56px; height:44px; padding-inline:0; white-space:nowrap; }
        .sunrise-times input { box-sizing:border-box; width:100%; min-width:0; height:44px; }
        .controls input[data-selector] { appearance:none; position:relative; flex:none; width:48px; height:28px; min-height:28px; padding:0; border:0; border-radius:14px; background:var(--disabled-text-color,#9e9e9e); cursor:pointer; }
        .controls input[data-selector]::after { content:""; position:absolute; top:3px; left:3px; width:22px; height:22px; border-radius:50%; background:#fff; transition:transform .16s ease; }
        .controls input[data-selector]:checked { background:var(--primary-color,#03a9f4); }
        .controls input[data-selector]:checked::after { transform:translateX(20px); }
        .controls input[data-selector]:focus-visible { outline:2px solid var(--primary-color,#03a9f4); outline-offset:3px; }
        .dial-setting-grid select { width:100%; min-width:0; padding-inline:8px; }
        .learning-chart { min-width: 0; }
        .outdoor-cooling { max-width: 100%; overflow-x: auto; }
        .learning-chart svg { display: block; width: 100%; height: 260px; touch-action: pan-y; }
        .learning-chart svg text { font-size: 12px; fill: var(--secondary-text-color, #657588); }
        .learning-chart .grid { stroke: var(--divider-color, #e1e6ec); stroke-width: 1; }
        .learning-chart .current { stroke: var(--primary-color, #03a9f4); stroke-width: 2; fill: none; }
        .learning-chart .long_term { stroke: var(--primary-text-color, #253549); stroke-width: 2; stroke-dasharray: 5 4; fill: none; }
        .learning-metrics { margin: 12px 0; font-size: 12px; }
        .learning-detail { font-size: 12px; margin-top: 12px; min-height: 40px; }
        /* Cycle-first analysis with responsive evidence tables; related: curve_api.py, curve_storage.py. */
        .analysis-intro { display:flex; align-items:flex-start; justify-content:flex-end; gap:14px; margin-bottom:20px; }
        .analysis-intro>div:last-child { display:grid; justify-items:end; gap:4px; }
        .analysis-intro>div:last-child p { font-size:12px; text-align:right; }
        .analysis-intro button { border:1px solid var(--divider-color,#e1e6ec); color:var(--primary-text-color,#253549); }
        .learning-action-row { display:flex; gap:8px; }
        .learning-action-row button { flex:none; white-space:nowrap; }
        .learning-download-status:empty, .learning-reset-status:empty { display:none; }
        .room-actions button.learning-reset, .learning-reset-confirm { color:var(--error-color,#b3261e); }
        .learning-reset-dialog { box-sizing:border-box; width:min(420px,calc(100% - 32px)); padding:22px; border:1px solid var(--divider-color,#e1e6ec); border-radius:var(--panel-radius); background:var(--card-background-color,#fff); color:var(--primary-text-color,#253549); }
        .learning-reset-dialog::backdrop { background:rgb(0 0 0 / 40%); }
        .learning-reset-dialog h2 { margin-top:0; overflow-wrap:anywhere; }
        .learning-reset-dialog form { display:flex; justify-content:flex-end; flex-wrap:wrap; gap:8px; }
        /* Link model selection and evidence across panel widths. Related: curve_api.py. */
        /* Keep the cooling pair together across breakpoints. Related: test_learning_frontend.cjs. */
        .analysis-summary { display:grid; grid-template-columns:repeat(6,minmax(0,1fr)); gap:10px; }
        @media (min-width:901px) and (max-width:1100px) { #learning .analysis-stat { padding-inline:9px; font-size:13px; } }
        .natural-pages { display:flex; align-items:center; justify-content:space-between; gap:8px; margin-top:12px; }
        .natural-pages:empty { display:none; }
        #learning.natural-view .analysis-curves > :not(.learning-heading,.learning-chart,.learning-notice),
        #learning.natural-view .analysis-records > :is(.analysis-filters,.cycle-note,.cycle-retention) { display:none; }
        .analysis-stat { min-width:0; white-space:normal; text-align:left; color:var(--primary-text-color); padding:14px; border:1px solid var(--divider-color,#e1e6ec); border-radius:var(--panel-radius); background:var(--card-background-color,#fff); }
        .analysis-stat[aria-pressed=true] { border-color:var(--primary-color,#03a9f4); box-shadow:inset 0 0 0 1px var(--primary-color,#03a9f4); }
        .analysis-stat[aria-pressed=true] b::before { content:"✓ "; color:var(--primary-color,#03a9f4); }
        .analysis-stat strong,.analysis-stat span { display:block; margin-top:6px; }
        .analysis-stat span { font-size:12px; color:var(--secondary-text-color); }
        .learning-metrics progress { appearance:none; display:block; margin-top:5px; width:100%; height:8px; accent-color:var(--primary-color,#03a9f4); }
        .analysis-workspace.empty { grid-template-columns:minmax(0,1fr); place-items:stretch; text-align:start; }
        .analysis-workspace.empty .analysis-filters { max-width:360px; }
        .learning-metrics progress::-webkit-progress-bar { background:var(--divider-color,#e1e6ec); border-radius:4px; }
        .learning-metrics progress::-webkit-progress-value { background:var(--primary-color,#03a9f4); border-radius:4px; }
        .analysis-workspace { display:grid; grid-template-columns:minmax(260px, .8fr) minmax(0,1.7fr); gap:var(--panel-space); align-items:start; }
        .analysis-filters { display:flex; flex-wrap:wrap; gap:8px; margin-bottom:12px; }
        .analysis-filters label { flex:1 1 110px; font-size:12px; color:var(--secondary-text-color); }
        .analysis-filters select { display:block; width:100%; margin-top:4px; }
        .analysis-list { max-height:680px; overflow:auto; margin-top:12px; display:grid; gap:8px; }
        .analysis-record { width:100%; text-align:left; border:1px solid var(--divider-color,#e1e6ec); padding:12px; color:var(--primary-text-color); }
        .analysis-record[aria-pressed=true] { border-color:var(--primary-color,#03a9f4); background:var(--secondary-background-color,#edf3f8); }
        .analysis-record span { display:block; font-size:12px; margin-top:5px; overflow-wrap:anywhere; }
        .analysis-badge { border-radius:6px; padding:3px 8px; font-size:12px; background:var(--secondary-background-color,#edf3f8); }
        .analysis-verdict { margin:14px 0; padding:12px; border:1px solid var(--divider-color,#e1e6ec); border-radius:8px; overflow-wrap:anywhere; }
        .analysis-timeline { display:grid; grid-template-columns:repeat(4,minmax(0,1fr)); gap:8px; margin:16px 0; }
        .analysis-timeline div { border-top:3px solid var(--primary-color,#03a9f4); padding-top:8px; }
        .analysis-timeline dt { font-size:12px; }
        .analysis-timeline dd { text-align:left; font-size:12px; margin-top:6px; }
        .analysis-evidence { font-size:13px; margin:16px 0; }
        .analysis-subheading { font-size:14px; margin:24px 0 10px; }
        .analysis-table-wrap { max-width:100%; overflow:auto; }
        .analysis-table { width:100%; border-collapse:collapse; font-size:12px; color:var(--primary-text-color,#253549); }
        .analysis-table th,.analysis-table td { padding:11px 8px; text-align:left; border-bottom:1px solid var(--divider-color,#e1e6ec); overflow-wrap:anywhere; }
        .analysis-table th { color:var(--secondary-text-color); font-weight:500; }
        /* Keep solar sample values readable with local scrolling; related: solar_observation.py. */
        .solar-weather-samples .analysis-table { min-width:1000px; }
        .solar-weather-samples th,.solar-weather-samples td { white-space:nowrap; }
        .analysis-detail { min-width:0; }
        .analysis-bucket-chart svg { display:block; width:100%; height:200px; }
        .analysis-bucket-chart text { font-size:11px; fill:var(--secondary-text-color,#657588); }
        .analysis-bucket-chart .grid { stroke:var(--divider-color,#e1e6ec); }
        .analysis-bucket-chart .actual { stroke:var(--primary-color,#03a9f4); stroke-width:2; fill:none; }
        .analysis-curves { margin:20px 0; }
        /* Learning results and cycle evidence. Related: test_learning_frontend.cjs. */
        #learning { display:grid; gap:var(--panel-space); }
        #learning > .analysis-intro, #learning > .analysis-summary, #learning > .analysis-curves { margin:0; }
        #learning details>summary { cursor:pointer; padding:12px 0; min-height:44px; }
        .analysis-technical { border-top:1px solid var(--divider-color,#e1e6ec); margin-top:12px; }
        .analysis-technical .analysis-subheading { margin-top:12px; }
        .analysis-model-state { margin-top:12px; }
        /* Cycle learning summary. Related: curve_storage.py. */
        .learning-impact { display:grid; gap:5px; padding:12px; margin:10px 0; background:var(--tint); border-inline-start:3px solid var(--accent); border-radius:8px; overflow-wrap:anywhere; }
        /* Keep OFF conditions readable on narrow panels. Related: curve_memory.py. */
        .off-condition { margin:8px 0; padding:12px; background:var(--tint); border-radius:10px; line-height:1.6; overflow-wrap:anywhere; }
        .off-condition summary { cursor:pointer; }
        .off-condition summary strong { display:block; margin-top:4px; }
        .off-condition ul { margin:4px 0; padding-inline-start:20px; }
        @media (max-width:900px) { .analysis-detail.inline-detail { margin:0; box-shadow:none; border:0; padding:12px 0; } #learning .analysis-list { max-height:none; overflow:visible; } }
        @media (max-width:900px) { .analysis-summary { grid-template-columns:repeat(2,minmax(0,1fr)); } .analysis-workspace { grid-template-columns:1fr; } .analysis-list { max-height:320px; } }
        @media (max-width:500px) { .analysis-intro { flex-direction:column; } .analysis-intro>div:last-child { justify-items:start; } .analysis-intro>div:last-child p { text-align:left; } }
        @media (max-width:400px) { .analysis-timeline { grid-template-columns:repeat(2,minmax(0,1fr)); } .analysis-workspace>.box { padding:14px; } .analysis-summary { gap:8px; } .analysis-stat { padding:12px; } }
        [hidden] { display: none !important; }
        .menu { display: none; }
        :host([narrow]) .menu { display: inline-flex; }
        @media (max-width: 700px) { :host { --panel-space: 12px; --panel-radius: 14px; } header { position: static; padding: 12px 16px; gap: 8px; } .brand { flex: 1; } nav { width: 100%; overflow-x: auto; flex-wrap: nowrap; } nav button { flex: 0 0 auto; padding-inline: 12px; } main { padding: 20px 16px 28px; } .overview, .details { grid-template-columns: 1fr; } .box { padding: 18px; } }
      </style>
      <header>
        <button class="menu" aria-label="Home Assistant 사이드바 열기">☰</button>
        <span class="brand">Adaptive Floor Heating</span>
        <nav role="tablist" aria-label="바닥난방 메뉴">
          <button id="tab-dashboard" role="tab" data-tab="dashboard" aria-controls="dashboard" aria-selected="true">대시보드</button>
          <button id="tab-prediction" role="tab" data-tab="prediction" aria-controls="prediction" aria-selected="false" tabindex="-1">예측 분석</button>
          <button id="tab-learning" role="tab" data-tab="learning" aria-controls="learning" aria-selected="false" tabindex="-1">학습 분석</button>
          <button id="tab-settings" role="tab" data-tab="settings" aria-controls="settings" aria-selected="false" tabindex="-1">설정</button>
        </nav>
      </header>
      <main>
        <div class="room-row"><label for="room" title="방 / 통합"><svg aria-hidden="true" width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round"><path d="M3 10L12 3L21 10V21H15V14H9V21H3Z"/></svg></label><select id="room" aria-label="방 / 통합 선택" disabled></select></div>
        <p class="notice" role="status">항목을 불러오는 중입니다.</p>
        <section id="dashboard" role="tabpanel" aria-labelledby="tab-dashboard">
          <div class="overview">
            <article class="box"><h2>운전 제어</h2></article>
            <article class="box status-section"><h2>예측 상태<button data-analysis="prediction">예측 분석 ↗</button></h2>
              <div class="phase">
                <small>현재 예측 상태</small><strong class="forecast-status">—</strong>
                <small>현재 진행 단계</small><strong class="forecast-phase">—</strong>
              </div>
              <h3 class="forecast-heading">예측 계산 내역</h3><dl class="forecast-values"></dl>
            </article>
            <article class="box status-section"><h2>학습 상태<button data-analysis="learning">학습 분석 ↗</button></h2>
              <div class="phase"><small>현재 진행 단계</small><strong data-value="learning">—</strong></div>
              <h3>누적 학습 기록</h3><dl class="accepted-counts"></dl>
            </article>
          </div>
          <div class="dashboard-charts">
            <article class="box graph"><h2>온도와 난방 운전</h2><div class="empty"><p>온도 이력이 연결되면 그래프가 표시됩니다.</p></div></article>
            <article class="box"><h2>실제 보일러 가동시간</h2><p>최근 난방 종료 20회</p><div class="cycle-chart" data-cycle-chart="duration" aria-live="polite"></div></article>
            <article class="box"><h2>온도 오차</h2><p class="cycle-legend"><span>실측 최고 온도 − 예측 최고 온도</span><span>(설정온도 + 정지 편차) − 실측 최고 온도</span></p><div class="cycle-chart" data-cycle-chart="difference" aria-live="polite"></div></article>
          </div>
        </section>
        <section id="prediction" role="tabpanel" aria-labelledby="tab-prediction" hidden>
          <article class="box prediction-summary">
            <h2>현재 운전 상태</h2>
            <dl><dt>예측 상태</dt><dd data-prediction="status">—</dd><dt>현재 진행 단계</dt><dd data-prediction="observation">—</dd>
              <dt>제어 상태</dt><dd class="decision-control">—</dd></dl>
            <button class="prediction-download">예측 진단 JSON 다운로드</button><p class="prediction-download-status" role="status"></p>
          </article>
          <div class="decision-grid">
            <article class="box decision-card" data-direction="on">
              <h2>예측 ON · 난방 시작</h2><p class="decision-result"></p>
              <ol></ol><p class="decision-command"></p>
              <details><summary>시작 판단 근거</summary>
                <dl><dt>예측 ON 설정</dt><dd data-prediction="mode"></dd></dl>
                <p data-prediction="start-evidence"></p>
              </details>
            </article>
            <article class="box decision-card" data-direction="off">
              <h2>예측 OFF · 난방 종료</h2><p class="decision-result"></p>
              <ol></ol><p class="decision-command"></p>
              <details><summary>종료 판단 근거</summary>
                <dl><dt data-prediction-label="off-model">이번 난방의 OFF 모델</dt><dd data-prediction="active-off-model"></dd><dt>정지 판단</dt><dd data-prediction="off-decision"></dd></dl>
                <div class="prediction-highlight"><span data-prediction-label="live-runtime"></span><strong data-prediction="live-runtime"></strong></div>
                <div class="prediction-highlight"><span>예상 최고 온도</span><strong data-prediction="live-peak"></strong></div>
                <div class="prediction-highlight runtime-peak" hidden><span>가동시간 예측 (보조)</span><strong data-prediction="runtime-peak"></strong></div>
                <div class="prediction-highlight"><span>현재 예정 종료</span><strong data-prediction="planned-end"></strong></div>
                <p class="prediction-explanation" role="status"></p>
              </details>
              <details class="runtime-details"><summary>가동시간 계산 근거</summary><dl data-runtime-details></dl></details>
              <details class="peak-details"><summary>난방 최고점 예측 계산 방식</summary><div class="prediction-additive"></div></details>
              <details class="prediction-technical"><summary>예측 검증과 상세 정보</summary>
                <div class="prediction-models">
                  <section class="box"><h2>예측 검증</h2><dl><dt>최근 예측 비교 점수</dt><dd data-prediction="curve-confidence"></dd><dt>최근 예측 비교 횟수</dt><dd data-prediction="comparison-count"></dd><dt>최근 예측 시각</dt><dd data-prediction="curve-time"></dd></dl></section>
                  <section class="prediction-evidence"><h2>난방 예약</h2><dl></dl></section>
                </div>
                <p>가동시간 기반 예측 OFF에는 난방 시간과 정지 후 최고온도가 확인된 유효 사이클이 최소 3회 필요합니다.</p>
              </details>
            </article>
          </div>
          <article class="box common-on">
            <div class="graph-heading"><h2>공통 난방 곡선</h2><button class="learning-refresh">새로고침</button></div>
            <p class="common-notice" role="status"></p>
            <div class="common-on-content"></div>
            <dl class="common-result"></dl>
          </article>
          <article class="box common-cooling">
            <div class="graph-heading"><h2>공통 냉각 곡선</h2><button class="learning-refresh">새로고침</button></div>
            <p class="cooling-notice" role="status"></p>
            <div class="common-cooling-content"></div>
          </article>
          <article class="box prediction-accuracy"><h2>누적 예측 정확도</h2>
            <dl><dt>전체 평균 절대 오차</dt><dd data-accuracy="mae">—</dd><dt>전체 비교 횟수</dt><dd data-accuracy="count">—</dd></dl>
            <details><summary>모델별 비교 및 정지 결과</summary><dl class="model-scores"></dl><p>저장된 모든 비교 회차의 |예상 − 실제| 평균입니다. 0에 가까울수록 정확합니다. 기록 기능 추가 이후부터 누적하며, 예측값 없는 회차는 제외합니다.</p></details>
          </article>
          <article class="box v19">
            <div class="graph-heading"><h2>아침 절약 · 운전 이력</h2>
              <div class="v-tools"><input type="date" aria-label="비교 날짜"><button class="v-load">조회</button></div>
            </div>
            <p role="status" class="v-status"></p><div class="v-content"></div>
          </article>
          <article class="box prediction-comparison">
            <div class="graph-heading"><h2>이전 난방 예측 이력</h2><button class="prediction-history-refresh">새로고침</button></div>
            <p>자체 저장된 최근 난방 5회 · 오차 = 예상 − 실제</p><p class="history-retention" hidden></p>
            <p class="prediction-comparison-status" role="status"></p>
            <details class="previous-stop"><summary>직전 난방 기록</summary><div class="prediction-cycle"></div></details>
            <div class="prediction-history-rows"></div>
          </article>
        </section>
        <section id="learning" role="tabpanel" aria-labelledby="tab-learning" hidden></section>
        <section id="settings" role="tabpanel" aria-labelledby="tab-settings" hidden></section>
      </main>`;
    this.shadowRoot.querySelector(".menu").addEventListener("click", () => {
      this.dispatchEvent(new Event("hass-toggle-menu", { bubbles: true, composed: true }));
    });
    const tabs = [...this.shadowRoot.querySelectorAll("[role=tab]")];
    tabs.forEach((tab, index) => {
      tab.addEventListener("click", () => this.selectTab(tab.dataset.tab));
      tab.addEventListener("keydown", (event) => {
        let next;
        if (event.key === "ArrowRight") next = (index + 1) % tabs.length;
        if (event.key === "ArrowLeft") next = (index + tabs.length - 1) % tabs.length;
        if (event.key === "Home") next = 0;
        if (event.key === "End") next = tabs.length - 1;
        if (next === undefined) return;
        event.preventDefault();
        this.selectTab(tabs[next].dataset.tab);
        tabs[next].focus();
      });
    });
    this.selectTab(this.activeTab);
    // Keep Climate control on the dashboard; related: climate.py service handlers.
    // Keep mode and occupancy controls compact and aligned; related: climate.py service handlers.
    const makeControls = () => `<div class="controls thermostat"><div class="temperature-dial"><svg viewBox="0 0 320 280" class="temperature-arc" role="img" aria-label="목표온도 표시"><path class="arc-track" d="M62 238 A124 124 0 1 1 258 238"/><path class="arc-value" d="M62 238 A124 124 0 1 1 258 238" pathLength="100"/><circle class="arc-handle" r="14"/><circle class="arc-hit" r="24"/></svg><div class="dial-center"><div class="target-label">목표온도 <span class="target-unit"></span></div><output class="dial-target" aria-label="목표온도" aria-live="polite">—</output><div class="dial-current">현재 <span>—</span></div><div class="control-row dial-adjust"><button data-adjust="-1" aria-label="목표온도 낮추기">−</button><button data-adjust="1" aria-label="목표온도 높이기">+</button></div></div></div><p class="dial-status"></p><div class="dial-selectors"><label>운전 모드<select data-mode-selector aria-label="운전 모드"><option value="off">OFF</option><option value="heat">HEAT</option><option value="auto">AUTO</option></select></label><label>재실 프리셋<select data-preset-selector aria-label="재실 프리셋"><option value="home">재실</option><option value="away">외출</option></select></label></div><p class="command-message" role="status"></p></div>`;
    this.shadowRoot.querySelector(".overview .box").insertAdjacentHTML("beforeend", makeControls());
    // Show actual diagnostic entities and Recorder history; related: sensor.py, diagnostics.py.
    this.shadowRoot.querySelectorAll("[data-adjust]").forEach(button => button.addEventListener("click", () => {
      const attrs = this.selectedState()?.attributes || {};
      const current = Number(this.targetDraft);
      if (!Number.isFinite(current) || this.targetDraft === "") return;
      this.targetDraft = String(Math.round(Math.max(attrs.min_temp, Math.min(attrs.max_temp, current + Number(button.dataset.adjust) * this.targetStep(attrs))) * 1000) / 1000);
      this.targetDirty = true;
      this.renderState();
      this.sendCommand({command:"temperature"});
    }));
    this.shadowRoot.querySelectorAll("[data-mode-selector]").forEach(select => select.addEventListener("change", () => this.sendCommand({command:"mode",mode:select.value})));
    this.shadowRoot.querySelectorAll("[data-preset-selector]").forEach(select => select.addEventListener("change", () => this.sendCommand({command:"preset",preset:select.value})));
    // Use the selected entry's native controls; related: switch.py, time.py, number.py.
    this.shadowRoot.querySelectorAll(".controls").forEach((controls, index) => {
      controls.querySelector(".command-message").insertAdjacentHTML("beforebegin", `
        <div class="dial-setting-grid">
          <div class="prediction-setting-row">
            <label class="prediction-on-control" for="prediction-${index}">예측 ON <input type="checkbox" role="switch" id="prediction-${index}" data-selector="prediction_on" aria-label="예측 ON" aria-describedby="prediction-samples-${index}"></label>
            <label class="prediction-mode-control" for="prediction-mode-${index}">예측 모드 <select id="prediction-mode-${index}" data-select-option="prediction_mode" aria-label="예측 모드"><option value="comfort">쾌적</option><option value="balanced">균형</option><option value="eco">절약</option></select></label>
          </div>
          <small id="prediction-samples-${index}" data-switch-samples="prediction_on" hidden></small>
          <div class="prediction-setting-row prediction-saving-row">
            <label>아침 절약 <input type="checkbox" role="switch" data-selector="automatic_saving" aria-label="아침 절약"></label>
            <label>일출 절약 <input type="checkbox" role="switch" data-selector="sunrise_saving" aria-describedby="sunrise-samples-${index}"></label>
          </div>
          <div class="sunrise-settings" hidden>
            <div class="sunrise-status" role="status"></div>
            <small id="sunrise-samples-${index}" data-switch-samples="sunrise_saving" hidden></small>
          </div>
          <div class="sunrise-times departure-settings">
            <div class="sunrise-time-row">
              <label>출근 시각 <input type="time" step="1" data-sunrise-time="departure_time"></label>
              <button type="button" data-save-sunrise="departure_time" aria-label="출근 시각 저장">저장</button>
            </div>
            <div class="morning-result" hidden></div><p class="departure-status"></p>
          </div>
        </div><p class="start-prediction-info"></p>`);
    });
    this.shadowRoot.querySelectorAll("[data-selector]").forEach(select => select.addEventListener("change", () => {
      const option = select.checked ? "on" : "off";
      this.renderState();
      this.sendCommand({command:"select", kind:select.dataset.selector, option});
    }));
    this.shadowRoot.querySelectorAll("[data-select-option]").forEach(select => select.addEventListener("change", () => {
      const option = select.value;
      this.renderState();
      this.sendCommand({command:"select", kind:select.dataset.selectOption, option});
    }));
    this.shadowRoot.querySelectorAll("[data-sunrise-time]").forEach(input => input.addEventListener("input", () => {
      input.dataset.dirty = "true";
    }));
    this.shadowRoot.querySelectorAll("[data-save-sunrise]").forEach(button => button.addEventListener("click", () => {
      const kind = button.dataset.saveSunrise;
      const input = button.parentElement.querySelector(`[data-sunrise-time="${kind}"]`);
      this.sendCommand({command:"sunrise_time", kind, value:input.value, input});
    }));
    this.shadowRoot.querySelectorAll(".controls").forEach(controls => {
      const settings = document.createElement("details");
      settings.className = "dial-settings"; settings.open = true;
      const summary = document.createElement("summary");
      const title = document.createElement("span");
      title.className = "dial-settings-title";
      title.textContent = "운전설정";
      summary.append(title);
      settings.append(summary);
      const grid = controls.querySelector(".dial-setting-grid"), note = grid.nextElementSibling;
      grid.before(settings); settings.append(grid,note);
    });
    // History stays read-only and uses the same selected Climate; related: climate.py.
    this.shadowRoot.querySelectorAll("[data-analysis]").forEach(button => {
      button.onclick = () => {
        this.selectTab(button.dataset.analysis);
        this.shadowRoot.getElementById("tab-"+button.dataset.analysis).focus();
      };
    });
    const graphMarkup = `<div class="graph-heading"><h2>온도와 난방 운전</h2><div class="control-row"><select class="history-period" aria-label="그래프 기간"><option value="12">최근 12시간</option><option value="24">최근 24시간</option></select><button class="history-refresh">새로고침</button></div></div><p class="history-notice" role="status"></p><div class="history-chart"></div><div class="graph-legend"><span><i class="swatch"></i>실내 온도</span><span><i class="swatch target"></i>목표온도</span><span><i class="swatch heater"></i>히터 ON 확인</span></div><p class="graph-detail">그래프를 가리키거나 터치하면 해당 시각의 기록을 확인할 수 있습니다.</p>`;
    this.shadowRoot.querySelector("#dashboard .graph").innerHTML = graphMarkup;
    const v19 = this.shadowRoot.querySelector(".v19");
    v19.querySelector(".v-load").onclick = () => this.loadV19();
    v19.querySelector("input").onchange = () => this.loadV19();
    this.shadowRoot.querySelectorAll(".history-period").forEach(select => select.addEventListener("change", () => {
      this.historyHours = Number(select.value);
      this.syncHistory();
    }));
    this.shadowRoot.querySelectorAll(".history-refresh").forEach(button => button.addEventListener("click", () => this.loadHistory()));
    // Present one selected curve and its evidence. Related: curve_api.py, panel.en.js.
    const learningMarkup = `<div class="learning-heading"><h2></h2></div>
      <p class="learning-notice" role="status"></p>
      <dl class="learning-metrics">
        <dt>최근 커브 평균 신뢰도</dt><dd data-learning="current-confidence"></dd>
        <dt>표본 3개 이상 / 연속 기록 구간</dt><dd data-learning="current-coverage"></dd>
        <dt>장기 커브 평균 신뢰도</dt><dd data-learning="long-confidence"></dd>
      </dl>
      <div class="learning-chart"></div>
      <div class="graph-legend"><span><i class="swatch"></i>최근 학습</span><span><i class="swatch target"></i>장기 학습</span></div>
      <p class="learning-detail"></p>`;
    // Build a complete investigation surface; all stored text is rendered via textContent below.
    // Related: curve_api.py authenticated cycle reads and curve_storage.py schema-five evidence.
    this.shadowRoot.querySelector("#learning").innerHTML = `<div class="analysis-intro"><div><button class="learning-download">학습 데이터 JSON 다운로드</button><p class="learning-download-status" role="status"></p></div></div><div class="analysis-summary"></div><div class="analysis-workspace"><article class="box analysis-records"><div class="learning-heading"><h2>사이클 기록</h2><button class="analysis-refresh">새로고침</button></div><div class="analysis-filters"><label>학습 결과<select class="analysis-accepted"><option value="">전체</option><option value="false">제외</option><option value="true">학습 반영</option></select></label><label>조회 개수<select class="analysis-limit"><option value="30">최근 30건</option><option value="100">최근 100건</option></select></label></div><p class="analysis-notice" role="status"></p><p class="analysis-count"></p><div class="analysis-list"></div><p class="cycle-note">Heating과 Cooling은 같은 운전에서도 별도 기록입니다. 진행 중인 사이클은 종료 후 표시됩니다.</p></article><article class="box analysis-detail"><h2>사이클 상세</h2><div class="analysis-detail-body"><p>기록을 선택해 주세요.</p></div></article></div><article class="box analysis-curves">${learningMarkup}</article>`;
    // Present counts once, then model state and historical evidence; related: curve_api.py and frontend tests.
    const learningRoot=this.shadowRoot.querySelector("#learning"),curveBox=learningRoot.querySelector(".analysis-curves");
    // Reuse the cycle workspace for paged observations. Related: curve_api.py, test_natural_cooling_frontend.cjs.
    learningRoot.querySelector(".analysis-list").insertAdjacentHTML("afterend", '<div class="natural-pages"></div>');
    learningRoot.querySelector(".analysis-count").insertAdjacentHTML("afterend", '<p class="cycle-retention" hidden></p>');
    // Confirm the entry and reset scope before calling the native HA button; related: button.py.
    learningRoot.querySelector(".analysis-intro>div:last-child").insertAdjacentHTML("beforeend",
      '<button type="button" class="learning-reset" disabled>학습 리셋</button><p class="learning-reset-status" role="status"></p>');
    learningRoot.insertAdjacentHTML("beforeend", `<dialog class="learning-reset-dialog" aria-labelledby="learning-reset-title" aria-describedby="learning-reset-description">
      <h2 id="learning-reset-title">학습을 리셋할까요?</h2>
      <p id="learning-reset-description"><strong class="learning-reset-room"></strong>의 학습 모델, 사이클 이력, 실패 학습, 예측 비교와 정확도 기록을 지웁니다. 목표온도와 운전 설정은 유지됩니다.</p>
      <form method="dialog"><button value="cancel" autofocus>취소</button><button class="learning-reset-confirm" value="reset">학습 리셋 실행</button></form>
    </dialog>`);
    const resetDialog = learningRoot.querySelector(".learning-reset-dialog");
    resetDialog.addEventListener("close", () => {
      if (resetDialog.open) return;
      const request = this.learningResetConfirmation;
      this.learningResetConfirmation = null;
      if (request && resetDialog.returnValue === "reset") this.resetLearning(request);
    });
    learningRoot.querySelector(".analysis-workspace").before(curveBox);
    // Present the ON-only aggregate without changing prediction or control; related: curve_api.py.
    // Keep the regular actions together and expose retries only on query failures.
    // Related: refreshVisibleLearning, loadCycles and test_learning_frontend.cjs.
    const actions = learningRoot.querySelector(".analysis-intro>div:last-child");
    const actionRow = document.createElement("div");
    actionRow.className = "learning-action-row";
    const download = actions.querySelector(".learning-download");
    download.textContent = "JSON 다운로드";
    download.setAttribute("aria-label", "학습 데이터 JSON 다운로드");
    actionRow.append(download, actions.querySelector(".learning-reset"));
    actions.prepend(actionRow);
    const retry = learningRoot.querySelector(".analysis-refresh");
    retry.textContent = "다시 시도";
    retry.hidden = true;
    actions.append(retry);
    const modelState=document.createElement("details");modelState.className="analysis-model-state";
    modelState.innerHTML='<summary>현재 모델의 장기 학습 반영 근거</summary><div class="analysis-model-evidence"></div>';
    curveBox.append(modelState);
    modelState.querySelector("summary").insertAdjacentHTML("afterend","<p>커브 점수는 학습 근거의 안정성을 나타내며 예측 정확도가 아닙니다.</p>");
    retry.addEventListener("click", () => {
      if (this.learningKind==="NATURAL_COOLING") return this.loadNaturalCooling(true);
      if (["error", "unavailable"].includes(this.learningStatus)) this.loadLearning();
      if (["error", "unavailable"].includes(this.cyclesStatus)) this.loadCycles();
    });
    this.shadowRoot.querySelector(".learning-download").addEventListener("click",()=>this.downloadLearningData());
    this.shadowRoot.querySelector(".prediction-download").addEventListener("click",()=>this.downloadPredictionData());
    this.shadowRoot.querySelector(".prediction-history-refresh").addEventListener("click",()=>this.loadPredictionHistory());
    for(const [selector,field] of [[".analysis-accepted","cyclesAccepted"],[".analysis-limit","cyclesLimit"]]){
      this.shadowRoot.querySelector(selector).addEventListener("change",event=>{this[field]=field==="cyclesLimit"?Number(event.target.value):event.target.value;this.selectedCycle=null;this.loadCycles();});
    }
    // Use a single selection for curve memory and paged history. Related: curve_api.py.
    learningRoot.querySelector(".analysis-summary").addEventListener("click", event => {
      const kind = event.target.closest(".analysis-stat")?.dataset.kind;
      if (!kind || kind === this.learningKind) return;
      this.learningKind = kind;
      this.selectedCycle = null;
      modelState.open = false;
      this.drawLearning();
      this.loadCycles();
    });
    this.shadowRoot.querySelectorAll(".learning-refresh").forEach(button => button.addEventListener("click", () => this.loadLearning()));
    // Share right-aligned actions across tabs; related: panel.en.js and download/reset handlers.
    const roomActions = document.createElement("div");
    roomActions.className = "room-actions";
    const refresh = document.createElement("button");
    refresh.className = "panel-refresh";
    refresh.setAttribute("aria-label", "새로고침");
    refresh.title = "새로고침";
    refresh.innerHTML = '<svg width="24" height="24" viewBox="0 0 24 24" aria-hidden="true"><path fill="currentColor" d="M17.65 6.35A7.95 7.95 0 0 0 12 4a8 8 0 1 0 7.75 10h-2.08A6 6 0 1 1 12 6c1.66 0 3.14.69 4.22 1.78L13 11h7V4z"/></svg>';
    // Reuse the toolbar glyph without changing the chart's refresh handler. Related: panel.en.js, test_history_frontend.cjs.
    const historyRefresh = this.shadowRoot.querySelector("#dashboard .history-refresh");
    historyRefresh.setAttribute("aria-label", refresh.title);
    historyRefresh.title = refresh.title;
    historyRefresh.replaceChildren(refresh.querySelector("svg").cloneNode(true));
    refresh.addEventListener("click", () => this.refreshPanelData());
    const predictionDownload = this.shadowRoot.querySelector(".prediction-download");
    for (const [button, label] of [[download,"학습 데이터 JSON 다운로드"],[predictionDownload,"예측 진단 JSON 다운로드"]]) {
      button.setAttribute("aria-label", label);
      button.title = label;
      button.innerHTML = '<svg width="24" height="24" viewBox="0 0 24 24" aria-hidden="true"><path fill="currentColor" d="M19 9h-4V3H9v6H5l7 7zM5 18v3h14v-3z"/></svg>';
    }
    // Disclose reset separately and keep the existing confirmation. Related: test_learning_frontend.cjs.
    const more = document.createElement("button");
    more.className = "room-more";
    more.title = "학습 더보기";
    more.setAttribute("aria-label", more.title);
    more.innerHTML = '<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><circle cx="12" cy="5" r="2"/><circle cx="12" cy="12" r="2"/><circle cx="12" cy="19" r="2"/></svg>';
    const reset = this.shadowRoot.querySelector(".learning-reset");
    reset.id = "room-reset";
    more.setAttribute("aria-controls", reset.id);
    this.setResetOpen = open => {
      more.setAttribute("aria-expanded", String(open));
      reset.hidden = !open;
    };
    more.addEventListener("click", () => this.setResetOpen(reset.hidden));
    roomActions.addEventListener("keydown", event => {
      if (event.key === "Escape" && !reset.hidden) {
        this.setResetOpen(false);
        more.focus();
      }
    });
    for (const type of ["focusin","pointerdown"]) this.shadowRoot.addEventListener(type, event => {
      if (!reset.hidden && !more.contains(event.target) && !reset.contains(event.target)) this.setResetOpen(false);
    });
    reset.addEventListener("click", () => {
      this.setResetOpen(false);
      more.focus();
      this.confirmLearningReset();
    });
    roomActions.append(refresh, predictionDownload, download, more, reset);
    this.shadowRoot.querySelector(".room-row").append(roomActions);
    this.syncRoomActions();
    this.startGraphLifecycle();
    this.shadowRoot.getElementById("room").addEventListener("change", (event) => {
      // Protect pending edits across room switches. Related: drawOptions, curve_api.py.
      if (this.optionsView?.dirty && (this.optionsView.busy || !window.confirm(this.panelEnglish
          ? "Discard unsaved settings and switch rooms?" : "저장하지 않은 설정을 버리고 방을 변경할까요?"))) {
        event.target.value = this.selectedEntry;
        return;
      }
      this.selectedEntry = event.target.value;
      this.commandMessage = "";
      this.renderState();
    });
    this.renderState();
    this.startConnection();
  }

  // Use HA's authenticated registry and pushed states, including renamed IDs.
  // Related: climate.py unique IDs and panel.py local custom-panel registration.
  set hass(value) {
    this._hass = value;
    // Follow the selected HA theme independently of OS preferences. Related: test_sensor_frontend.cjs.
    for (const tab of this.shadowRoot.querySelectorAll("header,.room-row,#dashboard,#prediction,#learning,#settings")) {
      tab.classList.toggle("dark", Boolean(value?.themes?.darkMode));
    }
    this.syncPanelLanguage();
    if (value?.connection?.connected === false) {
      this.disconnectedCallback();
      this.registry = [];
      this.registryStatus = "disconnected";
    }
    if (this.isConnected) this.startConnection();
    this.renderState();
  }

  get hass() { return this._hass; }

  // Translate panel-owned text while preserving live controls and registry labels.
  // Related: panel.en.js, panel.py.
  async syncPanelLanguage() {
    const language = this._hass?.language || this._hass?.locale?.language || "ko";
    const english = /^en(?:-|$)/i.test(language);
    if (this.panelEnglish === english || typeof MutationObserver === "undefined") return;
    this.panelEnglish = english;
    this.panelLanguageObserver?.disconnect();
    const root = this.shadowRoot;
    const originals = this.panelOriginalText ??= new WeakMap();
    const translate = (node) => {
      const isText = node.nodeType === Node.TEXT_NODE;
      const element = isText ? node.parentElement : node;
      if (!element?.matches || element.closest("style, script, #room")) return;
      const fields = isText ? ["data"] : ["aria-label", "title"];
      for (const field of fields) {
        const value = isText ? node.data : node.getAttribute(field);
        if (!value) continue;
        const previous = originals.get(node)?.[field];
        const source = previous?.translated === value ? previous.source : value;
        const translated = english
          ? source.replace(/\S(?:[\s\S]*\S)?/, text => Object.hasOwn(this.panelEnglishCopy, text) ? this.panelEnglishCopy[text] : text)
          : source;
        if (value === translated) continue;
        const record = originals.get(node) || {};
        record[field] = {source, translated};
        originals.set(node, record);
        if (isText) node.data = translated;
        else node.setAttribute(field, translated);
      }
    };
    const translateTree = (node) => {
      translate(node);
      const walker = document.createTreeWalker(node, NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT);
      while (walker.nextNode()) translate(walker.currentNode);
    };
    if (english && !this.panelEnglishCopy) {
      try {
        this.panelEnglishCopy = (await import("/adaptive_floor_heating_static/panel.en.js")).default;
      } catch (error) {
        this.panelEnglish = undefined;
        console.warn("Could not load floor heating panel translations", error);
        return;
      }
    }
    if (this.panelEnglish !== english) return;
    translateTree(root);
    if (!english) return;
    this.panelLanguageObserver = new MutationObserver(records => {
      for (const record of records) {
        if (record.type === "childList") record.addedNodes.forEach(translateTree);
        else translate(record.target);
      }
    });
    this.panelLanguageObserver.observe(root, {
      subtree: true, childList: true, characterData: true,
      attributes: true, attributeFilter: ["aria-label", "title"],
    });
  }

  disconnectedCallback() {
    this.panelLanguageObserver?.disconnect();
    this.panelEnglish = undefined;
    this.shadowRoot.querySelector(".learning-reset-dialog")?.close("cancel");
    this.learningResetResult = null;
    this.generation += 1;
    this.unsubscribeRegistry?.();
    this.unsubscribeRegistry = null;
    this.connection = null;
    this.commandBusy = false;
    this.commandMessage = "";
    clearInterval(this.historyTimer);
    this.historyObserver?.disconnect();
    this.historyRequest += 1;
    this.historyKey = null;
    this.historyRows = [];
    this.historyStatus = "idle";
    this.drawHistory();
    this.learningRequest += 1;
    this.learningKey = null;
    this.learningData = null;
    this.learningStatus = "idle";
    this.cyclesRequest += 1; this.cyclesData=null; this.cyclesQueryKey=null; this.cyclesStatus="idle";this.selectedCycle=null;
    // Clear both histories on disconnect. Related: syncLearning, test_natural_cooling_frontend.cjs.
    this.naturalData=null;this.naturalStatus="idle";this.naturalOffset=0;this.naturalRequest=(this.naturalRequest||0)+1;
    this.drawLearning();
    this.drawCycleAnalysis();
  }

  async startConnection() {
    const connection = this._hass?.connection;
    if (!connection || connection.connected === false || connection === this.connection) return;
    this.unsubscribeRegistry?.();
    this.unsubscribeRegistry = null;
    this.connection = connection;
    const generation = ++this.generation;
    this.startGraphLifecycle();
    this.commandBusy = false;
    this.commandMessage = "";
    this.registry = [];
    this.registryStatus = "loading";
    this.renderState();
    try {
      const unsubscribe = await connection.subscribeEvents(() => this.loadRegistry(generation), "entity_registry_updated");
      if (generation !== this.generation || !this.isConnected) { unsubscribe(); return; }
      this.unsubscribeRegistry = unsubscribe;
    } catch {
      if (generation === this.generation) this.registryStatus = "error";
    }
    if (generation === this.generation && this.isConnected) await this.loadRegistry(generation);
  }

  async loadRegistry(generation) {
    if (generation !== this.generation || !this.isConnected) return;
    const request = this.registryRequest = (this.registryRequest || 0) + 1;
    try {
      const entries = await this._hass.callWS({ type: "config/entity_registry/list" });
      if (generation !== this.generation || request !== this.registryRequest || !this.isConnected) return;
      this.registry = entries.filter((entry) => entry.platform === "adaptive_floor_heating"
        && entry.entity_id.startsWith("climate.") && !entry.disabled_by && !entry.hidden_by);
      // Include hidden settings while excluding disabled entities. Related: switch.py, time.py, number.py.
      this.settingRegistry = entries.filter(entry => entry.platform === "adaptive_floor_heating"
        && /^(select|switch|time|number)\./.test(entry.entity_id) && !entry.disabled_by);
      this.learningResetRegistry = entries.filter(entry => entry.platform === "adaptive_floor_heating"
        && entry.entity_id.startsWith("button.") && !entry.disabled_by && !entry.hidden_by);
      this.sensorRegistry = entries.filter(entry=>entry.platform==="adaptive_floor_heating"
        && entry.entity_id.startsWith("sensor.") && !entry.disabled_by && !entry.hidden_by);
      this.allSensorRegistry = entries.filter(entry=>entry.platform==="adaptive_floor_heating"
        && entry.entity_id.startsWith("sensor."));
      this.registryStatus = "ready";
    } catch {
      if (generation !== this.generation || request !== this.registryRequest || !this.isConnected) return;
      this.registry = [];
      this.registryStatus = "error";
    }
    this.renderState();
  }

  renderState() {
    const room = this.shadowRoot.getElementById("room");
    if (!room) return;
    const states = this._hass?.states || {};
    const entries = this.registry.filter((entry) => Object.hasOwn(states, entry.entity_id));
    if (!this.registry.some((entry) => entry.unique_id === this.selectedEntry)) {
      this.selectedEntry = entries[0]?.unique_id || null;
    }
    const options = entries.map((entry) => ({ value: entry.unique_id,
      label: states[entry.entity_id].attributes?.friendly_name || entry.name || entry.entity_id }));
    const signature = JSON.stringify(options);
    if (signature !== this.optionsSignature) {
      this.optionsSignature = signature;
      room.replaceChildren(...options.map((item) => new Option(item.label, item.value)));
    }
    room.value = this.selectedEntry || "";
    this.syncOptions();
    room.disabled = !entries.length || this.commandBusy;
    const entry = entries.find((item) => item.unique_id === this.selectedEntry);
    const state = entry && states[entry.entity_id];
    const unavailable = !state || ["unavailable", "unknown"].includes(state.state);
    const attrs = state?.attributes || {};
    const notice = this.shadowRoot.querySelector(".notice");
    notice.textContent = this.registryStatus === "error" ? "항목을 불러올 수 없습니다. 페이지를 다시 열어주세요." : this.registryStatus === "disconnected" ? "Home Assistant 연결이 끊어졌습니다." : this.registryStatus === "loading" ? "항목을 불러오는 중입니다." : !state ? "표시할 바닥난방 Climate 항목이 없습니다." : unavailable ? "이 항목은 현재 사용할 수 없습니다." : "";
    notice.hidden = !notice.textContent;
    const number = (value) => typeof value === "number" && Number.isFinite(value);
    const unit = this._hass?.config?.unit_system?.temperature || "°C";
    const temperature = (value) => !unavailable && number(value) ? `${value.toFixed(1)} ${unit}` : "—";
    const bool = (value, yes, no) => value === true ? yes : value === false ? no : "확인 불가";
    const values = {
      current: temperature(attrs.current_temperature), target: temperature(attrs.temperature),
      mode: unavailable ? "확인 불가" : ({off:"OFF",heat:"HEAT",auto:"AUTO"}[state.state] || state.state),
      preset: unavailable ? "확인 불가" : ({home:"재실",away:"외출"}[attrs.preset_mode] || "—"),
      prediction: unavailable ? "확인 불가" : (this.selector("prediction_on")?.state.state === "on" ? "예측 ON 켜짐" : "예측 ON 꺼짐"),
      learning: unavailable ? "확인 불가" : ({idle:"대기",heating:"난방 곡선 관측 중",post_heat_rise:"정지 후 잔열 관측 중",cooling:"최고점 이후 냉각 관측 중",applied:"학습 반영 완료",excluded:"표본 제외",storage_error:"학습 저장 오류"}[this.diagnosticSensorValue("learning_status")] || "확인 불가"),
      heater: unavailable ? "확인 불가" : bool(attrs.heater_confirmed_on, "ON 확인", "OFF 확인"),
      pending: unavailable ? "확인 불가" : attrs.heater_command_pending === true ? "ON 확인 대기" : attrs.heater_command_pending === false ? "OFF 확인 대기" : attrs.heater_command_pending === null ? "없음" : "확인 불가",
      control: unavailable ? "확인 불가" : ({OFF:"정지",STARTUP:"시작 대기",HEATING:"난방 중",IDLE:"대기",FAULT:"오류 잠금",WAIT_MIN_ON:"최소 ON 대기",WAIT_MIN_OFF:"최소 OFF 대기",PREDICTIVE_ON:"예측 난방 시작",MAXIMUM_RUNTIME_LIMIT:"최대 연속 가동시간 도달",PREDICTIVE_OFF:"예측 난방 정지",PREDICTIVE_FINAL:"예측 종료 예약",PREDICTIVE_WAIT:"잔열 관측 대기"}[attrs.control_state] || attrs.control_state || "—"),
      faults: Array.isArray(attrs.faults) ? (attrs.faults.length ? attrs.faults.join(", ") : "없음") : "확인 불가",
    };
    for (const [key, value] of Object.entries(values)) {
      // Controls now own temperature/mode/preset presentation; related: renderControls.
      const display = this.shadowRoot.querySelector(`[data-value="${key}"]`);
      if (display) display.textContent = value;
    }
    this.renderControls(state, unavailable, unit);
    this.renderCompletedCycle(state, unit);
    this.syncLearning();
    this.renderPrediction(state, unavailable, unit);
    this.syncHistory();
    this.renderLearningReset();
    this.syncV19();
    this.drawHistory();
  }


  // Explain missing forecast values from the published diagnostic sensors without running prediction.
  // Related: sensor.py, diagnostics.py and runtime.py diagnostic attributes.
  // Present recorded decisions and command confirmation separately. Never simulate a control decision.
  // Related: runtime.py _predictive_start, predictive_off_control.py, climate.py, panel.en.js.
  renderDecisions({root,state,attrs,unavailable,heating,current,currentPeak,activeReservation:plan,status,unit,english,explanation}) {
    const tr=(ko,en)=>english?en:ko;
    const valid=Number.isFinite;
    const factor=unit==="°F"?1.8:1;
    const degrees=n=>valid(n)?n.toFixed(2)+" "+unit:null;
    const temp=n=>valid(n)?degrees(n*factor+(unit==="°F"?32:0)):null;
    const delta=n=>valid(n)?(n>0?"+":"")+degrees(n*factor):null;
    const minutes=n=>valid(n)?Number(n.toFixed(2))+tr("분"," min"):null;
    const time=n=>new Intl.DateTimeFormat("en-GB",{timeZone:this._hass?.config?.time_zone||"Asia/Seoul",hour:"2-digit",minute:"2-digit"}).format(n*1000);
    const card=direction=>{
      const box=root.querySelector('[data-direction="'+direction+'"]');
      const list=box.querySelector("ol"), note=box.querySelector(".decision-command");
      list.replaceChildren();
      note.textContent="";
      return {
        row(label,value,equation=false){
          if(value==null || value==="")return;
          const item=document.createElement("li"), title=document.createElement("span"), amount=document.createElement("strong");
          if(equation)item.className="equation";
          title.textContent=label;
          amount.textContent=value;
          item.append(title,amount);
          list.append(item);
        },
        result(message,level="idle"){
          box.querySelector(".decision-result").textContent=message;
          box.dataset.level=level;
        },
        note(message){note.textContent=message;}
      };
    };
    const on=card("on"),off=card("off");
    const pending=attrs.heater_command_pending;
    const unknown=tr("상태 확인 불가","Status unavailable");
    const actual=unavailable?unknown:pending===true?tr("난방 시작 확인 대기","Awaiting ON confirmation"):
      pending===false?tr("난방 정지 확인 대기","Awaiting OFF confirmation"):
      heating?tr("난방 ON 확인","Heating confirmed on"):attrs.heater_confirmed_on===false?tr("난방 OFF 확인","Heating confirmed off"):unknown;
    const gates={WAIT_MIN_OFF:tr("최소 정지시간 대기","Minimum off time"),WAIT_MIN_ON:tr("최소 가동시간 대기","Minimum runtime"),
      STARTUP:tr("시작 대기","Starting up"),FAULT:tr("오류 잠금","Fault lock"),MAXIMUM_RUNTIME_LIMIT:tr("최대 가동시간 도달","Runtime limit reached")};
    root.querySelector(".decision-control").textContent=[actual,!unavailable&&gates[attrs.control_state]].filter(Boolean).join(" · ");
    const fault=status==="fault" || attrs.control_state==="FAULT";
    if(unavailable || fault || !valid(attrs.current_temperature) || typeof attrs.heater_confirmed_on!=="boolean"){
      const reason=unavailable?unknown:fault?tr("센서 또는 제어 오류","Sensor or control fault"):
        !valid(attrs.current_temperature)?tr("실내 온도 확인 불가","Indoor temperature unavailable"):tr("난방기 상태 확인 대기","Waiting for heater state");
      on.result(reason,"error");off.result(reason,"error");return;
    }
    if(state.state!=="auto"){
      const reason=tr("AUTO 모드에서 예측합니다.","Predictions require AUTO mode.");
      on.result(reason);off.result(reason);return;
    }
    const start=attrs.start_prediction;
    if(heating){
      on.result(attrs.prediction_on===false?tr("예측 ON 꺼짐","Predictive ON disabled"):tr("난방 중 · 다음 정지 후 판단","Heating · waiting for next stop"));
      const learning=attrs.start_learning, recent=learning?.last;
      if(valid(recent?.request?.predicted_minimum) && valid(recent?.actual_minimum)){
        on.row("직전 예상 최저 온도",temp(recent.request.predicted_minimum));
        on.row("직전 실측 최저 온도",temp(recent.actual_minimum));
        if(learning.comparisons>0 && valid(learning.mae))on.row("시작 예측 평균 절대 오차",degrees(learning.mae*factor));
      }
    }
    else if(attrs.prediction_on===false || start?.status==="disabled")on.result(tr("예측 ON 꺼짐","Predictive ON disabled"));
    else if(!start)on.result(tr("시작 판단 자료 대기","Waiting for start evidence"),"wait");
    else {
      on.row("현재 실내 온도",degrees(attrs.current_temperature));
      if(valid(start.sample_count) && valid(start.required_runtime_samples))
        on.row("일반 난방 학습",start.sample_count+" / "+start.required_runtime_samples+tr("회"," cycles"));
      const ready=["waiting","start","no_cooling"].includes(start.status);
      if(ready){
        on.row("난방 반응 지연",minutes(start.response_delay_minutes));
        const minimum=start.predicted_minimum, change=start.cooling_delta;
        if(valid(minimum) && valid(change) && Math.abs(attrs.current_temperature+change*factor-(minimum*factor+(unit==="°F"?32:0)))<.005){
          on.row("예상 최저 온도",degrees(attrs.current_temperature)+" "+(change<0?"− ":"+ ")+degrees(Math.abs(change)*factor)+" ≈ "+temp(minimum),true);
        } else {
          on.row("예상 온도 변화",delta(change));
          on.row("예상 최저 온도",temp(minimum));
        }
      }
      on.row("난방 시작 기준",temp(start.threshold));
      const reasons={
        insufficient_regular_samples:tr("일반 난방 학습 부족 · 기본 시작 기준 사용","Collecting runs · using basic start threshold"),
        learning_unavailable:tr("학습 저장소 사용 불가","Learning storage unavailable"),
        target_not_reached:tr("실내 온도가 목표 이상입니다.","Indoor temperature is at or above target."),
        response_delay_missing:tr("난방 반응 지연 학습 대기","Waiting for response delay evidence"),
        cooling_coverage_missing:tr("냉각 학습 구간 부족","Insufficient cooling coverage"),
        slope_unavailable:tr("최근 온도 변화 관측 부족","Insufficient recent readings"),
        morning_saving:tr("아침 절약으로 난방 시작 보류","Start deferred for morning savings"),
        peak_unconfirmed:tr("최고점 확정 대기","Waiting for peak confirmation"),
        observation_invalid:tr("관측 중단 · 기본 시작 기준 사용","Observation interrupted · basic threshold"),
        temperature_unavailable:tr("실내 온도 확인 불가","Indoor temperature unavailable"),
      };
      const outcomes={start:tr("난방 시작 조건 충족","Start threshold reached"),waiting:tr("시작 기준 도달 대기","Waiting for start threshold"),
        no_cooling:tr("추가 하락 예측 없음","No further cooling predicted"),blocked:tr("가동 조건 충족 대기","Waiting for heating conditions"),
        insufficient_data:tr("학습 근거 부족 · 기본 시작 기준 사용","Insufficient evidence · using basic threshold")};
      on.result(reasons[start.reason]||outcomes[start.status]||tr("판단 대기","Waiting for evaluation"),
        start.status==="start"?"ready":start.reason==="learning_unavailable"?"error":"wait");
      const commands={requested:tr("난방 시작 요청","ON requested"),pending:tr("시작 확인 대기","Awaiting ON confirmation"),
        buffered:tr("시작 명령 보류","ON deferred"),overridden:tr("시작 명령 취소","ON suppressed")};
      on.note(commands[start.command] || gates[attrs.control_state] || "");
    }
    if(!heating){
      off.result(status==="waiting_peak"?tr("정지 후 최고점 확인 중","Confirming peak after shutdown"):tr("난방 시작 후 판단","Waiting for heating"));
      off.row("직전 정지 시 예상 최고온도",temp(afhPrimaryPeak(attrs.last_off_prediction)));
      if(afhPeakSnapshot(attrs.last_off_prediction?.runtime_forecast) && afhForecastModel(attrs.last_off_prediction)!=="runtime")
        off.row(tr("가동시간 예측 (보조)","Runtime forecast (secondary)"),temp(attrs.last_off_prediction.runtime_forecast.predicted_peak));
      return;
    }
    const control=attrs.hybrid_control_support || current?.off_control;
    const cycle=this.learningStatus==="ready"?this.learningData?.active_heating:null;
    off.row("난방 시작 온도",temp(cycle?.baseline));
    const planned=minutes(plan?.planned_minutes ?? current?.required_heating_minutes),elapsed=minutes(current?.elapsed_heating_minutes);
    if(planned && elapsed)off.row("가동시간 · 경과 / 예정",elapsed+" / "+planned);
    else off.row(planned?"예상 총 가동시간":"현재까지 가동시간",planned || elapsed);
    const forecast=current?.[afhPeakSnapshot(current?.primary_forecast)?.source] ?? current?.peak_forecast;
    const peakLabel=current?.runtime_extrapolated?"참고용 예상 최고온도":"예상 최고 온도";
    if(valid(forecast?.temperature) && valid(currentPeak)){
      const rise=currentPeak-forecast.temperature;
      off.row(peakLabel,temp(forecast.temperature)+" "+(rise<0?"− ":"+ ")+degrees(Math.abs(rise)*factor)+" ≈ "+temp(currentPeak),true);
    } else {
      off.row("현재 실내 온도",degrees(attrs.current_temperature));
      off.row(peakLabel,temp(currentPeak));
    }
    if(afhPeakSnapshot(current?.runtime_forecast) && afhForecastModel(current)!=="runtime")
      off.row(tr("가동시간 예측 (보조)","Runtime forecast (secondary)"),temp(current.runtime_forecast.predicted_peak));
    if(valid(plan?.planned_off_at)){
      const extra=plan.extension_minutes ?? 0;
      off.row("최초 종료 예약",time(plan.planned_off_at-extra*60));
      if(extra>0)off.row("수정 종료 예약",time(plan.planned_off_at)+" (+"+minutes(extra)+")");
    }
    const actions={extend_plan:tr("종료 예약 연장","Stop extended"),early_off:tr("조기 정지 판단","Early stop selected"),
      plan_off:tr("예약 정지 판단","Scheduled stop selected"),override_off:tr("우선 제어로 정지","Stop override"),
      buffered:tr("정지 명령 보류","Stop deferred"),keep_plan:tr("기존 종료 예약 유지","Keeping scheduled stop"),base_control:tr("기본 온도 제어","Basic temperature control")};
    const reason={BELOW_TARGET:tr("예상 최고온도가 목표 미만","Predicted peak below target"),
      BELOW_MEASURED_RUNTIME:tr("최소 가동시간 대기","Waiting for minimum runtime"),
      EXTENSION_LIMIT:tr("연장 한도 도달","Extension limit reached"),INSUFFICIENT_DURATION_SUPPORT:tr("유사 가동시간 표본 부족","Insufficient comparable runs")};
    const action=actions[control?.action];
    off.result(pending===false?actual:status==="minimum_on"?gates.WAIT_MIN_ON:action || reason[control?.reason] ||
      (plan?actions.keep_plan:!current?explanation.textContent:tr("정지 조건 평가 중","Evaluating stop conditions")),
      pending===false || ["early_off","plan_off"].includes(control?.action)?"ready":"wait");
    if(control?.action==="extend_plan" && valid(plan?.common_gap) && plan?.common_extension>0)
      off.note(tr("연장 판단 당시 실측 평균보다 ","At extension, the rise was ")+degrees(plan.common_gap*factor)+tr(" 낮았습니다."," below the observed mean."));
    else if(action && reason[control.reason])off.note(reason[control.reason]);
    else if(plan && !current)off.note(explanation.textContent);
  }

  renderPrediction(state, unavailable, unit) {
    const root = this.shadowRoot.querySelector("#prediction");
    if (!root) return;
    const attrs = state?.attributes || {};
    const live = attrs.off_prediction && typeof attrs.off_prediction === "object" ? attrs.off_prediction : null;
    const fahrenheit = unit === "°F";
    const numeric = value => typeof value === "number" && Number.isFinite(value);
    const temperature = value => numeric(value) ? `${(fahrenheit ? value * 9 / 5 + 32 : value).toFixed(1)} ${unit}` : "—";
    const error = value => numeric(value) ? `${value > 0 ? "+" : ""}${(fahrenheit ? value * 9 / 5 : value).toFixed(1)} ${unit}` : "—";
    const statusLabels = {idle:"대기",inactive:"예측 운전 비활성",fault:"오류",minimum_on:"최소 가동 시간 대기",insufficient_reports:"온도 관측 수집 중",insufficient_evidence:"예측 근거 부족",ready:"예측 가능",waiting_peak:"정지 후 최고점 확인 중",completed:"관측 완료"};
    const phaseLabels = {idle:"대기",heating_delay:"가동 중 반응 대기",heating_response:"가동 중 반응 관측",response_wait:"정지 후 지연 반응 대기",residual_rising:"정지 후 반응 관측",peak_confirming:"최고점 확정 대기",cooling:"최고점 이후 냉각 관측",fault:"오류"};
    const status = this.diagnosticSensorValue("prediction_status");
    const observation = this.diagnosticSensorValue("observation_status");
    const off = attrs.last_off_prediction && typeof attrs.last_off_prediction === "object" ? attrs.last_off_prediction : {};
    const heating = !unavailable && attrs.heater_confirmed_on === true;
    const activeModel = heating && state?.state === "auto" ? (afhPeakSnapshot(live?.primary_forecast)?.model ?? attrs.active_off_model ?? afhForecastModel(live)) : null;
    const liveModel = afhForecastModel(live);
    const current = heating && state?.state==="auto" && live?.model === "curve" && (!liveModel || !activeModel || liveModel === activeModel) ? live : null;
    const last = !unavailable && numeric(afhPrimaryPeak(off)) ? off : null;
    const shownLast = !heating && attrs.heater_confirmed_on === false ? last : null;
    const currentModel = current ? (liveModel ?? activeModel) : activeModel;
    const selectionChanged = afhPeakSnapshot((current ?? shownLast)?.primary_forecast)?.model
      && (current ?? shownLast).primary_forecast.model !== (current ?? shownLast).off_model;
    const confidence = selectionChanged ? null : current ? current.confidence : shownLast?.confidences?.curve;
    const comparisonCount = selectionChanged ? 0 : current ? current.comparison_count : shownLast?.comparison_counts?.curve;
    const source = selectionChanged ? null : current ? current.off_learning_source : shownLast?.off_learning_source;
    const put = (key, value) => { const node = root.querySelector(`[data-prediction="${key}"]`); if (node) node.textContent = value; };
    put("status", unavailable ? "기후 항목 사용 불가" : statusLabels[status] || "상태 센서 확인 불가");
    const onEnabled = typeof attrs.prediction_on === "boolean" ? attrs.prediction_on
      : ({on:true,off:false})[this.selector("prediction_on")?.state.state];
    put("mode", unavailable || onEnabled === undefined ? "확인 불가" : onEnabled ? "켜짐" : "꺼짐");
    put("start-evidence", afhStartPredictionText(unavailable ? null : attrs.start_prediction, unit, attrs.start_learning, /^en/i.test(this._hass?.language || this._hass?.locale?.language || "")));
    // Show the retained runtime plan alongside the active decision model; related: climate.py, runtime.py.
    const initialMinutes = attrs.runtime_off_plan?.original_planned_minutes ?? attrs.runtime_off_plan?.planned_minutes;
    // Retain the last confirmed stop's model without changing live control or forecast selection.
    // Related: panel.en.js, runtime.py last_off_prediction, test_history_frontend.cjs.
    const stopped = !unavailable && attrs.heater_confirmed_on === false;
    const displayedModel = stopped ? afhForecastModel(off) : activeModel;
    root.querySelector('[data-prediction-label="off-model"]').textContent =
      stopped ? "직전 난방 OFF 모델" : "이번 난방의 OFF 모델";
    const activeLabel = AFH_OFF_MODEL_LABELS[displayedModel] || "해당 없음";
    put("active-off-model", !stopped && activeModel && numeric(initialMinutes)
      ? `${activeLabel} · 초기 가동 계획 ${initialMinutes.toFixed(1)}분` : activeLabel);
    const english = /^en(?:-|$)/i.test(this._hass?.language || this._hass?.locale?.language || "");
    put("observation", !unavailable && phaseLabels[observation] || "확인 불가");
    const outdoorLabels={WARM:"온화 (10°C 초과)",NORMAL:"보통 (0~10°C)",COLD:"추움 (-5~0°C)",VERY_COLD:"매우 추움 (-5°C 미만)"};
    put("curve-confidence", source === "long_term" ? "장기 학습 적용 · 누적 정확도 참고"
      : numeric(confidence) ? `${(confidence * 100).toFixed(1)}%` : "평가 데이터 부족");
    put("comparison-count", source === "long_term" ? "장기 학습 적용 · 최근 보정 미사용"
      : numeric(comparisonCount) ? `${comparisonCount}회` : "기록 없음");
    const formatTimestamp = value => { const numericValue=Number(value); return Number.isFinite(numericValue) && numericValue>0 ? new Intl.DateTimeFormat("ko-KR",{timeZone:this._hass?.config?.time_zone || "Asia/Seoul",year:"numeric",month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit",hour12:false}).format(new Date(numericValue*1000)) : "기록 없음"; };
    put("curve-time",formatTimestamp(current?.generated_at ?? shownLast?.off_at));
    const explanation = root.querySelector(".prediction-explanation");
    const fallback = attrs.curve_fallback_reason;
    // Keep runtime reservations and residual Peak values on separate display paths; related: runtime.py.
    const info = attrs.heating_prediction_info || {};
    const runtimeView = currentModel === "runtime" || (heating && numeric(attrs.runtime_off_plan?.planned_off_at));
    const livePlan = attrs.runtime_off_plan;
    const activeReservation = !unavailable && heating && numeric(livePlan?.planned_off_at) ? livePlan
      : !unavailable && heating && runtimeView && info.model === "runtime" && numeric(info.planned_off_at) ? info : null;
    const reservation = !unavailable && !heating && attrs.heater_confirmed_on===false && info.model === "runtime" && numeric(info.planned_off_at) ? info : null;
    const hybridView = currentModel === "hybrid" && !runtimeView;
    const runtimeTile = root.querySelector('[data-prediction="live-runtime"]').parentElement;
    runtimeTile.hidden = !runtimeView && !hybridView;
    runtimeTile.dataset.previousRun = String(hybridView);
    runtimeTile.querySelector('[data-prediction-label="live-runtime"]').textContent =
      hybridView ? "직전 난방 가동시간" : "예상 총 가동시간";
    const currentPeak = afhPrimaryPeak(current);
    const sourceLabel = source === "long_term" ? " · 장기 학습" : "";
    const plannedMinutes = runtimeView ? (activeReservation?.planned_minutes ?? current?.required_heating_minutes) : null;
    put("live-runtime", numeric(plannedMinutes) ? `${plannedMinutes.toFixed(0)}분${current?.runtime_extrapolated && !activeReservation ? " · 참고값" : ""}${sourceLabel}`
      : "예측 대기");
    put("live-peak", numeric(currentPeak) ? temperature(currentPeak)+sourceLabel : shownLast ? `${temperature(afhPrimaryPeak(shownLast))} · 마지막 정지 예측${sourceLabel}` : "예측 대기");
    const secondary = current ?? shownLast;
    const secondaryPeak = afhPeakSnapshot(secondary?.runtime_forecast);
    const secondaryNode = root.querySelector('[data-prediction="runtime-peak"]');
    secondaryNode.parentElement.hidden = !secondaryPeak || afhForecastModel(secondary)==="runtime";
    put("runtime-peak",temperature(secondaryPeak?.predicted_peak));
    put("planned-end", activeReservation ? formatTimestamp(activeReservation.planned_off_at) : "해당 없음");
    root.querySelector('[data-prediction="planned-end"]').parentElement.hidden = !activeReservation && !runtimeView;
    root.querySelector(".runtime-details").hidden = !runtimeView;
    const runtimeDetails = root.querySelector("[data-runtime-details]");
    runtimeDetails.replaceChildren();
    const range = current?.runtime_curve_range;
    // Render the control gate including recovered shortfall. Related: predictive_off_control.py.
    const earlyFloor = attrs.hybrid_control_support?.early_minimum_minutes ?? current?.off_control?.early_minimum_minutes;
    const runtimeRows = current ? [
      ["현재까지 가동시간", numeric(current.elapsed_heating_minutes) ? `${current.elapsed_heating_minutes.toFixed(0)}분` : "정보 없음"],
      // Distinguish the fixed original reservation from hybrid extensions; related: predictive_off_control.py, storage.py.
      ...(numeric(activeReservation?.common_gap) ? [[english ? "Common curve lag" : "공통곡선 대비 부족", `${activeReservation.common_gap.toFixed(2)}°C`]] : []),
      ...(numeric(activeReservation?.extension_minutes) && numeric(activeReservation.original_planned_minutes) ? [[english ? "Forecast shortfall extension" : "예측 미달 연장", english
        ? `${activeReservation.extension_minutes.toFixed(2)} min · initial plan ${activeReservation.original_planned_minutes.toFixed(1)} min`
        : `${activeReservation.extension_minutes.toFixed(2)}분 · 최초 예약 ${activeReservation.original_planned_minutes.toFixed(1)}분`]] : []),
      ["학습된 온도 상승 지연", numeric(current.rise_start_delay_minutes) ? `${current.rise_start_delay_minutes.toFixed(0)}분` : "정보 없음"],
      // Show actual runtime evidence, including zero degrees. Related: predictive_off_control.py.
      [english ? "Outdoor conditions" : "외기 조건", numeric(current.outdoor_temperature)
        ? `${current.outdoor_temperature.toFixed(1)}°C · ` + (current.outdoor_conditioned && numeric(current.outdoor_radius)
          ? `±${current.outdoor_radius}°C · ${current.outdoor_selected_samples}${english ? " samples" : "회"}`
          : (english ? "Common curve" : "공통 학습"))
        : current.outdoor_bucket ? `${outdoorLabels[current.outdoor_bucket] || current.outdoor_bucket} · ${current.outdoor_conditioned ? (current.off_control && source !== "long_term" ? "외기 유사도 가중" : "구간 학습 적용") : "전체 학습 사용"}` : "외기 정보 없음"],
      ["학습 가동시간 범위", numeric(range?.minimum_heating_minutes) && numeric(range?.maximum_heating_minutes) ? `${range.minimum_heating_minutes.toFixed(0)}~${range.maximum_heating_minutes.toFixed(0)}분` : "정보 없음"],
      [english ? "Earliest predictive stop" : "예측 정지 최소 가동시간", numeric(earlyFloor)
        ? (english ? `After ${earlyFloor.toFixed(1)} min` : `${earlyFloor.toFixed(1)}분 이후`)
        : numeric(current.runtime_control_minimum) ? `${Math.max(current.runtime_control_minimum,current.shortfall_minimum||0).toFixed(1)}분 이후` : "정보 없음"],
      ["학습 범위", current.runtime_extrapolated ? "범위 밖 · 참고용" : "범위 안"],
      ["정상 학습 사이클", numeric(current.accepted_cycles) ? `${current.accepted_cycles}회` : "정보 없음"],
    ] : [["계산 근거", "예측 근거 수집 중"]];
    for (const [label,value] of runtimeRows) { const dt=document.createElement("dt"),dd=document.createElement("dd");dt.textContent=label;dd.textContent=value;runtimeDetails.append(dt,dd); }
    const usedModel = heating ? currentModel : afhForecastModel(shownLast);
    const validationTitle = heating ? "이번 난방 예측 검증" : "마지막 정지 예측 검증";
    root.querySelector(".prediction-models .box h2").textContent = AFH_OFF_MODEL_LABELS[usedModel]
      ? `${validationTitle} · ${AFH_OFF_MODEL_LABELS[usedModel]}` : validationTitle;
    root.querySelector(".prediction-evidence h2").textContent = !heating && reservation ? "마지막 난방 예약" : "이번 난방 예측 정보";
    let sumBox=root.querySelector(".prediction-additive");
    // Show weighted residual previews separately from the forecast used to stop; related: runtime.py.
    const selectedSource=afhPeakSnapshot(secondary?.primary_forecast)?.source;
    const currentBreakdown = unavailable || (!heating && !shownLast) ? null : secondary?.[selectedSource] ?? current?.peak_forecast ?? (!heating ? off.peak_forecast : null)
      ?? current?.residual_preview ?? (!heating ? off.residual_preview : null);
    const weighted = currentBreakdown?.kind === "weighted_residual_v1";
    const previewOnly = !afhPeakSnapshot(secondary?.primary_forecast) && !(current?.peak_forecast ?? (!heating ? off.peak_forecast : null));
    const peakDetails = root.querySelector(".peak-details");
    peakDetails.hidden = !currentBreakdown;
    peakDetails.querySelector("summary").textContent = heating ? "난방 최고점 예측 계산 방식" : "마지막 정지 예측 계산 내역";
    sumBox.replaceChildren();
    if(!currentBreakdown) sumBox.textContent=current ? "현재 가동시간 기반 예측에는 합산 계산 내역이 없습니다." : "예측 근거 수집 중";
    if(weighted){
      const list = document.createElement("dl");
      for (const [label,value] of [["기준 실내온도",temperature(currentBreakdown.temperature)],
        ["예상 잔열 상승",error(currentBreakdown.base_residual)],
        [previewOnly ? "참고용 예상 최고온도" : "최종 예상 Peak",temperature(currentBreakdown.predicted_peak)],
        ["유사 사례",!numeric(currentBreakdown.nearby_samples) ? "—" : english ? String(currentBreakdown.nearby_samples) : `${currentBreakdown.nearby_samples}회`]]) {
        const term=document.createElement("dt"),amount=document.createElement("dd");
        term.textContent=label;amount.textContent=value;list.append(term,amount);
      }
      sumBox.append(list);
    } else if(currentBreakdown){
      const breakdown=currentBreakdown;
      const list=document.createElement("dl");
      const labels = english ? ["Indoor temperature", "Duration residual", "Outdoor correction (±0.3°C)", "Heating response correction (±0.3°C)", "Previous error correction (±0.5°C)", "Correction and residual limits", previewOnly ? "Reference predicted peak" : "Final predicted Peak"] : ["기준 실내온도", "가동시간별 잔열", "외기 보정 (±0.3°C)", "난방 반응 보정 (±0.3°C)", "최근 오차 보정 (±0.5°C)", "보정 및 잔열 한도 조정", previewOnly ? "참고용 예상 최고온도" : "최종 예상 Peak"];
      if (breakdown.kind === "additive_v1") labels[1] = english ? "Base residual" : "기본 잔열";
      for(const [label,value,absolute] of [[labels[0],breakdown.temperature,true],[labels[1],breakdown.base_residual,false],[labels[2],breakdown.outdoor_correction,false],[labels[3],breakdown.reaction_correction,false],[labels[4],breakdown.error_correction,false],[labels[5],breakdown.limit_correction,false],[labels[6],breakdown.predicted_peak,true]]){
        if (label === labels[4] && !numeric(value)) continue;
        // Display the signed live adjustment before the final peak. Related: predictive_off_control.py, peak_prediction.py.
        if (label === labels[6] && numeric(breakdown.common_curve_correction)) {
          const term=document.createElement("dt"), amount=document.createElement("dd");
          const minutes=breakdown.common_curve_minutes, delta=breakdown.common_curve_correction;
          term.textContent=english ? `Common curve correction (${minutes} min)` : `공통 곡선 보정 (${minutes}분)`;
          amount.textContent=`${delta>0?"+":""}${(fahrenheit ? delta*9/5 : delta).toFixed(3)} ${unit}`;
          list.append(term,amount);
        }
        const term=document.createElement("dt"),amount=document.createElement("dd");term.textContent=label;amount.textContent=absolute?temperature(value):error(value);list.append(term,amount);
      }
      const note=document.createElement("p");note.textContent=`정상 완료 ${breakdown.sample_count ?? "—"}회 · 유사 가동시간 ${breakdown.nearby_samples ?? "—"}회 · 외기 근거 ${breakdown.outdoor_samples ?? "—"}회. `+({missing:"외기 입력 없음: 외기 보정 0.",untrained:"외기 학습 부족: 외기 보정 0.",extrapolated:"외기가 학습 범위 밖입니다. 외기 보정은 제한 적용되며 해당 기온의 정확도는 미검증입니다.",learned:"외기는 관측된 학습 범위 안입니다. 보정 효과는 완료 Peak로 검증합니다."}[breakdown.outdoor_status]||"");
      note.textContent += breakdown.calibration_samples < 4 ? " 난방 반응 근거 부족: 반응 보정 0." : "";
      note.textContent += " 공통 곡선 적용 전 보정 ±0.5°C, 잔열 0~5°C.";
      if (english) note.textContent = `Completed ${breakdown.sample_count ?? "—"} · Similar duration ${breakdown.nearby_samples ?? "—"} · Outdoor samples ${breakdown.outdoor_samples ?? "—"}. ` + ({missing:"Outdoor input missing: correction is zero.",untrained:"Insufficient outdoor evidence: correction is zero.",learned:"Outdoor correction supported by observations."}[breakdown.outdoor_status] || "") + (breakdown.calibration_samples < 4 ? " Insufficient heating response evidence: correction is zero." : "") + " Before common curve adjustment, correction is limited to ±0.5°C and residual rise to 0–5°C.";
      // Show the selected weather band separately from all observations; related: peak_prediction.py.
      if (numeric(breakdown.outdoor_selected_samples)) {
        const radius = numeric(breakdown.outdoor_radius) ? ` ±${breakdown.outdoor_radius}°C` : "";
        note.textContent += english ? ` Outdoor correction${radius} used ${breakdown.outdoor_selected_samples} samples.`
          : ` 외기 보정${radius} 적용 표본 ${breakdown.outdoor_selected_samples}회.`;
      }
      sumBox.append(list,note);
    }
    // Distinguish the saved ON baseline from the OFF forecast temperature. Related: runtime.py, storage.py.
    if (currentBreakdown && shownLast) {
      const term=document.createElement("dt"),amount=document.createElement("dd");
      term.textContent=english ? "Starting temperature" : "난방 시작 온도";
      amount.textContent=temperature(shownLast.heating_start_temperature);
      sumBox.querySelector("dl").prepend(term,amount);
    }
    if (unavailable) explanation.textContent = "Climate 상태를 사용할 수 없어 현재 예측 판단을 표시할 수 없습니다.";
    else if (status === "fault") explanation.textContent = "센서 또는 제어 오류를 확인하세요.";
    else if (heating && fallback === "PREVIOUS_HEATING_SHORTFALL") explanation.textContent = "유사 조건의 이전 운전에서 목표에 미달해 예측 정지를 보류합니다.";
    else if (heating && status === "minimum_on") explanation.textContent = "최소 가동시간이 끝날 때까지 예측 정지를 보류합니다.";
    else if (heating && !numeric(initialMinutes) && fallback === "CURVE_STORAGE_ERROR") explanation.textContent = "학습 저장소를 사용할 수 없어 기본 온도 제어를 사용합니다.";
    else if (heating && attrs.hybrid_control_support?.forecast_available === false) explanation.textContent =
      numeric(initialMinutes) ? "잔열 예측 근거가 부족해 기존 OFF 계획을 유지합니다." : "잔열 예측 근거가 부족해 기본 온도 제어를 사용합니다.";
    else if (heating && (fallback === "INSUFFICIENT_OFF_MODEL_DATA" || fallback === "INSUFFICIENT_RUNTIME_SAMPLES")) explanation.textContent = "이번 회차의 OFF 모델에 필요한 학습 근거가 부족해 기본 온도 제어를 사용합니다.";
    else if (current?.runtime_extrapolated) explanation.textContent = activeReservation
      ? "현재 최고온도 표시값은 참고용입니다. 학습 범위 안에서 계산한 종료 예약은 유지합니다."
      : "실제 가동시간이나 목표 최고온도가 학습 범위를 벗어났습니다. 표시값은 참고용이며 기본 온도 제어를 사용합니다.";
    else if (weighted && heating) explanation.textContent = "가동시간이 비슷한 회차의 잔열을 가중평균합니다. 외기 근거가 부족하면 공통 이력을 사용합니다.";
    // Read the forecast version directly, including runtime previews. Related: peak_prediction.py.
    else if (currentBreakdown && heating) explanation.textContent = currentBreakdown.kind === "additive_v1"
      ? (english ? "Historical weighted average of residual heat with the corrections recorded at the time."
        : "이전 방식으로 계산한 잔열 가중평균과 당시 적용된 보정값을 표시합니다.")
      : (english ? "Outdoor and heating response adjustments use the shared residual curve. Errors are recorded for accuracy statistics only."
        : "가동시간별 공통 잔열 곡선에 외기·난방 반응 보정을 더합니다. 예측 오차는 정확도 통계에만 사용합니다.");
    else if (shownLast) explanation.textContent = status === "waiting_peak"
      ? "정지 당시 저장한 예측이며 실제 최고온도를 확인하는 중입니다."
      : "정지 당시 저장한 예측입니다.";
    else if (current) explanation.textContent = "완료 사이클의 실제 가동시간과 OFF 후 최고온도 결과를 연결해 계산한 예측입니다.";
    else explanation.textContent = "현재 운전 상태에서 사용할 예측값이 없습니다.";
    const support = attrs.hybrid_control_support;
    let offDecision = "해당 없음";
    if (!unavailable && heating && numeric(support?.comparable_cycles)) {
      offDecision = afhOffControlText(support, english).join(" · ");
    } else if (!unavailable && heating && support) {
      const reasons = {BELOW_MEASURED_RUNTIME:"실측 근거의 최소 가동시간 대기",
        INSUFFICIENT_DURATION_SUPPORT:"가동시간 양쪽의 유사 회차 부족", INSUFFICIENT_HYBRID_EVIDENCE:"가동합산 예측 근거 부족"};
      const required = support.reason === "INSUFFICIENT_DURATION_SUPPORT" ? "/2" : "";
      const evidence = numeric(support.shorter_cycles) && numeric(support.longer_cycles) ? `짧은 쪽 ${support.shorter_cycles}${required}회 · 긴 쪽 ${support.longer_cycles}${required}회` : "표본 정보 없음";
      const status = reasons[support.reason] || (activeModel === "hybrid" ? "가동합산 적용" : "가동합산 평가 중");
      offDecision = [activeModel === "runtime" && numeric(initialMinutes) ? "가동시간 예약 유지" : null,
        status, evidence].filter(Boolean).join(" · ");
    }
    put("off-decision", offDecision);
    // Show the single planned stop and duration; related: runtime.py.
    const details = root.querySelector(".prediction-evidence dl");
    details.replaceChildren();
    const minutes = value => numeric(value) ? `${value.toFixed(1)}${english?" min":"분"}` : "해당 없음";
    const shownReservation = heating ? activeReservation : reservation;
    const decisionHistory=this.reservationEvidence(support);
    details.parentElement.hidden = !shownReservation && !decisionHistory.available;
    for (const [label,value] of shownReservation ? [["예상 총 가동시간",minutes(shownReservation.planned_minutes)],["예정 종료",formatTimestamp(shownReservation.planned_off_at)]] : []) {
      const term=document.createElement("dt"),valueNode=document.createElement("dd");term.textContent=label;valueNode.textContent=value;details.append(term,valueNode);
    }
    // Reuse analysis values without recalculating a forecast. Related: predictive_off_control.py, panel.en.js.
    for(const [label,value] of decisionHistory.rows){
      const dt=document.createElement("dt"),dd=document.createElement("dd");
      dt.textContent=label;dd.textContent=value;details.append(dt,dd);
    }
    const dashboard = this.shadowRoot.querySelector("#dashboard");
    // Mirror both analysis fields, including unavailable states. Related: sensor.py, test_sensor_frontend.cjs.
    dashboard.querySelector(".forecast-status").textContent = root.querySelector('[data-prediction="status"]').textContent;
    dashboard.querySelector(".forecast-phase").textContent = root.querySelector('[data-prediction="observation"]').textContent;
    dashboard.querySelector(".forecast-heading").textContent = heating || !shownLast ? "예측 계산 내역" : "마지막 정지 예측 계산 내역";
    const output = dashboard.querySelector(".forecast-values");
    output.replaceChildren();
    const appendRow = (label, value) => {
      const dt = document.createElement("dt"), dd = document.createElement("dd");
      dt.textContent = label;
      dd.textContent = value;
      output.append(dt,dd);
    };
    if (unavailable) {
      appendRow("예측 상태", "확인 불가");
    } else if (shownReservation) {
      appendRow("예상 총 가동시간",minutes(shownReservation.planned_minutes));
      appendRow("예정 종료",formatTimestamp(shownReservation.planned_off_at));
    } else if (heating && numeric(plannedMinutes)) {
      appendRow("예상 총 가동시간",root.querySelector('[data-prediction="live-runtime"]').textContent);
    }
    if(!unavailable && (shownReservation || decisionHistory.available))appendRow(english?"Latest reservation change":"최근 예약 변경",decisionHistory.latest);
    if (currentBreakdown) {
      for (const term of sumBox.querySelectorAll("dt")) appendRow(term.textContent,term.nextElementSibling.textContent);
    } else if (!unavailable) {
      if (current && numeric(current.rise_start_delay_minutes)) appendRow("학습된 온도 상승 지연",minutes(current.rise_start_delay_minutes));
      appendRow("최종 예상 최고온도",root.querySelector('[data-prediction="live-peak"]').textContent);
    }
    this.renderDecisions({root,state,attrs,unavailable,heating,current,currentPeak,activeReservation,status,unit,english,explanation});
    this.syncPredictionHistory();
  }

  // Query only persisted heating rounds; reject late responses after room changes or disconnects.
  // Related: curve_api.py get_curve_cycles, curve_storage.py cycle evidence and accuracy totals.
  syncPredictionHistory() {
    const entry = this.registry.find(item=>item.unique_id===this.selectedEntry);
    const state = this.selectedState();
    const key = this.isConnected && this.registryStatus==="ready" && entry && state
      && !["unknown","unavailable"].includes(state.state) && this._hass?.connection?.connected!==false
      ? JSON.stringify([entry.entity_id,this.generation,state.attributes?.learning_summary?.excluded_heating_records,
          state.attributes?.learning_summary?.normal_heating_cycles]) : null;
    if(key!==this.predictionHistoryKey){
      this.predictionHistoryKey=key;
      this.predictionHistoryRequest++;
      this.predictionHistory=null;
      this.predictionHistoryStatus="idle";
      this.dashboardCycleHistory=null;
      this.dashboardCycleHistoryStatus="idle";
    }
    this.drawPredictionHistory();
    if(key && ["dashboard","prediction"].includes(this.activeTab) && this.predictionHistoryStatus==="idle")this.loadPredictionHistory();
  }

  async loadPredictionHistory() {
    if(!this.predictionHistoryKey || !this.isConnected || this.predictionHistoryStatus==="loading")return;
    const key=this.predictionHistoryKey, request=++this.predictionHistoryRequest;
    const entry=this.registry.find(item=>item.unique_id===this.selectedEntry);
    this.predictionHistoryStatus="loading";
    this.dashboardCycleHistoryStatus="loading";
    this.drawPredictionHistory();
    try{
      // Keep the dashboard's accepted cycles independent of the prediction history. Related: curve_api.py, curve_storage.py.
      const query={type:"adaptive_floor_heating/curve_cycles",entity_id:entry.entity_id,limit:20,heating_only:true};
      const [history, learned]=await Promise.allSettled([
        this.callWebSocketWithTimeout(query),
        this.callWebSocketWithTimeout({...query,accepted:true}),
      ]);
      if(key!==this.predictionHistoryKey || request!==this.predictionHistoryRequest || !this.isConnected)return;
      const accepted=learned.value;
      this.dashboardCycleHistory=accepted?.status==="ready" && Array.isArray(accepted.cycles)?accepted:null;
      this.dashboardCycleHistoryStatus=learned.status==="rejected"?"error":this.dashboardCycleHistory?"ready":"unavailable";
      if(history.status==="rejected")throw history.reason;
      const result=history.value;
      this.predictionHistory=result?.status==="ready" && Array.isArray(result.cycles)?result:null;
      this.predictionHistoryStatus=this.predictionHistory?"ready":"unavailable";
    }catch{
      if(key!==this.predictionHistoryKey || request!==this.predictionHistoryRequest || !this.isConnected)return;
      this.predictionHistory=null;
      this.predictionHistoryStatus="error";
      if(this.dashboardCycleHistoryStatus==="loading"){
        this.dashboardCycleHistory=null;
        this.dashboardCycleHistoryStatus="error";
      }
    }
    if(key===this.predictionHistoryKey && request===this.predictionHistoryRequest && this.isConnected)this.drawPredictionHistory();
  }

  // Plot paired errors with shared dates and scale from saved OFF evidence. Related: curve_storage.py, panel.en.js.
  drawDashboardCycleCharts(status, unit, factor, timestamp, numeric) {
    // Use all completed runs for duration, retaining accepted-only error series. Related: curve_history_query.py.
    const ordered = history => (history?.cycles || [])
      .map(cycle => ({cycle, time: Date.parse(cycle.off_at)}))
      .filter(({time}) => numeric(time))
      .sort((a, b) => a.time - b.time)
      .slice(-20);
    const duration = cycle => numeric(cycle.heating_duration_minutes) && cycle.heating_duration_minutes >= 0
      ? cycle.heating_duration_minutes : null;
    const actualPeak = cycle => cycle.peak_temperature ?? cycle.analysis?.prediction_comparison?.actual_peak;
    const difference = cycle => {
      const comparison = cycle.analysis?.prediction_comparison;
      const actual = actualPeak(cycle);
      const predicted = afhPrimaryPeak(comparison) ?? cycle.analysis?.sunrise_prediction?.predicted_peak;
      // Match the prediction card's signed error without changing stored forecasts or MAE.
      // Related: predictionCycleView, curve_learning.py and test_cycle_frontend.cjs.
      return numeric(actual) && numeric(predicted) ? (predicted - actual) * factor : null;
    };
    const thresholdDifference = cycle => {
      const actual = actualPeak(cycle), setpoint = cycle.analysis?.off_setpoint;
      const tolerance = cycle.analysis?.off_stop_tolerance;
      return numeric(actual) && numeric(setpoint) && numeric(tolerance) ? (actual - (setpoint + tolerance)) * factor : null;
    };
    const labels = this.panelEnglish ? ["Prediction error (predicted − measured)", "Stop error (measured − threshold)"]
      : ["예측 오차 (예상 − 실제)", "정지 오차 (실제 − 기준)"];
    const pointLabels = this.panelEnglish ? ["Prediction error", "Stop error"] : ["예측 오차", "정지 오차"];
    for (const [key, readers, valueUnit, precision] of [
      ["duration", [duration], "min", 1],
      ["difference", [difference, thresholdDifference], unit, 2],
    ]) {
      const cycles = ordered(key === "duration" ? this.predictionHistory : this.dashboardCycleHistory);
      const chart = this.shadowRoot.querySelector(`[data-cycle-chart="${key}"]`);
      const series = readers.map(read => cycles.map(({cycle}) => read(cycle)));
      const points = series.flat().filter(numeric);
      if (!points.length) {
        chart.textContent = status === "loading" ? "기록 조회 중" : status === "ready" ? "표시할 기록이 없습니다." : "정보 없음";
        continue;
      }

      const min = Math.min(0, ...points), max = Math.max(0, ...points);
      const range = max - min || 1;
      const left = 70, right = 405, top = 16, bottom = 147;
      const firstTime = cycles[0].time, span = cycles.at(-1).time - firstTime;
      const x = index => span ? left + (cycles[index].time - firstTime) * (right - left) / span : (left + right) / 2;
      const y = value => bottom - (value - min) * (bottom - top) / range;
      const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
      svg.setAttribute("viewBox", "0 0 420 176");
      svg.setAttribute("role", "img");
      svg.setAttribute("aria-label", chart.closest("article").querySelector("h2").textContent);
      const add = (parent, tag, attributes, label = "") => {
        const node = document.createElementNS(svg.namespaceURI, tag);
        for (const [name, value] of Object.entries(attributes)) node.setAttribute(name, value);
        if (label) node.textContent = label;
        parent.append(node);
        return node;
      };
      const format = value => `${value.toFixed(precision)} ${valueUnit}`;
      for (const tick of new Set([min, 0, max])) {
        add(svg, "line", {x1:left, x2:right, y1:y(tick), y2:y(tick), class:"grid"});
        add(svg, "text", {x:left - 6, y:y(tick) + 4, "text-anchor":"end"}, format(tick));
      }
      series.forEach((values, seriesIndex) => {
        const path = values.map((value, index) => numeric(value)
          ? `${numeric(values[index - 1]) ? "L" : "M"} ${x(index)} ${y(value)}` : "").join(" ");
        add(svg, "path", {d:path, class:seriesIndex ? "series series-setpoint" : "series"});
      });
      cycles.forEach(({cycle}, index) => {
        const values = series.map(items => items[index]);
        const available = values.filter(numeric);
        if (!available.length) return;
        const descriptions = values.flatMap((value, seriesIndex) => {
          if (!numeric(value)) return [];
          return [key === "difference" ? `${labels[seriesIndex]} ${format(value)}` : format(value)];
        });
        const point = add(svg, "g", {class:"cycle-point", tabindex:0, role:"img",
          "aria-label":[timestamp(cycle.off_at), ...descriptions].join(" · ")});
        // Keep full formulas in accessible/native tooltips and compact labels inside the mobile plot.
        // Related: panel.en.js and test_cycle_frontend.cjs.
        add(point, "title", {}, [timestamp(cycle.off_at), ...descriptions].join(" · "));
        values.forEach((value, seriesIndex) => {
          if (!numeric(value)) return;
          add(point, "circle", {class:"point-hit", cx:x(index), cy:y(value), r:9});
          add(point, "circle", {class:seriesIndex ? "point-setpoint" : "", cx:x(index), cy:y(value), r:seriesIndex ? 2 : 3.5});
        });
        const labelX = Math.max(left + 45, Math.min(right - 75, x(index)));
        const labelY = Math.max(12, y(Math.max(...available)) - 8 - (descriptions.length - 1) * 14);
        const captions=values.flatMap((value,index)=>numeric(value)
          ? [key==="difference"?`${pointLabels[index]} ${format(value)}`:format(value)] : []);
        captions.forEach((description, line) => {
          add(point, "text", {class:"point-value", x:labelX, y:labelY + line * 14,
            "text-anchor":"middle"}, description);
        });
      });
      add(svg, "text", {x:x(0), y:169, "text-anchor":span ? "start" : "middle"}, timestamp(cycles[0].cycle.off_at));
      if (span) {
        add(svg, "text", {x:right, y:169, "text-anchor":"end"}, timestamp(cycles.at(-1).cycle.off_at));
      }
      chart.replaceChildren(svg);
    }
  }

  // Render only recorded cycle evidence; never infer missing grants or join unrelated rounds.
  // Related: runtime.py, extension_history.py, test_cycle_analysis_frontend.cjs.
  reservationEvidence(control) {
    const en=/^en(?:-|$)/i.test(this._hass?.language || this._hass?.locale?.language || "");
    const tr=(ko,eng)=>en?eng:ko, missing=tr("기록 없음","No record");
    const minutes=value=>Number.isFinite(value)?`${value.toFixed(1)}${en?" min":"분"}`:missing;
    const labels={SUNRISE_REPRICED:["일출 절약 재산정","Sunrise savings reprice"],SUNRISE_REPRICE_REJECTED:["재산정 보류","Reprice rejected"],
      RESERVATION_CREATED:["예약 생성","Reservation created"],TARGET_CHANGED:["목표온도 변경","Target changed"],MODE_CHANGED:["운전 모드 변경","Mode changed"],
      PRESET_CHANGED:["프리셋 변경","Preset changed"],DYNAMIC_EXTENSION:["동적 역산 연장","Dynamic extension"],COMMON_LAG_EXTENSION:["공통곡선 지연 연장","Common curve extension"],
      BUDGET_EXTENSION:["예측 미달 연장","Forecast shortfall extension"],NOT_DUE:["재검토 시각 전","Not due"],NO_NEW_INTERVAL:["새 측정 구간 없음","No new interval"],
      NO_NEW_REPORT:["새 측정값 없음","No new report"],NO_DEFICIT:["예상 온도 부족 없음","No peak deficit"],STALE_REPORT:["온도 측정값 오래됨","Stale temperature report"],
      MISSING_INTERVAL:["측정 구간 누락","Missing interval"],TOO_FEW_COMMON_SAMPLES:["공통곡선 표본 부족","Insufficient common samples"],
      COMMON_EVIDENCE_UNAVAILABLE:["공통곡선 근거 부족","Common evidence unavailable"],OUTSIDE_REVIEW_WINDOW:["연장 검토 구간 전후","Outside review window"],
      NO_RUNTIME_PLAN:["기존 가동시간 예약 없음","No existing runtime reservation"],
      PREDICTION_NOT_REVIEWED:["예측 검토 미실시","Prediction not reviewed"],MAXIMUM_RUNTIME_LIMIT:["최대 가동시간 제한","Maximum runtime limit"]};
    const reason=value=>typeof value==="string"?(labels[value]?tr(...labels[value]):`${tr("기타 사유","Other reason")} (${value})`):missing;
    const history=control?.extension_history, reviews=Array.isArray(history?.reviews)?history.reviews.filter(row=>row && typeof row==="object"):[];
    const changes=reviews.flatMap(row=>Array.isArray(row.plan_changes)?row.plan_changes:[]);
    if(history?.cycle_id)for(const event of this.operationEvents || []){
      if(event.kind==="off_plan_change" && Array.isArray(event.data?.changes))for(const change of event.data.changes){
        if(change?.cycle_id===history.cycle_id && Number.isFinite(change.at) && change.at>=history.started_at)changes.push(change);
      }
    }
    const unique=[...new Map(changes.filter(row=>row && typeof row==="object").map(row=>[JSON.stringify(row),row])).values()]
      .sort((a,b)=>(a.at??0)-(b.at??0));
    const planText=value=>value===null?tr("예약 없음","No reservation"):minutes(value?.planned_minutes);
    const changeText=row=>`${planText(row.before)} → ${planText(row.after)} · ${reason(row.reason)}`;
    const latest=unique.length?changeText(unique.at(-1)):missing;
    const rows=[[tr("최근 예약 변경","Latest reservation change"),latest]];
    const stamp=value=>Number.isFinite(value)?new Date(value*1000).toLocaleString(this._hass?.locale?.language || (en?"en":"ko"),
      {timeZone:this._hass?.config?.time_zone}):missing;
    for(const change of unique.slice(-12))rows.push([`${tr("예약 변경","Reservation change")} · ${stamp(change.at)}`,changeText(change)]);
    // Legacy polling rows remain readable without implying an actual review. Related: extension_history.py.
    for(const review of reviews.slice(-12))rows.push([`${review.status==="not_evaluated"?tr("연장 상태 확인 · 검토 미실시","Extension status · Not evaluated"):tr("연장 검토","Extension review")} · ${stamp(review.at)}`,
      `${reason(review.reason)} · ${tr("이번","This review")} ${minutes(review.granted_minutes)} / ${tr("누적","Total")} ${minutes(review.extension_minutes)} · ${minutes(review.previous_plan)} → ${minutes(review.planned_minutes)}`]);
    if(!reviews.length)rows.push([tr("연장 검토 이력","Extension reviews"),missing]);
    if(reviews.length>12 || unique.length>12 || history?.dropped)rows.push([tr("표시 범위","Displayed history"),
      `${tr("각 최근 12건","Latest 12 of each")} · ${tr("이전 요약 제외","Older reviews dropped")} ${history?.dropped ?? 0}`]);
    return {available:reviews.length>0 || unique.length>0,latest,rows};
  }

  // Build saved stop fields for every cycle view. Related: runtime.py, storage.py, test_cycle_frontend.cjs.
  predictionStopRows(record, unit) {
    const english=/^en(?:-|$)/i.test(this._hass?.language || this._hass?.locale?.language || "");
    const tr=(ko,en)=>english?en:ko, numeric=Number.isFinite, factor=unit==="°F"?1.8:1;
    const temperature=value=>numeric(value)?`${(value*factor+(unit==="°F"?32:0)).toFixed(1)} ${unit}`:"—";
    const delta=value=>numeric(value)?`${(value*factor).toFixed(2)} ${unit}`:null;
    const minutes=value=>numeric(value)?`${value.toFixed(2)}${english?" min":"분"}`:null;
    const list=[];
    const row=(ko,en,value)=>{
      if(value===null || value===undefined || value==="")return;
      list.push([null,tr(ko,en),value]);
    };
    const control=record?.off_control;
    if(control){
      const actions={early_off:["예정 시각보다 일찍 정지","Stopped before schedule"],plan_off:["기존 OFF 계획에 따라 정지","Stopped on schedule"],
        base_control:["기본 온도 제어","Basic temperature control"],override_off:["우선 제어로 정지","Control override OFF"],
        extend_plan:["예약 연장","Schedule extended"],keep_plan:["기존 OFF 계획 유지","Scheduled stop retained"],buffered:["명령 대기","Command deferred"]};
      const reasons={EXTENSION_LIMIT:["누적 연장 한도 도달","Extension limit reached"],MAXIMUM_RUNTIME_LIMIT:["최대 연속 가동시간 제한","Maximum runtime limit"],
        BELOW_MEASURED_RUNTIME:["실측 근거의 최소 가동시간 대기","Waiting for the measured runtime floor"],NO_RUNTIME_PLAN:["가동시간 계획 없음","No runtime plan"],
        BELOW_TARGET:["예상 최고온도가 목표 미만","Predicted peak below target"],INVALID_DURATION_OR_INPUT:["가동시간 또는 입력 조건 미충족","Duration or input unavailable"],
        TOO_FEW_CYCLES:["완료 표본 3회 미만","Fewer than three cycles"],NO_NEARBY_CYCLES:["유사 가동시간 표본 없음","No similar durations"],
        NO_DURATION_BRACKET:["현재 가동시간에서 공통곡선 보간 불가","Cannot interpolate at this duration"]};
      row("정지 판단","Stop decision",actions[control.action] && tr(...actions[control.action]));
      row("판단 사유","Reason",reasons[control.reason]?tr(...reasons[control.reason]):null);
      if(control.forecast_available===false)row("잔열 예측","Residual forecast",tr("잔열 예측 보류","Residual prediction withheld"));
      const initial=control.original_planned_minutes ?? control.planned_minutes;
      row("초기 가동 계획","Initial runtime",minutes(initial));
      if(numeric(control.planned_minutes) && control.planned_minutes!==initial)row("최종 가동 계획","Final runtime",minutes(control.planned_minutes));
      const limits=control.reserved_runtime_shutdown_limits ?? control.runtime_shutdown_limits;
      row("모델 계산값","Model estimate",minutes(limits?.model_minutes));
      const plannedBy={model:["모델 계산값","Model estimate"],shortfall:["목표 미달 보정","Target shortfall adjustment"],
        configured_minimum:["설정 최소 가동시간","Configured minimum runtime"],average_floor:["평균 가동시간 하한","Average runtime floor"],
        measured_support:["실측 가동시간 하한","Measured runtime floor"],long_term_bracket:["장기 학습 가동시간 하한","Long-term runtime floor"]};
      row("계획 적용 기준","Runtime basis",plannedBy[limits?.planned_by] && tr(...plannedBy[limits.planned_by]));
      if(limits?.shortfall_relief_minutes>0)row("미달 보정 하한 완화","Shortfall floor relief",minutes(limits.shortfall_relief_minutes));
      row("누적 연장","Total extension",minutes(control.extension_minutes));
      row("연장 한도","Extension limit",minutes(control.extension_limit));
      row("남은 연장","Remaining extension",minutes(control.extension_remaining));
      row("공통곡선 대비 부족","Common curve lag",delta(control.common_gap));
      row("공통곡선 누적 연장","Common curve extension",minutes(control.common_extension));
      row("동적 역산 누적 연장","Dynamic extension",minutes(control.dynamic_extension));
      for(const [label,value] of this.reservationEvidence(control).rows)list.push([null,label,value]);
      row("예상 미달","Peak deficit",delta(control.peak_deficit));
      if(numeric(control.workday_target))row("출근 전 목표","Workday peak",temperature(control.workday_target));
      if(numeric(control.normal_target))row("일반 목표","Regular peak",temperature(control.normal_target));
      if(Number.isInteger(control.comparable_cycles))row("유사 사례","Comparable cycles",`${control.comparable_cycles}${english?"":"회"}`);
      if(Number.isInteger(limits?.accepted_cycles))row("누적 학습","Accepted cycles",`${limits.accepted_cycles}${english?"":"회"}`);
    }
    if(numeric(record?.advance_minutes)){
      const extension=control?.extension_minutes || 0;
      const timing=value=>Math.abs(value)<.05?tr("예약과 동일","On schedule")
        : `${Math.abs(value).toFixed(1)}${english?" min ":"분 "}`+(value>0?tr("일찍 정지 요청","before schedule"):tr("늦게 정지 요청","after schedule"));
      row("초기 예약 대비","Relative to initial schedule",timing(record.advance_minutes-extension));
      if(extension)row("최종 예약 대비","Relative to final schedule",timing(record.advance_minutes));
    }
    if(!list.length)row("계산 근거","Evidence",tr("기록 없음","No record"));
    return list;
  }

  // Normalize saved cycle evidence once for latest details and historical summaries/details. Related: curve_api.py, panel.en.js.
  predictionCycleView(cycle, record, unit) {
    const english=/^en(?:-|$)/i.test(this._hass?.language || this._hass?.locale?.language || "");
    const tr=(ko,en)=>english?en:ko, numeric=Number.isFinite, factor=unit==="°F"?1.8:1;
    const status=this.predictionHistoryStatus;
    const missing=status==="loading"?tr("기록 조회 중","Loading records"):status==="ready"?tr("기록 없음","No record"):tr("정보 없음","Unavailable");
    const temperature=value=>numeric(value)?`${(value*factor+(unit==="°F"?32:0)).toFixed(1)} ${unit}`:missing;
    const signed=value=>numeric(value)?`${value>0?"+":""}${(value*factor).toFixed(2)} ${unit}`:tr("비교 기록 없음","No comparable runs");
    const timestamp=value=>{
      const date=new Date(typeof value==="number"?value*1000:value);
      return value && Number.isFinite(date.getTime())?new Intl.DateTimeFormat(english?"en-GB":"ko-KR",{
        timeZone:this._hass?.config?.time_zone||"Asia/Seoul",month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit",hour12:false,
      }).format(date):missing;
    };
    const predicted=afhPrimaryPeak(record) ?? cycle?.analysis?.sunrise_prediction?.predicted_peak
      ?? (cycle?.accepted===false?cycle.analysis?.sunrise_peak_excess?.predicted_peak:null);
    const actual=cycle?.peak_temperature ?? record?.actual_peak;
    const difference=numeric(predicted) && numeric(actual)?predicted-actual:null;
    // Keep dev confirmation diagnostics separate from original control forecasts. Related: runtime.py, storage.py.
    const diagnostic=record?.diagnostic_forecast;
    const forecastText=!numeric(predicted) && numeric(diagnostic?.predicted_peak)
      ? `${temperature(diagnostic.predicted_peak)} · ${tr("진단용","diagnostic")}`:temperature(predicted);
    const measured=numeric(actual)?temperature(actual):cycle?.accepted===false?tr("미확정","Unconfirmed"):missing;
    const duration=numeric(cycle?.heating_duration_minutes) && cycle.heating_duration_minutes>=0
      ? `${cycle.heating_duration_minutes.toFixed(1)}${english?" min":"분"}`:missing;
    const exclusion=cycle?.end_reason==="NEXT_ON_BEFORE_PEAK"?tr("최고점 확인 전 재난방","Restart before peak confirmation")
      : english?cycle?.quality_reason||"Excluded":this.cycleReason(cycle?.quality_reason);
    const result=cycle?.accepted===true?tr("반영","Included"):cycle?.accepted===false?tr("제외 · ","Excluded · ")+exclusion:missing;
    const change=numeric(cycle?.start_temperature) && numeric(cycle?.off_temperature)?cycle.off_temperature-cycle.start_temperature:null;
    const target=record?.decision_target ?? cycle?.target_peak_temperature;
    const outcomes={overshoot:tr("초과","Over"),within:tr("적정","Within"),undershoot:tr("미달","Under")};
    const outcome=Object.hasOwn(outcomes,cycle?.stop_target_outcome)?outcomes[cycle.stop_target_outcome]:null;
    const model=AFH_OFF_MODEL_LABELS[afhForecastModel(record)];
    const prediction=[
      ["model",tr("예측 모델","Prediction model"),model?model+(record?.off_learning_source==="long_term" && (!afhPeakSnapshot(record.primary_forecast) || record.primary_forecast.model===record.off_model)?tr(" · 장기 학습"," · Long-term learning"):""):missing],
      ["target",tr("목표온도","Target temperature"),temperature(target)],
      ["forecast",tr("당시 예상 최고 온도","Forecast peak at stop"),forecastText],
      ["peak",tr("실측 최고 온도","Measured peak temperature"),measured],
      ["difference",tr("예측 오차 (예상 − 실제)","Prediction error (predicted − measured)"),signed(difference)],
      ["residual",tr("잔열 상승량","Temperature rise from residual heat"),numeric(cycle?.residual_rise)?`${(cycle.residual_rise*factor).toFixed(2)} ${unit}`:missing],
      ["stop_error",tr("정지 오차 (실제 − 기준)","Stop error (measured − threshold)"),numeric(cycle?.stop_target_error) && outcome?`${signed(cycle.stop_target_error)} · ${outcome}`:tr("비교 불가","Unavailable")],
    ];
    if(afhPeakSnapshot(record?.runtime_forecast) && afhForecastModel(record)!=="runtime")
      prediction.push(["runtime_forecast",tr("가동시간 예측 (보조)","Runtime forecast (secondary)"),temperature(record.runtime_forecast.predicted_peak)]);
    if(numeric(diagnostic?.predicted_peak))prediction.push(["diagnostic",
      diagnostic.source==="stop_decision"?tr("종료 판단 시 진단용","Stop decision diagnostic"):tr("OFF 확인 시 진단용","Confirmation diagnostic"),
      `${temperature(diagnostic.predicted_peak)} · ${tr("목표","target")} ${temperature(diagnostic.target)}`]);
    if(numeric(cycle?.target_peak_temperature) && target!==cycle.target_peak_temperature)
      prediction.push(["stop_target",tr("당시 정지 기준","Stop target"),temperature(cycle.target_peak_temperature)]);
    if(numeric(record?.hybrid_summary_peak))
      prediction.push(["summary_peak",tr("가동합산 요약 학습 예상 최고점","Hybrid summary predicted peak"),temperature(record.hybrid_summary_peak)]);
    return {
      key:JSON.stringify([this.selectedEntry,cycle?.curve_type,cycle?.id ?? cycle?.started_at ?? record?.off_at ?? null]),
      duration,
      excluded:cycle?.accepted===false?result:null,
      summary:[[tr("정지 시각","Stopped"),timestamp(cycle?.off_at ?? record?.off_at ?? cycle?.ended_at)],
        [tr("가동시간","Runtime"),duration],[tr("예상","Predicted"),forecastText],
        [tr("실제","Actual"),measured],[tr("오차","Error"),numeric(difference)?signed(difference):tr("비교 불가","Unavailable")]],
      groups:[
        ["run",tr("운전 요약","Run summary"),[
          ["period",tr("난방 구간","Heating period"),`${timestamp(cycle?.started_at)} → ${timestamp(cycle?.off_at ?? record?.off_at)}`],
          ["change",tr("시작 → 정지","Start → stop"),numeric(change)?`${temperature(cycle.start_temperature)} → ${temperature(cycle.off_temperature)} (${change>0?"+":""}${(change*factor).toFixed(1)} ${unit})`:missing],
          ["duration",tr("실제 가동시간","Actual runtime"),duration],["peak_at",tr("최고점 시각","Peak time"),timestamp(cycle?.peak_at)],
        ]],
        ["prediction",tr("예측 결과","Prediction results"),prediction],
        ["decision",tr("정지 판단 상세","Stop decision details"),this.predictionStopRows(record,unit)],
        ["learning",tr("학습 정보","Learning information"),[["result",tr("학습 반영","Learning status"),result]]],
      ],
    };
  }

  // Reuse one detail template and retain nested disclosure state for the same cycle. Related: panel.en.js, test_cycle_frontend.cjs.
  renderPredictionCycle(root, view) {
    if(!root.firstElementChild)root.innerHTML=`<div class="cycle-summary-grid">
      <section data-cycle-section="run"><h3></h3><dl></dl></section>
      <section data-cycle-section="prediction"><h3></h3><dl></dl></section></div>
      <details class="cycle-decision" data-cycle-section="decision"><summary></summary><dl></dl></details>
      <section class="cycle-learning" data-cycle-section="learning"><h3></h3><dl></dl></section>`;
    if(root.recordKey!==view.key)root.querySelector(".cycle-decision").open=false;
    root.recordKey=view.key;
    for(const [key,title,rows] of view.groups){
      const section=root.querySelector(`[data-cycle-section="${key}"]`);
      section.querySelector(key==="decision"?"summary":"h3").textContent=title;
      const nodes=[];
      for(const [name,label,value] of rows){
        const term=document.createElement("dt"),amount=document.createElement("dd");
        term.textContent=label;amount.textContent=value;
        if(name)amount.dataset.cycleValue=name;
        nodes.push(term,amount);
      }
      section.querySelector("dl").replaceChildren(...nodes);
    }
  }

  // Compare original saved forecasts without recalculating with newer learning; related: runtime.py.
  drawPredictionHistory() {
    const root=this.shadowRoot.querySelector("#prediction");
    if(!root)return;
    const numeric=value=>typeof value==="number" && Number.isFinite(value);
    const unit=this._hass?.config?.unit_system?.temperature || "°C",factor=unit==="°F"?1.8:1;
    const timestamp=value=>{const date=new Date(typeof value==="number"?value*1000:value);return value && Number.isFinite(date.getTime())?new Intl.DateTimeFormat("ko-KR",{timeZone:this._hass?.config?.time_zone||"Asia/Seoul",month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit",hour12:false}).format(date):"기록 없음";};
    const status=this.predictionHistoryStatus;
    const accuracy=this.predictionHistory?.accuracy;
    this.drawDashboardCycleCharts(this.dashboardCycleHistoryStatus, unit, factor, timestamp, numeric);
    // Reuse the selected room's saved OFF evidence; related: curve_storage.py.
    const storedLatest = (this.predictionHistory?.cycles || []).reduce((previous, cycle) => {
      const offAt = Date.parse(cycle.off_at);
      return numeric(offAt) && (!previous || offAt > previous.offAt) ? {offAt, cycle} : previous;
    }, null)?.cycle;
    // Keep the run summary and OFF diagnostics on the same recorded transition. Related: runtime.py, curve_storage.py.
    const selected=this.selectedState();
    const available=selected && !["unknown","unavailable"].includes(selected.state) && this._hass?.connection?.connected!==false;
    const snapshot=available?selected.attributes?.last_off_prediction:null;
    const storedOffAt=Date.parse(storedLatest?.off_at)/1000;
    const newerSnapshot=numeric(snapshot?.off_at) && numeric(storedOffAt) && snapshot.off_at>storedOffAt+30;
    const latest=newerSnapshot?null:storedLatest;
    const matchingSnapshot=snapshot && (!storedLatest || newerSnapshot
      || (numeric(snapshot.off_at) && numeric(storedOffAt) && Math.abs(snapshot.off_at-storedOffAt)<=30));
    // Resolve evidence once so the latest card and its history row cannot disagree. Related: runtime.py, curve_storage.py.
    const latestComparison=available?selected.attributes?.last_peak_comparison:null;
    const recordFor=cycle=>{
      const saved=cycle?.analysis?.prediction_comparison ?? cycle?.analysis?.off_snapshot;
      const off=Date.parse(cycle?.off_at)/1000;
      const matches=record=>numeric(off) && numeric(record?.off_at) && Math.abs(off-record.off_at)<=30;
      const completed=cycle===storedLatest && cycle?.accepted!==false && matches(latestComparison)?latestComparison:null;
      const retained=cycle===storedLatest && matches(snapshot)?snapshot:null;
      return saved || completed || retained?{...completed,...saved,...retained}:null;
    };
    const comparison=latest?recordFor(latest):matchingSnapshot?snapshot:null;
    const latestView=this.predictionCycleView(latest,comparison,unit);
    this.renderPredictionCycle(root.querySelector(".previous-stop .prediction-cycle"),latestView);
    const previousRuntime = root.querySelector('[data-previous-run="true"] [data-prediction="live-runtime"]');
    if (previousRuntime) {
      previousRuntime.textContent = status === "loading" || numeric(latest?.heating_duration_minutes) ? latestView.duration : "기록 없음";
    }
    const retention = root.querySelector(".history-retention");
    retention.textContent = afhRetentionText(this.predictionHistory);
    retention.hidden = !retention.textContent;
    root.querySelector(".prediction-history-refresh").disabled=!this.predictionHistoryKey || status==="loading";
    root.querySelector(".prediction-comparison-status").textContent=({idle:"예측 분석을 열면 기록을 조회합니다.",loading:"자체 난방 기록을 읽는 중입니다…",unavailable:"자체 기록 저장소를 사용할 수 없습니다.",error:"기록을 조회하지 못했습니다. 새로고침으로 다시 시도해 주세요."})[status] || (!this.predictionHistory?.cycles.length?"저장된 난방 기록이 없습니다.":"회차를 펼치면 시각과 가동시간을 확인할 수 있습니다.");
    root.querySelector('[data-accuracy="count"]').textContent=status==="ready" && Number.isInteger(accuracy?.count)
      ? (this.panelEnglish ? String(accuracy.count) : accuracy.count+"회") : "—";
    root.querySelector('[data-accuracy="mae"]').textContent=status!=="ready"?"—":accuracy?.count > 0 && numeric(accuracy.mean_absolute_error)?`${(accuracy.mean_absolute_error*factor).toFixed(2)} ${unit}`:"비교 기록 없음";
    const accuracyList = root.querySelector(".model-scores");
    accuracyList.querySelectorAll("[data-model-accuracy]").forEach(node => node.remove());
    const locale = this._hass?.language || this._hass?.locale?.language || "";
    const english = /^en(?:-|$)/i.test(locale);
    // Keep the retained stop outcome separate from forecast accuracy; related: curve_storage.py.
    const stopAccuracy = this.predictionHistory?.stop_accuracy;
    if (stopAccuracy && stopAccuracy.overshoot + stopAccuracy.within + stopAccuracy.undershoot > 0) {
      const term = document.createElement("dt"), amount = document.createElement("dd");
      term.dataset.modelAccuracy = amount.dataset.modelAccuracy = "stop_accuracy";
      term.textContent = english ? "Retained predictive stops" : "보존된 예측 정지 성과";
      const {overshoot, within, undershoot, mean_overshoot: mean} = stopAccuracy;
      amount.textContent = english ? `Over ${overshoot} · Within ${within} · Under ${undershoot}`
        : `초과 ${overshoot}회 · 적정 ${within}회 · 미달 ${undershoot}회`;
      if (numeric(mean)) {
        const value = `${(mean * factor).toFixed(2)} ${unit}`;
        amount.textContent += english ? ` · Mean overshoot ${value}` : ` · 평균 초과폭 ${value}`;
      }
      accuracyList.append(term, amount);
    }
    const coverage = this.predictionHistory?.residual_coverage;
    if (numeric(coverage?.predicted) && numeric(coverage?.withheld)) {
      const term=document.createElement("dt"),amount=document.createElement("dd");
      term.dataset.modelAccuracy=amount.dataset.modelAccuracy="residual_coverage";
      term.textContent="보존 회차의 잔열 예측 범위";
      amount.textContent=english ? `Predicted: ${coverage.predicted} · Withheld: ${coverage.withheld}`
        : `예측 ${coverage.predicted}회 · 보류 ${coverage.withheld}회`;
      accuracyList.append(term,amount);
    }
    for (const [model, label] of Object.entries(AFH_OFF_MODEL_LABELS)) {
      const stats = this.predictionHistory?.accuracy_by_model?.[model];
      if (!(stats?.count > 0) || !numeric(stats.mean_absolute_error)) continue;
      const term = document.createElement("dt"), amount = document.createElement("dd");
      term.dataset.modelAccuracy = amount.dataset.modelAccuracy = model;
      term.textContent = label;
      amount.textContent = `${(stats.mean_absolute_error * factor).toFixed(2)} ${unit} · ${stats.count}회`;
      accuracyList.append(term, amount);
    }
    const paired = this.predictionHistory?.hybrid_summary_accuracy;
    if(numeric(paired?.hybrid_paired?.mean_absolute_error) && numeric(paired?.hybrid_summary?.mean_absolute_error)){
      const term=document.createElement("dt"),amount=document.createElement("dd");
      term.dataset.modelAccuracy=amount.dataset.modelAccuracy="hybrid_summary";
      term.textContent="가동합산 동일 회차 비교";
      const error=model=>(paired[model].mean_absolute_error*factor).toFixed(2);
      amount.textContent=`기존 ${error("hybrid_paired")} · 요약 학습 ${error("hybrid_summary")} ${unit} · ${paired.hybrid_summary.count}회`;
      accuracyList.append(term,amount);
    }
    accuracyList.parentElement.hidden = !accuracyList.childElementCount;
    root.querySelector(".previous-stop").hidden = !latest && !comparison;
    const rows=root.querySelector(".prediction-history-rows");
    const signature=JSON.stringify([this.selectedEntry,this.predictionHistory,snapshot,latestComparison,status,unit,this._hass?.config?.time_zone,locale]);
    if(rows.historySignature===signature)return;
    rows.historySignature=signature;
    const existing=new Map([...rows.children].map(node=>[node.cycleKey,node]));
    const ordered=[];
    const stopTime = cycle => Date.parse(cycle.off_at || cycle.ended_at);
    for(const cycle of [...(this.predictionHistory?.cycles||[])].sort((a,b)=>stopTime(b)-stopTime(a)).slice(0,5)){
      const view=cycle===latest?latestView:this.predictionCycleView(cycle,recordFor(cycle),unit);
      const details=existing.get(view.key) || document.createElement("details");
      if(!details.firstElementChild){
        const body=document.createElement("div");body.className="prediction-cycle";
        details.append(document.createElement("summary"),body);
      }
      details.cycleKey=view.key;
      const heading=details.firstElementChild;
      heading.replaceChildren();
      for (const [label,value] of view.summary) {
        const cell=document.createElement("span"), caption=document.createElement("small");
        caption.textContent=label;
        cell.append(caption,value);
        heading.append(cell);
      }
      if (view.excluded) {
        const reason=document.createElement("small");
        reason.textContent=view.excluded;
        heading.firstChild.append(reason);
      }
      this.renderPredictionCycle(details.querySelector(".prediction-cycle"),view);
      ordered.push(details);
    }
    rows.replaceChildren(...ordered);
  }

  // Completed comparisons own their predictions/errors; confidence needs matching OFF metadata.
  // Related: runtime.py last_peak_comparison, last_off_prediction and storage.py snapshots.
  renderCompletedCycle(state, unit) {
    const root = this.shadowRoot.querySelector(".completed-cycle");
    if (!root) return;
    const record = state?.attributes?.last_peak_comparison;
    const numeric = value => typeof value === "number" && Number.isFinite(value);
    const timestamp = value => numeric(value) && value > 0 && value * 1000 <= 8640000000000000;
    const valid = record && typeof record === "object" && !Array.isArray(record) && numeric(record.actual_peak);
    root.querySelector(".cycle-result").hidden = !valid;
    const status = root.querySelector(".cycle-status");
    status.textContent = !valid ? "완료된 사이클 기록이 없습니다." : ["unavailable","unknown"].includes(state.state) ? "현재 항목은 사용할 수 없습니다. 아래는 저장된 과거 완료 결과입니다." : "";
    status.hidden = !status.textContent;
    if (!valid) return;
    // Nested runtime diagnostics remain Celsius even when HA displays Climate values in Fahrenheit.
    const fahrenheit = unit === "°F";
    const temperature = value => numeric(value) ? `${(fahrenheit ? value * 9 / 5 + 32 : value).toFixed(1)} ${unit}` : "—";
    const errorText = value => {
      if (!numeric(value)) return "—";
      const converted = fahrenheit ? value * 9 / 5 : value;
      const rounded = Number(converted.toFixed(1));
      return `${rounded > 0 ? "+" : ""}${rounded.toFixed(1)} ${unit}`;
    };
    root.querySelector(".cycle-actual").textContent = temperature(record.actual_peak);
    const formatTime = value => timestamp(value) ? new Intl.DateTimeFormat("ko-KR",{timeZone:this._hass?.config?.time_zone || "Asia/Seoul",year:"numeric",month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit",hour12:false}).format(new Date(value*1000)) : "기록 없음";
    for (const field of ["off_at","peak_at","completed_at"]) root.querySelector(`[data-cycle-time="${field}"]`).textContent = formatTime(record[field]);
    const off = state.attributes.last_off_prediction;
    for (const model of ["curve"]) {
      const prediction = model==="curve"?afhPrimaryPeak(record):record.predictions?.[model];
      // Confidence belongs to the recorded control model, not an independently selected representative.
      // Related: runtime.py raw control feedback and primary_forecast display snapshots.
      const changed=afhPeakSnapshot(record.primary_forecast) && record.primary_forecast.model!==record.off_model;
      const confidence = numeric(prediction) && !changed ? record.confidences?.[model] : null;
      root.querySelector(`[data-cycle="${model}-prediction"]`).textContent = temperature(prediction);
      root.querySelector(`[data-cycle="${model}-error"]`).textContent = numeric(prediction) ? errorText(model==="curve" && afhPeakSnapshot(record.primary_forecast)?prediction-record.actual_peak:record.errors?.[model]) : "—";
      root.querySelector(`[data-cycle="${model}-confidence"]`).textContent = numeric(confidence) && confidence >= 0 && confidence <= 1 ? `${Math.round(confidence*100)}% (${record.comparison_counts?.[model] ?? 0}회)` : "평가 데이터 부족";
    }
    root.querySelector(".cycle-note").textContent = `검증 점수는 해당 예측 전에 완료된 Peak 비교의 절대 오차와 표본 수로 계산합니다. 확률값이 아닌 참고용 점수입니다. 오차 = 예측 − 실제 · ${off ? "새 예측의 점수는 예측 분석에 표시됩니다." : "예측 비교 데이터가 없습니다."}`;
  }

  // Refresh visible analysis every five minutes; read compressed lu/a/s or ordinary HA states.
  // Related: climate.py heater_confirmed_on and HA history/history_during_period.
  startGraphLifecycle() {
    clearInterval(this.historyTimer);
    this.historyTimer = setInterval(() => {
      if (document.visibilityState !== "hidden" && this.activeTab === "dashboard"
          && this.historyKey && this.historyStatus !== "loading") this.loadHistory();
      this.refreshVisibleLearning();
      if (document.visibilityState !== "hidden" && ["dashboard","prediction"].includes(this.activeTab)) this.loadPredictionHistory();
    }, 300000);
    this.historyObserver?.disconnect();
    this.historyObserver = new ResizeObserver(() => {this.positionCycleDetail();this.drawHistory();this.drawLearning();this.drawCycleBuckets();});
    this.shadowRoot.querySelectorAll(".history-chart,.learning-chart,.common-on,.common-cooling").forEach(chart => this.historyObserver.observe(chart));
  }

  refreshVisibleLearning() {
    if (document.visibilityState === "hidden" || !this.learningKey) return;
    if (["dashboard", "prediction", "learning"].includes(this.activeTab) && this.learningStatus !== "loading") this.loadLearning();
    if (this.activeTab === "learning" && this.cyclesStatus !== "loading") this.loadCycles();
  }

  // Refresh only the visible tab without rebuilding the panel; related: graph lifecycle and curve API.
  refreshPanelData() {
    this.renderState();
    if (["dashboard", "prediction"].includes(this.activeTab)) {
      if (this.activeTab === "dashboard" && this.historyStatus !== "loading") this.loadHistory();
      this.loadPredictionHistory();
    }
    this.refreshVisibleLearning();
  }

  // Keep download/reset actions scoped to their analysis tab; related: selectTab and panel.en.js.
  syncRoomActions() {
    // The initial tab is selected before toolbar construction. Related: connectedCallback.
    this.setResetOpen?.(false);
    for (const [selector, tab] of [[".prediction-download","prediction"],[".learning-download","learning"],[".room-more","learning"]]) {
      const button = this.shadowRoot.querySelector(selector);
      if (button) button.hidden = this.activeTab !== tab;
    }
  }

  // Query persisted in-memory buckets instead of adding high-volume sensor attributes.
  // Related: curve_api.py read permission checks and curve_memory.py five-minute deltas.
  syncLearning() {
    const entry = this.registry.find(item => item.unique_id === this.selectedEntry);
    const state = this.selectedState();
    const valid = this.isConnected && this.registryStatus === "ready" && entry && state && this._hass?.connection?.connected !== false;
    const key = valid ? JSON.stringify([entry.unique_id,entry.entity_id,state.state, state.attributes?.heater_confirmed_on, this.generation,this._hass?.config?.unit_system?.temperature]) : null;
    if (key === this.learningKey) return;
    this.learningKey = key;
    this.learningRequest += 1;
    this.learningData = null;
    this.learningStatus = "idle";
    this.cyclesRequest += 1;this.cyclesData=null;this.cyclesQueryKey=null;this.cyclesStatus="idle";this.selectedCycle=null;
    this.naturalData=null;this.naturalStatus="idle";this.naturalOffset=0;this.naturalRequest=(this.naturalRequest||0)+1;
    this.drawLearning();
    this.drawCycleAnalysis();
    if (key) {this.loadLearning();if(this.activeTab==="learning")this.loadCycles();}
  }

  // Only target the button belonging to the selected config entry; related: button.py and entity_naming.py.
  learningResetTarget() {
    const entry = this.registry.find(item => item.unique_id === this.selectedEntry);
    const climate = this.selectedState();
    if (!this.isConnected || this.registryStatus !== "ready" || this._hass?.connection?.connected === false
        || !entry?.config_entry_id || !climate || ["unknown", "unavailable"].includes(climate.state)
        || climate.attributes?.heater_confirmed_on !== false || climate.attributes?.heater_command_pending !== null) return null;
    const matches = (this.learningResetRegistry || []).filter(item => item.config_entry_id === entry.config_entry_id
      && item.unique_id === `${entry.config_entry_id}_learning_reset`);
    if (matches.length !== 1) return null;
    const target = matches[0].entity_id;
    const state = this._hass.states?.[target];
    // HA buttons may have no press timestamp yet, so an unknown button state is normal.
    return state && state.state !== "unavailable" ? target : null;
  }

  renderLearningReset() {
    const button = this.shadowRoot.querySelector(".learning-reset");
    if (!button) return;
    const target = this.learningResetTarget();
    const dialog = this.shadowRoot.querySelector(".learning-reset-dialog");
    if (dialog.open && (!target || this.learningResetConfirmation?.target !== target
        || this.learningResetConfirmation?.entry !== this.selectedEntry)) dialog.close("cancel");
    button.disabled = !target || Boolean(this.learningResetBusy);
    button.title = target ? "" : "히터 OFF가 확인되고 스위치 명령이 끝나면 사용할 수 있습니다.";
    const result = this.learningResetResult;
    this.shadowRoot.querySelector(".learning-reset-status").textContent = this.learningResetBusy?.entry === this.selectedEntry
      ? "학습을 초기화하는 중입니다…" : result?.entry === this.selectedEntry ? result.message : "";
  }

  confirmLearningReset() {
    const target = this.learningResetTarget();
    const dialog = this.shadowRoot.querySelector(".learning-reset-dialog");
    if (!target || this.learningResetBusy || dialog.open) return;
    this.learningResetConfirmation = {target, entry:this.selectedEntry, generation:this.generation};
    dialog.querySelector(".learning-reset-room").textContent = this.selectedState().attributes?.friendly_name || "선택한 기기";
    dialog.returnValue = "";
    dialog.showModal();
  }

  async resetLearning(request) {
    const sameContext = () => this.isConnected && request.generation === this.generation && request.entry === this.selectedEntry;
    if (this.learningResetBusy || !sameContext() || this.learningResetTarget() !== request.target) return;
    this.learningResetBusy = request;
    this.learningResetResult = null;
    this.renderLearningReset();
    try {
      await this._hass.callService("button", "press", {entity_id:request.target});
      if (!sameContext()) return;
      this.learningResetResult = {entry:request.entry, message:"학습 데이터를 초기화했습니다."};
      this.learningKey = null;
      this.syncLearning();
      this.predictionHistoryKey = null;
      this.syncPredictionHistory();
    } catch {
      if (sameContext()) this.learningResetResult = {entry:request.entry, message:"학습을 초기화하지 못했습니다. 히터 상태와 권한을 확인해 주세요."};
    } finally {
      this.learningResetBusy = null;
      this.renderLearningReset();
    }
  }

  // Refresh the comparison and baseline together after a room-scoped read. Related: curve_api.py.
  renderStateAfterLearning() {
    this.drawLearning();
    const state=this.selectedState();
    this.renderPrediction(state,!state || ["unavailable","unknown"].includes(state.state),this._hass?.config?.unit_system?.temperature || "°C");
  }

  async loadLearning() {
    if (!this.learningKey || !this.isConnected) return;
    const key = this.learningKey, request = ++this.learningRequest;
    const entry = this.registry.find(item => item.unique_id === this.selectedEntry);
    this.learningStatus = "loading";
    this.drawLearning();
    let timeout;
    try {
      // Bound the independent cooling read without delaying curve memory or accepting late results.
      // Related: curve_api.py, callWebSocketWithTimeout and test_common_cooling_frontend.cjs.
      const coolingRequest=this.callWebSocketWithTimeout({type:"adaptive_floor_heating/cooling_chart",entity_id:entry.entity_id}).catch(()=>({status:"error"}));
      const result = await Promise.race([
        this._hass.callWS({type:"adaptive_floor_heating/curve_memory",entity_id:entry.entity_id}),
        new Promise((resolve,reject) => {timeout=setTimeout(()=>reject(new Error("timeout")),15000);}),
      ]);
      if (key!==this.learningKey || request!==this.learningRequest || !this.isConnected) return;
      this.learningData = result?.status === "ready" ? {...result, cooling_chart:{status:"loading"}} : null;
      this.learningStatus = result?.status === "ready" ? "ready" : "unavailable";
      if(this.learningData)coolingRequest.then(cooling=>{
        if(key!==this.learningKey || request!==this.learningRequest || !this.isConnected || !this.learningData)return;
        this.learningData.cooling_chart=cooling;
        this.drawCommonCooling();
      });
    } catch {
      if (key!==this.learningKey || request!==this.learningRequest || !this.isConnected) return;
      this.learningData = null;
      this.learningStatus = "error";
    } finally {
      clearTimeout(timeout);
      // Observations can still be read when curve memory is unavailable. Related: curve_api.py.
      if (key===this.learningKey && request===this.learningRequest && this.isConnected) {
        if(this.learningData || this.learningKind==="NATURAL_COOLING")this.loadNaturalCooling(true);
        this.renderStateAfterLearning();
      }
    }
  }

  // Read and render passive observations without calling control services. Related: natural_cooling.py, curve_api.py.
  async loadNaturalCooling(reset=false) {
    if(!this.learningKey || !this.isConnected)return;
    const key=this.learningKey,request=this.naturalRequest=(this.naturalRequest||0)+1;
    const entry=this.registry.find(item=>item.unique_id===this.selectedEntry);
    if(!entry)return;
    if(reset)this.naturalOffset=0;
    // Update the count without replacing another kind's selection. Related: drawCycleAnalysis, curve_api.py.
    this.naturalStatus="loading";this.drawCycleAnalysis(this.learningKind!=="NATURAL_COOLING");
    try {
      const query={type:"adaptive_floor_heating/curve_cycles",entity_id:entry.entity_id,natural_cooling:true,limit:30,offset:this.naturalOffset||0};
      if(!reset && this.naturalData?.snapshot!==undefined)query.snapshot=this.naturalData.snapshot;
      const data=await this.callWebSocketWithTimeout(query);
      if(key!==this.learningKey || request!==this.naturalRequest || !this.isConnected)return;
      if(data?.status!=="ready" || !Array.isArray(data.records) || !Number.isInteger(data.total) || !Number.isInteger(data.snapshot))throw Error("unavailable");
      this.naturalData=data;this.naturalStatus="ready";
    } catch {
      if(key!==this.learningKey || request!==this.naturalRequest || !this.isConnected)return;
      this.naturalData=null;this.naturalStatus="error";
    }
    this.drawCycleAnalysis(this.learningKind!=="NATURAL_COOLING");
  }

  // Show one pre-ON record in the existing list and detail panes. Related: curve_api.py, test_natural_cooling_frontend.cjs.
  drawNaturalCooling() {
    if(this.learningKind!=="NATURAL_COOLING")return;
    const root=this.shadowRoot.querySelector("#learning");
    const en=/^en(?:-|$)/i.test(this._hass?.language||this._hass?.locale?.language||""),tr=(ko,english)=>en?english:ko;
    const records=root.querySelector(".analysis-list"),pages=root.querySelector(".natural-pages");
    const pane=root.querySelector(".analysis-detail"),detail=pane.querySelector(".analysis-detail-body");
    const workspace=root.querySelector(".analysis-workspace");
    // Restore scroll and disclosure only for the same page and observation. Related: test_natural_cooling_frontend.cjs.
    const scroll=records.firstElementChild?.dataset.cycleKey===this.naturalData?.records[0]?.cycle_id ? records.scrollTop : 0;
    workspace.append(pane);
    const data=this.naturalData,rows=data?.records||[],offset=this.naturalOffset||0;
    const selected=rows.find(row=>row.cycle_id===this.selectedCycle)??rows[0];
    const expanded=selected && detail.dataset.cycleKey===selected.cycle_id && detail.querySelector("details")?.open;
    this.selectedCycle=selected?.cycle_id??null;
    pane.hidden=!selected;
    workspace.classList.toggle("empty",!selected);
    records.replaceChildren();pages.replaceChildren();detail.replaceChildren();
    delete detail.dataset.cycleKey;
    const add=(parent,tag,text,cls)=>{const el=document.createElement(tag);el.textContent=text;if(cls)el.className=cls;parent.append(el);return el;};
    root.querySelector(".analysis-notice").textContent=this.naturalStatus==="loading"?tr("읽는 중…","Loading…"):
      this.naturalStatus==="error"?tr("기록을 읽지 못했습니다. 다시 시도해 주세요.","Could not read records. Try again."):
      selected?"":tr("수집된 자연냉각 기록이 없습니다.","No natural cooling records.");
    root.querySelector(".analysis-count").textContent=selected&&this.naturalStatus==="ready"
      ?tr(`전체 ${data.total}건 중 ${offset+1}–${offset+rows.length}건`,`${offset+1}–${offset+rows.length} of ${data.total} records`):"";
    const unit=this._hass?.config?.unit_system?.temperature || "°C",factor=unit==="°F"?1.8:1;
    const temp=v=>Number.isFinite(v)?`${(v*factor+(unit==="°F"?32:0)).toFixed(2)} ${unit}`:tr("기록 없음","No record");
    const stamp=v=>Number.isFinite(v)?new Date(v*1000).toLocaleString(en?"en":"ko",{timeZone:this._hass?.config?.time_zone}):"—";
    const status=row=>row.status==="complete"?tr("수집 완료","Complete"):tr("불완전","Incomplete");
    const drop=row=>Number.isFinite(row.drop)?`${(row.drop*factor).toFixed(3)} ${unit}`:"—";
    for(const row of rows){
      const button=add(records,"button","","analysis-record");
      button.type="button";button.dataset.cycleKey=row.cycle_id;
      button.setAttribute("aria-pressed",String(row===selected));
      add(button,"b",status(row)+" · "+stamp(row.started_at));
      add(button,"span",tr("총 하락량 ","Total drop ")+drop(row)+" · "+tr("평균 외기 ","Mean outdoor ")+temp(row.outdoor_mean));
      add(button,"span",[row.mode,row.preset].filter(Boolean).join(" / "));
      button.onclick=()=>{
        this.selectedCycle=row.cycle_id;
        this.drawNaturalCooling();
        records.querySelector('[aria-pressed="true"]')?.focus({preventScroll:true});
      };
    }
    this.drawNaturalPlot();
    if(selected){
      const row=selected;
      detail.dataset.cycleKey=row.cycle_id;
      const reasons={BEFORE_COLLECTION_START:tr("수집 시작 시각 이전 포함","Includes time before collection start"),OFF_WINDOW_INCOMPLETE:tr("1시간 OFF 확인 부족","Incomplete one-hour OFF observation"),MISSING_TEMPERATURE:tr("온도 누락·관측 공백","Missing temperature or observation gap"),TEMPERATURE_REBOUND:tr("온도 반등 포함","Temperature rebound"),OUTDOOR_UNAVAILABLE:tr("외기 누락","Outdoor readings missing")};
      add(detail,"span",status(row)+tr(" · 자연냉각"," · Natural cooling"),"analysis-badge");
      add(detail,"p",(row.reasons||[]).map(r=>reasons[r]||r).join(" · ")||tr("품질 사유 없음","No quality flags"),"analysis-verdict");
      const timeline=add(detail,"dl","","analysis-timeline");
      for(const [label,value] of [[tr("관측 시작","Start"),stamp(row.started_at)],[tr("난방 시작","Heating on"),stamp(row.confirmed_at)],
        [tr("총 하락량","Total drop"),drop(row)],[tr("평균 외기","Mean outdoor"),temp(row.outdoor_mean)]]){
        const step=add(timeline,"div","");add(step,"dt",label);add(step,"dd",value);
      }
      const startReason=({PREDICTIVE_START:tr("예측 난방 시작","Predictive start"),THRESHOLD_START:tr("시작 온도 기준 도달","Start threshold reached")})[row.start_reason]||row.start_reason||"—";
      add(detail,"p",[tr("시작 사유 ","Start reason ")+startReason,[row.mode,row.preset].filter(Boolean).join(" / ")].filter(Boolean).join(" · "));
      const raw=add(detail,"details","","analysis-technical");
      raw.open=Boolean(expanded);
      add(raw,"summary",tr("5분 간격 실측 기록","Five-minute observations"));
      add(raw,"p",tr("외기는 원본 보관, 향후 비교 범위 최대 ±5°C","Actual outdoor readings retained for future matching within ±5°C"),"cycle-note");
      const wrap=add(raw,"div","","analysis-table-wrap"),table=add(wrap,"table","","analysis-table"),header=add(table,"tr","");
      [tr("시각","Time"),tr("실내","Indoor"),tr("외기","Outdoor"),tr("실내 보고 시각","Indoor report time")].forEach(t=>add(header,"th",t));
      for(const p of row.points||[]){
        const line=add(table,"tr","");
        for(const value of [stamp(p.at),temp(p.temperature),temp(p.outdoor),stamp(p.report_at)])add(line,"td",value);
      }
    }
    if(data?.total>30){
      for(const [label,next,disabled] of [[tr("이전","Previous"),Math.max(0,offset-30),!offset],[tr("다음","Next"),offset+30,offset+30>=data.total]]){
        const button=add(pages,"button",label);button.disabled=disabled||this.naturalStatus==="loading";
        button.onclick=()=>{this.naturalOffset=next;this.loadNaturalCooling();};
      }
    }
    this.positionCycleDetail();
    records.scrollTop=scroll;
  }

  // Plot measured values with the learning chart's axes, leaving gaps in legacy records. Related: natural_cooling.py, panel.en.js.
  drawNaturalPlot() {
    const box=this.shadowRoot.querySelector(".analysis-curves"),chart=box.querySelector(".learning-chart");
    const en=/^en(?:-|$)/i.test(this._hass?.language||this._hass?.locale?.language||""),tr=(ko,english)=>en?english:ko;
    const row=this.naturalData?.records.find(item=>item.cycle_id===this.selectedCycle);
    const unit=this._hass?.config?.unit_system?.temperature||"°C",width=chart.clientWidth;
    const signature=JSON.stringify([this.learningKey,this.learningKind,row?.cycle_id,row?.points,unit,width,en]);
    if(chart.plotSignature===signature)return;
    chart.plotSignature=signature;chart.plotContext=null;chart.replaceChildren();
    box.querySelector("h2").textContent=tr("자연냉각 · 난방 전 60분","Natural cooling · 60 min before heating");
    const notice=box.querySelector(".learning-notice");
    notice.hidden=false;
    notice.textContent=tr("지정 시각 이후 온전한 1시간 · 기존 난방 후 관측과 겹치는 구간 제외 · 수집 전용 · 예측·학습에 사용하지 않음",
      "A complete hour after the configured start · No overlap with post-heating observation · Collection only · Not used for prediction or learning");
    if(!row||width<100)return;
    const values=(row.points||[]).map(p=>Number.isFinite(p.temperature)?unit==="°F"?p.temperature*1.8+32:p.temperature:null);
    const finite=values.filter(Number.isFinite);
    if(!finite.length)return;
    const low=Math.min(...finite),high=Math.max(...finite),pad=Math.max(.03,(high-low)*.15);
    const left=57,right=width-12,x=i=>left+i*(right-left)/12,y=v=>205-(v-low+pad)*175/(high-low+2*pad);
    const ns="http://www.w3.org/2000/svg",svg=document.createElementNS(ns,"svg");
    svg.setAttribute("viewBox",`0 0 ${width} 260`);svg.setAttribute("role","img");
    svg.setAttribute("aria-label",tr("난방 전 60분 실내온도","Indoor temperature during the preceding 60 minutes"));
    const add=(tag,attrs,text)=>{
      const node=document.createElementNS(ns,tag);
      for(const [name,value] of Object.entries(attrs))node.setAttribute(name,value);
      if(text!==undefined)node.textContent=text;
      svg.append(node);
    };
    add("text",{x:left,y:17},tr("실내온도","Indoor temperature")+" ("+unit+")");
    if(Number.isFinite(row.confirmed_at)){
      const stamp=new Date(row.confirmed_at*1000).toLocaleString(en?"en":"ko",{timeZone:this._hass?.config?.time_zone,month:"numeric",day:"numeric",hour:"2-digit",minute:"2-digit",hour12:false});
      add("text",{x:right,y:17,"text-anchor":"end"},stamp);
    }
    for(let i=0;i<4;i++){
      const v=low-pad+(high-low+2*pad)*i/3;
      add("path",{class:"grid",d:`M${left} ${y(v)}H${right}`});
      add("text",{x:left-6,y:y(v)+4,"text-anchor":"end"},v.toFixed(2));
    }
    for(let i=0;i<=12;i+=width<400?6:3)add("text",{x:x(i),y:227,"text-anchor":"middle"},i*5-60);
    add("text",{x:(left+right)/2,y:251,"text-anchor":"middle"},tr("난방 시작 기준 (분)","Minutes relative to heating start"));
    let d="";
    values.forEach((v,i)=>{
      if(v===null)return;
      d+=(Number.isFinite(values[i-1])?"L":"M")+x(i)+" "+y(v);
      add("circle",{cx:x(i),cy:y(v),r:3,fill:"var(--primary-color,#03a9f4)"});
    });
    add("path",{class:"current",d,"data-learning-series":"observed"});
    chart.append(svg);
  }

  // Match elapsed five-minute buckets only. The control comparison uses observed means, not seeded rises.
  // Related: curve_api.py, predictive_off_control.py _common_lag, test_learning_frontend.cjs.
  drawCommonHeating() {
    const box=this.shadowRoot.querySelector("#prediction .common-on");
    if(!box)return;
    const root=box.querySelector(".common-on-content"),notice=box.querySelector(".common-notice"),stats=box.querySelector(".common-result");
    const state=this.selectedState(),attrs=state?.attributes;
    const heating=attrs?.heater_confirmed_on===true && !["unavailable","unknown"].includes(state.state);
    const unit=this._hass?.config?.unit_system?.temperature || "°C",factor=unit==="°F"?1.8:1;
    const en=this.panelEnglish, tr=(ko,english)=>en?english:ko;
    const rows=Array.isArray(this.learningData?.common_on)?this.learningData.common_on.filter(p=>Number.isInteger(p?.index)&&p.index>=0 && Number.isFinite(p.rise)).sort((a,b)=>a.index-b.index):[];
    const active=heating?this.learningData?.active_heating:null;
    const previousCycle=!heating && !this.learningData?.last_heating?.rises?.length
      ?(this.learningData?.cycles||[]).find(c=>c && !["COOLING","SOLAR_GAIN"].includes(c.curve_type) && Array.isArray(c.buckets) && c.buckets.length):null;
    const previousRises=(()=>{
      if(heating)return [];
      if(Array.isArray(this.learningData?.last_heating?.rises) && this.learningData.last_heating.rises.length)return this.learningData.last_heating.rises;
      if(!previousCycle)return [];
      const onMinutes=Number.isFinite(previousCycle.heating_minutes)?previousCycle.heating_minutes:previousCycle.duration_minutes;
      const limit=Number.isFinite(onMinutes)&&onMinutes>0?Math.floor(onMinutes/5):previousCycle.buckets.length;
      const byIndex=new Map(previousCycle.buckets.filter(b=>Number.isInteger(b?.index)&&b.index>=0&&Number.isFinite(b.delta)).map(b=>[b.index,b.delta]));
      const out=[];let total=0;
      for(let i=0;i<limit;i++){if(!byIndex.has(i))break;total+=byIndex.get(i);out.push(Math.round(total*1000)/1000);}
      return out;
    })();
    const live=heating?(Array.isArray(active?.rises)?active.rises:[]):previousRises;
    const runLabel=heating?tr("이번 난방","Current run"):tr("직전 난방","Previous run");
    const plan=heating?attrs.runtime_off_plan:null;
    const width=Math.max(220,root.clientWidth);
    const key=JSON.stringify([this.learningKey,this.learningStatus,rows,heating,live,plan?.common_extension,plan?.common_gap,unit,en,width]);
    box.querySelector("button").disabled=!this.learningKey || this.learningStatus==="loading";
    if(root.plotKey===key)return;
    root.plotKey=key;
    const expanded=root.querySelector("details")?.open;
    root.replaceChildren();stats.replaceChildren();
    const messages={
      idle:tr("방을 선택하면 학습 기록을 확인합니다.","Select a room to view learned data."),
      loading:tr("공통곡선을 불러오는 중…","Loading common curve…"),
      error:tr("학습 기록 조회 실패 · 새로고침으로 다시 시도하세요.","Could not load learning history. Refresh to retry."),
      unavailable:tr("학습 저장소를 사용할 수 없습니다.","Learning storage is unavailable."),
    };
    notice.textContent=messages[this.learningStatus] || "";
    if(this.learningStatus!=="ready")return;
    const add=(parent,tag,text)=>{
      const node=document.createElement(tag);
      if(text!=null)node.textContent=text;
      parent.append(node);return node;
    };
    const fmt=value=>Number.isFinite(value)?(value*factor).toFixed(2)+" "+unit:"—";
    const metric=(name,value)=>{add(stats,"dt",name);add(stats,"dd",value);};
    const minutes=n=>n+tr("분"," min");
    const matched=rows.findLast(p=>Number.isFinite(live[p.index]) && Number.isFinite(p.observed_mean) && p.samples>0);
    if(!rows.length)notice.textContent=tr("아직 공통 난방 곡선이 없습니다. 학습이 반영되면 표시됩니다.","No common curve yet. It will appear after learning.");
    else if(!heating && !live.length)notice.textContent=tr("난방 중에는 이번 회차, 종료 후에는 직전 회차의 실측 상승량을 함께 표시합니다.","Shows the current run during heating, or the previous run after stop.");
    else if(heating && !live.length)notice.textContent=active?tr("첫 5분 관측 완료 대기","Waiting for the first complete five-minute interval"):tr("이번 난방의 유효한 실측 자료가 없습니다.","No valid measurements for this run.");
    else if(!matched)notice.textContent=tr("같은 시간대의 실측 평균이 없어 비교를 보류합니다.","No matching observed interval for comparison.");
    else {
      metric(tr("비교 시점","Comparison time"),minutes((matched.index+1)*5));
      metric(tr("실측 평균","Observed mean"),fmt(matched.observed_mean));
      metric(runLabel,fmt(matched.index in live ? live[matched.index] : null));
      metric(heating?tr("이번 난방 − 평균","Run − mean"):tr("직전 난방 − 평균","Previous − mean"),fmt(live[matched.index]-matched.observed_mean));
      if(matched.samples<3)notice.textContent=tr("해당 구간은 실측 3회 미만으로 연장 판단에 사용되지 않습니다.","Fewer than three observations. This interval cannot trigger an extension.");
    }
    if(Number.isFinite(plan?.common_extension) && plan.common_extension>0){
      metric(tr("공통곡선 누적 연장","Curve extension"),minutes(Number(plan.common_extension.toFixed(2))));
      if(Number.isFinite(plan.common_gap))metric(tr("연장 판단 당시 부족분","Lag at extension"),fmt(plan.common_gap));
    }
    // Retain separate measured segments after a restart without connecting missing observations.
    // Related: curve_api.py _heating_rises and test_learning_frontend.cjs.
    if(live.some(value=>!Number.isFinite(value)))notice.textContent=tr(
      "누락된 관측 구간은 선을 연결하지 않고 표시합니다.",
      "Missing observation intervals are shown as breaks in the line.");
    if(!rows.length && !live.length)return;
    const series=[
      [tr("공통곡선","Common curve"),"var(--primary-color,#0288d1)",rows.map(p=>[p.index,p.rise])],
      [tr("실측 평균","Observed mean"),"var(--secondary-text-color,#657588)",rows.filter(p=>p.samples>0 && Number.isFinite(p.observed_mean)).map(p=>[p.index,p.observed_mean])],
      [runLabel,"var(--warning-color,#e78227)",live.map((v,i)=>[i,v]).filter(([,v])=>Number.isFinite(v))],
    ].filter(([, ,points])=>points.length);
    if(!series.length)return;
    const svgNode=(tag,props,text)=>{
      const el=document.createElementNS("http://www.w3.org/2000/svg",tag);
      for(const [key,value] of Object.entries(props))el.setAttribute(key,value);
      if(text!=null)el.textContent=text;
      return el;
    };
    const svg=svgNode("svg",{viewBox:"0 0 "+width+" 196",role:"img","aria-label":tr("가동시간별 온도 상승량","Temperature rise by runtime")});
    root.append(svg);
    const points=series.flatMap(s=>s[2]),values=points.map(p=>p[1]*factor);
    const max=Math.max(...points.map(p=>p[0]+1)),low=Math.min(0,...values),high=Math.max(.1,...values);
    const x=i=>48+i/max*(width-74),y=v=>154-(v-low)/(high-low)*132;
    for(let i=0;i<=3;i++){
      const v=low+(high-low)*i/3;
      svg.append(svgNode("line",{x1:48,x2:width-26,y1:y(v),y2:y(v),stroke:"var(--divider-color,#e1e6ec)"}),
        svgNode("text",{x:42,y:y(v)+4,"text-anchor":"end"},v.toFixed(2)));
    }
    svg.append(svgNode("text",{x:5,y:12},unit));
    const step=Math.max(1,Math.ceil(max/(width<440?3:8)));
    for(let i=0;i<=max;i+=step)svg.append(svgNode("text",{x:x(i),y:180,"text-anchor":"middle"},minutes(i*5)));
    const legend=add(root,"div");legend.className="graph-legend";
    for(const [label,color,points] of series){
      let path="",previous=-2;
      for(const [index,value] of points){
        if(index===0)path="M"+x(0)+" "+y(0);
        path+=(index===0 || previous+1===index?" L":" M")+x(index+1)+" "+y(value*factor);
        previous=index;
      }
      const dashed=color.includes("secondary");
      svg.append(svgNode("path",{d:path,fill:"none",stroke:color,"stroke-width":2.5,"stroke-dasharray":dashed?"5 5":"none"}));
      for(const [index,value] of points){
        const dot=svgNode("circle",{cx:x(index+1),cy:y(value*factor),r:3,fill:color});
        dot.append(svgNode("title",{},label+" · "+minutes((index+1)*5)+" · "+fmt(value)));svg.append(dot);
      }
      const item=add(legend,"span"),swatch=add(item,"i");
      swatch.className="swatch";swatch.style.background=color;
      item.append(label);
    }
    if(!rows.length)return;
    const details=add(root,"details");details.open=!!expanded;
    add(details,"summary",tr("구간별 학습 데이터","Interval data"));
    add(details,"p",tr("공통곡선에는 장기 참고값이 포함될 수 있습니다. 연장 판단에는 실제 관측 평균을 사용합니다.","The common curve may include a long-term reference. Extension decisions use observed means."));
    const wrap=add(details,"div");wrap.className="analysis-table-wrap";
    const table=add(wrap,"table");table.className="analysis-table";
    const header=add(table,"tr");
    for(const title of (en?["Runtime","Common rise","Samples","Range","Long-term","Mean",runLabel]:["가동 시간","공통 변화량","ON 관측 횟수","ON 관측 범위","장기 참고값","실측 평균",runLabel]))add(header,"th",title);
    for(const point of rows){
      const row=add(table,"tr");
      const range=Number.isFinite(point.minimum)&&Number.isFinite(point.maximum)?fmt(point.minimum)+" ~ "+fmt(point.maximum):"—";
      for(const cell of [minutes((point.index+1)*5),fmt(point.rise),point.samples??"—",range,fmt(point.seed_rise),fmt(point.observed_mean),fmt(live[point.index])])add(row,"td",cell);
    }
  }

  // Plot independent completed and active post-peak evidence; related: curve_api.py, curve_storage.py.
  drawCommonCooling() {
    const box=this.shadowRoot.querySelector("#prediction .common-cooling");
    if(!box)return;
    const root=box.querySelector(".common-cooling-content"), notice=box.querySelector(".cooling-notice");
    const data=this.learningData?.cooling_chart, en=this.panelEnglish;
    const tr=(ko,english)=>en?english:ko;
    box.querySelector("button").disabled=!this.learningKey || this.learningStatus==="loading";
    const plotKey=JSON.stringify([this.learningKey,this.learningStatus,data,en,root.clientWidth,this._hass?.config?.unit_system?.temperature]);
    if(root.plotKey===plotKey)return;
    root.plotKey=plotKey;
    root.replaceChildren();
    if(this.learningStatus!=="ready" || data?.status!=="ready") {
      notice.textContent=this.learningStatus==="loading" || data?.status==="loading" ? tr("냉각 곡선을 불러오는 중…","Loading cooling curves…")
        : data?.status==="error" ? tr("냉각 곡선을 읽지 못했습니다. 새로고침으로 다시 시도하세요.","Could not read cooling curves. Refresh to retry.")
        : tr("공통 냉각 자료를 확인할 수 없습니다.","Common cooling data is unavailable.");
      return;
    }
    const valid=n=>typeof n==="number"&&Number.isFinite(n);
    const factor=this._hass?.config?.unit_system?.temperature==="°F"?1.8:1;
    const unit=this._hass?.config?.unit_system?.temperature || "°C";
    const points=values=>Array.isArray(values)&&values.length
      ? [[0,0],...values.map((value,index)=>[(index+1)*5,value]).filter(([,v])=>valid(v))] : [];
    const common=Array.isArray(data.common)?data.common.filter(p=>Array.isArray(p)&&p.length===2&&valid(p[0])&&valid(p[1])):[];
    const mean=Array.isArray(data.mean)?data.mean.filter(p=>Number.isInteger(p?.index)&&p.index>=0&&valid(p.value)&&p.samples>0):[];
    const meanPoints=mean.length?[[0,0],...mean.map(p=>[(p.index+1)*5,p.value])]:[];
    const current=points(data.current?.values), previous=points(data.previous?.values);
    const series=[
      [tr("공통 곡선","Common curve"),"var(--primary-color,#0288d1)",common],
      [tr("실측 평균","Observed mean"),"var(--secondary-text-color,#657588)",meanPoints],
      [tr("현재 냉각","Current cooling"),"var(--warning-color,#e78227)",current],
      [tr("직전 냉각","Previous cooling"),"var(--success-color,#43a047)",previous],
    ].filter(([, ,values])=>values.length>1);
    const notices=[];
    if(common.length<2)notices.push(tr("공통 냉각 곡선의 연속 학습 근거가 부족합니다.","Insufficient continuous common cooling evidence."));
    if(!mean.length)notices.push(tr("보관 중인 실측 평균 자료가 없습니다.","No retained observations for the mean."));
    if(!current.length)notices.push(tr("현재 냉각 관측이 없거나 최고점 확정 전입니다.","No current cooling observation or peak not confirmed."));
    if(!previous.length)notices.push(data.previous
      ? tr("직전 냉각의 연속 원본 관측이 없습니다.","Continuous raw observations for the previous cooling are unavailable.")
      : tr("직전 냉각 기록이 없습니다.","No previous cooling record."));
    else if(data.previous?.accepted===false)notices.push(tr("직전 냉각은 학습에서 제외된 기록입니다.","The previous cooling record was excluded from learning."));
    notices.push(tr(`실측 평균은 보관 중인 학습 반영 기록 기준 (원본 ${data.raw_retention_days}일).`,
      `Observed mean uses retained accepted records (raw retention: ${data.raw_retention_days} days).`));
    notice.textContent=notices.join(" ");
    if(!series.length)return;
    const ns="http://www.w3.org/2000/svg", svg=(name,attrs,text)=>{
      const node=document.createElementNS(ns,name);
      for(const [key,value] of Object.entries(attrs))node.setAttribute(key,value);
      if(text!==undefined)node.textContent=text;
      return node;
    };
    const width=Math.max(220,root.clientWidth),all=series.flatMap(([, ,values])=>values);
    const max=Math.max(5,...all.map(p=>p[0])), nums=all.map(p=>p[1]*factor);
    const low=Math.min(-.1,...nums),high=Math.max(.1,...nums);
    const x=n=>48+n/max*(width-74),y=n=>154-(n-low)/(high-low)*132;
    const chart=svg("svg",{viewBox:`0 0 ${width} 196`,role:"img","aria-label":tr("최고점 이후 냉각 변화량","Cooling change after peak")});
    root.append(chart);
    for(let i=0;i<=3;i++){
      const value=low+(high-low)*i/3;
      chart.append(svg("line",{x1:48,x2:width-26,y1:y(value),y2:y(value),stroke:"var(--divider-color,#e1e6ec)"}),
                   svg("text",{x:42,y:y(value)+4,"text-anchor":"end"},value.toFixed(2)));
    }
    chart.append(svg("text",{x:5,y:12},unit));
    const step=Math.max(5,Math.ceil(max/(width<440?3:8)/5)*5);
    for(let minute=0;minute<=max;minute+=step)chart.append(svg("text",{x:x(minute),y:180,"text-anchor":"middle"},`${minute}${tr("분"," min")}`));
    const legend=document.createElement("div");legend.className="graph-legend";root.append(legend);
    for(const [label,color,values] of series){
      let path="",last=null;
      for(const [minute,delta] of values){
        path+=(last===null||minute-last>5?" M":" L")+x(minute)+" "+y(delta*factor);last=minute;
      }
      chart.append(svg("path",{d:path,fill:"none",stroke:color,"stroke-width":2.5,"data-cooling-series":label}));
      for(const [minute,delta] of values){
        const dot=svg("circle",{cx:x(minute),cy:y(delta*factor),r:3,fill:color});
        dot.append(svg("title",{},`${label} · ${minute}${tr("분"," min")} · ${(delta*factor).toFixed(2)} ${unit}`));
        chart.append(dot);
      }
      const item=document.createElement("span"),swatch=document.createElement("i");
      swatch.className="swatch";swatch.style.background=color;item.append(swatch,label);legend.append(item);
    }
    if(mean.length){
      const details=document.createElement("details"), summary=document.createElement("summary"),table=document.createElement("table");
      summary.textContent=tr("실측 평균 구간별 표본","Observed mean interval samples");details.append(summary);table.className="analysis-table";
      const header=document.createElement("tr");
      for(const label of [tr("경과시간","Elapsed"),tr("평균 변화량","Mean change"),tr("표본 수","Samples")]){const cell=document.createElement("th");cell.textContent=label;header.append(cell);}table.append(header);
      for(const point of mean){const row=document.createElement("tr");for(const value of [`${(point.index+1)*5}${tr("분"," min")}`,`${(point.value*factor).toFixed(2)} ${unit}`,String(point.samples)]){const cell=document.createElement("td");cell.textContent=value;row.append(cell);}table.append(row);}
      details.append(table);root.append(details);
    }
  }

  drawLearning() {
    this.drawCycleAnalysis(true);
    const curve = this.learningData?.curves?.[this.learningKind];
    const numeric = value => typeof value === "number" && Number.isFinite(value);
    const unit = this._hass?.config?.unit_system?.temperature || "°C";
    const factor = unit === "°F" ? 1.8 : 1;
    this.drawCommonHeating();
    this.drawCommonCooling();
    // Render measured temperatures instead of learned layers. Related: drawNaturalPlot, natural_cooling.py.
    if(this.learningKind==="NATURAL_COOLING")return this.drawNaturalPlot();
    const points = layer => Array.isArray(curve?.[layer]) ? curve[layer].filter(point=>Number.isInteger(point?.index)&&point.index>=0&&numeric(point.delta)).map(point=>({...point,minutes:(point.index+1)*5,delta:point.delta*factor})).sort((a,b)=>a.index-b.index) : [];
    const layers = {current:points("current"),long_term:points("long_term")};
    const values = [...layers.current,...layers.long_term].map(point=>point.delta);
    const notices = {idle:"표시할 항목을 선택해 주세요.",loading:"학습 커브를 불러오는 중입니다.",unavailable:"학습 저장소를 사용할 수 없습니다.",error:"학습 커브를 조회할 수 없습니다. 통합 버전과 조회 권한을 확인해 주세요."};
    const confidence = value=>numeric(value)&&value>=0&&value<=1?`${Math.round(value*100)}%`:"—";
    const state = this.selectedState();
    const attrs = state?.state === "unavailable" || state?.state === "unknown" ? null : state?.attributes;
    const preview = attrs?.heating_curve_preview;
    const prediction = this.learningKind === "COOLING" ? attrs?.start_prediction
      : preview?.curve_type === this.learningKind ? preview : null;
    const weights = Array.isArray(prediction?.curve_weights)
      ? prediction.curve_weights.filter(row => Number.isInteger(row?.index) && row.index >= 0)
      : [];
    this.shadowRoot.querySelectorAll(".learning-chart").forEach(chart=>{
      const box = chart.parentElement;
      let weighting = box.querySelector(".learning-weighting");
      let intervals = box.querySelector(".learning-weight-interval");
      if (!weighting) {
        weighting = document.createElement("p");
        weighting.className = "learning-weighting";
        intervals = document.createElement("select");
        intervals.className = "learning-weight-interval";
        intervals.setAttribute("aria-label", "예측 반영률 구간");
        intervals.addEventListener("change", () => {
          chart.weightIndex = Number(intervals.value);
          chart.showWeight(chart.weightIndex);
        });
        chart.before(intervals, weighting);
      }
      const intervalKey = weights.map(row => row.index).join(",");
      if (intervals.dataset.key !== intervalKey) {
        intervals.dataset.key = intervalKey;
        intervals.replaceChildren(...weights.map(row =>
          new Option(`${row.index*5}–${(row.index+1)*5}분`, row.index)));
      }
      const context = `${this.selectedEntry}:${this.learningKind}`;
      if (chart.weightContext !== context) {
        chart.weightContext = context;
        chart.weightIndex = null;
      }
      // Keep prediction weights current without rebuilding the learned chart; related: curve_api.py, runtime.py.
      chart.showWeight = (index) => {
        const row = index == null ? weights[0] : weights.find(point => point.index === index);
        const recent = row?.current_weight;
        const valid = Number.isInteger(row?.index) && row.index >= 0 && numeric(recent) && recent >= 0 && recent <= 1;
        const percent = valid ? Math.round(recent * 100) : null;
        const label = (value) => {
          const span = document.createElement("span");
          span.textContent = value;
          return span;
        };
        const interval = valid ? `${row.index*5}–${(row.index+1)*5}분 · ` : "";
        const usesWarm = valid && row.curve_type === "WARM_HEATING" && this.learningKind === "PREDICTIVE_WARM_HEATING";
        intervals.value = row ? String(row.index) : "";
        const signature = JSON.stringify([interval, percent, usesWarm]);
        if (weighting.dataset.signature === signature) return;
        weighting.dataset.signature = signature;
        const fallback = usesWarm ? [" · ", label("Warm 사용")] : [];
        weighting.replaceChildren(interval, label("최근 반영률"), ` ${valid ? percent + "%" : "—"} / `,
          label("장기 반영률"), ` ${valid ? (100-percent) + "%" : "—"}`, ...fallback);
      };
      chart.showWeight(chart.weightIndex);
      // Keep stored curves independent of live prediction weights. Related: runtime.py, curve_api.py.
      const available = this.learningStatus === "ready" && values.length > 0;
      const kindTitle = document.createElement("span");
      kindTitle.textContent = this.cycleKind(this.learningKind);
      box.querySelector("h2").replaceChildren(kindTitle, this.panelEnglish ? " · Learning status" : " · 학습 현황");
      box.querySelector(".learning-metrics").hidden = !available;
      box.querySelector(".analysis-model-state").hidden = !curve?.promotion;
      box.querySelector(".graph-legend").hidden = !available;
      box.querySelector(".learning-detail").hidden = !available;
      weighting.hidden = !weights.length;
      intervals.hidden = weights.length < 2;
      const refresh=box.querySelector(".learning-refresh");if(refresh)refresh.disabled=!this.learningKey||this.learningStatus==="loading";
      const notice=box.querySelector(".learning-notice");
      notice.textContent=notices[this.learningStatus] || (!values.length?"이 종류의 학습된 5분 구간이 없습니다.":"");notice.hidden=!notice.textContent;
      const evidence=box.querySelector(".analysis-model-evidence");
      if(evidence){const signature=JSON.stringify([this.learningKind,curve?.promotion]);if(evidence.dataset.signature!==signature){evidence.dataset.signature=signature;evidence.replaceChildren();this.appendPromotionEvidence(evidence,curve?.promotion);if(!curve?.promotion)evidence.textContent="현재 모델의 장기 학습 근거가 없습니다.";}}
      // Average contiguous five-minute bins for display only. Related: curve_api.py, curve_memory.py.
      const contiguous = rows => {
        const gap = rows.findIndex((point,index)=>point.index!==index);
        return gap < 0 ? rows : rows.slice(0,gap);
      };
      const average = rows => rows.length && rows.every(({confidence:c})=>numeric(c) && c>=0 && c<=1)
        ? rows.reduce((sum,point)=>sum+point.confidence,0)/rows.length : null;
      const covered = contiguous(layers.current);
      const currentMean = average(covered);
      const longMean = average(contiguous(layers.long_term));
      const aggregate=curve?.promotion?.aggregate;
      const weakest=covered.find(point=>point.index===aggregate?.weakest_index);
      const currentScore=box.querySelector("[data-learning=current-confidence]");
      currentScore.textContent=curve && !layers.current.length?"학습 데이터 없음":confidence(currentMean);
      currentScore.removeAttribute("title");
      if(weakest && aggregate.reasons?.length && curve.current_confidence<(curve.promotion.threshold??0.7)){
        currentScore.title = this.panelEnglish
          ? `Minimum ${confidence(weakest.confidence)} · ${weakest.index*5}–${weakest.minutes} min · ${weakest.samples} samples`
          : `최저 ${confidence(weakest.confidence)} · ${weakest.index*5}–${weakest.minutes}분 · 표본 ${weakest.samples}개 · ${this.promotionReason(aggregate.reasons)}`;
      }
      // Render only measured values, including genuine zero scores. Related: curve_memory.py.
      const sampled = covered.filter(point=>point.samples>=3).length;
      const coverage = box.querySelector("[data-learning=current-coverage]");
      coverage.textContent = covered.length ? `${sampled} / ${covered.length}` : "—";
      const longScore = box.querySelector("[data-learning=long-confidence]");
      longScore.textContent = curve && !layers.long_term.length ? "학습 데이터 없음" : confidence(longMean);
      for (const [cell, score] of [[currentScore,currentMean],
          [coverage,sampled / covered.length],[longScore,longMean]]) {
        if (!numeric(score) || score < 0 || score > 1) continue;
        const bar = document.createElement("progress");
        bar.value = score;
        bar.setAttribute("aria-hidden","true");
        cell.append(bar);
      }
      let samples = box.querySelector(".sunrise-learning-samples");
      if (!samples) {
        samples = document.createElement("p");
        samples.className = "sunrise-learning-samples";
        chart.before(samples);
      }
      samples.hidden = !curve || !["SOLAR_GAIN", "SUNRISE_HEATING"].includes(this.learningKind);
      if (!samples.hidden) {
        const label = document.createElement("span");
        label.textContent = this.learningKind === "SOLAR_GAIN" ? "유효 일출 표본" : "유효 가동 표본";
        samples.replaceChildren(label, ` ${curve?.accepted ?? "—"}`);
        if (this.learningKind === "SUNRISE_HEATING") {
          const residual = document.createElement("span");
          residual.textContent = "유효 잔열 표본";
          samples.append(" · ", residual, ` ${curve?.residual_samples ?? "—"} / 10`);
        }
      }
      // Retain a refreshing plot only for the same room and type. Related: loadLearning.
      if(this.learningStatus==="loading" && chart.firstChild && chart.plotContext===context)return;
      chart.plotContext=context;
      const signature=JSON.stringify([this.learningKey,this.learningKind,this.learningStatus,curve,unit,chart.clientWidth]);
      if(chart.plotSignature===signature)return;
      chart.plotSignature=signature;
      // Compare outdoor groups at the same elapsed time; related: curve_api.py.
      const previousOutdoor=box.querySelector(".outdoor-cooling");
      previousOutdoor?.remove();
      if(this.learningKind==="COOLING" && (curve?.outdoor?.length || curve?.selection)){
        const details=document.createElement("details");
        details.className="outdoor-cooling";
        details.open=previousOutdoor?.open ?? false;
        const heading=document.createElement("summary");
        heading.textContent="외기별 냉각 비교";
        // Distinguish live ON evidence from the historical table. Related: curve_api.py.
        const selected=curve.selection;
        if(selected) heading.textContent += ` · ${selected.outdoor_temperature}°C ±${selected.outdoor_radius}°C · n≥${selected.minimum_samples}`;
        details.append(heading);
        const table=document.createElement("table");
        const header=table.createTHead().insertRow();
        for(const label of ["최고점 이후","10°C 초과","0~10°C","-5°C 이상 0°C 미만","-5°C 미만"]){
          const cell=document.createElement("th");
          cell.scope="col";
          cell.textContent=label;
          header.append(cell);
        }
        const data=new Map((curve.outdoor || []).map(point=>[`${point.index}:${point.group}`,point]));
        const body=table.createTBody();
        for(const index of [...new Set((curve.outdoor || []).map(point=>point.index))].sort((a,b)=>a-b)){
          const row=body.insertRow();
          row.insertCell().textContent=`${index*5}–${(index+1)*5}분`;
          for(const group of ["WARM","NORMAL","COLD","VERY_COLD"]){
            const point=data.get(`${index}:${group}`);
            const layer={blended:"장기+최근",long_term:"장기",current:"최근",legacy:"기존 평균"}[point?.layer];
            const samples = point?.layer === "blended" && Number.isInteger(point.current_samples) && Number.isInteger(point.long_term_samples)
              ? `최근 ${point.current_samples}회 · 장기 ${point.long_term_samples}회` : `${point?.samples}회`;
            const collecting = point?.layer === "legacy" && point.samples < 3 ? " · 표본 수집 중" : "";
            row.insertCell().textContent=point ? `${(point.delta*factor).toFixed(2)} ${unit} (${samples})${layer ? ` · ${layer}` : ""}${collecting}` : "—";
          }
        }
        const note = document.createElement("p");
        note.textContent = "표는 과거 외기 구간별 평균입니다. 예측 ON은 현재 외기에서 ±1~5°C 이내의 기록을 찾습니다.";
        details.append(note);
        if(curve.outdoor?.length) details.append(table);
        box.append(details);
      }
      const detail=box.querySelector(".learning-detail");detail.textContent="5분 구간별 온도 변화량 · 누락 구간은 연결하지 않습니다.";
      chart.replaceChildren();
      if(this.learningStatus!=="ready"||!values.length||chart.clientWidth<100)return;
      const width=chart.clientWidth,height=260,left=57,right=width-12,top=30,bottom=205;
      const low=Math.min(0,values.reduce((a,b)=>Math.min(a,b),Infinity));
      const high=Math.max(0,values.reduce((a,b)=>Math.max(a,b),-Infinity));
      const padding=Math.max((high-low)*.15,.03*factor),min=low-padding,max=high+padding;
      const end=Math.max(10,...[...layers.current,...layers.long_term].map(point=>point.minutes));
      const x=value=>left+value/end*(right-left),y=value=>bottom-(value-min)/(max-min)*(bottom-top);
      const ns="http://www.w3.org/2000/svg",svg=document.createElementNS(ns,"svg");svg.setAttribute("viewBox",`0 0 ${width} ${height}`);svg.setAttribute("role","img");svg.setAttribute("aria-label",`${this.learningKind} Current와 Long-term 5분 구간 온도 변화 (${unit})`);
      const add=(tag,attrs,text)=>{const node=document.createElementNS(ns,tag);Object.entries(attrs).forEach(([name,value])=>node.setAttribute(name,value));if(text!==undefined)node.textContent=text;svg.append(node);return node;};
      add("text",{x:left,y:17},`5분 온도 변화 (${unit})`);
      for(let i=0;i<4;i++){const value=min+(max-min)*i/3;add("path",{class:"grid",d:`M${left} ${y(value)}H${right}`});add("text",{x:left-6,y:y(value)+4,"text-anchor":"end"},value.toFixed(2));}
      const ticks=width<400?3:5;
      for(let i=0;i<ticks;i++){const minute=end*i/(ticks-1);add("text",{x:x(minute),y:227,"text-anchor":i===0?"start":i===ticks-1?"end":"middle"},Math.round(minute));}
      const axis = this.learningKind === "SOLAR_GAIN" ? "상승 시작부터 경과시간 (분)"
        : this.learningKind === "COOLING" ? "최고점부터 경과시간 (분)" : "난방 ON부터 경과시간 (분)";
      add("text",{x:(left+right)/2,y:251,"text-anchor":"middle"},axis);
      for(const [layer,rows] of Object.entries(layers)){
        let d="",previous=-2;
        rows.forEach(point=>{d+=`${point.index===previous+1?"L":"M"}${x(point.minutes)} ${y(point.delta)}`;previous=point.index;});
        add("path",{class:layer,d,"data-learning-series":layer});
        rows.forEach(point=>{
          add("circle",{cx:x(point.minutes),cy:y(point.delta),r:3,fill:layer==="current"?"var(--primary-color, #03a9f4)":"var(--primary-text-color, #253549)","data-learning-point":`${layer}:${point.index}`});
        });
      }
      const show=event=>{
        const rect=svg.getBoundingClientRect(),minute=Math.max(0,Math.min(end,((event.clientX-rect.left)*width/rect.width-left)/(right-left)*end));
        const indices=[...new Set([...layers.current,...layers.long_term].map(point=>point.index))];
        const index=indices.reduce((nearest,item)=>Math.abs((item+1)*5-minute)<Math.abs((nearest+1)*5-minute)?item:nearest,indices[0]);
        const info=Object.entries(layers).map(([layer,rows])=>{const point=rows.find(item=>item.index===index);return `${layer==="current"?"최근 학습":"장기 학습"} ${point?`${point.delta.toFixed(3)} ${unit} · 표본 ${point.samples} · 장기 반영 ${point.promotions}`:"기록 없음"}`;});
        detail.textContent=`${index*5}–${(index+1)*5}분 · ${info.join(" / ")}`;
        chart.weightIndex = index;
        chart.showWeight(index);
      };
      svg.addEventListener("pointermove",show);svg.addEventListener("pointerdown",show);
      svg.addEventListener("pointerleave",()=>{chart.weightIndex=null;chart.showWeight(null);});
      chart.append(svg);
    });
  }

  // Preserve same-query evidence during refresh and isolate changed filters and rooms.
  // Related: curve_api.py, drawCycleAnalysis and test_cycle_analysis_frontend.cjs.
  async loadCycles() {
    if(!this.learningKey || !this.isConnected || this.activeTab!=="learning")return;
    // Keep the UI-only category out of model queries. Related: curve_api.py, loadNaturalCooling.
    if(this.learningKind==="NATURAL_COOLING"){
      if(this.naturalStatus==="idle" && this.learningStatus!=="loading")return this.loadNaturalCooling(true);
      return this.drawCycleAnalysis();
    }
    const key=this.learningKey,request=++this.cyclesRequest;
    const entry=this.registry.find(item=>item.unique_id===this.selectedEntry);
    const query={type:"adaptive_floor_heating/curve_cycles",entity_id:entry.entity_id,limit:this.cyclesLimit};
    query.curve_type=this.learningKind;
    if(this.cyclesAccepted!=="")query.accepted=this.cyclesAccepted==="true";
    const queryKey=JSON.stringify([key,query.curve_type,this.cyclesAccepted,this.cyclesLimit]);
    if(queryKey!==this.cyclesQueryKey){this.cyclesData=null;this.selectedCycle=null;}
    this.cyclesQueryKey=queryKey;
    this.cyclesStatus="loading";this.drawCycleAnalysis();let timeout;
    try{
      const result=await Promise.race([this._hass.callWS(query),new Promise((resolve,reject)=>{timeout=setTimeout(()=>reject(Error("timeout")),15000);})]);
      if(key!==this.learningKey || request!==this.cyclesRequest || !this.isConnected)return;
      this.cyclesStatus=result?.status==="ready"&&Array.isArray(result.cycles)?"ready":"unavailable";
      if(this.cyclesStatus==="ready")this.cyclesData=result;
    }catch{
      if(key!==this.learningKey || request!==this.cyclesRequest || !this.isConnected)return;
      this.cyclesStatus="error";
    }finally{
      clearTimeout(timeout);
      if(key===this.learningKey && request===this.cyclesRequest && this.isConnected)this.drawCycleAnalysis();
    }
  }

  // Remove retired Cold Heating metadata from exported live and Recorder snapshots.
  stripRetiredColdData(value) {
    const retiredKeys=new Set(["cold_return_pending","away_since","away_return_pending","COLD_HEATING","COLD_START"]);
    if(Array.isArray(value))return value.map(item=>this.stripRetiredColdData(item));
    if(!value||typeof value!=="object")return value;
    return Object.fromEntries(Object.entries(value)
      .filter(([key])=>!retiredKeys.has(key))
      .map(([key,item])=>[key,this.stripRetiredColdData(item)]));
  }

  // Preserve saved per-cycle learning evidence and legacy omissions in detached exports.
  // Related: curve_storage.py _learning_state and test_cycle_analysis_frontend.cjs.
  compactLearningCycles(cycles) {
    return cycles.map(cycle => this.stripRetiredColdData(cycle));
  }

  // Retain control-relevant Recorder history, not repeated full climate attributes per temperature report.
  compactPredictionHistory(history, climateEntityId) {
    const forecast=value => {
      if (!value || typeof value!=="object") return value ?? null;
      const keys=["model","off_model","off_learning_source","predicted_peak","peak_minutes","required_heating_minutes","elapsed_heating_minutes","rise_start_delay_minutes","outdoor_temperature","outdoor_radius","outdoor_selected_samples","outdoor_bucket","outdoor_conditioned","confidence","comparison_count","sample_coverage","model_confidence","runtime_curve_range","runtime_extrapolated","runtime_control_minimum","shortfall_minimum","accepted_cycles","generated_at","temperature","peak_forecast","off_control","residual_preview","primary_forecast","runtime_forecast"];
      return Object.fromEntries(keys.filter(key=>value[key]!==undefined).map(key=>[key,value[key]]));
    };
    const lastForecast=value => {
      if (!value || typeof value!=="object") return value ?? null;
      const keys=["off_at","off_model","off_learning_source","outdoor_conditioned","decision_target","advance_minutes","predictions","confidences","comparison_counts","selected_model","runtime_sample_count","runtime_curve_range","runtime_extrapolated","peak_forecast","decision_forecast","hybrid_summary_peak","off_control","residual_preview","primary_forecast","runtime_forecast"];
      return Object.fromEntries(keys.filter(key=>value[key]!==undefined).map(key=>[key,value[key]]));
    };
    return Object.fromEntries(Object.entries(history).map(([entityId,rows]) => {
      if (entityId!==climateEntityId) return [entityId,this.stripRetiredColdData(rows)];
      let previous={};
      const compact=rows.map(row => {
        const attributes=row?.a && typeof row.a==="object" ? row.a : {};
        const selected={};
        // Preserve recorded saving/observation transitions in diagnostic downloads. Related: runtime.py, departure_cooling.py.
        for (const key of ["current_temperature","temperature","hvac_action","control_state","heater_confirmed_on","heater_command_pending","prediction_on","off_model","active_off_model","heating_prediction_info","runtime_off_plan","hybrid_control_support","curve_fallback_reason","curve_phase","curve_last_quality_reason","morning_saving","departure_observation","faults","startup_status"]) {
          if (attributes[key]!==undefined) selected[key]=attributes[key];
        }
        if (attributes.off_prediction!==undefined) selected.off_prediction=forecast(attributes.off_prediction);
        if (attributes.last_off_prediction!==undefined) selected.last_off_prediction=lastForecast(attributes.last_off_prediction);
        if (attributes.last_peak_comparison!==undefined) selected.last_peak_comparison=this.stripRetiredColdData(attributes.last_peak_comparison);
        // Use delta attributes: unchanged values are inherited from the preceding row.
        const delta=Object.fromEntries(Object.entries(selected).filter(([key,value]) => JSON.stringify(value)!==JSON.stringify(previous[key])));
        previous={...previous,...selected};
        const result={s:row.s,lu:row.lu};
        if (row.lc!==undefined) result.lc=row.lc;
        if (Object.keys(delta).length) result.a=delta;
        return result;
      });
      return [entityId,compact];
    }));
  }

  // Download authenticated learning snapshots in stable pages; related: curve_api.py, curve_storage.py.
  async downloadLearningData() {
    const status = this.shadowRoot.querySelector(".learning-download-status");
    const button = this.shadowRoot.querySelector(".learning-download");
    const entry = this.registry.find(item => item.unique_id === this.selectedEntry);
    if (this.learningExportBusy || !this.learningKey || !entry || !this.isConnected || this.registryStatus !== "ready") return;
    const selected = this.selectedEntry, generation = this.generation;
    const unchanged = () => this.isConnected && this.generation === generation && this.selectedEntry === selected;
    this.learningExportBusy = true;
    button.disabled = true;
    status.textContent = "학습 커브와 전체 사이클을 읽는 중입니다…";
    try {
      const curves = await this.callWebSocketWithTimeout({type:"adaptive_floor_heating/curve_memory",entity_id:entry.entity_id});
      if (!unchanged()) throw new Error("selection_changed");
      if (curves?.status !== "ready") throw new Error("unavailable");
      const query = {type:"adaptive_floor_heating/curve_cycles",entity_id:entry.entity_id,limit:100,offset:0};
      let page = await this.callWebSocketWithTimeout(query);
      if (!unchanged()) throw new Error("selection_changed");
      if (page?.status !== "ready" || !Array.isArray(page.cycles) || !Number.isInteger(page.total)
          || !Number.isInteger(page.snapshot) || page.total < 0 || page.snapshot < 0) throw new Error("invalid_response");
      const total = page.total, snapshot = page.snapshot, cycles = [...page.cycles];
      while (cycles.length < total) {
        query.offset = cycles.length;
        query.snapshot = snapshot;
        status.textContent = `학습 사이클을 읽는 중입니다… ${Math.min(cycles.length,total)} / ${total}`;
        page = await this.callWebSocketWithTimeout(query);
        if (!unchanged()) throw new Error("selection_changed");
        if (page?.status !== "ready" || page.snapshot !== snapshot || page.total !== total || !Array.isArray(page.cycles) || !page.cycles.length) throw new Error("incomplete_export");
        cycles.push(...page.cycles);
      }
      if (cycles.length !== total) throw new Error("incomplete_export");
      // Read durable hold records on a separate snapshot; related: curve_api.py, curve_storage.py.
      const holdQuery = {...query, heating_holds:true, offset:0};
      delete holdQuery.snapshot;
      const holds = [];
      let holdTotal;
      do {
        const holdPage = await this.callWebSocketWithTimeout(holdQuery);
        if (!unchanged()) throw new Error("selection_changed");
        if (holdPage?.status !== "ready" || !Array.isArray(holdPage.rows)
            || !Number.isInteger(holdPage.total) || holdPage.total < 0
            || !Number.isInteger(holdPage.snapshot) || holdPage.snapshot < 0
            || (holdTotal !== undefined && (holdPage.total !== holdTotal || holdPage.snapshot !== holdQuery.snapshot))
            || (holdPage.total > holds.length && !holdPage.rows.length)) throw new Error("incomplete_export");
        holdTotal = holdPage.total;
        holdQuery.snapshot = holdPage.snapshot;
        holds.push(...holdPage.rows);
        holdQuery.offset = holds.length;
      } while (holds.length < holdTotal);
      if (holds.length !== holdTotal) throw new Error("incomplete_export");
      // Match immutable OFF evidence by cycle ID, never by the current settings.
      // Related: runtime.py, curve_storage.py, test_cycle_analysis_frontend.cjs.
      const savings = new Map();
      for (const {id,analysis} of cycles) {
        const record = analysis?.prediction_comparison ?? analysis?.off_snapshot;
        const saving = record?.off_control?.automatic_saving;
        if (id && saving) savings.set(id,saving);
      }
      const exportedAt = new Date().toISOString();
      const climateState = this._hass?.states?.[entry.entity_id];
      // Export every frozen observation on its own stable snapshot. Related: curve_api.py, natural_cooling.py.
      const natural=[];let naturalTotal,naturalSnapshot;
      do {
        const naturalQuery={type:"adaptive_floor_heating/curve_cycles",entity_id:entry.entity_id,natural_cooling:true,limit:100,offset:natural.length};
        if(naturalSnapshot!==undefined)naturalQuery.snapshot=naturalSnapshot;
        const result=await this.callWebSocketWithTimeout(naturalQuery);
        if(!unchanged())throw Error("selection_changed");
        if(result?.status!=="ready" || !Array.isArray(result.records) || !Number.isInteger(result.total) || !Number.isInteger(result.snapshot))throw Error("incomplete_export");
        if(naturalSnapshot===undefined){naturalSnapshot=result.snapshot;naturalTotal=result.total;}
        if(result.snapshot!==naturalSnapshot || result.total!==naturalTotal || (!result.records.length && natural.length<naturalTotal))throw Error("incomplete_export");
        natural.push(...result.records);
      } while(natural.length<naturalTotal);
      if(natural.length!==naturalTotal)throw Error("incomplete_export");
      const data = {
        schema: "adaptive_floor_heating.learning_export.v1",
        exported_at: exportedAt,
        notes:["시각은 UTC이며 온도와 5분 변화량은 섭씨 기준입니다.","사이클 metadata는 전체 기간을 포함합니다. 원본 버킷은 보존 기간이 지나면 비어 있고 raw_status로 만료 여부를 표시합니다."],
        climate: {entity_id:entry.entity_id, unique_id:entry.unique_id, state:climateState?.state ?? null, attributes:this.stripRetiredColdData(climateState?.attributes ?? null)},
        curves:this.stripRetiredColdData(curves),
        natural_cooling:{total:naturalTotal,snapshot:naturalSnapshot,records:natural,prediction_applied:false},
        heating_holds:{total:holdTotal, rows:holds.map(hold => savings.has(hold.cycle_id)
          ? {...hold,automatic_saving:savings.get(hold.cycle_id)} : hold)},
        cycles: {total, included:cycles.length, snapshot_rowid:snapshot, raw_retention_days:page.raw_retention_days, cycle_retention_days:page.cycle_retention_days, rows:this.compactLearningCycles(cycles)},
      };
      this.downloadJsonFile(data,`adaptive-heating-learning-${this.exportSlug(entry.entity_id)}-${exportedAt.replace(/[:.]/g,"-")}.json`);
      status.textContent = `학습 데이터 ${cycles.length}건을 JSON으로 저장했습니다.`;
    } catch (error) {
      status.textContent = error?.message === "selection_changed" ? "방 선택이 바뀌어 다운로드를 취소했습니다." : "학습 데이터를 완전히 읽지 못해 파일을 만들지 않았습니다. 조회 권한과 통합 상태를 확인해 주세요.";
    } finally {
      this.learningExportBusy = false;
      button.disabled = false;
    }
  }

  // Export one entry's live diagnostics and bounded Recorder history; related: sensor.py, climate.py.
  async downloadPredictionData() {
    const status = this.shadowRoot.querySelector(".prediction-download-status");
    const button = this.shadowRoot.querySelector(".prediction-download");
    const entry = this.registry.find(item => item.unique_id === this.selectedEntry);
    if (this.predictionExportBusy || !entry || !this.isConnected || this.registryStatus !== "ready") return;
    const selected = this.selectedEntry, generation = this.generation, configEntryId = entry.config_entry_id;
    const unchanged = () => this.isConnected && this.generation === generation && this.selectedEntry === selected;
    this.predictionExportBusy = true;
    button.disabled = true;
    status.textContent = "최근 24시간의 예측 진단 이력을 읽는 중입니다…";
    try {
      const currentStates = this._hass?.states || {};
      const climateState = currentStates[entry.entity_id] || null;
      const allSensors = (this.allSensorRegistry || []).filter(sensor => sensor.config_entry_id === configEntryId);
      const activeSensors = (this.sensorRegistry || []).filter(sensor => sensor.config_entry_id === configEntryId);
      const heaterIds = (climateState?.attributes?.heater_entity_ids || [])
        .filter(id => typeof id === "string" && id.startsWith("switch."));
      const entityIds = [...new Set([entry.entity_id,...activeSensors.map(sensor => sensor.entity_id),...heaterIds])];
      const end = Date.now(), start = end - 24 * 60 * 60 * 1000;
      const [recorder,operationHistory] = await Promise.all([this.callWebSocketWithTimeout({
        type:"history/history_during_period", entity_ids:entityIds,
        start_time:new Date(start).toISOString(), end_time:new Date(end).toISOString(),
        include_start_time_state:true, significant_changes_only:false, minimal_response:false, no_attributes:false,
      }),this.loadOperationHistory(entry.entity_id,start,end)]);
      if (!unchanged()) throw new Error("selection_changed");
      const sensorSnapshot = allSensors.map(sensor => {
        const current = currentStates[sensor.entity_id];
        return {entity_id:sensor.entity_id,unique_id:sensor.unique_id,disabled_by:sensor.disabled_by ?? null,
          hidden_by:sensor.hidden_by ?? null,state:current?.state ?? null,attributes:this.stripRetiredColdData(current?.attributes ?? null)};
      });
      const history = Object.fromEntries(entityIds.map(entityId => [entityId,
        Array.isArray(recorder?.[entityId]) ? recorder[entityId] : []]));
      const exportedAt = new Date().toISOString();
      const data = {
        schema:"adaptive_floor_heating.prediction_diagnostics.v1",
        exported_at:exportedAt,
        notes:["기간의 시작과 끝은 UTC입니다. Recorder 레코드의 단위는 각 상태 속성에 포함됩니다.","climate 이력은 제어·예측 분석용 속성만 남긴 경량 delta 형식입니다. 각 행의 a는 이전 행에서 바뀐 속성만 포함합니다.","등록된 진단 센서의 현재 상태에는 비활성·숨김 상태와 unknown/unavailable 값도 포함됩니다."],
        snapshot_at:new Date(end).toISOString(),
        period:{start:new Date(start).toISOString(),end:new Date(end).toISOString(),hours:24},
        climate:{entity_id:entry.entity_id,unique_id:entry.unique_id,state:climateState?.state ?? null,attributes:this.stripRetiredColdData(climateState?.attributes ?? null)},
        diagnostic_sensors:sensorSnapshot,
        recorder_history:{entity_ids:entityIds,records:this.compactPredictionHistory(history,entry.entity_id)},
        operation_history:operationHistory,
      };
      this.downloadJsonFile(data,`adaptive-heating-prediction-${this.exportSlug(entry.entity_id)}-${exportedAt.replace(/[:.]/g,"-")}.json`);
      const points = Object.values(history).reduce((sum,rows)=>sum+rows.length,0);
      status.textContent = `진단 센서 ${sensorSnapshot.length}개와 Recorder 기록 ${points}건을 JSON으로 저장했습니다.`;
    } catch (error) {
      status.textContent = error?.message === "selection_changed" ? "방 선택이 바뀌어 다운로드를 취소했습니다." : "예측 진단 데이터를 읽지 못해 파일을 만들지 않았습니다. Recorder 설정과 조회 권한을 확인해 주세요.";
    } finally {
      this.predictionExportBusy = false;
      button.disabled = false;
    }
  }

  async callWebSocketWithTimeout(query) {
    let timeout;
    try {
      return await Promise.race([
        this._hass.callWS(query),
        new Promise((resolve,reject)=>{timeout=setTimeout(()=>reject(new Error("timeout")),15000);}),
      ]);
    } finally { clearTimeout(timeout); }
  }

  downloadJsonFile(data, filename) {
    const blob = new Blob([JSON.stringify(data)],{type:"application/json;charset=utf-8"});
    const url = URL.createObjectURL(blob), anchor = document.createElement("a");
    anchor.href = url; anchor.download = filename; anchor.style.display = "none";
    document.body.append(anchor); anchor.click(); anchor.remove();
    setTimeout(()=>URL.revokeObjectURL(url),1000);
  }

  exportSlug(value) { return String(value || "climate").replace(/[^a-zA-Z0-9_-]+/g,"-").replace(/^-|-$/g,"") || "climate"; }

  cycleReason(code) {
    return ({ACCEPTED:"품질 조건을 통과해 학습에 반영했습니다.",INCOMPLETE_PEAK:"실제 최고점을 확정하지 못했습니다.",
      REBOUND_BEFORE_PEAK_CONFIRMATION:"2차 하강 전 재상승",
      SENSOR_UNAVAILABLE:"관측 중 실내 온도 센서를 사용할 수 없었습니다.",HEATER_UNAVAILABLE:"관측 중 히터 상태를 확인할 수 없었습니다.",
      MANUAL_TARGET_CHANGE:"관측 중 사용자가 목표온도를 변경했습니다.",MANUAL_MODE_CHANGE:"관측 중 사용자가 운전 모드를 변경했습니다.",
      MANUAL_PRESET_CHANGE:"관측 중 재실·외출 프리셋이 변경되었습니다.",EXTERNAL_OVERRIDE:"외부 히터 조작으로 관측이 무효화되었습니다.",
      RELOAD_OR_SHUTDOWN:"통합 재로드 또는 종료로 관측이 중단되었습니다.",HA_SHUTDOWN:"Home Assistant 종료로 관측이 중단되었습니다.",
      OBSERVATION_OVERFLOW:"온도 관측 기록의 최대 개수를 초과했습니다.",AWAY_CYCLE:"외출 프리셋의 사이클은 학습에서 제외합니다.",
      INSUFFICIENT_BUCKETS:"유효한 5분 버킷이 2개 미만입니다.",INVALID_RESIDUAL_RISE:"잔열 상승량이 허용 범위를 벗어나거나 측정되지 않았습니다.",
      HEATING_RUNTIME_BELOW_MINIMUM:"실제 가동시간이 설정한 최소 난방 시간보다 짧습니다.",
      INSUFFICIENT_ON_BUCKETS:"난방 중 완료된 5분 구간이 필요한 개수보다 적습니다.",
      INVALID_PEAK_DELAY:"OFF부터 최고점까지 시간이 허용 범위를 벗어나거나 측정되지 않았습니다.",
      IMPLAUSIBLE_FIVE_MINUTE_DELTA:"5분 온도 변화량에 비정상 값이 있습니다.",CURVE_DEVIATION:"충분한 증거가 있는 기존 커브와 편차가 큽니다.",
      PEAK_CONFIRMED:"실제 온도 보고로 최고점 확정 조건을 충족했습니다.",PEAK_TIMEOUT:"OFF 후 관측 제한 시간 내 최고점 관측이 완료되지 않았습니다.",
      REBOUND_BEFORE_PEAK_CONFIRMATION:"2차 하강 전 재상승",
      NEXT_ON_BEFORE_PEAK:"최고점 확정 전에 다음 난방이 시작되었습니다.",NEXT_ON:"다음 난방이 시작되어 냉각 관측을 종료했습니다.",
      THREE_HOUR_TIMEOUT:"최고점 이후 180분 냉각 관측을 종료했습니다.",SUSTAINED_WARMING:"지속적인 재상승으로 냉각 관측을 종료했습니다.",
      SUNRISE_SAVING:"일출 절약 난방은 별도로 학습하고 유효한 냉각 구간만 공통 학습에 사용합니다.",
      COOLING_RISE:"온도가 다시 오르기 전까지 냉각을 관측했습니다.",
      SUNRISE_PEAK_EXCESS:"일출 종료: 최고점 확정 전에 일출 이후 온도가 예상 최고온도보다 0.5°C를 초과해 관측을 종료하고 난방 학습에서 제외합니다.",
      SUNRISE_COOLING_TARGET:"일출 절약 회차의 설정온도보다 0.5°C 낮아져 냉각 기록을 종료했습니다.",
      REPEATED_RISE:"실제 온도가 0.1°C 이상 두 번 상승해 냉각 관측을 종료했습니다.",
      OBSERVATION_VALID:"관측 연속성",THRESHOLD_START:"시작 온도 기준 도달",
      PREDICTIVE_START:"예측 난방 시작",MAXIMUM_RUNTIME_LIMIT:"최대 연속 가동시간 도달",INITIAL_RUNTIME_LIMIT:"초기 학습 가동 상한 도달",TARGET_REACHED:"목표 온도 도달",UNKNOWN:"원인 기록 없음"})[code]||"이 사유의 설명은 아직 제공되지 않습니다.";
  }

  // Distinguish post-heating and pre-heating observations. Related: panel.en.js.
  cycleKind(kind) {return ({WARM_HEATING:"일반 난방",PREDICTIVE_WARM_HEATING:"예측 시작 난방",COOLING:"난방 냉각",NATURAL_COOLING:"자연냉각",SOLAR_GAIN:"일출 자연 상승",SUNRISE_HEATING:"일출 절약 난방"})[kind]||kind;}
  cycleLearningLabel(cycle) {
    if (!cycle.accepted) return "제외";
    if (cycle.curve_type === "SUNRISE_HEATING" && !cycle.peak_at) return "가동 구간만 학습 · 최고점 미확정";
    return "학습 반영";
  }
  // Explain saved and live promotion gates without changing control; related: curve_memory.py, curve_storage.py.
  promotionReason(reasons) {
    return (reasons||[]).map(code=>({UNKNOWN_VARIANCE:"분산 미측정",INSUFFICIENT_SAMPLES:"표본 부족",VARIABILITY:"변동 기준 미충족",AGE:"시간 경과 감점",MISSING_BUCKET:"구간 누락",INSUFFICIENT_COVERAGE:"연속 구간 부족"})[code]||code).join(" · ")||"기준 충족";
  }
  appendPromotionEvidence(root, evidence) {
    if(!evidence)return;
    const node=(tag,text)=>{const el=document.createElement(tag);if(text!==undefined)el.textContent=text;return el;};
    const pct=value=>typeof value==="number"?`${(value*100).toFixed(1)}%`:"기록 없음";
    const blocker=evidence.first_blocker;
    // Explain per-bin promotion and contiguous coverage separately; related: curve_memory.py.
    root.append(node("p",`장기 반영은 구간별로 평가합니다. 점수 기준 ${pct(evidence.threshold)} · 최소 ${evidence.effective_minimum_samples}회(변동이 없을 때)`));
    root.append(node("p",`처음부터 연속으로 기준을 충족한 구간 ${evidence.stable_prefix_buckets}개`));
    if(blocker)root.append(node("p",`첫 기준 미달 구간 ${blocker.index*5}–${(blocker.index+1)*5}분 · ${this.promotionReason(blocker.reasons)}`));
    const aggregate=evidence.aggregate;
    if(aggregate)root.append(node("p",`최근 커브 평균과 별도로 연속 ${aggregate.covered_buckets}개 구간 중 신뢰도가 가장 낮은 구간을 확인합니다.${aggregate.weakest_index!=null?` 최저 구간: ${aggregate.weakest_index*5}–${(aggregate.weakest_index+1)*5}분 · ${this.promotionReason(aggregate.reasons)}`:""} Peak 검증 점수와 별개이며 예측 정확도를 뜻하지 않습니다.`));
    const details=node("details");details.append(node("summary","버킷별 승격 근거 (표준편차는 °C)"));
    const table=node("table"),head=node("tr");table.className="analysis-table";
    for(const label of ["구간","표본","표준편차","승격 점수","시간 감점 전","판정"])head.append(node("th",label));
    const thead=node("thead"),body=node("tbody");thead.append(head);table.append(thead,body);
    for(const row of evidence.buckets||[]){const tr=node("tr");for(const value of [`${row.index*5}–${(row.index+1)*5}분`,row.samples,typeof row.standard_deviation==="number"?row.standard_deviation.toFixed(4):"미측정",pct(row.score),pct(row.fresh_score),this.promotionReason(row.reasons)])tr.append(node("td",String(value)));body.append(tr);}
    const wrap=node("div");wrap.className="analysis-table-wrap";wrap.append(table);details.append(wrap);root.append(details);
    const responseGroups=evidence.response_groups||[];
    // Summarize shared OFF observations once per condition. Related: curve_memory.py, curve_api.py.
    const groups=node("details");
    const ready=responseGroups.filter(group=>group.eligible).length;
    groups.append(node("summary",`OFF 잔열 학습 · ${responseGroups.length}개 조건 중 ${ready}개 승격 가능`));
    root.append(groups);
    if(!responseGroups.length){
      groups.append(node("p","난방을 끈 뒤의 온도 변화가 아직 기록되지 않았습니다."));
      return;
    }
    const minimum=evidence.effective_minimum_samples;
    groups.append(node("p","가동시간과 온도 변화가 비슷한 난방 기록을 모아, 끈 뒤 온도가 얼마나 더 오르는지 학습합니다. 한 번의 기록으로 여러 항목을 함께 평가합니다."));
    groups.append(node("p",`모든 항목의 신뢰도가 ${pct(evidence.threshold)} 이상이면 장기 학습에 반영할 수 있습니다. 최소 횟수를 채워도 기록마다 차이가 크면 더 많은 관측이 필요합니다.`));
    const range=(bin,width,unit)=>{
      if(bin==null || bin==="unknown")return "관측 없음";
      const start=Number(bin)*width;
      return `${+start.toFixed(1)}~${+(start+width).toFixed(1)}${unit}`;
    };
    const labels={duration:"가동시간",slope:"OFF 시점 온도 변화율",peak_minutes:"최고 온도 도달시간",ctx_start_temperature:"시작 온도",ctx_on_delta:"가동 중 온도 변화",ctx_pre_slope:"가동 전 온도 변화율",ctx_off_minutes:"직전 정지 시간",ctx_pre_slope_known:"가동 전 변화율 관측 여부",ctx_off_minutes_known:"직전 정지 시간 관측 여부"};
    for(const group of responseGroups){
      const [duration,slope,type,start,delta,pre,off]=group.key.split(":");
      const card=node("details");
      card.className="off-condition";
      const summary=node("summary",`가동 ${range(duration,30,"분")} · OFF 시 ${range(slope,.5,"°C/h")}`);
      const pending=Object.entries(group.fields||{}).filter(([,row])=>!row.stable);
      const has=reason=>pending.some(([,row])=>row.reasons?.includes(reason));
      const shortage=minimum-group.samples;
      const status=group.eligible?"승격 가능":shortage>0?`같은 조건의 기록 최소 ${shortage}회 더 필요`
        :has("VARIABILITY")?"기록 간 차이가 큼":has("AGE")?"최근 기록 필요":"추가 관측 필요";
      if(type)summary.append(node("div",`${type==="delayed"?"상승 지연":"온도 상승 중"} · 시작 온도 ${range(start,1,"°C")}`));
      summary.append(node("strong",`${status} · 현재 ${group.samples}회`));
      card.append(summary);
      groups.append(card);
      if(type){
        card.append(node("p",`가동 중 변화 ${range(delta,.3,"°C")} · 가동 전 변화율 ${range(pre,.3,"°C/h")} · 직전 정지 시간 ${range(off,30,"분")}`));
      }
      if(group.eligible){
        card.append(node("p","가동 조건과 잔열 곡선이 모두 장기 학습 기준을 충족했습니다."));
        continue;
      }
      if(shortage>0)card.append(node("p",`기록이 가장 적은 항목은 ${group.samples}회입니다. 변동이 없어도 최소 ${minimum}회가 필요합니다. 다른 조건에서 가동한 기록은 따로 집계합니다.`));
      if(has("UNKNOWN_VARIANCE"))card.append(node("p","기록 간 차이를 계산할 관측값이 아직 충분하지 않습니다."));
      if(has("VARIABILITY"))card.append(node("p","같은 조건에서도 측정값의 차이가 커서 신뢰도가 기준에 못 미칩니다."));
      if(has("AGE"))card.append(node("p","마지막 관측 이후 시간이 지나 신뢰도가 낮아졌습니다."));
      if(shortage>0 && pending.length && pending.every(([,row])=>row.reasons?.includes("INSUFFICIENT_SAMPLES"))){
        card.append(node("p","모든 미달 항목에 공통으로 기록이 부족합니다. 항목마다 따로 난방할 필요는 없습니다."));
        continue;
      }
      // Collapse repeated curve samples while retaining the weakest point. Related: curve_memory.py.
      const curve=pending.filter(([name])=>/^\d+$/.test(name));
      const list=node("ul");
      for(const [name,row] of pending){
        if(!labels[name])continue;
        list.append(node("li",`${labels[name]} · ${row.samples}회 · 신뢰도 ${pct(row.score)}`));
      }
      if(curve.length){
        const [index,row]=curve.reduce((a,b)=>a[1].score<=b[1].score?a:b);
        list.append(node("li",`잔열 곡선 · OFF부터 최고 온도까지 ${curve.length}개 지점이 기준 미달입니다. 최저 신뢰도 ${pct(row.score)} (경과 시간 ${Number(index)*5}% 지점, ${row.samples}회)`));
      }
      if(list.children.length)card.append(node("strong","기준에 못 미친 항목"),list);
    }
  }
  cycleKey(cycle) {return JSON.stringify([cycle.id,cycle.curve_type]);}
  cycleTime(value) {
    const time=typeof value==="string"?Date.parse(value):NaN;
    return Number.isFinite(time)?new Intl.DateTimeFormat("ko-KR",{timeZone:this._hass?.config?.time_zone||"Asia/Seoul",month:"2-digit",day:"2-digit",year:"numeric",hour:"2-digit",minute:"2-digit",hour12:false}).format(new Date(time)):"기록 없음";
  }

  drawCycleAnalysis(summaryOnly=false) {
    const root=this.shadowRoot.querySelector("#learning .analysis-summary");if(!root)return;
    // Include observations in the selector only, never in applied totals. Related: panel.en.js, test_learning_frontend.cjs.
    const natural=this.learningKind==="NATURAL_COOLING";
    this.shadowRoot.querySelector("#learning").classList.toggle("natural-view",natural);
    const retryable=natural ? this.naturalStatus==="error"
      : [this.learningStatus, this.cyclesStatus].some(status => ["error", "unavailable"].includes(status));
    this.shadowRoot.querySelector(".analysis-refresh").hidden = !this.learningKey || !retryable;
    // Preserve keyboard focus across status updates. Related: test_cycle_analysis_frontend.cjs.
    const counts = this.shadowRoot.querySelector(".accepted-counts");
    counts.replaceChildren();
    for(const kind of ["WARM_HEATING","PREDICTIVE_WARM_HEATING","COOLING","NATURAL_COOLING","SOLAR_GAIN","SUNRISE_HEATING"]){
      const curve=this.learningData?.curves?.[kind];
      let card=root.querySelector('[data-kind="'+kind+'"]');
      if (!card) {
        card=document.createElement("button");
        card.type="button";
        card.className="analysis-stat";
        card.dataset.kind=kind;
        card.innerHTML="<b></b><strong></strong><span></span>";
        root.append(card);
      }
      card.setAttribute("aria-pressed",String(kind===this.learningKind));
      const [title,count,caption]=card.children;
      title.textContent=this.cycleKind(kind);
      if(kind==="NATURAL_COOLING"){
        const total=this.naturalData?.total;
        count.textContent=this.panelEnglish ? "Collected "+(total??"—") : "수집 "+(total==null?"—":total+"건");
        caption.textContent=this.panelEnglish ? "Collection only" : "수집 전용";
        continue;
      }
      const formatCount=value=>Number.isFinite(value)?String(value)+(this.panelEnglish?"":"회"):"—";
      count.textContent=(this.panelEnglish?"Applied ":"학습 반영 ")+formatCount(curve?.accepted);
      caption.textContent=(this.panelEnglish?"Excluded ":"제외 ")+formatCount(curve?.rejected);
      const term = document.createElement("dt"), total = document.createElement("dd");
      term.textContent = title.textContent;
      total.textContent = Number.isFinite(curve?.accepted) ? (this.panelEnglish ? String(curve.accepted) : curve.accepted+"회") : "—";
      counts.append(term,total);
    }
    if(summaryOnly)return;
    if(natural)return this.drawNaturalCooling();
    this.shadowRoot.querySelector(".natural-pages").replaceChildren();
    const cycles=this.cyclesData?.cycles||[];
    const retention = this.shadowRoot.querySelector(".cycle-retention");
    retention.textContent = afhRetentionText(this.cyclesData);
    retention.hidden = !retention.textContent;
    const notices={idle:"표시할 항목을 선택해 주세요.",loading:"사이클 기록을 불러오는 중입니다.",error:"조회에 실패했습니다. 통합 업데이트와 읽기 권한을 확인한 뒤 다시 시도해 주세요.",unavailable:"학습 저장소를 사용할 수 없습니다."};
    // Mark retained data explicitly while refreshing or after a failed read; related: panel.en.js.
    const notice=this.shadowRoot.querySelector(".analysis-notice");
    notice.textContent=notices[this.cyclesStatus]||(cycles.length?"":"조건에 맞는 종료된 사이클이 없습니다.");
    if(this.cyclesData && this.cyclesStatus!=="ready"){
      const previous=document.createElement("span");previous.textContent=" 이전 조회 결과를 표시하고 있습니다.";notice.append(previous);
    }
    this.shadowRoot.querySelector(".analysis-count").textContent=this.cyclesStatus==="ready" && cycles.length?`최근 ${cycles.length}건 / 조건에 맞는 전체 ${this.cyclesData.total ?? '—'}건 · 시작 시각 표시, 관측 종료 최신순`:"";
    const list=this.shadowRoot.querySelector(".analysis-list");
    // Avoid a selection prompt without selectable history. Related: test_cycle_analysis_frontend.cjs.
    const workspace=this.shadowRoot.querySelector(".analysis-workspace");
    const detail=this.shadowRoot.querySelector(".analysis-detail");
    workspace.append(detail);
    workspace.classList.toggle("empty", !cycles.length);
    detail.hidden=!cycles.length;
    list.replaceChildren();
    if(!cycles.some(cycle=>this.cycleKey(cycle)===this.selectedCycle))this.selectedCycle=cycles.length?this.cycleKey(cycles[0]):null;
    for(const cycle of cycles){
      const button=document.createElement("button");button.className="analysis-record";button.dataset.cycleKey=this.cycleKey(cycle);
      button.setAttribute("aria-pressed",String(button.dataset.cycleKey===this.selectedCycle));
      const heading=document.createElement("b"),time=document.createElement("span"),reason=document.createElement("span");
      // Summarize heater runtime or observed bucket changes. Related: curve_storage.py.
      const result=document.createElement("span");
      result.textContent=this.cycleLearningLabel(cycle);
      result.style.display="inline";
      heading.append(result," · "+this.cycleTime(cycle.started_at));
      const heating=cycle.curve_type?.endsWith("HEATING");
      const buckets=Array.isArray(cycle.buckets)?cycle.buckets:[];
      const duration=heating?cycle.heating_duration_minutes:null;
      const delta=heating
        ? Number.isFinite(cycle.start_temperature)&&Number.isFinite(cycle.off_temperature)?cycle.off_temperature-cycle.start_temperature:null
        : buckets.length && buckets.every(row=>Number.isFinite(row?.delta))?buckets.reduce((sum,row)=>sum+row.delta,0):null;
      const unit=this._hass?.config?.unit_system?.temperature||"°C";
      const summary=[];
      if(Number.isFinite(duration))summary.push(Math.round(duration)+(this.panelEnglish?" min":"분"));
      if(Number.isFinite(delta))summary.push((delta>0?"+":"")+(delta*(unit==="°F"?1.8:1)).toFixed(2)+" "+unit);
      time.textContent=summary.join(" · ");
      time.hidden=!summary.length;
      reason.textContent=this.cycleReason(cycle.quality_reason);
      button.append(heading,time,reason);button.addEventListener("click",()=>{this.selectedCycle=button.dataset.cycleKey;this.drawCycleAnalysis();});list.append(button);
    }
    this.drawCycleDetail(cycles.find(cycle=>this.cycleKey(cycle)===this.selectedCycle));
  }

  // Use absolute conversions for temperatures and scale-only conversions for deltas/slopes.
  // Related: curve_storage.py stored Celsius evidence and HA display temperature units.
  drawCycleDetail(cycle) {
    const root=this.shadowRoot.querySelector(".analysis-detail-body");if(!root)return;
    // Restore disclosures by semantic IDs rather than translated summary text.
    // Related: panel.en.js and test_cycle_analysis_frontend.cjs.
    const key=cycle?this.cycleKey(cycle):"",opened=new Map(root.dataset.cycleKey===key?[...root.querySelectorAll("details")].map(element=>[element.dataset.disclosureKey,element.open]):[]);
    root.dataset.cycleKey=key;root.replaceChildren();
    const node=(tag,text,className)=>{const element=document.createElement(tag);if(text!==undefined)element.textContent=text;if(className)element.className=className;return element;};
    const disclosure=(id,className)=>{const element=node("details",undefined,className);element.dataset.disclosureKey=id;return element;};
    if(!cycle){root.append(node("p",this.cyclesStatus==="loading"?"조회 중입니다.":"기록을 선택해 주세요."));return;}
    const unit=this._hass?.config?.unit_system?.temperature||"°C",factor=unit==="°F"?1.8:1;
    const numeric=value=>typeof value==="number"&&Number.isFinite(value);
    const value=(number,suffix="",absolute=false)=>numeric(number)?`${(absolute?number*factor+(unit==="°F"?32:0):number).toFixed(2)}${suffix?` ${suffix}`:""}`:"기록 없음";
    const delta=number=>value(numeric(number)?number*factor:null,unit);
    const reason=(label,code)=>`${label}: ${code||"기록 없음"} · ${code?this.cycleReason(code):""}`;
    // Cooling prediction integrates these same five-minute deltas.  Keep this
    // summary separate from slope_at_off, which is measured before the Peak.
    const coolingBuckets=cycle.curve_type==="COOLING"&&Array.isArray(cycle.buckets)
      ?cycle.buckets.filter(bucket=>Number.isInteger(bucket?.index)&&numeric(bucket.delta)):[];
    const coolingDelta=coolingBuckets.reduce((total,bucket)=>total+bucket.delta,0);
    const coolingRate=coolingBuckets.length?coolingDelta/(coolingBuckets.length*5/60):null;
    root.append(node("span",`${this.cycleLearningLabel(cycle)} · ${this.cycleKind(cycle.curve_type)}`,"analysis-badge"));
    root.append(node("p",this.cycleReason(cycle.quality_reason),"analysis-verdict"));
    // Compare only this cycle's saved observations. Related: curve_storage.py, curve_memory.py.
    const learning=cycle.analysis?.learning;
    const changes=[];
    const learnedDelta=n=>numeric(n)?`${(n*factor).toFixed(3)} ${unit}`:"기록 없음";
    if(learning?.applied){
      const previous=new Map((learning.before?.current||[]).map(row=>[row.index,row]));
      for(const row of learning.after?.current||[]){
        const prior=previous.get(row.index);
        if(prior && prior.samples===row.samples && prior.delta===row.delta)continue;
        const diff=numeric(prior?.delta)&&numeric(row.delta)?row.delta-prior.delta:null;
        changes.push({row,prior,diff,interval:`${row.index*5}–${(row.index+1)*5}분`});
      }
      const impact=node("section",undefined,"learning-impact");
      impact.append(node("strong",learning.promoted?"최근 학습 반영 · 장기 학습 반영됨":"최근 학습 반영 · 장기 학습 추가 반영 없음"));
      if(changes.length && Array.isArray(learning.before?.current)){
        const added=changes.filter(item=>!item.prior).length;
        impact.append(node("div",`5분 구간 ${changes.length}개 학습 · 신규 ${added}개 · 기존 갱신 ${changes.length-added}개`));
        const largest=changes.filter(item=>numeric(item.diff)).sort((a,b)=>Math.abs(b.diff)-Math.abs(a.diff))[0];
        if(largest && largest.diff!==0){
          const {interval,prior,row,diff}=largest;
          const anchor=cycle.curve_type==="COOLING"?"최고점":cycle.curve_type==="SOLAR_GAIN"?"상승 시작":"난방 시작";
          impact.append(node("div",`가장 큰 조정 · ${anchor} 후 ${interval}의 온도 변화량`),
            node("strong",`${learnedDelta(prior.delta)} → ${learnedDelta(row.delta)} (${Math.abs(diff*factor)<.0005?"변화폭 0.001 "+unit+" 미만":(diff>0?"+":"")+learnedDelta(diff)})`));
        }else if(added===changes.length){
          impact.append(node("div",`첫 학습 구간 · ${changes[0].interval} (${delta(changes[0].row.delta)})`));
        }
      }
      const oldGroups=learning.before?.promotion?.response_groups;
      if(Array.isArray(oldGroups)){
        const counts=new Map(oldGroups.map(group=>[group.key,group.samples]));
        for(const group of learning.after?.promotion?.response_groups||[]){
          const count=counts.get(group.key)??0;
          if(group.samples>count)impact.append(node("div",`OFF 잔열 · 같은 조건의 기록 ${count}회 → ${group.samples}회`));
        }
      }
      root.append(impact);
    }else if(learning)root.append(node("p","기준 커브에는 반영하지 않았습니다."));
    const solar = cycle.curve_type === "SOLAR_GAIN";
    const solarObservation = solar ? cycle.analysis?.solar_observation : null;
    const timeline=node("dl",undefined,"analysis-timeline");
    // Report the measured rise window separately from an unconfirmed physical peak.
    // Related: curve_learning.py SolarGainObservation, curve_storage.py, panel.en.js.
    if (solar && solarObservation) {
      for (const [label, seconds] of [["일출 시각",solarObservation.sunrise_at],
        ["온도 상승 시작",solarObservation.rise_started_at],
        ["상승 확인",solarObservation.rise_detected_at],
        ["초기 상승 관측 종료",solarObservation.window_ended_at]]) {
        const step=node("div"), display=numeric(seconds)?this.cycleTime(new Date(seconds*1000).toISOString()):"기록 없음";
        step.append(node("dt",label),node("dd",display));timeline.append(step);
      }
    } else {
      const timing = solar ? [["일출 시각","started_at"]] : [["난방 ON","started_at"],["난방 OFF","off_at"]];
      for(const [label,field] of [...timing,["실제 최고점","peak_at"],["관측 종료","ended_at"]]){const step=node("div");step.append(node("dt",label),node("dd",this.cycleTime(cycle[field])));timeline.append(step);}
    }
    root.append(timeline);
    const metrics=node("dl",undefined,"analysis-evidence");
    if(cycle.analysis?.sunrise_saving){
      const prediction=cycle.analysis.sunrise_prediction;
      metrics.append(node("dt","운전 유형"),node("dd",cycle.curve_type==="COOLING" && cycle.accepted
        ? "일출 절약 · 공통 냉각 학습" : "일출 절약 · 기록 전용"));
      if(cycle.end_reason==="SUNRISE_COOLING_TARGET")metrics.append(node("dt","냉각 기록 종료 온도"),node("dd",value(numeric(cycle.target_peak_temperature)?cycle.target_peak_temperature-0.5:null,unit,true)));
      else metrics.append(node("dt","예측 OFF 모델"),node("dd",AFH_OFF_MODEL_LABELS[prediction?.off_model]||"기록 없음"),
        node("dt","예측 최고온도"),node("dd",value(prediction?.predicted_peak,unit,true)));
    }
    if (solar && solarObservation) {
      const sunriseToRise=(solarObservation.rise_started_at-solarObservation.sunrise_at)/60;
      const riseAmount=solarObservation.window_end_temperature-solarObservation.rise_started_temperature;
      metrics.append(node("dt","일출 후 상승 시작까지"),node("dd",value(sunriseToRise,"분")),
        node("dt","상승 기준 온도"),node("dd",value(solarObservation.rise_baseline_temperature,unit,true)),
        node("dt","상승 시작 온도"),node("dd",value(solarObservation.rise_started_temperature,unit,true)),
        node("dt","상승 확인 온도"),node("dd",value(solarObservation.rise_detected_temperature,unit,true)),
        node("dt","초기 1시간 상승량"),node("dd",delta(riseAmount)),
        node("dt","관측 종료 온도"),node("dd",value(solarObservation.window_end_temperature,unit,true)));
    } else if (solar) {
      const minutes = (Date.parse(cycle.peak_at) - Date.parse(cycle.started_at)) / 60000;
      metrics.append(node("dt","일출 → 최고점"),node("dd",value(minutes,"분")),
        node("dt","시작 온도"),node("dd",value(cycle.start_temperature,unit,true)),
        node("dt","최고 온도"),node("dd",value(cycle.peak_temperature,unit,true)));
    } else for(const [label,text] of [["난방 지속시간",value(cycle.heating_duration_minutes,"분")],["OFF → 최고점",value(cycle.peak_delay_minutes,"분")],
      ["시작 온도",value(cycle.start_temperature,unit,true)],["난방 시작 외기온도",value(cycle.outdoor_temperature,unit,true)],["외기 구간",numeric(cycle.outdoor_temperature)?(cycle.outdoor_temperature>10?"온화 (10°C 초과)":cycle.outdoor_temperature>=0?"보통 (0~10°C)":cycle.outdoor_temperature>=-5?"추움 (-5~0°C)":"매우 추움 (-5°C 미만)"):"기록 없음"],["OFF 온도",value(cycle.off_temperature,unit,true)],["최고 온도",value(cycle.peak_temperature,unit,true)],
      ...(cycle.curve_type!=="COOLING"?[["정지 당시 목표 최고온도",value(cycle.target_peak_temperature,unit,true)],["관측 구간 최고온도",value(cycle.observed_peak_temperature,unit,true)],["목표 도달 판정",({reached:"도달",missed:"미달",restarted_below_target:"미달 상태에서 자동 재가동",partial:"부분 관측"})[cycle.heating_outcome]||"판정 기록 없음"]]:[]),
      ...(cycle.curve_type!=="COOLING"&&!cycle.analysis?.sunrise_saving?[["목표 도달 가중치",numeric(cycle.outcome_weight)?cycle.outcome_weight.toFixed(2):"기록 없음"]]:[]),
      ["잔열 상승량",delta(cycle.residual_rise)],[cycle.curve_type==="COOLING"?"난방 OFF 시 변화율 (최고점 전)":"OFF 시 온도 변화율",value(numeric(cycle.slope_at_off)?cycle.slope_at_off*factor:null,`${unit}/h`)],
      ...(cycle.curve_type==="COOLING"?[["최고점 이후 평균 변화율 (저장 버킷 기준)",value(numeric(coolingRate)?coolingRate*factor:null,`${unit}/h`)],["최고점 이후 누적 변화량 (저장 버킷 합계)",coolingBuckets.length?delta(coolingDelta):"원본 버킷 없음"]]:[]),
      ["프리셋 / 모드",`${({home:"재실",away:"외출"})[cycle.preset]||cycle.preset} / ${cycle.mode}`],["원래 버킷 수",Number.isInteger(cycle.bucket_count)?String(cycle.bucket_count):"기록 없음"]]){metrics.append(node("dt",label),node("dd",text));}root.append(metrics);
    if (!solar) for(const [label,field] of [["시작 사유","start_reason"],["OFF 사유","off_reason"],["종료 사유","end_reason"]])root.append(node("p",reason(label,cycle[field]),"cycle-note"));
    const table=(headers,rows)=>{
      const wrap=node("div",undefined,"analysis-table-wrap"),element=node("table",undefined,"analysis-table"),head=node("thead"),tr=node("tr"),body=node("tbody");
      headers.forEach(text=>{const th=node("th",text);th.scope="col";tr.append(th);});head.append(tr);
      rows.forEach(cells=>{const row=node("tr");cells.forEach(text=>row.append(node("td",String(text))));body.append(row);});element.append(head,body);wrap.append(element);return wrap;
    };
    if (solar && Array.isArray(cycle.analysis?.solar_samples)) {
      const samples = disclosure("solar-samples","solar-weather-samples");
      const solarElapsed=sample=>solarObservation?.rise_started_at != null
        ? `${((sample.at-solarObservation.rise_started_at)/60).toFixed(0)}` : "—";
      const heaterElapsed=sample=>numeric(sample.heater_off_at)
        ? `${((sample.at-sample.heater_off_at)/60).toFixed(0)}` : "—";
      const heaterPeakElapsed=sample=>numeric(sample.heater_peak_at)
        ? `${((sample.at-sample.heater_peak_at)/60).toFixed(0)}` : "—";
      // Display recorded patterns; never infer cloud/rain from legacy non-sunny evidence.
      // Related: solar_observation.py, runtime.py, panel.en.js.
      const solarWeather=sample=>Object.hasOwn(sample,"weather_pattern")
        ? ({sunny:"맑음",cloudy:"흐림",rain_snow:"비·눈"})[sample.weather_pattern] || "미상"
        : sample.sunny === 1 ? "맑음" : sample.sunny === 0 ? "맑지 않음 (기존 기록)" : "미상";
      samples.append(node("summary","일출 5분 관측"), table(
        ["시각","상승 시작 후 분","실내온도","외기온도","태양 고도","날씨 분류","원본 날씨","난방 OFF 후 분","난방 최고점 후 분","난방 최고온도"],
        cycle.analysis.solar_samples.map(sample => [
          this.cycleTime(new Date(sample.at * 1000).toISOString()), solarElapsed(sample),
          value(sample.temperature,unit,true), value(sample.outdoor_temperature,unit,true),
          value(sample.elevation,"°"), solarWeather(sample), sample.weather_state || "—",
          heaterElapsed(sample), heaterPeakElapsed(sample), value(sample.heater_peak_temperature,unit,true),
        ])));
      root.append(samples);
    }
    // Display the saved cooling profile even after the raw observations expire; related: curve_storage.py.
    const decline = cycle.curve_type === "COOLING" ? cycle.analysis?.cooling_decline : null;
    if (decline) {
      root.append(node("h3","지속 하강 관측","analysis-subheading"));
      if (decline.status === "observed" && Array.isArray(decline.windows)) {
        const evidence = node("dl",undefined,"analysis-evidence");
        evidence.append(node("dt","최고점부터 지속 하강까지"),node("dd",value(decline.onset_minutes,"분")));
        root.append(evidence,table(["최고점 이후 구간","15분 하강률","하강 가속도"],decline.windows.map(window=>[
          `${window.start_minutes}–${window.end_minutes} ${this.panelEnglish ? "min" : "분"}`,
          value(numeric(window.drop_rate_c_per_hour) ? window.drop_rate_c_per_hour * factor : null,`${unit}/h`),
          numeric(window.drop_acceleration_c_per_hour2) ? value(window.drop_acceleration_c_per_hour2 * factor,`${unit}/h²`) : "—",
        ])));
      } else {
        root.append(node("p",decline.status === "no_sustained_decline"
          ? "연속 관측 구간에서 지속 하강이 확인되지 않았습니다."
          : "최고점부터 이어지는 관측이 부족합니다."));
      }
    }
    // Show the saved policy, never rewrite older cycles using today's confirmation thresholds.
    // Related: curve_storage.py peak_confirmation evidence and history.py PeakTracker.
    const confirmation=cycle.analysis?.peak_confirmation;
    if(confirmation){
      root.append(node("h3","최고점 확정 조건","analysis-subheading"));
      root.append(node("p","첫 하락 보고 후 다음 실제 보고가 더 내려갔을 때 확정합니다. 같은 온도 반복은 확정하지 않습니다.","cycle-note"));
      root.append(table(["항목","저장 당시 기준","확인값"],[
        ["최고온도 대비 첫 하락",delta(confirmation.minimum_drop_c),delta(confirmation.observed_first_drop_c)],
        ["다음 보고의 추가 하락",delta(confirmation.minimum_extra_drop_c),delta(confirmation.observed_extra_drop_c)],
        ["확정 시 최고온도 대비 하락","—",delta(confirmation.observed_drop_c)],
        ["실제 보고 수",String(confirmation.minimum_reports),Number.isInteger(confirmation.observed_reports)?String(confirmation.observed_reports):"기록 없음"],
        [solar?"일출 이후 관측 상한":"OFF 이후 관측 상한",value(confirmation.maximum_wait_minutes,"분"),"—"],
      ]));
    }
    // Show measured sunrise comparisons only within this cycle. Related: curve_tracker.py, curve_storage.py.
    const excess=cycle.analysis?.sunrise_peak_excess;
    if(cycle.off_at && cycle.curve_type!=="COOLING" && numeric(excess?.sunrise_at)
        && Date.parse(cycle.started_at)<=excess.sunrise_at*1000 && excess.sunrise_at*1000<=Date.parse(cycle.ended_at)
        && (numeric(excess.maximum_excess)||numeric(excess.first_at))){
      const formatAt=seconds=>numeric(seconds)?new Date(seconds*1000).toLocaleString(this._hass?.language||"ko-KR",{timeZone:this._hass?.config?.time_zone||"Asia/Seoul"}):"—";
      root.append(node("h3","일출 이후 예상 최고점 초과","analysis-subheading"));
      root.append(table(["항목","기록"],[
        ["OFF 당시 예상 최고점",value(excess.predicted_peak,unit,true)],
        ["일출 시각",formatAt(excess.sunrise_at)],
        [`최초 ${delta(excess.threshold ?? 1)} 이상 초과`,numeric(excess.first_at)?`${formatAt(excess.first_at)} · ${value(excess.first_temperature,unit,true)}`:numeric(excess.maximum_excess)?"기준 미도달":"일출 이후 관측 없음"],
        ["일출 이후 최대 초과폭",delta(numeric(excess.maximum_excess)?Math.max(0,excess.maximum_excess):null)],
      ]));
    }
    // Control holds are independent of cycle acceptance. Related: curve_learning.py.
    const holdReason = {UNSUPPORTED_LATE_PEAK:"유사 회차에서 반복되지 않은 늦은 최고점",
      UNSUPPORTED_EARLY_PEAK:"비슷한 난방 시간에 비해 최고점이 이르고 잔열 상승량이 작음",
      SUNRISE_PEAK_EXCESS:"일출 이후 예측 최고 온도 초과로 학습 제외",
      INCONSISTENT_RESIDUAL:"유사 회차와 잔열 상승량 또는 최고점 지연이 크게 다름"}[cycle.control_learning_hold];
    if (holdReason) root.append(node("p",`정지 제어 학습 보류 · ${holdReason}`,"cycle-note"));
    if(cycle.accepted===false){
      root.append(node("h3","품질 검사 근거","analysis-subheading"));
      const checks=cycle.analysis?.checks;
      const checkLabels={OBSERVATION_VALID:"관측 연속성",AWAY_CYCLE:"프리셋",INSUFFICIENT_BUCKETS:"버킷 개수",
        HEATING_RUNTIME_BELOW_MINIMUM:"실제 난방 가동시간",INSUFFICIENT_ON_BUCKETS:"난방 중 완료된 5분 구간",
        INVALID_RESIDUAL_RISE:"잔열 상승량",INVALID_PEAK_DELAY:"최고점 지연",IMPLAUSIBLE_FIVE_MINUTE_DELTA:"5분 변화량 최대 절댓값",CURVE_DEVIATION:"기존 커브 편차"};
      if(Array.isArray(checks)){
        root.append(node("p","저장 당시 기준과 관측값입니다. 최종 판정은 첫 제외 사유를 따르며, 아래는 각 조건의 검사 근거입니다.","cycle-note"));
        const formatCheck=(number,check)=>check.unit==="°C"?delta(number):value(number,check.unit==="minutes"?"분":check.unit==="buckets"?"개":"");
        root.append(table(["검사 항목","실제 관측","허용 기준","결과"],checks.map(check=>{
          let actual=formatCheck(check.actual,check),allowed=numeric(check.min)&&numeric(check.max)?`${formatCheck(check.min,check)} ~ ${formatCheck(check.max,check)}`:numeric(check.min)?`${formatCheck(check.min,check)} 이상`:numeric(check.max)?`${formatCheck(check.max,check)} 이하`:"—";
          if(check.code==="OBSERVATION_VALID"){actual=check.actual||"무효화 사유 없음";allowed="무효화 사유 없음";}
          if(check.code==="AWAY_CYCLE"){actual=({home:"재실",away:"외출"})[check.actual]||check.actual;allowed="외출 이외";}
          if(check.nonfinite)actual+=" · 비정상 수치 포함";
          if(check.code==="CURVE_DEVIATION"){
            actual=`누적 편차 ${formatCheck(check.actual,check)} · 비교 ${check.comparable_count}개 · 큰 편차 ${check.large_count}개`;
            allowed=`누적 ≤ ${formatCheck(check.max,check)} · ${delta(check.bucket_difference_limit)} 초과 버킷 ${check.large_count_limit}개 미만`;
          }
          return [checkLabels[check.code]||check.code,actual,allowed,check.applicable===false?"비교 증거 부족":check.passed?"통과":"미충족"];
        })));
        const deviation=checks.find(check=>check.code==="CURVE_DEVIATION");
        if(deviation?.compared?.length){const details=disclosure("quality-deviation");details.append(node("summary","기존 커브와 비교한 버킷"),table(["구간","실측 변화","기준 변화"],deviation.compared.map(row=>[`${row.index*5}–${(row.index+1)*5}분`,delta(row.actual),delta(row.reference)])));root.append(details);}
      }else root.append(node("p","구형 기록에는 당시 측정값과 허용 기준이 저장되지 않았습니다. 사유 코드와 시각만 확인할 수 있습니다."));
    }
    // Show saved confidence deltas separately from today's averages. Related: curve_memory.py.
    if(learning?.applied){
      root.append(node("h3","학습 반영 결과","analysis-subheading"));
      if(changes.length){
        const details=disclosure("learning-changes");
        details.append(node("summary","최근 학습 5분 구간 반영 전후"),table(["구간","반영 전","반영 후","학습 횟수"],changes.map(({interval,prior,row})=>[
          interval,prior?learnedDelta(prior.delta):Array.isArray(learning.before?.current)?"신규":"기록 없음",learnedDelta(row.delta),
          numeric(row.samples)?`${prior?.samples??"–"} → ${row.samples}회`:"기록 없음"])));
        root.append(details);
      }
      // Older snapshots retained only recent per-bin scores. Never substitute minima.
      // Related: curve_storage.py, curve_memory.py.
      const savedScores=snapshot=>{
        const scores=snapshot?.diagnostics||{};
        const bins=snapshot?.promotion?.buckets;
        if("current_average_confidence" in scores || !Array.isArray(bins))return scores;
        let total=0,count=0;
        for(const bin of bins){
          if(bin.index!==count)break;
          if(!numeric(bin.score)||bin.score<0||bin.score>1)return scores;
          total+=bin.score;
          count++;
        }
        return {...scores,current_average_confidence:count?total/count:null};
      };
      const before=savedScores(learning.before),after=savedScores(learning.after);
      const percent=n=>numeric(n)?`${(n*100).toFixed(1)}%`:"기록 없음";
      const scores=[["최근 커브 평균 신뢰도","current_average_confidence"],["장기 커브 평균 신뢰도","long_term_average_confidence"],
        ["최근 잔열 그룹 최고","off_current_confidence"],["장기 잔열 그룹 최고","off_long_term_confidence"]];
      root.append(table(["저장 당시 신뢰도","반영 전","반영 후","변화"],scores.filter(([,key])=>!key.startsWith("off_")||before.response_groups||after.response_groups||before[key]||after[key]).map(([label,key])=>{
        const a=before[key],b=after[key];
        const change=numeric(a)&&numeric(b)?Number(((b-a)*100).toFixed(1)):null;
        return [label,percent(a),percent(b),change===null?"—":change===0?"유지":`${change>0?"+":""}${change}%p`];
      })));
    }else if(!learning)root.append(node("p","구형 기록에는 학습 전후 비교가 저장되지 않았습니다."));
    root.append(node("h3","5분 관측 버킷","analysis-subheading"));
    root.append(node("p",cycle.curve_type==="COOLING"?"최고점부터 경과시간 · 각 구간 온도 변화량입니다. 위 평균·누적값은 Predictive ON에 쓰이는 이 버킷을 기준으로 계산합니다.":"난방 ON부터 경과시간 · OFF 이후 최고점까지의 관측도 포함합니다.","cycle-note"));
    if(cycle.buckets?.length){
      root.append(node("div",undefined,"analysis-bucket-chart"));
      const details=disclosure("raw-buckets");details.append(node("summary",`전체 ${cycle.buckets.length}개 버킷 보기`),table(["구간","온도 변화량"],cycle.buckets.map(bucket=>[`${bucket.index*5}–${(bucket.index+1)*5}분`,delta(bucket.delta)])));root.append(details);
    }else root.append(node("p",({expired:"보존기간이 지나 원본 버킷이 삭제되었습니다. 사이클 사유와 저장된 분석 정보는 유지됩니다.",empty:"이 사이클에는 유효한 버킷이 없습니다.",unavailable:"원본 버킷이 없습니다. 구형 기록은 보존기간 경과 여부와 원래 개수를 확인할 수 없습니다."})[cycle.raw_status]||"원본 버킷을 확인할 수 없습니다."));
    root.append(node("p",`사이클 ID: ${cycle.id}`,"cycle-note"));
    // Fold saved technical evidence without mixing it with the live model; related: curve_storage.py.
    const extra=disclosure("technical","analysis-technical");extra.append(node("summary","추가 관측값과 사유 코드"));
    const keep=new Set(cycle.curve_type==="COOLING"?["최고점 이후 평균 변화율 (저장 버킷 기준)","최고점 이후 누적 변화량 (저장 버킷 합계)"]:["난방 지속시간","최고 온도","잔열 상승량"]);
    const extraMetrics=node("dl",undefined,"analysis-evidence");
    for(const label of [...metrics.querySelectorAll("dt")])if(!keep.has(label.textContent))extraMetrics.append(label,label.nextElementSibling);
    extra.append(extraMetrics,node("p",reason("최종 품질 판정",cycle.quality_reason)));
    for(const paragraph of [...root.children])if(paragraph.classList.contains("cycle-note"))extra.append(paragraph);
    metrics.after(extra);
    const sectionIds={"지속 하강 관측":"cooling-decline","최고점 확정 조건":"peak-confirmation","일출 이후 예상 최고점 초과":"sunrise-excess","품질 검사 근거":"quality","학습 반영 결과":"learning","5분 관측 버킷":"buckets"};
    let group=null;
    for(const child of [...root.children]){
      if(child.matches("h3.analysis-subheading")){
        group=disclosure(sectionIds[child.textContent],"analysis-technical");
        group.append(node("summary",child.textContent==="5분 관측 버킷"?"5분 관측 데이터":child.textContent));
        child.before(group);child.remove();
      }else if(group&&child!==group)group.append(child);
    }
    for(const element of root.querySelectorAll("p,summary,th,td")){
      for(const text of [...element.childNodes])if(text.nodeType===Node.TEXT_NODE)text.textContent=text.textContent.replaceAll("Current","최근 학습").replaceAll("Long-term","장기 학습").replaceAll("버킷","5분 구간").replaceAll("승격","반영");
    }
    for(const details of root.querySelectorAll("details")){
      details.open=Boolean(opened.get(details.dataset.disclosureKey));
      details.addEventListener("toggle",()=>{if(details.open)this.drawCycleBuckets();});
    }
    this.positionCycleDetail();
    this.drawCycleBuckets();
  }

  // Keep the selected record adjacent to its evidence on mobile; related: drawCycleAnalysis.
  positionCycleDetail() {
    const detail=this.shadowRoot.querySelector(".analysis-detail"),workspace=this.shadowRoot.querySelector(".analysis-workspace");
    if(!detail||!workspace)return;
    const selected=this.shadowRoot.querySelector('.analysis-record[aria-pressed="true"]');
    const inline=window.matchMedia("(max-width:900px)").matches&&Boolean(selected);
    detail.classList.toggle("inline-detail",inline);
    if(inline)selected.after(detail);else workspace.append(detail);
  }

  drawCycleBuckets() {
    const chart=this.shadowRoot.querySelector(".analysis-bucket-chart");if(!chart)return;
    const cycle=this.cyclesData?.cycles?.find(item=>this.cycleKey(item)===this.selectedCycle);
    const unit=this._hass?.config?.unit_system?.temperature||"°C",factor=unit==="°F"?1.8:1;
    const rows=(cycle?.buckets||[]).filter(row=>Number.isInteger(row.index)&&typeof row.delta==="number"&&Number.isFinite(row.delta)).map(row=>({...row,delta:row.delta*factor}));
    chart.replaceChildren();const width=chart.clientWidth;if(width<100||!rows.length)return;
    const left=52,right=width-12,top=25,bottom=158,low=Math.min(0,...rows.map(row=>row.delta)),high=Math.max(0,...rows.map(row=>row.delta)),pad=Math.max((high-low)*.15,.03*factor),min=low-pad,max=high+pad,end=Math.max(10,...rows.map(row=>(row.index+1)*5));
    const x=minute=>left+minute/end*(right-left),y=delta=>bottom-(delta-min)/(max-min)*(bottom-top),ns="http://www.w3.org/2000/svg";
    const svg=document.createElementNS(ns,"svg");svg.setAttribute("viewBox",`0 0 ${width} 200`);svg.setAttribute("role","img");
    svg.setAttribute("aria-label",`사이클 5분 온도 변화 (${unit}), ${rows.length}개 버킷`);
    const add=(tag,attrs,text)=>{const element=document.createElementNS(ns,tag);Object.entries(attrs).forEach(([key,value])=>element.setAttribute(key,value));if(text!==undefined)element.textContent=text;svg.append(element);return element;};
    for(let index=0;index<3;index++){const value=min+(max-min)*index/2;add("path",{class:"grid",d:`M${left} ${y(value)}H${right}`});add("text",{x:left-5,y:y(value)+4,"text-anchor":"end"},value.toFixed(2));}
    for(let index=0;index<3;index++)add("text",{x:x(end*index/2),y:178,"text-anchor":index===0?"start":index===2?"end":"middle"},`${Math.round(end*index/2)}분`);
    add("text",{x:left,y:15},`5분 온도 변화 (${unit})`);let path="",previous=-2;
    for(const row of rows){path+=`${row.index===previous+1?"L":"M"}${x((row.index+1)*5)} ${y(row.delta)}`;previous=row.index;}
    add("path",{class:"actual",d:path});
    for(const row of rows){const circle=add("circle",{cx:x((row.index+1)*5),cy:y(row.delta),r:3,fill:"var(--primary-color,#03a9f4)"});const title=document.createElementNS(ns,"title");title.textContent=`${row.index*5}–${(row.index+1)*5}분: ${row.delta.toFixed(3)} ${unit}`;circle.append(title);}
    chart.append(svg);
  }

  // Query one HA-local day independently of the dashboard's rolling history.
  // Related: curve_api.py, runtime.py, morning_optimizer.py.
  v19Day(ms) {
    const parts=new Intl.DateTimeFormat("en-CA",{timeZone:this._hass?.config?.time_zone||"Asia/Seoul",
      year:"numeric",month:"2-digit",day:"2-digit"}).formatToParts(ms);
    return ["year","month","day"].map(k=>parts.find(p=>p.type===k).value).join("-");
  }

  renderMorningResult(root,sim,heating) {
    root.replaceChildren();
    root.hidden=!sim;
    if(!sim)return;
    const english=/^en/i.test(this._hass?.language||this._hass?.locale?.language||"");
    const tr=(ko,en)=>english?en:ko,finite=Number.isFinite;
    const clock=new Intl.DateTimeFormat("en-GB",{timeZone:this._hass?.config?.time_zone||"Asia/Seoul",hour:"2-digit",minute:"2-digit",second:"2-digit"});
    const time=t=>finite(t)?clock.format(t*1000):"—";
    const temp=v=>finite(v)?v.toFixed(2)+" °C":"—";
    const add=(parent,tag,value)=>{
      const element=document.createElement(tag);
      if(value!=null)element.textContent=value;
      parent.append(element);return element;
    };
    const duration=v=>{
      if(!finite(v))return "—";
      const seconds=Math.max(0,Math.round(v)),m=Math.floor(seconds/60),s=seconds%60;
      return [m?m+tr("분"," min"):"",s||!m?s+tr("초"," sec"):""].filter(Boolean).join(" ");
    };
    const running=heating??(sim.action==="continue");
    const title=running?(sim.base==="PREDICTIVE_OFF"?tr("가동 연장","Extend"):tr("가동 유지","Continue")):
      (sim.base==="HEATING"?tr("조기 정지","Stop early"):tr("난방 정지","Stop"));
    const why={covered:tr("출근까지 유지 가능","Covered until departure"),coverage:tr("목표온도 도달 대기","Heating to target"),
      peak_limit:tr("최고온도 제한","Peak limit"),extension_elapsed:tr("연장 종료","Extension ended"),time_limit:tr("시간 제한","Time limit")};
    add(root,"strong",[title,finite(sim.granted_seconds)?duration(sim.granted_seconds):"",why[sim.reason]].filter(Boolean).join(" · "));
    const grid=add(root,"div");grid.className="morning-values";
    for(const [name,value,note] of [
      [tr("현재까지 가동","Elapsed"),duration(sim.elapsed*60),tr("평가 ","Review ")+time(sim.evaluated_at)],
      [tr("예상 최고온도","Peak"),temp(sim.peak),time(sim.peak_at)],
      [tr("냉각 중 최저","Cooling minimum"),temp(sim.minimum),tr("하한 ","Floor ")+temp(sim.lower)],
      [tr("출근 예상온도","Departure"),temp(sim.departure),time(sim.departure_at)]]){
      const cell=add(grid,"div");add(cell,"span",name);add(cell,"b",value);add(cell,"span",note);
    }
    add(root,"small",tr("지금 정지 기준 · 냉각 ","If stopped now · Cooling ")+duration(sim.cooling_minutes*60)+
      tr(" · 최고온도 범위 "," · Peak range ")+temp(sim.target)+" – "+temp(sim.upper));
    if(running&&finite(sim.review_seconds))add(root,"small",tr("다음 평가 ","Next review ")+time(sim.evaluated_at+sim.review_seconds)+
      " ("+duration(sim.review_seconds)+tr(" 후", " later")+")"+(finite(sim.projected_peak)?
      tr(" · 추가 가동 "," · Additional heat ")+duration(sim.seconds)+tr(" 시 최고 "," → peak ")+temp(sim.projected_peak):""));
  }

  syncV19() {
    const root=this.shadowRoot.querySelector(".v19");
    if(!root)return;
    const en=/^en/i.test(this._hass?.language||this._hass?.locale?.language||"");
    const id=this.registry?.find(item=>item.unique_id===this.selectedEntry)?.entity_id;
    const key=[id,this.generation,this._hass?.config?.time_zone,en,this._hass?.config?.unit_system?.temperature].join("|");
    if(key===this.v19Key)return;
    this.v19Key=key; this.v19Id=id;this.v19Request={};
    this.v19Text=(ko,english)=>en?english:ko;
    const tr=this.v19Text,date=root.querySelector("input");
    date.max=this.v19Day(Date.now());date.value=date.max;
    date.setAttribute("aria-label",tr("비교 날짜","Comparison date"));
    root.querySelector("h2").textContent=tr("아침 절약 · 운전 이력","Morning savings · Run history");
    root.querySelector(".v-load").textContent=tr("조회","Load");
    root.querySelector(".v-content").replaceChildren();
    root.querySelector(".v-status").textContent=tr("날짜를 선택하면 난방 판단 시점별 예측과 실측을 확인할 수 있습니다.","Choose a date to compare the forecast at each review with measured temperatures.");
  }

  async loadV19() {
    const root=this.shadowRoot.querySelector(".v19"),date=root.querySelector("input"),day=date.value;
    const status=root.querySelector(".v-status"),body=root.querySelector(".v-content"),tr=this.v19Text;
    const id=this.v19Id,request=this.v19Request={};
    body.replaceChildren();
    date.max=this.v19Day(Date.now());
    if(!day||day>date.max||!id){status.textContent=tr("날짜와 기기를 확인하세요.","Check the date and device.");return;}
    status.textContent=tr("기록을 읽는 중…","Loading…");
    try {
      const midnight=Date.parse(day+"T00:00:00Z"),span=86400000;
      const edge=after=>{
        let lo=midnight-span,hi=midnight+2*span;
        while(hi-lo>1){
          const m=Math.floor((lo+hi)/2),d=this.v19Day(m);
          if(d<day||(after&&d===day))lo=m;else hi=m;
        }
        return hi;
      };
      const start=edge(false),end=Math.min(Date.now(),edge(true)-1);
      const calls=[];
      for(let t=start;t<end;t+=span)calls.push(this.loadOperationHistory(id,t,Math.min(t+span,end)));
      const batches=await Promise.all(calls);
      if(this.v19Request!==request||!this.isConnected)return;
      if(!batches.length||batches.some(b=>b?.status!=="ready"))throw Error("history");
      const events=batches.flatMap(b=>b.events||[]).sort((a,b)=>a.at-b.at);
      // Include dispatched V19 changes alongside shadow records. Related: runtime.py.
      const reviews=events.filter((e,i)=>e.kind==="morning_v19"&&typeof e.data?.applied==="boolean"&&
        e.at*1000>=start&&e.at*1000<=end&&Number.isFinite(e.data.started_at)&&Number.isFinite(e.data.deadline)&&
        e.data.started_at<=e.at&&e.at<e.data.deadline&&events.findIndex(x=>x.kind===e.kind&&x.at===e.at)===i);
      if(!reviews.length){status.textContent=tr("이 날짜에는 아침 절약 기록이 없습니다.","No morning reviews on this date.");return;}
      const from=Math.max(start,Math.min(...reviews.map(e=>e.data.started_at*1000)));
      const until=Math.min(end,Math.max(...reviews.map(e=>e.data.deadline*1000)));
      let rows=[];
      try{
        const response=await this.callWebSocketWithTimeout({type:"history/history_during_period",
          start_time:new Date(from).toISOString(),end_time:new Date(until).toISOString(),entity_ids:[id],
          include_start_time_state:true,significant_changes_only:false,minimal_response:false,no_attributes:false});
        rows=this.decodeHistory(response?.[id]||[],from,until);
      }catch{ /* Retain archived review observations even without Recorder. */ }
      if(this.v19Request!==request||!this.isConnected)return;
      status.textContent=tr("전체 판단 ","Reviews ")+reviews.length+" · "+tr("실시간 예측 ","Live forecasts ")+reviews.filter(e=>e.data.simulation).length;
      this.drawV19(body,reviews,events,rows);
    } catch {
      if(this.v19Request===request){body.replaceChildren();status.textContent=tr("운전 이력을 읽지 못했습니다. 연결과 권한을 확인하세요.","Operation history unavailable. Check access and connectivity.");}
    }
  }

  // Keep observed edges separate from the simulated choice and its minute-equivalent cost.
  // Related: morning_optimizer.py and operation_history_storage.py.
  drawV19(body,reviews,events,rows) {
    const tr=this.v19Text,finite=Number.isFinite;
    const node=(parent,tag,value,cls)=>{
      const n=document.createElement(tag);if(value!=null)n.textContent=value;
      if(cls)n.className=cls;parent.append(n);return n;
    };
    const clock=new Intl.DateTimeFormat("en-GB",{timeZone:this._hass.config?.time_zone||"Asia/Seoul",hour:"2-digit",minute:"2-digit"});
    const time=t=>clock.format(t*1000),fmt=(v,k=1)=>finite(v)?v.toFixed(k):"—";
    const tools=node(body,"div",null,"v-tools"),selector=node(tools,"select");
    selector.setAttribute("aria-label",tr("판단 시각","Review time"));
    for(const [i,e] of reviews.entries()){
      node(selector,"option",time(e.at)+" · "+(e.data.heating?tr("가동 중","Running"):tr("정지 결정","Stop decision"))+" · "+tr("시작 ","Start ")+time(e.data.started_at)).value=i;
    }
    const last=reviews.map(e=>e.data.heating).lastIndexOf(false);
    selector.selectedIndex=last<0?reviews.length-1:last;
    const detail=node(body,"div");
    selector.onchange=()=>{
      detail.replaceChildren();
      const {at,data:d}=reviews[selector.selectedIndex],start=d.started_at,end=d.deadline;
      const names={extend:tr("추가 가열","Extend"),hold:tr("기존 정지 유지","Keep stop"),continue:tr("계속 가동","Continue"),
        shorten:tr("조기 정지","Stop early"),abstain:tr("판단 보류","Abstain")};
      const reason={ok:tr("가능","Eligible"),gap:tr("자료 부족","Missing data"),runtime:tr("시간 제한","Runtime limit"),
        peak_cap:tr("최고온도 제한","Peak limit"),above_target:tr("출근 온도 초과","Departure limit"),
        low:tr("최저온도 부족","Low temperature"),no_improvement:tr("위험 감소 없음","No risk reduction"),
        guard:tr("단축 조건 확인","Early stop check"),insufficient:tr("학습 부족","Insufficient history"),
        missing_measurement:tr("측정값 누락","Missing measurement"),comparison_error:tr("계산 오류","Calculation error")};
      const choices=Array.isArray(d.candidates)?d.candidates.filter(c=>finite(c?.minutes)&&finite(c.extra)):[];
      const chosen=choices.findIndex((c,i)=>d.heating?(d.action==="shorten"&&i===0)||(d.action==="continue"&&i===1):c.extra===d.extra);
      const minute=tr("분"," min"),pct=v=>finite(v)?fmt(v*100)+"%":"—";
      const label=(c,i)=>d.heating?(i?tr("5분 더 가동","Wait 5 min"):tr("지금 정지","Stop now")):
        c.extra?"+"+fmt(c.extra)+"°C":tr("기존 유지","Baseline");
      const edges=events.filter(e=>e.kind==="heater"&&e.at>=start-1&&e.at<=end&&typeof e.data?.on==="boolean");
      const off=edges.find(e=>!e.data.on),restart=off&&edges.find(e=>e.at>off.at&&e.data.on);
      const sim=d.simulation;
      if(sim){
        const card=node(detail,"div",null,"morning-result");
        this.renderMorningResult(card,sim,d.actual_heating??d.heating);
        node(detail,"p",tr("정지 확인 ","Confirmed OFF ")+(off?time(off.at):"—")+
          tr(" · 재가동 확인 "," · Confirmed restart ")+(restart?time(restart.at):"—"),"v-summary");
      }else if(d.live_review){
        const why={missing_live_peak:tr("최고점 자료 부족","Peak data unavailable"),
          insufficient_live_data:tr("냉각 또는 가동 자료 부족","Insufficient cooling or runtime data")};
        node(detail,"p",tr("기본 제어","Standard control")+" · "+(why[d.live_review]||tr("절약 평가 제외","Savings review skipped")),"v-summary");
      }else node(detail,"p",tr("기존 판단 ","Controller ")+(d.heating?tr("가동","Run"):tr("정지","Stop"))+
        "  ·  V19 "+(names[d.action]||"—")+(d.extra>0?" +"+fmt(d.extra)+"°C":"")+
        (d.applied?tr(" (제어 적용)"," (applied)"):tr(" (변경 없음)"," (unchanged)"))+
        (d.applied&&finite(d.until)?tr(" · 연장 한도 "," · Extend until ")+time(d.until):"")+
        "  ·  "+tr("출근 ","Departure ")+time(end)+"  ·  "+tr("정지 확인 ","Confirmed OFF ")+(off?time(off.at):"—")+
        "  ·  "+tr("재가동 확인 ","Confirmed restart ")+(restart?time(restart.at):"—"),"v-summary");
      const actual=rows.filter(r=>r.time>=start*1000&&r.time<=end*1000).map(r=>[r.time/1000,
        finite(r.current)&&this._hass.config?.unit_system?.temperature==="°F"?(r.current-32)/1.8:r.current]);
      const last=actual.at(-1);
      const observed=last&&finite(last[1])&&end-last[0]<=330&&Date.now()>=end*1000?last:null;
      node(detail,"p",tr("첫 가동 ","First run ")+(off?fmt((off.at-start)/60)+minute:"—")+
        " · "+tr("출근 ","Departure ")+time(end)+" · "+tr("직전 실측 ","Last reading ")+
        (observed?fmt(observed[1],2)+"°C ("+time(observed[0])+")":"—")+
        " · "+tr("목표 범위 ","Target band ")+fmt(d.floor)+"–"+fmt(d.target)+"°C");
      if(!actual.some(p=>finite(p[1]))){
        actual.splice(0,actual.length,...reviews.filter(e=>e.data.cycle_id===d.cycle_id).map(e=>[e.at,e.data.temperature]));
        node(detail,"p",tr("Recorder 온도가 없어 판단 당시 실측점만 표시합니다.","Recorder unavailable. Showing review measurements only."));
      }
      const key=node(detail,"div",null,"v-key");
      for(const [color,title] of [["#1684cd",tr("실측","Measured")],["#d97706",sim?tr("지금 정지 시 냉각 예측","Cooling if stopped then"):tr("선택한 후보 예측","Selected forecast")],["#0d9488",tr("히터 ON","Heater ON")]]){
        if(d.live_review&&!sim&&color==="#d97706")continue;
        node(key,"span",title).style.setProperty("--line",color);
      }
      const plot=node(detail,"div",null,"v-scroll"),note=node(detail,"p");
      if(sim){
        const trace=Array.isArray(sim.trace)?sim.trace.filter(p=>Array.isArray(p)&&finite(p[0])&&finite(p[1])&&p[0]>=at&&p[0]<=end):[];
        this.plotV19(plot,actual,trace,edges,d,at,time);
        note.textContent=trace.length?tr("점선은 평가 당시 정지했을 경우 최고점부터 출근까지의 냉각 예측입니다.","The dashed line shows predicted cooling from peak to departure if stopped at review."):
          tr("이 기록에는 냉각 곡선이 없습니다.","No cooling trace was stored for this review.");
        return;
      }
      if(d.live_review){this.plotV19(plot,actual,[],edges,d,at,time);return;}
      if(!choices.length){
        this.plotV19(plot,actual,[],edges,d,at,time);
        note.textContent=reason[d.reason]||tr("후보 정보 없음","No candidate data");return;
      }
      node(detail,"p",tr("후보를 눌러 곡선을 비교하세요. 비용은 가동시간 + 위험도 × (재가동 예상시간 + 가중치)입니다.",
        "Select a candidate to view its forecast. Cost = run time + risk × (restart duration + penalty)."));
      node(detail,"p",tr("재가동 예상 ","Restart ")+fmt(d.restart_minutes)+minute+" · "+tr("가중치 ","Penalty ")+fmt(d.penalty)+minute+
        " · "+tr("비교 표본 ","Sample count ")+(d.support??"—"));
      const table=node(node(detail,"div",null,"v-scroll"),"table"),head=node(node(table,"thead"),"tr");
      for(const title of [tr("후보","Option"),tr("가동(분)","Run (min)"),tr("최고 °C","Peak °C"),tr("출근 °C","Departure °C"),
        tr("위험도","Risk"),tr("비용(분)","Cost (min)"),tr("판정","Verdict")])node(head,"th",title);
      const tbody=node(table,"tbody");
      const buttons=choices.map((c,i)=>{
        const row=node(tbody,"tr"),btn=node(node(row,"td"),"button",label(c,i));
        const cost=finite(c.cost)?c.cost:finite(c.risk)&&finite(d.restart_minutes)&&finite(d.penalty)?c.minutes+c.risk*(d.restart_minutes+d.penalty):null;
        for(const val of [fmt(c.minutes),fmt(c.peak,2),fmt(c.end,2),pct(c.risk),fmt(cost,2),
          i===chosen?tr("V19 선택","V19 choice"):reason[c.reason]||"—"])node(row,"td",val);
        btn.onclick=()=>{
          buttons.forEach((b,j)=>{b.setAttribute("aria-pressed",String(i===j));b.closest("tr").classList.toggle("selected",i===j);});
          const trace=(Array.isArray(c.trace)?c.trace:[]).filter(p=>finite(p?.[0])&&finite(p?.[1])&&p[0]>=0&&at+p[0]*60<=end+1)
            .map(([t,v])=>[at+t*60,v]);
          this.plotV19(plot,actual,trace,edges,d,at,time);
          note.textContent=label(c,i)+" · "+(trace.length?tr("예측 최저 ","Forecast low ")+fmt(c.low,2)+"°C":
            tr("저장된 예측 곡선이 없습니다. 표의 요약값을 확인하세요.","No stored forecast trace. See the summary values."));
        };return btn;
      });
      buttons[chosen<0?0:chosen].click();
    };
    selector.onchange();
  }

  // SVG geometry uses only finite measurements, with visible breaks across sensor gaps.
  // Related: decodeHistory, morning_optimizer.py.
  plotV19(container,actual,trace,edges,d,at,time) {
    const start=d.started_at,end=d.deadline,finite=Number.isFinite;
    const vals=[d.target,d.floor,d.temperature,...actual.map(p=>p[1]),...trace.map(p=>p[1])].filter(finite);
    container.replaceChildren();if(!vals.length)return;
    const lo=Math.floor((Math.min(...vals)-.1)*5)/5,hi=Math.ceil((Math.max(...vals)+.1)*5)/5;
    const x=t=>58+684*(t-start)/(end-start),y=v=>222-180*(v-lo)/(hi-lo);
    function add(parent,name,attrs,text){
      const n=document.createElementNS("http://www.w3.org/2000/svg",name);
      for(const [k,v] of Object.entries(attrs))n.setAttribute(k,v);
      if(text!=null)n.textContent=text;parent.append(n);return n;
    }
    const svg=add(container,"svg",{viewBox:"0 0 790 268",role:"img","aria-label":this.v19Text("실측 및 예상 온도","Measured and forecast temperatures")});
    const line=(x1,y1,x2,y2,stroke,dash="")=>add(svg,"line",{x1,y1,x2,y2,stroke,"stroke-dasharray":dash});
    const txt=(x,y,t,anchor="middle")=>add(svg,"text",{x,y,"text-anchor":anchor,fill:"currentColor","font-size":13},t);
    if(finite(d.target)&&finite(d.floor)&&d.target>d.floor)
      add(svg,"rect",{x:58,y:y(d.target),width:684,height:y(d.floor)-y(d.target),fill:"#0d9488",opacity:.09});
    for(let j=0;j<=4;j++){
      const v=lo+j*(hi-lo)/4;
      line(58,y(v),742,y(v),"var(--divider-color,#ddd)");txt(49,y(v)+4,v.toFixed(1),"end");
    }
    txt(49,24,"°C","end");
    for(let j=0;j<=6;j++){const t=start+j*(end-start)/6;txt(x(t),254,time(t));}
    edges.forEach((e,i)=>{
      if(!e.data.on)return;
      const next=edges.slice(i+1).find(r=>!r.data.on);
      add(svg,"circle",{cx:x(Math.max(start,e.at)),cy:231,r:3,fill:"#0d9488"});
      if(next)add(svg,"rect",{x:x(Math.max(start,e.at)),y:228,width:Math.max(0,x(next.at)-x(Math.max(start,e.at))),height:6,fill:"#0d9488"});
    });
    line(x(at),36,x(at),222,"currentColor","3 4");
    txt(Math.max(115,Math.min(700,x(at))),24,this.v19Text("판단 ","Review ")+time(at));
    for(const [pts,color,kind] of [[actual,"#1684cd","actual"],[trace,"#d97706","forecast"]]){
      let path="",last=null;
      for(const [t,v] of pts){
        if(!finite(t)||!finite(v)){last=null;continue;}
        const gap=last===null||(kind==="actual"&&t-last>900);
        path+=(gap?"M":"L")+x(t)+" "+y(v)+" ";
        if(gap||kind==="forecast"&&t===pts.at(-1)[0])add(svg,"circle",{cx:x(t),cy:y(v),r:3,fill:color});
        last=t;
      }
      if(path)add(svg,"path",{d:path,stroke:color,fill:"none","stroke-width":3,"stroke-dasharray":kind==="forecast"?"7 4":"","data-series":kind});
    }
  }

  syncHistory() {
    const entry = this.registry.find(item => item.unique_id === this.selectedEntry);
    const unit = this._hass?.config?.unit_system?.temperature || "°C";
    const valid = this.isConnected && this.registryStatus === "ready" && entry && this._hass?.states?.[entry.entity_id] && this._hass?.connection?.connected !== false;
    if (this.activeTab !== "dashboard") return;
    const key = valid ? `${entry.unique_id}:${entry.entity_id}:${this.historyHours}:${unit}:${this.generation}` : null;
    const picker = this.shadowRoot.querySelector(".history-period");
    if (picker) picker.value = String(this.historyHours);
    if (key === this.historyKey) return;
    this.historyKey = key;
    this.historyRequest += 1;
    this.historyStart = null; this.historyEnd = null;
    this.historyRows = [];
    this.operationEvents = [];
    this.historyStatus = "idle";
    this.drawHistory();
    if (key) this.loadHistory();
  }

  // Read confirmed observations from the integration DB, with a fallback for older installations.
  // Related: curve_api.py and climate.py.
  async loadOperationHistory(entityId,start,end) {
    if (this._hass.states[entityId]?.attributes?.operation_history_available !== true)
      return {status:"unavailable",events:[]};
    try {
      return await this.callWebSocketWithTimeout({type:"adaptive_floor_heating/operation_history",
        entity_id:entityId,start:start/1000,end:end/1000});
    } catch {
      return {status:"unavailable",events:[]};
    }
  }

  async loadHistory() {
    if (!this.historyKey || !this.isConnected) return;
    const key = this.historyKey;
    const request = ++this.historyRequest;
    const entry = this.registry.find(item => item.unique_id === this.selectedEntry);
    const end = Date.now();
    const start = end - this.historyHours * 3600000;
    this.historyStatus = "loading";
    this.drawHistory();
    let timeout;
    try {
      const heaterIds = (this._hass.states[entry.entity_id]?.attributes?.heater_entity_ids || [])
        .filter(id => typeof id === "string" && id.startsWith("switch."));
      const [recorder,operation] = await Promise.allSettled([Promise.race([
        this._hass.callWS({type:"history/history_during_period", start_time:new Date(start).toISOString(), end_time:new Date(end).toISOString(), entity_ids:[entry.entity_id,...heaterIds], include_start_time_state:true, significant_changes_only:false, minimal_response:false, no_attributes:false}),
        new Promise((resolve, reject) => {timeout = setTimeout(() => reject(new Error("timeout")), 15000);}),
      ]),this.loadOperationHistory(entry.entity_id,start,end)]);
      if (key !== this.historyKey || request !== this.historyRequest || !this.isConnected) return;
      const response = recorder.value;
      const operationHistory = operation.value;
      if (recorder.status === "rejected" && !operationHistory?.events?.length) throw recorder.reason;
      this.historyStart = start;
      this.historyEnd = end;
      this.operationEvents = operationHistory?.events || [];
      // Refresh reservation evidence after its cycle-matched events arrive. Related: reservationEvidence().
      const selected=this.selectedState();
      this.renderPrediction(selected,!selected || ["unavailable","unknown"].includes(selected.state),this._hass?.config?.unit_system?.temperature || "°C");
      this.historyRows = this.decodeHistory(response?.[entry.entity_id] || [], start, end,
        heaterIds.map(id => response?.[id] || []), this.operationEvents);
      this.historyStatus = this.historyRows.length ? "ready" : "empty";
    } catch {
      if (key !== this.historyKey || request !== this.historyRequest || !this.isConnected) return;
      this.historyRows = [];
      this.operationEvents = [];
      this.historyStatus = "error";
    } finally {
      clearTimeout(timeout);
      if (key === this.historyKey && request === this.historyRequest && this.isConnected) this.drawHistory();
    }
  }

  decodeHistory(records, start, end, heaterRecords = [], operationEvents = []) {
    if (!Array.isArray(records)) return [];
    // HA compressed records omit unchanged state/attributes; related: history frontend regression tests.
    let attrs = {}, state = null;
    const rows = records.map(record => {
      const timestamp = record.lu ?? record.last_updated ?? record.lc ?? record.last_changed;
      const time = typeof timestamp === "number" ? timestamp * 1000 : Date.parse(timestamp);
      attrs = record.a ?? record.attributes ?? attrs;
      state = record.s ?? record.state ?? state;
      const valid = !["unavailable", "unknown"].includes(state);
      const numeric = value => typeof value === "number" && Number.isFinite(value) ? value : null;
      return {time, current:valid ? numeric(attrs.current_temperature) : null, target:valid ? numeric(attrs.temperature) : null,
        // Standard action survives Recorder filtering. Related: climate.py.
        heater:!valid ? null : typeof attrs.heater_confirmed_on === "boolean" ? attrs.heater_confirmed_on :
          attrs.hvac_action === "heating" ? true : ["idle", "off"].includes(attrs.hvac_action) ? false : null};
    }).filter(row => Number.isFinite(row.time) && row.time <= end).sort((a,b) => a.time-b.time);
    // Reconstruct only missing heater observations from recorded switch edges.
    // Related: climate.py and test_history_frontend.cjs.
    if (heaterRecords.length || operationEvents.length) {
      const events = rows.map(row => ({time:row.time,row}));
      heaterRecords.forEach((records,index) => records.forEach(record => {
        const stamp = record.lu ?? record.last_updated ?? record.lc ?? record.last_changed;
        const time = typeof stamp === "number" ? stamp * 1000 : Date.parse(stamp);
        const state = record.s ?? record.state;
        if (Number.isFinite(time) && time <= end && state !== undefined) events.push({time,index,state});
      }));
      for (const {kind,at,data} of operationEvents) {
        if (kind === "heater" && Number.isFinite(at) && at*1000 <= end)
          events.push({time:at*1000,confirmed:true,state:data?.on});
      }
      events.sort((a,b) => a.time-b.time);
      const switches = Array(heaterRecords.length).fill(null);
      let climate = {current:null,target:null,heater:null};
      let confirmed;
      rows.length = 0;
      for (const event of events) {
        if (event.row) climate = event.row;
        else if (event.confirmed) confirmed = typeof event.state === "boolean" ? event.state : null;
        else switches[event.index] = event.state === "on" ? true : event.state === "off" ? false : null;
        const heater = switches.every(value => value === switches[0]) ? switches[0] : null;
        rows.push({...climate,time:event.time,heater:confirmed !== undefined ? confirmed : (climate.heater ?? heater ?? null)});
      }
    }
    const before = rows.filter(row => row.time <= start).at(-1);
    const visible = rows.filter(row => row.time > start);
    if (before) visible.unshift({...before,time:start});
    return visible.filter((row,index) => index===0 || ["current","target","heater"].some(key => row[key]!==visible[index-1][key]));
  }

  // Validate live OFF trajectories and read-only learned references independently.
  // Related: runtime.py off_prediction, curve_api.py heating_curve_preview, climate.py.
  displayedForecast(field="off_prediction") {
    const state=this.selectedState(),attrs=state?.attributes||{},forecast=attrs[field];
    const numeric=value=>typeof value==="number" && Number.isFinite(value);
    // An auxiliary trajectory cannot stand in for a different representative peak.
    // Related: runtime.py primary_forecast and drawHistory scalar references.
    if(field==="off_prediction" && afhPeakSnapshot(forecast?.primary_forecast)
        && forecast.primary_forecast.predicted_peak!==forecast.predicted_peak)return null;
    if(!this.isConnected || this._hass?.connection?.connected===false || this.registryStatus!=="ready"
      || !state || ["unknown","unavailable"].includes(state.state) || attrs.heater_confirmed_on!==true
      || !forecast || !["existing","curve"].includes(forecast.model) || !numeric(forecast.accepted_cycles) || forecast.accepted_cycles<1
      || !numeric(forecast.generated_at) || !numeric(forecast.temperature) || !numeric(forecast.predicted_peak)
      || !Array.isArray(forecast.trajectory) || forecast.trajectory.length<2 || forecast.trajectory.length>(field==="heating_curve_preview"?289:145))return null;
    const now=Date.now(),anchor=forecast.generated_at*1000;
    if(anchor>now+60000 || now-anchor>15*60000)return null;
    const unit=this._hass?.config?.unit_system?.temperature||"°C";
    const absolute=value=>unit==="°F"?value*1.8+32:value;
    let previous=-1;const points=[];
    for(const point of forecast.trajectory){
      if(!Array.isArray(point)||point.length!==2||!numeric(point[0])||!numeric(point[1])||point[0]<0||point[0]>1440||point[0]<=previous)return null;
      previous=point[0];points.push({time:anchor+point[0]*60000,value:absolute(forecast.temperature+point[1])});
    }
    if(points[0].time!==anchor)return null;
    return {points,peak:absolute(forecast.predicted_peak),model:forecast.model,confidence:numeric(forecast.confidence)?`${Math.round(forecast.confidence*100)}%`:"—"};
  }

  // Keep a saved OFF value on its own coast interval; related: runtime.py, storage.py, test_history_frontend.cjs.
  savedPredictionSeries(offOverride, coolingOverride) {
    const attrs=this.selectedState()?.attributes || {}, unit=this._hass?.config?.unit_system?.temperature || "°C";
    const absolute=value=>unit==="°F"?value*1.8+32:value;
    const events = this.operationEvents || [];
    const recordedOff=events.findLast(event=>event.kind==="off_prediction")?.data;
    const recordedCooling=events.findLast(event=>event.kind==="cooling_prediction")?.data;
    const off=offOverride === undefined ? recordedOff ?? attrs.last_off_prediction : offOverride;
    const saved=coolingOverride === undefined ? recordedCooling ?? attrs.last_cooling_prediction : coolingOverride;
    const peak=afhPrimaryPeak(off);
    const offTime = Number.isFinite(off?.off_at) ? off.off_at * 1000 : null;
    const nextOn = offTime === null ? null : this.historyRows.find(row => row.time > offTime && row.heater === true);
    const coastStart = Math.max(this.historyStart, offTime ?? this.historyStart);
    // Until Recorder catches up, do not extend an old OFF forecast through a known current ON state.
    const coastEnd = nextOn ? Math.min(nextOn.time, this.historyEnd) : (attrs.heater_confirmed_on === true ? null : this.historyEnd);
    const reference = offTime !== null && Number.isFinite(peak) && Number.isFinite(coastEnd) && coastEnd > coastStart
      ? {model:afhForecastModel(off),points:[{time:coastStart,value:absolute(peak)}, {time:coastEnd,value:absolute(peak)}]} : null;
    let cooling=null;
    if(saved?.status==="ready" && Number.isFinite(saved.peak_at) && Number.isFinite(saved.temperature)
        && Array.isArray(saved.trajectory) && saved.trajectory.length>=2 && saved.trajectory.length<=301
        && saved.trajectory.every((point,index)=>Array.isArray(point)&&point.length===2&&point[0]===index*5&&Number.isFinite(point[1]))) {
      const points=saved.trajectory.map(point=>({time:saved.peak_at*1000+point[0]*60000,value:absolute(saved.temperature+point[1])}));
      if(points.at(-1).time>=this.historyStart)cooling={points};
    }
    return {reference,cooling};
  }

  // Rebuild historical reservations only from a timestamped decision, never from a delayed OFF confirmation.
  // Related: runtime.py, predictive_off_control.py, test_history_frontend.cjs.
  stopPlans(attrs, heating) {
    const plans = [];
    // Compare confirmed OFF with the final deadline. Related: runtime.py, test_history_frontend.cjs.
    const add = (end, extra, live, offAt) => {
      if (!Number.isFinite(end) || !Number.isFinite(extra) || extra < 0) return;
      const final = end * 1000;
      const early = Number.isFinite(offAt) && offAt*1000 < final ? offAt*1000 : null;
      if (!live && early === null && (final < this.historyStart || final > this.historyEnd)) return;
      plans.push({initial:final-extra*60000, final, extra, live, early});
    };
    const records = new Map();
    for (const event of this.operationEvents || []) {
      if (event.kind === "off_prediction") records.set(event.data.off_at, event.data);
    }
    const last = attrs.last_off_prediction;
    if (last && !records.has(last.off_at)) records.set(last.off_at,last);
    for (const record of records.values()) {
      const decision = record.decision_forecast?.generated_at;
      const control = record.off_control;
      if (!(record.off_at*1000 >= this.historyStart && record.off_at*1000 <= this.historyEnd)) continue;
      // Prefer frozen deadlines; legacy extension reviews contain independently timestamped plans.
      // Never anchor a reservation to delayed OFF confirmation. Related: runtime.py, storage.py.
      let end=control?.planned_off_at, extra=control?.extension_minutes ?? 0;
      if(!Number.isFinite(end) && Number.isFinite(decision) && Number.isFinite(record.advance_minutes)
          && Number.isFinite(control?.planned_minutes))end=decision+record.advance_minutes*60;
      if(!Number.isFinite(end)){
        const reviews=control?.extension_history?.reviews;
        const review=Array.isArray(reviews)?[...reviews].reverse().find(row=>
          Number.isFinite(row.at) && row.at<=record.off_at && Number.isFinite(row.deadline_after)
          && Number.isFinite(row.planned_minutes) && row.planned_minutes===control.planned_minutes):null;
        if(review){end=review.deadline_after;extra=review.extension_minutes ?? extra;}
      }
      if(Number.isFinite(control?.initial_off_at) && Number.isFinite(end))extra=(end-control.initial_off_at)/60;
      // Confirmed OFF may precede the reservation through the thermostat as well as predictive control.
      // Related: runtime.py frozen off_control and test_history_frontend.cjs future deadline coverage.
      add(end,extra,false,record.off_at);
    }
    const plan = attrs.runtime_off_plan ?? (attrs.heating_prediction_info?.model === "runtime" ? attrs.heating_prediction_info : null);
    if (heating && plan) add(plan.planned_off_at, plan.extension_minutes ?? 0, true);
    return plans;
  }

  // Keep observed heating edges distinct from scheduled stops and gaps. Related: decodeHistory, panel.en.js.
  heatingSpans(rows) {
    const spans = [];
    let run;
    for (const [index,row] of rows.entries()) {
      if (row.heater && !run) {
        run = {start:row.time, end:this.historyEnd, started:rows[index-1]?.heater === false, stopped:false};
        spans.push(run);
      } else if (!row.heater && run) {
        run.end = row.time;
        run.stopped = row.heater === false;
        run = null;
      }
    }
    return spans;
  }

  // Use separate lanes for closely spaced reservations. Related: stopPlans, test_history_frontend.cjs.
  drawStopPlans(plans, {add,x,left,right,top,bottom,timeLabel,english}) {
    const used = [Infinity,Infinity,Infinity];
    for (const plan of [...plans].reverse()) {
      // Reserve a third lane for confirmed early stops. Related: stopPlans, test_history_frontend.cjs.
      if (Number.isFinite(plan.early)) {
        const pos = x(plan.early);
        const seconds = Math.round((plan.final-plan.early)/1000);
        const minutes = Math.floor(seconds/60);
        const delta = english ? minutes+"m "+seconds%60+"s" : minutes+"분 "+seconds%60+"초";
        const label = (english ? "Early stop " : "조기 종료 ")+timeLabel(plan.early)+" (-"+delta+")";
        const tone = "var(--success-color,#269857)";
        const line = add("line",{x1:pos,x2:pos,y1:top,y2:bottom,stroke:tone,"stroke-width":2,
          "stroke-dasharray":"4 3","data-time":plan.early,"data-series":"early-stop"});
        const title = document.createElementNS(line.namespaceURI,"title");
        title.textContent = label;
        line.append(title);
        const size = label.length*7+22;
        const start = Math.max(left,Math.min(pos-size/2,right-size));
        if (start+size <= used[2]) {
          add("text",{x:start,y:52,class:"plot-label",style:"fill:"+tone},label);
          used[2] = start-4;
        }
      }
      for (const revised of plan.extra > 0 ? [true,false] : [false]) {
        const time = revised ? plan.final : plan.initial;
        const pos = x(time);
        if (pos < left || pos > right) continue;
        const tone = revised ? "var(--warning-color,#ed8a3b)" : "var(--secondary-text-color,#657588)";
        const name = revised ? (english ? "Revised" : "수정") : (english ? "Initial" : "최초");
        const delta = revised ? " +"+Number(plan.extra.toFixed(2))+(english ? " min" : "분") : "";
        const text = name+" "+timeLabel(time)+delta;
        const line = add("line",{x1:pos,x2:pos,y1:top,y2:bottom,stroke:tone,"stroke-width":1.6,
          "stroke-dasharray":revised?"6 4":"3 4","data-time":time,"data-series":revised?"revised-stop-plan":"initial-stop-plan"});
        const title = document.createElementNS(line.namespaceURI,"title");
        title.textContent = text;
        line.append(title);
        const lane = revised ? 1 : 0;
        const size = text.length*7+18;
        const start = Math.max(left,Math.min(pos-size/2,right-size));
        if (start+size > used[lane]) continue;
        used[lane] = start-4;
        const y = revised ? 34 : 16;
        add("circle",{cx:pos,cy:top,r:3,fill:tone});
        add("text",{x:start,y,class:"plot-label",style:"fill:"+tone},text);
      }
    }
  }

  // Mark predictive ON start times on the dashboard chart; related: runtime.py, drawStopPlans.
  drawPredictiveStarts(spans, {add,x,left,right,top,bottom,timeLabel,english}) {
    const raw = [];
    for (const event of this.operationEvents || []) {
      if (event.kind !== "on_decision") continue;
      const data = event.data || {};
      if (data.decision !== "PREDICTIVE_ON" || data.command !== "requested") continue;
      const at = Number(data.at ?? event.at);
      if (!Number.isFinite(at)) continue;
      const time = at * 1000;
      if (time < this.historyStart || time > this.historyEnd) continue;
      if (raw.some(prev => Math.abs(prev - time) < 60000)) continue;
      raw.push(time);
    }
    raw.sort((a, b) => a - b);
    const entries = [];
    let groupStart = null;
    for (const time of raw) {
      const hadHeating = groupStart !== null
        && spans.some(span => span.start >= groupStart - 5000 && span.start < time);
      if (groupStart === null || hadHeating) {
        groupStart = time;
        entries.push({time, revised: false, extraMinutes: 0});
      } else {
        entries.push({time, revised: true, extraMinutes: (time - groupStart) / 60000});
      }
    }
    const used = [Infinity, Infinity];
    const tone = "var(--primary-color,#03a9f4)";
    for (const entry of [...entries].reverse()) {
      const pos = x(entry.time);
      if (pos < left || pos > right) continue;
      const delta = entry.revised ? " +" + Number(entry.extraMinutes.toFixed(1)) + (english ? " min" : "분") : "";
      const text = (entry.revised ? (english ? "Revised " : "수정 ") : (english ? "Predictive ON " : "예측 ON "))
        + timeLabel(entry.time) + delta;
      const line = add("line",{x1:pos,x2:pos,y1:top,y2:bottom,stroke:tone,"stroke-width":1.6,
        "stroke-dasharray":entry.revised?"6 4":"4 3","data-time":entry.time,
        "data-series":entry.revised?"predictive-on-revised":"predictive-on-start"});
      const title = document.createElementNS(line.namespaceURI,"title");
      title.textContent = text;
      line.append(title);
      add("circle",{cx:pos,cy:top,r:3,fill:tone});
      const lane = entry.revised ? 1 : 0;
      const size = text.length*7+18;
      const start = Math.max(left,Math.min(pos-size/2,right-size));
      if (start+size > used[lane]) continue;
      used[lane] = start-4;
      add("text",{x:start,y:entry.revised?34:16,class:"plot-label",style:"fill:"+tone},text);
    }
  }

  drawHistory() {
    const root = this.shadowRoot;
    const unit = this._hass?.config?.unit_system?.temperature || "°C";
    const forecast=this.displayedForecast();
    const {reference,cooling}=this.savedPredictionSeries();
    const historicalReferences = (this.operationEvents || []).filter(event=>event.kind==="off_prediction")
      .slice(0,-1).map(event=>this.savedPredictionSeries(event.data,null).reference).filter(Boolean);
    const savedSeries=[...historicalReferences,reference,cooling].filter(Boolean);
    const attrs = this.selectedState()?.attributes || {};
    const heating = attrs.heater_confirmed_on === true;
    const livePeak = heating && Number.isFinite(afhPrimaryPeak(attrs.off_prediction))
      ? {value:afhPrimaryPeak(attrs.off_prediction),model:afhForecastModel(attrs.off_prediction)} : null;
    const liveModel = AFH_OFF_MODEL_LABELS[attrs.active_off_model];
    // Plot the retained plan as a reference for the live decision; related: runtime.py, climate.py.
    const planned = heating && Number.isFinite(attrs.runtime_off_plan?.planned_off_at)
      ? (attrs.runtime_off_plan.planned_off_at - (attrs.runtime_off_plan.extension_minutes || 0) * 60) * 1000 : null;
    const holdReason = heating ? ({BELOW_MEASURED_RUNTIME:"실측 최소 가동시간 대기",
      INSUFFICIENT_DURATION_SUPPORT:"가동시간 양쪽의 유사 회차 부족",
      INSUFFICIENT_HYBRID_EVIDENCE:"가동합산 예측 근거 부족"})[attrs.hybrid_control_support?.reason] : null;
    const lastStop = attrs.last_off_prediction;
    // The saved peak curve is fixed. Live ON evidence comes from runtime.py.
    const english = /^en/i.test(this._hass?.language || this._hass?.locale?.language || "");
    const liveStart = attrs.heater_confirmed_on === false && Number.isFinite(attrs.start_prediction?.predicted_minimum)
      ? afhStartPredictionText(attrs.start_prediction, unit, null, english) : null;
    const messages = {idle:this._hass?.connection?.connected===false?"HA 연결이 끊어져 이력을 표시할 수 없습니다.":"표시할 항목을 선택해 주세요.",loading:"이력을 불러오는 중입니다.",empty:"이 기간에 저장된 Climate 이력이 없습니다.",error:"이력을 조회할 수 없습니다. HA History·Recorder 설정과 조회 권한을 확인해 주세요."};
    root.querySelectorAll(".history-notice").forEach(notice => {notice.textContent = messages[this.historyStatus] || "";notice.hidden = !notice.textContent;});
    root.querySelectorAll(".history-refresh").forEach(button => {button.disabled = !this.historyKey || this.historyStatus === "loading";});
    root.querySelectorAll(".history-chart").forEach(chart => {
      const dashboard = !!chart.closest("#dashboard");
      const plans = dashboard ? this.stopPlans(attrs,heating) : [];
      // HA pushes unrelated states too; retain SVG nodes until plot inputs change.
      // Related: renderState, loadHistory and test_history_frontend.cjs.
      if(this.historyStatus==="loading" && chart.firstChild)return;
      const signature=JSON.stringify([this.historyKey,this.historyStatus,this.historyRows,this.historyStart,this.historyEnd,forecast,liveStart,english,savedSeries,attrs.last_peak_comparison,heating,liveModel,livePeak,plans,planned,holdReason,lastStop?.off_at,lastStop?.advance_minutes,lastStop?.off_control?.extension_minutes,unit,this._hass?.config?.time_zone,chart.clientWidth]);
      if(chart.plotSignature===signature)return;
      chart.plotSignature=signature;
      chart.replaceChildren();
      chart.parentElement.querySelector(".graph-detail").textContent = "기록된 값은 다음 보고까지 유지해 표시합니다. 히터 확인 상태는 실제 열공급 측정값이 아닙니다.";
      if ((!forecast && !savedSeries.length && (this.historyStatus !== "ready" || !this.historyRows.length)) || !this.historyStart || chart.clientWidth < 100) return;
      const width = chart.clientWidth, height = 285;
      // Leave space above the plot for early stops. Related: drawStopPlans, test_history_frontend.cjs.
      const left = dashboard ? 42 : 55, right = width-12, top = dashboard ? (plans.some(plan=>Number.isFinite(plan.early)) ? 64 : 46) : 25, bottom = 195;
      const rows = this.historyRows;
      const numbers = [...rows.flatMap(row => [row.current,row.target]).filter(value => value !== null),...[forecast,...savedSeries].flatMap(item=>item?item.points.map(point=>point.value):[])];
      const peak = attrs.last_peak_comparison;
      const peakTime = peak?.peak_at*1000;
      const actual = dashboard && Number.isFinite(peak?.actual_peak) && peakTime >= this.historyStart && peakTime <= this.historyEnd
        ? (unit === "°F" ? peak.actual_peak*1.8+32 : peak.actual_peak) : null;
      if (actual !== null) numbers.push(actual);
      const scalar = dashboard && !forecast && livePeak ? (unit==="°F" ? livePeak.value*1.8+32 : livePeak.value) : null;
      if (scalar !== null) numbers.push(scalar);
      let low = numbers.length ? numbers.reduce((a,b)=>Math.min(a,b),Infinity) : 0;
      let high = numbers.length ? numbers.reduce((a,b)=>Math.max(a,b),-Infinity) : 1;
      const padding = Math.max((high-low)*.15,.3); low-=padding; high+=padding;
      const plotEnd=Math.max(this.historyEnd,plans.at(-1)?.final || 0,forecast?.points.at(-1).time||0,cooling?.points.at(-1).time||0);
      const x = time => left+(time-this.historyStart)/(plotEnd-this.historyStart)*(right-left);
      const y = value => bottom-(value-low)/(high-low)*(bottom-top);
      const ns = "http://www.w3.org/2000/svg";
      const svg = document.createElementNS(ns,"svg");
      svg.setAttribute("viewBox",`0 0 ${width} ${height}`);svg.setAttribute("role","img");svg.setAttribute("aria-label",`기록된 실내 온도, 목표온도와 히터 ON 확인 구간 (${unit})`);
      const add = (tag, attrs, text) => {const node = document.createElementNS(ns,tag);Object.entries(attrs).forEach(([key,value]) => node.setAttribute(key,value));if(text!==undefined)node.textContent=text;svg.append(node);return node;};
      const clip=document.createElementNS(ns,"clipPath");clip.id=dashboard?"dashboard-plot-clip":"prediction-plot-clip";
      const clipRect=document.createElementNS(ns,"rect");
      for(const [key,value] of Object.entries({x:left,y:top,width:right-left,height:bottom-top}))clipRect.setAttribute(key,value);
      clip.append(clipRect);svg.append(clip);
      if (dashboard) add("text",{x:0,y:16},unit);
      else add("text",{x:left,y:15},numbers.length?`온도 (${unit})`:"유효한 온도 기록 없음");
      if(numbers.length)for (let i=0;i<4;i++) {const value=low+(high-low)*i/3;add("path",{class:"grid",d:`M${left} ${y(value)}H${right}`});add("text",{x:left-7,y:y(value)+4,"text-anchor":"end"},value.toFixed(1));}
      const timeLabel = time => new Intl.DateTimeFormat("ko-KR",{timeZone:this._hass?.config?.time_zone || "Asia/Seoul",hour:"2-digit",minute:"2-digit",hour12:false}).format(new Date(time));
      const showPlan = planned !== null && planned >= this.historyStart && planned <= plotEnd;
      if (!dashboard && showPlan) {
        const position = x(planned);
        add("line",{x1:position,x2:position,y1:top,y2:238,stroke:"var(--secondary-text-color,#657588)",
          "stroke-dasharray":"3 4","data-series":"initial-stop-plan"});
        add("text",{x:position,y:254,"text-anchor":position > (left+right)/2 ? "end" : "start"},"초기 예약");
      }
      const ticks = width<420 ? 3 : 5;
      for(let i=0;i<ticks;i++){const time=this.historyStart+(plotEnd-this.historyStart)*i/(ticks-1);add("text",{x:x(time),y:272,"text-anchor":i===0?"start":i===ticks-1?"end":"middle"},timeLabel(time));}
      const spans = dashboard ? this.heatingSpans(rows) : [];
      const duration = ms => Math.round(ms/60000)+(english ? " min" : "분");
      const orange = "var(--warning-color,#ed8a3b)";
      if (!dashboard) add("text",{x:left,y:218},"히터 확인");
      for (const run of spans) {
        const start = x(run.start), end = x(run.end);
        add("rect",{x:start,y:top,width:end-start,height:bottom-top,fill:orange,opacity:.13,"data-series":"heating-span"});
        for (const [edge,visible,pos] of [["ON",run.started,start],["OFF",run.stopped,end]]) {
          if (visible) add("circle",{cx:pos,cy:232,r:3.5,stroke:orange,fill:edge==="ON"?orange:"var(--card-background-color,white)","data-edge":edge});
        }
        if (run.started && run.stopped && end-start >= 42) {
          add("text",{x:(start+end)/2,y:215,"text-anchor":"middle"},duration(run.end-run.start));
        }
      }
      for (let i=0;i<rows.length;i++) {
        const row=rows[i], next=rows[i+1]?.time ?? this.historyEnd;
        add("rect",{x:x(row.time),y:226,width:Math.max(0,x(next)-x(row.time)),height:12,fill:row.heater===true?"var(--warning-color, #ed8a3b)":"var(--divider-color, #e1e6ec)",opacity:row.heater===null ? .2 : row.heater ? .6 : .35,"data-heater":row.heater===null?"unknown":String(row.heater)});
      }
      for(const key of ["current","target"]){
        let d="", previous=null;
        rows.forEach(row=>{const value=row[key];if(value===null){if(previous!==null)d+=`H${x(row.time)}`;previous=null;return;}d+=previous===null?`M${x(row.time)} ${y(value)}`:`H${x(row.time)}V${y(value)}`;previous=value;});
        if(previous!==null)d+=`H${x(this.historyEnd)}`;
        add("path",{class:key==="current"?"actual":"target",d,"data-series":key});
      }
      if(forecast){
        const d=forecast.points.map((point,index)=>`${index?"L":"M"}${x(point.time)} ${y(point.value)}`).join("");
        add("path",{d,fill:"none",stroke:"var(--warning-color, #ed8a3b)","stroke-width":2,"stroke-dasharray":"6 4","data-series":"forecast"});
        chart.parentElement.querySelector(".graph-detail").textContent=`점선: 지금 OFF 시 잔열 예측 · ${forecast.model==="curve"?"커브":"기본"} · Peak ${forecast.peak.toFixed(1)} ${unit} · 신뢰도 ${forecast.confidence}`;
      }
      // Peak is horizontal because arrival time is unknown; Cooling is a saved learned path.
      for(const [series,name,color] of [
        ...[...historicalReferences,reference].map(item=>[item,"peak-reference","var(--warning-color, #ed8a3b)"]),
        [cooling,"cooling-prediction","var(--info-color, #039be5)"],
      ]) {
        if(!series)continue;
        const d=series.points.map((point,index)=>`${index?"L":"M"}${x(point.time)} ${y(point.value)}`).join("");
        add("path",{d,fill:"none",stroke:color,"stroke-width":2,"stroke-dasharray":"5 4","data-series":name,"clip-path":"url(#"+clip.id+")"});
      }
      const comparison=attrs.last_peak_comparison;
      const absolute=value=>unit==="°F"?value*1.8+32:value;
      const referenceModel = AFH_OFF_MODEL_LABELS[reference?.model];
      let summary=reference?`OFF 당시 예상 Peak ${reference.points[0].value.toFixed(2)} ${unit}${referenceModel?` (${referenceModel})`:""} · 수평 기준선 (도달 시각 예측 없음)` : "이 구간에 표시할 이전 OFF 예측 기준선 없음";
      if(forecast)summary+=` · 지금 OFF 시 잔열 예측 Peak ${forecast.peak.toFixed(1)} ${unit} · 신뢰도 ${forecast.confidence}`;
      else if(livePeak)summary+=` · 이번 난방의 현재 정지 예측 ${absolute(livePeak.value).toFixed(2)} ${unit}${AFH_OFF_MODEL_LABELS[livePeak.model]?` (${AFH_OFF_MODEL_LABELS[livePeak.model]})`:""}`;
      else if(heating && liveModel)summary+=` · 이번 난방 (${liveModel})의 정지 예측값은 아직 없습니다.`;
      if (planned !== null) summary+=` · 초기 예약 ${timeLabel(planned)} (비교 기준)`;
      if (holdReason) summary+=` · 가동합산 보류 (${holdReason})`;
      if (Number.isFinite(lastStop?.off_at) && Number.isFinite(lastStop.advance_minutes)
          && lastStop.off_at * 1000 >= this.historyStart && lastStop.off_at * 1000 <= this.historyEnd) {
        summary += " · 마지막 정지 요청은 " + afhStopTiming(lastStop, false);
      }
      if(Number.isFinite(afhPrimaryPeak(comparison)) && Number.isFinite(comparison?.actual_peak)){
        const difference=(comparison.actual_peak-afhPrimaryPeak(comparison))*(unit==="°F"?1.8:1);
        const comparisonModel = AFH_OFF_MODEL_LABELS[afhForecastModel(comparison)];
        const differentRound = Number.isFinite(comparison.off_at) && Number.isFinite(attrs.last_off_prediction?.off_at)
          && Math.abs(comparison.off_at-attrs.last_off_prediction.off_at)>30;
        summary+=` · ${differentRound?"이전 회차 ":""}확정 예상 Peak ${absolute(afhPrimaryPeak(comparison)).toFixed(2)} ${unit}${comparisonModel?` (${comparisonModel})`:""} · 실제 Peak ${absolute(comparison.actual_peak).toFixed(2)} ${unit} · 실제−예상 ${difference.toFixed(2)} ${unit}`;
      }
      summary += cooling
        ? (english ? " · Blue dashed line shows common cooling saved at peak confirmation (reference only)" : " · 파란 점선: 최고점 확정 시 저장한 공통 냉각 예측 (비교용)")
        : (english ? " · Common cooling unavailable or peak unconfirmed" : " · 공통 냉각 예측 근거 부족 또는 최고점 확정 대기");
      if (liveStart) summary += (english ? " · Current predictive ON · " : " · 현재 예측 ON · ") + liveStart;
      chart.parentElement.querySelector(".graph-detail").textContent=summary;
      const legend=chart.parentElement.querySelector(".graph-legend");
      // Keep the full description available to assistive technology. Related: panel.en.js.
      if (dashboard) {
        this.drawStopPlans(plans,{add,x,left,right,top,bottom,timeLabel,english});
        this.drawPredictiveStarts(spans,{add,x,left,right,top,bottom,timeLabel,english});
        const occupied = [];
        const mark = (time,value,label,color,series) => {
          if (!Number.isFinite(value) || !Number.isFinite(time)) return;
          const cx = x(time), cy = y(value);
          add("circle",{cx,cy,r:4,fill:color,"data-point":series});
          const size = label.length*7+12;
          const tx = Math.max(left,Math.min(cx+6,right-size));
          for (const offset of series === "forecast-peak" ? [-9,17] : [-9,17,-27,35,-45,53]) {
            const ty = cy+offset;
            if (ty < top+10 || ty > bottom || occupied.some(p=>Math.abs(p.y-ty)<16 && tx<p.end && tx+size>p.x)) continue;
            occupied.push({x:tx,end:tx+size,y:ty});
            add("text",{x:tx,y:ty,class:"plot-label",style:"fill:"+color},label);
            break;
          }
        };
        const last = rows.at(-1);
        const degrees = value => Number.isFinite(value) ? value.toFixed(1)+"°" : "";
        // Scalar forecasts have no arrival time. Related: runtime.py, test_history_frontend.cjs.
        if (scalar !== null) {
          const cy = y(scalar);
          add("path",{d:"M"+left+" "+cy+"H"+right,stroke:orange,"stroke-dasharray":"5 4","data-series":"live-peak-level"});
          add("text",{x:left+4,y:cy-5,class:"plot-label",style:"fill:"+orange},(english?"Est. peak ":"예상 최고 ")+degrees(scalar));
          occupied.push({x:left,end:left+112,y:cy-5});
        }
        mark(this.historyEnd,last?.current,degrees(last?.current),"var(--primary-color,#0288d1)","current");
        mark(this.historyEnd,last?.target,(english?"Target ":"목표 ")+degrees(last?.target),"var(--primary-text-color,#253549)","target");
        const offRow = actual !== null && Number.isFinite(peak.off_at) && peak.off_at*1000 >= this.historyStart
          ? rows.findLast(row=>row.time<=peak.off_at*1000) : null;
        const rise = Number.isFinite(offRow?.current) ? actual-offRow.current : null;
        mark(peakTime,actual,(english?"Peak ":"최고 ")+degrees(actual)+(rise>0?" (+"+degrees(rise)+")":""),"var(--primary-text-color,#253549)","actual-peak");
        const estimated = forecast?.points.reduce((best,p)=>p.value>best.value?p:best) ?? (width >= 480 ? reference?.points[0] : null);
        if (estimated) mark(estimated.time,estimated.value,(forecast ? (english?"Est. ":"예상 ") : (english?"At OFF ":"정지 시 예상 "))+degrees(estimated.value),orange,"forecast-peak");
        legend.querySelectorAll("[data-extra]").forEach(el=>el.remove());
        for (const [visible,text,color] of [
          [scalar !== null || forecast || reference || historicalReferences.length,english?"Predicted peak":"최고온도 예측",orange],
          [cooling,english?"Cooling":"냉각 예측","var(--info-color,#039be5)"],
        ]) {
          if (!visible) continue;
          const item = document.createElement("span"), swatch = document.createElement("i");
          item.dataset.extra = "";
          swatch.className = "swatch forecast";
          swatch.style.borderColor = color;
          item.append(swatch,text);
          legend.append(item);
        }
      } else if (legend) {
        legend.textContent="실내 온도 · 목표온도 · 히터 ON 확인 · 주황 점선: 이전 OFF 예측 (다음 가동 전까지) · 파란 점선: 저장한 공통 냉각 예측"
          +(showPlan?" · 세로 점선: 초기 정지 예약":"");
      }
      const tip = document.createElement("div");
      tip.className = "plot-tip";
      tip.hidden = true;
      const guide=add("line",{x1:left,x2:left,y1:top,y2:240,stroke:"var(--secondary-text-color, #657588)",visibility:"hidden"});
      const show = event => {
        const rect=svg.getBoundingClientRect();const pointer=Math.max(left,Math.min(right,(event.clientX-rect.left)*width/rect.width));
        const time=this.historyStart+(pointer-left)/(right-left)*(plotEnd-this.historyStart);
        let lo=0,hi=rows.length;while(lo<hi){const mid=(lo+hi)>>1;if(rows[mid].time<=time)lo=mid+1;else hi=mid;}const row=rows[lo-1];
        guide.setAttribute("x1",pointer);guide.setAttribute("x2",pointer);guide.setAttribute("visibility","visible");
        const temperature = value => value===null||value===undefined?"확인 불가":`${value.toFixed(1)} ${unit}`;
        let predicted=null;
        let cooled=null;
        if(cooling && time>=cooling.points[0].time && time<=cooling.points.at(-1).time){
          const index=cooling.points.findIndex(point=>point.time>=time),end=cooling.points[index],start=cooling.points[Math.max(0,index-1)];
          cooled=end.time===start.time?end.value:start.value+(end.value-start.value)*(time-start.time)/(end.time-start.time);
        }
        if(forecast && time>=forecast.points[0].time && time<=forecast.points.at(-1).time){
          const index=forecast.points.findIndex(point=>point.time>=time),end=forecast.points[index],start=forecast.points[Math.max(0,index-1)];
          predicted=end.time===start.time?end.value:start.value+(end.value-start.value)*(time-start.time)/(end.time-start.time);
        }
        chart.parentElement.querySelector(".graph-detail").textContent = `${summary} · ${timeLabel(time)} · 실내 ${temperature(time<=this.historyEnd?row?.current:null)} · 목표 ${temperature(time<=this.historyEnd?row?.target:null)} · 히터 ${time>this.historyEnd?"예측 구간":row?.heater===true?"ON 확인":row?.heater===false?"OFF 확인":"확인 불가"}${predicted===null?"":` · 지금 OFF 시 잔열 예측 ${temperature(predicted)}`}${cooled===null?"":` · 저장한 공통 냉각 예측 ${temperature(cooled)}`}`;
        if (dashboard) {
          const observed = time<=this.historyEnd && row;
          const run = spans.find(item=>time>=item.start && time<item.end);
          const saved = [...historicalReferences,reference].find(item=>item && time>=item.points[0].time && time<=item.points.at(-1).time);
          const lines = [timeLabel(time)];
          if (observed) {
            const value = n => Number.isFinite(n) ? temperature(n) : "—";
            lines.push((english?"Indoor ":"실내 ")+value(row.current), (english?"Target ":"목표 ")+value(row.target));
            lines.push((english?"Heater ":"히터 ")+(row.heater===true?"ON":row.heater===false?"OFF":"—")+
              (run?.started?" · "+duration(time-run.start):""));
          }
          if (saved) lines.push((english?"Peak at OFF ":"정지 시 예상 최고 ")+temperature(saved.points[0].value));
          if (scalar!==null && time>=this.historyEnd) lines.push((english?"Estimated peak ":"예상 최고 ")+temperature(scalar));
          if (predicted!==null) lines.push((english?"Residual ":"잔열 예측 ")+temperature(predicted));
          if (cooled!==null) lines.push((english?"Cooling ":"냉각 예측 ")+temperature(cooled));
          tip.textContent = lines.join("\n");
          tip.hidden = false;
          tip.style.left = pointer>width/2 ? "6px" : "auto";
          tip.style.right = pointer>width/2 ? "auto" : "6px";
        }
      };
      svg.addEventListener("pointermove",show);svg.addEventListener("pointerdown",show);
      if (dashboard) {
        chart.append(tip);
        const hide = () => {
          tip.hidden = true;
          guide.setAttribute("visibility","hidden");
          chart.parentElement.querySelector(".graph-detail").textContent = summary;
        };
        svg.addEventListener("pointerleave",event=>{if(event.pointerType!=="touch") hide();});
        svg.addEventListener("pointercancel",hide);
        svg.addEventListener("click",event=>{if(event.pointerType==="touch"){clearTimeout(chart.tipTimer);chart.tipTimer=setTimeout(hide,4000);}});
        clearTimeout(chart.tipTimer);
      }
      chart.append(svg);
    });
  }

  // Resolve the current registry ID at click time, never target raw heater switches.
  // Related: climate.py, controller.py validation and HA Climate service metadata.
  selectedState() {
    const entry = this.registry.find(item => item.unique_id === this.selectedEntry);
    return entry && this._hass?.states?.[entry.entity_id];
  }

  targetStep(attrs) {
    return typeof attrs.target_temp_step === "number" && Number.isFinite(attrs.target_temp_step) && attrs.target_temp_step > 0 ? attrs.target_temp_step : 0.1;
  }

  // Read a config-entry-owned diagnostic sensor state; related: sensor.py, diagnostics.py.
  diagnosticSensorValue(key) {
    // Read individual phases from the combined sensor; related: sensor.py and diagnostics.py.
    const sensor = this.diagnosticSensor("prediction_status");
    if (sensor && !sensor.unavailable && sensor.state?.attributes?.[key] != null) {
      return sensor.state.attributes[key];
    }
    const legacy = key === "prediction_status" ? sensor : this.diagnosticSensor(key);
    return legacy && !legacy.unavailable ? legacy.value : null;
  }

  diagnosticSensor(key) {
    const climate = this.registry.find(entry => entry.unique_id === this.selectedEntry);
    if (!climate?.config_entry_id) return null;
    const diagnostic = (this.sensorRegistry || []).find(entry => entry.config_entry_id === climate.config_entry_id
      && entry.unique_id === `${climate.config_entry_id}_${key}`);
    const disabled = (this.allSensorRegistry || []).some(entry => entry.config_entry_id === climate.config_entry_id
      && entry.unique_id === `${climate.config_entry_id}_${key}` && entry.disabled_by);
    const state = diagnostic ? this._hass?.states?.[diagnostic.entity_id] : null;
    const value = state?.state;
    return {entry:diagnostic || null,disabled,state,value:value && !["unknown","unavailable"].includes(value) ? value : null,unavailable:!state || ["unknown","unavailable"].includes(value)};
  }

  // Match each prediction setting by its registry domain, unique ID and config entry.
  // Related: switch.py, time.py, number.py.
  selector(kind) {
    const setting = {prediction_on:["switch","prediction_on"],prediction_mode:["select","prediction_mode"],
      sunrise_saving:["switch","sunrise_saving"],
      automatic_saving:["switch","automatic_saving"],
      departure_time:["time","departure_time"]};
    if (!Object.hasOwn(setting, kind)) return null;
    const [domain, key] = setting[kind];
    const climate = this.registry.find(entry => entry.unique_id === this.selectedEntry);
    if (!climate?.config_entry_id) return null;
    const matches = (this.settingRegistry || []).filter(entry => entry.config_entry_id === climate.config_entry_id
      && entry.entity_id.startsWith(`${domain}.`)
      && entry.unique_id === `${climate.config_entry_id}_${key}`);
    if (matches.length !== 1) return null;
    const entry = matches[0], state = this._hass?.states?.[entry.entity_id];
    if (!state || ["unknown", "unavailable"].includes(state.state)) return null;
    return {entry, state, domain};
  }

  renderControls(state, unavailable, unit) {
    const attrs = state?.attributes || {};
    const key = `${this.selectedEntry}:${unit}`;
    if (this.draftKey !== key) {
      this.draftKey = key;
      this.targetDirty = false;
      this.commandMessage = "";
      this.shadowRoot.querySelectorAll("[data-sunrise-time]").forEach(input => delete input.dataset.dirty);
    }
    if (!this.targetDirty) this.targetDraft = typeof attrs.temperature === "number" && Number.isFinite(attrs.temperature) ? String(attrs.temperature) : "";
    const blocked = unavailable || this.commandBusy || this.registryStatus !== "ready" || this._hass?.connection?.connected === false;
    const validRange = Number.isFinite(attrs.min_temp) && Number.isFinite(attrs.max_temp) && attrs.min_temp <= attrs.max_temp;
    this.shadowRoot.querySelectorAll(".controls").forEach(controls => {
      controls.querySelector(".target-unit").textContent = unit;
      controls.temperatureDisabled = blocked || !validRange || !(attrs.supported_features & 1) || this.targetDraft === "";
      const output = controls.querySelector(".dial-target");
      output.value = unavailable || this.targetDraft === "" ? "—" : Number(this.targetDraft).toFixed(1);
      const draft = Number(this.targetDraft);
      const drawable = !controls.temperatureDisabled && Number.isFinite(draft) && attrs.max_temp > attrs.min_temp;
      const fraction = drawable ? Math.max(0,Math.min(1,(draft-attrs.min_temp)/(attrs.max_temp-attrs.min_temp))) : 0;
      const angle = (142.2+fraction*255.6)*Math.PI/180;
      controls.querySelector(".arc-value").setAttribute("stroke-dasharray",`${fraction*100} 100`);
      controls.querySelectorAll(".arc-handle,.arc-hit").forEach(dot => {
        dot.setAttribute("cx",160+124*Math.cos(angle));dot.setAttribute("cy",162+124*Math.sin(angle));
        dot.style.display = drawable ? "" : "none";
      });
      controls.querySelector(".dial-current span").textContent = !unavailable && typeof attrs.current_temperature === "number" && Number.isFinite(attrs.current_temperature) ? `${attrs.current_temperature.toFixed(1)} ${unit}` : "—";
      // Show only confirmed heater status below the dial; related: climate.py heater_confirmed_on.
      controls.querySelector(".dial-status").textContent = unavailable ? "사용할 수 없음" : attrs.heater_confirmed_on === true ? "난방 ON 확인" : attrs.heater_confirmed_on === false ? "난방 OFF 확인" : "히터 상태 확인 불가";
      controls.classList.toggle("heating",!unavailable && attrs.heater_confirmed_on === true);
      controls.querySelectorAll("button[data-adjust]").forEach(button => {
        button.disabled = blocked || controls.temperatureDisabled || (button.dataset.adjust === "-1" ? draft <= attrs.min_temp : draft >= attrs.max_temp);
      });
      const modes = controls.querySelector("[data-mode-selector]");
      const modeOptions = {off:"OFF",heat:"HEAT",auto:"AUTO"};
      // Preserve native picker options across HA updates; related: test_panel_frontend.cjs.
      const modeSignature = JSON.stringify(attrs.hvac_modes || []);
      if (modes.dataset.options !== modeSignature) {
        modes.replaceChildren(...(attrs.hvac_modes || []).map(mode => new Option(modeOptions[mode] || mode, mode)));
        modes.dataset.options = modeSignature;
      }
      const modeValue = unavailable ? "" : state.state;
      if (modes.value !== modeValue) modes.value = modeValue;
      modes.disabled = blocked || !attrs.hvac_modes?.length;
      const presets = controls.querySelector("[data-preset-selector]");
      const presetOptions = {home:"재실",away:"외출"};
      const presetSignature = JSON.stringify(attrs.preset_modes || []);
      if (presets.dataset.options !== presetSignature) {
        presets.replaceChildren(...(attrs.preset_modes || []).map(preset => new Option(presetOptions[preset] || preset, preset)));
        presets.dataset.options = presetSignature;
      }
      const presetValue = unavailable ? "" : attrs.preset_mode || "";
      if (presets.value !== presetValue) presets.value = presetValue;
      presets.disabled = blocked || !attrs.preset_modes?.length;
      controls.querySelectorAll("[data-selector]").forEach(select => {
        const sibling = this.selector(select.dataset.selector);
        select.checked = sibling?.state.state === "on";
        const {sample_count:count,required_runtime_samples:required} = sibling?.state.attributes || {};
        const needsSamples = Number.isInteger(count) && Number.isInteger(required) && count < required;
        select.disabled = blocked || sibling?.domain !== "switch" || (needsSamples && !select.checked);
        const note = controls.querySelector(`[data-switch-samples="${select.dataset.selector}"]`);
        if (!note) return;
        note.hidden = !needsSamples;
        const english = /^en(?:-|$)/i.test(this._hass?.language || this._hass?.locale?.language || "");
        note.textContent = needsSamples ? (english
          ? `Heating samples: ${count}/${required}` : `일반 난방 학습 ${count}/${required}회`) : "";
      });
      const predictionOn = this.selector("prediction_on")?.state.state === "on";
      controls.querySelectorAll("[data-select-option]").forEach(select => {
        const sibling = this.selector(select.dataset.selectOption);
        const options = sibling?.state.attributes?.options;
        const value = sibling?.state.state || "";
        if (Array.isArray(options) && options.length) {
          const signature = JSON.stringify(options);
          const labels = {comfort:"쾌적",balanced:"균형",eco:"절약"};
          if (select.dataset.options !== signature) {
            select.replaceChildren(...options.map(option => new Option(labels[option] || option, option)));
            select.dataset.options = signature;
          }
        }
        if (select.value !== value) select.value = value;
        select.disabled = blocked || sibling?.domain !== "select" || (select.dataset.selectOption === "prediction_mode" && !predictionOn);
      });
      const sunrise = controls.querySelector(".sunrise-settings");
      const savingSwitch = this.selector("sunrise_saving");
      // Both switches remain independently addressable per room. Related: switch.py, time.py.
      sunrise.hidden = typeof attrs.sunrise_saving_enabled !== "boolean" && !savingSwitch && !this.selector("automatic_saving");
      const active = !unavailable && attrs.sunrise_saving_active === true;
      const status = sunrise.querySelector(".sunrise-status");
      status.dataset.active = String(active);
      const enabled = savingSwitch ? savingSwitch.state.state === "on" : attrs.sunrise_saving_enabled;
      status.textContent = !enabled ? "" : this.panelEnglish
        ? (active ? "Sunrise saving active" : "Waiting for daylight")
        : (active ? "일출 절약 적용 중" : "일출 절약 대기 중");
      // Separate the live start decision from the frozen forecast. Related: climate.py, departure_cooling.py.
      const observation = attrs.departure_observation;
      const departure = controls.querySelector(".departure-settings");
      departure.hidden = !observation || !this.selector("departure_time");
      if (!departure.hidden) {
        const f = observation.forecast, last = observation.last;
        const label = {waiting:"냉각 대기", insufficient:"학습 근거 부족", interrupted:"관측 중단",
          missed:"시각 일치 자료 없음", compared:"비교 완료", observing:"관찰 중"};
        const off = /^00:00(:00)?$/.test(this.selector("departure_time").state.state);
        const plan = attrs.morning_saving || {};
        const day = {workday:"출근일", holiday:"휴일"}[plan.kind] || "";
        const detail = {unknown_day:"일정 확인 불가",solar_unavailable:"자연 상승 근거 부족",
          ready:"기준 시각",ended:"시간 종료",deferred:"예측 ON 보류",normal_start:"기존 예측 ON",
          disabled:"아침 절약 꺼짐",daylight:"일출 절약 적용 중",saving_off:"아침 절약 정지"}[plan.status];
        const sim = plan.simulation;
        this.renderMorningResult(departure.querySelector(".morning-result"),off?null:sim);
        const schedule = detail ? [day, detail, plan.local_time,
          plan.priority === "automatic" ? "아침 절약" : "",
          Number.isFinite(plan.decision_target) ? `목표 최고온도 ${plan.decision_target.toFixed(1)}°C` : "",
          plan.review ? `총 ${plan.review.minutes.toFixed(1)}분에 정지 재검토` : "",
          !sim && Number.isFinite(plan.minimum) ? `예상 최저 ${plan.minimum.toFixed(2)}°C` : ""].filter(Boolean).join(" · ") : "관찰 전용";
        departure.querySelector(".departure-status").textContent =
          (off ? "꺼짐" : schedule + " · " + (label[observation.status] || "대기")) + " · 00:00 꺼짐"
          + (plan.candidates?.length ? " · 가동시간별 예상 최저 " + plan.candidates.map(c =>
            `${c.minutes.toFixed(1)}분 ${c.minimum.toFixed(2)}°C (${c.samples}회)`).join(" / ") : "")
          + (f ? ` · 관찰 최저 ${f.minimum.toFixed(2)}°C · 기준 시각 예상 ${f.predicted.toFixed(2)}°C` : "")
          + (last ? ` · 최근 예상 ${last.predicted.toFixed(2)}°C / 실측 ${last.actual.toFixed(2)}°C · 평균 절대오차 ${observation.mae}°C (${observation.count}회)` : "");
      }
      controls.querySelectorAll("[data-sunrise-time]").forEach(input => {
        const sibling = this.selector(input.dataset.sunriseTime);
        const value = sibling?.state.state || "";
        if (!input.dataset.dirty && input.value !== value) input.value = value;
        input.disabled = blocked || sibling?.domain !== "time";
        controls.querySelector(`[data-save-sunrise="${input.dataset.sunriseTime}"]`).disabled = input.disabled;
      });
      // Omit the redundant disabled label below settings; related: climate.py start_prediction.
      const startInfo = controls.querySelector(".start-prediction-info");
      startInfo.hidden = !unavailable && attrs.start_prediction?.status === "disabled";
      startInfo.textContent = startInfo.hidden ? "" : afhStartPredictionText(unavailable ? null : attrs.start_prediction, unit, attrs.start_learning, /^en/i.test(this._hass?.language || this._hass?.locale?.language || ""));
      controls.querySelector(".command-message").textContent = this.commandBusy ? "요청 처리 중…" : this.commandMessage;
    });
  }

  async sendCommand(data) {
    const entry = this.registry.find(item => item.unique_id === this.selectedEntry);
    const state = this.selectedState();
    if (this.commandBusy || !this.isConnected || this.registryStatus !== "ready" || !entry || !state || ["unknown", "unavailable"].includes(state.state) || this._hass?.connection?.connected === false) return;
    const attrs = state.attributes || {};
    let service, payload, domain = "climate", target = entry.entity_id;
    if (data.command === "temperature") {
      const temperature = Number(this.targetDraft);
      if (!(attrs.supported_features & 1) || this.targetDraft === "" || !Number.isFinite(temperature) || !Number.isFinite(attrs.min_temp) || !Number.isFinite(attrs.max_temp) || temperature < attrs.min_temp || temperature > attrs.max_temp) {
        this.commandMessage = "허용 범위 안의 목표온도를 입력해 주세요.";
        this.renderState();
        return;
      }
      service = "set_temperature"; payload = {temperature};
    } else if (data.command === "mode" && attrs.hvac_modes?.includes(data.mode)) {
      service = "set_hvac_mode"; payload = {hvac_mode:data.mode};
    } else if (data.command === "preset" && attrs.preset_modes?.includes(data.preset)) {
      service = "set_preset_mode"; payload = {preset_mode:data.preset};
    } else if (data.command === "select") {
      const sibling = this.selector(data.kind);
      if (sibling?.domain === "switch" && ["on", "off"].includes(data.option)) {
        target = sibling.entry.entity_id;
        domain = "switch"; service = data.option === "on" ? "turn_on" : "turn_off"; payload = {};
      } else if (sibling?.domain === "select" && Array.isArray(sibling.state.attributes?.options)
          && sibling.state.attributes.options.includes(data.option)
          && (data.kind !== "prediction_mode" || this.selector("prediction_on")?.state.state === "on")) {
        target = sibling.entry.entity_id;
        domain = "select"; service = "select_option"; payload = {option:data.option};
      } else return;
    } else if (data.command === "sunrise_time") {
      const sibling = this.selector(data.kind);
      if (sibling?.domain !== "time" || typeof data.value !== "string"
          || !/^(?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d(?:\.\d{1,3})?)?$/.test(data.value)) return;
      target = sibling.entry.entity_id;
      domain = "time"; service = "set_value"; payload = {time:data.value};
    } else return;
    const generation = this.generation;
    this.commandBusy = true;
    this.commandMessage = "";
    this.renderState();
    let timeout;
    try {
      await Promise.race([
        this._hass.callService(domain, service, {...payload, entity_id:target}),
        new Promise((resolve, reject) => {timeout = setTimeout(() => reject(new Error("timeout")), 15000);}),
      ]);
      if (generation !== this.generation || entry.unique_id !== this.selectedEntry) return;
      if (data.command === "temperature") this.targetDirty = false;
      if (data.input) delete data.input.dataset.dirty;
      this.commandMessage = "요청을 처리했습니다. 실제 상태는 HA 보고값으로 표시됩니다.";
    } catch (error) {
      if (generation !== this.generation || entry.unique_id !== this.selectedEntry) return;
      this.commandMessage = error?.message === "timeout" ? "응답 확인 시간이 지났습니다. 상태를 확인해 주세요." : "요청에 실패했습니다. 권한과 기기 상태를 확인해 주세요.";
    } finally {
      clearTimeout(timeout);
      if (generation === this.generation) {if(data.command === "temperature")this.targetDirty=false;this.commandBusy = false; this.renderState();}
    }
  }

  // HA supplies responsive layout state; related: panel.py custom-panel registration.
  set narrow(value) {
    this.toggleAttribute("narrow", Boolean(value));
  }

  // Keep edits scoped to the selected config entry. Related: curve_api.py, config_flow.py.
  syncOptions(force=false) {
    const root = this.shadowRoot.getElementById("settings");
    if (!root) return;
    const id = this.registry.find(item => item.unique_id === this.selectedEntry)?.config_entry_id;
    if (!this._hass?.user?.is_admin || !id) {
      this.optionsView = null;
      root.textContent = !id ? "방을 선택하세요." : "관리자만 설정을 변경할 수 있습니다.";
      return;
    }
    if (this.optionsView?.id !== id) this.optionsView = null;
    if (this.activeTab !== "settings" || (!force && this.optionsView)) return;
    const view = this.optionsView = {id};
    root.textContent = "설정을 불러오는 중…";
    this.requestOptions(root, view);
  }

  async requestOptions(root, view, payload={}) {
    view.busy = true;
    const retry = () => this.syncOptions(true);
    try {
      const data = await this._hass.callWS({type:"adaptive_floor_heating/panel_options", entry_id:view.id, ...payload});
      if (view !== this.optionsView) return;
      if (data.error) {
        view.fail(data.error);
        return;
      }
      this.drawOptions(root, view, data, !!payload.changes);
    } catch {
      if (view !== this.optionsView) return;
      if (view.fail) view.fail("connection");
      else {
        root.textContent = "설정을 불러오지 못했습니다.";
        const button = document.createElement("button");
        button.textContent = "다시 불러오기";
        button.onclick = retry;
        root.append(button);
      }
    } finally {
      view.busy = false;
    }
  }

  // Build controls from server limits and render entity names as text. Related: panel.en.js.
  drawOptions(root, view, {numbers, sensors, values}, saved) {
    const groups = [
      // Active control offsets. Related: controller.py, config_flow.py.
      ["온도 제어", "",
        {cold_tolerance:"난방 시작 편차", hot_tolerance:"AUTO 정지 편차", heat_hot_tolerance:"HEAT 정지 편차"}],
      // Offset the daylight window independently. Related: runtime.py, config_flow.py.
      ["일출 절약", "각 값을 0분으로 설정하면 실제 일출·일몰 시각을 사용합니다.",
        {sunrise_delay_minutes:"일출 후 시작", sunset_advance_minutes:"일몰 전 종료"}],
      ["자연냉각 기록", "지역 시간 12~18시 중 선택합니다. 기본 15시이며 16시부터 온전한 1시간 기록을 수집합니다. 자정까지 수집하며 예측에는 사용하지 않습니다.",
        {natural_cooling_start_hour:"수집 시작 시각 (시)"}],
      ["운전 시간", "최고점 관측 한도는 난방 정지 후 잔열을 관측하는 최대 시간입니다.",
        {minimum_on_time:"최소 가동시간", initial_maximum_on_minutes:"최대 연속 가동시간", minimum_off_time:"최소 정지시간",
         minimum_off_multiplier:"최소 정지시간 배율", peak_observation_hours:"최고점 관측 한도"}],
      ["프리셋 온도", "재실과 외출 시 사용할 목표 온도입니다.",
        {home_temperature:"재실 (HOME)", away_temperature:"외출 (AWAY)"}],
      ["보호 설정", "온도 보고 한도와 난방기 통신이 끊겼을 때의 학습 유예 시간을 설정합니다.",
        {sensor_timeout:"온도 보고 간격 한도", heater_unavailable_grace:"통신 끊김 학습 유예", external_override_auto_recovery_minutes:"외부 조작 자동 복귀"}],
      ["기존 온도조절기", "정지와 가동 시 기기에 보낼 온도와 응답 대기시간입니다.",
        {climate_low:"하한 (OFF)", climate_high:"상한 (ON)", climate_command_wait:"명령 확인 대기시간"}],
      ["센서 연결", "실내 온도는 필수입니다. 내일 출근일은 오늘과 다른 센서를 선택하세요.",
        {temperature_sensor:"실내 온도", outdoor_temperature_sensor:"실외 온도", sunrise_weather_entity:"일출 학습용 날씨", workday_sensor:"오늘 출근일", tomorrow_workday_sensor:"내일 출근일"}],
    ];
    root.replaceChildren();
    const add = (parent, tag, text="") => {
      const el = document.createElement(tag);
      el.textContent = text;
      parent.append(el);
      return el;
    };
    const grid = add(root,"div");
    grid.className = "option-grid";
    const fields = {};
    const actions = add(root,"div");
    actions.className = "box option-actions";
    const status = add(actions,"span",saved ? "설정을 저장했습니다." : "");
    status.setAttribute("role","status");
    const cancel = add(actions,"button","취소");
    const save = add(actions,"button","저장하기");
    cancel.disabled = save.disabled = true;
    cancel.onclick = () => this.syncOptions(true);
    const changes = {};
    for (const [title, hint, labels] of groups) {
      if (!Object.keys(labels).some(key => key in values)) continue;
      const card = add(grid,"article");
      card.className = "box";
      add(card,"h2",title);
      add(card,"small",hint);
      for (const [key, label] of Object.entries(labels)) {
        if (!(key in values)) continue;
        const row = add(card,"label");
        const name = add(row,"span",label);
        let input, unit = "";
        if (sensors[key]) {
          input = add(row,"select");
          const {domain, device_class} = sensors[key];
          if (key !== "temperature_sensor") input.add(new Option("연결 안 함",""));
          for (const [id,state] of Object.entries(this._hass.states)) {
            if (!id.startsWith(domain+".") || (device_class && state.attributes?.device_class !== device_class)) continue;
            input.add(new Option(state.attributes?.friendly_name ? state.attributes.friendly_name+" · "+id : id,id));
          }
          input.value = values[key] || "";
          if (values[key] && !input.value) input.add(new Option(values[key],values[key],true,true));
        } else {
          const [,min,max,step,suffix] = numbers.find(item => item[0] === key);
          unit = suffix;
          const controls = add(row,"span");
          const minus = add(controls,"button","−");
          input = add(controls,"input");
          input.type = "number";
          input.required = true;
          input.step = ["peak_observation_hours","sunrise_delay_minutes","sunset_advance_minutes","natural_cooling_start_hour"].includes(key) ? step : "any";
          if (min != null) input.min = values[key] == null ? min : Math.min(min,values[key]);
          if (max != null) input.max = max;
          input.value = values[key] ?? "";
          const plus = add(controls,"button","+");
          add(controls,"span",unit);
          for (const [button,sign] of [[minus,-1],[plus,1]]) {
            button.setAttribute("aria-label",label+" "+button.textContent);
            button.onclick = event => {
              event.preventDefault();
              const next = (input.valueAsNumber || Number(input.placeholder) || 0) + sign*(unit === "min" ? 1 : step);
              input.value = Number(Math.max(input.min || -Infinity,Math.min(input.max || Infinity,next)).toFixed(2));
              input.dispatchEvent(new Event("input"));
            };
          }
        }
        input.name = key;
        if (key === "temperature_sensor") input.required = true;
        fields[key] = {input,name,unit};
        input.oninput = () => {
          const value = sensors[key] ? input.value || null : !input.required && input.value === "" ? null : input.valueAsNumber;
          if (value === values[key]) delete changes[key];
          else changes[key] = value;
          row.classList.toggle("changed",key in changes);
          view.dirty = !!Object.keys(changes).length;
          cancel.disabled = save.disabled = !view.dirty;
          status.textContent = view.dirty ? "저장하지 않은 변경사항이 있습니다." : "";
        };
      }
    }
    view.fail = key => {
      grid.inert = false;
      cancel.disabled = false;
      save.disabled = key === "stale";
      status.textContent = key === "stale" ? "다른 화면에서 설정이 변경되었습니다. 취소를 눌러 다시 불러오세요."
        : key === "connection" ? "저장 결과를 확인하지 못했습니다. 취소를 눌러 다시 불러오세요." : "입력값과 연결 기기 상태를 확인하세요.";
      fields[key]?.input.focus();
    };
    save.onclick = () => {
      if (view.busy || !Object.values(fields).every(({input}) => input.reportValidity())) return;
      const summary = Object.entries(changes).map(([key,value]) => {
        const {name,unit} = fields[key];
        return name.textContent+"   "+(values[key] ?? "—")+" → "+(value ?? "—")+" "+unit;
      });
      const warning = this.panelEnglish ? "Save changes? Heating may pause during reload." : "저장할까요? 설정을 다시 불러오는 동안 난방이 일시 중단될 수 있습니다.";
      if (!window.confirm([this.shadowRoot.getElementById("room").selectedOptions[0]?.text, ...summary, "", warning].join("\n"))) return;
      grid.inert = save.disabled = cancel.disabled = true;
      status.textContent = "저장 중…";
      this.requestOptions(root,view,{changes,previous:values});
    };
    view.dirty = false;
  }

  selectTab(name) {
    const refresh = this.activeTab !== name && !this.optionsView?.dirty && !this.optionsView?.busy;
    this.activeTab = name;
    if (name==="dashboard") this.syncHistory();
    if (name==="prediction" && this.learningKey && this.learningStatus!=="loading") this.loadLearning();
    if (name === "settings") this.syncOptions(refresh);
    this.syncRoomActions();
    this.shadowRoot.querySelectorAll("[role=tab]").forEach((tab) => {
      const selected = tab.dataset.tab === name;
      tab.setAttribute("aria-selected", String(selected));
      tab.tabIndex = selected ? 0 : -1;
    });
    this.shadowRoot.querySelectorAll("[role=tabpanel]").forEach((panel) => {
      panel.hidden = panel.id !== name;
    });
    this.drawHistory();
    this.drawLearning();
    if(name==="learning" && this.cyclesStatus==="idle")this.loadCycles();
    if(["dashboard","prediction"].includes(name))this.syncPredictionHistory();
  }
}

if (!customElements.get("adaptive-floor-heating-panel")) {
  customElements.define("adaptive-floor-heating-panel", AdaptiveFloorHeatingPanel);
}
