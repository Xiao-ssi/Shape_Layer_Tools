# -*- coding: utf-8 -*-
"""制作栅格图层：按面图层范围或地图框选范围切分规则栅格，支持按区域边界裁剪、导出与「栅格包含哪些点」查询。

设计要点：
- 栅格边长按「地面米」理解：投影坐标系直接换算成坐标单位（米制 1:1，其他单位按比例换算）；
  地理坐标系按范围中心纬度把米折算成经纬度步长（等距圆柱近似，城市级范围精度足够）；
- 栅格起点对齐范围左下角，向东/向北铺满范围；整格落在区域内的直接保留方形，
  跨出区域边界的与区域几何求交裁剪，只保留区域内部分——边界栅格不会超出区域；
- 编号按「从上到下（北→南）、从左到右（西→东）」的阅读顺序，形如 G000001；
- 查询时栅格建空间索引，点先转坐标系再取候选；严格落在栅格内部的优先，
  恰在公共边上的归入排序靠前（ID 较小）的栅格，结果稳定可复现。
"""
import math
import os

from qgis.core import (
    Qgis,
    QgsCoordinateTransform,
    QgsCoordinateTransformContext,
    QgsFeature,
    QgsField,
    QgsFields,
    QgsFillSymbol,
    QgsGeometry,
    QgsMessageLog,
    QgsPointXY,
    QgsProject,
    QgsRectangle,
    QgsSingleSymbolRenderer,
    QgsSpatialIndex,
    QgsUnitTypes,
    QgsVectorFileWriter,
    QgsVectorLayer,
    QgsWkbTypes,
)
from qgis.PyQt.QtCore import Qt, QVariant

from .cell_data import guess_field, text, to_int, write_table
from .utils import enum_member, meta_type

LOG_TAG = 'Shape_Layer_Tools'
LAYER_KEY = 'shape_layer_tools/grid'
LAYER_NAME = '栅格图层'

DEFAULT_CELL_M = 50.0
MIN_CELL_M = 0.1
MAX_CELL_M = 1000000.0
# 候选栅格（外包范围切出的总格数）提示阈值 / 硬上限，防止误设过小边长把 QGIS 拖死
WARN_CELLS = 60000
MAX_CELLS = 200000

FIELD_ID = '栅格ID'
FIELD_ROW = '行号'
FIELD_COL = '列号'
FIELD_AREA = '面积(m2)'
FIELD_CLIP = '裁剪'
# (字段名, 类型标记)；类型在 _variant() 里才换成 QVariant.*，方便离线测试打桩
FIELD_DEFS = (
    (FIELD_ID, 'str'),
    (FIELD_ROW, 'int'),
    (FIELD_COL, 'int'),
    (FIELD_AREA, 'double'),
    (FIELD_CLIP, 'str'),
)

GRID_QUERY_CELL_HEADER = [FIELD_ID, FIELD_ROW, FIELD_COL, '点数', '包含的点']
GRID_QUERY_POINT_HEADER = [FIELD_ID, FIELD_ROW, FIELD_COL, '点', 'X', 'Y', '所在图层']

# 每纬度约 110574 米；赤道处每经度约 111320 米（按参考纬度乘 cos）
M_PER_DEG_LAT = 110574.0
M_PER_DEG_LON = 111320.0

_POLYGON_TYPE = None
_POINT_TYPE = None


class GridError(ValueError):
    """栅格参数/数据错误，消息可直接展示给用户。"""


class GridCancelled(Exception):
    """用户取消了生成或查询。"""


def _log(message, level=None):
    try:
        QgsMessageLog.logMessage(message, LOG_TAG, level or Qgis.MessageLevel.Info)
    except (AttributeError, RuntimeError, TypeError):
        pass


def _polygon_type():
    global _POLYGON_TYPE
    if _POLYGON_TYPE is None:
        _POLYGON_TYPE = enum_member(QgsWkbTypes, 'GeometryType', 'PolygonGeometry')
        if _POLYGON_TYPE is None:
            _POLYGON_TYPE = 2          # QgsWkbTypes.PolygonGeometry 的固定枚举值
    return _POLYGON_TYPE


def _point_type():
    global _POINT_TYPE
    if _POINT_TYPE is None:
        _POINT_TYPE = enum_member(QgsWkbTypes, 'GeometryType', 'PointGeometry')
        if _POINT_TYPE is None:
            _POINT_TYPE = 0            # QgsWkbTypes.PointGeometry 的固定枚举值
    return _POINT_TYPE


