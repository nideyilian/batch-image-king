import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

Text {
    property bool hovered: false
    color: hovered ? Theme.textPrimary : Theme.textSecondary
    font.family: Theme.bodyFont
    font.pixelSize: Theme.fontSizeSm
    verticalAlignment: Text.AlignVCenter
}
