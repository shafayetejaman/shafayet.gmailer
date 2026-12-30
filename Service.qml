import QtQuick
import Quickshell
import Quickshell.Io
import qs.Commons as Commons
import "GmailerModel.js" as Model

Item {
  id: root

  property var shell: null
  property bool opened: false

  // Config/state exposed to panel
  property var accounts: []
  property int totalUnread: 0
  property string totalUnreadText: "0"
  property bool hasMoreUnread: false
  property string statusMessage: ""
  property bool helperReady: false
  property string selectedAccount: ""
  property bool soundEnabled: true
  property bool voiceEnabled: false
  property bool notifyOnStartupUnread: true
  readonly property int defaultPreviewFontSize: 15
  property int previewFontSize: root.defaultPreviewFontSize
  readonly property int defaultUiFontSize: 15
  property int uiFontSize: root.defaultUiFontSize

  readonly property string pluginDir: Qt.resolvedUrl(".").toString().replace("file://", "")
  readonly property string helperPath: pluginDir + "/gmailer.py"
  readonly property string settingsDir: (Quickshell.env("HOME") || "") + "/.local/state/omarchy/gmailer"
  readonly property string settingsPath: settingsDir + "/plugin-settings.json"

  property bool _settingsLoaded: false
  property var _seenNotificationKeys: ({})
  property bool _suppressNotificationsUntilState: true

  signal newMail(var payload)
  signal openUrl(string url)

  function open(payloadJson) {
    root.opened = true
  }
  function close() { root.opened = false }
  function toggle() { root.opened = !root.opened }

  function accountEmails() {
    var out = []
    for (var i = 0; i < accounts.length; i++) {
      if (accounts[i] && accounts[i].email) out.push(accounts[i].email)
    }
    return out
  }

  function accountByEmail(email) {
    for (var i = 0; i < accounts.length; i++) {
      if (accounts[i] && accounts[i].email === email) return accounts[i]
    }
    return null
  }

  function messagesForAccount(email) {
    var acct = accountByEmail(email)
    return (acct && acct.messages) ? acct.messages : []
  }

  function allMessages() {
    var out = []
    for (var i = 0; i < accounts.length; i++) {
      var a = accounts[i] || {}
      var msgs = a.messages || []
      for (var j = 0; j < msgs.length; j++) {
        var m = msgs[j]
        out.push({
          account: a.email || "",
          accountStatus: a.status || "",
          accountError: a.error || "",
          id: m.id || "",
          threadId: m.threadId || "",
          from: m.from || "",
          subject: m.subject || "",
          snippet: m.snippet || "",
          date: m.date || "",
          internalDate: m.internalDate || ""
        })
      }
    }
    out.sort(function(a, b) { return Number(b.internalDate || 0) - Number(a.internalDate || 0) })
    return out
  }

  function ensureSelectedAccount() {
    var emails = accountEmails()
    if (emails.length === 0) { selectedAccount = ""; return }
    if (selectedAccount !== "" && emails.indexOf(selectedAccount) >= 0) return
    selectedAccount = emails[0]
  }

  function saveSettings() {
    if (!_settingsLoaded) return
    settingsWriter.writeSettings()
  }

  function loadSettings() {
    settingsReader.path = root.settingsPath
  }

  function applySettings(obj) {
    if (!obj || typeof obj !== "object") obj = {}
    if (typeof obj.soundEnabled === "boolean") root.soundEnabled = obj.soundEnabled
    if (typeof obj.voiceEnabled === "boolean") root.voiceEnabled = obj.voiceEnabled
    if (typeof obj.notifyOnStartupUnread === "boolean") root.notifyOnStartupUnread = obj.notifyOnStartupUnread
    if (typeof obj.selectedAccount === "string") root.selectedAccount = obj.selectedAccount
    var fontSize = Number(obj.previewFontSize)
    root.previewFontSize = isFinite(fontSize) && fontSize > 0
      ? Math.max(10, Math.min(30, Math.round(fontSize)))
      : root.defaultPreviewFontSize
    var uiSize = Number(obj.uiFontSize)
    root.uiFontSize = isFinite(uiSize) && uiSize > 0
      ? Math.max(10, Math.min(30, Math.round(uiSize)))
      : root.defaultUiFontSize
    _settingsLoaded = true
    ensureSelectedAccount()
  }

  signal codeCandidates(string account, string messageId, var candidates, string requestId)
  signal codeCandidatesError(string account, string messageId, string message, string requestId)
  signal messageBody(var payload)
  signal messageBodyError(var payload)
  signal messageImages(var payload)
  signal messageImagesError(var payload)
  signal attachmentReady(var payload)
  signal attachmentSaved(var payload)
  signal attachmentError(var payload)

  function sendCommand(obj) {
    if (!helperProc.running) return false
    try {
      helperProc.write(JSON.stringify(obj) + "\n")
      return true
    } catch (e) {
      return false
    }
  }

  // Refetch cancels any in-flight poll/preview fetch and starts a fresh full sync.
  function pollNow() { sendCommand({cmd: "refetch"}) }
  function refetchNow() { sendCommand({cmd: "refetch"}) }
  function markRead(account, id) { sendCommand({cmd: "mark_read", account: account, id: id}) }
  function markAllRead() { sendCommand({cmd: "mark_all_read"}) }
  function openAndMarkAllRead(account, id) { sendCommand({cmd: "open_mark_all_read", account: account, id: id}) }
  function requestCodeCandidates(account, id, requestId) {
    return sendCommand({cmd: "get_code_candidates", account: account, id: id, requestId: requestId || ""})
  }
  function requestMessageBody(account, id, requestId) {
    return sendCommand({cmd: "get_message_body", account: account, id: id, requestId: requestId || ""})
  }
  function requestMessageImages(account, id, requestId, maxWidth) {
    return sendCommand({cmd: "load_images", account: account, id: id, requestId: requestId || "", maxWidth: maxWidth || 0})
  }

  function requestOpenAttachment(account, id, attachment, download, requestId, openExternal) {
    return sendCommand({cmd: "open_attachment", account: account, id: id, attachment: attachment, download: !!download, requestId: requestId || "", openExternal: true})
  }

  function notifyActionText(action) {
    if (action === "copy") return "Click to copy code"
    if (action === "choose") return "Click to choose a code"
    return "Click to open in Gmailer"
  }

  function redactCodeLikeDigits(text) {
    return String(text || "").replace(/\b\d{4,8}\b/g, "••••")
  }

  function notifyNewMail(account, message) {
    if (_suppressNotificationsUntilState) return
    var key = String(account || "") + ":" + String((message && message.id) || "")
    if (!key || key === ":") return
    if (_seenNotificationKeys[key]) return
    _seenNotificationKeys[key] = true

    var rawFrom = String((message && message.from) || "")
    var from = Model.neutralText(Model.senderName(rawFrom))
    var subject = Model.neutralText((message && message.subject) || "")
    var body = Model.neutralText((message && message.snippet) || "")
    var accountEmail = Model.neutralText(account || "")
    var messageId = String((message && message.id) || "")
    var action = String((message && message.clickAction) || "open")
    if (action !== "copy" && action !== "choose") action = "open"
    var actionText = notifyActionText(action)
    var codeDetected = (action === "copy" || action === "choose")

    if (codeDetected) {
      // Never show a detected code anywhere in the notification.
      from = redactCodeLikeDigits(from)
      subject = redactCodeLikeDigits(subject)
    }

    var hasFrom = rawFrom.trim() !== "" && from !== "Unknown sender"
    // Gmail-style layout: account email as source, "sender - subject" headline,
    // snippet + click hint in the body.
    var appName = accountEmail !== "" ? accountEmail : "Gmailer"
    if (appName.charAt(0) === "-") appName = "Gmailer"
    var summary = ""
    if (hasFrom && subject !== "") summary = from + " - " + subject
    else if (hasFrom) summary = from
    else if (subject !== "") summary = subject
    else summary = "New email"
    if (summary.charAt(0) === "-") summary = "New email: " + summary.replace(/^-+/, "")

    // Omit the snippet when a code was detected: it often contains the code.
    var lines = []
    if (!codeDetected && body !== "") lines.push(body)
    lines.push(actionText)
    var text = lines.join("\n")
    if (text.charAt(0) === "-") text = " " + text

    // Use omarchy-notification-send. --image sets the image-path hint so Toast
    // draws our SVG icon (-i is only a themed icon name). --exec must be last
    // and its command is passed as argv words (no shell). Never pass codes.
    Quickshell.execDetached([
      "omarchy-notification-send",
      "--app-name", appName,
      "--image", root.pluginDir + "/gmail-icon.svg",
      "-u", "normal",
      "-t", "15000",
      summary,
      text,
      "--exec", "python3", root.helperPath, "notify-click", accountEmail, messageId, action
    ])

    if (root.soundEnabled) playSound()
    if (root.voiceEnabled) speakSender(from)
  }

  function playSound() {
    // Use a common freedesktop sound if available; no shell, no email data.
    Quickshell.execDetached(["canberra-gtk-play", "-i", "message-new-email"])
  }

  function speakSender(sender) {
    var name = Model.safeText(sender || "")
    if (name === "") name = "Unknown sender"
    // Never include subject/body/codes. Argument array only.
    Quickshell.execDetached(["spd-say", "--", "New email from " + name])
  }

  function notifyPendingUnread() {
    if (root.totalUnread <= 0) return
    var countText = String(root.totalUnreadText || root.totalUnread)
    var label = root.totalUnread === 1 ? "unread email" : "unread emails"
    Quickshell.execDetached([
      "omarchy-notification-send",
      "--app-name", "Gmailer",
      "--image", root.pluginDir + "/gmail-icon.svg",
      "-u", "normal",
      "-t", "10000",
      "Pending unread emails",
      "You have " + countText + " pending " + label + ".",
      "--exec", "omarchy-shell", "shell", "toggle", "shafayet.gmailer", "{}"
    ])
  }

  function handleHelperLine(line) {
    var raw = String(line || "").trim()
    if (!raw) return
    var obj
    try { obj = JSON.parse(raw) } catch (e) { return }
    if (!obj || typeof obj !== "object") return

    if (obj.type === "ready") {
      root.helperReady = true
      if (Array.isArray(obj.accounts) && obj.accounts.length > 0 && root.selectedAccount === "") {
        root.selectedAccount = String(obj.accounts[0])
      }
      return
    }
    if (obj.type === "state") {
      root.accounts = Array.isArray(obj.accounts) ? obj.accounts : []
      root.totalUnread = Number(obj.totalUnread || 0)
      root.totalUnreadText = String(obj.totalUnreadText || root.totalUnread)
      root.hasMoreUnread = !!obj.hasMoreUnread
      ensureSelectedAccount()
      // first state after startup means we've synced/backlog seen; allow future new_mail notifications only.
      _suppressNotificationsUntilState = false
      return
    }
    if (obj.type === "new_mail") {
      notifyNewMail(obj.account || "", obj.message || {})
      root.newMail(obj)
      return
    }
    if (obj.type === "open_url") {
      var url = String(obj.url || "")
      if (url.indexOf("https://mail.google.com/") === 0) {
        Quickshell.execDetached(["xdg-open", url])
        root.openUrl(url)
      }
      return
    }
    if (obj.type === "code_candidates") {
      root.codeCandidates(String(obj.account || ""), String(obj.id || ""), Array.isArray(obj.candidates) ? obj.candidates : [], String(obj.requestId || ""))
      return
    }
    if (obj.type === "code_candidates_error") {
      root.codeCandidatesError(String(obj.account || ""), String(obj.id || ""), String(obj.message || "Could not read message"), String(obj.requestId || ""))
      return
    }
    if (obj.type === "message_body") {
      root.messageBody(obj)
      return
    }
    if (obj.type === "message_body_error") {
      root.messageBodyError(obj)
      return
    }
    if (obj.type === "message_images") {
      root.messageImages(obj)
      return
    }
    if (obj.type === "message_images_error") {
      root.messageImagesError(obj)
      return
    }
    if (obj.type === "attachment_ready") {
      var apath = String(obj.path || "")
      if (obj.openExternal !== false && apath !== "") Quickshell.execDetached(["xdg-open", apath])
      root.attachmentReady(obj)
      return
    }
    if (obj.type === "attachment_saved") {
      root.attachmentSaved(obj)
      return
    }
    if (obj.type === "attachment_error") {
      root.attachmentError(obj)
      return
    }
    if (obj.type === "info" || obj.type === "error") {
      root.statusMessage = String(obj.message || "")
      statusClear.restart()
      return
    }
  }



  Timer {
    id: statusClear
    interval: 5000
    onTriggered: root.statusMessage = ""
  }

  Timer {
    id: pendingUnreadTimer
    interval: 60000
    repeat: true
    running: true
    triggeredOnStart: false
    onTriggered: root.notifyPendingUnread()
  }

  // Read settings (plain file). No email secrets here.
  FileView {
    id: settingsReader
    path: root.settingsPath
    watchChanges: true
    printErrors: false
    onLoaded: {
      var obj = ({})
      try { obj = JSON.parse(text()) } catch (e) { obj = ({}) }
      root.applySettings(obj)
    }
    onLoadFailed: root.applySettings({})
    onFileChanged: reload()
  }

  // FileView cannot watch a file that doesn't exist yet, so watch the
  // directory to pick up plugin-settings.json created after startup.
  FileView {
    path: root.settingsDir
    watchChanges: true
    printErrors: false
    onFileChanged: settingsReader.reload()
  }

  // Persist settings safely (0600) without passing data through a shell.
  Process {
    id: settingsWriter
    property string payload: "{}"
    stdinEnabled: true
    command: ["python3", "-c", "import os,sys,json; d=os.path.expanduser('~/.local/state/omarchy/gmailer'); os.makedirs(d,mode=0o700,exist_ok=True)\n"+
      "p=os.path.join(d,'plugin-settings.json'); tmp=p+'.tmp'\n"+
      "data=sys.stdin.read()\n"+
      "fd=os.open(tmp,os.O_WRONLY|os.O_CREAT|os.O_TRUNC,0o600)\n"+
      "with os.fdopen(fd,'w',encoding='utf-8') as f: f.write(data)\n"+
      "os.replace(tmp,p)\n"+
      "os.chmod(p,0o600)\n"]
    function writeSettings() {
      payload = JSON.stringify({ soundEnabled: root.soundEnabled, voiceEnabled: root.voiceEnabled, selectedAccount: root.selectedAccount, previewFontSize: root.previewFontSize, uiFontSize: root.uiFontSize, notifyOnStartupUnread: root.notifyOnStartupUnread }) + "\n"
      running = true
    }
    onStarted: {
      write(payload)
      stdinEnabled = false
    }
    onExited: stdinEnabled = true
  }

  Process {
    id: helperProc
    running: true
    command: ["python3", root.helperPath, "run"]
    stdinEnabled: true
    stdout: SplitParser {
      onRead: function(line) { root.handleHelperLine(line) }
    }
    stderr: SplitParser {
      onRead: function(line) {
        // Diagnostics only; never shown as email content. Keep quiet in UI.
        console.warn("gmailer helper:", String(line || ""))
      }
    }
    onExited: function(code, status) {
      root.helperReady = false
      restartTimer.restart()
    }
  }

  Timer {
    id: restartTimer
    interval: 3000
    onTriggered: if (!helperProc.running) helperProc.running = true
  }

  Component.onCompleted: loadSettings()
  Component.onDestruction: {
    try { sendCommand({cmd: "shutdown"}) } catch (e) {}
  }
}
