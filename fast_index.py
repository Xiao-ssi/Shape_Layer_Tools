# -*- coding: utf-8 -*-
"""成对空间查询（空间连接）：一次算出「包围盒相交」的下标对。

大数据量下，逐个要素做半径查询的代价是灾难性的：200k 个小区、外扩 1 km 时，
每个要素都要扫上千个格子、比较几十万次，而真正需要精确判断的只有几百对——
QGIS 就是这么被拖到无响应的。

这里换成**扫描线**（plane sweep）：

1. 按包围盒 minx 排序，用一个按 maxx 排序的最小堆维护「仍在 x 区间内」的集合；
2. 每处理一个要素，先把 maxx + 外扩都追不上当前 minx 的从堆里弹掉（后面更不会相交）；
3. 堆里剩下的逐个判 y 相交（一次比较），相交即产出一对，天然不重复；
4. 可传 ``groups``（如模3 值），只产出同组的对，直接砍掉 2/3 的比较。

产出的是**精确的包围盒相交对**（含外扩），没有假阳性；复杂度 O(n log n + 命中数)，
与「每个要素能碰到几个」成正比，不会因为某个要素特别大而整体崩掉。
"""

import heapq


class BBoxJoin(object):
    """把 [(minx, miny, maxx, maxy)] 建成扫描线索引。"""

    def __init__(self, boxes, cell_size=0.0):
        self.boxes = list(boxes)
        self.cell = float(cell_size or 0.0)      # 兼容旧参数，扫描线用不到

    def pairs(self, expand=0.0, groups=None):
        """产出包围盒相交（含外扩）的下标对 (i, j)，i != j 且每对只出现一次。"""
        boxes = self.boxes
        count = len(boxes)
        if count < 2:
            return
        expand = max(float(expand or 0.0), 0.0)

        order = [i for i in range(count) if boxes[i]]
        if len(order) < 2:
            return
        order.sort(key=lambda i: boxes[i][0])

        # 堆里放 (maxx + 外扩, 下标)，按上界排序，追不上就弹掉
        heap = []
        for index in order:
            box = boxes[index]
            # 堆里放的是「maxx + 外扩」，追不上当前 minx 的后面更不可能相交，直接弹掉。
            # 留 1 µm 余量：调用方判「贴边算相交」时也用同一个量级，
            # 否则 1000.0000000002 这种浮点尾数会让刚好贴边的一对被弹掉。
            while heap and heap[0][0] < box[0] - 1e-6:
                heapq.heappop(heap)
            high_x = box[2] + expand
            low_y = box[1] - expand - 1e-6
            high_y = box[3] + expand + 1e-6
            group = groups[index] if groups is not None else None
            for _reach, other in heap:
                other_box = boxes[other]
                if other_box[3] < low_y or other_box[1] > high_y:
                    continue
                if groups is not None and groups[other] != group:
                    continue
                # 统一按「下标小的在前」产出，调用方拿到的顺序稳定
                yield (other, index) if other < index else (index, other)
            heapq.heappush(heap, (high_x, index))
