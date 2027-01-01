// Live2D 桌宠与网页端渲染引擎
// 支持：Cubism 4、无缝 Idle 循环、HitAreas 部位互动、屏蔽原模语音/台词开关、
//       100% 桌面端语音与即时气泡、全模型动作场景智能驱动、桌面屏幕感知副驾驶。
/* global PIXI */

const canvas = document.getElementById("live2d-canvas");
const bubbleEl = document.getElementById("bubble");
const statusEl = document.getElementById("status");

const HOST = window.desktop || {};
const IS_WEB = !!HOST.isWeb;
const DRAG_THRESHOLD_PX = 5;

const state = {
  config: null,
  app: null,
  model: null,
  modelUrl: "",
  scale: 0.22,
  interaction: {
    gaze_tracking: true,
    auto_idle: true,
    hit_areas: true,
    motion_sound: true,
    suppress_model_media: true,
    key_triggers: true,
    chat_mode: "private",
    copilot_chat: true,
    copilot_proactive: false,
    copilot_interval_sec: 45,
  },
  muted: false,
  volume: 1.0,
  toolbarHidden: false,
  // 口型与动作生命周期
  currentMouthValue: 0,
  lipSyncIds: ["ParamMouthOpenY"],
  internalModel: null,
  lipSyncHook: null,
  motionManager: null,
  motionStartHook: null,
  motionFinishHook: null,
  currentMotionGroup: "",
  // 指针与拖拽
  pointerDown: false,
  dragging: false,
  downPos: { clientX: 0, clientY: 0, screenX: 0, screenY: 0 },
  lastPointer: { screenX: null, screenY: null },
  pendingMove: { dx: 0, dy: 0, scheduled: false },
  lastSize: { w: 0, h: 0 },
  // 表情/情绪/台词
  lastEmotion: null,
  stickyExpr: "",
  expressionResetTimer: 0,
  bubbleTimer: 0,
  bubbleSide: "",
  bubbleBurstAt: 0,
  bubbleBurstLines: [],
  bubbleBurstImages: [],
  lastBubbleMaxW: 0,
  lastBubblePosKey: "",
  // 音频播放队列
  audioContext: null,
  gainNode: null,
  audioQueue: [],
  audioPlaying: false,
  activeSource: null,
  activeStreamSources: new Set(),
  // 模型元数据索引
  modelMeta: {
    expressions: [],
    motions: {},
    hitAreas: [],
    keyTriggers: [],
  },
  motionCursor: {},
  // 副驾驶轮询
  copilotTimer: 0,
  // 通讯与历史
  webuiWs: null,
  history: [],
  ignoringMouse: true,
};

function setStatus(text) {
  statusEl.textContent = text || "";
  statusEl.style.display = text ? "block" : "none";
}

function clamp(value, min, max) {
  return Math.min(Math.max(value, min), max);
}

function smooth(prev, next, factor) {
  return prev + (next - prev) * factor;
}

function apiUrl(path) {
  if (IS_WEB) return path;
  const w = (state.config && state.config.webui) || { host: "127.0.0.1", port: 5007 };
  return `http://${w.host || "127.0.0.1"}:${w.port || 5007}${path}`;
}

function fetchOpts(extra) {
  const opts = { ...(extra || {}) };
  if (IS_WEB) opts.credentials = "include";
  return opts;
}