def _is_geographic(crs):
    try:
        return bool(crs is not None and crs.isValid() and crs.isGeographic())
    except (AttributeError, RuntimeError):
        return False


def is_geographic_crs(crs):
    """对外：坐标系是否为地理坐标系（经纬度）。"""
    return _is_geographic(crs)


def polygon_geometry_type():
    """对外：面图层的 geometryType() 枚举值。"""
    return _polygon_type()


def point_geometry_type():
    """对外：点图层的 geometryType() 枚举值。"""
    return _point_type()


def _variant(kind):
    if kind == 'int':
        return QVariant.Int
    if kind == 'double':
        return QVariant.Double
    return QVariant.String


# ----------------------------------------------------------------- 纯数学：步长与格网

def cell_steps(geographic, cell_m, lat0=0.0, unit_factor=1.0):
    """把栅格边长（米）换算成工作坐标步长；返回 (step_x, step_y, 每格面积 m²)。

    geographic=True 时按中心纬度把米折算成经纬度：经向=米/(111320·cosφ)，纬向=米/110574；
    geographic=False 时 step = 米 × unit_factor（unit_factor = 1 米对应的坐标单位数，米制为 1）。
    """
    try:
        cell_m = float(cell_m)
    except (TypeError, ValueError):
        raise GridError('栅格大小必须是数字。')
    if cell_m <= 0:
        raise GridError('栅格大小必须大于 0 米。')
    if geographic:
        lat = max(-89.9, min(89.9, float(lat0 or 0.0)))
        cosv = max(math.cos(math.radians(lat)), 0.02)
        return cell_m / (M_PER_DEG_LON * cosv), cell_m / M_PER_DEG_LAT, cell_m * cell_m
    try:
        factor = float(unit_factor or 1.0)
    except (TypeError, ValueError):
        factor = 1.0
    if factor <= 0:
        factor = 1.0
    step = cell_m * factor
    return step, step, cell_m * cell_m


def grid_layout(minx, miny, maxx, maxy, step_x, step_y):
    """范围对齐到步长（起点=范围左下角），返回 (ox, oy, cols, rows)。"""
    try:
        values = [float(v) for v in (minx, miny, maxx, maxy, step_x, step_y)]
    except (TypeError, ValueError):
        raise GridError('范围或步长不是有效数字。')
    minx, miny, maxx, maxy, step_x, step_y = values
    if step_x <= 0 or step_y <= 0:
        raise GridError('栅格步长必须大于 0。')
    if maxx < minx or maxy < miny:
        raise GridError('范围无效：最大值小于最小值。')

    def _count(span, step):
        if span <= 0:
            return 0
        ratio = span / step
        nearest = round(ratio)
        if abs(ratio - nearest) <= 1e-7 * max(1.0, ratio):
            return int(nearest)             # 恰好整除，避免浮点误差多切一行/列
        return int(math.ceil(ratio))

    return minx, miny, _count(maxx - minx, step_x), _count(maxy - miny, step_y)


def rect_intersection(box_a, box_b, eps=0.0):
    """两个矩形 (minx,miny,maxx,maxy) 的交集；不相交（或只贴边/退化）返回 None。"""
    x0 = max(box_a[0], box_b[0])
    y0 = max(box_a[1], box_b[1])
    x1 = min(box_a[2], box_b[2])
    y1 = min(box_a[3], box_b[3])
    if (x1 - x0) <= eps or (y1 - y0) <= eps:
        return None
    return (x0, y0, x1, y1)


def gid_width(total_candidates):
    """栅格 ID 的数字位数：至少 6 位，候选总数更大时跟着变宽（不截断）。"""
    try:
        total = int(total_candidates)
    except (TypeError, ValueError):
        total = 0
    return max(6, len(str(max(total, 0))))


def make_gid(seq, width):
    """第 seq 个栅格的 ID：G + 零填充序号，例如 G000001。"""
    return 'G%0*d' % (max(int(width), 1), int(seq))


def meters_to_units_factor(crs):
    """投影坐标系里 1 米等于多少坐标单位（米制 1、英尺约 3.28）；拿不准返回 1。"""
    try:
        if crs is None or not crs.isValid() or crs.isGeographic():
            return 1.0
        meters = enum_member(QgsUnitTypes, 'DistanceUnit', 'Meters')
        if meters is None:
            meters = getattr(QgsUnitTypes, 'DistanceMeters', None)
        if meters is None:
            return 1.0
        factor = float(QgsUnitTypes.fromUnitToUnitFactor(meters, crs.mapUnits()))
        return factor if factor > 0 else 1.0
    except (AttributeError, RuntimeError, TypeError, ValueError):
        return 1.0


