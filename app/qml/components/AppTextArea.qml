import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

TextArea {
    id: root

    property bool invalid: false
    property string accessibleName: ""

    Layout.fillWidth: true
    leftPadding: 9
    rightPadding: 9
    topPadding: 8
    bottomPadding: 8
    color: enabled ? Theme.textPrimary : Theme.textDisabled
    placeholderTextColor: Theme.textMuted
    selectionColor: Theme.selectionBackground
    selectedTextColor: Theme.selectionForeground
    font.family: Theme.bodyFont
    font.pixelSize: Theme.fontSizeXs
    selectByMouse: true
    wrapMode: TextEdit.Wrap

    background: Rectangle {
        radius: Theme.radiusSmall
        color: Theme.bgControl
        border.width: 1
        border.color: root.invalid ? Theme.errorBorder : (root.activeFocus ? Theme.focusRing : Theme.inputBorder)
        Behavior on border.color { ColorAnimation { duration: Theme.motionFast } }
    }

    Accessible.role: Accessible.EditableText
    Accessible.name: accessibleName.length > 0
                     ? accessibleName
                     : (placeholderText.length > 0 ? placeholderText : "多行文本输入")
}