function toFileUrl(value) {
  if (!value) return value;
  if (value.startsWith("base64://")) return "data:image/png;base64," + value.slice("base64://".length);
  if (/^https?:\/\//i.test(value) || value.startsWith("data:")) return value;
  let p = value.startsWith("file://") ? value.slice("file://".length) : value;
  p = p.replace(/\\/g, "/");
  if (/^[A-Za-z]:\//.test(p)) p = "/" + p;
  if (!p.startsWith("/")) p = "/" + p;
  return "file://" + encodeURI(p);
}

function resolveRelativeToModel(relPath) {
  if (!relPath) return "";
  if (/^(https?:|file:|data:)/i.test(relPath)) return relPath;
  const base = state.modelUrl || "";
  if (!base) return relPath;
  const idx = base.lastIndexOf("/");
  const dir = idx >= 0 ? base.slice(0, idx + 1) : "";
  const encodedRel = relPath.split("/").map((seg) => encodeURIComponent(seg)).join("/");
  return dir + encodedRel;
}

const _imageFallbackMap = new Map();
const _bubbleBlobUrls = [];
const _historyBlobUrls = [];

function mediaUrl(fileOrUrl, name) {
  const raw = String(fileOrUrl || "").trim();
  if (!raw) return raw;
  if (/^https?:\/\//i.test(raw) || raw.startsWith("data:") || raw.startsWith("blob:")) return raw;
  if (raw.startsWith("base64://")) return "data:image/png;base64," + raw.slice("base64://".length).replace(/\s+/g, "");
  if (raw.startsWith("/api/")) return apiUrl(raw);
  // 统一走服务端 /api/chat/file；Windows 盘符统一规范为 file:///X:/... 三斜杠形式
  let normalized = raw.replace(/\\/g, "/");
  if (normalized.startsWith("file://")) {
    let rest = normalized.slice(7);
    if (/^[A-Za-z]:\//.test(rest)) rest = "/" + rest;
    else if (!rest.startsWith("/")) rest = "/" + rest;
    normalized = "file://" + rest;
  } else {
    if (/^[A-Za-z]:\//.test(normalized)) normalized = "/" + normalized;
    normalized = (normalized.startsWith("/") ? "file://" : "file:///") + normalized;
  }
  let q = "path=" + encodeURIComponent(normalized);
  if (name) q += "&name=" + encodeURIComponent(name);
  return apiUrl("/api/chat/file?" + q);
}

function attachImageWithFallback(img, primaryUrl, onLoad, blobRegistry) {
  const tryOrder = [primaryUrl];
  const fb = _imageFallbackMap.get(primaryUrl);
  if (fb && fb !== primaryUrl) tryOrder.push(fb);

  const isLocalApi = (u) => u.startsWith(apiUrl("/")) || u.startsWith("/");
  let idx = 0;
  let fetchedCurrent = false;

  const setImgSrc = (url) => {
    fetchedCurrent = false;
    img.referrerPolicy = isLocalApi(url) ? "" : "no-referrer";
    img.src = url;
  };

  if (typeof onLoad === "function") img.addEventListener("load", onLoad);
  img.addEventListener("error", async () => {
    const cur = tryOrder[idx];
    if (!cur) return;
    if (!fetchedCurrent && (/^https?:\/\//i.test(cur) || cur.startsWith("/"))) {
      fetchedCurrent = true;
      try {
        const resp = await fetch(cur, isLocalApi(cur) ? fetchOpts() : {});
        if (resp.ok) {
          const blob = await resp.blob();
          const ctype = String(blob.type || "").toLowerCase();
          if (blob.size > 0 && (!ctype || ctype.startsWith("image/") || ctype === "application/octet-stream")) {
            const objUrl = URL.createObjectURL(blob);
            if (Array.isArray(blobRegistry)) blobRegistry.push(objUrl);
            img.src = objUrl;
            return;
          }
        }
      } catch (e) { /* try fallback candidate */ }
    }
    if (idx + 1 < tryOrder.length) {
      idx += 1;
      setImgSrc(tryOrder[idx]);
    }
  });
  setImgSrc(primaryUrl);
}

// ---------- 模型加载与元数据提取 ----------

async function loadModel(url) {
  if (!url) {
    setStatus("未配置模型路径（model_path / model）");
    return false;
  }
  setStatus("正在加载 Live2D 模型…");

  if (PIXI.live2d && PIXI.live2d.config) {
    PIXI.live2d.config.sound = false;
  }

  try {
    const src = IS_WEB ? url : toFileUrl(url);
    state.modelUrl = src;
    const model = await PIXI.live2d.Live2DModel.from(src, { autoInteract: false, autoUpdate: false });

    disposeModel();
    state.model = model;
    state.stickyExpr = "";
    state.lastEmotion = null;
    state.currentMotionGroup = "";
    state.motionCursor = {};
    state.app.stage.addChild(model);

    model.anchor.set(0.5, 0.5);
    layoutModel();
    if (IS_WEB) {
      fitModelToViewport();
      window.requestAnimationFrame(fitModelToViewport);
    }

    extractModelMeta(model);
    attachLipSyncHook(model);
    attachMotionResetHook(model);
    bindModelInteractions(model);
    refreshControlsUI();
    startIdleIfAvailable();
    syncDesktopWindowSizeToModel();

    setStatus("");
    return true;
  } catch (err) {
    console.error("[live2d] 模型加载失败:", err);
    setStatus(`模型加载失败：${err && err.message ? err.message : err}`);
    return false;
  }
}

function extractModelMeta(model) {
  const settingsJson =
    (model && model.internalModel && model.internalModel.settings && model.internalModel.settings.json) || {};
  const fr = settingsJson.FileReferences || {};
  const exprs = Array.isArray(fr.Expressions)
    ? fr.Expressions.map((e) => e && e.Name).filter(Boolean)
    : (state.config && state.config.expr_names) || [];
  const motions = fr.Motions && typeof fr.Motions === "object" ? fr.Motions : {};
  const hitAreas = Array.isArray(settingsJson.HitAreas) ? settingsJson.HitAreas : [];
  const kt =
    settingsJson.Controllers &&
    settingsJson.Controllers.KeyTrigger &&
    settingsJson.Controllers.KeyTrigger.Enabled !== false &&
    Array.isArray(settingsJson.Controllers.KeyTrigger.Items)
      ? settingsJson.Controllers.KeyTrigger.Items
      : [];

  const hiddenParts = Array.isArray(settingsJson.HiddenParts) ? settingsJson.HiddenParts.filter(Boolean) : [];

  state.modelMeta = {
    expressions: exprs,
    motions,
    hitAreas,
    keyTriggers: kt,
    hiddenParts,
  };
}

function getIdleGroupName(mm) {
  return (mm && mm.groups && mm.groups.idle) || "Idle";
}

function startIdleIfAvailable() {
  if (!state.model || !state.interaction.auto_idle) return;
  const mm = state.model.internalModel && state.model.internalModel.motionManager;
  const idleGroup = getIdleGroupName(mm);
  const motions = state.modelMeta.motions || {};
  if (Array.isArray(motions[idleGroup]) && motions[idleGroup].length) {
    try {
      const idlePriority = (PIXI.live2d.MotionPriority && PIXI.live2d.MotionPriority.IDLE) || 1;
      state.model.motion(idleGroup, 0, idlePriority);
    } catch (e) { /* ignore */ }
  }
}

function layoutModel() {
  if (!state.model || !state.app) return;
  state.model.scale.set(state.scale);
  const sw = state.app.screen.width;
  const sh = state.app.screen.height;
  let cx = sw / 2;
  let cy = Math.max(40, (sh - 44) / 2);
  if (IS_WEB) {
    const wide = window.innerWidth >= 768;
    cx = wide ? sw * 0.34 : sw * 0.5;
    cy = wide ? sh * 0.5 : sh * 0.46;
  }
  state.model.position.set(cx, cy);
}

// 随当前缩放动态调整桌宠透明窗大小，滚轮缩放期间防抖动不实时改窗口尺寸
let _resizeWindowTimer = 0;
function syncDesktopWindowSizeToModel(immediate) {
  if (IS_WEB || !state.model || typeof HOST.resizeWindow !== "function") return;
  const im = state.model.internalModel;
  const natW = (im && im.width) || 1800;
  const natH = (im && im.height) || 2600;
  const needW = Math.max(520, Math.round(natW * state.scale + 90));
  const needH = Math.max(680, Math.round(natH * state.scale + 110));
  if (_resizeWindowTimer) window.clearTimeout(_resizeWindowTimer);
  if (immediate) {
    HOST.resizeWindow(needW, needH);
    return;
  }
  _resizeWindowTimer = window.setTimeout(() => {
    HOST.resizeWindow(needW, needH);
  }, 260);
}

function fitModelToViewport() {
  if (!state.model || !state.app) return;
  let b;
  try { b = state.model.getBounds(); } catch (e) { return; }
  if (!b || b.height <= 0) return;
  const wide = window.innerWidth >= 768;
  const target = state.app.screen.height * (wide ? 0.82 : 0.62);
  state.scale = clamp(state.scale * (target / b.height), 0.04, 1.2);
  layoutModel();
}

function bindWebTouchAndZoom() {
  const zoom = (delta) => { state.scale = clamp(state.scale + delta, 0.04, 1.2); layoutModel(); };
  const zin = document.getElementById("zoom-in");
  const zout = document.getElementById("zoom-out");
  if (zin) zin.addEventListener("click", () => zoom(0.03));
  if (zout) zout.addEventListener("click", () => zoom(-0.03));

  const inUI = (t) => t && t.closest && t.closest(".chat-shell, #login-mask, .zoom-ctl, #l2d-controls, #ctl-toggle");
  const dist = (ts) => Math.hypot(ts[0].clientX - ts[1].clientX, ts[0].clientY - ts[1].clientY);
  let pinch = 0;
  window.addEventListener("touchstart", (e) => {
    if (e.touches.length === 2 && !inUI(e.target)) pinch = dist(e.touches);
  }, { passive: true });
  window.addEventListener("touchmove", (e) => {
    if (e.touches.length === 2 && pinch > 0 && !inUI(e.target)) {
      const d = dist(e.touches);
      if (d > 0) { state.scale = clamp(state.scale * (d / pinch), 0.04, 1.2); pinch = d; layoutModel(); }
      e.preventDefault();
    }
  }, { passive: false });
  window.addEventListener("touchend", (e) => { if (e.touches.length < 2) pinch = 0; });
}

function resizeApp() {
  if (!state.app) return;
  const w = window.innerWidth;
  const h = window.innerHeight;
  if (w === state.lastSize.w && h === state.lastSize.h) return;
  state.lastSize = { w, h };
  state.app.renderer.resize(w, h);
  layoutModel();
}

function disposeModel() {
  detachLipSyncHook();
  detachMotionResetHook();
  if (state.model) {
    try {
      state.app.stage.removeChild(state.model);
      state.model.destroy({ children: true, texture: true, baseTexture: true });
    } catch (err) {
      console.warn("[live2d] 销毁模型失败:", err);
    }
  }
  state.model = null;
  try {
    if (PIXI && PIXI.utils && typeof PIXI.utils.clearTextureCache === "function") {
      PIXI.utils.clearTextureCache();
    }
  } catch (e) { /* ignore */ }
}

// ---------- 口型同步与无缝 Idle 动作复位 ----------

function attachLipSyncHook(model) {
  detachLipSyncHook();
  const internalModel = model.internalModel;
  if (!internalModel || typeof internalModel.on !== "function") return;

  state.lipSyncHook = function () {
    const coreModel = internalModel.coreModel;
    if (!coreModel) return;
    if (Array.isArray(state.modelMeta.hiddenParts) && typeof coreModel.setPartOpacityById === "function") {
      state.modelMeta.hiddenParts.forEach((pid) => {
        try { coreModel.setPartOpacityById(pid, 0); } catch (err) { /* ignore */ }
      });
    }
    if (typeof coreModel.setParameterValueById !== "function") return;
    state.lipSyncIds.forEach((id) => {
      try {
        coreModel.setParameterValueById(id, state.currentMouthValue);
      } catch (err) { /* ignore */ }
    });
  };
  internalModel.on("beforeModelUpdate", state.lipSyncHook);
  state.internalModel = internalModel;
}

function detachLipSyncHook() {
  if (state.internalModel && state.lipSyncHook && typeof state.internalModel.off === "function") {
    state.internalModel.off("beforeModelUpdate", state.lipSyncHook);
  }
  state.internalModel = null;
  state.lipSyncHook = null;
}

function attachMotionResetHook(model) {
  detachMotionResetHook();
  const mm = model.internalModel && model.internalModel.motionManager;
  if (!mm || typeof mm.on !== "function") return;
  const idleGroup = getIdleGroupName(mm);

  state.motionStartHook = function (group, index) {
    state.currentMotionGroup = group || "";
    if (group === idleGroup) {
      // 为 Idle 打开 Cubism 原生无缝循环并关掉循环首尾淡入，消除 2.6s 处重播卡顿
      try {
        const mot = mm.motionGroups && mm.motionGroups[group] && mm.motionGroups[group][index];
        if (mot && typeof mot.setIsLoop === "function") {
          mot.setIsLoop(true);
          if (typeof mot.setIsLoopFadeIn === "function") mot.setIsLoopFadeIn(false);
        }
      } catch (e) { /* ignore */ }
    }
  };

  state.motionFinishHook = function () {
    const finishedGroup = state.currentMotionGroup;
    state.currentMotionGroup = "";
    // 若是 Idle 意外结束，不要 resetModelPose()，避免画面跳变回默认姿态
    if (finishedGroup === idleGroup) {
      startIdleIfAvailable();
      return;
    }
    resetModelPose();
    if (state.stickyExpr) applyExpression(state.stickyExpr);
    window.setTimeout(() => {
      if (state.model && state.interaction.auto_idle) {
        const curGroup = mm.state && mm.state.currentGroup;
        if (!curGroup) startIdleIfAvailable();
      }
    }, 50);
  };

  mm.on("motionStart", state.motionStartHook);
  mm.on("motionFinish", state.motionFinishHook);
  state.motionManager = mm;
}

function detachMotionResetHook() {
  if (state.motionManager && typeof state.motionManager.off === "function") {
    if (state.motionStartHook) state.motionManager.off("motionStart", state.motionStartHook);
    if (state.motionFinishHook) state.motionManager.off("motionFinish", state.motionFinishHook);
  }
  state.motionManager = null;
  state.motionStartHook = null;
  state.motionFinishHook = null;
}

function resetModelPose() {
  const core = state.model && state.model.internalModel && state.model.internalModel.coreModel;
  if (!core || typeof core.getParameterCount !== "function") return;
  try {
    const n = core.getParameterCount();
    for (let i = 0; i < n; i += 1) {
      try { core.setParameterValueByIndex(i, core.getParameterDefaultValue(i)); } catch (e) { /* ignore */ }
    }
    if (typeof core.saveParameters === "function") core.saveParameters();
  } catch (e) { /* ignore */ }
}

// ---------- 音频播放与口型分析 ----------

let _ttsGen = 0;
let _ttsOrderChain = Promise.resolve();

function stopCurrentAudio() {
  _ttsGen += 1;
  state.audioQueue = [];
  if (state.activeSource) {
    try { state.activeSource.stop(); } catch (e) { /* ignore */ }
    state.activeSource = null;
  }
  if (state.activeStreamSources && state.activeStreamSources.size) {
    for (const s of state.activeStreamSources) {
      try { s.stop(); } catch (e) { /* ignore */ }
    }
    state.activeStreamSources.clear();
  }
  state.currentMouthValue = 0;
}

function playAudioBuffer(arrayBuf, interrupt) {
  if (!arrayBuf || state.muted) return;
  if (interrupt) stopCurrentAudio();
  state.audioQueue.push(arrayBuf);
  drainAudioQueue();
}

async function drainAudioQueue() {
  if (state.audioPlaying) return;
  state.audioPlaying = true;
  try {
    while (state.audioQueue.length) {
      await playOneBuffer(state.audioQueue.shift());
    }
  } finally {
    state.audioPlaying = false;
  }
}

const VOLUME_KEY = "eridanus_live2d_volume";

function ensureAudioContext() {
  if (!state.audioContext) {
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (AudioCtx) state.audioContext = new AudioCtx();
  }
  if (state.audioContext && state.audioContext.state === "suspended") {
    state.audioContext.resume().catch(() => {});
  }
  if (state.audioContext && !state.gainNode) {
    state.gainNode = state.audioContext.createGain();
    state.gainNode.gain.value = state.muted ? 0 : clamp(Number(state.volume), 0, 1);
    state.gainNode.connect(state.audioContext.destination);
  }
  return state.audioContext;
}

function applyAudioVolume(vol01, persist) {
  const v = clamp(Number.isFinite(Number(vol01)) ? Number(vol01) : 1.0, 0, 1);
  state.volume = Math.round(v * 100) / 100;
  if (state.gainNode && state.audioContext) {
    try {
      state.gainNode.gain.setTargetAtTime(state.muted ? 0 : state.volume, state.audioContext.currentTime, 0.015);
    } catch (e) {
      state.gainNode.gain.value = state.muted ? 0 : state.volume;
    }
  }
  const slider = document.getElementById("volume-slider");
  const label = document.getElementById("volume-label");
  const pct = Math.round(state.volume * 100);
  if (slider && String(slider.value) !== String(pct)) slider.value = String(pct);
  if (label) label.textContent = `音量 ${pct}%`;
  if (persist) {
    try { window.localStorage.setItem(VOLUME_KEY, String(state.volume)); } catch (e) { /* ignore */ }
  }
}

async function playOneBuffer(arrayBuf) {
  if (!arrayBuf || state.muted) return;
  let ctx;
  try {
    ctx = ensureAudioContext();
    if (!ctx) return;
    if (ctx.state === "suspended") await ctx.resume();
  } catch (err) {
    console.error("[live2d] 音频上下文初始化失败:", err);
    return;
  }

  let audioBuf;
  try {
    audioBuf = await ctx.decodeAudioData(arrayBuf.slice(0));
  } catch (err) {
    console.error("[live2d] 音频解码失败:", err);
    return;
  }

  // 播放期间延长气泡显示时间，说完再多留 2 秒
  if (bubbleEl.classList.contains("visible") && Number.isFinite(audioBuf.duration)) {
    _extendBubbleTimeout(Math.round(audioBuf.duration * 1000) + 2200);
  }

  await new Promise((resolve) => {
    const source = ctx.createBufferSource();
    const analyser = ctx.createAnalyser();
    analyser.fftSize = 256;
    source.buffer = audioBuf;
    source.connect(analyser);
    if (state.gainNode) {
      state.gainNode.gain.value = state.muted ? 0 : clamp(Number(state.volume), 0, 1);
      analyser.connect(state.gainNode);
    } else {
      analyser.connect(ctx.destination);
    }
    state.activeSource = source;

    const data = new Uint8Array(analyser.frequencyBinCount);
    let raf = 0;
    const tick = () => {
      analyser.getByteFrequencyData(data);
      let sum = 0;
      for (let i = 0; i < data.length; i += 1) sum += data[i];
      const avg = sum / data.length / 255;
      state.currentMouthValue = smooth(state.currentMouthValue, clamp(avg * 1.9, 0, 1), 0.5);
      raf = window.requestAnimationFrame(tick);
    };

    source.onended = () => {
      window.cancelAnimationFrame(raf);
      if (state.activeSource === source) state.activeSource = null;
      state.currentMouthValue = 0;
      resolve();
    };

    try {
      source.start(0);
      tick();
    } catch (err) {
      console.error("[live2d] 音频播放失败:", err);
      resolve();
    }
  });
}

async function playAudio(src, interrupt) {
  if (!src || state.muted) return;
  try {
    const resp = await fetch(src, fetchOpts());
    if (!resp.ok) return;
    await playAudioBuffer(await resp.arrayBuffer(), interrupt);
  } catch (err) {
    console.error("[live2d] 音频拉取失败:", err);
  }
}

// ---------- 服务端 TTS（桌面端 100% 触发，不受 core_reply 概率限制） ----------

function stripParenthetical(text) {
  return String(text || "")
    .replace(/（[^）]*）/g, "")
    .replace(/\([^)]*\)/g, "")
    .replace(/【[^】]*】/g, "")
    .replace(/\s+/g, " ")
    .trim();
}

function pcm16ToFloat32(bytes) {
  const sampleCount = Math.floor(bytes.byteLength / 2);
  const out = new Float32Array(sampleCount);
  const view = new DataView(bytes.buffer, bytes.byteOffset, sampleCount * 2);
  for (let i = 0; i < sampleCount; i += 1) {
    out[i] = view.getInt16(i * 2, true) / 32768;
  }
  return out;
}

async function playPcmStream(resp, sampleRate, channels, gen) {
  if (!resp || !resp.body || state.muted || gen !== _ttsGen) return;
  let ctx;
  try {
    ctx = ensureAudioContext();
    if (!ctx) return;
    if (ctx.state === "suspended") await ctx.resume();
  } catch (err) {
    console.error("[live2d] 流式音频上下文初始化失败:", err);
    return;
  }

  const sr = clamp(Number(sampleRate) || 24000, 8000, 96000);
  const ch = clamp(Number(channels) || 1, 1, 2);
  const bytesPerFrame = 2 * ch;
  const analyser = ctx.createAnalyser();
  analyser.fftSize = 256;
  if (state.gainNode) {
    state.gainNode.gain.value = state.muted ? 0 : clamp(Number(state.volume), 0, 1);
    analyser.connect(state.gainNode);
  } else {
    analyser.connect(ctx.destination);
  }

  const data = new Uint8Array(analyser.frequencyBinCount);
  let raf = 0;
  let rafStarted = false;
  const startLipTick = () => {
    if (rafStarted) return;
    rafStarted = true;
    const tick = () => {
      if (gen !== _ttsGen || state.muted) {
        state.currentMouthValue = 0;
        return;
      }
      analyser.getByteFrequencyData(data);
      let sum = 0;
      for (let i = 0; i < data.length; i += 1) sum += data[i];
      const avg = sum / data.length / 255;
      state.currentMouthValue = smooth(state.currentMouthValue, clamp(avg * 1.9, 0, 1), 0.5);
      raf = window.requestAnimationFrame(tick);
    };
    tick();
  };

  const reader = resp.body.getReader();
  let leftover = new Uint8Array(0);
  let nextPlayTime = 0;

  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      if (gen !== _ttsGen || state.muted) {
        try { await reader.cancel(); } catch (e) { /* ignore */ }
        return;
      }
      if (!value || !value.byteLength) continue;

      let merged;
      if (leftover.byteLength) {
        merged = new Uint8Array(leftover.byteLength + value.byteLength);
        merged.set(leftover, 0);
        merged.set(value, leftover.byteLength);
      } else {
        merged = value;
      }

      const alignedLen = merged.byteLength - (merged.byteLength % bytesPerFrame);
      leftover = merged.slice(alignedLen);
      if (alignedLen < bytesPerFrame) continue;

      const pcmChunk = merged.subarray(0, alignedLen);
      const floats = pcm16ToFloat32(pcmChunk);
      const frames = Math.floor(floats.length / ch);
      if (frames <= 0) continue;

      const audioBuf = ctx.createBuffer(ch, frames, sr);
      if (ch === 1) {
        audioBuf.getChannelData(0).set(floats);
      } else {
        for (let c = 0; c < ch; c += 1) {
          const dst = audioBuf.getChannelData(c);
          for (let i = 0; i < frames; i += 1) dst[i] = floats[i * ch + c];
        }
      }

      const src = ctx.createBufferSource();
      src.buffer = audioBuf;
      src.connect(analyser);
      const startAt = Math.max(ctx.currentTime + 0.06, nextPlayTime);
      nextPlayTime = startAt + audioBuf.duration;
      state.activeStreamSources.add(src);
      src.onended = () => {
        state.activeStreamSources.delete(src);
      };
      src.start(startAt);
      startLipTick();

      if (bubbleEl.classList.contains("visible")) {
        const remainMs = Math.max(0, Math.round((nextPlayTime - ctx.currentTime) * 1000)) + 2400;
        _extendBubbleTimeout(remainMs);
      }
    }

    if (nextPlayTime > ctx.currentTime && gen === _ttsGen && !state.muted) {
      await new Promise((resolve) => {
        const check = () => {
          if (gen !== _ttsGen || state.muted || ctx.currentTime >= nextPlayTime - 0.01) {
            resolve();
            return;
          }
          window.setTimeout(check, 40);
        };
        check();
      });
    }
  } finally {
    if (raf) window.cancelAnimationFrame(raf);
    try { analyser.disconnect(); } catch (e) { /* ignore */ }
    state.currentMouthValue = 0;
  }
}

async function playTTSResponse(resp, gen) {
  if (!resp || state.muted || gen !== _ttsGen) return;
  const ct = (resp.headers.get("content-type") || "").toLowerCase();
  const fmt = (resp.headers.get("x-audio-format") || "").toLowerCase();
  if (resp.body && (ct.includes("audio/pcm") || fmt === "pcm_s16le")) {
    const sr = Number(resp.headers.get("x-audio-sample-rate")) || 24000;
    const ch = Number(resp.headers.get("x-audio-channels")) || 1;
    await playPcmStream(resp, sr, ch, gen);
    return;
  }
  const buf = await resp.arrayBuffer();
  if (buf && gen === _ttsGen && !state.muted) {
    await playOneBuffer(buf);
  }
}

async function requestTTSStream(text) {
  if (state.muted) return null;
  const cfg = (state.config && state.config.tts) || {};
  if (cfg.enable === false) return null;
  const t = String(text || "").trim();
  if (!t) return null;

  let resp = await fetch(
    apiUrl("/live2dchat/tts/stream"),
    fetchOpts({
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text: t, speaker: cfg.speaker || "" }),
    })
  );
  if (resp.status === 404 || resp.status === 405) {
    resp = await fetch(
      apiUrl("/live2dchat/tts"),
      fetchOpts({
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text: t, speaker: cfg.speaker || "" }),
      })
    );
  }
  if (!resp.ok) throw new Error("TTS HTTP " + resp.status);
  return resp;
}