def extent_size_m(rect, crs):
    """范围的宽、高（米，近似）；用于界面提示「框了多大」。"""
    try:
        width = rect.xMaximum() - rect.xMinimum()
        height = rect.yMaximum() - rect.yMinimum()
    except (AttributeError, RuntimeError, TypeError):
        return 0.0, 0.0
    if _is_geographic(crs):
        lat = (rect.yMinimum() + rect.yMaximum()) / 2.0
        cosv = max(math.cos(math.radians(lat)), 0.02)
        return width * M_PER_DEG_LON * cosv, height * M_PER_DEG_LAT
    factor = meters_to_units_factor(crs) or 1.0
    return width / factor, height / factor


# ----------------------------------------------------------------- QGIS 几何辅助

def _rect_geometry(box):
    """由 (minx,miny,maxx,maxy) 造矩形面几何；失败返回 None。"""
    x0, y0, x1, y1 = box
    try:
        return QgsGeometry.fromRect(QgsRectangle(x0, y0, x1, y1))
    except (AttributeError, RuntimeError, TypeError):
        pass
    try:
        ring = [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]
        return QgsGeometry.fromPolygonXY([[QgsPointXY(x, y) for x, y in ring]])
    except (AttributeError, RuntimeError, TypeError):
        return None


def _prepared(region_geom):
    """区域几何的空间索引加速（prepared geometry）；拿不到返回 None，调用方退回普通 contains。"""
    engine = None
    try:
        engine = QgsGeometry.createGeometryEngine(region_geom.constGet())
    except (AttributeError, RuntimeError, TypeError):
        engine = None
    if engine is None:
        try:
            engine = QgsGeometry.createGeometryEngine(region_geom)
        except (AttributeError, RuntimeError, TypeError):
            return None
    if engine is None:
        return None
    try:
        engine.prepareGeometry()
    except (AttributeError, RuntimeError, TypeError):
        return None
    return engine


def _region_contains(engine, region_geom, cell_geom):
    """整格是否完全落在区域内。"""
    if engine is not None:
        try:
            return bool(engine.contains(cell_geom.constGet()))
        except (AttributeError, RuntimeError, TypeError):
            pass
    try:
        return bool(region_geom.contains(cell_geom))
    except (AttributeError, RuntimeError, TypeError):
        return False


def _polygonal(geom):
    """从任意几何中抽取面部分（Polygon / MultiPolygon）；没有面返回 None。"""
    if geom is None:
        return None
    try:
        if geom.isEmpty():
            return None
    except (AttributeError, RuntimeError):
        return None
    poly_type = _polygon_type()
    try:
        if geom.type() == poly_type:
            return geom
        rings = []

        def _walk(g):
            if g is None:
                return
            try:
                if g.isEmpty():
                    return
            except (AttributeError, RuntimeError):
                return
            if g.type() == poly_type:
                if g.isMultipart():
                    rings.extend(g.asMultiPolygon() or [])
                else:
                    rings.append(g.asPolygon())
                return
            if g.isMultipart():
                for i in range(g.geometryCount()):
                    _walk(g.getGeometry(i))

        _walk(geom)
        if not rings:
            return None
        return QgsGeometry.fromMultiPolygonXY(rings)
    except (AttributeError, RuntimeError, TypeError):
        return None


def _union_chunk(geoms):
    if not geoms:
        return None
    if len(geoms) == 1:
        return _polygonal(geoms[0])
    merged = None
    try:
        merged = QgsGeometry.unaryUnion(geoms)
    except (AttributeError, RuntimeError, TypeError):
        merged = None
    if merged is None or merged.isEmpty():
        merged = None
        for g in geoms:
            if merged is None:
                merged = g
                continue
            try:
                combined = merged.combine(g)
            except (AttributeError, RuntimeError, TypeError):
                combined = None
            if combined is not None and not combined.isEmpty():
                merged = combined
    return _polygonal(merged)


def union_geometries(geoms, chunk=400):
    """分块归并求并集，避免一次把上万个面丢给 GEOS。返回单个面几何或 None。"""
    work = []
    for g in geoms or []:
        poly = _polygonal(g)
        if poly is not None:
            work.append(poly)
    if not work:
        return None
    while len(work) > chunk:
        nxt = []
        for i in range(0, len(work), chunk):
            merged = _union_chunk(work[i:i + chunk])
            if merged is not None and not merged.isEmpty():
                nxt.append(merged)
        if not nxt:
            return None
        work = nxt
    return _union_chunk(work)


