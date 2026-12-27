'use strict'
// Only launched inside a fresh, networkless browser namespace. No Hestia IPC or profile.
const { app, BrowserWindow, session } = require('electron')
app.enableSandbox()
app.commandLine.appendSwitch('disable-background-networking')
app.commandLine.appendSwitch('disable-sync')
app.commandLine.appendSwitch('disable-component-update')
let win
app.whenReady().then(() => {
  const partition = session.defaultSession
  partition.setPermissionCheckHandler(() => false)
  partition.setPermissionRequestHandler((_wc, _type, reply) => reply(false))
  partition.setDevicePermissionHandler(() => false)
  partition.on('will-download', (event) => event.preventDefault())
  win = new BrowserWindow({
    show: false,
    width: 1280,
    height: 1000,
    webPreferences: {
      contextIsolation: true,
      sandbox: true,
      nodeIntegration: false,
      nodeIntegrationInSubFrames: false,
      webSecurity: true,
      webviewTag: false,
      spellcheck: false,
      disableDialogs: true,
      navigateOnDragDrop: false,
      webgl: false,
      javascript: false,
      images: false,
    },
  })
  win.setMenu(null)
  const contents = win.webContents
  contents.setWindowOpenHandler(() => ({ action: 'deny' }))
  for (const event of ['will-navigate', 'will-redirect', 'will-attach-webview', 'will-frame-navigate'])
    contents.on(event, (e) => e.preventDefault())
  win.loadURL('about:blank')
})
app.on('window-all-closed', () => app.quit())