// ---------- 气泡（侧边锚定防乱飘 + 同轮多句合并 + 避让面部） ----------

function _revokeBubbleBlobs() {
  while (_bubbleBlobUrls.length) {
    try { URL.revokeObjectURL(_bubbleBlobUrls.pop()); } catch (e) { /* ignore */ }
  }
}

function clearBubbleBurst() {
  state.bubbleBurstAt = 0;
  state.bubbleBurstLines = [];
  state.bubbleBurstImages = [];
}

function _extendBubbleTimeout(durationMs) {
  if (state.bubbleTimer) window.clearTimeout(state.bubbleTimer);
  state.bubbleTimer = window.setTimeout(() => {
    bubbleEl.classList.remove("visible");
    clearBubbleBurst();
  }, durationMs);
}

function _showBubbleEl(durationMs) {
  bubbleEl.classList.add("visible");
  state.lastBubblePosKey = "";
  positionBubble();
  _extendBubbleTimeout(durationMs);
}

function rectIntersectionArea(a, b) {
  if (!a || !b) return 0;
  const x0 = Math.max(a.x, b.x);
  const y0 = Math.max(a.y, b.y);
  const x1 = Math.min(a.x + a.width, b.x + b.width);
  const y1 = Math.min(a.y + a.height, b.y + b.height);
  return Math.max(0, x1 - x0) * Math.max(0, y1 - y0);
}

function getHeadViewportRect(model, modelBounds) {
  try {
    const im = model && model.internalModel;
    const core = im && im.coreModel;
    if (im && core && im.localTransform && model.transform && model.transform.worldTransform) {
      let idx = -1;
      for (const id of ["face", "lian", "H_qianfa1", "toufa5", "DREFTouchBoxHead"]) {
        const cand = typeof core.getDrawableIndex === "function" ? core.getDrawableIndex(id) : -1;
        if (cand >= 0) { idx = cand; break; }
      }
      if (idx >= 0 && typeof im.getDrawableBounds === "function") {
        const db = im.getDrawableBounds(idx);
        const p1 = new PIXI.Point(db.x, db.y);
        const p2 = new PIXI.Point(db.x + db.width, db.y + db.height);
        im.localTransform.apply(p1, p1);
        model.transform.worldTransform.apply(p1, p1);
        im.localTransform.apply(p2, p2);
        model.transform.worldTransform.apply(p2, p2);
        const minX = Math.min(p1.x, p2.x);
        const minY = Math.min(p1.y, p2.y);
        const w = Math.max(24, Math.abs(p2.x - p1.x));
        const h = Math.max(24, Math.abs(p2.y - p1.y));
        return { x: minX - 4, y: minY - 4, width: w + 8, height: h + 10 };
      }
    }
  } catch (e) { /* fallback below */ }
  return {
    x: modelBounds.x + modelBounds.width * 0.34,
    y: modelBounds.y,
    width: modelBounds.width * 0.32,
    height: modelBounds.height * 0.24,
  };
}

const BUBBLE_SIDE_GAP = 34;
const BUBBLE_SIDE_MIN_SPACE = 90;

function chooseBubbleSide({ headRect, vw, prevSide, screenCenterRatio = 0.5 }) {
  const pad = 8;
  const gap = BUBBLE_SIDE_GAP;
  const rightSpace = Math.max(0, (vw - pad) - (headRect.x + headRect.width + gap));
  const leftSpace = Math.max(0, (headRect.x - gap) - pad);

  if (prevSide === "right" || prevSide === "left") {
    const curSpace = prevSide === "right" ? rightSpace : leftSpace;
    const altSpace = prevSide === "right" ? leftSpace : rightSpace;
    if (curSpace >= BUBBLE_SIDE_MIN_SPACE || altSpace < curSpace + 48) {
      return { side: prevSide, space: curSpace };
    }
    const nextSide = prevSide === "right" ? "left" : "right";
    return { side: nextSide, space: altSpace };
  }

  let side;
  if (screenCenterRatio > 0.58 && leftSpace >= BUBBLE_SIDE_MIN_SPACE + 10) side = "left";
  else if (screenCenterRatio < 0.42 && rightSpace >= BUBBLE_SIDE_MIN_SPACE + 10) side = "right";
  else side = leftSpace > rightSpace + 24 ? "left" : "right";
  return { side, space: side === "right" ? rightSpace : leftSpace };
}

function computeBubblePlacement({ bw, bh, vw, vh, headRect, side, space, bottomReserved = 60 }) {
  const pad = 8;
  const gap = BUBBLE_SIDE_GAP;
  const safeBottom = Math.max(pad + 40, vh - bottomReserved);
  const maxLeft = Math.max(pad, vw - bw - pad);
  const maxTop = Math.max(pad, safeBottom - bh);

  if (space >= BUBBLE_SIDE_MIN_SPACE) {
    const rawLeft = side === "right" ? (headRect.x + headRect.width + gap) : (headRect.x - bw - gap);
    const left = clamp(rawLeft, pad, maxLeft);
    const top = clamp(headRect.y + 4, pad, maxTop);
    return { left, top, posClass: side === "right" ? "pos-right" : "pos-left" };
  }

  const aboveTop = headRect.y - bh - 12;
  if (aboveTop >= pad) {
    const cx = headRect.x + headRect.width / 2 - bw / 2;
    return { left: clamp(cx, pad, maxLeft), top: aboveTop, posClass: "pos-top" };
  }

  const cornerLeft = side === "right" ? maxLeft : pad;
  return { left: cornerLeft, top: pad, posClass: "pos-float" };
}

function positionBubble() {
  if (!state.model || !bubbleEl.classList.contains("visible")) return;
  let b;
  try { b = state.model.getBounds(); } catch (e) { return; }
  const vw = window.innerWidth || 520;
  const vh = window.innerHeight || 680;
  const headRect = getHeadViewportRect(state.model, b);
  const availW = (window.screen && Number(window.screen.availWidth)) || 0;
  const screenCenterRatio = availW > 0 ? ((window.screenX || 0) + vw / 2) / availW : 0.5;
  const { side, space } = chooseBubbleSide({
    headRect,
    vw,
    prevSide: state.bubbleSide,
    screenCenterRatio,
  });
  state.bubbleSide = side;

  const targetMaxW = space >= BUBBLE_SIDE_MIN_SPACE
    ? Math.max(120, Math.min(220, Math.floor(space)))
    : Math.max(120, Math.min(210, vw - 24));
  if (state.lastBubbleMaxW !== targetMaxW) {
    state.lastBubbleMaxW = targetMaxW;
    bubbleEl.style.maxWidth = targetMaxW + "px";
  }

  const bw = bubbleEl.offsetWidth || 120;
  const bh = bubbleEl.offsetHeight || 44;
  const placed = computeBubblePlacement({
    bw,
    bh,
    vw,
    vh,
    headRect,
    side,
    space,
    bottomReserved: state.toolbarHidden ? 28 : 60,
  });
  const rx = Math.round(placed.left);
  const ry = Math.round(placed.top);
  const key = `${placed.posClass}:${rx}:${ry}`;
  if (state.lastBubblePosKey === key) return;
  state.lastBubblePosKey = key;
  bubbleEl.classList.remove("pos-top", "pos-left", "pos-right", "pos-float");
  bubbleEl.classList.add(placed.posClass);
  bubbleEl.style.left = rx + "px";
  bubbleEl.style.top = ry + "px";
  bubbleEl.style.transform = "none";
}

