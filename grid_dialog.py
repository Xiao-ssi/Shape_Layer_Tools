# -*- coding: utf-8 -*-
"""制作栅格图层：对话框、地图框选工具与「栅格包含哪些点」查询界面。

- 「生成栅格」页：按区域图层或地图框选范围，设置每个栅格大小（默认 50 米）生成栅格图层；
- 「查询包含的点」页：选栅格图层与点图层，列出每个栅格包含哪些点（按栅格汇总 / 按点明细两页签）；
- 地图框选用 QgsMapToolEmitPoint 派生工具自绘画框，松开左键出范围，右键取消；
  工具切换/对话框关闭时恢复原工具，且都延后到事件栈外执行，避免 setMapTool 重入。
"""
import os

from qgis.core import (
    QgsGeometry,
    QgsProject,
    QgsRectangle,
    QgsVectorLayer,
    QgsWkbTypes,
)
from qgis.gui import QgsMapToolEmitPoint, QgsRubberBand
from qgis.PyQt.QtCore import Qt, QTimer, pyqtSignal
from qgis.PyQt.QtGui import QColor
from qgis.PyQt.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QProgressDialog,
    QPushButton,
    QRadioButton,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from . import cell_data
from . import grid_tool
from .utils import enum_member, session_get, session_set

LOG_TAG = 'Shape_Layer_Tools'
SESSION = 'grid'
TARGET_PADDING = 0.2


def _new_polygon_band(canvas):
    """QgsRubberBand 的面几何类型：Qt5 / Qt6 / 各 QGIS 版本逐级兼容。"""
    try:
        from qgis.core import Qgis as _Qgis
        return QgsRubberBand(canvas, _Qgis.GeometryType.Polygon)
    except (AttributeError, TypeError, ImportError):
        pass
    value = enum_member(QgsWkbTypes, 'GeometryType', 'PolygonGeometry')
    if value is None:
        return QgsRubberBand(canvas)
    return QgsRubberBand(canvas, value)


class ExtentPickTool(QgsMapToolEmitPoint):
    """在地图上按住左键拖出矩形范围；松开左键发 extentPicked，右键发 cancelled。"""

    extentPicked = pyqtSignal(object)
    cancelled = pyqtSignal()

    def __init__(self, canvas):
        super().__init__(canvas)
        self.canvas = canvas
        self._start = None
        self._dragging = False
        self._band = None

    def activate(self):
        super().activate()
        self.setCursor(Qt.CursorShape.CrossCursor)

    def deactivate(self):
        self._clear_band()
        self._dragging = False
        self._start = None
        super().deactivate()

    def canvasPressEvent(self, event):
        if event.button() == Qt.MouseButton.RightButton:
            self._clear_band()
            self._dragging = False
            self._start = None
            self.cancelled.emit()
            return
        if event.button() != Qt.MouseButton.LeftButton:
            return
        self._start = self.toMapCoordinates(event.pos())
        self._dragging = True
        self._draw_band(self._start, self._start)

    def canvasMoveEvent(self, event):
        if not self._dragging or self._start is None:
            return
        self._draw_band(self._start, self.toMapCoordinates(event.pos()))

    def canvasReleaseEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton or not self._dragging:
            return
        self._dragging = False
        start = self._start
        self._start = None
        end = self.toMapCoordinates(event.pos())
        self._clear_band()
        if start is None:
            return
        x0, x1 = min(start.x(), end.x()), max(start.x(), end.x())
        y0, y1 = min(start.y(), end.y()), max(start.y(), end.y())
        if x1 - x0 <= 0 or y1 - y0 <= 0:
            self.cancelled.emit()
            return
        try:
            rect = QgsRectangle(x0, y0, x1, y1)
        except (AttributeError, RuntimeError, TypeError):
            return
        self.extentPicked.emit(rect)

    def _draw_band(self, a, b):
        self._clear_band()
        try:
            rect = QgsRectangle(min(a.x(), b.x()), min(a.y(), b.y()),
                                max(a.x(), b.x()), max(a.y(), b.y()))
            geom = QgsGeometry.fromRect(rect)
            if geom is None:
                return
            band = _new_polygon_band(self.canvas)
            band.setColor(QColor('#2f6fb3'))
            band.setFillColor(QColor(47, 111, 179, 50))
            band.setWidth(2)
            band.addGeometry(geom, None)
            band.show()
            self._band = band
        except (AttributeError, RuntimeError, TypeError):
            self._band = None

    def _clear_band(self):
        band = self._band
        self._band = None
        if band is None:
            return
        try:
            scene = self.canvas.scene()
            if scene is not None:
                scene.removeItem(band)
        except (AttributeError, RuntimeError):
            pass
        try:
            band.reset()
        except (AttributeError, RuntimeError):
            pass


