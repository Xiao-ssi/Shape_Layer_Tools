# -*- coding: utf-8 -*-
"""PCI 规划核心：同频模3 / 模30 冲突分析、复用清单与参考 PCI 建议。

判定口径（与业界通行做法一致）：
- 模3（PCI % 3）相同 → PSS 相同，RS 位置重叠，最容易互相干扰；
- 模30（PCI % 30）相同 → PSS+SSS 序列相同，冲突更重（模30 相同必然模3 相同）；
- 复用距离：同 PCI 在复用距离之外可以再用，距离之内应换值；
- 冲突面：把扇区外扩「扇区外扩距离」后仍与别的扇区相交，再叠加同频同模条件。
"""

import math

from qgis.PyQt.QtCore import QSettings
from qgis.PyQt.QtGui import QColor

from .cell_data import Grid, bbox_gap, polygon_distance, text
from .fast_index import BBoxJoin

MAX_PCI = 1007
DEFAULT_ANALYZE_KM = 3.0
DEFAULT_EXPAND_M = 1000.0
DEFAULT_REUSE_KM = 10.0
DEFAULT_RADIUS_M = 150.0
MAX_SUGGESTION_TARGETS = 400      # 冲突过多时只为前若干个目标算参考 PCI
REUSE_COUNT_CAP = 400             # 复用半径内邻居超过这个数就不再数了（记「N+」）
EXACT_COUNT_LIMIT = 1200          # 小区数不超过它就精确统计复用半径内邻居数

COLOR_MOD3 = '#00bcd4'          # 模3 相同：青色
COLOR_MOD30 = '#e53935'         # 模30 相同：红色
COLOR_SELECT = '#ff9800'        # 当前选中小区：橙色
SETTING_PREFIX = 'excel_shape/pci/'

CONFLICT_HEADER = ['冲突类型', '级别', '小区A', 'CGIA', 'PCI_A', '小区B', 'CGIB', 'PCI_B',
                   '距离(米)', '频段A', '频段B', '建议调整', '建议说明']
REUSE_HEADER = ['小区名称', 'CGI', 'PCI', '模3', '模30', '频段',
                '最近同PCI(米)', '最近同模3(米)', '最近同模30(米)',
                '复用距离内同频小区数', '参考PCI']


# ------------------------------------------------------------------ 基本规则

def mod3(pci):
    return int(pci) % 3


def mod30(pci):
    return int(pci) % 30


def valid_pci(pci):
    return pci is not None and 0 <= int(pci) <= MAX_PCI


def same_freq(a, b):
    """同频判断：任一侧频段为空时按同频处理（宁可多报，不漏报）。"""
    if not a.band or not b.band:
        return True
    return a.band == b.band


def conflict_kind(pci_a, pci_b):
    """两 PCI 的冲突类型；无冲突返回 ''。"""
    if pci_a is None or pci_b is None:
        return ''
    if int(pci_a) == int(pci_b):
        return 'PCI相同'
    if int(pci_a) % 30 == int(pci_b) % 30:
        return '模30'
    if int(pci_a) % 3 == int(pci_b) % 3:
        return '模3'
    return ''


def conflict_level(kind):
    if kind in ('PCI相同', '模30'):
        return '严重'
    if kind == '模3':
        return '一般'
    return ''


def bounding_radius(rec):
    """小区中心到其面最远顶点的距离（米），用于粗筛搜索半径。"""
    if not rec.shape:
        return 0.0
    return max(math.hypot(x - rec.x, y - rec.y) for x, y in rec.shape)


_GEOS_OK = [True]


def _qgs_geometry(rec):
    """懒建 QgsGeometry（局部米制），给 GEOS 的 C++ 距离用；建不了返回 None。"""
    if rec.geom_obj is not None:
        return rec.geom_obj or None
    obj = False
    try:
        from qgis.core import QgsGeometry, QgsPointXY

        shape = rec.shape or []
        if len(shape) >= 3:
            obj = QgsGeometry.fromPolygonXY([[QgsPointXY(x, y) for x, y in shape]])
    except (AttributeError, RuntimeError, TypeError, ImportError):
        obj = False
    rec.geom_obj = obj
    return obj or None


def _shape_distance(a, b):
    """两个面的最短距离（米）；包围盒相距已超过时不调用本函数。

    优先走 GEOS（C++，比纯 Python 的逐段距离快两个数量级），
    取不到 QgsGeometry 时退回 Python 实现，行为一致。
    """
    if _GEOS_OK[0]:
        geom_a = _qgs_geometry(a)
        geom_b = _qgs_geometry(b)
        if geom_a is not None and geom_b is not None:
            try:
                return float(geom_a.distance(geom_b))
            except (AttributeError, RuntimeError, TypeError, ValueError):
                _GEOS_OK[0] = False
    return polygon_distance(a.shape, b.shape)