def region_geometry_from_layer(layer, progress=None, cancelled=None):
    """把面图层全部要素合并成一个区域几何；返回 (geometry, stats)。

    stats['features'] 为有效面数，stats['skipped'] 为跳过的非面/空几何数；
    没有任何有效面时 geometry 为 None。取消时抛 GridCancelled。
    """
    stats = {'features': 0, 'skipped': 0}
    geoms = []
    if layer is None:
        return None, stats
    try:
        iterator = layer.getFeatures()
    except (AttributeError, RuntimeError):
        return None, stats
    poly_type = _polygon_type()
    for seq, feat in enumerate(iterator):
        if cancelled is not None and (seq & 255) == 0 and cancelled():
            raise GridCancelled()
        if progress is not None and (seq & 255) == 0:
            progress(seq, 0)
        try:
            geom = feat.geometry()
        except (AttributeError, RuntimeError, TypeError):
            geom = None
        if geom is None:
            stats['skipped'] += 1
            continue
        try:
            if geom.isEmpty() or geom.type() != poly_type:
                stats['skipped'] += 1
                continue
            fixed = geom.makeValid()
            if fixed is not None and not fixed.isEmpty():
                geom = fixed
        except (AttributeError, RuntimeError, TypeError):
            stats['skipped'] += 1
            continue
        geoms.append(geom)
        stats['features'] += 1
    if not geoms:
        return None, stats
    return union_geometries(geoms), stats


# ----------------------------------------------------------------- 栅格方案与逐格生成

def plan_grid(region_geom, crs, cell_m):
    """按区域几何的外包范围制定栅格方案（只算参数，不生成要素）。"""
    if region_geom is None:
        raise GridError('没有可用的区域范围。')
    try:
        bbox = region_geom.boundingBox()
        minx, miny = bbox.xMinimum(), bbox.yMinimum()
        maxx, maxy = bbox.xMaximum(), bbox.yMaximum()
    except (AttributeError, RuntimeError, TypeError):
        raise GridError('无法读取区域范围。')
    if (maxx - minx) <= 0 or (maxy - miny) <= 0:
        raise GridError('区域范围为空（宽或高为 0），无法生成栅格。')
    cell_m = float(cell_m)
    geographic = _is_geographic(crs)
    factor = 1.0 if geographic else meters_to_units_factor(crs)
    step_x, step_y, cell_area = cell_steps(geographic, cell_m, (miny + maxy) / 2.0, factor)
    ox, oy, cols, rows = grid_layout(minx, miny, maxx, maxy, step_x, step_y)
    return {
        'extent': (minx, miny, maxx, maxy),
        'ox': ox, 'oy': oy,
        'cols': cols, 'rows': rows, 'total': cols * rows,
        'step_x': step_x, 'step_y': step_y,
        'cell_m': cell_m, 'cell_area_m2': cell_area,
        'geographic': geographic,
    }


def iter_cell_specs(region_geom, plan, progress=None, cancelled=None):
    """逐格产出 (行号, 列号, 几何, 面积 m², 是否裁剪)。

    行号从北到南（1 在最上），列号从西到东（1 在最左）。
    整格都在区域内 → 直接用方形；跨区域边界 → 与区域求交，只保留区域内部分。
    """
    minx, miny, maxx, maxy = plan['extent']
    ox, oy = plan['ox'], plan['oy']
    cols, rows = plan['cols'], plan['rows']
    sx, sy = plan['step_x'], plan['step_y']
    cell_area = plan['cell_area_m2']
    total = cols * rows
    if total <= 0:
        return
    eps = min(sx, sy) * 1e-7
    engine = _prepared(region_geom)
    region_box = (minx, miny, maxx, maxy)
    done = 0
    for k in range(rows - 1, -1, -1):
        y0 = oy + k * sy
        y1 = y0 + sy
        row_no = rows - k
        for c in range(cols):
            x0 = ox + c * sx
            x1 = x0 + sx
            done += 1
            if cancelled is not None and (done & 255) == 0 and cancelled():
                raise GridCancelled()
            if progress is not None and (done & 255) == 0:
                progress(done, total)
            if rect_intersection((x0, y0, x1, y1), region_box, eps) is None:
                continue
            cell_geom = _rect_geometry((x0, y0, x1, y1))
            if cell_geom is None:
                continue
            if _region_contains(engine, region_geom, cell_geom):
                yield row_no, c + 1, cell_geom, cell_area, False
                continue
            try:
                inter = region_geom.intersection(cell_geom)
            except (AttributeError, RuntimeError, TypeError):
                inter = None
            poly = _polygonal(inter)
            if poly is None:
                continue
            try:
                ratio = float(poly.area()) / (sx * sy)
            except (AttributeError, RuntimeError, TypeError, ZeroDivisionError):
                continue
            if ratio <= 1e-9:
                continue
            yield row_no, c + 1, poly, cell_area * min(ratio, 1.0), True