function _renderBubbleContent(lines, imgList, durationMs) {
  _revokeBubbleBlobs();
  bubbleEl.textContent = "";
  const cleanLines = (Array.isArray(lines) ? lines : []).map((s) => String(s || "").trim()).filter(Boolean);
  const imgs = Array.isArray(imgList) ? imgList.filter(Boolean).slice(0, 4) : [];
  bubbleEl.classList.toggle("has-media", imgs.length > 0);

  for (let i = 0; i < cleanLines.length; i += 1) {
    const p = document.createElement("div");
    if (i > 0) p.style.marginTop = "4px";
    p.textContent = cleanLines[i];
    bubbleEl.appendChild(p);
  }
  if (imgs.length) {
    const wrap = document.createElement("div");
    wrap.className = imgs.length > 1 ? "bubble-media multi" : "bubble-media";
    for (const url of imgs) {
      const img = document.createElement("img");
      attachImageWithFallback(img, url, () => {
        state.lastBubblePosKey = "";
        positionBubble();
      }, _bubbleBlobUrls);
      wrap.appendChild(img);
    }
    bubbleEl.appendChild(wrap);
  }
  const totalLen = cleanLines.join("").length;
  const baseDur = totalLen ? Math.max(5800, totalLen * 220) : 6500;
  _showBubbleEl(Number.isFinite(durationMs) ? durationMs : baseDur);
}

function showBubble(text, durationMs) {
  clearBubbleBurst();
  const cleanText = String(text || "").trim();
  _renderBubbleContent(cleanText ? [cleanText] : [], [], durationMs);
}

function showBubbleImage(url, durationMs) {
  showBubbleMedia("", [url], durationMs);
}

function showBubbleMedia(text, images, durationMs) {
  clearBubbleBurst();
  const cleanText = String(text || "").trim();
  const imgList = Array.isArray(images) ? images.filter(Boolean).slice(0, 4) : [];
  _renderBubbleContent(cleanText ? [cleanText] : [], imgList, durationMs);
}

function showBotBurstMedia(text, images, durationMs) {
  const cleanText = String(text || "").trim();
  const imgList = Array.isArray(images) ? images.filter(Boolean).slice(0, 4) : [];
  const now = Date.now();
  const inBurst = bubbleEl.classList.contains("visible") && state.bubbleBurstAt && (now - state.bubbleBurstAt < 4500);

  if (inBurst) {
    if (cleanText) state.bubbleBurstLines.push(cleanText);
    while (state.bubbleBurstLines.length > 3 || (state.bubbleBurstLines.length > 1 && state.bubbleBurstLines.join("").length > 96)) {
      state.bubbleBurstLines.shift();
    }
    if (imgList.length) {
      state.bubbleBurstImages = imgList.slice(0, 2);
      if (state.bubbleBurstLines.length > 2) state.bubbleBurstLines = state.bubbleBurstLines.slice(-2);
    }
  } else {
    state.bubbleBurstLines = cleanText ? [cleanText] : [];
    state.bubbleBurstImages = imgList;
  }
  state.bubbleBurstAt = now;
  _renderBubbleContent(state.bubbleBurstLines, state.bubbleBurstImages, durationMs);
}

// ---------- 动作 / 表情 / 精确网格 HitAreas 点击交互 ----------

async function playMotionWithMedia(group, forcedIndex, allowNativeMedia) {
  if (!group || !state.model) return false;
  const motions = state.modelMeta.motions || {};
  const list = Array.isArray(motions[group]) ? motions[group] : [];
  if (!list.length) return false;

  let idx = forcedIndex;
  if (typeof idx !== "number" || idx < 0 || idx >= list.length) {
    const prev = state.motionCursor[group];
    idx = list.length === 1 ? 0 : (typeof prev === "number" ? (prev + 1) % list.length : Math.floor(Math.random() * list.length));
  }
  state.motionCursor[group] = idx;
  const item = list[idx] || {};

  const priority = (PIXI.live2d.MotionPriority && PIXI.live2d.MotionPriority.FORCE) || 3;
  try {
    state.model.motion(group, idx, priority);
  } catch (e) { /* ignore */ }

  // 默认屏蔽原模内置语音与台词，避免与 core_reply 的 bot 人设冲突
  const emitNativeMedia = allowNativeMedia === true || !state.interaction.suppress_model_media;
  if (emitNativeMedia) {
    if (item.Text) {
      showBubble(item.Text, Number(item.TextDuration) || 5500);
    }
    if (item.Sound && state.interaction.motion_sound && !state.muted) {
      const sndUrl = resolveRelativeToModel(item.Sound);
      playAudio(sndUrl, true);
    }
  }
  return true;
}

let _lastTouchAiTs = 0;
const GENERIC_MOTION_GROUP_RE = /^(Start|Idle|Tap|TapBody|Flick|Shake|Touch)$/i;

function formatTouchInteractionPrompt(areaLabel, motionGroup) {
  const rawArea = String(areaLabel || "").trim();
  const rawMotion = String(motionGroup || "").trim();
  const key = rawArea || (GENERIC_MOTION_GROUP_RE.test(rawMotion) ? "" : rawMotion);
  if (/头|摸头/.test(key)) return "（主人在桌面轻轻摸了摸你的头）";
  if (/左手/.test(key)) return "（主人在桌面轻轻牵住了你的左手）";
  if (/右手/.test(key)) return "（主人在桌面轻轻碰了碰你的右手）";
  if (/胸|乳/.test(key)) return "（主人在桌面戳了戳你的胸口）";
  if (/腿|摸腿/.test(key)) return "（主人在桌面轻轻碰了碰你的腿）";
  if (/下体/.test(key)) return "（主人在桌面触碰到了你的敏感部位）";
  if (rawArea && !GENERIC_MOTION_GROUP_RE.test(rawArea)) return `（主人在桌面互动，碰了碰你的「${rawArea}」）`;
  return "（主人在桌面轻轻碰了碰你）";
}

function getChatMode() {
  return state.interaction && state.interaction.chat_mode === "group" ? "group" : "private";
}

function buildOutboundPayload(text, extraMeta) {
  const mode = getChatMode();
  const meta = { msg_id: Date.now(), chat_mode: mode, live2d: true, ...(extraMeta || {}) };
  if (mode === "group") {
    return [
      meta,
      { type: "at", data: { qq: "1000000", name: "Eridanus" } },
      { type: "text", data: { text } },
    ];
  }
  return [meta, { type: "text", data: { text } }];
}

function triggerAiTouchInteraction(areaLabel, motionGroup) {
  const ws = state.webuiWs;
  if (!ws || ws.readyState !== WebSocket.OPEN) return;
  const now = Date.now();
  if (now - _lastTouchAiTs < 3000) return;
  _lastTouchAiTs = now;
  clearBubbleBurst();
  const text = formatTouchInteractionPrompt(areaLabel, motionGroup);
  const payload = buildOutboundPayload(text, { msg_id: now, copilot: false });
  ws.send(JSON.stringify(payload));
  addHistory("user", "text", text);
}

function pointInTriangle(px, py, ax, ay, bx, by, cx, cy) {
  const v0x = cx - ax;
  const v0y = cy - ay;
  const v1x = bx - ax;
  const v1y = by - ay;
  const v2x = px - ax;
  const v2y = py - ay;
  const dot00 = v0x * v0x + v0y * v0y;
  const dot01 = v0x * v1x + v0y * v1y;
  const dot02 = v0x * v2x + v0y * v2y;
  const dot11 = v1x * v1x + v1y * v1y;
  const dot12 = v1x * v2x + v1y * v2y;
  const denom = dot00 * dot11 - dot01 * dot01;
  if (Math.abs(denom) < 1e-10) return false;
  const inv = 1 / denom;
  const u = (dot11 * dot02 - dot01 * dot12) * inv;
  const v = (dot00 * dot12 - dot01 * dot02) * inv;
  return u >= -1e-4 && v >= -1e-4 && u + v <= 1 + 1e-4;
}

function isPointInDrawableMesh(vertices, indices, mx, my) {
  if (!vertices || !indices || indices.length < 3) return false;
  for (let i = 0; i + 2 < indices.length; i += 3) {
    const i0 = indices[i] * 2;
    const i1 = indices[i + 1] * 2;
    const i2 = indices[i + 2] * 2;
    if (
      pointInTriangle(
        mx,
        my,
        vertices[i0],
        vertices[i0 + 1],
        vertices[i1],
        vertices[i1 + 1],
        vertices[i2],
        vertices[i2 + 1]
      )
    ) {
      return true;
    }
  }
  return false;
}

function rankHitAreaCandidates(candidates) {
  return candidates.slice().sort((a, b) => {
    if (a.triHit !== b.triHit) return a.triHit ? -1 : 1;
    if (a.isHelperBox !== b.isHelperBox) return a.isHelperBox ? 1 : -1;
    if (a.renderOrder !== b.renderOrder) return b.renderOrder - a.renderOrder;
    return a.area - b.area;
  });
}

function resolveModelHitNames(model, clientX, clientY) {
  let rawHits = [];
  try {
    rawHits = model.hitTest(clientX, clientY) || [];
  } catch (e) { rawHits = []; }
  if (!rawHits.length) return [];

  const im = model.internalModel;
  const core = im && im.coreModel;
  if (!im || !core || typeof model.toModelPosition !== "function") return rawHits;

  let pt;
  try {
    pt = model.toModelPosition(new PIXI.Point(clientX, clientY));
  } catch (e) {
    return rawHits;
  }

  const orders = typeof core.getDrawableRenderOrders === "function" ? core.getDrawableRenderOrders() : null;
  const scored = [];
  for (const hitName of rawHits) {
    const ha = im.hitAreas && im.hitAreas[hitName];
    const idx = ha ? ha.index : -1;
    if (idx < 0) continue;
    const op = typeof core.getDrawableOpacity === "function" ? core.getDrawableOpacity(idx) : 1;
    if (Number.isFinite(op) && op <= 0.05) continue;

    let triHit = false;
    try {
      const verts = im.getDrawableVertices(idx);
      const idxs = core.getDrawableVertexIndices(idx);
      triHit = isPointInDrawableMesh(verts, idxs, pt.x, pt.y);
    } catch (e) { /* fallback */ }

    let area = 1e9;
    try {
      const b = im.getDrawableBounds(idx);
      area = Math.max(1, b.width * b.height);
    } catch (e) { /* ignore */ }

    const isHelperBox = /^DREFTouchBox/i.test((ha && ha.id) || "");
    const renderOrder = orders ? Number(orders[idx] || 0) : 0;
    scored.push({ name: hitName, triHit, isHelperBox, renderOrder, area });
  }
  if (!scored.length) return [];
  return rankHitAreaCandidates(scored).map((item) => item.name);
}