def build_grid(records):
    """按小区中心建索引，桶大小取平均间距的 2 倍。"""
    grid = Grid.for_points([(rec.x, rec.y) for rec in records])
    for rec in records:
        grid.add(rec, rec.x, rec.y)
    return grid


def nearby(records, grid, target, radius_m):
    """返回半径内的其他小区 [(中心距离, 记录)]。"""
    out = []
    for dist, other in grid.query(target.x, target.y, radius_m):
        if other is target:
            continue
        out.append((dist, other))
    return out


def overlapping(records, grid, expand_m, freq_only=True, progress=None, cancelled=None):
    """外扩后仍相交的小区对：[(A, B, 面距离, 冲突类型)]。

    只在「同频 + 模3 或模30 相同」时返回——这正是需要调整 PCI 的对。

    实现要点（大数据量不卡死的关键）：
    - 用包围盒空间连接一次算出「可能相交」的对，按模3 分组（模30 相同必然模3
      相同），候选量直接降到约 1/3，且不再对每个要素扫一遍周边格子；
    - 逐层筛：包围盒间距 → 精确面距离（优先 GEOS C++）→ 冲突类型；
    - ``progress(done, 0)`` 表示不确定进度，只在片段里刷新界面。
    """
    result = []
    if not records:
        return result
    index = [i for i, rec in enumerate(records) if rec.pci is not None]
    if len(index) < 2:
        return result

    boxes = [records[i].bbox for i in index]
    groups = [int(records[i].pci) % 3 for i in index]
    join = BBoxJoin(boxes)
    limit = expand_m + 1e-6

    checked = 0
    for a, b in join.pairs(expand_m, groups):
        rec_a = records[index[a]]
        rec_b = records[index[b]]
        if freq_only and not same_freq(rec_a, rec_b):
            continue
        if bbox_gap(rec_a.bbox, rec_b.bbox) > limit:
            continue
        distance = _shape_distance(rec_a, rec_b)
        if distance > limit:
            continue
        kind = conflict_kind(rec_a.pci, rec_b.pci)
        if not kind:
            continue
        result.append((rec_a, rec_b, distance, kind))
        checked += 1
        if progress is not None and checked % 200 == 0:
            if cancelled is not None and cancelled():
                raise PciCancelled('已取消')
            progress(checked, 0)
    if progress is not None:
        progress(0, 0)
    return result


class PciCancelled(Exception):
    """用户取消分析。"""


# ------------------------------------------------------------------ 建议

def _near_sets(target, others):
    """半径内的占用情况：模3/模30/具体 PCI → 最近距离。"""
    used3 = {}
    used30 = {}
    used = {}
    for dist, other in others:
        if other is target or other.pci is None:
            continue
        used3.setdefault(other.pci % 3, dist)
        used30.setdefault(other.pci % 30, dist)
        used.setdefault(other.pci, dist)
    return used3, used30, used


def _nearby_filtered(target, grid, radius, freq_only):
    """半径内的同频邻居（含自身之外的全部小区），按距离升序。"""
    out = []
    for dist, other in grid.query(target.x, target.y, radius):
        if other is target:
            continue
        if freq_only and not same_freq(target, other):
            continue
        out.append((dist, other))
    return out


def _occupancy(target, grid, reuse_m, freq_only=True):
    """复用距离内的占用情况；半径逐步放大，3 个模3 + 30 个模30 都凑齐就提前停。

    半径放大只为了少扫格子：所有「最近距离」都取第一次出现的（距离升序），
    结果与一次性查满复用距离完全一致；提前停只会漏掉「更远处还占着的 PCI」，
    而推荐值本身已经要求复用距离内同模3/同模30 都没被占用，不影响结论。
    """
    radius = max(min(400.0, reuse_m), 50.0)
    while True:
        nearby = _nearby_filtered(target, grid, radius, freq_only)
        if radius >= reuse_m:
            return nearby
        seen3 = set()
        seen30 = set()
        for _dist, other in nearby:
            if other.pci is None:
                continue
            seen3.add(int(other.pci) % 3)
            seen30.add(int(other.pci) % 30)
        if len(seen3) >= 3 and len(seen30) >= 30:
            return nearby
        radius = min(radius * 2.0, reuse_m)


