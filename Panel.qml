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
  property bool previewMode: false
  property string statusLine: ""
  property var codeChoices: []
  property bool codePickerOpen: false
  property int codePickerIndex: 0

  property string pendingCodeRequestId: ""
  property string pendingCodeAccount: ""
  property string pendingCodeMessageId: ""

  function open(payloadJson) {
    root.opened = true
    root.previewMode = false
    root.codePickerOpen = false
    root.codeChoices = []
    root.statusLine = ""
    syncFromService()
    rebuildMessages(true)
    Qt.callLater(function() { keyCatcher.forceActiveFocus() })
    if (service && service.open) service.open(payloadJson || "{}")

    var payload = ({})
    try { payload = JSON.parse(payloadJson || "{}") } catch (e) { payload = ({}) }
    if (payload && payload.action === "choose_code" && payload.account && payload.id) {
      var idx = Model.findIndexById(root.messages, String(payload.account), String(payload.id))
      if (idx >= 0) {
        root.selectedIndex = idx
        listView.positionViewAtIndex(idx, ListView.Contain)
      }
      openCodePickerFor(String(payload.account), String(payload.id))
    }
  }

  function close() {
    root.codePickerOpen = false
    root.opened = false
    if (service && service.close) service.close()
  }

  function toggle() { if (root.opened) root.close(); else root.open("{}") }

  function syncFromService() {
    if (!service) return
    root.selectedAccount = service.selectedAccount || root.selectedAccount
  }

  function rebuildMessages(preserveSelection) {
    var prevAccount = ""
    var prevId = ""
    if (preserveSelection && root.selectedIndex >= 0 && root.selectedIndex < root.messages.length) {
      prevAccount = root.messages[root.selectedIndex].account
      prevId = root.messages[root.selectedIndex].id
    }
    root.messages = Model.visibleMessages(service ? service.accounts : [], root.selectedAccount, root.groupMode)
    if (root.messages.length === 0) {
      root.selectedIndex = 0
      return
    }
    if (preserveSelection && prevId !== "") {
      var idx = Model.findIndexById(root.messages, prevAccount, prevId)
      if (idx >= 0) {
        root.selectedIndex = idx
        return
      }
    }
    if (root.selectedIndex >= root.messages.length) root.selectedIndex = root.messages.length - 1
    if (root.selectedIndex < 0) root.selectedIndex = 0
  }

  function currentMessage() {
    if (root.selectedIndex < 0 || root.selectedIndex >= root.messages.length) return null
    return root.messages[root.selectedIndex]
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

  function switchAccount(delta) {
    if (!service) return
    service.selectNextAccount(delta)
    root.selectedAccount = service.selectedAccount
    root.groupMode = "single"
    root.selectedIndex = 0
    rebuildMessages(false)
  }

  function openSelectedInGmail() {
    var msg = currentMessage()
    if (!msg || !service) return
    service.openAndMarkAllRead(msg.account, msg.id)
    root.statusLine = strings.t("status.opening")
    statusTimer.restart()
  }

  function markSelectedRead() {
    var msg = currentMessage()
    if (!msg || !service) return
    service.markRead(msg.account, msg.id)
    root.statusLine = strings.t("status.markedRead")
    statusTimer.restart()
  }

  function markAllRead() {
    if (!service) return
    service.markAllRead()
    root.statusLine = strings.t("status.markedAllRead")
    statusTimer.restart()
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
    copyProc.running = true
  }

  function closeCodePicker() {
    root.codePickerOpen = false
    root.codeChoices = []
    root.codePickerIndex = 0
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
  }

  Commons.Translations { id: strings; directory: Qt.resolvedUrl("i18n") }

  Timer {
    id: statusTimer
    interval: 3000
    onTriggered: root.statusLine = ""
  }

  Process {
    id: copyProc
    property string payload: ""
    stdinEnabled: true
    command: ["wl-copy"]
    onStarted: {
      write(payload)
      payload = ""
      stdinEnabled = false
    }
    onExited: function(code) {
      stdinEnabled = true
      root.statusLine = (code === 0) ? strings.t("status.copiedCode") : strings.t("status.copyFailed")
      statusTimer.restart()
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
            Text { textFormat: Text.PlainText; text: strings.t("title"); color: Commons.Color.menu.text; font.family: Style.font.menuFamily; font.pixelSize: Style.font.title; font.bold: true }
            Text { textFormat: Text.PlainText; text: "(" + String(service ? service.totalUnread : 0) + ")"; color: Util.alpha(Commons.Color.menu.text, 0.75); font.family: Style.font.menuFamily; font.pixelSize: Style.font.body }
            Item { Layout.fillWidth: true }
            Text { textFormat: Text.PlainText; text: root.groupMode === "single" ? strings.t("mode.single") : strings.t("mode.all"); color: Util.alpha(Commons.Color.menu.text, 0.7); font.family: Style.font.menuFamily; font.pixelSize: Style.font.caption }
          }

          Text {
            Layout.fillWidth: true
            textFormat: Text.PlainText
            text: root.accountStatusLine()
            color: Util.alpha(Commons.Color.menu.text, 0.72)
            font.family: Style.font.menuFamily
            font.pixelSize: Style.font.caption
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
                Layout.preferredWidth: parent.width * 0.48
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
                    height: Math.max(Style.space(54), col.implicitHeight + Style.space(12))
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
                        Text { Layout.fillWidth: true; textFormat: Text.PlainText; text: msg ? (msg.fromName || msg.from || "") : ""; color: index === root.selectedIndex ? Commons.Color.menu.selectedText : Commons.Color.menu.text; font.family: Style.font.menuFamily; font.pixelSize: Style.font.body; font.bold: true; elide: Text.ElideRight; maximumLineCount: 1 }
                        Text { textFormat: Text.PlainText; text: msg ? Model.shortDate(msg.date, msg.internalDate) : ""; color: index === root.selectedIndex ? Util.alpha(Commons.Color.menu.selectedText, 0.8) : Util.alpha(Commons.Color.menu.text, 0.6); font.family: Style.font.menuFamily; font.pixelSize: Style.font.captionSmall }
                      }
                      Text { width: parent.width; textFormat: Text.PlainText; text: msg ? (msg.subject || "(No subject)") : ""; color: index === root.selectedIndex ? Commons.Color.menu.selectedText : Commons.Color.menu.text; font.family: Style.font.menuFamily; font.pixelSize: Style.font.bodySmall; elide: Text.ElideRight; maximumLineCount: 1 }
                      Text { width: parent.width; textFormat: Text.PlainText; text: msg ? ((root.groupMode === "all" ? ("[" + msg.account + "] ") : "") + (msg.snippet || "")) : ""; color: index === root.selectedIndex ? Util.alpha(Commons.Color.menu.selectedText, 0.8) : Util.alpha(Commons.Color.menu.text, 0.62); font.family: Style.font.menuFamily; font.pixelSize: Style.font.caption; elide: Text.ElideRight; maximumLineCount: 1 }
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
                  font.family: Style.font.menuFamily
                  font.pixelSize: Style.font.body
                }
              }

              Rectangle {
                Layout.fillWidth: true
                Layout.fillHeight: true
                Layout.preferredWidth: parent.width * 0.52
                color: Util.alpha(Commons.Color.menu.text, 0.03)
                radius: Math.max(4, Style.cornerRadius - 2)

                ColumnLayout {
                  anchors.fill: parent
                  anchors.margins: Style.spacing.md
                  spacing: Style.space(8)

                  RowLayout {
                    Layout.fillWidth: true
                    Text {
                      Layout.fillWidth: true
                      textFormat: Text.PlainText
                      text: root.previewMode && currentMessage() ? (currentMessage().subject || "(No subject)") : strings.t("preview.none")
                      color: Commons.Color.menu.text
                      font.family: Style.font.menuFamily
                      font.pixelSize: Style.font.subtitle
                      font.bold: true
                      wrapMode: Text.Wrap
                      maximumLineCount: 3
                      elide: Text.ElideRight
                    }
                    Text { visible: root.previewMode; textFormat: Text.PlainText; text: "Preview"; color: Util.alpha(Commons.Color.menu.text, 0.55); font.family: Style.font.menuFamily; font.pixelSize: Style.font.caption }
                  }

                  Text {
                    Layout.fillWidth: true
                    visible: root.previewMode && !!currentMessage()
                    textFormat: Text.PlainText
                    text: currentMessage() ? ((currentMessage().from || "") + "\n" + (currentMessage().account || "") + (currentMessage().date ? " · " + currentMessage().date : "")) : ""
                    color: Util.alpha(Commons.Color.menu.text, 0.72)
                    font.family: Style.font.menuFamily
                    font.pixelSize: Style.font.caption
                    wrapMode: Text.Wrap
                    maximumLineCount: 3
                    elide: Text.ElideRight
                  }

                  Rectangle { Layout.fillWidth: true; height: 1; color: Util.alpha(Commons.Color.menu.text, 0.1); visible: root.previewMode && !!currentMessage() }

                  Flickable {
                    Layout.fillWidth: true
                    Layout.fillHeight: true
                    contentWidth: width
                    contentHeight: previewText.implicitHeight
                    clip: true
                    boundsBehavior: Flickable.StopAtBounds

                    Text {
                      id: previewText
                      width: parent.width
                      textFormat: Text.PlainText
                      wrapMode: Text.Wrap
                      text: root.previewMode ? (currentMessage() ? (currentMessage().snippet || "") : strings.t("preview.none")) : strings.t("preview.placeholder")
                      color: Commons.Color.menu.text
                      font.family: Style.font.menuFamily
                      font.pixelSize: Style.font.body
                    }
                  }
                }
              }
            }
          }

          RowLayout {
            Layout.fillWidth: true
            spacing: Style.spacing.md
            Text {
              Layout.fillWidth: true
              textFormat: Text.PlainText
              text: root.statusLine !== "" ? root.statusLine : strings.t("hint.keys")
              color: Util.alpha(Commons.Color.menu.text, root.statusLine !== "" ? 0.9 : 0.58)
              font.family: Style.font.menuFamily
              font.pixelSize: Style.font.caption
              elide: Text.ElideRight
              maximumLineCount: 1
            }
            Button {
              foreground: Commons.Color.menu.text
              accent: Commons.Color.menu.selectedText
              fontFamily: Style.font.menuFamily
              fontSize: Style.font.caption
              text: strings.t("action.markAllRead")
              onClicked: root.markAllRead()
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
              Text { textFormat: Text.PlainText; text: strings.t("codePicker.title"); color: Commons.Color.menu.text; font.family: Style.font.menuFamily; font.pixelSize: Style.font.body; font.bold: true }
              Repeater {
                model: root.codeChoices
                delegate: Rectangle {
                  required property int index
                  required property var modelData
                  width: codeCol.width
                  height: Style.space(34)
                  radius: 4
                  color: index === root.codePickerIndex ? Commons.Color.menu.selectedBackground : "transparent"
                  Text { anchors.verticalCenter: parent.verticalCenter; anchors.left: parent.left; anchors.leftMargin: Style.space(10); textFormat: Text.PlainText; text: String(modelData); color: index === root.codePickerIndex ? Commons.Color.menu.selectedText : Commons.Color.menu.text; font.family: Style.font.menuFamily; font.pixelSize: Style.font.body }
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

          if (event.key === Qt.Key_Escape) { if (root.previewMode) { root.previewMode = false; event.accepted = true; return } root.close(); event.accepted = true; return }

          if (pendingG && event.key === Qt.Key_G && !(event.modifiers & Qt.ShiftModifier)) { pendingG = false; root.selectFirst(); event.accepted = true; return }
          pendingG = false

          if (event.key === Qt.Key_J || event.key === Qt.Key_Down) { root.moveSelection(1); event.accepted = true; return }
          if (event.key === Qt.Key_K || event.key === Qt.Key_Up) { root.moveSelection(-1); event.accepted = true; return }
          if (event.key === Qt.Key_G && (event.modifiers & Qt.ShiftModifier)) { root.selectLast(); event.accepted = true; return }
          if (event.key === Qt.Key_G) { pendingG = true; event.accepted = true; return }
          if (event.key === Qt.Key_H || event.key === Qt.Key_Left) { root.switchAccount(-1); event.accepted = true; return }
          if (event.key === Qt.Key_L || event.key === Qt.Key_Right) { root.switchAccount(1); event.accepted = true; return }
          if (event.key === Qt.Key_Return || event.key === Qt.Key_Enter) { root.previewMode = true; event.accepted = true; return }
          if (event.key === Qt.Key_O) { root.openSelectedInGmail(); event.accepted = true; return }
          if (event.key === Qt.Key_M) { root.markSelectedRead(); event.accepted = true; return }
          if (event.key === Qt.Key_A && (event.modifiers & Qt.ShiftModifier)) { root.markAllRead(); event.accepted = true; return }
          if (event.key === Qt.Key_Y) { root.copyCodeFromSelection(); event.accepted = true; return }
        }
      }
    }
  }
}
