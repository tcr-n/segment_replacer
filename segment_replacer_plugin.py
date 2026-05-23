from qgis.PyQt.QtWidgets import QAction, QMessageBox
from qgis.core import QgsWkbTypes
from .segment_replacer_tool import SegmentReplacerTool


class SegmentReplacerPlugin:
    def __init__(self, iface):
        self.iface = iface
        self.canvas = iface.mapCanvas()
        self.action = None
        self.tool = None

    def initGui(self):
        self.action = QAction(
            "Segment Editor",
            self.iface.mainWindow()
        )

        self.action.setCheckable(True)
        self.action.triggered.connect(self.activate)

        self.iface.addToolBarIcon(self.action)
        self.iface.addPluginToVectorMenu(
            "Segment Editor",
            self.action
        )

    def unload(self):
        if self.action:
            self.iface.removePluginVectorMenu(
                "Segment Editor",
                self.action
            )
            self.iface.removeToolBarIcon(self.action)

    def activate(self):
        layer = self.iface.activeLayer()

        if not layer:
            QMessageBox.warning(
                None,
                "Segment Editor",
                "Sélectionne une couche ligne."
            )
            self.action.setChecked(False)
            return

        if QgsWkbTypes.geometryType(layer.wkbType()) != QgsWkbTypes.LineGeometry:
            QMessageBox.warning(
                None,
                "Segment Editor",
                "La couche active doit être de type ligne."
            )
            self.action.setChecked(False)
            return

        selected = layer.selectedFeatures()

        if len(selected) != 1:
            QMessageBox.warning(
                None,
                "Segment Editor",
                "Sélectionne exactement une seule entité."
            )
            self.action.setChecked(False)
            return

        self.tool = SegmentReplacerTool(
            self.iface,
            layer,
            selected[0],
            self.action
        )

        self.canvas.setMapTool(self.tool)
        self.iface.messageBar().pushInfo(
            "Segment Editor",
            "Outil activé. Clique le début du tronçon sur la trace."
        )