def suggest(target, grid, reuse_m, freq_only=True, limit=5):
    """给目标小区推荐参考 PCI（按「模3 未占用 → 模30 未占用 → 距离最远」排序）。"""
    if target.pci is not None and not valid_pci(target.pci):
        return []
    radius = max(float(reuse_m), 100.0)
    others = _occupancy(target, grid, radius, freq_only)
    used3, used30, used = _near_sets(target, others)

    candidates = []
    for pci in range(MAX_PCI + 1):
        d3 = used3.get(pci % 3)
        d30 = used30.get(pci % 30)
        hit3 = d3 is not None and d3 <= radius
        hit30 = d30 is not None and d30 <= radius
        in_use = pci in used and used[pci] <= radius
        safe3 = min(d3, radius) if d3 is not None else radius
        safe30 = min(d30, radius) if d30 is not None else radius
        score = (1 if hit3 else 0, 1 if hit30 else 0, 1 if in_use else 0,
                 -safe3, -safe30, pci)
        candidates.append((score, pci, d3, d30, in_use))
    candidates.sort()
    out = []
    for _score, pci, d3, d30, in_use in candidates[:max(1, limit)]:
        out.append({
            'pci': pci,
            'mod3': pci % 3,
            'mod30': pci % 30,
            'same_mod3_m': d3,
            'same_mod30_m': d30,
            'in_use_m': used.get(pci),
            'text': describe_candidate(pci, d3, d30, in_use, radius),
        })
    return out


def describe_candidate(pci, same_mod3_m, same_mod30_m, in_use, reuse_m):
    """候选 PCI 的一句话说明。"""
    parts = ['模3=%d' % (pci % 3), '模30=%d' % (pci % 30)]
    if same_mod3_m is not None and same_mod3_m <= reuse_m:
        parts.append('同模3最近 %.1f km' % (same_mod3_m / 1000.0))
    else:
        parts.append('复用距离内无同模3')
    if same_mod30_m is not None and same_mod30_m <= reuse_m:
        parts.append('同模30最近 %.1f km' % (same_mod30_m / 1000.0))
    else:
        parts.append('复用距离内无同模30')
    if in_use:
        parts.append('该 PCI 在复用距离内已被占用')
    return '；'.join(parts)


# ------------------------------------------------------------------ 分析结果

def analyze(records, grid, expand_m, reuse_m, freq_only=True, progress=None, cancelled=None):
    """冲突清单：每对一行，附带对 B 侧的参考 PCI 建议。

    参考 PCI 只给前 ``MAX_SUGGESTION_TARGETS`` 个不同目标算（每个目标要扫一遍
    复用半径），冲突成千上万时不至于把界面拖死，其余行留空并给出说明。
    """
    pairs = overlapping(records, grid, expand_m, freq_only, progress, cancelled)
    cache = {}
    rows = []
    for a, b, distance, kind in pairs:
        target = b
        if a.pci is not None and b.pci is not None and int(b.pci) < int(a.pci):
            target = a
        key = id(target)
        if key not in cache:
            if len(cache) >= MAX_SUGGESTION_TARGETS:
                cache[key] = None          # 明确标记「这个目标不再算建议」
            else:
                cache[key] = suggest(target, grid, reuse_m, freq_only, limit=1)
        picked = cache[key]
        better = picked[0] if picked else None
        if better:
            adjust = '%s → %s' % (target.pci, better['pci'])
            note = '%s：%s' % (target.label(), better['text'])
        elif picked is None:
            adjust = ''
            note = '冲突过多，未逐条给出参考 PCI；建议先按清单批量整改后重新分析'
        else:
            adjust = ''
            note = ''
        rows.append({
            '冲突类型': kind,
            '级别': conflict_level(kind),
            '小区A': a.label(),
            'CGIA': a.cgi,
            'PCI_A': a.pci,
            '小区B': b.label(),
            'CGIB': b.cgi,
            'PCI_B': b.pci,
            '距离(米)': '%.0f' % distance,
            '频段A': a.band,
            '频段B': b.band,
            '建议调整': adjust,
            '建议说明': note,
        })
    rows.sort(key=lambda row: (0 if row['级别'] == '严重' else 1, row['冲突类型']))
    return rows


def _reuse_survey(rec, grid, reuse_m, freq_only=True, exact_count=True):
    """复用半径内的调查：同 PCI / 同模3 / 同模30 的最近距离 + 同频邻居数。

    半径从 500 米起逐步放大：三类最近距离都找到、或邻居数已超过上限、
    或已到复用距离就停——避免为每个小区都扫一遍 10 公里半径的格子
    （几十万小区时这一步能省掉好几个数量级）。
    返回 (near, exact)：exact=False 表示邻居数只数到一部分（导出记「N+」）。
    小区数量很少时（``exact_count``）直接查满复用距离，计数保持精确。
    """
    if exact_count:
        return _nearby_filtered(rec, grid, reuse_m, freq_only), True
    radius = max(min(500.0, reuse_m), 50.0)
    while True:
        near = _nearby_filtered(rec, grid, radius, freq_only)
        if radius >= reuse_m:
            return near, True
        if len(near) >= REUSE_COUNT_CAP:
            return near, False
        own3 = int(rec.pci) % 3 if rec.pci is not None else None
        own30 = int(rec.pci) % 30 if rec.pci is not None else None
        found_pci = found3 = found30 = False
        for _dist, other in near:
            pci = other.pci
            if pci is None or not valid_pci(pci):
                continue
            if pci == rec.pci:
                found_pci = True
            if own3 is not None and int(pci) % 3 == own3:
                found3 = True
            if own30 is not None and int(pci) % 30 == own30:
                found30 = True
            if found3 and found30 and found_pci:
                return near, False
        radius = min(radius * 2.0, reuse_m)


