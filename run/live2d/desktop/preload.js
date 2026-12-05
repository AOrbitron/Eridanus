// 预加载脚本：通过 contextBridge 安全暴露受限能力给渲染层
const { contextBridge, ipcRenderer } = require("electron");

contextBridge.exposeInMainWorld("desktop", {
  getConfig: () => ipcRenderer.invoke("live2d:get-config"),
  moveBy: (dx, dy) => ipcRenderer.send("live2d:move-by", dx, dy),
  resizeWindow: (width, height) => ipcRenderer.send("live2d:resize-window", width, height),
  setIgnoreMouse: (ignore) => ipcRenderer.send("live2d:set-ignore", ignore),
  minimizeWindow: () => ipcRenderer.send("live2d:minimize"),
  quit: () => ipcRenderer.send("live2d:quit"),
  saveFile: (name, bytes) => ipcRenderer.invoke("live2d:save-bytes", name, bytes),
  showContextMenu: (menuState) => ipcRenderer.send("live2d:context-menu", menuState || {}),
  onMenuAction: (cb) => {
    if (typeof cb !== "function") return;
    ipcRenderer.on("live2d:menu-action", (_ev, action) => cb(action));
  },
  onVisibilityChange: (cb) => {
    if (typeof cb !== "function") return;
    ipcRenderer.on("live2d:visibility", (_ev, visible) => cb(Boolean(visible)));
  },
});