def numbered_cells(region_geom, plan, progress=None, cancelled=None):
    """在 iter_cell_specs 之上按顺序编号，产出字典：gid / row / col / geom / area_m2 / clipped。"""
    width = gid_width(plan['total'])
    seq = 0
    for row_no, col_no, geom, area_m2, clipped in iter_cell_specs(region_geom, plan, progress, cancelled):
        seq += 1
        yield {
            'gid': make_gid(seq, width),
            'row': row_no,
            'col': col_no,
            'geom': geom,
            'area_m2': area_m2,
            'clipped': clipped,
        }


# ----------------------------------------------------------------- 图层创建与样式

def fields():
    out = QgsFields()
    for name, kind in FIELD_DEFS:
        out.append(QgsField(name, meta_type(_variant(kind))))
    return out


def unique_layer_name(base=LAYER_NAME):
    existing = set()
    try:
        for ly in QgsProject.instance().mapLayers().values():
            existing.add(ly.name())
    except (AttributeError, RuntimeError):
        pass
    if base not in existing:
        return base
    i = 2
    while ('%s-%d' % (base, i)) in existing:
        i += 1
    return '%s-%d' % (base, i)


def grid_layer_name(base=''):
    """栅格图层命名：来源图层名 + '-栅格'；没有来源时用默认名；重名自动加序号。"""
    base = (base or '').strip()
    if not base:
        base = LAYER_NAME
    elif not base.endswith('栅格'):
        base = base + '-栅格'
    return unique_layer_name(base)


def create_grid_layer(name, crs):
    """创建空的内存栅格图层（MultiPolygon）；失败返回 None。不自动加入工程。"""
    crs_text = ''
    try:
        if crs is not None and crs.isValid():
            crs_text = crs.authid()
    except (AttributeError, RuntimeError):
        crs_text = ''
    uri = 'MultiPolygon' + ('?crs=%s' % crs_text if crs_text else '')
    layer = None
    for candidate in (uri, 'MultiPolygon'):
        try:
            layer = QgsVectorLayer(candidate, name, 'memory')
            if layer is not None and layer.isValid():
                break
        except (AttributeError, RuntimeError):
            layer = None
        layer = None
    if layer is None:
        return None
    layer.dataProvider().addAttributes(fields())
    layer.updateFields()
    return layer


def _as_multi(geom):
    """统一成多面几何，保证写入 MultiPolygon 图层不被丢部件。"""
    try:
        if not geom.isMultipart():
            multi = geom.convertToMultiType()
            if multi is not None and not multi.isEmpty():
                return multi
    except (AttributeError, RuntimeError, TypeError):
        pass
    try:
        if not geom.isMultipart():
            poly = geom.asPolygon()
            if poly:
                built = QgsGeometry.fromMultiPolygonXY([poly])
                if built is not None and not built.isEmpty():
                    return built
    except (AttributeError, RuntimeError, TypeError):
        pass
    return geom


def _rgba(color, alpha):
    """'#rrggbb' + 0~255 alpha → QGIS 的 'r,g,b,a' 颜色串；解析失败返回 None。"""
    hex_part = (color or '').lstrip('#')
    if len(hex_part) != 6:
        return None
    try:
        r = int(hex_part[0:2], 16)
        g = int(hex_part[2:4], 16)
        b = int(hex_part[4:6], 16)
    except ValueError:
        return None
    return '%d,%d,%d,%d' % (r, g, b, max(0, min(255, int(alpha))))


