# -*- coding: utf-8 -*-
"""邻区交互：点选要素、拉线显示、规划连点两个地图工具。

用到的都是 QGIS 官方推荐的公开 API：
- 地图交互：QgsMapToolEmitPoint（不自己处理投影，交给地图画布）；
- 临时图形：QgsRubberBand（不往工程里写临时图层，退出即清理）；
- 要素检索：QgsFeatureRequest 的矩形过滤 + 几何距离判断，点到哪层查哪层；
- CGI 精确定位：表达式过滤下推到数据提供者，不逐要素遍历大表。
"""
import math

from qgis.core import (
    QgsFeatureRequest,
    QgsGeometry,
    QgsPointXY,
    QgsRectangle,
    QgsRenderContext,
    QgsWkbTypes,
    QgsDistanceArea,
    QgsProject,
    QgsExpression,
)
from qgis.gui import QgsMapToolEmitPoint, QgsRubberBand
from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QColor
from qgis.PyQt.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QVBoxLayout,
    QLabel,
    QTableWidget,
    QTableWidgetItem,
    QHeaderView,
    QAbstractItemView,
)

from .utils import enum_member

PICK_TOLERANCE_PX = 8
COLOR_OUT = '#1f8fa6'
COLOR_IN = '#c46a1b'
COLOR_MAIN = '#2e7d32'
COLOR_BORDER = '#e53935'        # 邻区图形描边（红）
COLOR_BORDER_ALT = '#00b8d4'    # 原图形本身就是红色时的替代描边（青）


class FeatureRef(object):
    """被点中的一个小区的引用（图层 + 要素 + CGI + 显示名 + 中心点 + 几何）。"""

    __slots__ = ('layer', 'fid', 'cgi', 'name', 'point', 'geom')

    def __init__(self, layer, fid, cgi, name, point, geom=None):
        self.layer = layer
        self.fid = fid
        self.cgi = cgi
        self.name = name
        self.point = point
        self.geom = geom

    @property
    def key(self):
        return (self.layer.id(), self.fid)

    def label(self):
        return self.name or self.cgi


def _quoted_field(name):
    try:
        return QgsExpression.quotedColumnRef(name)       # QGIS >= 3.10
    except (AttributeError, TypeError):
        return '"%s"' % str(name).replace('"', '""')


def _quoted_value(text):
    try:
        return QgsExpression.quotedString(text)          # QGIS >= 3.10
    except (AttributeError, TypeError):
        return "'%s'" % str(text).replace('\\', '\\\\').replace("'", "''")


def _centroid(geom):
    try:
        c = geom.centroid().asPoint()
    except (AttributeError, RuntimeError):
        c = geom.boundingBox().center()
    return QgsPointXY(c.x(), c.y())


def _copy_geom(geom):
    """拷贝一份几何（元素引用会被下一次 getFeatures 复用，直接持有不安全）。"""
    try:
        return QgsGeometry(geom)
    except (TypeError, AttributeError):
        return geom


def is_reddish(color):
    """判断一个颜色是否已经偏红（用于避开"红色描边压在红色图形上看不出来"）。"""
    if color is None:
        return False
    try:
        r, g, b = color.red(), color.green(), color.blue()
    except AttributeError:
        return False
    return r >= 150 and r > g * 1.6 and r > b * 1.6


def symbol_color(layer, fid):
    """取要素当前渲染颜色（分类/单一符号都能取到），取不到返回 None。"""
    try:
        feat = layer.getFeature(fid)
        renderer = layer.renderer()
        if renderer is None:
            return None
        try:
            symbol = renderer.symbolForFeature(feat, QgsRenderContext())
        except (AttributeError, TypeError, RuntimeError):
            symbol = None
        if symbol is None:
            try:
                symbol = renderer.symbol()
            except (AttributeError, RuntimeError):
                symbol = None
        return symbol.color() if symbol is not None else None
    except (AttributeError, RuntimeError, KeyError):
        return None


def outline_color_for(layer, fid, default=COLOR_BORDER, alt=COLOR_BORDER_ALT):
    """邻区图形描边色：默认红；原图形本身已经是红色时换用青色，避免糊成一片。"""
    return alt if is_reddish(symbol_color(layer, fid)) else default


def fallback_cgi(layer, feat):
    """图层没有设 CGI 字段时的临时标识：图层名#要素ID。

    手动规划（未导入邻区数据）也要求"点得中"，不能因为没配 CGI 字段就点不动；
    这个标识只在当前规划清单里用于区分要素，导出时可据此回查图形。
    """
    try:
        name = layer.name()
    except (AttributeError, RuntimeError):
        name = ''
    return '%s#%s' % (name or '图层', feat.id())