function handleModelTap(clientX, clientY) {
  if (!state.model || !state.interaction.hit_areas) return;
  const hits = resolveModelHitNames(state.model, clientX, clientY);

  if (hits.length) {
    const defs = state.modelMeta.hitAreas || [];
    for (const hitName of hits) {
      const def = defs.find((d) => d && d.Name === hitName);
      const areaLabel = (def && (def.GroupName || def.Name)) || hitName;
      const motionGroup = (def && (def.Motion || def.GroupName || def.Name)) || hitName;
      if (state.modelMeta.motions && state.modelMeta.motions[motionGroup]) {
        playMotionWithMedia(motionGroup);
        triggerAiTouchInteraction(areaLabel, motionGroup);
        return;
      }
      for (const cand of [`Tap@${motionGroup}`, "Tap", motionGroup]) {
        if (state.modelMeta.motions && state.modelMeta.motions[cand]) {
          playMotionWithMedia(cand);
          triggerAiTouchInteraction(areaLabel, cand);
          return;
        }
      }
      triggerAiTouchInteraction(areaLabel, motionGroup);
      return;
    }
  }

  if (!hits.length && !isOpaqueModelPixel(clientX, clientY)) return;

  try {
    const b = state.model.getBounds();
    if (clientX >= b.x && clientX <= b.x + b.width && clientY >= b.y && clientY <= b.y + b.height) {
      const nonIdle = Object.keys(state.modelMeta.motions || {}).filter((k) => k !== "Idle");
      if (nonIdle.length) {
        const pick = nonIdle[Math.floor(Math.random() * nonIdle.length)];
        playMotionWithMedia(pick);
      }
      triggerAiTouchInteraction("", "");
    }
  } catch (e) { /* ignore */ }
}

function updateGazeAt(clientX, clientY) {
  if (!state.model || !state.interaction.gaze_tracking || state.dragging) return;
  const fc = state.model.internalModel && state.model.internalModel.focusController;
  if (!fc || typeof fc.focus !== "function") return;
  const pos = state.model.position;
  const sw = (state.app && state.app.screen && state.app.screen.width) || window.innerWidth || 420;
  const sh = (state.app && state.app.screen && state.app.screen.height) || window.innerHeight || 640;
  const rx = Math.max(120, sw * 0.45);
  const ry = Math.max(150, sh * 0.45);
  const nx = clamp((clientX - pos.x) / rx, -1, 1);
  const ny = clamp(-(clientY - (pos.y - sh * 0.12)) / ry, -1, 1);
  fc.focus(nx, ny, false);
}

// ---------- 交互：点击与拖拽区分、滚轮缩放、热键、鼠标穿透 ----------

function bindModelInteractions(model) {
  model.interactive = true;
  model.cursor = "grab";
}

function flushPendingMove() {
  const pm = state.pendingMove;
  pm.scheduled = false;
  const { dx, dy } = pm;
  pm.dx = 0;
  pm.dy = 0;
  if (dx || dy) window.desktop.moveBy(dx, dy);
}

function isInUI(target) {
  return !!(
    target &&
    target.closest &&
    target.closest("#chat-bar, #bar-restore-btn, #history-panel, #l2d-controls, #ctl-toggle, .zoom-ctl, #login-mask")
  );
}

function setToolbarHidden(hidden) {
  state.toolbarHidden = !!hidden;
  const chatBar = document.getElementById("chat-bar");
  const restoreBtn = document.getElementById("bar-restore-btn");
  if (chatBar) chatBar.classList.toggle("hidden", state.toolbarHidden);
  if (restoreBtn) restoreBtn.classList.toggle("visible", state.toolbarHidden);
  state.lastBubblePosKey = "";
  positionBubble();
}

function bindGlobalInteractions() {
  const unlockAudio = () => { ensureAudioContext(); };
  window.addEventListener("pointerdown", unlockAudio, { once: true, passive: true });
  window.addEventListener("keydown", unlockAudio, { once: true, passive: true });

  window.addEventListener("pointerdown", (event) => {
    if (event.button !== 0) return;
    if (isInUI(event.target)) return;
    if (!IS_WEB && !isInteractiveAt(event.clientX, event.clientY)) return;
    state.pointerDown = true;
    state.dragging = false;
    state.downPos = {
      clientX: event.clientX,
      clientY: event.clientY,
      screenX: event.screenX,
      screenY: event.screenY,
    };
    state.lastPointer.screenX = event.screenX;
    state.lastPointer.screenY = event.screenY;
  });

  window.addEventListener("contextmenu", (event) => {
    if (IS_WEB) return;
    event.preventDefault();
    window.desktop.showContextMenu({
      gaze: !!state.interaction.gaze_tracking,
      muted: !!state.muted,
      toolbarHidden: !!state.toolbarHidden,
      suppressMedia: !!state.interaction.suppress_model_media,
      chatMode: getChatMode(),
      copilotChat: !!state.interaction.copilot_chat,
      copilotProactive: !!state.interaction.copilot_proactive,
      stickyExpr: state.stickyExpr,
      currentModel: (state.config && state.config.current_model) || "",
      models: (state.config && state.config.available_models) || [],
      expressions: state.modelMeta.expressions || [],
      motions: Object.keys(state.modelMeta.motions || {}),
    });
  });

  window.addEventListener("pointermove", (event) => {
    if (!state.pointerDown) return;
    const dist = Math.hypot(
      event.clientX - state.downPos.clientX,
      event.clientY - state.downPos.clientY
    );
    if (!state.dragging && dist >= DRAG_THRESHOLD_PX) {
      if (!IS_WEB) {
        state.dragging = true;
        if (state.model) state.model.cursor = "grabbing";
      }
    }
    if (state.dragging && !IS_WEB && state.lastPointer.screenX != null) {
      state.pendingMove.dx += event.screenX - state.lastPointer.screenX;
      state.pendingMove.dy += event.screenY - state.lastPointer.screenY;
      if (!state.pendingMove.scheduled) {
        state.pendingMove.scheduled = true;
        window.requestAnimationFrame(flushPendingMove);
      }
    }
    state.lastPointer.screenX = event.screenX;
    state.lastPointer.screenY = event.screenY;
  });

  window.addEventListener("pointerup", (event) => {
    const wasDown = state.pointerDown;
    const wasDragging = state.dragging;
    state.pointerDown = false;
    state.dragging = false;
    state.lastPointer.screenX = null;
    state.lastPointer.screenY = null;
    if (state.model) state.model.cursor = "grab";

    if (wasDown && !wasDragging && !isInUI(event.target)) {
      handleModelTap(event.clientX, event.clientY);
    }
  });

  window.addEventListener("wheel", (event) => {
    if (event.target && event.target.closest && event.target.closest("#history-panel, #chat-bar, #l2d-controls")) return;
    event.preventDefault();
    const factor = event.deltaY > 0 ? 0.92 : 1.085;
    state.scale = clamp(state.scale * factor, 0.06, 0.9);
    layoutModel();
    syncDesktopWindowSizeToModel(false);
  }, { passive: false });

  window.addEventListener("mousemove", (event) => {
    if (!IS_WEB) updateMouseThrough(event.clientX, event.clientY);
    updateGazeAt(event.clientX, event.clientY);
  });

  window.addEventListener("mouseleave", () => {
    const fc = state.model && state.model.internalModel && state.model.internalModel.focusController;
    if (fc && typeof fc.focus === "function" && state.interaction.gaze_tracking) {
      fc.focus(0, 0, false);
    }
  });

  window.addEventListener("keydown", (event) => {
    if (!state.interaction.key_triggers) return;
    const tag = (event.target && event.target.tagName) || "";
    if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
    const keyCode = event.keyCode || (event.key && event.key.length === 1 ? event.key.toUpperCase().charCodeAt(0) : 0);
    for (const item of state.modelMeta.keyTriggers || []) {
      if (Number(item.Input) === keyCode) {
        const targetExpr = item.ToggleExpression || "";
        if (targetExpr) {
          toggleStickyExpression(targetExpr);
        } else if (item.DownMtn) {
          playMotionWithMedia(item.DownMtn);
        }
        break;
      }
    }
  });
}

function toggleStickyExpression(name) {
  if (!name) {
    state.stickyExpr = "";
    applyExpression("");
    refreshControlsUI();
    return;
  }
  if (state.stickyExpr === name) {
    state.stickyExpr = "";
    applyExpression("");
    showBubble(`已关闭：${name}`, 1800);
  } else {
    state.stickyExpr = name;
    applyExpression(name);
    showBubble(`已启用：${name}`, 1800);
  }
  refreshControlsUI();
}

// ---------- 控制面板与模型热切换 ----------

async function switchModel(target) {
  if (!target) return;
  setStatus("正在切换模型…");
  try {
    const resp = await fetch(
      apiUrl("/live2dchat/switch_model"),
      fetchOpts({
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ target }),
      })
    );
    const data = await resp.json();
    if (!resp.ok || !data.ok) {
      showBubble("切换模型失败：" + (data.error || resp.status));
      setStatus("");
      return;
    }
    if (data.runtime) {
      state.config = { ...state.config, ...data.runtime };
    }
    const nextUrl = IS_WEB ? data.web_model_url : data.desktop_model_url;
    await loadModel(nextUrl);
    showBubble(`已切换模型：${target}`, 2200);
  } catch (err) {
    console.error("[live2d] 切换模型失败:", err);
    setStatus("");
    showBubble("切换模型失败（请确认 WebUI 后端已启动）");
  }
}

function refreshControlsUI() {
  const modelSel = document.getElementById("model-select");
  const exprSel = document.getElementById("expr-select");
  const motionSel = document.getElementById("motion-select");
  const gazeBtn = document.getElementById("toggle-gaze");
  const muteBtn = document.getElementById("toggle-mute");
  const suppressBtn = document.getElementById("toggle-suppress-media");
  const chatModeBtn = document.getElementById("toggle-chat-mode");
  const copilotChatBtn = document.getElementById("toggle-copilot-chat");
  const copilotProBtn = document.getElementById("toggle-copilot-proactive");

  if (modelSel) {
    const models = (state.config && state.config.available_models) || [];
    const cur = (state.config && state.config.current_model) || "";
    modelSel.innerHTML = "";
    for (const m of models) {
      const opt = document.createElement("option");
      opt.value = m.id;
      opt.textContent = "模型：" + m.name;
      if (m.name === cur || m.id === cur) opt.selected = true;
      modelSel.appendChild(opt);
    }
  }

  if (exprSel) {
    exprSel.innerHTML = "";
    const defOpt = document.createElement("option");
    defOpt.value = "";
    defOpt.textContent = "表情：默认待机";
    exprSel.appendChild(defOpt);
    for (const name of state.modelMeta.expressions || []) {
      const opt = document.createElement("option");
      opt.value = name;
      opt.textContent = "表情：" + name;
      if (state.stickyExpr === name) opt.selected = true;
      exprSel.appendChild(opt);
    }
  }

  if (motionSel) {
    motionSel.innerHTML = "";
    const placeholder = document.createElement("option");
    placeholder.value = "";
    placeholder.textContent = "动作：点击触发…";
    motionSel.appendChild(placeholder);
    for (const group of Object.keys(state.modelMeta.motions || {})) {
      const opt = document.createElement("option");
      opt.value = group;
      opt.textContent = "动作：" + group;
      motionSel.appendChild(opt);
    }
  }

  if (gazeBtn) {
    gazeBtn.classList.toggle("on", !!state.interaction.gaze_tracking);
    gazeBtn.textContent = state.interaction.gaze_tracking ? "👁 视线开" : "👁 视线关";
  }
  if (muteBtn) {
    muteBtn.classList.toggle("on", !state.muted);
    muteBtn.textContent = state.muted ? "🔇 已静音" : "🔊 语音开";
  }
  if (suppressBtn) {
    const sup = !!state.interaction.suppress_model_media;
    suppressBtn.classList.toggle("on", sup);
    suppressBtn.textContent = sup ? "🔇 屏蔽原模语音" : "🔊 保留原模语音";
  }
  if (chatModeBtn) {
    const isPriv = getChatMode() === "private";
    chatModeBtn.classList.toggle("on", isPriv);
    chatModeBtn.textContent = isPriv ? "💬 私聊模式（共享QQ私聊）" : "👥 群聊模式（支持纯指令）";
  }
  if (copilotChatBtn) {
    const on = !!state.interaction.copilot_chat;
    copilotChatBtn.classList.toggle("on", on);
    copilotChatBtn.textContent = on ? "🖥 副驾驶开" : "🖥 副驾驶关";
  }
  if (copilotProBtn) {
    const on = !!state.interaction.copilot_proactive;
    copilotProBtn.classList.toggle("on", on);
    copilotProBtn.textContent = on ? "🤖 主动看开" : "🤖 主动看关";
  }
  const volSlider = document.getElementById("volume-slider");
  const volLabel = document.getElementById("volume-label");
  const pct = Math.round(clamp(Number(state.volume), 0, 1) * 100);
  if (volSlider) volSlider.value = String(pct);
  if (volLabel) volLabel.textContent = `音量 ${pct}%`;
}