def apply_grid_style(layer, stroke='#2f6fb3', fill_alpha=0, stroke_alpha=150):
    """透明无填充 + 细描边，只显示格子边线，不遮挡底图。

    透明填充用 style='no' + RGBA 颜色双重保证：部分 QGIS 版本会忽略 color_alpha，
    填充层仍按实体蓝色绘制，这里直接把填充层设为无笔刷。
    """
    try:
        fill_alpha = max(0, min(255, int(fill_alpha)))
        stroke_alpha = max(0, min(255, int(stroke_alpha)))
        transparent = fill_alpha <= 0
        fill_color = '0,0,0,0' if transparent else (_rgba(stroke, fill_alpha) or stroke)
        outline_color = _rgba(stroke, stroke_alpha) or stroke
        sym = QgsFillSymbol.createSimple({
            'color': fill_color,
            'style': 'no' if transparent else 'solid',
            'outline_color': outline_color,
            'outline_width': '0.3', 'outline_style': 'solid',
        })
        if transparent:
            try:
                no_brush = enum_member(Qt, 'BrushStyle', 'NoBrush')
                for i in range(sym.symbolLayerCount()):
                    sym_layer = sym.symbolLayer(i)
                    if sym_layer is not None and hasattr(sym_layer, 'setBrushStyle'):
                        sym_layer.setBrushStyle(no_brush)
            except (AttributeError, RuntimeError, TypeError):
                pass
        layer.setRenderer(QgsSingleSymbolRenderer(sym))
        layer.triggerRepaint()
    except (AttributeError, RuntimeError, TypeError) as exc:
        _log('设置栅格样式失败: %s' % exc)


def build_grid_layer(name, crs, region_geom, plan, progress=None, cancelled=None):
    """按方案生成栅格内存图层（不加入工程）；返回 (layer, stats)。取消时抛 GridCancelled。"""
    layer = create_grid_layer(name, crs)
    if layer is None:
        raise GridError('无法创建栅格内存图层（memory provider 不可用）。')
    layer_fields = layer.fields()
    provider = layer.dataProvider()
    batch = []
    count = 0
    clipped = 0
    for spec in numbered_cells(region_geom, plan, progress, cancelled):
        geom = _as_multi(spec['geom'])
        if geom is None:
            continue
        feat = QgsFeature()
        feat.setFields(layer_fields)
        feat.setGeometry(geom)
        feat.setAttributes([
            spec['gid'], int(spec['row']), int(spec['col']),
            round(spec['area_m2'], 2), '是' if spec['clipped'] else '否',
        ])
        batch.append(feat)
        count += 1
        if spec['clipped']:
            clipped += 1
        if len(batch) >= 2000:
            provider.addFeatures(batch)
            batch = []
    if batch:
        provider.addFeatures(batch)
    layer.updateExtents()
    try:
        layer.setCustomProperty(LAYER_KEY, '1')
        layer.setCustomProperty(LAYER_KEY + '/cell_m', str(plan.get('cell_m', '')))
    except (AttributeError, RuntimeError):
        pass
    apply_grid_style(layer)
    return layer, {
        'count': count, 'clipped': clipped,
        'cols': plan['cols'], 'rows': plan['rows'],
    }


def is_grid_layer(layer):
    try:
        return layer is not None and layer.customProperty(LAYER_KEY) == '1'
    except (AttributeError, RuntimeError):
        return False


# ----------------------------------------------------------------- 导出

def grid_table_rows(layer):
    """把栅格图层属性摊平成 (表头, 行列表)，供 xlsx / csv 导出。"""
    header = [FIELD_ID, FIELD_ROW, FIELD_COL, FIELD_AREA, FIELD_CLIP]
    rows = []
    try:
        iterator = layer.getFeatures()
    except (AttributeError, RuntimeError):
        return header, rows
    for feat in iterator:
        area = _attr(feat, FIELD_AREA)
        try:
            area_val = round(float(area), 2) if area is not None else ''
        except (TypeError, ValueError):
            area_val = ''
        row_no = to_int(_attr(feat, FIELD_ROW))
        col_no = to_int(_attr(feat, FIELD_COL))
        rows.append([
            text(_attr(feat, FIELD_ID)),
            '' if row_no is None else row_no,
            '' if col_no is None else col_no,
            area_val,
            text(_attr(feat, FIELD_CLIP)),
        ])
    return header, rows


