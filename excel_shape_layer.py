# -*- coding: utf-8 -*-
"""QGIS 插件入口：在顶部菜单栏添加"网优图层工具"菜单及其下拉操作。"""

import os

from qgis.core import Qgis, QgsMessageLog
from qgis.PyQt.QtCore import Qt
try:                                    # Qt6（PyQt6）把 QAction 移到了 QtGui
    from qgis.PyQt.QtGui import QAction
except ImportError:                     # PyQt5 仍在 QtWidgets
    from qgis.PyQt.QtWidgets import QAction
from qgis.PyQt.QtGui import QIcon
from qgis.PyQt.QtWidgets import QMenu

from .excel_shape_layer_dialog import ExcelShapeLayerDialog
from .search_dialog import SearchDialog, SearchDock, SearchShortcut
from .contain_query_dialog import ContainQueryDialog
from .buffer_dialog import BufferDialog
from .overlap_dialog import OverlapDialog
from .neighbor_dialog import NeighborDialog
from .site_plan_tool import SitePlanRunner
from .grid_dialog import GridDialog
from .pci_dialog import PciDialog


class ExcelShapeLayer(object):
    def __init__(self, iface):
        self.iface = iface
        self.actions = []
        self.menu = None
        self.toolbar = None
        self.dlg = None
        self.search_dlg = None
        self.search_dock = None
        self.search_shortcut = None
        self.contain_dlg = None
        self.buffer_dlg = None
        self.overlap_dlg = None
        self.neighbor_dlg = None
        self.site_runner = None
        self.grid_dlg = None
        self.pci_dlg = None

    @staticmethod
    def _icon_path(name='icon.svg'):
        base = os.path.dirname(os.path.abspath(__file__))
        p = os.path.join(base, 'icons', name)
        return p if os.path.exists(p) else None

    def _new_action(self, icon_name, text, slot):
        p = self._icon_path(icon_name)
        icon = QIcon(p) if p else QIcon()
        action = QAction(icon, text, self.iface.mainWindow())
        action.setToolTip(text)
        action.triggered.connect(slot)
        self.actions.append(action)
        return action

    def _show_dialog(self, tab_index):
        if self.dlg is None:
            self.dlg = ExcelShapeLayerDialog(self.iface, self.iface.mainWindow())
        self.dlg.switch_tab(tab_index)

    def initGui(self):
        # 顶部面板：新增"网优图层工具"工具栏，每个功能一个独立图标，点击即可运行
        self.toolbar = self.iface.addToolBar('网优图层工具')
        self.toolbar.setObjectName('excel_shape_layer_toolbar')
        action_make = self._new_action('icon_make.svg', '制作图层', lambda: self._show_dialog(0))
        action_export = self._new_action('icon_export.svg', '导出图层', lambda: self._show_dialog(1))
        action_search = self._new_action('icon_search.svg', '搜索数据 (Ctrl+F)', self.run_search)
        action_contain = self._new_action('icon_contain.svg', '图层包含查询', self.run_contain_query)
        action_buffer = self._new_action('icon_buffer.svg', '缓冲膨胀缩小', self.run_buffer_query)
        action_overlap = self._new_action('icon_overlap.svg', '同站同覆盖分析', self.run_overlap_query)
        action_grid = self._new_action('icon_grid.svg', '制作栅格图层', self.run_grid)
        action_grid.setToolTip('按区域图层或框选地图范围生成栅格，边界按区域裁剪，可导出并查询栅格包含的点')
        action_nbr_show = self._new_action('icon_neighbor_show.svg', '邻区显示', lambda: self.run_neighbor(1))
        action_nbr_plan = self._new_action('icon_neighbor_plan.svg', '邻区规划', lambda: self.run_neighbor(2))
        action_site = self._new_action('icon_site.svg', '站点规划', self.run_site_plan)
        action_site.setCheckable(True)
        action_site.setToolTip('点击地图位置，填写站点与扇区参数，自动生成规划图形')
        action_pci = self._new_action('icon_pci.svg', 'PCI规划', self.run_pci)
        action_pci.setToolTip('同频模3/模30 冲突检查、复用清单与参考 PCI 建议')
        for a in (action_make, action_export, action_search, action_contain, action_buffer,
                  action_overlap, action_grid, action_nbr_show, action_nbr_plan, action_site,
                  action_pci):
            self.toolbar.addAction(a)

        if self.site_runner is None:
            self.site_runner = SitePlanRunner(self.iface)
        self.site_runner.attach_action(action_site)

        # 同时保留顶层菜单"网优图层工具"
        self.menu = QMenu('网优图层工具', self.iface.mainWindow())
        self.menu.addAction(action_make)
        self.menu.addAction(action_export)
        self.menu.addSeparator()
        self.menu.addAction(action_search)
        self.menu.addAction(action_contain)
        self.menu.addAction(action_buffer)
        self.menu.addAction(action_overlap)
        self.menu.addAction(action_grid)
        self.menu.addSeparator()
        self.menu.addAction(action_nbr_show)
        self.menu.addAction(action_nbr_plan)
        self.menu.addAction(action_site)
        self.menu.addSeparator()
        self.menu.addAction(action_pci)
        self.iface.mainWindow().menuBar().addMenu(self.menu)

        # 搜索面板：左侧常驻的窄版面板；Ctrl+F / 工具栏 / 菜单打开的是功能完整的搜索窗口
        self._ensure_search_dock()
        if self.search_shortcut is None:
            self.search_shortcut = SearchShortcut(self.iface, self.run_search)

    def _ensure_search_dock(self):
        """创建（或取回）左侧"搜索数据"停靠面板。"""
        if self.search_dock is None:
            self.search_dock = SearchDock(self.iface)
            # 走 QgisInterface：顺带注册到「视图 → 面板」里，可随时勾选显示/隐藏
            self.iface.addDockWidget(Qt.DockWidgetArea.LeftDockWidgetArea, self.search_dock)
            # 首次创建时给一个窄宽度，之后由 QGIS 记住用户调整的结果
            try:
                self.iface.mainWindow().resizeDocks(
                    [self.search_dock], [SearchDock.MIN_WIDTH + 40],
                    Qt.Orientation.Horizontal)
            except Exception as e:
                # 个别版本的 QgisInterface 不提供 resizeDocks：宽度退回默认值即可，不影响功能
                QgsMessageLog.logMessage('设置搜索面板初始宽度失败: %s' % e,
                                         'Shape_Layer_Tools', Qgis.MessageLevel.Info)
            self.search_dock.show()
        return self.search_dock

    def unload(self):
        if self.site_runner is not None:
            self.site_runner.stop()
            self.site_runner = None
        if self.search_shortcut is not None:
            self.search_shortcut.release()
            self.search_shortcut = None
        if self.search_dlg is not None:
            try:
                self.search_dlg.widget.hide()
                self.search_dlg.close()
                self.search_dlg.deleteLater()
            except Exception as e:
                QgsMessageLog.logMessage('关闭搜索窗口失败: %s' % e,
                                         'Shape_Layer_Tools', Qgis.MessageLevel.Warning)
            self.search_dlg = None
        if self.search_dock is not None:
            try:
                self.search_dock.widget.hide()      # 触发 hideEvent，清掉画布上的闪烁带
                self.search_dock.dispose()
                self.iface.mainWindow().removeDockWidget(self.search_dock)
                self.search_dock.deleteLater()
            except Exception as e:
                QgsMessageLog.logMessage('卸载搜索面板失败: %s' % e,
                                         'Shape_Layer_Tools', Qgis.MessageLevel.Warning)
            self.search_dock = None
        if self.neighbor_dlg is not None:
            try:
                self.neighbor_dlg.close()
                self.neighbor_dlg.deleteLater()
            except Exception as e:
                QgsMessageLog.logMessage('关闭邻区窗口失败: %s' % e,
                                         'Shape_Layer_Tools', Qgis.MessageLevel.Warning)
            self.neighbor_dlg = None
        if self.grid_dlg is not None:
            try:
                self.grid_dlg.close()
                self.grid_dlg.deleteLater()
            except Exception as e:
                QgsMessageLog.logMessage('关闭栅格窗口失败: %s' % e,
                                         'Shape_Layer_Tools', Qgis.MessageLevel.Warning)
            self.grid_dlg = None
        if self.pci_dlg is not None:
            try:
                self.pci_dlg.close()
                self.pci_dlg.deleteLater()
            except Exception as e:
                QgsMessageLog.logMessage('关闭 PCI 窗口失败: %s' % e,
                                         'Shape_Layer_Tools', Qgis.MessageLevel.Warning)
            self.pci_dlg = None
        if self.toolbar is not None:
            self.iface.mainWindow().removeToolBar(self.toolbar)
            self.toolbar.deleteLater()
            self.toolbar = None
        if self.menu is not None:
            self.iface.mainWindow().menuBar().removeAction(self.menu.menuAction())
            self.menu.deleteLater()
            self.menu = None
        for action in self.actions:
            action.deleteLater()
        self.actions = []

    def run_search(self):
        """弹出搜索窗口（Ctrl+F、工具栏按钮、菜单都走这里）。"""
        if self.search_dlg is None:
            self.search_dlg = SearchDialog(self.iface, self.iface.mainWindow())
        dlg = self.search_dlg
        if dlg.isVisible():
            dlg.refresh()           # 已打开：刷新图层并回到搜索框
        else:
            dlg.show()              # 首次显示：showEvent 里刷新并聚焦
        dlg.raise_()
        dlg.activateWindow()

    def run_neighbor(self, tab_index):
        """打开「邻区显示与规划」窗口，并切到指定页（1=显示，2=规划）。"""
        # 邻区规划会接管地图工具；若站点规划还在点选模式，先退出，
        # 否则两个工具在 QgsMapCanvas::setMapTool 里互相触发，QGIS 会直接崩。
        if self.site_runner is not None and self.site_runner.is_active():
            self.site_runner.stop()
        if self.neighbor_dlg is None:
            self.neighbor_dlg = NeighborDialog(self.iface, self.iface.mainWindow())
        self.neighbor_dlg.tabs.setCurrentIndex(tab_index)
        self.neighbor_dlg.show()
        self.neighbor_dlg.raise_()
        self.neighbor_dlg.activateWindow()

    def run_site_plan(self, checked=True):
        """站点规划：勾选进入点选模式（点地图弹表单），取消勾选退出。"""
        if self.site_runner is None:
            self.site_runner = SitePlanRunner(self.iface)
        if checked:
            self.site_runner.start()
        else:
            self.site_runner.stop()

    def run_grid(self):
        """制作栅格图层：按区域图层或框选地图范围生成栅格，查询栅格包含的点。"""
        if self.site_runner is not None and self.site_runner.is_active():
            self.site_runner.stop()
        if self.grid_dlg is None:
            self.grid_dlg = GridDialog(self.iface, self.iface.mainWindow())
        self.grid_dlg.refresh_layers()
        self.grid_dlg.show()
        self.grid_dlg.raise_()
        self.grid_dlg.activateWindow()

    def run_pci(self):
        """PCI 规划：点扇区看模3/模30，或批量分析冲突。"""
        if self.site_runner is not None and self.site_runner.is_active():
            self.site_runner.stop()
        if self.pci_dlg is None:
            self.pci_dlg = PciDialog(self.iface, self.iface.mainWindow())
        self.pci_dlg.refresh_layers()
        self.pci_dlg.show()
        self.pci_dlg.raise_()
        self.pci_dlg.activateWindow()

    def run_contain_query(self):
        if self.contain_dlg is None:
            self.contain_dlg = ContainQueryDialog(self.iface, self.iface.mainWindow())
        self.contain_dlg.refresh_layers()
        self.contain_dlg.show()
        self.contain_dlg.raise_()
        self.contain_dlg.activateWindow()

    def run_buffer_query(self):
        if self.buffer_dlg is None:
            self.buffer_dlg = BufferDialog(self.iface, self.iface.mainWindow())
        self.buffer_dlg.refresh_layers()
        self.buffer_dlg.show()
        self.buffer_dlg.raise_()
        self.buffer_dlg.activateWindow()

    def run_overlap_query(self):
        if self.overlap_dlg is None:
            self.overlap_dlg = OverlapDialog(self.iface, self.iface.mainWindow())
        self.overlap_dlg.refresh_layers()
        self.overlap_dlg.show()
        self.overlap_dlg.raise_()
        self.overlap_dlg.activateWindow()