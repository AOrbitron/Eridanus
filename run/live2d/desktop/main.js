// Electron 主进程：创建透明、无边框、置顶的桌宠窗口
const { app, BrowserWindow, ipcMain, screen, dialog, Menu } = require("electron");
const fs = require("fs");
const path = require("path");

// 允许无用户手势自动播放 Web Audio（避免主动消息或刚启动时 AudioContext 处于 suspended 静音状态）
app.commandLine.appendSwitch("autoplay-policy", "no-user-gesture-required");

function readRuntimeConfig() {
  const defaults = {
    model_url: null,
    webui: { host: "127.0.0.1", port: 5007 },
    chat: { enable: true },
    interaction: {
      gaze_tracking: true,
      auto_idle: true,
      hit_areas: true,
      motion_sound: true,
      suppress_model_media: true,
      key_triggers: true,
      copilot_chat: true,
      copilot_proactive: false,
      copilot_interval_sec: 45,
    },
    window: {
      width: 520,
      height: 680,
      scale: 0.22,
      always_on_top: true,
      x: null,
      y: null,
    },
  };
  try {
    const raw = fs.readFileSync(path.join(__dirname, "runtime_config.json"), "utf-8");
    const parsed = JSON.parse(raw);
    return {
      ...defaults,
      ...parsed,
      webui: { ...defaults.webui, ...(parsed.webui || {}) },
      chat: { ...defaults.chat, ...(parsed.chat || {}) },
      interaction: { ...defaults.interaction, ...(parsed.interaction || {}) },
      window: { ...defaults.window, ...(parsed.window || {}) },
    };
  } catch (err) {
    console.warn("[live2d] runtime_config.json 读取失败，使用默认配置:", err.message);
    return defaults;
  }
}

let mainWindow = null;
const runtimeConfig = readRuntimeConfig();
let targetSize = { width: runtimeConfig.window.width, height: runtimeConfig.window.height };
let isProgrammaticResize = false;

const gotSingleLock = app.requestSingleInstanceLock();
if (!gotSingleLock) {
  app.quit();
}

function createWindow() {
  const win = runtimeConfig.window;
  const display = screen.getPrimaryDisplay();
  const work = display.workAreaSize;

  const posX = Number.isFinite(win.x) ? win.x : Math.max(0, work.width - win.width - 24);
  const posY = Number.isFinite(win.y) ? win.y : Math.max(0, work.height - win.height - 24);

  mainWindow = new BrowserWindow({
    width: win.width,
    height: win.height,
    x: posX,
    y: posY,
    frame: false,
    transparent: true,
    resizable: false,
    skipTaskbar: false,
    alwaysOnTop: Boolean(win.always_on_top),
    hasShadow: false,
    fullscreenable: false,
    maximizable: false,
    minimizable: true,
    webPreferences: {
      preload: path.join(__dirname, "preload.js"),
      contextIsolation: true,
      nodeIntegration: false,
      backgroundThrottling: false,
      webSecurity: false,
    },
  });

  if (win.always_on_top) {
    mainWindow.setAlwaysOnTop(true, "screen-saver");
  }

  mainWindow.setIgnoreMouseEvents(true, { forward: true });
  mainWindow.loadFile(path.join(__dirname, "index.html"));

  mainWindow.on("resize", () => {
    if (!mainWindow || isProgrammaticResize) return;
    const [w, h] = mainWindow.getSize();
    if (Math.abs(w - targetSize.width) > 2 || Math.abs(h - targetSize.height) > 2) {
      mainWindow.setSize(targetSize.width, targetSize.height);
    }
  });

  const sendVisibility = (visible) => {
    if (mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.webContents.send("live2d:visibility", Boolean(visible));
    }
  };
  mainWindow.on("minimize", () => sendVisibility(false));
  mainWindow.on("hide", () => sendVisibility(false));
  mainWindow.on("restore", () => sendVisibility(true));
  mainWindow.on("show", () => sendVisibility(true));

  mainWindow.on("closed", () => {
    mainWindow = null;
  });
}

ipcMain.handle("live2d:get-config", () => runtimeConfig);

ipcMain.on("live2d:move-by", (_event, dx, dy) => {
  if (!mainWindow) return;
  const b = mainWindow.getBounds();
  mainWindow.setBounds({
    x: Math.round(b.x + dx),
    y: Math.round(b.y + dy),
    width: targetSize.width,
    height: targetSize.height,
  });
});

// 随模型缩放同步调整透明窗口大小（以水平中心与底部为锚点，防止放大偏斜与聊天栏抖动）
ipcMain.on("live2d:resize-window", (_event, reqW, reqH) => {
  if (!mainWindow) return;
  const b = mainWindow.getBounds();
  const display = screen.getDisplayMatching(b);
  const wa = display.workArea;
  const newW = Math.min(wa.width, Math.max(520, Math.round(reqW || targetSize.width)));
  const newH = Math.min(wa.height, Math.max(680, Math.round(reqH || targetSize.height)));
  if (Math.abs(newW - targetSize.width) <= 12 && Math.abs(newH - targetSize.height) <= 12) return;

  const centerX = b.x + b.width / 2;
  const bottom = b.y + b.height;
  const newX = Math.max(wa.x, Math.min(wa.x + wa.width - newW, Math.round(centerX - newW / 2)));
  const newY = Math.max(wa.y, Math.min(wa.y + wa.height - newH, bottom - newH));

  targetSize = { width: newW, height: newH };
  isProgrammaticResize = true;
  try {
    mainWindow.setBounds({ x: newX, y: newY, width: newW, height: newH });
  } finally {
    setTimeout(() => { isProgrammaticResize = false; }, 120);
  }
});