def export_grid_layer(layer, path):
    """导出栅格图层：.gpkg / .shp 写几何+属性；.xlsx / .csv 写属性表。返回写入路径。"""
    if layer is None:
        raise GridError('没有可导出的栅格图层。')
    ext = os.path.splitext(path)[1].lower()
    if ext in ('.xlsx', '.csv'):
        header, rows = grid_table_rows(layer)
        return write_table(path, layer.name() or LAYER_NAME, header, rows)
    if ext == '.gpkg':
        driver = 'GPKG'
    elif ext == '.shp':
        driver = 'ESRI Shapefile'
    else:
        raise GridError('不支持的导出格式：%s（可选 .gpkg / .shp / .xlsx / .csv）' % (ext or '无扩展名'))
    opts = QgsVectorFileWriter.SaveVectorOptions()
    opts.driverName = driver
    opts.fileEncoding = 'UTF-8'
    opts.destinationCrs = layer.crs()
    if driver == 'GPKG':
        opts.layerName = layer.name()
        try:
            opts.actionOnExistingFile = (
                QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteLayer)
        except (AttributeError, RuntimeError) as exc:
            _log('当前 QGIS 不支持 CreateOrOverwriteLayer，改用默认写入: %s' % exc)
    res = QgsVectorFileWriter.writeAsVectorFormatV3(
        layer, path, QgsCoordinateTransformContext(), opts)
    if isinstance(res, tuple):
        err = res[0]
        msg = res[1] if len(res) > 1 else ''
    else:
        err, msg = res, ''
    if err != QgsVectorFileWriter.WriterError.NoError:
        detail = ('：%s' % msg) if msg else ''
        raise GridError('导出失败（错误码 %s）%s' % (err, detail))
    return path


# ----------------------------------------------------------------- 查询栅格包含哪些点

def _field_names(layer):
    try:
        return [f.name() for f in layer.fields()]
    except (AttributeError, RuntimeError, TypeError):
        return []


def _attr(feat, name):
    if not name:
        return None
    try:
        return feat[name]
    except (KeyError, IndexError, TypeError, AttributeError):
        return None


def _crs_equal(a, b):
    if a is b:
        return True
    try:
        return bool(a == b)
    except (AttributeError, TypeError):
        return False


def representative_point(geom):
    """要素代表点：点取自身坐标（多点取第一个），线/面取几何中心；取不到返回 None。"""
    if geom is None:
        return None
    try:
        if geom.isEmpty():
            return None
    except (AttributeError, RuntimeError):
        return None
    try:
        if geom.type() == _point_type():
            if geom.isMultipart():
                pts = geom.asMultiPoint()
                if pts:
                    return pts[0].x(), pts[0].y()
                return None
            p = geom.asPoint()
            return p.x(), p.y()
    except (AttributeError, RuntimeError, TypeError):
        pass
    try:
        cen = geom.centroid()
        if cen is not None and not cen.isEmpty():
            p = cen.asPoint()
            return p.x(), p.y()
    except (AttributeError, RuntimeError, TypeError):
        pass
    try:
        p = geom.boundingBox().center()
        return p.x(), p.y()
    except (AttributeError, RuntimeError, TypeError):
        return None