function setupControlsUI() {
  const toggleBtn = document.getElementById("ctl-toggle");
  const panel = document.getElementById("l2d-controls");
  const modelSel = document.getElementById("model-select");
  const exprSel = document.getElementById("expr-select");
  const motionSel = document.getElementById("motion-select");
  const gazeBtn = document.getElementById("toggle-gaze");
  const muteBtn = document.getElementById("toggle-mute");
  const suppressBtn = document.getElementById("toggle-suppress-media");
  const chatModeBtn = document.getElementById("toggle-chat-mode");
  const copilotChatBtn = document.getElementById("toggle-copilot-chat");
  const copilotProBtn = document.getElementById("toggle-copilot-proactive");

  if (toggleBtn && panel) {
    toggleBtn.addEventListener("click", () => {
      const open = panel.classList.toggle("open");
      toggleBtn.classList.toggle("active", open);
    });
  }
  if (modelSel) {
    modelSel.addEventListener("change", () => {
      if (modelSel.value) switchModel(modelSel.value);
    });
  }
  if (exprSel) {
    exprSel.addEventListener("change", () => {
      state.stickyExpr = exprSel.value;
      applyExpression(exprSel.value);
    });
  }
  if (motionSel) {
    motionSel.addEventListener("change", () => {
      if (motionSel.value) {
        playMotionWithMedia(motionSel.value);
        motionSel.value = "";
      }
    });
  }
  if (gazeBtn) {
    gazeBtn.addEventListener("click", () => {
      state.interaction.gaze_tracking = !state.interaction.gaze_tracking;
      if (!state.interaction.gaze_tracking) {
        const fc = state.model && state.model.internalModel && state.model.internalModel.focusController;
        if (fc && typeof fc.focus === "function") fc.focus(0, 0, false);
      }
      refreshControlsUI();
    });
  }
  if (muteBtn) {
    muteBtn.addEventListener("click", () => {
      state.muted = !state.muted;
      if (state.muted) stopCurrentAudio();
      applyAudioVolume(state.volume, false);
      refreshControlsUI();
    });
  }
  const volSlider = document.getElementById("volume-slider");
  if (volSlider) {
    volSlider.addEventListener("input", (e) => {
      const v = Number(e.target.value) / 100;
      if (state.muted && v > 0) state.muted = false;
      applyAudioVolume(v, false);
      refreshControlsUI();
    });
    volSlider.addEventListener("change", (e) => {
      applyAudioVolume(Number(e.target.value) / 100, true);
    });
  }
  if (suppressBtn) {
    suppressBtn.addEventListener("click", () => {
      state.interaction.suppress_model_media = !state.interaction.suppress_model_media;
      refreshControlsUI();
    });
  }
  if (chatModeBtn) {
    chatModeBtn.addEventListener("click", () => {
      state.interaction.chat_mode = getChatMode() === "private" ? "group" : "private";
      refreshControlsUI();
    });
  }
  if (copilotChatBtn) {
    copilotChatBtn.addEventListener("click", () => {
      state.interaction.copilot_chat = !state.interaction.copilot_chat;
      refreshControlsUI();
    });
  }
  if (copilotProBtn) {
    copilotProBtn.addEventListener("click", () => {
      state.interaction.copilot_proactive = !state.interaction.copilot_proactive;
      restartProactiveCopilotLoop();
      refreshControlsUI();
    });
  }

  if (!IS_WEB && typeof HOST.onMenuAction === "function") {
    HOST.onMenuAction((action) => {
      if (!action || !action.type) return;
      if (action.type === "toggle-gaze") {
        state.interaction.gaze_tracking = !state.interaction.gaze_tracking;
        refreshControlsUI();
      } else if (action.type === "toggle-mute") {
        state.muted = !state.muted;
        if (state.muted) stopCurrentAudio();
        applyAudioVolume(state.volume, false);
        refreshControlsUI();
      } else if (action.type === "toggle-toolbar") {
        setToolbarHidden(!state.toolbarHidden);
      } else if (action.type === "toggle-suppress-media") {
        state.interaction.suppress_model_media = !state.interaction.suppress_model_media;
        refreshControlsUI();
      } else if (action.type === "toggle-chat-mode") {
        state.interaction.chat_mode = getChatMode() === "private" ? "group" : "private";
        refreshControlsUI();
      } else if (action.type === "toggle-copilot-chat") {
        state.interaction.copilot_chat = !state.interaction.copilot_chat;
        refreshControlsUI();
      } else if (action.type === "toggle-copilot-proactive") {
        state.interaction.copilot_proactive = !state.interaction.copilot_proactive;
        restartProactiveCopilotLoop();
        refreshControlsUI();
      } else if (action.type === "copilot-observe-now") {
        triggerCopilotObserve(false);
      } else if (action.type === "toggle-controls" && panel) {
        const open = panel.classList.toggle("open");
        if (toggleBtn) toggleBtn.classList.toggle("active", open);
      } else if (action.type === "expression") {
        state.stickyExpr = action.name || "";
        applyExpression(state.stickyExpr);
        refreshControlsUI();
      } else if (action.type === "motion" && action.group) {
        playMotionWithMedia(action.group);
      } else if (action.type === "switch-model" && action.target) {
        switchModel(action.target);
      } else if (action.type === "reset-pose") {
        state.stickyExpr = "";
        applyExpression("");
        resetModelPose();
        startIdleIfAvailable();
        refreshControlsUI();
      }
    });
  }
}

// ---------- 桌面屏幕感知副驾驶 ----------

function triggerCopilotObserve(isProactive) {
  const ws = state.webuiWs;
  if (!ws || ws.readyState !== WebSocket.OPEN) {
    if (!isProactive) showBubble("未连接到对话后端(/api/ws)，无法发起观察。", 3000);
    return;
  }
  const promptText = isProactive
    ? "（看了一眼你现在正在操作的电脑屏幕）"
    : "看看我现在电脑屏幕上正在做什么，给我点反应或帮帮我";
  const payload = buildOutboundPayload(promptText, { copilot: true, proactive_copilot: !!isProactive });
  ws.send(JSON.stringify(payload));
  if (!isProactive) {
    showBubble("👀 正在看你的屏幕…", 3500);
  }
}

function restartProactiveCopilotLoop() {
  if (state.copilotTimer) {
    window.clearInterval(state.copilotTimer);
    state.copilotTimer = 0;
  }
  if (IS_WEB || !state.interaction.copilot_proactive) return;
  const intervalMs = Math.max(15000, Number(state.interaction.copilot_interval_sec || 45) * 1000);
  state.copilotTimer = window.setInterval(async () => {
    if (!state.interaction.copilot_proactive) return;
    try {
      const resp = await fetch(apiUrl("/live2dchat/copilot/check"), fetchOpts());
      if (!resp.ok) return;
      const data = await resp.json();
      if (data && data.changed) {
        triggerCopilotObserve(true);
      }
    } catch (e) { /* ignore */ }
  }, intervalMs);
}

// ---------- webui /api/ws（单连接防叠加 + 帧去重） ----------

let _wsGen = 0;
let _wsReconnectTimer = 0;
const _recentBotFrames = new Map();

function _isDuplicateBotFrame(m, segs) {
  const now = Date.now();
  for (const [k, ts] of _recentBotFrames.entries()) {
    if (now - ts > 5000) _recentBotFrames.delete(k);
  }
  const key = (m && m.echo ? `e:${m.echo}` : `s:${JSON.stringify(segs)}`);
  if (_recentBotFrames.has(key)) return true;
  _recentBotFrames.set(key, now);
  return false;
}

function connectWebui() {
  if (_wsReconnectTimer) {
    window.clearTimeout(_wsReconnectTimer);
    _wsReconnectTimer = 0;
  }
  if (state.webuiWs) {
    const old = state.webuiWs;
    state.webuiWs = null;
    old.onopen = null;
    old.onmessage = null;
    old.onclose = null;
    old.onerror = null;
    try { old.close(); } catch (e) { /* ignore */ }
  }
  const gen = ++_wsGen;

  let url;
  if (IS_WEB) {
    const proto = location.protocol === "https:" ? "wss" : "ws";
    url = `${proto}://${location.host}/api/ws`;
    const host = location.hostname;
    if (host !== "127.0.0.1" && host !== "localhost") {
      const m = document.cookie.match(/(?:^|;\s*)auth_token=([^;]+)/);
      if (m) url += "?auth_token=" + encodeURIComponent(m[1]);
    }
  } else {
    const w = state.config.webui || { host: "127.0.0.1", port: 5007 };
    url = `ws://${w.host || "127.0.0.1"}:${w.port || 5007}/api/ws`;
  }

  const connect = () => {
    if (gen !== _wsGen) return;
    const ws = new WebSocket(url);
    state.webuiWs = ws;
    ws.onopen = () => {
      if (gen !== _wsGen) { try { ws.close(); } catch (e) { /* ignore */ } return; }
      console.log("[live2d] 已连接对话后端", url);
    };
    ws.onmessage = (msg) => {
      if (gen !== _wsGen) return;
      let frame;
      try { frame = JSON.parse(msg.data); } catch (err) { return; }
      handleWebuiFrame(frame);
    };
    ws.onclose = () => {
      if (gen !== _wsGen) return;
      if (state.webuiWs === ws) state.webuiWs = null;
      _wsReconnectTimer = window.setTimeout(connect, 2000);
    };
    ws.onerror = () => {
      try { ws.close(); } catch (e) { /* ignore */ }
    };
  };
  connect();
}

function handleWebuiFrame(t) {
  if (!t || typeof t !== "object") return;
  if (t.action === "pong" || t.action === "ping") return;
  // 1. Live2D 实时动作/表情控制帧（来自 core_reply 工具调用）
  if (t.action === "live2d_control") {
    const p = t.params || {};
    if (p.reset_expression) {
      state.stickyExpr = "";
      applyExpression("");
    }
    if (p.expression) applyExpression(p.expression);
    if (p.motion) playMotion(p.motion);
    return;
  }
  // 2. 兼容直接下发的 OneBot Action 帧（t.action）与历史包裹帧（t.message）
  const m = t.action ? t : t.message;
  if (!m || Array.isArray(m) || typeof m !== "object") return;
  // 过滤 Telegram 与 Android 独立端的回包，避免桌面宠替其它端播报语音
  const src = String(m.adapter_source || t.adapter_source || "").toLowerCase();
  if (src === "telegram" || src === "android") return;
  const params = m.params || {};
  if (params.group_id !== undefined && params.group_id !== null && Number(params.group_id) !== 879886836) return;
  const segs = extractBotSegments(m);
  if (segs.length && !_isDuplicateBotFrame(m, segs)) renderBotSegments(segs);
}

function extractBotSegments(m) {
  const params = (m && m.params) || {};
  switch (m && m.action) {
    case "send_group_msg":
    case "send_private_msg":
      return Array.isArray(params.message) ? params.message : [];
    case "send_group_forward_msg":
    case "send_private_forward_msg": {
      const out = [];
      for (const node of params.messages || []) {
        const content = (node && node.data && node.data.content) || (node && node.content);
        if (Array.isArray(content)) out.push(...content);
        else if (typeof content === "string" && content.trim()) out.push({ type: "text", data: { text: content } });
      }
      return out;
    }
    case "upload_group_file":
    case "upload_private_file":
      return [{ type: "file", data: { file: params.file || params.url, name: params.name || params.file_name || "" } }];
    default:
      return [];
  }
}

