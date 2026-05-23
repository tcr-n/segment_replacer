from pathlib import Path

from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QColor
from qgis.core import QgsGeometry, QgsPointXY, QgsWkbTypes
from qgis.gui import QgsMapTool, QgsRubberBand
import heapq
import math


class SegmentReplacerTool(QgsMapTool):
    STEP_START = 0
    STEP_END = 1
    STEP_DRAW = 2

    def __init__(self, iface, layer, feature, action=None):
        super().__init__(iface.mapCanvas())

        self.iface = iface
        self.canvas = iface.mapCanvas()
        self.layer = layer
        self.feature = feature
        self.action = action

        self.step = self.STEP_START

        geom = feature.geometry()

        if geom is None or geom.isEmpty():
            self.points = []
        elif geom.isMultipart():
            multi = geom.asMultiPolyline()
            self.points = list(multi[0]) if multi else []
        else:
            self.points = list(geom.asPolyline())

        self.start_cut = None
        self.end_cut = None

        # Nouveau tronçon, en CRS de la couche trace.
        self.drawn_points = []

        # Historique des tronçons routés, pour annuler avec Z.
        self.route_segments = []

        # Dernier clic de routage, en CRS carte.
        self.last_route_map_point = None
        self.last_route_layer = None

        # Cache des graphes par couche support.
        self.graph_cache = {}

        self.preview = QgsRubberBand(self.canvas, QgsWkbTypes.LineGeometry)
        self.preview.setColor(QColor(0, 170, 255, 230))
        self.preview.setWidth(6)

        self.removed_preview = QgsRubberBand(self.canvas, QgsWkbTypes.LineGeometry)
        self.removed_preview.setColor(QColor(0, 0, 0, 230))
        self.removed_preview.setWidth(7)

        if len(self.points) < 2:
            self.iface.messageBar().pushCritical(
                "Segment Editor",
                "La géométrie sélectionnée n'a pas assez de sommets."
            )
            self.deactivate()
            return

        self.iface.messageBar().pushInfo(
            "Segment Editor",
            f"{len(self.points)} sommets chargés. Clique le début du tronçon sur la trace."
        )

    def canvasReleaseEvent(self, event):
        trace_point = self.toLayerCoordinates(self.layer, event.pos())

        if event.button() == Qt.RightButton:
            if self.step == self.STEP_DRAW:
                self.validate()
            return

        if event.button() != Qt.LeftButton:
            return

        if self.step == self.STEP_START:
            self.start_cut = self.nearest_point_on_line(trace_point)

            if not self.start_cut:
                self.iface.messageBar().pushWarning(
                    "Segment Editor",
                    "Impossible de trouver le début sur la trace."
                )
                return

            self.step = self.STEP_END
            self.iface.messageBar().pushInfo(
                "Segment Editor",
                "Début OK. Clique la fin du tronçon sur la trace."
            )
            return

        if self.step == self.STEP_END:
            self.end_cut = self.nearest_point_on_line(trace_point)

            if not self.end_cut:
                self.iface.messageBar().pushWarning(
                    "Segment Editor",
                    "Impossible de trouver la fin sur la trace."
                )
                return

            if self.distance_xy(self.start_cut["point"], self.end_cut["point"]) < 0.000001:
                self.iface.messageBar().pushWarning(
                    "Segment Editor",
                    "Le début et la fin sont identiques. Sélectionne un point différent."
                )
                return

            self.step = self.STEP_DRAW
            self.show_removed_part()
            self.update_preview()

            self.iface.messageBar().pushInfo(
                "Segment Editor",
                "Dessine le nouveau tronçon : clic sur le réseau accroché = routage, Z annule le dernier tronçon, clic droit valide."
            )
            return

        if self.step == self.STEP_DRAW:
            self.add_routed_click(event)
            return

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            self.iface.messageBar().pushInfo(
                "Segment Editor",
                "Modification annulée."
            )
            self.deactivate()
            return

        if event.key() in (Qt.Key_Return, Qt.Key_Enter):
            if self.step == self.STEP_DRAW:
                self.validate()
            return

        # On évite Backspace/Delete pour ne pas supprimer l'entité QGIS sélectionnée.
        if event.key() == Qt.Key_Z:
            self.undo_last_route_segment()
            return

    def canvasMoveEvent(self, event):
        if self.step != self.STEP_DRAW:
            return

        match = self.canvas.snappingUtils().snapToMap(event.pos())

        if match.isValid():
            cursor_layer_point = self.map_point_to_trace_layer(match.point())
        else:
            cursor_layer_point = self.toLayerCoordinates(self.layer, event.pos())

        self.update_preview(QgsPointXY(cursor_layer_point))

    # ---------------------------------------------------------------------
    # Routage
    # ---------------------------------------------------------------------

    def add_routed_click(self, event):
        match = self.canvas.snappingUtils().snapToMap(event.pos())

        if not match.isValid():
            self.iface.messageBar().pushWarning(
                "Segment Editor",
                "Aucun accrochage trouvé. Active l'accrochage sur une couche ways/roads."
            )
            return

        support_layer = match.layer()
        snapped_map_point = QgsPointXY(match.point())

        if support_layer is None:
            self.iface.messageBar().pushWarning(
                "Segment Editor",
                "Accrochage trouvé, mais couche support introuvable."
            )
            return

        if self.last_route_map_point is None:
            self.last_route_map_point = snapped_map_point
            self.last_route_layer = support_layer

            first_trace_point = QgsPointXY(self.map_point_to_trace_layer(snapped_map_point))
            self.drawn_points.append(first_trace_point)
            self.route_segments.append([first_trace_point])
            self.update_preview()

            self.iface.messageBar().pushInfo(
                "Segment Editor",
                f"Point initial posé sur {support_layer.name()}."
            )
            return

        if support_layer.id() != self.last_route_layer.id():
            self.iface.messageBar().pushWarning(
                "Segment Editor",
                "Le point suivant doit être accroché sur la même couche support que le précédent."
            )
            return

        path_map_points = self.shortest_path_on_layer(
            support_layer,
            self.last_route_map_point,
            snapped_map_point
        )

        if not path_map_points:
            self.iface.messageBar().pushWarning(
                "Segment Editor",
                "Aucun chemin trouvé sur la couche support."
            )
            return

        segment_points = []

        for p in path_map_points[1:]:
            trace_p = QgsPointXY(self.map_point_to_trace_layer(p))
            self.drawn_points.append(trace_p)
            segment_points.append(trace_p)

        self.route_segments.append(segment_points)

        self.last_route_map_point = snapped_map_point
        self.last_route_layer = support_layer

        self.update_preview()

        self.iface.messageBar().pushInfo(
            "Segment Editor",
            f"Chemin ajouté : {len(path_map_points)} points."
        )

    def undo_last_route_segment(self):
        if self.step != self.STEP_DRAW or not self.route_segments:
            return

        last_segment = self.route_segments.pop()

        for _ in last_segment:
            if self.drawn_points:
                self.drawn_points.pop()

        if self.drawn_points:
            last_trace_point = self.drawn_points[-1]
            self.last_route_map_point = self.canvas.mapSettings().layerToMapCoordinates(
                self.layer,
                last_trace_point
            )
        else:
            self.last_route_map_point = None
            self.last_route_layer = None

        self.update_preview()

        self.iface.messageBar().pushInfo(
            "Segment Editor",
            "Dernier tronçon annulé."
        )

    def map_point_to_trace_layer(self, map_point):
        return self.canvas.mapSettings().mapToLayerCoordinates(
            self.layer,
            QgsPointXY(map_point)
        )

    # ---------------------------------------------------------------------
    # Graphe blindé :
    # - conversion des ways en CRS carte ;
    # - unaryUnion pour créer des nœuds aux intersections ;
    # - nœuds temporaires aux points cliqués ;
    # - Dijkstra sur le réseau nodé.
    # ---------------------------------------------------------------------

    def shortest_path_on_layer(self, support_layer, start_map_point, end_map_point):
        graph_data = self.get_graph_for_layer(support_layer)

        if not graph_data:
            return None

        base_graph = graph_data["graph"]
        base_coords = graph_data["coords"]
        edges = graph_data["edges"]

        graph = {k: list(v) for k, v in base_graph.items()}
        coords = dict(base_coords)

        start_node = self.insert_temporary_node(
            graph,
            coords,
            edges,
            QgsPointXY(start_map_point),
            "start"
        )

        end_node = self.insert_temporary_node(
            graph,
            coords,
            edges,
            QgsPointXY(end_map_point),
            "end"
        )

        if start_node is None or end_node is None:
            return None

        node_path = self.dijkstra(graph, start_node, end_node)

        if not node_path:
            return None

        result = []

        for node in node_path:
            x, y = coords[node]
            result.append(QgsPointXY(x, y))

        return result

    def get_graph_for_layer(self, support_layer):
        layer_id = support_layer.id()

        if layer_id in self.graph_cache:
            return self.graph_cache[layer_id]

        self.iface.messageBar().pushInfo(
            "Segment Editor",
            f"Construction du graphe topologique pour {support_layer.name()}..."
        )

        map_geoms = []

        for feat in support_layer.getFeatures():
            geom = feat.geometry()

            if geom is None or geom.isEmpty():
                continue

            if QgsWkbTypes.geometryType(geom.wkbType()) != QgsWkbTypes.LineGeometry:
                continue

            if geom.isMultipart():
                lines = geom.asMultiPolyline()
            else:
                lines = [geom.asPolyline()]

            for line in lines:
                if len(line) < 2:
                    continue

                map_points = [
                    self.canvas.mapSettings().layerToMapCoordinates(
                        support_layer,
                        QgsPointXY(p)
                    )
                    for p in line
                ]

                map_geoms.append(QgsGeometry.fromPolylineXY(map_points))

        if not map_geoms:
            return None

        # unaryUnion node les lignes : les intersections deviennent exploitables par le graphe.
        try:
            noded_geom = QgsGeometry.unaryUnion(map_geoms)
        except Exception:
            # Fallback : si unaryUnion plante, on route quand même sur les géométries brutes.
            noded_geom = QgsGeometry.collectGeometry(map_geoms)

        noded_lines = self.extract_lines(noded_geom)

        graph = {}
        coords = {}
        edges = []

        for line in noded_lines:
            if len(line) < 2:
                continue

            for i in range(len(line) - 1):
                a = QgsPointXY(line[i])
                b = QgsPointXY(line[i + 1])

                if self.distance_xy(a, b) == 0:
                    continue

                a_key = self.node_key(a)
                b_key = self.node_key(b)

                coords[a_key] = (a.x(), a.y())
                coords[b_key] = (b.x(), b.y())

                dist = self.distance_xy(a, b)

                graph.setdefault(a_key, []).append((b_key, dist))
                graph.setdefault(b_key, []).append((a_key, dist))

                edges.append((a_key, b_key))

        data = {
            "graph": graph,
            "coords": coords,
            "edges": edges
        }

        self.graph_cache[layer_id] = data

        self.iface.messageBar().pushInfo(
            "Segment Editor",
            f"Graphe prêt pour {support_layer.name()} : {len(coords)} nœuds, {len(edges)} segments."
        )

        return data

    def extract_lines(self, geom):
        if geom is None or geom.isEmpty():
            return []

        wkb_type = QgsWkbTypes.flatType(geom.wkbType())

        if wkb_type == QgsWkbTypes.LineString:
            return [geom.asPolyline()]

        if wkb_type == QgsWkbTypes.MultiLineString:
            return geom.asMultiPolyline()

        # GeometryCollection possible après unaryUnion.
        lines = []

        try:
            parts = geom.asGeometryCollection()
            for part in parts:
                lines.extend(self.extract_lines(part))
        except Exception:
            pass

        return lines

    def node_key(self, point):
        # Arrondi très fin pour éviter les micro-différences après unaryUnion,
        # sans fusionner des routes éloignées.
        return (round(point.x(), 9), round(point.y(), 9))

    def insert_temporary_node(self, graph, coords, edges, map_point, prefix):
        edge = self.nearest_edge(coords, edges, map_point)

        if edge is None:
            return None

        a_key, b_key, projected, dist_to_edge = edge

        temp_key = (prefix, round(projected.x(), 9), round(projected.y(), 9))

        coords[temp_key] = (projected.x(), projected.y())

        ax, ay = coords[a_key]
        bx, by = coords[b_key]

        a_pt = QgsPointXY(ax, ay)
        b_pt = QgsPointXY(bx, by)

        da = self.distance_xy(projected, a_pt)
        db = self.distance_xy(projected, b_pt)

        # Si le clic tombe quasiment sur un nœud existant, on réutilise ce nœud.
        if da < 0.000000001:
            return a_key

        if db < 0.000000001:
            return b_key

        graph.setdefault(temp_key, []).append((a_key, da))
        graph.setdefault(a_key, []).append((temp_key, da))

        graph.setdefault(temp_key, []).append((b_key, db))
        graph.setdefault(b_key, []).append((temp_key, db))

        return temp_key

    def nearest_edge(self, coords, edges, point):
        best = None

        for a_key, b_key in edges:
            ax, ay = coords[a_key]
            bx, by = coords[b_key]

            a = QgsPointXY(ax, ay)
            b = QgsPointXY(bx, by)

            projected = self.project_point_on_segment(point, a, b)
            dist = self.distance_xy(point, projected)

            if best is None or dist < best[3]:
                best = (a_key, b_key, projected, dist)

        return best

    def dijkstra(self, graph, start, end):
        queue = [(0, start)]
        distances = {start: 0}
        previous = {}

        while queue:
            current_dist, current = heapq.heappop(queue)

            if current == end:
                break

            if current_dist > distances.get(current, math.inf):
                continue

            for neighbor, weight in graph.get(current, []):
                new_dist = current_dist + weight

                if new_dist < distances.get(neighbor, math.inf):
                    distances[neighbor] = new_dist
                    previous[neighbor] = current
                    heapq.heappush(queue, (new_dist, neighbor))

        if end not in distances:
            return None

        path = [end]

        while path[-1] != start:
            path.append(previous[path[-1]])

        path.reverse()
        return path

    # ---------------------------------------------------------------------
    # Découpe de la trace originale
    # ---------------------------------------------------------------------

    def distance_xy(self, a, b):
        dx = a.x() - b.x()
        dy = a.y() - b.y()
        return (dx * dx + dy * dy) ** 0.5

    def nearest_point_on_line(self, clicked_point):
        best = None

        for i in range(len(self.points) - 1):
            a = QgsPointXY(self.points[i])
            b = QgsPointXY(self.points[i + 1])

            projected = self.project_point_on_segment(clicked_point, a, b)
            dist = self.distance_xy(clicked_point, projected)

            if best is None or dist < best["dist"]:
                best = {
                    "segment_index": i,
                    "point": projected,
                    "dist": dist
                }

        return best

    def project_point_on_segment(self, p, a, b):
        ax = a.x()
        ay = a.y()
        bx = b.x()
        by = b.y()
        px = p.x()
        py = p.y()

        dx = bx - ax
        dy = by - ay

        if dx == 0 and dy == 0:
            return QgsPointXY(a)

        t = ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)
        t = max(0, min(1, t))

        return QgsPointXY(
            ax + t * dx,
            ay + t * dy
        )

    def ordered_cuts(self):
        s = self.start_cut
        e = self.end_cut

        if s["segment_index"] < e["segment_index"]:
            return s, e, False

        if s["segment_index"] > e["segment_index"]:
            return e, s, True

        seg_start = QgsPointXY(self.points[s["segment_index"]])
        ds = self.distance_xy(seg_start, s["point"])
        de = self.distance_xy(seg_start, e["point"])

        if ds <= de:
            return s, e, False

        return e, s, True

    def show_removed_part(self):
        self.removed_preview.reset(QgsWkbTypes.LineGeometry)

        start, end, reversed_order = self.ordered_cuts()

        start_i = start["segment_index"]
        end_i = end["segment_index"]

        pts = [QgsPointXY(start["point"])]

        for i in range(start_i + 1, end_i + 1):
            pts.append(QgsPointXY(self.points[i]))

        pts.append(QgsPointXY(end["point"]))

        if len(pts) >= 2:
            geom = QgsGeometry.fromPolylineXY(pts)
            self.removed_preview.setToGeometry(geom, self.layer)

    def update_preview(self, cursor_point=None):
        self.preview.reset(QgsWkbTypes.LineGeometry)

        if not self.start_cut or not self.end_cut:
            return

        pts = [
            QgsPointXY(self.start_cut["point"]),
            *self.drawn_points
        ]

        if cursor_point is not None:
            pts.append(QgsPointXY(cursor_point))

        pts.append(QgsPointXY(self.end_cut["point"]))

        if len(pts) >= 2:
            geom = QgsGeometry.fromPolylineXY(pts)
            self.preview.setToGeometry(geom, self.layer)

    def build_new_geometry(self):
        start, end, reversed_order = self.ordered_cuts()

        start_i = start["segment_index"]
        end_i = end["segment_index"]

        before = [QgsPointXY(p) for p in self.points[:start_i + 1]]
        after = [QgsPointXY(p) for p in self.points[end_i + 1:]]

        replacement = [
            QgsPointXY(start["point"]),
            *self.drawn_points,
            QgsPointXY(end["point"])
        ]

        if reversed_order:
            replacement = list(reversed(replacement))

        new_points = before + replacement + after

        return QgsGeometry.fromPolylineXY(new_points)

    def validate(self):
        if not self.start_cut or not self.end_cut:
            return

        new_geom = self.build_new_geometry()

        if new_geom is None or new_geom.isEmpty():
            self.iface.messageBar().pushCritical(
                "Segment Editor",
                "La nouvelle géométrie est vide."
            )
            return

        if not self.layer.isEditable():
            self.layer.startEditing()

        self.layer.beginEditCommand("Remplacement d'un tronçon de trace")

        ok = self.layer.changeGeometry(
            self.feature.id(),
            new_geom
        )

        if ok:
            self.layer.endEditCommand()
            self.layer.triggerRepaint()

            self.iface.messageBar().pushSuccess(
                "Segment Editor",
                "Tronçon remplacé. Pense à sauvegarder la couche."
            )

            self.deactivate()

        else:
            self.layer.destroyEditCommand()
            self.iface.messageBar().pushCritical(
                "Segment Editor",
                "Impossible de modifier la géométrie."
            )

    def deactivate(self):
        if self.preview:
            self.preview.reset(QgsWkbTypes.LineGeometry)

        if self.removed_preview:
            self.removed_preview.reset(QgsWkbTypes.LineGeometry)

        if self.action:
            self.action.setChecked(False)

        if self.canvas.mapTool() == self:
            self.canvas.unsetMapTool(self)

        super().deactivate()