class GridDialog(QDialog):
    """制作栅格图层 + 查询栅格包含的点。"""

    TABLE_LIMIT = 5000

    def __init__(self, iface, parent=None):
        super().__init__(parent)
        self.iface = iface
        self.setWindowTitle('制作栅格图层')
        self.resize(800, 760)
        self._extent_rect = None
        self._extent_band = None
        self._grid_layer = None
        self._query = None
        self._tool = None
        self._prev_tool = None
        self._layer_sig = None
        self._build_ui()
        self._restore_session()
        self.refresh_layers()

    # ------------------------------------------------------------------ 界面

    def _build_ui(self):
        root = QVBoxLayout(self)
        self.tabs = QTabWidget()
        self.tabs.addTab(self._build_generate_tab(), '生成栅格')
        self.tabs.addTab(self._build_query_tab(), '查询包含的点')
        root.addWidget(self.tabs, 1)

        bottom = QHBoxLayout()
        self.btn_export = QPushButton('导出栅格图层...')
        self.btn_export.setToolTip('导出最近一次生成的栅格图层：GPKG / SHP 含几何与属性，xlsx / csv 为属性表')
        self.btn_export.setEnabled(False)
        self.btn_export.clicked.connect(self.on_export)
        btn_close = QPushButton('关闭')
        btn_close.clicked.connect(self.reject)
        bottom.addWidget(self.btn_export)
        bottom.addStretch()
        bottom.addWidget(btn_close)
        root.addLayout(bottom)

    def _build_generate_tab(self):
        page = QWidget()
        lay = QVBoxLayout(page)

        gb_range = QGroupBox('1. 选择范围')
        v_range = QVBoxLayout(gb_range)

        row1 = QHBoxLayout()
        self.rb_layer = QRadioButton('按区域图层')
        self.cmb_layer = QComboBox()
        self.cmb_layer.setMinimumWidth(200)
        self.btn_refresh_layer = QPushButton('刷新')
        row1.addWidget(self.rb_layer)
        row1.addWidget(self.cmb_layer, 1)
        row1.addWidget(self.btn_refresh_layer)
        v_range.addLayout(row1)

        row2 = QHBoxLayout()
        self.rb_box = QRadioButton('框选地图范围')
        self.btn_pick = QPushButton('框选地图范围')
        self.lbl_extent = QLabel('尚未框选')
        self.lbl_extent.setStyleSheet('color:#666;')
        self.lbl_extent.setWordWrap(True)
        row2.addWidget(self.rb_box)
        row2.addWidget(self.btn_pick)
        row2.addWidget(self.lbl_extent, 1)
        v_range.addLayout(row2)

        grp = QButtonGroup(self)
        grp.addButton(self.rb_layer)
        grp.addButton(self.rb_box)
        self.rb_layer.setChecked(True)

        hint = QLabel(
            '按区域图层：取面图层全部要素合并后的范围，超出区域边界的栅格会沿区域边界裁剪，只保留区域内部分。\n'
            '框选地图范围：点「框选地图范围」后在地图上按住左键拖出矩形（右键取消），网格按当前地图坐标系生成，'
            '超出框选范围的栅格同样裁剪。')
        hint.setWordWrap(True)
        hint.setStyleSheet('color:#888;')
        v_range.addWidget(hint)
        lay.addWidget(gb_range)

        gb_set = QGroupBox('2. 栅格设置')
        f_set = QFormLayout(gb_set)
        self.spin_size = QDoubleSpinBox()
        self.spin_size.setRange(grid_tool.MIN_CELL_M, grid_tool.MAX_CELL_M)
        self.spin_size.setDecimals(1)
        self.spin_size.setSingleStep(10.0)
        self.spin_size.setValue(grid_tool.DEFAULT_CELL_M)
        self.spin_size.setSuffix(' 米')
        f_set.addRow('每个栅格大小：', self.spin_size)
        self.lbl_est = QLabel('—')
        self.lbl_est.setWordWrap(True)
        self.lbl_est.setStyleSheet('color:#666;')
        f_set.addRow('预计栅格数：', self.lbl_est)
        lay.addWidget(gb_set)

        self.lbl_status = QLabel('选好范围与栅格大小后，点「生成栅格图层」。')
        self.lbl_status.setStyleSheet('color:#666;')
        self.lbl_status.setWordWrap(True)
        lay.addWidget(self.lbl_status)
        lay.addStretch(1)

        row_btn = QHBoxLayout()
        self.btn_generate = QPushButton('生成栅格图层')
        self.btn_generate.setMinimumHeight(32)
        self.btn_generate.clicked.connect(self.on_generate)
        row_btn.addStretch()
        row_btn.addWidget(self.btn_generate)
        lay.addLayout(row_btn)

        self.rb_layer.toggled.connect(self._on_mode_changed)
        self.rb_box.toggled.connect(self._on_mode_changed)
        self.cmb_layer.currentIndexChanged.connect(self._update_estimate)
        self.spin_size.valueChanged.connect(self._update_estimate)
        self.btn_refresh_layer.clicked.connect(self.refresh_layers)
        self.btn_pick.clicked.connect(self.on_pick_extent)
        return page

    def _build_query_tab(self):
        page = QWidget()
        lay = QVBoxLayout(page)

        gb_set = QGroupBox('查询设置')
        f_set = QFormLayout(gb_set)
        self.cmb_grid = QComboBox()
        self.cmb_points = QComboBox()
        f_set.addRow('栅格图层：', self.cmb_grid)
        f_set.addRow('点图层：', self.cmb_points)
        hint = QLabel('点图层按点坐标判断；面/线图层按几何中心点判断。落在两个栅格公共边上的点，'
                      '归入行号、列号靠前（栅格ID 较小）的那个栅格；坐标会转到栅格图层的坐标系参与判断。')
        hint.setWordWrap(True)
        hint.setStyleSheet('color:#888;')
        f_set.addRow('', hint)
        row = QHBoxLayout()
        self.chk_empty = QCheckBox('汇总里列出无点的栅格')
        self.btn_query = QPushButton('查询包含的点')
        self.btn_query.clicked.connect(self.on_query)
        row.addWidget(self.chk_empty)
        row.addStretch()
        row.addWidget(self.btn_query)
        f_set.addRow('', row)
        lay.addWidget(gb_set)

        self.lbl_qstatus = QLabel('先在「生成栅格」页生成栅格，或直接选一个栅格图层。')
        self.lbl_qstatus.setStyleSheet('color:#666;')
        self.lbl_qstatus.setWordWrap(True)
        lay.addWidget(self.lbl_qstatus)

        self.res_tabs = QTabWidget()
        self.tbl_cells = self._new_table(grid_tool.GRID_QUERY_CELL_HEADER)
        self.tbl_points = self._new_table(grid_tool.GRID_QUERY_POINT_HEADER)
        self.res_tabs.addTab(self.tbl_cells, '按栅格汇总')
        self.res_tabs.addTab(self.tbl_points, '按点明细')
        lay.addWidget(self.res_tabs, 1)

        row2 = QHBoxLayout()
        self.btn_export_result = QPushButton('导出当前表...')
        self.btn_export_result.setEnabled(False)
        self.btn_export_result.clicked.connect(self.on_export_result)
        tip = QLabel('导出当前页签的表格（xlsx / csv）；双击任意一行可定位到对应栅格。')
        tip.setStyleSheet('color:#888;')
        tip.setWordWrap(True)
        row2.addWidget(self.btn_export_result)
        row2.addWidget(tip, 1)
        lay.addLayout(row2)
        return page

    def _new_table(self, header):
        table = QTableWidget(0, len(header))
        table.setHorizontalHeaderLabels(header)
        table.verticalHeader().setVisible(False)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        header_view = table.horizontalHeader()
        for i in range(len(header) - 1):
            header_view.setSectionResizeMode(i, QHeaderView.ResizeMode.ResizeToContents)
        header_view.setSectionResizeMode(len(header) - 1, QHeaderView.ResizeMode.Stretch)
        table.cellDoubleClicked.connect(self._on_cell_double_clicked)
        return table

    # ------------------------------------------------------------------ 会话与图层

    def _restore_session(self):
        try:
            size = float(session_get(SESSION, 'size', grid_tool.DEFAULT_CELL_M))
        except (TypeError, ValueError):
            size = grid_tool.DEFAULT_CELL_M
        if size < grid_tool.MIN_CELL_M or size > grid_tool.MAX_CELL_M:
            size = grid_tool.DEFAULT_CELL_M
        self.spin_size.setValue(size)
        self.chk_empty.setChecked(bool(session_get(SESSION, 'include_empty', False)))
        if session_get(SESSION, 'mode', 'layer') == 'box':
            self.rb_box.setChecked(True)
        else:
            self.rb_layer.setChecked(True)

    def _save_session(self):
        session_set(SESSION, 'size', self.spin_size.value())
        session_set(SESSION, 'mode', 'layer' if self.rb_layer.isChecked() else 'box')
        session_set(SESSION, 'layer_id', self.cmb_layer.currentData() or '')
        session_set(SESSION, 'grid_id', self.cmb_grid.currentData() or '')
        session_set(SESSION, 'point_id', self.cmb_points.currentData() or '')
        session_set(SESSION, 'include_empty', self.chk_empty.isChecked())

    def _layers_signature(self):
        items = []
        try:
            layers = QgsProject.instance().mapLayers().values()
        except (AttributeError, RuntimeError):
            layers = []
        for ly in layers:
            if not isinstance(ly, QgsVectorLayer):
                continue
            try:
                items.append((ly.id(), ly.name(), str(ly.geometryType())))
            except (AttributeError, RuntimeError):
                continue
        return tuple(sorted(items))

    def _split_layers(self):
        """(面图层, 点图层, 其它几何图层) 三个列表，保持工程里的图层顺序。"""
        poly_type = grid_tool.polygon_geometry_type()
        point_type = grid_tool.point_geometry_type()
        polys, points, others = [], [], []
        try:
            layers = list(QgsProject.instance().mapLayers().values())
        except (AttributeError, RuntimeError):
            layers = []
        for ly in layers:
            if not isinstance(ly, QgsVectorLayer):
                continue
            try:
                if not ly.isValid():
                    continue
                gtype = ly.geometryType()
            except (AttributeError, RuntimeError):
                continue
            if gtype == poly_type:
                polys.append(ly)
            if gtype == point_type:
                points.append(ly)
            else:
                others.append(ly)
        return polys, points, others

    def refresh_layers(self):
        self._layer_sig = self._layers_signature()
        prev_layer = self.cmb_layer.currentData() or session_get(SESSION, 'layer_id', '')
        prev_grid = self.cmb_grid.currentData() or session_get(SESSION, 'grid_id', '')
        prev_point = self.cmb_points.currentData() or session_get(SESSION, 'point_id', '')
        polys, points, others = self._split_layers()

        self.cmb_layer.blockSignals(True)
        self.cmb_layer.clear()
        for ly in polys:
            self.cmb_layer.addItem(ly.name(), ly.id())
        if polys:
            idx = self.cmb_layer.findData(prev_layer)
            self.cmb_layer.setCurrentIndex(idx if idx >= 0 else 0)
        else:
            self.cmb_layer.addItem('（工程里没有面图层）', '')
        self.cmb_layer.blockSignals(False)
        self.rb_layer.setEnabled(bool(polys))
        if not polys and self.rb_layer.isChecked():
            self.rb_box.setChecked(True)

        self._fill_grid_combo(prev_grid, polys)

        self.cmb_points.blockSignals(True)
        self.cmb_points.clear()
        for ly in points + others:
            self.cmb_points.addItem(ly.name(), ly.id())
        if self.cmb_points.count() > 0:
            idx = self.cmb_points.findData(prev_point)
            self.cmb_points.setCurrentIndex(idx if idx >= 0 else 0)
        self.cmb_points.blockSignals(False)

        self._on_mode_changed()
        self._refresh_extent_label()

    def _fill_grid_combo(self, select_id=None, polys=None):
        if polys is None:
            polys = self._split_layers()[0]
        cur = select_id or self.cmb_grid.currentData() or session_get(SESSION, 'grid_id', '')
        self.cmb_grid.blockSignals(True)
        self.cmb_grid.clear()
        first_marked = ''
        for ly in polys:
            marked = grid_tool.is_grid_layer(ly)
            self.cmb_grid.addItem(ly.name() + ('（栅格）' if marked else ''), ly.id())
            if marked and not first_marked:
                first_marked = ly.id()
        target = cur or first_marked
        idx = self.cmb_grid.findData(target) if target else -1
        if idx < 0 and self.cmb_grid.count() > 0:
            idx = 0
        if idx >= 0:
            self.cmb_grid.setCurrentIndex(idx)
        self.cmb_grid.blockSignals(False)

    def _current_by_id(self, combo):
        lid = combo.currentData()
        if not lid:
            return None
        try:
            ly = QgsProject.instance().mapLayer(lid)
        except (AttributeError, RuntimeError):
            return None
        return ly if isinstance(ly, QgsVectorLayer) else None

    def _current_layer(self):
        return self._current_by_id(self.cmb_layer)

    def _current_grid_layer(self):
        return self._current_by_id(self.cmb_grid)

    def _current_point_layer(self):
        return self._current_by_id(self.cmb_points)

    # ------------------------------------------------------------------ 范围与预估

    def _on_mode_changed(self, _checked=False):
        layer_mode = self.rb_layer.isChecked()
        self.cmb_layer.setEnabled(layer_mode)
        self.btn_refresh_layer.setEnabled(layer_mode)
        self.btn_pick.setEnabled(not layer_mode)
        if layer_mode and self._tool is not None:
            self._restore_prev_tool()
        self._sync_extent_band()
        self._update_estimate()

    def _canvas_crs(self):
        try:
            canvas = self.iface.mapCanvas()
            if canvas is None:
                return None
            return canvas.mapSettings().destinationCrs()
        except (AttributeError, RuntimeError):
            return None

    def _refresh_extent_label(self):
        rect = self._extent_rect
        if rect is None:
            self.lbl_extent.setText('尚未框选')
            return
        crs = self._canvas_crs()
        width_m, height_m = grid_tool.extent_size_m(rect, crs)
        text = '已框选：约 %.0f 米 × %.0f 米' % (width_m, height_m)
        if grid_tool.is_geographic_crs(crs):
            text += '（经度 %.6f~%.6f，纬度 %.6f~%.6f）' % (
                rect.xMinimum(), rect.xMaximum(), rect.yMinimum(), rect.yMaximum())
        else:
            text += '（X %.1f~%.1f，Y %.1f~%.1f）' % (
                rect.xMinimum(), rect.xMaximum(), rect.yMinimum(), rect.yMaximum())
        text += '，地图上橙色虚线框为框选范围'
        self.lbl_extent.setText(text)

    def _clear_extent_band(self):
        band = self._extent_band
        self._extent_band = None
        if band is None:
            return
        try:
            canvas = self.iface.mapCanvas()
            if canvas is not None:
                scene = canvas.scene()
                if scene is not None:
                    scene.removeItem(band)
        except (AttributeError, RuntimeError):
            pass
        try:
            band.reset()
        except (AttributeError, RuntimeError):
            pass

    def _sync_extent_band(self):
        """在画布上常驻标出已框选范围（橙色虚线框），方便确认选得是否合理。"""
        self._clear_extent_band()
        if self._extent_rect is None or not self.rb_box.isChecked():
            return
        try:
            canvas = self.iface.mapCanvas()
            if canvas is None:
                return
            geom = QgsGeometry.fromRect(QgsRectangle(self._extent_rect))
            if geom is None or geom.isEmpty():
                return
            band = _new_polygon_band(canvas)
            if band is None:
                return
            band.setColor(QColor('#d84315'))
            band.setFillColor(QColor(216, 67, 21, 36))
            band.setWidth(2)
            try:
                band.setLineStyle(enum_member(Qt, 'PenStyle', 'DashLine'))
            except (AttributeError, RuntimeError, TypeError):
                pass
            band.addGeometry(geom, None)
            band.show()
            self._extent_band = band
        except (AttributeError, RuntimeError, TypeError):
            self._extent_band = None

    def _set_est(self, text, color='#666'):
        self.lbl_est.setText(text)
        self.lbl_est.setStyleSheet('color:%s;' % color)

    def _update_estimate(self, *_args):
        if not hasattr(self, 'lbl_est'):
            return
        try:
            layer_mode = self.rb_layer.isChecked()
            crs = None
            if layer_mode:
                layer = self._current_layer()
                if layer is None:
                    self._set_est('请选择区域图层')
                    return
                extent = layer.extent()
                if extent is None or extent.isEmpty():
                    self._set_est('该图层没有有效范围', '#b71c1c')
                    return
                minx, miny = extent.xMinimum(), extent.yMinimum()
                maxx, maxy = extent.xMaximum(), extent.yMaximum()
                crs = layer.crs()
            else:
                if self._extent_rect is None:
                    self._set_est('尚未框选地图范围')
                    return
                minx, miny = self._extent_rect.xMinimum(), self._extent_rect.yMinimum()
                maxx, maxy = self._extent_rect.xMaximum(), self._extent_rect.yMaximum()
                crs = self._canvas_crs()
            cell_m = float(self.spin_size.value())
            geographic = grid_tool.is_geographic_crs(crs)
            factor = 1.0 if geographic else grid_tool.meters_to_units_factor(crs)
            step_x, step_y, _area = grid_tool.cell_steps(geographic, cell_m, (miny + maxy) / 2.0, factor)
            _ox, _oy, cols, rows = grid_tool.grid_layout(minx, miny, maxx, maxy, step_x, step_y)
            total = cols * rows
            if total <= 0:
                self._set_est('范围过小，切不出栅格', '#b71c1c')
            elif total > grid_tool.MAX_CELLS:
                self._set_est('预计 %s 个栅格（%d 列 × %d 行），超过上限 %s 个，请增大栅格大小或缩小范围'
                              % ('{:,}'.format(total), cols, rows, '{:,}'.format(grid_tool.MAX_CELLS)),
                              '#b71c1c')
            elif total > grid_tool.WARN_CELLS:
                self._set_est('预计 %s 个栅格（%d 列 × %d 行），数量较多，生成可能较慢'
                              % ('{:,}'.format(total), cols, rows), '#e65100')
            else:
                self._set_est('预计约 %s 个栅格（%d 列 × %d 行）' % ('{:,}'.format(total), cols, rows))
        except grid_tool.GridError as exc:
            self._set_est(str(exc), '#b71c1c')
        except (AttributeError, RuntimeError, TypeError, ValueError) as exc:
            self._set_est('无法预估栅格数：%s' % exc, '#b71c1c')

    # ------------------------------------------------------------------ 地图框选

    def on_pick_extent(self):
        if not self.rb_box.isChecked():
            self.rb_box.setChecked(True)
        canvas = self.iface.mapCanvas()
        if canvas is None:
            QMessageBox.warning(self, '提示', '当前没有地图画布。')
            return
        if self._tool is not None:
            self._restore_prev_tool()
        try:
            self._prev_tool = canvas.mapTool()
        except (AttributeError, RuntimeError):
            self._prev_tool = None
        tool = ExtentPickTool(canvas)
        tool.extentPicked.connect(self._on_extent_picked)
        tool.cancelled.connect(self._on_pick_cancelled)
        try:
            canvas.setMapTool(tool)
        except (AttributeError, RuntimeError):
            return
        self._tool = tool
        self._clear_extent_band()        # 重新框选时先收起旧范围框，拖动中只显示新矩形
        self.btn_pick.setText('请在地图上按住左键拖出矩形（右键取消）')
        self.lbl_extent.setText('框选中…')
        self.lbl_status.setText('在地图上按住左键拖出矩形范围：松开左键生效，右键取消。')

    def _on_extent_picked(self, rect):
        self._extent_rect = QgsRectangle(rect)
        QTimer.singleShot(0, self._restore_prev_tool)       # 不在工具信号栈里直接 setMapTool
        self._refresh_extent_label()
        self._sync_extent_band()
        self._update_estimate()
        self.lbl_status.setText('已框选地图范围（地图上橙色虚线框标出），确认无误后点「生成栅格图层」；'
                                '不满意可再次框选调整。')

    def _on_pick_cancelled(self):
        QTimer.singleShot(0, self._restore_prev_tool)
        self._sync_extent_band()         # 取消框选后恢复显示上一次已选范围
        self._refresh_extent_label()
        self.lbl_status.setText('已取消框选。')

    def _restore_prev_tool(self):
        tool = self._tool
        self._tool = None
        prev = self._prev_tool
        self._prev_tool = None
        if tool is not None:
            try:
                canvas = self.iface.mapCanvas()
                if canvas is not None and canvas.mapTool() is tool:
                    if prev is not None:
                        canvas.setMapTool(prev)
                    else:
                        canvas.unsetMapTool(tool)
                    canvas.refresh()
            except (AttributeError, RuntimeError):
                pass
        try:
            self.btn_pick.setText('框选地图范围')
        except (AttributeError, RuntimeError):
            pass

    # ------------------------------------------------------------------ 生成

    def _confirm_many(self, total, cols, rows):
        answer = QMessageBox.question(
            self, '数量较多',
            '预计约 %s 个栅格（%d 列 × %d 行），生成可能需要一些时间，是否继续？'
            % ('{:,}'.format(total), cols, rows),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        return answer == QMessageBox.StandardButton.Yes

    def _warn_too_many(self, total, cols, rows):
        QMessageBox.warning(
            self, '提示',
            '预计约 %s 个栅格（%d 列 × %d 行），超过上限 %s 个。\n请增大栅格大小或缩小范围后再生成。'
            % ('{:,}'.format(total), cols, rows, '{:,}'.format(grid_tool.MAX_CELLS)))

    def on_generate(self):
        self._save_session()
        progress = None
        self.btn_generate.setEnabled(False)
        try:
            layer_mode = self.rb_layer.isChecked()
            crs = None
            stats = None
            base_name = ''
            if layer_mode:
                layer = self._current_layer()
                if layer is None:
                    QMessageBox.warning(self, '提示', '请先选择一个区域图层（面图层）。')
                    return
                crs = layer.crs()
                base_name = layer.name()
                self.lbl_status.setText('正在合并「%s」的区域范围…' % layer.name())
                QApplication.processEvents()
                QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
                try:
                    region, stats = grid_tool.region_geometry_from_layer(layer)
                finally:
                    QApplication.restoreOverrideCursor()
                if region is None:
                    QMessageBox.warning(self, '提示',
                                        '图层「%s」中没有有效的面要素，无法生成栅格。' % layer.name())
                    return
            else:
                if self._extent_rect is None:
                    QMessageBox.warning(self, '提示', '请先点「框选地图范围」在地图上拖出矩形。')
                    return
                crs = self._canvas_crs()
                if crs is None or not crs.isValid():
                    QMessageBox.warning(self, '提示', '当前地图没有有效坐标系，无法按米生成栅格。')
                    return
                region = QgsGeometry.fromRect(QgsRectangle(self._extent_rect))
                if region is None or region.isEmpty():
                    QMessageBox.warning(self, '提示', '框选范围无效，请重新框选。')
                    return

            cell_m = float(self.spin_size.value())
            plan = grid_tool.plan_grid(region, crs, cell_m)
            total = plan['total']
            cols, rows = plan['cols'], plan['rows']
            if total <= 0:
                QMessageBox.warning(self, '提示', '范围内切不出任何栅格，请检查范围或栅格大小。')
                return
            if total > grid_tool.MAX_CELLS:
                self._warn_too_many(total, cols, rows)
                return
            if total > grid_tool.WARN_CELLS and not self._confirm_many(total, cols, rows):
                self.lbl_status.setText('已取消：栅格数量较多，可增大栅格大小后重试。')
                return

            progress = QProgressDialog('正在生成栅格…', '取消', 0, total, self)
            progress.setWindowTitle('制作栅格图层')
            progress.setWindowModality(Qt.WindowModality.WindowModal)
            progress.setMinimumDuration(300)
            progress.setAutoClose(False)
            progress.setAutoReset(False)
            progress.setValue(0)

            def _tick(done, all_total):
                progress.setMaximum(max(int(all_total), 1))
                progress.setValue(min(int(done), progress.maximum()))
                QApplication.processEvents()

            def _cancelled():
                return bool(progress.wasCanceled())

            name = grid_tool.grid_layer_name(base_name)
            layer, gstats = grid_tool.build_grid_layer(
                name, crs, region, plan, progress=_tick, cancelled=_cancelled)
            progress.close()
            progress = None
            if layer is None or gstats['count'] <= 0:
                QMessageBox.warning(self, '提示', '区域范围内没有可生成的栅格（范围过小或区域过窄）。')
                return

            QgsProject.instance().addMapLayer(layer, True)
            self._grid_layer = layer
            self._fill_grid_combo(layer.id())
            self.btn_export.setEnabled(True)
            try:
                canvas = self.iface.mapCanvas()
                if canvas is not None:
                    canvas.setExtent(layer.extent())
                    canvas.refresh()
            except (AttributeError, RuntimeError):
                pass
            extra = ''
            if stats is not None and stats.get('skipped'):
                extra = '，跳过非面/空几何 %d 个' % stats['skipped']
            self.lbl_status.setText(
                '已生成「%s」：%d 个栅格（%d 列 × %d 行），其中按边界裁剪 %d 个%s。'
                % (layer.name(), gstats['count'], cols, rows, gstats['clipped'], extra))
            QMessageBox.information(
                self, '生成完成',
                '已生成栅格图层「%s」：\n共 %d 个栅格（%d 列 × %d 行），其中 %d 个跨出区域边界、已按区域裁剪。\n'
                '每个栅格都有唯一「栅格ID」，可在「查询包含的点」页查询每个栅格包含哪些点，'
                '或用下方「导出栅格图层」导出。'
                % (layer.name(), gstats['count'], cols, rows, gstats['clipped']))
        except grid_tool.GridCancelled:
            self.lbl_status.setText('已取消生成。')
        except grid_tool.GridError as exc:
            QMessageBox.warning(self, '提示', str(exc))
        except Exception as exc:
            import traceback
            traceback.print_exc()
            QMessageBox.critical(self, '生成失败', '生成栅格图层时发生异常:\n%s' % exc)
        finally:
            if progress is not None:
                progress.close()
            self.btn_generate.setEnabled(True)

    # ------------------------------------------------------------------ 导出栅格

    def on_export(self):
        layer = self._grid_layer
        if layer is None:
            QMessageBox.warning(self, '提示', '请先点「生成栅格图层」生成一个栅格图层。')
            return
        default = os.path.join(os.path.expanduser('~'), layer.name() + '.gpkg')
        path, selected = QFileDialog.getSaveFileName(
            self, '导出栅格图层', default,
            'GeoPackage (*.gpkg);;Shapefile (*.shp);;Excel 表格 (*.xlsx);;CSV 表格 (*.csv)')
        if not path:
            return
        ext = os.path.splitext(path)[1].lower()
        if ext not in ('.gpkg', '.shp', '.xlsx', '.csv'):
            if 'Shapefile' in selected:
                path += '.shp'
            elif 'Excel' in selected:
                path += '.xlsx'
            elif 'CSV' in selected:
                path += '.csv'
            else:
                path += '.gpkg'
        try:
            written = grid_tool.export_grid_layer(layer, path)
        except grid_tool.GridError as exc:
            QMessageBox.critical(self, '导出失败', str(exc))
            return
        except Exception as exc:
            import traceback
            traceback.print_exc()
            QMessageBox.critical(self, '导出失败', '导出时发生异常:\n%s' % exc)
            return
        QMessageBox.information(self, '导出完成', '栅格图层已导出到：\n%s' % written)

    # ------------------------------------------------------------------ 查询与结果

    def on_query(self):
        grid_layer = self._current_grid_layer()
        point_layer = self._current_point_layer()
        if grid_layer is None:
            QMessageBox.warning(self, '提示', '请先选择栅格图层（可先在「生成栅格」页生成）。')
            return
        if point_layer is None:
            QMessageBox.warning(self, '提示', '请选择要查询的点图层。')
            return
        self._save_session()
        self.btn_query.setEnabled(False)
        progress = QProgressDialog('正在查询栅格包含的点…', '取消', 0, 0, self)
        progress.setWindowTitle('查询栅格包含的点')
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setMinimumDuration(300)
        progress.setAutoClose(False)
        progress.setAutoReset(False)
        progress.setValue(0)

        def _tick(done, total):
            if total and total > 0:
                progress.setMaximum(int(total))
                progress.setValue(min(int(done), int(total)))
                QApplication.processEvents()

        def _cancelled():
            return bool(progress.wasCanceled())

        try:
            res = grid_tool.query_points_in_grid(
                grid_layer, point_layer,
                include_empty=self.chk_empty.isChecked(),
                progress=_tick, cancelled=_cancelled)
        except grid_tool.GridCancelled:
            self.lbl_qstatus.setText('已取消查询。')
            return
        except grid_tool.GridError as exc:
            QMessageBox.warning(self, '提示', str(exc))
            return
        except Exception as exc:
            import traceback
            traceback.print_exc()
            QMessageBox.critical(self, '查询失败', '查询时发生异常:\n%s' % exc)
            return
        finally:
            progress.close()
            self.btn_query.setEnabled(True)

        self._query = res
        self._fill_table(self.tbl_cells, res['cell_rows'])
        self._fill_table(self.tbl_points, res['point_rows'])
        self.btn_export_result.setEnabled(True)
        parts = ['栅格 %d 个，其中 %d 个包含点；%d 个点落在栅格内，%d 个在栅格范围外'
                 % (res['cells_total'], res['cells_with_points'], res['points_in'], res['points_out'])]
        if res.get('points_skipped'):
            parts[-1] += '，%d 个要素没有几何被跳过' % res['points_skipped']
        note = ''
        if len(res['cell_rows']) > self.TABLE_LIMIT or len(res['point_rows']) > self.TABLE_LIMIT:
            note = '（表格最多显示前 %d 行，导出时写完整结果）' % self.TABLE_LIMIT
        self.lbl_qstatus.setText('；'.join(parts) + '。' + note)

    @staticmethod
    def _cell_text(value):
        if value is None:
            return ''
        if isinstance(value, bool):
            return '是' if value else '否'
        if isinstance(value, float):
            if abs(value - round(value)) < 1e-9:
                return str(int(round(value)))
            return ('%.6f' % value).rstrip('0').rstrip('.')
        return str(value)

    def _fill_table(self, table, rows):
        shown = rows[:self.TABLE_LIMIT]
        table.blockSignals(True)
        table.clearContents()
        table.setRowCount(len(shown))
        for r, row in enumerate(shown):
            for c, value in enumerate(row):
                table.setItem(r, c, QTableWidgetItem(self._cell_text(value)))
        table.blockSignals(False)

    def _on_cell_double_clicked(self, row, _col):
        res = self._query
        if not res:
            return
        table = self.sender()
        if table is None:
            return
        item = table.item(row, 0)
        if item is None:
            return
        geom = res.get('geoms', {}).get(item.text())
        if geom is None:
            return
        try:
            rect = geom.boundingBox()
            pad_x = rect.width() * TARGET_PADDING
            pad_y = rect.height() * TARGET_PADDING
            canvas = self.iface.mapCanvas()
            if canvas is None:
                return
            canvas.setExtent(QgsRectangle(rect.xMinimum() - pad_x, rect.yMinimum() - pad_y,
                                          rect.xMaximum() + pad_x, rect.yMaximum() + pad_y))
            canvas.refresh()
        except (AttributeError, RuntimeError):
            pass

    def on_export_result(self):
        res = self._query
        if res is None:
            QMessageBox.warning(self, '提示', '请先执行「查询包含的点」。')
            return
        if self.res_tabs.currentIndex() == 0:
            header, rows, tag = res['cell_header'], res['cell_rows'], '栅格汇总'
        else:
            header, rows, tag = res['point_header'], res['point_rows'], '点明细'
        if not rows:
            QMessageBox.information(self, '提示', '当前页签没有可导出的数据。')
            return
        grid_layer = self._current_grid_layer()
        base = (grid_layer.name() if grid_layer is not None else grid_tool.LAYER_NAME) + '_' + tag
        default = os.path.join(os.path.expanduser('~'), base + '.xlsx')
        path, selected = QFileDialog.getSaveFileName(
            self, '导出查询结果（当前页签）', default, 'Excel 表格 (*.xlsx);;CSV 表格 (*.csv)')
        if not path:
            return
        ext = os.path.splitext(path)[1].lower()
        if ext not in ('.xlsx', '.csv'):
            path += '.csv' if 'CSV' in selected else '.xlsx'
        try:
            written = cell_data.write_table(path, tag, header, rows)
        except Exception as exc:
            import traceback
            traceback.print_exc()
            QMessageBox.critical(self, '导出失败', '导出查询结果时发生异常:\n%s' % exc)
            return
        QMessageBox.information(self, '导出完成',
                                '当前表（%d 行）已导出到：\n%s' % (len(rows), written))

    # ------------------------------------------------------------------ 生命周期

    def showEvent(self, event):
        super().showEvent(event)
        try:
            if self._layers_signature() != self._layer_sig:
                self.refresh_layers()
        except (AttributeError, RuntimeError):
            pass

    def _cleanup_tool(self):
        self._restore_prev_tool()
        self._clear_extent_band()
        try:
            self._save_session()
        except (AttributeError, RuntimeError):
            pass

    def reject(self):
        self._cleanup_tool()
        super().reject()

    def closeEvent(self, event):
        self._cleanup_tool()
        super().closeEvent(event)