function segmentsToBuckets(segments) {
  const texts = [];
  const images = [];
  const files = [];
  const labels = [];
  const looksLikePathOrUrl = (v) => /^(https?:\/\/|data:|base64:\/\/|file:\/\/|\/api\/)/i.test(v) || /[\\/]/.test(v);
  for (const seg of segments || []) {
    if (!seg || !seg.type) continue;
    const data = seg.data || {};
    switch (seg.type) {
      case "text":
        if (data.text) texts.push(String(data.text));
        break;
      case "image":
      case "mface": {
        const rawFile = String(data.file || "").trim();
        const rawUrl = String(data.url || "").trim();
        const preferUrl = seg.type === "mface" || (!looksLikePathOrUrl(rawFile) && looksLikePathOrUrl(rawUrl));
        const primaryRaw = preferUrl ? (rawUrl || rawFile) : (rawFile || rawUrl);
        const secondaryRaw = preferUrl ? rawFile : rawUrl;
        const primary = mediaUrl(primaryRaw);
        const secondary = secondaryRaw && secondaryRaw !== primaryRaw ? mediaUrl(secondaryRaw) : "";
        if (primary) {
          if (secondary && secondary !== primary) _imageFallbackMap.set(primary, secondary);
          images.push(primary);
        }
        break;
      }
      case "video":
        labels.push("🎬 视频");
        break;
      case "file": {
        const url = mediaUrl(data.file || data.url, data.name);
        if (url) files.push({ url, name: data.name || "" });
        break;
      }
      default:
        break;
    }
  }
  return { texts, images, files, labels };
}

function messageToHistoryItems(message) {
  const items = [];
  if (Array.isArray(message)) {
    const { texts, images, files } = segmentsToBuckets(message);
    for (const url of images) items.push({ role: "user", kind: "image", content: url });
    const joined = texts.join("\n");
    if (joined) items.push({ role: "user", kind: "text", content: joined });
    for (const f of files) items.push({ role: "user", kind: "file", content: f.url, url: f.url, name: f.name });
  } else if (message && typeof message === "object") {
    const { texts, images, files, labels } = segmentsToBuckets(extractBotSegments(message));
    for (const url of images) items.push({ role: "bot", kind: "image", content: url });
    for (const f of files) items.push({ role: "bot", kind: "file", content: f.url, url: f.url, name: f.name });
    const joined = texts.join("\n");
    if (joined) items.push({ role: "bot", kind: "text", content: joined });
    for (const lb of labels) items.push({ role: "bot", kind: "text", content: lb });
  }
  return items;
}

// 文本消息到达后立即弹出气泡并记入历史（绝不阻塞在 TTS / 情绪判定后）；
// 桌面端始终 100% 调用本地语音合成，不受 core_reply.tts.voice_reply_probability 影响。
async function renderBotSegments(segments) {
  const { texts, images, files, labels } = segmentsToBuckets(segments);

  for (const url of images) {
    addHistory("bot", "image", url);
  }
  for (const f of files) {
    if (!images.length && !texts.length) {
      showBotBurstMedia("📎 文件" + (f.name ? `：${f.name}` : "") + "（可在历史记录中点击保存）", []);
    }
    addHistory("bot", "file", f.url, { name: f.name });
  }

  const joined = texts.join("\n");
  if (joined || images.length) {
    showBotBurstMedia(joined, images);
  }
  if (joined) {
    addHistory("bot", "text", joined);

    const speakText = stripParenthetical(joined);
    let ttsPromise = Promise.resolve();
    if (speakText) {
      const myGen = _ttsGen;
      const respPromise = requestTTSStream(speakText);
      // 并发预取首包、顺序流式播放（边收边播 + 防止短句后发先至倒叙）
      ttsPromise = (_ttsOrderChain = _ttsOrderChain
        .catch(() => {})
        .then(async () => {
          const resp = await respPromise;
          if (resp && myGen === _ttsGen && !state.muted) await playTTSResponse(resp, myGen);
        })
        .catch((e) => {
          console.error("[live2d] TTS 合成失败:", e);
          setStatus("语音失败: " + (e && e.message ? e.message : e));
          window.setTimeout(() => setStatus(""), 4000);
        }));
    }

    const exprPromise = classifyEmotion(joined)
      .then((plan) => { if (plan) applyEmotionPlan(plan); })
      .catch(() => null);

    await Promise.all([ttsPromise, exprPromise]);
  }

  for (const label of labels) {
    showBotBurstMedia(label, []);
    addHistory("bot", "text", label);
  }
}

// ---------- 表情/动作全场景控制 ----------

function applyExpression(name) {
  if (!state.model) return;
  try {
    if (name) {
      if (!state.modelMeta.expressions.includes(name)) return;
      state.model.expression(name);
    } else {
      const em = state.model.internalModel
        && state.model.internalModel.motionManager
        && state.model.internalModel.motionManager.expressionManager;
      if (em && typeof em.resetExpression === "function") em.resetExpression();
    }
  } catch (e) { /* ignore */ }
}

function playMotion(group) {
  if (!group || !state.model) return;
  if (!state.modelMeta.motions || !state.modelMeta.motions[group]) return;
  try {
    const list = state.modelMeta.motions[group];
    const idx = Array.isArray(list) && list.length > 1 ? Math.floor(Math.random() * list.length) : 0;
    const priority = (PIXI.live2d.MotionPriority && PIXI.live2d.MotionPriority.NORMAL) || 2;
    state.model.motion(group, idx, priority);
  } catch (e) { /* ignore */ }
}

function pickAvailableMotion(candidates) {
  const motions = state.modelMeta.motions || {};
  for (const name of candidates) {
    if (name && Array.isArray(motions[name]) && motions[name].length) return name;
  }
  return "";
}

function pickAvailableExpression(candidates) {
  const exprs = state.modelMeta.expressions || [];
  for (const name of candidates) {
    if (name && exprs.includes(name)) return name;
  }
  return "";
}

function keywordClassify(text) {
  const t = String(text || "");
  const has = (re) => re.test(t);
  let emotion = "";
  let scene = "";
  let motion = "";
  let expression = "";

  if (has(/(你好|您好|早上好|早安|中午好|下午好|晚上好|在吗|在不在|嗨|哈喽|hello|hi)/i)) scene = "greeting";
  else if (has(/(再见|拜拜|晚安|下次见|回头见|bye|goodbye)/i)) scene = "farewell";

  if (has(/(呜呜|哭|泪流|想哭|伤心欲绝|哽咽)/)) emotion = "cry";
  else if (has(/(难过|委屈|失落|遗憾|抱歉|对不起|可惜|心疼)/)) emotion = "sad";
  else if (has(/(生气|讨厌|可恶|烦死|气死|哼!|怒)/)) emotion = "angry";
  else if (has(/(尴尬|无语|无言|裂开|社死)/)) emotion = "awkward";
  else if (has(/(困惑|疑惑|不懂|懵|啊\?|什么意思|为什么|怎么会|歪头|研究|看看)/)) emotion = "confused";
  else if (has(/(喜欢你|爱你|么么|抱抱|亲亲|宝贝|想你|永远|戒指|求婚|结婚)/)) emotion = "love";
  else if (has(/(害羞|脸红|不好意思|羞|亲密)/)) emotion = "shy";
  else if (has(/(哇|居然|竟然|不会吧|天哪|震惊|惊讶)/)) emotion = "surprised";
  else if (has(/(嘿嘿|哼哼|得意|不过如此|小意思|略略)/)) emotion = "smug";
  else if (has(/(嘻嘻|调皮|逗你|开玩笑|吐舌|皮一下|戳)/)) emotion = "playful";
  else if (has(/(太棒了|耶|好开心|开心|高兴|哈哈|嘿|爽|赞|摸头|乖)/)) emotion = "happy";
  else if (scene === "greeting") emotion = "happy";

  // 根据当前模型实际存在的动作/表情做场景匹配
  if (has(/(摸头|乖|安慰|辛苦|夸)/)) motion = pickAvailableMotion(["摸头", "wave"]);
  else if (has(/(牵手|握手|早安|你好|挥手|再见|拜拜)/)) motion = pickAvailableMotion(["左手", "wave", "右手"]);
  else if (has(/(歪头|思考|看看|怎么|疑惑|确认)/)) motion = pickAvailableMotion(["右手", "摸头"]);
  else if (has(/(心|胸|喜欢|爱|永远|宝石)/)) motion = pickAvailableMotion(["胸", "左手"]);
  else if (has(/(裙|腿|站|走|调皮|戳)/)) motion = pickAvailableMotion(["摸腿", "摸腿2"]);

  if (has(/(戒指|永恒|结婚|婚纱)/)) expression = pickAvailableExpression(["戒指"]);

  return { emotion, scene, motion, expression };
}

async function classifyEmotion(text) {
  const cfg = state.config.expression || {};
  if (cfg.enable === false) return null;
  const emotions = cfg.emotions || {};
  const scenes = cfg.scenes || {};
  const emotionKeys = Object.keys(emotions);
  const availMotions = Object.keys(state.modelMeta.motions || {}).filter((m) => m !== "Idle");
  const availExprs = state.modelMeta.expressions || [];
  if (!emotionKeys.length && !availMotions.length && !availExprs.length) return null;
  const t = (text || "").trim();
  if (!t) return null;

  let result = null;
  if (cfg.llm || cfg.base_url) {
    try {
      const raw = await fastLLM(
        cfg,
        buildEmotionPrompt(t, emotionKeys, Object.keys(scenes), availExprs, availMotions)
      );
      result = parseEmotionJson(raw, emotionKeys, Object.keys(scenes), availExprs, availMotions);
    } catch (e) { /* fallback */ }
  }
  if (!result || (!result.emotion && !result.scene && !result.motion && !result.expression)) {
    result = keywordClassify(t);
  }
  return result;
}

function applyEmotionPlan(plan) {
  const cfg = state.config.expression || {};
  const emotions = cfg.emotions || {};
  const scenes = cfg.scenes || {};
  const { emotion, scene, motion, expression } = plan || {};

  // 优先执行模型真实可用的场景动作，其次走 config 场景/情绪映射
  const chosenMotion =
    (motion && state.modelMeta.motions[motion] && motion) ||
    (scene && scenes[scene] && scenes[scene].motion && state.modelMeta.motions[scenes[scene].motion] && scenes[scene].motion) ||
    "";
  if (chosenMotion) playMotion(chosenMotion);

  if (expression && state.modelMeta.expressions.includes(expression)) {
    if (!state.stickyExpr) applyExpression(expression);
    scheduleExpressionReset();
  }

  if (emotion && emotion !== state.lastEmotion) {
    state.lastEmotion = emotion;
    const map = emotions[emotion] || {};
    if (!expression && !state.stickyExpr && map.expression) applyExpression(map.expression);
    if (!chosenMotion && map.motion) playMotion(map.motion);
    scheduleExpressionReset();
  }
}

function scheduleExpressionReset() {
  const cfg = state.config.expression || {};
  const delay = Number.isFinite(cfg.reset_delay_ms) ? cfg.reset_delay_ms : 6000;
  if (delay <= 0) return;
  if (state.expressionResetTimer) window.clearTimeout(state.expressionResetTimer);
  state.expressionResetTimer = window.setTimeout(() => {
    if (!state.stickyExpr) applyExpression("");
    state.lastEmotion = null;
  }, delay);
}

function buildEmotionPrompt(text, emotionKeys, sceneKeys, availExprs, availMotions) {
  return [
    "你是 Live2D 角色动作与情绪导演。阅读下面这句【角色台词】，从当前模型的可用列表里为角色挑出最贴合场景的情绪、动作与表情。",
    '只输出一行 JSON：{"emotion":"<情绪>","scene":"<场景或空>","expression":"<可用表情或空>","motion":"<可用动作或空>"}',
    "emotion 可选：" + (emotionKeys.length ? emotionKeys.join(", ") : "neutral"),
    "scene 可选：" + (sceneKeys.length ? sceneKeys.join(", ") + ', ""' : '""'),
    "当前模型可用 expression（仅可从中精确选一个或留空）：" + (availExprs.length ? availExprs.join(", ") : "无"),
    "当前模型可用 motion（仅可从中精确选一个或留空）：" + (availMotions.length ? availMotions.join(", ") : "无"),
    "【角色台词】" + text,
  ].join("\n");
}

