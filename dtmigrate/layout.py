"""Grid translation.

Grafana: 24 columns, one height unit ~= 30px row + 8px gap = 38px.
Classic Dynatrace: absolute pixels, snapped to a 38px grid.
So one Grafana column -> 76px (2 x 38) and one height unit -> 38px; all bounds
land on the 38px grid by construction. Gen3 uses a 24-col grid, so it is 1:1.
"""
from __future__ import annotations

GRID = 38
COL_PX = 2 * GRID
ROW_PX = GRID


def snap(px: float) -> int:
    return int(round(px / GRID)) * GRID


def classic_bounds(x: int, y: int, w: int, h: int) -> dict[str, int]:
    return {"top": snap(y * ROW_PX), "left": snap(x * COL_PX),
            "width": max(GRID, snap(w * COL_PX)), "height": max(GRID, snap(h * ROW_PX))}


def flatten_grafana(panels: list[dict]) -> list[tuple[dict, int]]:
    """Flatten Grafana panels (incl. panels nested inside collapsed rows).

    Returns (panel, absolute_y) pairs in display order. A collapsed row keeps
    its children in row["panels"] with y values from when it was expanded, and
    occupies a single height unit in the outer layout, so everything below it
    is pushed down by the height of the children we unfold.
    """
    out: list[tuple[dict, int]] = []
    shift = 0
    for p in sorted(panels, key=lambda p: (_pos(p)["y"], _pos(p)["x"])):
        y = _pos(p)["y"] + shift
        out.append((p, y))
        children = p.get("panels") or []
        if p.get("type") == "row" and children:
            top = min(_pos(c)["y"] for c in children)
            bottom = max(_pos(c)["y"] + _pos(c)["h"] for c in children)
            for c in sorted(children, key=lambda c: (_pos(c)["y"], _pos(c)["x"])):
                out.append((c, y + 1 + _pos(c)["y"] - top))
            shift += bottom - top
    return out


GRAFANA_CELL_PX, GRAFANA_VMARGIN_PX = 30, 8      # Grafana grid cell height and vertical margin
DEFAULT_ROW_PX, DEFAULT_SPAN = 250, 4


def _grid_height(height) -> int:
    """Legacy row/panel pixel height ("250px" or 250) -> grid units, as Grafana's schema-16 migration does."""
    try:
        px = int(str(height).replace("px", "").strip()) if height not in (None, "") else DEFAULT_ROW_PX
    except ValueError:
        px = DEFAULT_ROW_PX
    px = max(px, GRAFANA_CELL_PX * 3)
    return -(-px // (GRAFANA_CELL_PX + GRAFANA_VMARGIN_PX))


def upgrade_rows(rows: list[dict]) -> list[dict]:
    """Pre-schema-16 `rows[]` dashboards -> `panels[]` with gridPos (Grafana's own upgrade, simplified).

    span (12 columns) x2 -> w; row height (px) -> h; panels wrap at 24 columns; one row panel per row when
    rows are titled, collapsed or there is more than one row. A collapsed row keeps its children nested
    in row["panels"], which flatten_grafana() unfolds. The input is not modified."""
    panels, y = [], 0
    show_rows = len(rows) > 1
    for row in rows:
        collapsed = bool(row.get("collapse"))
        row_h = _grid_height(row.get("height"))
        holder = None
        if row.get("showTitle") or collapsed or show_rows:
            holder = {"type": "row", "title": row.get("title") or "", "collapsed": collapsed,
                      "gridPos": {"x": 0, "y": y, "w": 24, "h": 1}, "panels": []}
            panels.append(holder)
            y += 1
        x, line_y, line_h = 0, y, 0
        for p in row.get("panels") or []:
            w = min(24, max(1, int(float(p.get("span") or DEFAULT_SPAN) * 2)))
            h = _grid_height(p["height"]) if p.get("height") else row_h
            if x + w > 24:
                line_y, x, line_h = line_y + line_h, 0, 0
            child = {k: v for k, v in p.items() if k not in ("span", "height")}
            child["gridPos"] = {"x": x, "y": line_y, "w": w, "h": h}
            (holder["panels"] if collapsed else panels).append(child)
            x, line_h = x + w, max(line_h, h)
        if not collapsed:
            y = line_y + line_h
    return panels


def _pos(p: dict) -> dict:
    g = p.get("gridPos") or {}
    return {"x": g.get("x", 0), "y": g.get("y", 0), "w": g.get("w", 12), "h": g.get("h", 8)}


def overlaps(a: tuple, b: tuple) -> bool:
    """a, b = (x, y, w, h)"""
    return a[0] < b[0] + b[2] and b[0] < a[0] + a[2] and a[1] < b[1] + b[3] and b[1] < a[1] + a[3]
