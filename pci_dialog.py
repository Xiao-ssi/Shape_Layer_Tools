# -*- coding: utf-8 -*-
"""「PCI 规划」窗口：点扇区看同模3/模30，冲突分析与参考 PCI 建议。"""

import os
import time

from qgis.core import (
    Qgis,
    QgsFeatureRequest,
    QgsGeometry,
    QgsMessageLog,
    QgsProject,
    QgsRectangle,
    QgsVectorLayer,
    QgsWkbTypes,
)
from qgis.gui import QgsMapToolEmitPoint, QgsRubberBand
from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QColor
from qgis.PyQt.QtWidgets import (
    QAbstractItemView,
    QApplication,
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
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from . import pci_tool
from .cell_data import guess_field, load_from_layer, prepare, text
from .site_plan_tool import ColorButton
from .utils import enum_member

PLUGIN_TAG = 'Shape_Layer_Tools'
PICK_TOLERANCE_PX = 6

HELP_HTML = """
<h3>PCI 规划怎么用</h3>
<ol>
  <li><b>选图层</b>：选工参/扇区图层，对好 CGI、小区名称、PCI、频段、方位角、覆盖半径
      几列（没有方位角也行，按整圆算），点「载入数据」。</li>
  <li><b>点扇区看冲突</b>：切到「点击查看」，点「开始点选」，在地图上点一个扇区。
      3 km 内同频、模3 相同的小区描边变<b>青色</b>，模30 相同的变<b>红色</b>；
      下方列出这些小区和候选 PCI。</li>
  <li><b>批量分析</b>：切到「冲突分析」点「开始分析」，程序把所有扇区外扩 1000 米，
      找出仍然相交、且同频同模3/同模30 的小区对，按严重程度排序并给出参考 PCI。</li>
  <li><b>导出</b>：「导出冲突明细」给整改清单；「导出复用清单」给每个小区在
      10 km 复用距离内最近的同 PCI / 同模3 / 同模30 距离。</li>
</ol>
<h3>三个距离</h3>
<ul>
  <li><b>分析距离（默认 3 km）</b>：点扇区时看多大范围内的邻居。</li>
  <li><b>扇区外扩（默认 1000 米）</b>：判断「重叠」时把每个扇区放大这么多，
      模拟越区覆盖、重叠覆盖下的干扰风险。</li>
  <li><b>PCI 复用距离（默认 10 km）</b>：同 PCI / 同模3 / 同模30 在这个距离之外才允许复用，
      推荐参考 PCI 时也用这个距离判断"干不干净"。</li>
</ul>
<h3>判定规则</h3>
<ul>
  <li><b>模3（PCI % 3）</b>：PSS 相同，RS 位置重叠，最容易互相干扰。</li>
  <li><b>模30（PCI % 30）</b>：PSS + SSS 序列都相同，冲突更重；
      <b>模30 相同必然模3 相同</b>，所以红色一定是青色的一部分。</li>
  <li><b>PCI 完全相同</b>：最严重，必须改。</li>
  <li><b>同频</b>：默认只在频段相同时比较；频段列留空时按同频处理（宁可多报）。</li>
</ul>
<h3>参考 PCI 的给法</h3>
<p>在复用距离内：先要求模3 没被占用，再要求模30 没被占用，再优先选「该 PCI 本身没被占用」
且最近同模3/同模30 距离最远的编号。推荐值只是参考，落地前请结合邻区关系与厂家策略确认。</p>
<h3>注意</h3>
<p>点选只作用于当前选中的图层；若工程里图形重叠严重，程序取离鼠标最近的那个。</p>
"""


def _new_band(canvas, is_point):
    """橡皮带几何类型：Qt6 用作用域枚举，旧版用扁平枚举。"""
    try:
        return QgsRubberBand(canvas, Qgis.GeometryType.Point if is_point
                             else Qgis.GeometryType.Line)
    except (AttributeError, TypeError, ImportError):
        pass
    value = enum_member(QgsWkbTypes, 'GeometryType',
                        'PointGeometry' if is_point else 'LineGeometry')
    if value is None:
        return QgsRubberBand(canvas)
    return QgsRubberBand(canvas, value)


class _Bands(object):
    """高亮用的临时图形。"""

    def __init__(self, canvas):
        self.canvas = canvas
        self.items = []

    def clear(self):
        for band in self.items:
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
        self.items = []

    def add_outline(self, geom, color, width=3):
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
            band.setWidth(int(width))
            band.setFillColor(QColor(0, 0, 0, 0))
            band.addGeometry(geom, None)
            band.show()
        except (AttributeError, RuntimeError, TypeError):
            return None
        self.items.append(band)
        return band

    def add_marker(self, point, color, size=9):
        try:
            band = _new_band(self.canvas, True)
            band.setColor(QColor(color))
            try:
                band.setIcon(QgsRubberBand.IconType.ICON_CIRCLE)
            except AttributeError:
                band.setWidth(3)
            try:
                band.setIconSize(size)
            except AttributeError:
                pass
            band.addGeometry(QgsGeometry.fromPointXY(point), None)
            band.show()
        except (AttributeError, RuntimeError, TypeError):
            return None
        self.items.append(band)
        return band


class PciPickTool(QgsMapToolEmitPoint):
    """点扇区查看冲突：左键选点，右键清除。"""

    def __init__(self, canvas, dialog):
        super().__init__(canvas)
        self.canvas = canvas
        self.dialog = dialog

    def activate(self):
        super().activate()
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.dialog.on_tool_activated(self)

    def deactivate(self):
        self.dialog.on_tool_deactivated(self)
        super().deactivate()

    def canvasPressEvent(self, event):
        if event.button() == Qt.MouseButton.RightButton:
            self.dialog.on_right_click()
            return
        if event.button() != Qt.MouseButton.LeftButton:
            return
        self.dialog.on_canvas_click(self.toMapCoordinates(event.pos()))


class PciDialog(QDialog):
    """PCI 规划主窗口。"""

    def __init__(self, iface, parent=None):
        super().__init__(parent)
        self.iface = iface
        self.setWindowTitle('PCI 规划与模3/模30 检查')
        self.resize(1080, 760)
        self._records = []
        self._grid = None
        self._by_key = {}
        self._data_key = None
        self._tool = None
        self._bands = None
        self._selected = None
        self._conflict_rows = []
        self._layer_ids = None
        self._build_ui()
        self._restore_settings()
        self.refresh_layers()

    # ------------------------------------------------------------ 界面
    def _build_ui(self):
        root = QVBoxLayout(self)
        self.tabs = QTabWidget(self)
        self.tabs.addTab(self._build_data_tab(), '数据与规则')
        self.tabs.addTab(self._build_pick_tab(), '点击查看')
        self.tabs.addTab(self._build_analyze_tab(), '冲突分析')
        self.tabs.addTab(self._build_help_tab(), '使用说明')
        root.addWidget(self.tabs)

    def _build_data_tab(self):
        page = QWidget()
        lay = QVBoxLayout(page)

        box = QGroupBox('数据源')
        inner = QVBoxLayout(box)
        row = QHBoxLayout()
        row.addWidget(QLabel('图层:'))
        self.cmb_layer = QComboBox()
        self.cmb_layer.setMinimumWidth(260)
        self.cmb_layer.currentIndexChanged.connect(self._on_layer_changed)
        row.addWidget(self.cmb_layer, 1)
        btn_refresh = QPushButton('刷新')
        btn_refresh.setMinimumWidth(60)
        btn_refresh.clicked.connect(self.refresh_layers)
        row.addWidget(btn_refresh)
        self.btn_load = QPushButton('载入数据')
        self.btn_load.setMinimumWidth(90)
        self.btn_load.clicked.connect(lambda: self._ensure_records(force=True))
        row.addWidget(self.btn_load)
        inner.addLayout(row)

        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        self.cmb_cgi = QComboBox()
        self.cmb_name = QComboBox()
        self.cmb_pci = QComboBox()
        self.cmb_band = QComboBox()
        self.cmb_azimuth = QComboBox()
        self.cmb_radius = QComboBox()
        form.addRow('CGI 字段:', self.cmb_cgi)
        form.addRow('小区名称:', self.cmb_name)
        form.addRow('PCI 字段:', self.cmb_pci)
        form.addRow('频段字段:', self.cmb_band)
        form.addRow('方位角:', self.cmb_azimuth)
        form.addRow('覆盖半径(米):', self.cmb_radius)
        inner.addLayout(form)
        lay.addWidget(box)

        lay.addWidget(self._build_param_box())
        lay.addWidget(self._build_color_box())

        self.lbl_data = QLabel('选好图层与字段后点「载入数据」。')
        self.lbl_data.setWordWrap(True)
        self.lbl_data.setStyleSheet('color:#546e7a;')
        lay.addWidget(self.lbl_data)
        lay.addStretch(1)
        return page

    def _build_param_box(self):
        box = QGroupBox('参数')
        lay = QHBoxLayout(box)
        lay.setSpacing(10)

        self.sp_analyze = QDoubleSpinBox()
        self.sp_analyze.setRange(0.5, 30.0)
        self.sp_analyze.setDecimals(1)
        self.sp_analyze.setSingleStep(0.5)
        self.sp_analyze.setValue(pci_tool.DEFAULT_ANALYZE_KM)
        self.sp_analyze.setSuffix(' km')
        self.sp_analyze.setToolTip('点扇区时查看多大范围内的邻居')
        self.sp_analyze.setMinimumWidth(96)

        self.sp_expand = QSpinBox()
        self.sp_expand.setRange(0, 10000)
        self.sp_expand.setSingleStep(100)
        self.sp_expand.setValue(int(pci_tool.DEFAULT_EXPAND_M))
        self.sp_expand.setSuffix(' 米')
        self.sp_expand.setToolTip('判断重叠时每个扇区向外扩多少米')
        self.sp_expand.setMinimumWidth(96)

        self.sp_reuse = QDoubleSpinBox()
        self.sp_reuse.setRange(1.0, 100.0)
        self.sp_reuse.setDecimals(1)
        self.sp_reuse.setSingleStep(1.0)
        self.sp_reuse.setValue(pci_tool.DEFAULT_REUSE_KM)
        self.sp_reuse.setSuffix(' km')
        self.sp_reuse.setToolTip('同 PCI / 同模3 / 同模30 的复用距离')
        self.sp_reuse.setMinimumWidth(96)

        lay.addWidget(QLabel('分析距离'))
        lay.addWidget(self.sp_analyze)
        lay.addWidget(QLabel('扇区外扩'))
        lay.addWidget(self.sp_expand)
        lay.addWidget(QLabel('PCI 复用距离'))
        lay.addWidget(self.sp_reuse)

        self.sp_default = QSpinBox()
        self.sp_default.setRange(20, 5000)
        self.sp_default.setSingleStep(10)
        self.sp_default.setValue(int(pci_tool.DEFAULT_RADIUS_M))
        self.sp_default.setSuffix(' 米')
        self.sp_default.setToolTip('图层没有「覆盖半径」字段时，按这个半径生成扇区参与重叠判断')
        self.sp_default.setMinimumWidth(96)
        lay.addWidget(QLabel('默认半径'))
        lay.addWidget(self.sp_default)
        self.chk_freq = QCheckBox('仅在频段相同时比较')
        self.chk_freq.setChecked(True)
        self.chk_freq.setToolTip('不勾选则所有小区一起比较（适合单频网络）')
        lay.addWidget(self.chk_freq)
        lay.addStretch(1)
        return box

    def _build_color_box(self):
        box = QGroupBox('显示颜色')
        lay = QHBoxLayout(box)
        self.btn_color3 = ColorButton(pci_tool.read_color('mod3', pci_tool.COLOR_MOD3))
        self.btn_color3.setToolTip('模3 相同的小区描边色')
        self.btn_color30 = ColorButton(pci_tool.read_color('mod30', pci_tool.COLOR_MOD30))
        self.btn_color30.setToolTip('模30 相同的小区描边色')
        self.btn_color_sel = ColorButton(pci_tool.read_color('select', pci_tool.COLOR_SELECT))
        self.btn_color_sel.setToolTip('当前选中小区的描边色')
        for label, button in (('模3 相同', self.btn_color3), ('模30 相同', self.btn_color30),
                              ('当前选中', self.btn_color_sel)):
            button.setMaximumWidth(120)          # 色块不用太宽
            lay.addWidget(QLabel(label))
            lay.addWidget(button)
        lay.addStretch(1)
        return box

    def _build_pick_tab(self):
        page = QWidget()
        lay = QVBoxLayout(page)

        row = QHBoxLayout()
        self.btn_pick = QPushButton('开始点选')
        self.btn_pick.setCheckable(True)
        self.btn_pick.setMinimumWidth(110)
        self.btn_pick.toggled.connect(self.on_toggle_pick)
        row.addWidget(self.btn_pick)
        btn_clear = QPushButton('清除高亮')
        btn_clear.setMinimumWidth(90)
        btn_clear.clicked.connect(self.on_clear)
        row.addWidget(btn_clear)
        row.addStretch(1)
        lay.addLayout(row)

        self.lbl_pick = QLabel('点「开始点选」后在地图上点一个扇区。')
        self.lbl_pick.setWordWrap(True)
        self.lbl_pick.setStyleSheet('color:#546e7a;')
        lay.addWidget(self.lbl_pick)

        self.table_near = self._new_table(
            ['冲突类型', '小区', 'CGI', 'PCI', '模3', '模30', '距离(米)', '频段'])
        lay.addWidget(self.table_near, 1)

        box = QGroupBox('参考 PCI 建议')
        box_lay = QVBoxLayout(box)
        self.txt_suggest = QTextBrowser()
        self.txt_suggest.setMinimumHeight(120)
        self.txt_suggest.setMaximumHeight(160)
        box_lay.addWidget(self.txt_suggest)
        lay.addWidget(box)
        return page

    def _build_analyze_tab(self):
        page = QWidget()
        lay = QVBoxLayout(page)

        row = QHBoxLayout()
        self.btn_analyze = QPushButton('开始分析')
        self.btn_analyze.setMinimumWidth(110)
        self.btn_analyze.clicked.connect(self.on_analyze)
        row.addWidget(self.btn_analyze)
        self.btn_export = QPushButton('导出冲突明细')
        self.btn_export.setMinimumWidth(120)
        self.btn_export.setEnabled(False)
        self.btn_export.clicked.connect(self.on_export)
        row.addWidget(self.btn_export)
        self.btn_reuse = QPushButton('导出复用清单')
        self.btn_reuse.setMinimumWidth(120)
        self.btn_reuse.clicked.connect(self.on_export_reuse)
        row.addWidget(self.btn_reuse)
        row.addStretch(1)
        lay.addLayout(row)

        self.lbl_analyze = QLabel('扇区外扩后会与邻居重叠、且同频同模3/同模30 的小区对，会列在这里。')
        self.lbl_analyze.setWordWrap(True)
        self.lbl_analyze.setStyleSheet('color:#546e7a;')
        lay.addWidget(self.lbl_analyze)

        self.table_conflict = self._new_table(pci_tool.CONFLICT_HEADER)
        lay.addWidget(self.table_conflict, 1)
        return page

    def _build_help_tab(self):
        browser = QTextBrowser()
        browser.setHtml(HELP_HTML)
        return browser

    @staticmethod
    def _new_table(headers):
        table = QTableWidget(0, len(headers))
        table.setHorizontalHeaderLabels(headers)
        table.verticalHeader().setVisible(False)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setAlternatingRowColors(True)
        header = table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setStretchLastSection(True)
        return table

    # ------------------------------------------------------------ 数据
    def refresh_layers(self):
        current = self.cmb_layer.currentText()
        self.cmb_layer.blockSignals(True)
        self.cmb_layer.clear()
        try:
            layers = list(QgsProject.instance().mapLayers().values())
        except (AttributeError, RuntimeError):
            layers = []
        for layer in layers:
            if not isinstance(layer, QgsVectorLayer):
                continue
            try:
                if layer.isValid():
                    self.cmb_layer.addItem(layer.name(), layer.id())
            except (AttributeError, RuntimeError):
                continue
        try:
            self._layer_ids = set(QgsProject.instance().mapLayers().keys())
        except (AttributeError, RuntimeError):
            self._layer_ids = set()
        self.cmb_layer.blockSignals(False)
        if current:
            index = self.cmb_layer.findText(current)
            if index >= 0:
                self.cmb_layer.setCurrentIndex(index)
        self._on_layer_changed()

    def _current_layer(self):
        layer_id = self.cmb_layer.currentData()
        if not layer_id:
            return None
        try:
            layer = QgsProject.instance().mapLayer(layer_id)
        except (AttributeError, RuntimeError):
            layer = None
        return layer if isinstance(layer, QgsVectorLayer) else None

    def _on_layer_changed(self, _index=0):
        layer = self._current_layer()
        fields = []
        if layer is not None:
            try:
                fields = [f.name() for f in layer.fields()]
            except (AttributeError, RuntimeError):
                fields = []
        pairs = ((self.cmb_cgi, 'cgi'), (self.cmb_name, 'name'), (self.cmb_pci, 'pci'),
                 (self.cmb_band, 'band'), (self.cmb_azimuth, 'azimuth'),
                 (self.cmb_radius, 'radius'))
        for combo, kind in pairs:
            combo.blockSignals(True)
            combo.clear()
            combo.addItem('')
            for name in fields:
                combo.addItem(name)
            guess = guess_field(fields, kind)
            if guess:
                combo.setCurrentText(guess)
            combo.blockSignals(False)

    def _mapping(self):
        return {
            'cgi': self.cmb_cgi.currentText(),
            'name': self.cmb_name.currentText(),
            'pci': self.cmb_pci.currentText(),
            'band': self.cmb_band.currentText(),
            'azimuth': self.cmb_azimuth.currentText(),
            'radius': self.cmb_radius.currentText(),
        }

    def _ensure_records(self, force=False):
        layer = self._current_layer()
        if layer is None:
            QMessageBox.warning(self, '提示', '请先选择一个图层。')
            return False
        mapping = self._mapping()
        if not mapping['pci']:
            QMessageBox.warning(self, '提示', '请指定 PCI 字段。')
            return False
        data_key = (layer.id(), tuple(sorted(mapping.items())), self.sp_default.value())
        if not force and self._records and self._data_key == data_key:
            return True

        try:
            records, skipped = load_from_layer(layer, dict(mapping),
                                              float(self.sp_default.value()))
        except Exception as exc:          # 几何/字段异常不该让窗口静默失败
            QgsMessageLog.logMessage('读取小区数据失败: %s' % exc, PLUGIN_TAG,
                                     Qgis.MessageLevel.Critical)
            QMessageBox.critical(self, '读取失败', '读取小区数据时出错：%s' % exc)
            return False
        valid = [rec for rec in records if pci_tool.valid_pci(rec.pci)]
        if not valid:
            QMessageBox.warning(self, '提示',
                                '没有读到有效 PCI（0~1007）。请检查 PCI 字段是否选对。')
            return False
        prepare(valid)
        self._records = valid
        self._grid = pci_tool.build_grid(valid)
        self._by_key = {(rec.layer.id(), rec.fid): rec for rec in valid}
        self._data_key = data_key
        self._conflict_rows = []
        self.btn_export.setEnabled(False)
        empty_pci = len(records) - len(valid)
        msg = '已载入 %d 个小区' % len(valid)
        if empty_pci:
            msg += '（另有 %d 个 PCI 缺失或越界，未参与分析）' % empty_pci
        if skipped:
            msg += '；%d 个要素坐标无效已跳过' % skipped
        names = [rec.cgi or rec.name for rec in valid[:3]]
        if names:
            msg += '。示例：' + '、'.join(n for n in names if n)
        self.lbl_data.setText(msg + '。')
        return True

    # ------------------------------------------------------------ 点选
    def on_toggle_pick(self, checked):
        if checked:
            if not self._ensure_records():
                self.btn_pick.blockSignals(True)
                self.btn_pick.setChecked(False)
                self.btn_pick.blockSignals(False)
                return
            canvas = self.iface.mapCanvas()
            if self._tool is None:
                self._tool = PciPickTool(canvas, self)
            if self._bands is None:
                self._bands = _Bands(canvas)
            canvas.setMapTool(self._tool)
            self.btn_pick.setText('停止点选')
            self.lbl_pick.setText('点击地图上的扇区查看同模3/模30 小区；右键清除高亮。')
        else:
            self._stop_tool()
            self.btn_pick.setText('开始点选')

    def _stop_tool(self):
        canvas = None
        try:
            canvas = self.iface.mapCanvas()
        except (AttributeError, RuntimeError):
            canvas = None
        if canvas is not None and self._tool is not None:
            try:
                if canvas.mapTool() is self._tool:
                    canvas.unsetMapTool(self._tool)
            except (AttributeError, RuntimeError):
                pass

    def on_tool_activated(self, _tool):
        self.lbl_pick.setText('点击地图上的扇区查看同模3/模30 小区；右键清除高亮。')

    def on_tool_deactivated(self, _tool):
        self.btn_pick.blockSignals(True)
        self.btn_pick.setChecked(False)
        self.btn_pick.setText('开始点选')
        self.btn_pick.blockSignals(False)

    def on_right_click(self):
        self.on_clear()
        self.lbl_pick.setText('已清除高亮。')

    def on_canvas_click(self, point):
        layer = self._current_layer()
        if layer is None:
            return
        rec = self._pick_record(layer, point)
        if rec is None:
            self.on_clear()
            self.lbl_pick.setText('此处没有点中小区（或该小区 PCI 为空）。')
            return
        self._selected = rec
        self.show_cell(rec)

    def _pick_record(self, layer, point):
        try:
            tolerance = self.iface.mapCanvas().mapUnitsPerPixel() * PICK_TOLERANCE_PX
        except (AttributeError, RuntimeError):
            tolerance = 1e-5
        rect = QgsRectangle(point.x() - tolerance, point.y() - tolerance,
                            point.x() + tolerance, point.y() + tolerance)
        probe = QgsGeometry.fromPointXY(point)
        best = None
        try:
            for feat in layer.getFeatures(QgsFeatureRequest().setFilterRect(rect)):
                geom = feat.geometry()
                if geom is None or geom.isEmpty():
                    continue
                dist = geom.distance(probe)
                if dist > tolerance:
                    continue
                if best is None or dist < best[0]:
                    best = (dist, feat.id())
        except (AttributeError, RuntimeError, TypeError):
            return None
        if best is None:
            return None
        return self._by_key.get((layer.id(), best[1]))

    def show_cell(self, rec):
        """高亮选中小区，描出 3 km 内同模3/同模30 的邻居，并给建议。"""
        if self._bands is None:
            self._bands = _Bands(self.iface.mapCanvas())
        self._bands.clear()
        color3 = self.btn_color3.color_name()
        color30 = self.btn_color30.color_name()
        color_sel = self.btn_color_sel.color_name()

        layer = rec.layer
        selected_geom = self._feature_geometry(layer, rec.fid)
        if selected_geom is not None:
            self._bands.add_outline(selected_geom, color_sel, 4)
            try:
                self._bands.add_marker(selected_geom.centroid().asPoint(), color_sel, 9)
            except (AttributeError, RuntimeError):
                pass

        analyze_m = max(self.sp_analyze.value(), 0.1) * 1000.0
        freq_only = self.chk_freq.isChecked()
        neighbors = []
        for dist, other in self._grid.query(rec.x, rec.y, analyze_m):
            if other is rec or other.pci is None:
                continue
            if freq_only and not pci_tool.same_freq(rec, other):
                continue
            neighbors.append((dist, other))
        neighbors.sort(key=lambda item: item[0])

        mod3_hits = []
        mod30_hits = []
        if rec.pci is not None:
            for dist, other in neighbors:
                if other.pci % 3 == rec.pci % 3:
                    mod3_hits.append((dist, other))
                if other.pci % 30 == rec.pci % 30:
                    mod30_hits.append((dist, other))

        for _dist, other in mod3_hits:                 # 先画青色，红色覆盖在上面
            geom = self._feature_geometry(other.layer, other.fid)
            self._bands.add_outline(geom, color3, 3)
        for _dist, other in mod30_hits:
            geom = self._feature_geometry(other.layer, other.fid)
            self._bands.add_outline(geom, color30, 4)

        unique = {}
        for dist, other in mod3_hits + mod30_hits:
            unique[other.key()] = (dist, other)
        rows = [pci_tool.row_for_neighbor(rec, other, dist)
                for dist, other in unique.values()]
        rows.sort(key=lambda row: (0 if row['冲突类型'] == 'PCI相同' else
                                   1 if row['冲突类型'] == '模30' else 2,
                                   float(row['距离(米)'])))
        self._fill_table(self.table_near,
                         ['冲突类型', '小区', 'CGI', 'PCI', '模3', '模30', '距离(米)', '频段'], rows)

        reuse_m = max(self.sp_reuse.value(), 0.5) * 1000.0
        suggestions = pci_tool.suggest(rec, self._grid, reuse_m, freq_only, limit=5)
        self._fill_suggest(rec, suggestions, analyze_m, len(neighbors), len(mod3_hits),
                           len(mod30_hits))
        self.lbl_pick.setText(pci_tool.summary_for(rec, neighbors, analyze_m))

    def _feature_geometry(self, layer, fid):
        if layer is None:
            return None
        try:
            feat = layer.getFeature(fid)
        except (AttributeError, RuntimeError):
            return None
        if feat is None or not feat.isValid():
            return None
        geom = feat.geometry()
        if geom is None or geom.isEmpty():
            return None
        return geom

    def _fill_suggest(self, rec, suggestions, analyze_m, near_count, count3, count30):
        html = ['<p style="margin:0 0 6px 0"><b>%s</b>：当前 PCI %s（模3=%s、模30=%s）；'
                '%.1f km 内同频小区 %d 个，同模3 %d 个、同模30 %d 个。</p>'
                % (rec.label(), text(rec.pci),
                   pci_tool.mod3(rec.pci) if rec.pci is not None else '-',
                   pci_tool.mod30(rec.pci) if rec.pci is not None else '-',
                   analyze_m / 1000.0, near_count, count3, count30)]
        if not suggestions:
            html.append('<p>没有可用的候选 PCI。</p>')
        else:
            html.append('<ol style="margin:0 0 0 18px; padding:0">')
            for item in suggestions:
                html.append('<li>PCI <b>%d</b> — %s</li>' % (item['pci'], item['text']))
            html.append('</ol>')
        self.txt_suggest.setHtml(''.join(html))

    def _fill_table(self, table, headers, rows):
        table.setUpdatesEnabled(False)
        table.setRowCount(len(rows))
        for index, row in enumerate(rows):
            for col, key in enumerate(headers):
                table.setItem(index, col, QTableWidgetItem(text(row.get(key, ''))))
        table.resizeColumnsToContents()
        table.setUpdatesEnabled(True)

    def on_clear(self):
        self._selected = None
        if self._bands is not None:
            self._bands.clear()
        self.table_near.setRowCount(0)
        self.txt_suggest.setHtml('')

    # ------------------------------------------------------------ 分析
    def on_analyze(self):
        if not self._ensure_records():
            return
        self.btn_analyze.setEnabled(False)
        progress = QProgressDialog('正在分析 PCI 冲突...', '取消', 0, len(self._records), self)
        progress.setWindowTitle('PCI 冲突分析')
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setMinimumDuration(0)
        progress.setValue(0)
        started = [time.time()]

        def tick(done, total):
            # 按时间节流刷新；total <= 0 表示不确定进度（只报已检查的对数）
            now = time.time()
            if now - started[0] < 0.06:
                return
            started[0] = now
            if total > 0:
                progress.setMaximum(total)
                progress.setValue(done)
                progress.setLabelText('正在分析 PCI 冲突... %d / %d' % (done, total))
            else:
                progress.setMaximum(0)
                progress.setLabelText('正在分析 PCI 冲突... 已命中 %d 对' % done)
            QApplication.processEvents()

        try:
            rows = pci_tool.analyze(
                self._records, self._grid,
                float(self.sp_expand.value()),
                max(self.sp_reuse.value(), 0.5) * 1000.0,
                self.chk_freq.isChecked(),
                progress=tick, cancelled=lambda: progress.wasCanceled())
        except pci_tool.PciCancelled:
            progress.close()
            self.btn_analyze.setEnabled(True)
            self.lbl_analyze.setText('已取消分析。')
            return
        except Exception as exc:                      # 分析失败不能卡住窗口
            progress.close()
            self.btn_analyze.setEnabled(True)
            QgsMessageLog.logMessage('PCI 冲突分析失败: %s' % exc, PLUGIN_TAG,
                                     Qgis.MessageLevel.Critical)
            QMessageBox.critical(self, '分析失败', '%s' % exc)
            return
        progress.close()
        self.btn_analyze.setEnabled(True)
        self._conflict_rows = rows
        self._fill_conflict_table(rows)
        self.btn_export.setEnabled(bool(rows))

        severe = sum(1 for row in rows if row['级别'] == '严重')
        self.lbl_analyze.setText(
            '完成：%d 个小区，扇区外扩 %d 米后同频同模冲突 %d 对（严重 %d 对、一般 %d 对）。'
            % (len(self._records), self.sp_expand.value(), len(rows), severe, len(rows) - severe))

    def _fill_conflict_table(self, rows):
        self.table_conflict.setUpdatesEnabled(False)
        self.table_conflict.setRowCount(len(rows))
        for index, row in enumerate(rows):
            for col, key in enumerate(pci_tool.CONFLICT_HEADER):
                item = QTableWidgetItem(text(row.get(key, '')))
                if row.get('级别') == '严重':
                    item.setForeground(QColor('#c62828'))
                self.table_conflict.setItem(index, col, item)
        self.table_conflict.resizeColumnsToContents()
        self.table_conflict.setUpdatesEnabled(True)

    def on_export(self):
        if not self._conflict_rows:
            QMessageBox.information(self, '提示', '还没有分析结果，请先点「开始分析」。')
            return
        default = os.path.join(os.path.expanduser('~'), 'PCI冲突明细.xlsx')
        path, _ = QFileDialog.getSaveFileName(self, '导出 PCI 冲突明细', default,
                                              'Excel (*.xlsx);;CSV (*.csv)')
        if not path:
            return
        if not path.lower().endswith(('.xlsx', '.csv')):
            path += '.xlsx'
        try:
            pci_tool.export_rows(path, self._conflict_rows)
        except Exception as exc:
            QMessageBox.critical(self, '导出失败', '%s' % exc)
            return
        QMessageBox.information(self, '完成', '已导出 %d 行到:\n%s'
                                % (len(self._conflict_rows), path))

    def on_export_reuse(self):
        if not self._ensure_records():
            return
        default = os.path.join(os.path.expanduser('~'), 'PCI复用清单.xlsx')
        path, _ = QFileDialog.getSaveFileName(self, '导出 PCI 复用清单', default,
                                              'Excel (*.xlsx);;CSV (*.csv)')
        if not path:
            return
        if not path.lower().endswith(('.xlsx', '.csv')):
            path += '.xlsx'
        reuse_m = max(self.sp_reuse.value(), 0.5) * 1000.0
        progress = QProgressDialog('正在统计复用情况...', '取消', 0, len(self._records), self)
        progress.setWindowTitle('PCI 复用清单')
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setMinimumDuration(300)
        started = [time.time()]

        def tick(done, total):
            now = time.time()
            if now - started[0] < 0.06 and done < total:
                return
            started[0] = now
            progress.setMaximum(total)
            progress.setValue(done)
            QApplication.processEvents()

        try:
            rows = pci_tool.reuse_rows(self._records, self._grid, reuse_m,
                                       self.chk_freq.isChecked(),
                                       progress=tick,
                                       cancelled=lambda: progress.wasCanceled())
            pci_tool.export_reuse(path, rows)
        except pci_tool.PciCancelled:
            progress.close()
            self.lbl_data.setText('已取消导出复用清单。')
            return
        except Exception as exc:
            progress.close()
            QMessageBox.critical(self, '导出失败', '%s' % exc)
            return
        progress.close()
        QMessageBox.information(self, '完成', '已导出 %d 个小区的复用清单到:\n%s'
                                % (len(rows), path))

    # ------------------------------------------------------------ 其它
    def _restore_settings(self):
        self.sp_analyze.setValue(pci_tool.read_number('analyze_km', pci_tool.DEFAULT_ANALYZE_KM))
        self.sp_expand.setValue(int(pci_tool.read_number('expand_m', pci_tool.DEFAULT_EXPAND_M)))
        self.sp_reuse.setValue(pci_tool.read_number('reuse_km', pci_tool.DEFAULT_REUSE_KM))
        self.sp_default.setValue(int(pci_tool.read_number('default_radius', pci_tool.DEFAULT_RADIUS_M)))
        self.chk_freq.setChecked(bool(pci_tool.read_number('freq_only', 1)))

    def _remember_settings(self):
        pci_tool.save_number('analyze_km', self.sp_analyze.value())
        pci_tool.save_number('expand_m', self.sp_expand.value())
        pci_tool.save_number('reuse_km', self.sp_reuse.value())
        pci_tool.save_number('default_radius', self.sp_default.value())
        pci_tool.save_number('freq_only', 1 if self.chk_freq.isChecked() else 0)
        pci_tool.save_color('mod3', self.btn_color3.color_name())
        pci_tool.save_color('mod30', self.btn_color30.color_name())
        pci_tool.save_color('select', self.btn_color_sel.color_name())

    def showEvent(self, event):
        super().showEvent(event)
        try:
            ids = set(QgsProject.instance().mapLayers().keys())
        except (AttributeError, RuntimeError):
            ids = None
        if ids is None or ids != self._layer_ids:
            self.refresh_layers()

    def closeEvent(self, event):
        self._stop_tool()
        if self._bands is not None:
            self._bands.clear()
        self._remember_settings()
        event.accept()