function parseEmotionJson(raw, emotionKeys, sceneKeys, availExprs, availMotions) {
  const m = String(raw || "").match(/\{[^{}]*\}/);
  if (!m) return { emotion: "", scene: "", expression: "", motion: "" };
  let obj;
  try { obj = JSON.parse(m[0]); } catch (e) { return { emotion: "", scene: "", expression: "", motion: "" }; }
  let emotion = String(obj.emotion || "").trim().toLowerCase();
  let scene = String(obj.scene || "").trim().toLowerCase();
  let expression = String(obj.expression || "").trim();
  let motion = String(obj.motion || "").trim();
  if (emotionKeys.indexOf(emotion) < 0) emotion = "";
  if (sceneKeys.indexOf(scene) < 0) scene = "";
  if (availExprs.indexOf(expression) < 0) expression = "";
  if (availMotions.indexOf(motion) < 0) motion = "";
  return { emotion, scene, expression, motion };
}

async function fastLLM(_cfg, prompt) {
  const controller = new AbortController();
  const timer = window.setTimeout(() => controller.abort(), 15000);
  try {
    const resp = await fetch(
      apiUrl("/live2dchat/llm"),
      fetchOpts({
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ prompt }),
        signal: controller.signal,
      })
    );
    if (!resp.ok) return null;
    const data = await resp.json();
    return data && data.choices && data.choices[0] && data.choices[0].message && data.choices[0].message.content;
  } catch (e) {
    return null;
  } finally {
    window.clearTimeout(timer);
  }
}

// ---------- 聊天输入条 ----------

function setupChatUI() {
  const input = document.getElementById("chat-input");
  const sendBtn = document.getElementById("chat-send");
  const observeBtn = document.getElementById("copilot-observe");

  const sendChat = () => {
    const text = (input.value || "").trim();
    if (!text) return;
    const ws = state.webuiWs;
    if (!ws || ws.readyState !== WebSocket.OPEN) {
      showBubble("未连接到对话后端(/api/ws)，无法发送。");
      return;
    }
    const useCopilot = !IS_WEB && !!state.interaction.copilot_chat;
    const payload = buildOutboundPayload(text, { copilot: useCopilot });
    ws.send(JSON.stringify(payload));
    clearBubbleBurst();
    addHistory("user", "text", text);
    input.value = "";
  };

  sendBtn.addEventListener("click", sendChat);
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      sendChat();
    }
  });
  if (observeBtn) {
    observeBtn.addEventListener("click", () => triggerCopilotObserve(false));
  }

  const panel = document.getElementById("history-panel");
  document.getElementById("history-toggle").addEventListener("click", () => {
    panel.classList.toggle("open");
    if (panel.classList.contains("open")) renderHistory();
  });
  document.getElementById("history-close").addEventListener("click", () => panel.classList.remove("open"));
  document.getElementById("history-clear").addEventListener("click", () => {
    state.history = [];
    saveHistory();
    renderHistory();
  });
  const hideBarBtn = document.getElementById("hide-bar-btn");
  if (hideBarBtn) hideBarBtn.addEventListener("click", () => setToolbarHidden(true));
  const restoreBarBtn = document.getElementById("bar-restore-btn");
  if (restoreBarBtn) restoreBarBtn.addEventListener("click", () => setToolbarHidden(false));
  const minBtn = document.getElementById("min-btn");
  if (minBtn) {
    if (IS_WEB) minBtn.style.display = "none";
    else minBtn.addEventListener("click", () => { if (typeof HOST.minimizeWindow === "function") HOST.minimizeWindow(); });
  }
}

// ---------- 历史对话 ----------

const HISTORY_KEY = "live2d_history";
const HISTORY_MAX = 300;

async function loadHistory() {
  if (IS_WEB) {
    try {
      const resp = await fetch("/api/chat/get_history?start=0&end=" + (HISTORY_MAX - 1), { credentials: "include" });
      const data = await resp.json();
      const rows = (data && data.data) || [];
      const items = [];
      for (const row of rows.slice().reverse()) {
        let rec;
        try { rec = JSON.parse(row[0]); } catch (e) { continue; }
        for (const it of messageToHistoryItems(rec.message)) {
          it.ts = rec.message_id || 0;
          items.push(it);
        }
      }
      state.history = items.slice(-HISTORY_MAX);
    } catch (e) {
      state.history = [];
    }
    return;
  }
  try {
    state.history = JSON.parse(window.localStorage.getItem(HISTORY_KEY) || "[]");
  } catch (e) {
    state.history = [];
  }
}

function saveHistory() {
  if (IS_WEB) return;
  try {
    // 跳过巨型内联 data: base64 图片持久化，避免膨胀 localStorage 与渲染器内存
    const compact = state.history
      .slice(-HISTORY_MAX)
      .filter((it) => !(it && typeof it.content === "string" && it.content.startsWith("data:image/") && it.content.length > 32768));
    window.localStorage.setItem(HISTORY_KEY, JSON.stringify(compact));
  } catch (e) { /* ignore */ }
}

function addHistory(role, kind, content, extra) {
  if (!state.history) state.history = [];
  state.history.push({ role, kind, content, ts: Date.now(), ...(extra || {}) });
  if (state.history.length > HISTORY_MAX) state.history = state.history.slice(-HISTORY_MAX);
  saveHistory();
  const panel = document.getElementById("history-panel");
  if (panel && panel.classList.contains("open")) renderHistory();
}

async function downloadUrl(url, suggestedName) {
  if (!url) return;
  try {
    const resp = await fetch(url, fetchOpts());
    if (!resp.ok) throw new Error("HTTP " + resp.status);
    const ctype = (resp.headers.get("content-type") || "").toLowerCase();
    if (ctype.includes("application/json")) {
      let msg = "下载失败";
      try { const j = await resp.json(); msg = j.error || msg; } catch (e) { /* ignore */ }
      throw new Error(msg);
    }
    const buf = await resp.arrayBuffer();
    let name = suggestedName;
    if (!name) {
      const clean = String(url).split(/[?#]/)[0];
      name = decodeURIComponent(clean.split("/").pop() || "") || "download";
    }
    if (window.desktop && typeof window.desktop.saveFile === "function") {
      await window.desktop.saveFile(name, new Uint8Array(buf));
    } else {
      const blobUrl = URL.createObjectURL(new Blob([buf]));
      const a = document.createElement("a");
      a.href = blobUrl;
      a.download = name;
      document.body.appendChild(a);
      a.click();
      a.remove();
      window.setTimeout(() => URL.revokeObjectURL(blobUrl), 5000);
    }
  } catch (err) {
    showBubble("保存失败：" + (err && err.message ? err.message : err));
  }
}

function renderHistory() {
  const log = document.getElementById("history-log");
  if (!log) return;
  while (_historyBlobUrls.length) {
    try { URL.revokeObjectURL(_historyBlobUrls.pop()); } catch (e) { /* ignore */ }
  }
  log.innerHTML = "";
  for (const item of state.history || []) {
    const line = document.createElement("div");
    line.className = `h-line ${item.role === "user" ? "h-user" : "h-bot"}`;
    if (item.kind === "image") {
      const img = document.createElement("img");
      attachImageWithFallback(img, item.content, null, _historyBlobUrls);
      img.style.cursor = "pointer";
      img.title = "点击保存图片";
      img.addEventListener("click", () => downloadUrl(item.content, item.name));
      line.appendChild(img);
    } else if (item.kind === "file") {
      line.textContent = "📎 " + (item.name || "文件");
      line.style.cursor = "pointer";
      line.title = "点击保存文件";
      line.addEventListener("click", () => downloadUrl(item.url || item.content, item.name));
    } else {
      line.textContent = item.content;
    }
    log.appendChild(line);
  }
  log.scrollTop = log.scrollHeight;
}

// ---------- 像素级鼠标穿透 ----------

const _pixelPatch = new Uint8Array(5 * 5 * 4);

function isOpaqueModelPixel(clientX, clientY) {
  if (!state.model || !state.app || !state.app.renderer) return false;
  try {
    const b = state.model.getBounds();
    const pad = 4;
    if (
      clientX < b.x - pad || clientX > b.x + b.width + pad ||
      clientY < b.y - pad || clientY > b.y + b.height + pad
    ) {
      return false;
    }
    const gl = state.app.renderer.gl;
    if (!gl || !gl.drawingBufferWidth || !gl.drawingBufferHeight) return true;
    const scaleX = gl.drawingBufferWidth / Math.max(1, window.innerWidth);
    const scaleY = gl.drawingBufferHeight / Math.max(1, window.innerHeight);
    const cx = Math.round(clientX * scaleX);
    const cy = Math.round(gl.drawingBufferHeight - 1 - clientY * scaleY);
    const rx = clamp(cx - 2, 0, Math.max(0, gl.drawingBufferWidth - 5));
    const ry = clamp(cy - 2, 0, Math.max(0, gl.drawingBufferHeight - 5));
    const rw = Math.min(5, gl.drawingBufferWidth - rx);
    const rh = Math.min(5, gl.drawingBufferHeight - ry);
    if (rw <= 0 || rh <= 0) return false;
    gl.readPixels(rx, ry, rw, rh, gl.RGBA, gl.UNSIGNED_BYTE, _pixelPatch);
    const count = rw * rh;
    for (let i = 0; i < count; i += 1) {
      if (_pixelPatch[i * 4 + 3] > 8) return true;
    }
    return false;
  } catch (e) {
    return true;
  }
}

function isInteractiveAt(clientX, clientY) {
  if (state.dragging) return true;
  const el = document.elementFromPoint(clientX, clientY);
  if (el && el.closest && el.closest("#chat-bar, #bar-restore-btn, #history-panel, #l2d-controls, #ctl-toggle")) return true;
  return isOpaqueModelPixel(clientX, clientY);
}

let _lastMouseThroughAt = 0;
function updateMouseThrough(clientX, clientY) {
  const now = performance.now();
  if (now - _lastMouseThroughAt < 45) return;
  _lastMouseThroughAt = now;
  const interactive = isInteractiveAt(clientX, clientY);
  const ignore = !interactive;
  if (ignore !== state.ignoringMouse) {
    state.ignoringMouse = ignore;
    window.desktop.setIgnoreMouse(ignore);
  }
}

// ---------- 启动 ----------

async function boot() {
  state.config = await window.desktop.getConfig();
  state.scale = (state.config.window && state.config.window.scale) || 0.22;
  if (state.config.interaction && typeof state.config.interaction === "object") {
    state.interaction = { ...state.interaction, ...state.config.interaction };
  }
  if (Array.isArray(state.config.lip_sync_parameter_ids) && state.config.lip_sync_parameter_ids.length) {
    state.lipSyncIds = state.config.lip_sync_parameter_ids;
  }
  try {
    const savedVol = window.localStorage.getItem(VOLUME_KEY);
    if (savedVol !== null && Number.isFinite(Number(savedVol))) {
      state.volume = clamp(Number(savedVol), 0, 1);
    }
  } catch (e) { /* ignore */ }

  state.lastSize = { w: window.innerWidth, h: window.innerHeight };
  state.app = new PIXI.Application({
    view: canvas,
    backgroundAlpha: 0,
    antialias: true,
    preserveDrawingBuffer: true,
    width: window.innerWidth,
    height: window.innerHeight,
    autoDensity: true,
    resolution: window.devicePixelRatio || 1,
  });

  state.app.ticker.add(() => {
    if (state.model) {
      try { state.model.update(state.app.ticker.deltaMS); } catch (e) { /* ignore */ }
    }
    positionBubble();
  });

  if (typeof HOST.onVisibilityChange === "function") {
    HOST.onVisibilityChange((visible) => {
      if (!state.app || !state.app.ticker) return;
      if (visible) state.app.ticker.start();
      else state.app.ticker.stop();
    });
  }

  await loadHistory();
  bindGlobalInteractions();
  setupChatUI();
  setupControlsUI();

  const hp = document.getElementById("history-panel");
  if (IS_WEB) {
    if (hp && window.innerWidth >= 768) hp.classList.add("open");
    bindWebTouchAndZoom();
  }
  if (hp && hp.classList.contains("open")) renderHistory();
  window.addEventListener("resize", resizeApp);

  await loadModel(state.config.model_url);
  connectWebui();
  restartProactiveCopilotLoop();
}

boot().catch((err) => {
  console.error("[live2d] 启动失败:", err);
  setStatus(`启动失败：${err && err.message ? err.message : err}`);
});