ipcMain.on("live2d:set-ignore", (_event, ignore) => {
  if (!mainWindow) return;
  mainWindow.setIgnoreMouseEvents(Boolean(ignore), { forward: true });
});

ipcMain.on("live2d:minimize", () => {
  if (mainWindow) mainWindow.minimize();
});

ipcMain.on("live2d:quit", () => {
  app.quit();
});

ipcMain.handle("live2d:save-bytes", async (_event, name, bytes) => {
  try {
    const { canceled, filePath } = await dialog.showSaveDialog(mainWindow, {
      defaultPath: name || "download",
    });
    if (canceled || !filePath) return { ok: false };
    fs.writeFileSync(filePath, Buffer.from(bytes));
    return { ok: true, path: filePath };
  } catch (err) {
    console.error("[live2d] 保存文件失败:", err);
    return { ok: false, error: err && err.message ? err.message : String(err) };
  }
});

ipcMain.on("live2d:context-menu", (_event, menuState) => {
  if (!mainWindow) return;
  const st = menuState || {};
  const models = Array.isArray(st.models) ? st.models : [];
  const exprs = Array.isArray(st.expressions) ? st.expressions : [];
  const motions = Array.isArray(st.motions) ? st.motions : [];
  const sendAction = (action) => {
    if (mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.webContents.send("live2d:menu-action", action);
    }
  };

  const template = [
    {
      label: st.gaze ? "✓ 视线跟随（开启）" : "视线跟随（关闭）",
      click: () => sendAction({ type: "toggle-gaze" }),
    },
    {
      label: st.muted ? "静音中（点击恢复语音）" : "✓ 语音播放（开启）",
      click: () => sendAction({ type: "toggle-mute" }),
    },
    {
      label: st.suppressMedia ? "✓ 屏蔽原模型语音/台词" : "屏蔽原模型语音/台词（已关闭）",
      click: () => sendAction({ type: "toggle-suppress-media" }),
    },
    {
      label: st.chatMode === "group" ? "对话模式：群聊（点击切回私聊）" : "✓ 对话模式：私聊（共享QQ私聊）",
      click: () => sendAction({ type: "toggle-chat-mode" }),
    },
    {
      label: st.copilotChat ? "✓ 屏幕副驾驶（聊天看屏幕）" : "屏幕副驾驶（已关闭）",
      click: () => sendAction({ type: "toggle-copilot-chat" }),
    },
    {
      label: st.copilotProactive ? "✓ 主动观察屏幕" : "主动观察屏幕（已关闭）",
      click: () => sendAction({ type: "toggle-copilot-proactive" }),
    },
    {
      label: "👀 立即看一眼屏幕",
      click: () => sendAction({ type: "copilot-observe-now" }),
    },
    {
      label: "切换控制面板",
      click: () => sendAction({ type: "toggle-controls" }),
    },
    {
      label: st.toolbarHidden ? "🔧 显示底部工具栏" : "🔧 隐藏底部工具栏",
      click: () => sendAction({ type: "toggle-toolbar" }),
    },
    { type: "separator" },
  ];

  if (exprs.length) {
    template.push({
      label: "表情切换",
      submenu: [
        { label: "恢复默认", click: () => sendAction({ type: "expression", name: "" }) },
        { type: "separator" },
        ...exprs.map((name) => ({
          label: (st.stickyExpr === name ? "✓ " : "") + name,
          click: () => sendAction({ type: "expression", name }),
        })),
      ],
    });
  }

  if (motions.length) {
    template.push({
      label: "动作触发",
      submenu: motions.map((group) => ({
        label: group,
        click: () => sendAction({ type: "motion", group }),
      })),
    });
  }

  if (models.length) {
    template.push({
      label: "切换模型",
      submenu: models.map((m) => ({
        label: (st.currentModel === m.name ? "✓ " : "") + m.name,
        click: () => sendAction({ type: "switch-model", target: m.id }),
      })),
    });
  }

  template.push(
    { type: "separator" },
    { label: "重置姿态", click: () => sendAction({ type: "reset-pose" }) },
    { label: "最小化隐藏", click: () => { if (mainWindow) mainWindow.minimize(); } },
    { label: "关闭桌宠", click: () => app.quit() }
  );

  Menu.buildFromTemplate(template).popup({ window: mainWindow });
});

app.on("second-instance", () => {
  if (mainWindow) {
    if (mainWindow.isMinimized()) mainWindow.restore();
    mainWindow.focus();
  }
});

app.whenReady().then(createWindow);

app.on("window-all-closed", () => {
  app.quit();
});
