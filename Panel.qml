import QtQuick
import QtQuick.Layouts
import Quickshell
import Quickshell.Io
import Quickshell.Wayland
import qs.Commons
import qs.Commons as Commons
import qs.Ui
import "GmailerModel.js" as Model

Item {
  id: root

  property var shell: null
  property var manifest: null
  property bool opened: false

  // Injected by shell for panel+service plugins.
  property var service: null

  property var messages: []
  property int selectedIndex: 0
  property bool cursorActive: true
  property string selectedAccount: ""
  property string groupMode: "all" // all | single
  property string statusLine: ""
  property var codeChoices: []
  property bool codePickerOpen: false
  property int codePickerIndex: 0

  // Gmail-style auto-preview: metadata shows immediately, full body loads async.
  readonly property int previewFontSize: (service && service.previewFontSize > 0) ? service.previewFontSize : 15
  // Non-preview UI font size override: scales the theme's font tokens.
  readonly property int uiFontSize: (service && service.uiFontSize > 0) ? service.uiFontSize : 15
  readonly property real uiFontScale: uiFontSize / Math.max(1, Style.font.body)
  readonly property int fontCaption: Math.max(10, Math.round(Style.font.caption * uiFontScale))
  readonly property int fontBodySmall: Math.max(11, Math.round(Style.font.bodySmall * uiFontScale))
  readonly property int fontBody: Math.max(12, Math.round(Style.font.body * uiFontScale))
  readonly property int fontSubtitle: Math.max(13, Math.round(Style.font.subtitle * uiFontScale))
  readonly property int fontTitle: Math.max(14, Math.round(Style.font.title * uiFontScale))
  readonly property int tabHeight: Math.max(Style.space(34), Math.round(fontCaption * 1.6) + Style.space(10))
  readonly property int codeRowHeight: Math.max(Style.space(34), fontBody + Style.space(18))

  property var previewBodies: ({})
  property string previewRequestId: ""
  property string previewLoadingKey: ""
  property string previewAccount: ""
  property string previewId: ""
  property bool previewLoading: false
  property string previewError: ""
  property bool imagesLoaded: false
  property bool imagesLoading: false
  property string imageRequestId: ""
  property string loadedBodyKey: ""
  property string loadedBodyHtml: ""
  property int previewRetries: 0
  // Fail/retry a stalled preview well before the 10s poll cadence becomes confusing.
  readonly property int previewTimeoutMs: 12000
  readonly property int imageTimeoutMs: 60000
  readonly property string imageCacheDir: service ? (service.settingsDir + "/images") : ((Quickshell.env("HOME") || "") + "/.local/state/omarchy/gmailer/images")
  property string attachmentStatus: ""

  onSelectedIndexChanged: root.schedulePreviewRefresh()
  onMessagesChanged: root.schedulePreviewRefresh()

  property string pendingCodeRequestId: ""
  property string pendingCodeAccount: ""
  property string pendingCodeMessageId: ""
  property var pendingFocus: null

  function applyPendingFocus() {
    var p = root.pendingFocus
    if (!p || root.messages.length === 0) return
    var idx = Model.findIndexById(root.messages, p.account, p.id)
    if (idx < 0) return
    root.pendingFocus = null
    root.selectedIndex = idx
    listView.positionViewAtIndex(idx, ListView.Contain)
    if (p.action === "choose_code") openCodePickerFor(p.account, p.id)
  }

  function focusPayload(payload) {
    if (!payload || !payload.account || !payload.id) return
    var account = String(payload.account)
    var id = String(payload.id)
    var idx = Model.findIndexById(root.messages, account, id)
    if (idx < 0) {
      // The notification's message may not be in the current list yet (e.g. the
      // panel was opened before the first sync finished); refetch once and focus
      // it as soon as it appears.
      var prev = root.pendingFocus || {}
      root.pendingFocus = {
        account: account, id: id, action: String(payload.action || ""),
        refetched: !!prev.refetched
      }
      if (payload.action === "open_message" && !root.pendingFocus.refetched &&
          service && service.refetchNow) {
        root.pendingFocus.refetched = true
        service.refetchNow()
      }
      return
    }
    root.pendingFocus = null
    root.selectedIndex = idx
    listView.positionViewAtIndex(idx, ListView.Contain)
    if (payload.action === "choose_code") openCodePickerFor(account, id)
  }

  function open(payloadJson) {
    root.opened = true
    root.codePickerOpen = false
    root.codeChoices = []
    root.statusLine = ""
    syncFromService()
    rebuildMessages(true)
    root.refreshPreview()
    Qt.callLater(function() { keyCatcher.forceActiveFocus() })
    if (service && service.open) service.open(payloadJson || "{}")

    var payload = ({})
    try { payload = JSON.parse(payloadJson || "{}") } catch (e) { payload = ({}) }
    focusPayload(payload)
  }

  function close() {
    root.codePickerOpen = false
    root.opened = false
    previewLoadTimeout.stop()
    imageLoadTimeout.stop()
    if (service && service.close) service.close()
  }

  function toggle() { if (root.opened) root.close(); else root.open("{}") }

  function syncFromService() {
    if (!service) return
    root.selectedAccount = service.selectedAccount || root.selectedAccount
    // If selected account disappeared, fall back to all.
    if (root.groupMode === "single") {
      var emails = (service.accounts || []).map(function(a) { return a.email })
      if (emails.length > 0 && emails.indexOf(root.selectedAccount) < 0) {
        root.selectedAccount = emails[0]
      } else if (emails.length === 0) {
        root.groupMode = "all"
      }
    }
  }

  function selectTab(accountEmail) {
    if (!accountEmail || accountEmail === "__all__") {
      root.groupMode = "all"
      root.selectedIndex = 0
      rebuildMessages(false)
      return
    }
    root.selectedAccount = String(accountEmail)
    if (service) service.selectedAccount = root.selectedAccount
    root.groupMode = "single"
    root.selectedIndex = 0
    rebuildMessages(false)
  }

  function messageSignature(list) {
    var parts = []
    for (var i = 0; i < list.length; i++) {
      var m = list[i]
      parts.push([m.account, m.accountStatus, m.accountError, m.id, m.from, m.subject,
                  m.snippet, m.date, m.internalDate].join("\u0001"))
    }
    return parts.join("\u0002")
  }

  function rebuildMessages(preserveSelection) {
    var prevAccount = ""
    var prevId = ""
    if (preserveSelection && root.selectedIndex >= 0 && root.selectedIndex < root.messages.length) {
      prevAccount = root.messages[root.selectedIndex].account
      prevId = root.messages[root.selectedIndex].id
    }
    var next = Model.visibleMessages(service ? service.accounts : [], root.selectedAccount, root.groupMode)
    // Polling emits a fresh state array every 10s; avoid rebuilding the list
    // (and re-triggering preview loads) when nothing visible changed.
    if (messageSignature(next) !== messageSignature(root.messages)) root.messages = next
    if (next.length === 0) {
      root.selectedIndex = 0
      return
    }
    if (preserveSelection && prevId !== "") {
      var idx = Model.findIndexById(root.messages, prevAccount, prevId)
      if (idx >= 0) {
        root.selectedIndex = idx
        applyPendingFocus()
        return
      }
    }
    if (root.selectedIndex >= root.messages.length) root.selectedIndex = root.messages.length - 1
    if (root.selectedIndex < 0) root.selectedIndex = 0
    applyPendingFocus()
  }

  function currentMessage() {
    if (root.selectedIndex < 0 || root.selectedIndex >= root.messages.length) return null
    return root.messages[root.selectedIndex]
  }

  function previewKey(account, id) {
    return String(account || "") + "\u0000" + String(id || "")
  }

  function previewCached() {
    var msg = currentMessage()
    if (!msg) return null
    return root.previewBodies[previewKey(msg.account, msg.id)] || null
  }

  function previewFrom() {
    var cached = previewCached()
    if (cached && cached.from) return String(cached.from)
    var msg = currentMessage()
    return msg ? String(msg.from || "") : ""
  }

  function previewDate() {
    var cached = previewCached()
    if (cached && cached.date) return String(cached.date)
    var msg = currentMessage()
    return msg ? String(msg.date || "") : ""
  }

  function previewBodyText() {
    var cached = previewCached()
    var cap = Math.min(20, root.previewFontSize + 5)
    if (root.imagesLoaded && root.loadedBodyKey === previewKey(root.previewAccount, root.previewId) && root.loadedBodyHtml)
      return Model.sanitizePreviewHtml(root.loadedBodyHtml, cap, root.imageCacheDir)
    if (cached && cached.bodyHtml) return Model.sanitizePreviewHtml(cached.bodyHtml, cap, root.imageCacheDir)
    if (cached && cached.bodyText) return Model.previewRichText(cached.bodyText)
    var msg = currentMessage()
    return msg ? Model.previewRichText(msg.snippet || "") : strings.t("preview.none")
  }

  function previewShowImageBar() {
    if (root.imagesLoaded) return false
    var cached = previewCached()
    return !!(cached && cached.hasImages)
  }

  function loadPreviewImages() {
    if (!previewShowImageBar() || root.imagesLoading) return
    var msg = currentMessage()
    if (!msg || !service) return
    root.imageRequestId = String(Date.now()) + "-" + Math.random().toString(16).slice(2)
    root.imagesLoading = true
    var maxWidth = previewFlick ? Math.floor(previewFlick.width - 16) : 480
    if (!service.requestMessageImages(msg.account, msg.id, root.imageRequestId, maxWidth)) {
      root.imagesLoading = false
      root.imageRequestId = ""
      root.statusLine = strings.t("preview.loadFailed")
      statusTimer.restart()
      return
    }
    imageLoadTimeout.restart()
  }

  function previewAttachments() {
    var cached = previewCached()
    if (cached && Array.isArray(cached.attachments)) return cached.attachments
    return []
  }

  function previewImageAttachments() {
    var items = previewAttachments()
    var out = []
    for (var i = 0; i < items.length; i++) {
      if (items[i] && items[i].isImage) out.push(items[i])
    }
    return out
  }

  function previewFileAttachments() {
    var items = previewAttachments()
    var out = []
    for (var i = 0; i < items.length; i++) {
      if (!items[i]) continue
      // show non-image attachments, and also images in the row as downloadable/openable blocks
      out.push(items[i])
    }
    return out
  }

  function openAttachment(attachment, download) {
    var msg = currentMessage()
    if (!msg || !service || !attachment) return
    root.attachmentStatus = download ? strings.t("status.downloadingAttachment") : strings.t("status.openingAttachment")
    statusTimer.restart()
    var req = String(Date.now()) + "-" + Math.random().toString(16).slice(2)
    service.requestOpenAttachment(msg.account, msg.id, attachment, !!download, req, true)
  }

  function attachmentDisplayName(att) {
    if (!att) return "attachment"
    return String(att.filename || "attachment")
  }

  function attachmentMeta(att) {
    if (!att) return ""
    var parts = []
    if (att.mimeType) parts.push(String(att.mimeType))
    if (att.size) parts.push(Model.humanSize(att.size))
    return parts.join(" • ")
  }

  function scrollPreview(delta) {
    if (!previewFlick) return
    var maxY = Math.max(0, previewFlick.contentHeight - previewFlick.height)
    previewFlick.contentY = Math.max(0, Math.min(maxY, previewFlick.contentY + delta))
  }

  function openPreviewLink(link) {
    // Qt's Markdown autolinks can include trailing sentence punctuation.
    var s = String(link || "").trim().replace(/[.,;:!?\]})]+$/, "")
    if (/^https?:\/\//i.test(s)) {
      Qt.openUrlExternally(s)
      root.close()
    }
  }

  function schedulePreviewRefresh() {
    previewRefreshTimer.restart()
  }

  // Cancel the old poll/fetch in the helper and request fresh data for all accounts.
  function refetch() {
    root.statusLine = strings.t("status.refetching")
    statusTimer.restart()
    root.previewBodies = ({})
    root.previewRequestId = ""
    root.previewLoadingKey = ""
    root.previewLoading = false
    root.previewError = ""
    root.previewRetries = 0
    root.imagesLoaded = false
    root.imagesLoading = false
    root.imageRequestId = ""
    root.loadedBodyKey = ""
    root.loadedBodyHtml = ""
    previewLoadTimeout.stop()
    imageLoadTimeout.stop()
    if (service && service.refetchNow) service.refetchNow()
    root.refreshPreview()
  }

  function sendPreviewRequest(msg) {
    root.previewLoading = true
    root.previewError = ""
    root.previewRequestId = String(Date.now()) + "-" + Math.random().toString(16).slice(2)
    if (!service || !service.requestMessageBody(msg.account, msg.id, root.previewRequestId)) {
      root.previewLoading = false
      root.previewRequestId = ""
      root.previewError = strings.t("preview.loadFailed")
      return
    }
    previewLoadTimeout.restart()
  }

  function refreshPreview() {
    var msg = currentMessage()
    if (!msg) {
      root.previewAccount = ""
      root.previewId = ""
      root.previewLoadingKey = ""
      root.previewRequestId = ""
      root.previewLoading = false
      root.previewError = ""
      root.imagesLoaded = false
      root.imagesLoading = false
      root.imageRequestId = ""
      root.loadedBodyKey = ""
      root.loadedBodyHtml = ""
      root.previewRetries = 0
      previewLoadTimeout.stop()
      imageLoadTimeout.stop()
      return
    }
    var key = previewKey(msg.account, msg.id)
    if (key !== root.previewLoadingKey) root.previewRetries = 0
    // Don't restart an in-flight fetch, re-fetch a loaded body, or retry an
    // error just because a poll refreshed the message list.
    if (key === root.previewLoadingKey &&
        (root.previewRequestId !== "" || root.previewError !== "" ||
         root.previewBodies[key] !== undefined)) {
      return
    }
    root.previewLoadingKey = key
    root.previewAccount = msg.account
    root.previewId = msg.id
    root.previewError = ""
    root.imagesLoaded = false
    root.imagesLoading = false
    root.imageRequestId = ""
    root.loadedBodyKey = ""
    root.loadedBodyHtml = ""
    var cached = root.previewBodies[key]
    // Re-fetch if cache is missing or from an older version without attachments.
    if (cached !== undefined && cached.attachments !== undefined) {
      root.previewRequestId = ""
      root.previewLoading = false
      previewLoadTimeout.stop()
      return
    }
    root.sendPreviewRequest(msg)
  }

  function moveSelection(delta) {
    if (root.messages.length === 0) return
    root.cursorActive = true
    var next = root.selectedIndex + delta
    if (next < 0) next = 0
    if (next >= root.messages.length) next = root.messages.length - 1
    root.selectedIndex = next
    listView.positionViewAtIndex(root.selectedIndex, ListView.Contain)
  }

  function selectFirst() {
    if (root.messages.length === 0) return
    root.selectedIndex = 0
    listView.positionViewAtIndex(root.selectedIndex, ListView.Contain)
  }
  function selectLast() {
    if (root.messages.length === 0) return
    root.selectedIndex = root.messages.length - 1
    listView.positionViewAtIndex(root.selectedIndex, ListView.Contain)
  }

  function cycleTab(delta) {
    var emails = (service && service.accounts ? service.accounts : []).map(function(a) {
      return a ? String(a.email || "") : ""
    })
    var tabs = ["__all__"].concat(emails)
    var current = root.groupMode === "all" ? "__all__" : root.selectedAccount
    var idx = tabs.indexOf(current)
    if (idx < 0) idx = 0
    idx = (idx + delta + tabs.length) % tabs.length
    root.selectTab(tabs[idx])
  }

  function openSelectedInGmail() {
    var msg = currentMessage()
    if (!msg || !service) return
    service.openAndMarkAllRead(msg.account, msg.id)
  }

  function markSelectedRead() {
    var msg = currentMessage()
    if (!msg || !service) return
    service.markRead(msg.account, msg.id)
  }

  function markAllRead() {
    if (!service) return
    service.markAllRead()
    root.close()
  }

  function openCodePickerFor(account, messageId) {
    if (!service || !account || !messageId) return
    root.pendingCodeAccount = String(account)
    root.pendingCodeMessageId = String(messageId)
    root.pendingCodeRequestId = String(Date.now()) + "-" + Math.random().toString(16).slice(2)
    root.statusLine = strings.t("status.loadingCode")
    statusTimer.restart()
    if (!service.requestCodeCandidates(account, messageId, root.pendingCodeRequestId)) {
      root.pendingCodeRequestId = ""
      root.statusLine = strings.t("status.codeLoadFailed")
      statusTimer.restart()
    }
  }

  function copyCodeFromSelection() {
    var msg = currentMessage()
    if (!msg) return
    openCodePickerFor(msg.account, msg.id)
  }

  function copyCode(code) {
    var digits = String(code || "").replace(/[^0-9]/g, "")
    if (!digits) return
    copyProc.payload = digits
    copyProc.targetAccount = root.pendingCodeAccount
    copyProc.targetMessageId = root.pendingCodeMessageId
    copyProc.running = true
  }

  function closeCodePicker() {
    root.codePickerOpen = false
    root.codeChoices = []
    root.codePickerIndex = 0
    root.pendingCodeAccount = ""
    root.pendingCodeMessageId = ""
    root.pendingCodeRequestId = ""
    Qt.callLater(function() { keyCatcher.forceActiveFocus() })
  }

  function accountStatusLine() {
    if (!service) return strings.t("status.noService")
    var accounts = service.accounts || []
    if (accounts.length === 0) return strings.t("status.noAccounts")
    if (root.groupMode === "single") {
      var a = service.accountByEmail(root.selectedAccount)
      if (!a) return ""
      if (a.error) return a.email + ": " + a.error
      return a.email
    }
    var errs = []
    for (var i = 0; i < accounts.length; i++) {
      if (accounts[i].error) errs.push(accounts[i].email + ": " + accounts[i].error)
    }
    if (errs.length > 0) return errs.join("  |  ")
    return strings.t("status.allAccounts")
  }

  Connections {
    target: service
    function onHelperReadyChanged() {
      // Helper restarted and lost our in-flight request; retry immediately.
      if (service && service.helperReady && root.previewLoading && root.previewRequestId !== "") {
        root.previewRequestId = ""
        root.previewLoading = false
        previewLoadTimeout.stop()
        var msg = root.currentMessage()
        if (msg && root.previewAccount === msg.account && root.previewId === msg.id)
          root.sendPreviewRequest(msg)
      }
    }
    function onAccountsChanged() { root.syncFromService(); root.rebuildMessages(true) }
    function onSelectedAccountChanged() { root.selectedAccount = service ? service.selectedAccount : ""; root.rebuildMessages(true) }
    function onStatusMessageChanged() {
      if (service && service.statusMessage) {
        root.statusLine = service.statusMessage
        statusTimer.restart()
      }
    }
    function onCodeCandidates(account, messageId, candidates, requestId) {
      if (requestId !== "" && requestId !== root.pendingCodeRequestId) return
      if (account !== root.pendingCodeAccount || messageId !== root.pendingCodeMessageId) return
      root.pendingCodeRequestId = ""
      var codes = Array.isArray(candidates) ? candidates : []
      if (codes.length === 0) {
        root.statusLine = strings.t("status.noCode")
        statusTimer.restart()
        return
      }
      if (codes.length === 1) {
        copyCode(String(codes[0]))
        return
      }
      root.codeChoices = codes
      root.codePickerIndex = 0
      root.codePickerOpen = true
    }
    function onCodeCandidatesError(account, messageId, message, requestId) {
      if (requestId !== "" && requestId !== root.pendingCodeRequestId) return
      if (account !== root.pendingCodeAccount || messageId !== root.pendingCodeMessageId) return
      root.pendingCodeRequestId = ""
      root.statusLine = message && message !== "" ? message : strings.t("status.codeLoadFailed")
      statusTimer.restart()
    }
    function onMessageBody(payload) {
      if (!payload) return
      var key = previewKey(payload.account, payload.id)
      // Cache late responses too, so returning to a skipped email is instant.
      var next = ({})
      for (var k in root.previewBodies) next[k] = root.previewBodies[k]
      next[key] = {
        from: String(payload.from || ""),
        to: String(payload.to || ""),
        subject: String(payload.subject || ""),
        date: String(payload.date || ""),
        bodyText: String(payload.bodyText || ""),
        bodyHtml: String(payload.bodyHtml || ""),
        hasImages: !!payload.hasImages,
        attachments: Array.isArray(payload.attachments) ? payload.attachments : []
      }
      var keys = Object.keys(next)
      if (keys.length > 60) delete next[keys[0]]
      root.previewBodies = next
      if (payload.requestId && payload.requestId !== root.previewRequestId) return
      if (payload.account !== root.previewAccount || payload.id !== root.previewId) return
      root.previewRequestId = ""
      root.previewLoading = false
      root.previewError = ""
      root.previewRetries = 0
      previewLoadTimeout.stop()
    }
    function onMessageBodyError(payload) {
      if (!payload) return
      if (payload.requestId && payload.requestId !== root.previewRequestId) return
      if (payload.account !== root.previewAccount || payload.id !== root.previewId) return
      root.previewRequestId = ""
      root.previewLoading = false
      root.previewError = payload.message && payload.message !== "" ? String(payload.message) : strings.t("preview.loadFailed")
      previewLoadTimeout.stop()
    }
    function onMessageImages(payload) {
      if (!payload) return
      if (payload.requestId && payload.requestId !== root.imageRequestId) return
      if (payload.account !== root.previewAccount || payload.id !== root.previewId) return
      root.loadedBodyKey = previewKey(payload.account, payload.id)
      root.loadedBodyHtml = String(payload.bodyHtml || "")
      root.imagesLoading = false
      root.imagesLoaded = true
      imageLoadTimeout.stop()
    }
    function onMessageImagesError(payload) {
      if (!payload) return
      if (payload.requestId && payload.requestId !== root.imageRequestId) return
      if (payload.account !== root.previewAccount || payload.id !== root.previewId) return
      root.imagesLoading = false
      imageLoadTimeout.stop()
      root.statusLine = payload.message && payload.message !== "" ? String(payload.message) : strings.t("preview.loadFailed")
      statusTimer.restart()
    }
    function onAttachmentReady(payload) {
      if (!payload) return
      root.attachmentStatus = ""
      root.statusLine = strings.t("status.attachmentOpened")
      statusTimer.restart()
    }
    function onAttachmentSaved(payload) {
      root.attachmentStatus = ""
      var p = payload && payload.path ? String(payload.path) : ""
      root.statusLine = p ? (strings.t("status.attachmentSaved") + " " + p) : strings.t("status.attachmentSaved")
      statusTimer.restart()
    }
    function onAttachmentError(payload) {
      root.attachmentStatus = ""
      root.statusLine = payload && payload.message ? String(payload.message) : strings.t("status.attachmentFailed")
      statusTimer.restart()
    }
  }

  Commons.Translations { id: strings; directory: Qt.resolvedUrl("i18n") }

  Timer {
    id: statusTimer
    interval: 3000
    onTriggered: root.statusLine = ""
  }

  // Debounce preview fetches so rapid j/k only requests the settled selection.
  Timer {
    id: previewRefreshTimer
    interval: 150
    repeat: false
    onTriggered: root.refreshPreview()
  }

  // Never leave "Loading message…" on screen forever if a request is lost
  // (e.g. helper crash/restart). Retry once, then surface an error.
  Timer {
    id: previewLoadTimeout
    interval: root.previewTimeoutMs
    repeat: false
    onTriggered: {
      if (!root.opened || !root.previewLoading || root.previewRequestId === "") return
      root.previewRequestId = ""
      root.previewLoading = false
      var msg = root.currentMessage()
      if (root.previewRetries < 1 && msg &&
          root.previewAccount === msg.account && root.previewId === msg.id) {
        root.previewRetries++
        root.sendPreviewRequest(msg)
      } else {
        root.previewError = strings.t("preview.loadFailed")
      }
    }
  }

  Timer {
    id: imageLoadTimeout
    interval: root.imageTimeoutMs
    repeat: false
    onTriggered: {
      if (!root.opened || !root.imagesLoading || root.imageRequestId === "") return
      root.imagesLoading = false
      root.imageRequestId = ""
      root.statusLine = strings.t("preview.loadFailed")
      statusTimer.restart()
    }
  }

  Process {
    id: copyProc
    property string payload: ""
    property string targetAccount: ""
    property string targetMessageId: ""
    stdinEnabled: true
    command: ["wl-copy"]
    onStarted: {
      write(payload)
      payload = ""
      stdinEnabled = false
    }
    onExited: function(code) {
      stdinEnabled = true
      if (code === 0 && service && targetAccount !== "" && targetMessageId !== "") {
        service.markRead(targetAccount, targetMessageId)
      }
      root.statusLine = (code === 0) ? strings.t("status.copiedCode") : strings.t("status.copyFailed")
      statusTimer.restart()
      targetAccount = ""
      targetMessageId = ""
      root.pendingCodeAccount = ""
      root.pendingCodeMessageId = ""
      root.pendingCodeRequestId = ""
      root.closeCodePicker()
    }
  }

  OverlayWindow {
    id: panel
    shown: root.opened
    WlrLayershell.namespace: "omarchy-gmailer"
    WlrLayershell.keyboardFocus: WlrKeyboardFocus.Exclusive
    WlrLayershell.layer: WlrLayer.Overlay
    onShownChanged: if (shown) Qt.callLater(function() { keyCatcher.forceActiveFocus() })
    color: "transparent"

    Binding { target: panel.contentItem; property: "LayoutMirroring.enabled"; value: Commons.I18n.rightToLeft }
    Binding { target: panel.contentItem; property: "LayoutMirroring.childrenInherit"; value: true }

    Rectangle {
      anchors.fill: parent
      color: Commons.Color.menu.scrim
      MouseArea { anchors.fill: parent; onClicked: root.close() }

      BorderSurface {
        id: card
        width: Math.min(Style.space(980), panel.width - Style.space(48))
        height: Math.min(Style.space(640), panel.height - Style.space(48))
        anchors.centerIn: parent
        color: Util.alpha(Commons.Color.menu.background, 0.98)
        borderSpec: Border.surfaceSpec("menu", "border", Commons.Color.menu.border, Math.max(1, Style.space(2)))
        radius: Style.cornerRadius

        MouseArea { anchors.fill: parent; onClicked: function(mouse) { mouse.accepted = true; keyCatcher.forceActiveFocus() } }

        ColumnLayout {
          anchors.fill: parent
          anchors.margins: Style.spacing.panelPadding
          spacing: Style.spacing.md

          RowLayout {
            Layout.fillWidth: true
            spacing: Style.spacing.md

            // Tabs keep their full label width and wrap instead of clipping emails.
            Item {
              id: tabsArea
              Layout.fillWidth: true
              Layout.alignment: Qt.AlignVCenter
              implicitHeight: Math.max(root.tabHeight, tabsFlow.childrenRect.height)

              Flow {
                id: tabsFlow
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.verticalCenter: parent.verticalCenter
                spacing: Style.space(6)
                height: childrenRect.height

                Button {
                  foreground: Commons.Color.menu.text
                  accent: Commons.Color.menu.selectedText
                  fontFamily: Style.font.family
                  fontSize: root.fontCaption
                  horizontalPadding: Style.space(10)
                  verticalPadding: Style.space(5)
                  selected: root.groupMode === "all"
                  bordered: true
                  text: strings.t("tab.all") + " (" + String(service ? (service.totalUnreadText || service.totalUnread) : 0) + ")"
                  onClicked: root.selectTab("__all__")
                }

                Repeater {
                  model: service ? service.accounts : []
                  delegate: Button {
                    required property var modelData
                    readonly property string email: modelData ? String(modelData.email || "") : ""
                    readonly property int unread: modelData ? Number(modelData.unreadCount || 0) : 0
                    readonly property string unreadText: modelData && modelData.unreadCountText ? String(modelData.unreadCountText) : String(unread)
                    foreground: Commons.Color.menu.text
                    accent: Commons.Color.menu.selectedText
                    fontFamily: Style.font.family
                    fontSize: root.fontCaption
                    horizontalPadding: Style.space(10)
                    verticalPadding: Style.space(5)
                    selected: root.groupMode === "single" && root.selectedAccount === email
                    bordered: true
                    text: email + " (" + unreadText + ")"
                    onClicked: root.selectTab(email)
                  }
                }
              }
            }

            Button {
              Layout.alignment: Qt.AlignRight | Qt.AlignVCenter
              foreground: Commons.Color.menu.text
              accent: Commons.Color.menu.selectedText
              bordered: true
              borderSpec: Border.flat(Commons.Color.accent, Math.max(1, Style.normalBorderWidth))
              fontFamily: Style.font.family
              fontSize: root.fontCaption
              horizontalPadding: Style.space(10)
              verticalPadding: Style.space(5)
              text: strings.t("action.markAllRead")
              onClicked: root.markAllRead()
            }
          }

          Text {
            Layout.fillWidth: true
            textFormat: Text.PlainText
            text: root.statusLine !== "" ? root.statusLine : root.accountStatusLine()
            color: root.statusLine !== "" ? Commons.Color.menu.selectedText : Util.alpha(Commons.Color.menu.text, 0.72)
            font.family: Style.font.family
            font.pixelSize: root.fontCaption
            elide: Text.ElideRight
            maximumLineCount: 1
          }

          Rectangle {
            Layout.fillWidth: true
            Layout.fillHeight: true
            color: "transparent"

            RowLayout {
              anchors.fill: parent
              spacing: Style.spacing.md

              Rectangle {
                Layout.fillWidth: true
                Layout.fillHeight: true
                Layout.preferredWidth: parent.width * 0.42
                color: Util.alpha(Commons.Color.menu.text, 0.04)
                radius: Math.max(4, Style.cornerRadius - 2)

                ListView {
                  id: listView
                  anchors.fill: parent
                  anchors.margins: Style.space(6)
                  clip: true
                  spacing: Style.space(4)
                  model: root.messages.length
                  currentIndex: root.selectedIndex

                  delegate: Rectangle {
                    required property int index
                    readonly property var msg: root.messages[index]
                    width: ListView.view.width
                    height: Math.max(Style.space(60), col.implicitHeight + Style.space(12))
                    radius: Math.max(4, Style.cornerRadius - 4)
                    color: index === root.selectedIndex ? Commons.Color.menu.selectedBackground : "transparent"

                    Column {
                      id: col
                      anchors.fill: parent
                      anchors.margins: Style.space(8)
                      spacing: Style.space(2)
                      RowLayout {
                        width: parent.width
                        spacing: Style.space(8)
                        Text { Layout.fillWidth: true; textFormat: Text.PlainText; text: msg ? (msg.fromName || msg.from || "") : ""; color: index === root.selectedIndex ? Commons.Color.menu.selectedText : Commons.Color.menu.text; font.family: Style.font.family; font.pixelSize: root.fontBody; font.bold: true; elide: Text.ElideRight; maximumLineCount: 1 }
                        Text { textFormat: Text.PlainText; text: msg ? Model.shortDate(msg.date, msg.internalDate) : ""; color: index === root.selectedIndex ? Util.alpha(Commons.Color.menu.selectedText, 0.8) : Util.alpha(Commons.Color.menu.text, 0.6); font.family: Style.font.family; font.pixelSize: root.fontCaption }
                      }
                      Text { width: parent.width; textFormat: Text.PlainText; text: msg ? (msg.subject || "(No subject)") : ""; color: index === root.selectedIndex ? Commons.Color.menu.selectedText : Commons.Color.menu.text; font.family: Style.font.family; font.pixelSize: root.fontBodySmall; elide: Text.ElideRight; maximumLineCount: 1 }
                      Text { width: parent.width; textFormat: Text.PlainText; text: msg ? ((root.groupMode === "all" ? ("[" + msg.account + "] ") : "") + (msg.snippet || "")) : ""; color: index === root.selectedIndex ? Util.alpha(Commons.Color.menu.selectedText, 0.8) : Util.alpha(Commons.Color.menu.text, 0.62); font.family: Style.font.family; font.pixelSize: root.fontCaption; elide: Text.ElideRight; maximumLineCount: 1 }
                    }

                    MouseArea {
                      anchors.fill: parent
                      hoverEnabled: true
                      onEntered: root.selectedIndex = index
                      onClicked: { root.selectedIndex = index; keyCatcher.forceActiveFocus() }
                      onDoubleClicked: { root.selectedIndex = index; root.openSelectedInGmail() }
                    }
                  }
                }

                Text {
                  anchors.centerIn: parent
                  visible: root.messages.length === 0
                  textFormat: Text.PlainText
                  text: (service && (service.accounts || []).length === 0) ? strings.t("empty.noAccounts") : strings.t("empty.noUnread")
                  color: Util.alpha(Commons.Color.menu.text, 0.6)
                  font.family: Style.font.family
                  font.pixelSize: root.fontBody
                }
              }

              Rectangle {
                Layout.fillWidth: true
                Layout.fillHeight: true
                Layout.preferredWidth: parent.width * 0.58
                color: Util.alpha(Commons.Color.menu.text, 0.03)
                radius: Math.max(4, Style.cornerRadius - 2)

                ColumnLayout {
                  anchors.fill: parent
                  anchors.margins: Style.spacing.md
                  spacing: Style.space(10)
                  visible: !!currentMessage()

                  // Gmail-style subject bar
                  Text {
                    Layout.fillWidth: true
                    textFormat: Text.PlainText
                    text: currentMessage() ? (currentMessage().subject || "(No subject)") : ""
                    color: Commons.Color.menu.text
                    font.family: Style.font.family
                    font.pixelSize: root.fontSubtitle
                    font.bold: true
                    wrapMode: Text.Wrap
                    maximumLineCount: 2
                    elide: Text.ElideRight
                  }

                  Rectangle { Layout.fillWidth: true; height: 1; color: Util.alpha(Commons.Color.menu.text, 0.1) }

                  // Gmail-style sender row: avatar, sender name/address, recipient, date
                  RowLayout {
                    Layout.fillWidth: true
                    spacing: Style.space(10)

                    Rectangle {
                      Layout.preferredWidth: Math.max(Style.space(36), root.fontBody + Style.space(20))
                      Layout.preferredHeight: Math.max(Style.space(36), root.fontBody + Style.space(20))
                      radius: width / 2
                      color: Model.avatarColor(root.previewFrom())

                      Text {
                        anchors.centerIn: parent
                        textFormat: Text.PlainText
                        text: Model.avatarInitial(root.previewFrom())
                        color: "#ffffff"
                        font.family: Style.font.family
                        font.pixelSize: root.fontBody
                        font.bold: true
                      }
                    }

                    ColumnLayout {
                      Layout.fillWidth: true
                      spacing: Style.space(2)

                      RowLayout {
                        Layout.fillWidth: true
                        spacing: Style.space(6)
                        Text {
                          textFormat: Text.PlainText
                          text: Model.senderName(root.previewFrom())
                          color: Commons.Color.menu.text
                          font.family: Style.font.family
                          font.pixelSize: root.fontBodySmall
                          font.bold: true
                          elide: Text.ElideRight
                          maximumLineCount: 1
                        }
                        Text {
                          Layout.fillWidth: true
                          textFormat: Text.PlainText
                          text: (Model.senderAddress(root.previewFrom()) !== Model.senderName(root.previewFrom())) ? ("<" + Model.senderAddress(root.previewFrom()) + ">") : ""
                          color: Util.alpha(Commons.Color.menu.text, 0.65)
                          font.family: Style.font.family
                          font.pixelSize: root.fontCaption
                          elide: Text.ElideRight
                          maximumLineCount: 1
                        }
                      }

                      Text {
                        Layout.fillWidth: true
                        textFormat: Text.PlainText
                        text: strings.t("preview.to") + " " + (currentMessage() ? currentMessage().account : "")
                        color: Util.alpha(Commons.Color.menu.text, 0.65)
                        font.family: Style.font.family
                        font.pixelSize: root.fontCaption
                        elide: Text.ElideRight
                        maximumLineCount: 1
                      }
                    }

                    Text {
                      Layout.preferredWidth: Style.space(130)
                      horizontalAlignment: Text.AlignRight
                      textFormat: Text.PlainText
                      text: Model.shortDate(root.previewDate(), currentMessage() ? currentMessage().internalDate : "")
                      color: Util.alpha(Commons.Color.menu.text, 0.6)
                      font.family: Style.font.family
                      font.pixelSize: root.fontCaption
                      elide: Text.ElideRight
                      maximumLineCount: 1
                    }
                  }

                  // Gmail-like action row (real actions only).
                  RowLayout {
                    Layout.fillWidth: true
                    spacing: Style.space(6)
                    Button {
                      foreground: Commons.Color.menu.text
                      accent: Commons.Color.menu.selectedText
                      bordered: true
                      borderSpec: Border.flat(Commons.Color.accent, Math.max(1, Style.normalBorderWidth))
                      fontFamily: Style.font.family
                      fontSize: root.fontCaption
                      horizontalPadding: Style.space(10)
                      verticalPadding: Style.space(5)
                      text: strings.t("preview.openInGmail")
                      onClicked: root.openSelectedInGmail()
                    }
                    Button {
                      foreground: Commons.Color.menu.text
                      accent: Commons.Color.menu.selectedText
                      bordered: true
                      borderSpec: Border.flat(Commons.Color.accent, Math.max(1, Style.normalBorderWidth))
                      fontFamily: Style.font.family
                      fontSize: root.fontCaption
                      horizontalPadding: Style.space(10)
                      verticalPadding: Style.space(5)
                      text: strings.t("preview.markRead")
                      onClicked: root.markSelectedRead()
                    }
                    Button {
                      foreground: Commons.Color.menu.text
                      accent: Commons.Color.menu.selectedText
                      bordered: true
                      borderSpec: Border.flat(Commons.Color.accent, Math.max(1, Style.normalBorderWidth))
                      fontFamily: Style.font.family
                      fontSize: root.fontCaption
                      horizontalPadding: Style.space(10)
                      verticalPadding: Style.space(5)
                      text: strings.t("preview.copyCode")
                      onClicked: root.copyCodeFromSelection()
                    }
                    Button {
                      visible: root.previewShowImageBar()
                      foreground: Commons.Color.menu.text
                      accent: Commons.Color.menu.selectedText
                      bordered: true
                      borderSpec: Border.flat(Commons.Color.accent, Math.max(1, Style.normalBorderWidth))
                      fontFamily: Style.font.family
                      fontSize: root.fontCaption
                      horizontalPadding: Style.space(10)
                      verticalPadding: Style.space(5)
                      text: strings.t("preview.loadImages")
                      onClicked: root.loadPreviewImages()
                    }
                    Item { Layout.fillWidth: true }
                  }

                  Rectangle { Layout.fillWidth: true; height: 1; color: Util.alpha(Commons.Color.menu.text, 0.1) }

                  Flickable {
                    id: previewFlick
                    Layout.fillWidth: true
                    Layout.fillHeight: true
                    contentWidth: width
                    contentHeight: previewBody.implicitHeight
                    clip: true
                    boundsBehavior: Flickable.StopAtBounds

                    Column {
                      id: previewBody
                      width: parent.width
                      spacing: Style.space(14)

                      // Top of the scrollable preview content, so scrolling moves it away.
                      Rectangle {
                        width: parent.width
                        visible: root.previewShowImageBar()
                        implicitHeight: imageBarText.implicitHeight + Style.space(10)
                        radius: Math.max(4, Style.cornerRadius - 4)
                        color: Util.alpha(Commons.Color.menu.text, 0.04)
                        border.color: Commons.Color.menu.border
                        border.width: 1

                        Text {
                          id: imageBarText
                          anchors.left: parent.left
                          anchors.right: parent.right
                          anchors.verticalCenter: parent.verticalCenter
                          anchors.leftMargin: Style.space(10)
                          anchors.rightMargin: Style.space(10)
                          textFormat: Text.PlainText
                          text: strings.t("preview.imagesBlocked")
                          color: Commons.Color.menu.text
                          font.family: Style.font.family
                          font.pixelSize: root.fontCaption
                          elide: Text.ElideRight
                          maximumLineCount: 1
                        }
                      }

                      Text {
                        width: parent.width
                        visible: root.previewLoading
                        textFormat: Text.PlainText
                        text: strings.t("preview.loading")
                        color: Util.alpha(Commons.Color.menu.text, 0.5)
                        font.family: Style.font.family
                        font.pixelSize: root.previewFontSize
                      }
                      Text {
                        width: parent.width
                        visible: root.previewError !== ""
                        textFormat: Text.PlainText
                        text: root.previewError
                        color: Commons.Color.urgent
                        font.family: Style.font.family
                        font.pixelSize: root.previewFontSize
                      }

                      // Attachments row. No in-panel preview; open/download via OS only.
                      Column {
                        width: parent.width
                        spacing: Style.space(8)
                        visible: root.previewFileAttachments().length > 0

                        Text {
                          textFormat: Text.PlainText
                          text: strings.t("preview.attachments")
                          color: Util.alpha(Commons.Color.menu.text, 0.72)
                          font.family: Style.font.family
                          font.pixelSize: root.fontCaption
                          font.bold: true
                        }

                        Flow {
                          width: parent.width
                          spacing: Style.space(8)

                          Repeater {
                            model: root.previewFileAttachments()
                            delegate: Rectangle {
                              required property var modelData
                              readonly property var att: modelData
                              width: Math.min(parent.width, Math.max(Style.space(220), attachLabel.implicitWidth + Style.space(180)))
                              height: Math.max(Style.space(56), attachCol.implicitHeight + Style.space(14))
                              radius: Math.max(4, Style.cornerRadius - 4)
                              color: Util.alpha(Commons.Color.menu.text, 0.06)
                              border.color: Util.alpha(Commons.Color.menu.text, 0.12)
                              border.width: 1

                              RowLayout {
                                anchors.fill: parent
                                anchors.leftMargin: Style.space(10)
                                anchors.rightMargin: Style.space(8)
                                spacing: Style.space(8)

                                Column {
                                  id: attachCol
                                  Layout.fillWidth: true
                                  spacing: 2
                                  Text {
                                    id: attachLabel
                                    width: parent.width
                                    textFormat: Text.PlainText
                                    text: root.attachmentDisplayName(att)
                                    color: Commons.Color.menu.text
                                    font.family: Style.font.family
                                    font.pixelSize: root.fontCaption
                                    elide: Text.ElideMiddle
                                    maximumLineCount: 1
                                  }
                                  Text {
                                    width: parent.width
                                    textFormat: Text.PlainText
                                    text: root.attachmentMeta(att)
                                    color: Util.alpha(Commons.Color.menu.text, 0.6)
                                    font.family: Style.font.family
                                    font.pixelSize: root.fontCaption
                                    elide: Text.ElideRight
                                    maximumLineCount: 1
                                  }
                                }

                                Button {
                                  foreground: Commons.Color.menu.text
                                  accent: Commons.Color.menu.selectedText
                                  fontFamily: Style.font.family
                                  fontSize: root.fontCaption
                                  horizontalPadding: Style.space(8)
                                  verticalPadding: Style.space(4)
                                  text: strings.t("preview.open")
                                  onClicked: root.openAttachment(att, false)
                                }

                                Button {
                                  foreground: Commons.Color.menu.text
                                  accent: Commons.Color.menu.selectedText
                                  fontFamily: Style.font.family
                                  fontSize: root.fontCaption
                                  horizontalPadding: Style.space(8)
                                  verticalPadding: Style.space(4)
                                  text: strings.t("preview.download")
                                  onClicked: root.openAttachment(att, true)
                                }
                              }
                            }
                          }
                        }
                      }

                      Text {
                        width: parent.width
                        textFormat: Text.RichText
                        wrapMode: Text.Wrap
                        text: root.previewBodyText()
                        color: Commons.Color.menu.text
                        linkColor: Commons.Color.menu.selectedText
                        font.family: Style.font.family
                        font.pixelSize: root.previewFontSize
                        onLinkActivated: function(link) { root.openPreviewLink(link) }
                      }
                    }
                  }
                }

                Text {
                  anchors.centerIn: parent
                  visible: !currentMessage()
                  textFormat: Text.PlainText
                  text: strings.t("preview.none")
                  color: Util.alpha(Commons.Color.menu.text, 0.6)
                  font.family: Style.font.family
                  font.pixelSize: root.fontBody
                }
              }
            }
          }
        }

        Rectangle {
          anchors.fill: parent
          visible: root.codePickerOpen
          color: Qt.rgba(0, 0, 0, 0.25)
          radius: card.radius

          BorderSurface {
            width: Math.min(parent.width - Style.space(80), Style.space(360))
            height: Math.min(parent.height - Style.space(80), codeCol.implicitHeight + Style.space(32))
            anchors.centerIn: parent
            color: Util.alpha(Commons.Color.menu.background, 0.99)
            borderSpec: Border.surfaceSpec("menu", "border", Commons.Color.menu.border, Math.max(1, Style.space(2)))
            radius: Style.cornerRadius

            Column {
              id: codeCol
              anchors.fill: parent
              anchors.margins: Style.space(16)
              spacing: Style.space(8)
              Text { textFormat: Text.PlainText; text: strings.t("codePicker.title"); color: Commons.Color.menu.text; font.family: Style.font.family; font.pixelSize: root.fontBody; font.bold: true }
              Repeater {
                model: root.codeChoices
                delegate: Rectangle {
                  required property int index
                  required property var modelData
                  width: codeCol.width
                  height: root.codeRowHeight
                  radius: 4
                  color: index === root.codePickerIndex ? Commons.Color.menu.selectedBackground : "transparent"
                  Text { anchors.verticalCenter: parent.verticalCenter; anchors.left: parent.left; anchors.leftMargin: Style.space(10); textFormat: Text.PlainText; text: String(modelData); color: index === root.codePickerIndex ? Commons.Color.menu.selectedText : Commons.Color.menu.text; font.family: Style.font.family; font.pixelSize: root.fontBody }
                  MouseArea { anchors.fill: parent; hoverEnabled: true; onEntered: root.codePickerIndex = index; onClicked: root.copyCode(String(modelData)) }
                }
              }
            }
          }
        }
      }

      Item {
        id: keyCatcher
        anchors.fill: parent
        focus: root.opened
        enabled: root.opened
        onVisibleChanged: if (root.opened) forceActiveFocus()
        Keys.priority: Keys.BeforeItem
        property bool pendingG: false

        Keys.onPressed: function(event) {
          if (root.codePickerOpen) {
            if (event.key === Qt.Key_Escape) { root.closeCodePicker(); event.accepted = true; return }
            if (event.key === Qt.Key_J || event.key === Qt.Key_Down) { root.codePickerIndex = Math.min(root.codeChoices.length - 1, root.codePickerIndex + 1); event.accepted = true; return }
            if (event.key === Qt.Key_K || event.key === Qt.Key_Up) { root.codePickerIndex = Math.max(0, root.codePickerIndex - 1); event.accepted = true; return }
            if (event.key === Qt.Key_Return || event.key === Qt.Key_Enter) { if (root.codePickerIndex >= 0 && root.codePickerIndex < root.codeChoices.length) root.copyCode(String(root.codeChoices[root.codePickerIndex])); event.accepted = true; return }
            return
          }

          if (event.key === Qt.Key_Escape) { root.close(); event.accepted = true; return }

          if (pendingG && event.key === Qt.Key_G && !(event.modifiers & Qt.ShiftModifier)) { pendingG = false; root.selectFirst(); event.accepted = true; return }
          pendingG = false

          // Shift+J/K scroll the preview body without changing the selected email.
          if ((event.key === Qt.Key_J || event.key === Qt.Key_Down) && (event.modifiers & Qt.ShiftModifier)) { root.scrollPreview(previewFlick ? previewFlick.height * 0.6 : 120); event.accepted = true; return }
          if ((event.key === Qt.Key_K || event.key === Qt.Key_Up) && (event.modifiers & Qt.ShiftModifier)) { root.scrollPreview(previewFlick ? -previewFlick.height * 0.6 : -120); event.accepted = true; return }

          if (event.key === Qt.Key_J || event.key === Qt.Key_Down) { root.moveSelection(1); event.accepted = true; return }
          if (event.key === Qt.Key_K || event.key === Qt.Key_Up) { root.moveSelection(-1); event.accepted = true; return }
          if (event.key === Qt.Key_G && (event.modifiers & Qt.ShiftModifier)) { root.selectLast(); event.accepted = true; return }
          if (event.key === Qt.Key_G) { pendingG = true; event.accepted = true; return }
          // Ctrl+H / Ctrl+L cycle through all tabs (All + each account).
          // Qt often reports Ctrl+H as Backspace carrying the BS (0x08) char.
          var ctrl = (event.modifiers & Qt.ControlModifier) !== 0
          var shift = (event.modifiers & Qt.ShiftModifier) !== 0
          if (ctrl && !shift && (event.key === Qt.Key_H || (event.key === Qt.Key_Backspace && event.text && event.text.charCodeAt(0) === 8))) {
            root.cycleTab(-1); event.accepted = true; return
          }
          if (ctrl && !shift && event.key === Qt.Key_L) { root.cycleTab(1); event.accepted = true; return }
          if (event.key === Qt.Key_R && !ctrl && !shift && !(event.modifiers & Qt.AltModifier)) { root.refetch(); event.accepted = true; return }
          if (event.key === Qt.Key_O) { root.openSelectedInGmail(); event.accepted = true; return }
          if (event.key === Qt.Key_M) { root.markSelectedRead(); event.accepted = true; return }
          if (event.key === Qt.Key_A && (event.modifiers & Qt.ShiftModifier)) { root.markAllRead(); event.accepted = true; return }
          if (event.key === Qt.Key_Y) { root.copyCodeFromSelection(); event.accepted = true; return }
          if (event.key === Qt.Key_I) { root.loadPreviewImages(); event.accepted = true; return }
        }
      }
    }
  }
}