def reuse_rows(records, grid, reuse_m, freq_only=True, progress=None, cancelled=None):
    """同频复用清单：每个小区在复用距离内的最近同 PCI / 同模3 / 同模30 距离。"""
    rows = []
    total = len(records)
    exact_count = total <= EXACT_COUNT_LIMIT
    for index, rec in enumerate(records):
        if progress is not None and index % 50 == 0:
            if cancelled is not None and cancelled():
                raise PciCancelled('已取消')
            progress(index, total)
        near, exact = _reuse_survey(rec, grid, reuse_m, freq_only, exact_count)
        best_pci = None
        best3 = None
        best30 = None
        own3 = int(rec.pci) % 3 if rec.pci is not None else None
        own30 = int(rec.pci) % 30 if rec.pci is not None else None
        for dist, other in near:
            pci = other.pci
            if pci is None:
                continue
            if pci == rec.pci and best_pci is None:
                best_pci = dist
            if own3 is not None and int(pci) % 3 == own3 and best3 is None:
                best3 = dist
            if own30 is not None and int(pci) % 30 == own30 and best30 is None:
                best30 = dist
        rows.append({
            '小区名称': rec.name or rec.cgi,
            'CGI': rec.cgi,
            'PCI': text(rec.pci),
            '模3': mod3(rec.pci) if rec.pci is not None else '',
            '模30': mod30(rec.pci) if rec.pci is not None else '',
            '频段': rec.band,
            '最近同PCI(米)': '' if best_pci is None else '%.0f' % best_pci,
            '最近同模3(米)': '' if best3 is None else '%.0f' % best3,
            '最近同模30(米)': '' if best30 is None else '%.0f' % best30,
            '复用距离内同频小区数': len(near) if exact else '%d+' % len(near),
            '参考PCI': '',
        })
    if progress is not None:
        progress(total, total)
    return rows


def export_reuse(path, rows):
    from .cell_data import write_table

    values = [[row.get(key, '') for key in REUSE_HEADER] for row in rows]
    return write_table(path, 'PCI复用清单', REUSE_HEADER, values)


def export_rows(path, rows):
    """导出冲突明细（xlsx / csv）。"""
    from .cell_data import write_table

    header = CONFLICT_HEADER
    values = [[row.get(key, '') for key in header] for row in rows]
    return write_table(path, 'PCI冲突明细', header, values)


# ------------------------------------------------------------------ 颜色记忆

def read_color(key, default):
    value = str(QSettings().value(SETTING_PREFIX + key, default) or default)
    color = QColor(value)
    return value if color.isValid() else default


def save_color(key, color_name):
    color = QColor(color_name)
    if color.isValid():
        QSettings().setValue(SETTING_PREFIX + key, color.name())


def read_number(key, default):
    try:
        return float(QSettings().value(SETTING_PREFIX + key, default) or default)
    except (TypeError, ValueError):
        return default


def save_number(key, value):
    QSettings().setValue(SETTING_PREFIX + key, value)


# ------------------------------------------------------------------ 文字

def summary_for(target, neighbors, analyze_m):
    """点击查看时的一句话汇总。"""
    if target is None:
        return ''
    count3 = sum(1 for _d, other in neighbors
                 if other.pci is not None and target.pci is not None
                 and other.pci % 3 == target.pci % 3)
    count30 = sum(1 for _d, other in neighbors
                  if other.pci is not None and target.pci is not None
                  and other.pci % 30 == target.pci % 30)
    text_ = ('%s：PCI %s（模3=%s、模30=%s），%.1f km 内同频小区 %d 个，'
             '同模3 %d 个、同模30 %d 个。')
    return text_ % (target.label(), target.pci if target.pci is not None else '空',
                    mod3(target.pci) if target.pci is not None else '-',
                    mod30(target.pci) if target.pci is not None else '-',
                    analyze_m / 1000.0, len(neighbors), count3, count30)


def row_for_neighbor(target, other, distance):
    """点击查看列表的一行。"""
    kind = conflict_kind(target.pci, other.pci) if (target.pci is not None) else ''
    return {
        '冲突类型': kind or '无',
        '小区': other.label(),
        'CGI': other.cgi,
        'PCI': text(other.pci),
        '模3': mod3(other.pci) if other.pci is not None else '',
        '模30': mod30(other.pci) if other.pci is not None else '',
        '距离(米)': '%.0f' % distance,
        '频段': other.band,
    }
