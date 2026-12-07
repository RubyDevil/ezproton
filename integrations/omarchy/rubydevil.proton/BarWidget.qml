import QtQuick
import Quickshell
import Quickshell.Io
import qs.Commons
import qs.Commons as Commons
import qs.Ui

// How ezproton is doing. The service writes its state to a file, and every run how far it is, also
// one started by hand. Both are watched, so nothing is polled; the totals per folder are worked out by "ezproton status" when the card opens.
BarWidget {
  id: root
  moduleName: "rubydevil.proton"
  implicitWidth: button.implicitWidth
  implicitHeight: button.implicitHeight

  readonly property string stateDir: (Quickshell.env("XDG_STATE_HOME") || Quickshell.env("HOME") + "/.local/state") + "/ezproton/"
  readonly property var service: root.parse(serviceFile.text)
  readonly property var progress: root.parse(progressFile.text)
  property var info: null
  property bool failed: false
  property bool popupOpen: false
  readonly property int shownRules: 8

  // The state file of a service that was killed still says what it last did, so "off" comes from ezproton.
  readonly property bool known: ["idle", "syncing", "paused", "attention"].indexOf(root.service.state) >= 0
  property bool dead: false
  readonly property string sync: root.known && !root.dead ? root.service.state : "off"
  // What a run that was killed last said stays in the file; ezproton knows whether one is running.
  property bool over: false
  readonly property bool busy: !!root.progress.step && !root.over
  readonly property real fraction: root.busy && typeof root.progress.fraction === "number" ? Math.max(0, Math.min(1, root.progress.fraction)) : -1
  readonly property string look: root.busy && (root.sync === "off" || root.sync === "idle" || root.sync === "paused") ? "syncing" : root.sync
  // A pause starts once the sync that's running is done, so what was asked for is known before the
  // service's state shows it. 0 is until resumed, otherwise it's a time.
  readonly property var pausedUntil: root.parse(memoryFile.text).paused
  readonly property bool pauseAsked: root.service && root.sync !== "off" && (root.sync === "paused" || root.pausedUntil === 0 || root.pausedUntil * 1000 > Date.now())
  readonly property string headline: {
    if (root.sync === "syncing" && root.pauseAsked) return strings.t("state.pausing")
    if (root.busy && root.sync !== "syncing" && root.sync !== "attention") return strings.t("state.byhand")
    return strings.t("state." + root.sync)
  }
  readonly property string message: root.sync === "off" ? "" : String(root.service.message || "").slice(0, 300)

  function close() { popupOpen = false }
  onPopupOpenChanged: if (popupOpen) { problem = ""; refresh() }
  onServiceChanged: { dead = false; if (popupOpen) refresh() }

  onProgressChanged: over = false
  onBusyChanged: if (!busy && popupOpen) refresh()

  function parse(text) {
    try { return JSON.parse(text) || {} } catch (error) { return {} }
  }
  function refresh() { if (!statusProc.running) statusProc.running = true }

  function size(bytes) {
    var units = ["B", "KB", "MB", "GB", "TB"], i = 0, value = Number(bytes) || 0
    while (value >= 1000 && i < units.length - 1) { value /= 1000; i++ }
    return Commons.I18n.formatNumber(value, i === 0 || value >= 100 ? 0 : 1) + " " + units[i]
  }
  readonly property string percent: Commons.I18n.formatNumber(Math.floor(Math.max(0, fraction) * 100)) + "%"
  function name(path) { return String(path).split("/").pop() }
  function summary(row) {
    var parts = []
    if (row.files) parts.push(strings.t("here").arg(size(row.bytes)))
    if (row.offloaded_files) parts.push(strings.t("drive").arg(size(row.offloaded_bytes)))
    if (row.waiting_files) parts.push(strings.t("waiting").arg(size(row.waiting_bytes)))
    if (row.leaving_files) parts.push(strings.t("leaving").arg(size(row.leaving_bytes)))
    return parts.join(" · ")
  }
  // Pairs, each followed by its folders that have a mode of their own.
  readonly property var rows: {
    var out = [], pairs = info && info.paths ? info.paths : []
    for (var i = 0; i < pairs.length; i++) {
      out.push({ name: name(pairs[i].path), mode: pairs[i].mode, text: summary(pairs[i]), inner: false })
      var rules = pairs[i].rules || []
      for (var j = 0; j < Math.min(rules.length, shownRules); j++)
        out.push({ name: name(rules[j].path), mode: rules[j].mode, text: summary(rules[j]), inner: true })
      if (rules.length > shownRules)
        out.push({ name: strings.tn("more", rules.length - shownRules).arg(Commons.I18n.formatNumber(rules.length - shownRules)), mode: "", text: "", inner: true })
    }
    return out
  }

  Translations { id: strings; directory: Qt.resolvedUrl("i18n") }
  WatchedFile { id: serviceFile; path: root.stateDir + "service.json" }
  WatchedFile { id: memoryFile; path: root.stateDir + "rules.json" }
  WatchedFile { id: progressFile; path: root.stateDir + "progress.json" }

  Process {
    id: statusProc
    running: true
    command: ["ezproton", "status", "--json"]
    stdout: StdioCollector {
      onStreamFinished: {
        var got = root.parse(text)
        root.failed = !got.service
        if (root.failed) return
        root.info = got
        root.dead = !got.service.running
        root.over = got.service.progress === null
      }
    }
  }
  Process { id: pauseProc; onExited: root.refresh() }

  // ezproton refuses to turn the service off with work left; the button says so beforehand.
  readonly property bool unfinished: root.sync !== "off" && (root.sync === "syncing" || root.busy || root.service.pending === true)
  property string problem: ""
  Process {
    id: switchProc
    stderr: StdioCollector { id: switchSaid }
    onExited: function(code) {
      root.problem = code === 0 ? "" : switchSaid.text.trim().replace(/^ezproton: /, "").slice(0, 300) || strings.t("failed")
      root.refresh()
    }
  }
  function toggleService() {
    if (switchProc.running || unfinished) return
    problem = ""
    switchProc.command = ["env", "NO_COLOR=1", "ezproton", "service", sync === "off" ? "on" : "off"]
    switchProc.running = true
  }
  function togglePause() {
    if (sync === "off" || pauseProc.running) return
    pauseProc.command = ["ezproton", pauseAsked ? "resume" : "pause"]
    pauseProc.running = true
  }

  WidgetButton {
    id: button
    anchors.fill: parent
    bar: root.bar
    text: ({ off: "󰅤", idle: "󰅠", syncing: "󰘿", paused: "󰅣", attention: "󰧠" })[root.look]
    active: root.sync === "attention"
    dimmed: root.look === "off" || root.look === "paused"
    tooltipText: strings.t("title") + ": " + root.headline + (root.fraction >= 0 ? " · " + root.percent : "")
    onPressed: function(mouseButton) {
      if (mouseButton === Qt.RightButton) root.togglePause()
      else root.popupOpen = !root.popupOpen
    }
  }

  component Line: Text {
    textFormat: Text.PlainText
    color: Commons.Color.popups.text
    font.family: Style.font.family
    font.pixelSize: Style.font.body
    elide: Text.ElideRight
  }

  PopupCard {
    id: popup
    anchorItem: root
    bar: root.bar
    owner: root
    open: root.popupOpen
    contentWidth: popup.fittedContentWidth(Style.space(360))
    contentHeight: popup.fittedContentHeight(column.implicitHeight)

    Column {
      id: column
      width: parent.width
      spacing: Style.space(8)

      Item {
        width: parent.width
        height: Math.max(heading.implicitHeight, buttons.implicitHeight)
        Column {
          id: heading
          anchors.left: parent.left
          anchors.right: buttons.left
          anchors.rightMargin: Style.space(8)
          anchors.verticalCenter: parent.verticalCenter
          Line { width: parent.width; text: strings.t("title"); font.pixelSize: Style.font.subtitle; font.bold: true }
          Line {
            width: parent.width
            text: root.headline
            color: root.sync === "attention" ? Commons.Color.urgent : Commons.Color.popups.text
          }
        }
        Row {
          id: buttons
          anchors.right: parent.right
          anchors.verticalCenter: parent.verticalCenter
          spacing: Style.space(6)
          Button {
            visible: root.sync !== "off"
            bordered: true
            foreground: Commons.Color.popups.text
            text: root.pauseAsked ? strings.t("resume") : strings.t("pause")
            onClicked: root.togglePause()
          }
          Button {
            bordered: true
            enabled: !root.unfinished && !switchProc.running
            opacity: enabled ? 1 : 0.4
            foreground: Commons.Color.popups.text
            text: root.sync === "off" ? strings.t("on") : strings.t("off")
            onClicked: root.toggleService()
          }
        }
      }
      Line {
        width: parent.width
        visible: root.unfinished
        opacity: 0.7
        wrapMode: Text.Wrap
        font.pixelSize: Style.font.caption
        text: strings.t(root.sync === "paused" && !root.busy ? "unfinished.paused" : "unfinished")
      }
      Line {
        width: parent.width
        visible: text !== ""
        wrapMode: Text.Wrap
        color: Commons.Color.urgent
        text: root.problem
      }
      Line {
        width: parent.width
        visible: text !== ""
        wrapMode: Text.Wrap
        text: root.message
      }
      Column {
        width: parent.width
        visible: root.busy
        spacing: Style.space(4)
        Item {
          width: parent.width
          height: step.implicitHeight
          Line {
            id: step
            anchors.left: parent.left
            anchors.right: percent.left
            anchors.rightMargin: Style.space(8)
            text: String(root.progress.step || "").slice(0, 60) + (root.progress.path ? " · " + root.name(root.progress.path) : "")
          }
          Line { id: percent; anchors.right: parent.right; text: root.fraction >= 0 ? root.percent : "" }
        }
        Rectangle {
          width: parent.width
          height: Style.space(4)
          visible: root.fraction >= 0
          color: Qt.alpha(Commons.Color.popups.text, 0.2)
          Rectangle {
            anchors.left: parent.left
            width: parent.width * Math.max(0, root.fraction)
            height: parent.height
            color: Commons.Color.accent
          }
        }
        Line {
          width: parent.width
          opacity: 0.7
          wrapMode: Text.Wrap
          font.pixelSize: Style.font.caption
          text: String(root.progress.detail || "").slice(0, 200).replace(/ {2}/g, " ")
        }
      }

      PanelSeparator { width: parent.width; foreground: Commons.Color.popups.text }

      Line {
        width: parent.width
        visible: !root.info
        wrapMode: Text.Wrap
        text: root.failed ? strings.t("failed") : strings.t("loading")
      }
      Repeater {
        model: root.rows
        Column {
          id: entry
          required property var modelData
          width: column.width
          leftPadding: modelData.inner ? Style.space(14) : 0
          Item {
            width: entry.width - entry.leftPadding
            height: label.implicitHeight
            Line {
              id: label
              anchors.left: parent.left
              anchors.right: mode.left
              anchors.rightMargin: Style.space(8)
              text: entry.modelData.name
              font.bold: !entry.modelData.inner
            }
            Line {
              id: mode
              anchors.right: parent.right
              opacity: 0.7
              text: entry.modelData.mode ? strings.t("mode." + entry.modelData.mode) : ""
            }
          }
          Line {
            width: entry.width - entry.leftPadding
            visible: text !== ""
            opacity: 0.7
            wrapMode: Text.Wrap
            font.pixelSize: Style.font.caption
            text: entry.modelData.text
          }
        }
      }
      Line {
        width: parent.width
        visible: !!root.info && root.info.free !== null
        opacity: 0.7
        font.pixelSize: Style.font.caption
        text: root.info ? strings.t("free").arg(root.size(root.info.free)) : ""
      }
    }
  }
}