def collect_features_at(canvas, point, layer_fields, tol_px=PICK_TOLERANCE_PX,
                        require_cgi=True):
    """收集点击位置附近的要素，按距离由近到远。

    layer_fields: [(layer, cgi_field, name_field), ...]
    require_cgi=False 时，未设 CGI 字段（或该要素 CGI 为空）的图形也参与点选，
    用 fallback_cgi() 生成临时标识——这是"不导入邻区数据也能手动规划"的前提。
    """
    try:
        mupp = canvas.mapUnitsPerPixel()
    except (AttributeError, RuntimeError):
        mupp = 0.0
    if not mupp or mupp <= 0:                       # 画布还没铺满时兜底，避免容差为 0 点不中
        try:
            mupp = canvas.extent().width() / max(canvas.width(), 1)
        except (AttributeError, RuntimeError):
            mupp = 1e-6
    tol = mupp * tol_px
    rect = QgsRectangle(point.x() - tol, point.y() - tol, point.x() + tol, point.y() + tol)
    probe = QgsGeometry.fromPointXY(point)
    found = []
    for layer, cgi_field, name_field in layer_fields:
        if layer is None or not layer.isValid():
            continue
        if require_cgi and not cgi_field:
            continue
        try:
            names = [f.name() for f in layer.fields()]
            has_name = bool(name_field) and name_field in names
            req = QgsFeatureRequest().setFilterRect(rect)
            for feat in layer.getFeatures(req):
                geom = feat.geometry()
                if geom is None or geom.isEmpty():
                    continue
                dist = geom.distance(probe)
                if dist > tol:
                    continue
                cgi = str(feat[cgi_field] or '').strip() if cgi_field else ''
                if not cgi:
                    if require_cgi:
                        continue
                    cgi = fallback_cgi(layer, feat)
                name = str(feat[name_field] or '').strip() if has_name else ''
                found.append((dist, FeatureRef(layer, feat.id(), cgi, name,
                                              _centroid(geom), _copy_geom(geom))))
        except (RuntimeError, KeyError, TypeError):
            continue
    found.sort(key=lambda item: item[0])
    return [item[1] for item in found]


def find_by_cgi(layer, cgi_field, cgi, name_field=''):
    """按 CGI 精确取要素（表达式过滤下推给数据提供者）。返回 FeatureRef 或 None。"""
    if layer is None or not cgi_field:
        return None
    expr = '%s = %s' % (_quoted_field(cgi_field), _quoted_value(cgi))
    try:
        req = QgsFeatureRequest().setFilterExpression(expr)
        names = [f.name() for f in layer.fields()]
        has_name = bool(name_field) and name_field in names
        for feat in layer.getFeatures(req):
            geom = feat.geometry()
            if geom is None or geom.isEmpty():
                return None
            name = str(feat[name_field] or '').strip() if has_name else ''
            return FeatureRef(layer, feat.id(), str(cgi), name, _centroid(geom),
                              _copy_geom(geom))
    except (RuntimeError, KeyError, TypeError):
        return None
    return None


def distance_meters(layer, p1, p2):
    """两点间距离（米）。优先椭球测距，失败退回平面距离。"""
    try:
        da = QgsDistanceArea()
        da.setSourceCrs(layer.crs(), QgsProject.instance().transformContext())
        da.setEllipsoid('WGS84')
        return float(da.measureLine(p1, p2))
    except (RuntimeError, AttributeError, ValueError):
        return math.hypot(p2.x() - p1.x(), p2.y() - p1.y())


def bearing_degrees(p1, p2):
    """从 p1 看向 p2 的方位角（0=正北，顺时针）。"""
    return (p1.azimuth(p2) + 360.0) % 360.0