def query_points_in_grid(grid_layer, point_layer, include_empty=False, progress=None, cancelled=None):
    """查询每个栅格包含哪些点；返回结果字典（表头、行、统计、栅格几何）。

    点图层按要素代表点判断：点用自身坐标，面/线用几何中心；坐标会转到栅格图层坐标系。
    严格落在栅格内部的优先匹配；恰在公共边上的点归入按（行、列、ID）排序靠前的栅格。
    """
    if grid_layer is None or point_layer is None:
        raise GridError('请选择栅格图层与要查询的点图层。')
    cells = {}              # fid -> 记录
    order = []
    index = QgsSpatialIndex()
    index_ok = True
    grid_names = _field_names(grid_layer)
    has_id = FIELD_ID in grid_names
    has_row = FIELD_ROW in grid_names
    has_col = FIELD_COL in grid_names
    try:
        grid_features = grid_layer.getFeatures()
    except (AttributeError, RuntimeError):
        raise GridError('无法读取栅格图层的要素。')
    for feat in grid_features:
        try:
            geom = feat.geometry()
        except (AttributeError, RuntimeError, TypeError):
            geom = None
        if geom is None:
            continue
        try:
            if geom.isEmpty():
                continue
        except (AttributeError, RuntimeError):
            continue
        fid = feat.id()
        gid = text(_attr(feat, FIELD_ID)) if has_id else ''
        if not gid:
            gid = str(fid)
        row_no = to_int(_attr(feat, FIELD_ROW)) if has_row else None
        col_no = to_int(_attr(feat, FIELD_COL)) if has_col else None
        cells[fid] = {
            'fid': fid, 'gid': gid,
            'row': 0 if row_no is None else row_no,
            'col': 0 if col_no is None else col_no,
            'geom': QgsGeometry(geom), 'points': [],
        }
        order.append(fid)
        if index_ok:
            try:
                index.addFeature(feat)
            except (AttributeError, RuntimeError, TypeError):
                index_ok = False
    if not cells:
        raise GridError('所选栅格图层中没有有效的面要素。')

    def _sort_key(fid):
        rec = cells[fid]
        return rec['row'], rec['col'], rec['gid'], rec['fid']

    order.sort(key=_sort_key)

    names = _field_names(point_layer)
    name_field = guess_field(names, 'name') if names else ''
    cgi_field = guess_field(names, 'cgi') if names else ''
    try:
        layer_name = point_layer.name()
    except (AttributeError, RuntimeError):
        layer_name = ''
    xf = None
    p_crs = None
    try:
        p_crs = point_layer.crs()
        g_crs = grid_layer.crs()
        if not _crs_equal(p_crs, g_crs):
            xf = QgsCoordinateTransform(p_crs, g_crs, QgsProject.instance().transformContext())
    except (AttributeError, RuntimeError, TypeError):
        xf = None
    geographic = _is_geographic(p_crs)
    try:
        total = int(point_layer.featureCount() or 0)
    except (AttributeError, RuntimeError, TypeError, ValueError):
        total = 0
    points_in = 0
    points_out = 0
    points_skipped = 0
    seq = 0
    try:
        point_features = point_layer.getFeatures()
    except (AttributeError, RuntimeError):
        raise GridError('无法读取点图层的要素。')
    for seq, feat in enumerate(point_features, 1):
        if cancelled is not None and (seq & 255) == 1 and cancelled():
            raise GridCancelled()
        if progress is not None and (seq & 255) == 1:
            progress(seq, total)
        try:
            geom = feat.geometry()
        except (AttributeError, RuntimeError, TypeError):
            geom = None
        xy = representative_point(geom)
        if xy is None:
            points_skipped += 1
            continue
        x, y = float(xy[0]), float(xy[1])
        gx, gy = x, y
        if xf is not None:
            try:
                tp = xf.transform(QgsPointXY(x, y))
                gx, gy = tp.x(), tp.y()
            except (AttributeError, RuntimeError, TypeError):
                points_skipped += 1
                continue
        if index_ok:
            try:
                cand = index.intersects(QgsRectangle(gx, gy, gx, gy))
            except (AttributeError, RuntimeError, TypeError):
                index_ok = False
                cand = list(cells.keys())
        else:
            cand = list(cells.keys())
        cand = [fid for fid in cand if fid in cells]
        if not cand:
            points_out += 1
            continue
        cand.sort(key=_sort_key)
        pgeom = QgsGeometry.fromPointXY(QgsPointXY(gx, gy))
        chosen = None
        for fid in cand:
            try:
                if cells[fid]['geom'].contains(pgeom):
                    chosen = fid
                    break
            except (AttributeError, RuntimeError, TypeError):
                continue
        if chosen is None:
            chosen = cand[0]            # 恰在公共边上：归入排序靠前（ID 较小）的栅格
        label = text(_attr(feat, name_field)) if name_field else ''
        if not label and cgi_field:
            label = text(_attr(feat, cgi_field))
        if not label:
            label = '要素 %s' % feat.id()
        if geographic:
            px, py = round(x, 6), round(y, 6)
        else:
            px, py = round(x, 2), round(y, 2)
        cells[chosen]['points'].append({
            'label': label, 'x': px, 'y': py, 'layer': layer_name, 'seq': seq,
        })
        points_in += 1
    if progress is not None and seq >= 0:
        progress(seq, total)

    cell_rows = []
    point_rows = []
    geoms = {}
    with_points = 0
    for fid in order:
        rec = cells[fid]
        n = len(rec['points'])
        geoms[rec['gid']] = rec['geom']
        if n > 0:
            with_points += 1
        if n == 0 and not include_empty:
            continue
        labels = '、'.join(p['label'] for p in rec['points'])
        cell_rows.append([rec['gid'], rec['row'], rec['col'], n, labels])
        for p in rec['points']:
            point_rows.append([rec['gid'], rec['row'], rec['col'], p['label'],
                               p['x'], p['y'], p['layer']])
    return {
        'cell_header': list(GRID_QUERY_CELL_HEADER),
        'point_header': list(GRID_QUERY_POINT_HEADER),
        'cell_rows': cell_rows,
        'point_rows': point_rows,
        'geoms': geoms,
        'cells_total': len(order),
        'cells_with_points': with_points,
        'points_in': points_in,
        'points_out': points_out,
        'points_skipped': points_skipped,
    }