class FeaturePickerDialog(QDialog):
    """重叠要素选择框：默认勾第一个，可「全选」一次性带走所有重叠图形。"""

    def __init__(self, features, parent=None, title='此处有多个图形'):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(460, 320)
        self._features = list(features)
        lay = QVBoxLayout(self)
        tip = QLabel('点击位置有 %d 个图形重叠，请选择要使用的图形（可多选）：' % len(self._features))
        tip.setWordWrap(True)
        lay.addWidget(tip)

        self.table = QTableWidget(len(self._features), 3)
        self.table.setHorizontalHeaderLabels(['图层', 'CGI', '名称'])
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        for row, ref in enumerate(self._features):
            item = QTableWidgetItem(ref.layer.name() if hasattr(ref.layer, 'name') else '')
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked if row == 0 else Qt.CheckState.Unchecked)
            self.table.setItem(row, 0, item)
            self.table.setItem(row, 1, QTableWidgetItem(ref.cgi))
            self.table.setItem(row, 2, QTableWidgetItem(ref.name or ''))
        lay.addWidget(self.table, 1)

        bb = QDialogButtonBox()
        self.btn_all = bb.addButton('全选', QDialogButtonBox.ButtonRole.ActionRole)
        self.btn_all.clicked.connect(self._select_all)
        bb.addButton(QDialogButtonBox.StandardButton.Ok)
        bb.addButton(QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

    def _select_all(self):
        for row in range(self.table.rowCount()):
            self.table.item(row, 0).setCheckState(Qt.CheckState.Checked)

    def selected_features(self):
        out = []
        for row in range(self.table.rowCount()):
            if self.table.item(row, 0).checkState() == Qt.CheckState.Checked:
                out.append(self._features[row])
        return out


def _new_band(canvas, is_point):
    """QgsRubberBand 的几何类型参数在 Qt5 / Qt6 里写法不同，逐级兼容。"""
    try:
        from qgis.core import Qgis
        return QgsRubberBand(canvas, Qgis.GeometryType.Point if is_point
                             else Qgis.GeometryType.Line)
    except (AttributeError, TypeError, ImportError):
        pass
    name = 'PointGeometry' if is_point else 'LineGeometry'
    value = enum_member(QgsWkbTypes, 'GeometryType', name)
    if value is None:
        return QgsRubberBand(canvas)
    return QgsRubberBand(canvas, value)


class _Bands(object):
    """拉线与高亮用的临时图形，统一在这里创建/清理，退出工具时一次收干净。"""

    def __init__(self, canvas):
        self.canvas = canvas
        self.lines = []
        self.points = []
        self.outlines = []

    def clear(self):
        for band in self.lines + self.points + self.outlines:
            try:
                scene = self.canvas.scene()
                if scene is not None:
                    scene.removeItem(band)
            except (AttributeError, RuntimeError):
                pass
            try:
                band.reset()
            except RuntimeError:
                pass
        self.lines = []
        self.points = []
        self.outlines = []

    def add_line(self, p1, p2, color, width=2):
        band = _new_band(self.canvas, False)
        band.setColor(QColor(color))
        band.setWidth(width)
        band.addGeometry(QgsGeometry.fromPolylineXY([p1, p2]), None)
        band.show()
        self.lines.append(band)
        return band

    def add_marker(self, point, color, square=False, size=9):
        band = _new_band(self.canvas, True)
        band.setColor(QColor(color))
        try:
            if square:
                band.setIcon(QgsRubberBand.IconType.ICON_SQUARE)
            else:
                band.setIcon(QgsRubberBand.IconType.ICON_CIRCLE)
        except AttributeError:
            band.setWidth(3)
        try:
            band.setIconSize(size)
        except AttributeError:
            pass
        band.addGeometry(QgsGeometry.fromPointXY(point), None)
        band.show()
        self.points.append(band)
        return band

    def add_outline(self, geom, color, width=3):
        """把要素的轮廓描出来（不填色），用于"这个图形就是命中的邻区"的高亮。"""
        if geom is None:
            return None
        try:
            if geom.isEmpty():
                return None
        except (AttributeError, RuntimeError):
            return None
        try:
            band = _new_band(self.canvas, False)
            band.setColor(QColor(color))
            band.setWidth(width)
            band.setFillColor(QColor(0, 0, 0, 0))
            band.addGeometry(geom, None)
            band.show()
        except (AttributeError, RuntimeError, TypeError):
            return None
        self.outlines.append(band)
        return band


class _BaseTool(QgsMapToolEmitPoint):
    def __init__(self, canvas, controller):
        super().__init__(canvas)
        self.controller = controller
        self.canvas = canvas

    def activate(self):
        super().activate()
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.controller.on_tool_activated(self)

    def deactivate(self):
        self.controller.on_tool_deactivated(self)
        super().deactivate()

    def canvasPressEvent(self, event):
        if event.button() == Qt.MouseButton.RightButton:
            self.controller.on_right_click(self)
            return
        if event.button() != Qt.MouseButton.LeftButton:
            return
        refs = self.controller.pick_at(self.toMapCoordinates(event.pos()), self)
        if refs is None:
            return
        self.handle(refs)

    def handle(self, refs):
        raise NotImplementedError


class NeighborShowTool(_BaseTool):
    """邻区显示：点图形 → 拉出它和邻区的连线；点别处自动清掉上一次的线。"""

    def handle(self, refs):
        self.controller.show_neighbors(refs)


class NeighborPlanTool(_BaseTool):
    """邻区规划：第一次点主小区，第二次点邻区，连续往复；右键取消当前一次选择。"""

    def __init__(self, canvas, controller):
        super().__init__(canvas, controller)
        self.mains = []

    def activate(self):
        self.mains = []
        super().activate()

    def handle(self, refs):
        if not self.mains:
            self.mains = refs
            self.controller.on_mains_picked(refs)
            return
        mains = self.mains
        self.mains = []
        self.controller.on_pair_picked(mains, refs)

    def cancel_current(self):
        self.mains = []
        self.controller.on_mains_cleared()
