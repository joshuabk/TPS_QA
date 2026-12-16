"""Charts drawn as inline SVG on the server: no JavaScript, no network, prints cleanly."""
from html import escape

INK = "#1f2933"
MUTED = "#6b7785"
GRID = "#e3e7ec"
OK = "#2f6fb0"
BAD = "#c0392b"
FONT = "font-family:-apple-system,'Segoe UI',Roboto,Arial,sans-serif"


def _nice(v):
    return f"{v:.3g}"


def _frame(w, h, body, title=""):
    t = f"<title>{escape(title)}</title>" if title else ""
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="100%" '
            f'style="max-width:{w}px;{FONT};font-size:11px" role="img">{t}{body}</svg>')


def histogram(hist, tol, unit="%", title="Distribution of dose differences"):
    edges, counts = hist.get("edges") or [], hist.get("counts") or []
    if not counts:
        return "<p class='muted'>No points.</p>"
    w, h, ml, mr, mt, mb = 560, 240, 52, 12, 12, 40
    pw, ph = w - ml - mr, h - mt - mb
    lo, hi = edges[0], edges[-1]
    top = max(counts) or 1
    sx = lambda v: ml + (v - lo) / (hi - lo) * pw            # noqa: E731
    out = []
    # tolerance band
    if tol and unit == "%":
        a, b = max(lo, -tol), min(hi, tol)
        if b > a:
            out.append(f'<rect x="{sx(a):.1f}" y="{mt}" width="{sx(b) - sx(a):.1f}" height="{ph}" fill="#eef4fb"/>')
    for i in range(5):
        y = mt + ph - i * ph / 4
        out.append(f'<line x1="{ml}" x2="{w - mr}" y1="{y:.1f}" y2="{y:.1f}" stroke="{GRID}"/>')
        out.append(f'<text x="{ml - 6}" y="{y + 4:.1f}" text-anchor="end" fill="{MUTED}">{int(round(top * i / 4))}</text>')
    for i, c in enumerate(counts):
        if not c:
            continue
        x0, x1 = sx(edges[i]), sx(edges[i + 1])
        mid = (edges[i] + edges[i + 1]) / 2
        color = OK if (unit != "%" or abs(mid) <= tol) else BAD
        bh = c / top * ph
        out.append(f'<rect x="{x0 + 0.5:.1f}" y="{mt + ph - bh:.1f}" width="{max(x1 - x0 - 1, 1):.1f}" '
                   f'height="{bh:.1f}" fill="{color}"><title>{_nice(edges[i])} to {_nice(edges[i + 1])} {unit}: '
                   f'{c} points</title></rect>')
    for v in (lo, lo / 2, 0, hi / 2, hi):
        out.append(f'<text x="{sx(v):.1f}" y="{h - mb + 16}" text-anchor="middle" fill="{MUTED}">{_nice(v)}</text>')
    out.append(f'<text x="{ml + pw / 2}" y="{h - 6}" text-anchor="middle" fill="{INK}">'
               f'new − reference ({escape(unit)}); end bins include everything beyond ±{_nice(hi)}</text>')
    out.append(f'<line x1="{ml}" x2="{w - mr}" y1="{mt + ph}" y2="{mt + ph}" stroke="{INK}"/>')
    return _frame(w, h, "".join(out), title)


def scatter(points, tol, mode_label, which=1, unit="%"):
    """points: [dose_cGy, pct, within, diff_cgy]; which=1 plots pct, which=3 plots cGy."""
    pts = [p for p in points if p[which] is not None and abs(p[which]) < 1e8]
    if not pts:
        return "<p class='muted'>No points.</p>"
    w, h, ml, mr, mt, mb = 560, 260, 56, 12, 12, 40
    pw, ph = w - ml - mr, h - mt - mb
    xmax = max(p[0] for p in pts) or 1
    ymax = max(max(abs(p[which]) for p in pts), (tol * 1.5 if unit == "%" else 0.02))
    sx = lambda v: ml + v / xmax * pw                     # noqa: E731
    sy = lambda v: mt + ph / 2 - v / ymax * ph / 2         # noqa: E731
    out = []
    if unit == "%":
        out.append(f'<rect x="{ml}" y="{sy(tol):.1f}" width="{pw}" height="{sy(-tol) - sy(tol):.1f}" fill="#eef4fb"/>')
    for v in (-ymax, -ymax / 2, 0, ymax / 2, ymax):
        out.append(f'<line x1="{ml}" x2="{w - mr}" y1="{sy(v):.1f}" y2="{sy(v):.1f}" stroke="{GRID}"/>')
        out.append(f'<text x="{ml - 6}" y="{sy(v) + 4:.1f}" text-anchor="end" fill="{MUTED}">{_nice(v)}</text>')
    for p in pts:
        c = OK if p[2] else BAD
        r = 1.6 if p[2] else 2.6
        out.append(f'<circle cx="{sx(p[0]):.1f}" cy="{sy(p[which]):.1f}" r="{r}" fill="{c}" fill-opacity="0.6"/>')
    for v in (0, xmax / 4, xmax / 2, 3 * xmax / 4, xmax):
        out.append(f'<text x="{sx(v):.1f}" y="{h - mb + 16}" text-anchor="middle" fill="{MUTED}">{v:.0f}</text>')
    out.append(f'<text x="{ml + pw / 2}" y="{h - 6}" text-anchor="middle" fill="{INK}">reference dose (cGy)</text>')
    out.append(f'<text x="12" y="{mt + ph / 2}" transform="rotate(-90 12 {mt + ph / 2})" text-anchor="middle" '
               f'fill="{INK}">new − reference ({escape(unit)}{", " + escape(mode_label) if unit == "%" else ""})</text>')
    return _frame(w, h, "".join(out), "Dose difference against dose")


def _diverging(v, lim):
    if v is None:
        return "#f4f5f7"
    t = max(-1.0, min(1.0, v / lim)) if lim else 0.0
    if t >= 0:   # white -> red
        r, g, b = 255, int(255 - 160 * t), int(255 - 170 * t)
    else:        # white -> blue
        t = -t
        r, g, b = int(255 - 190 * t), int(255 - 120 * t), 255
    return f"rgb({r},{g},{b})"


def plane_map(plane, tol, marker=None, key="pct", unit="%"):
    vals = plane.get(key) or plane.get("pct")
    us, vs = plane["u_mm"], plane["v_mm"]
    if not us or not vs:
        return "<p class='muted'>No points in this plane.</p>"
    cell = max(3, min(14, int(300 / max(len(us), len(vs)))))
    ml, mt, mb = 40, 8, 34
    w = ml + cell * len(us) + 18
    h = mt + cell * len(vs) + mb
    # Drawn the way a treatment planning system shows a head-first supine patient (DICOM patient coordinates:
    # +x = patient left, +y = posterior, +z = superior): axial with anterior at the top, so y grows DOWNWARD;
    # coronal and sagittal with superior at the top, so z grows upward.
    v_down = plane["v_axis"] == "y"
    ends = {"x": ("R", "L"), "y": ("A", "P"), "z": ("I", "S")}       # (low end, high end) of each axis

    def row_of(j):
        return j if v_down else nv - 1 - j
    finite = [abs(v) for row in vals for v in row if v is not None and abs(v) < 1e8]
    lim = max(finite + [tol * 2 if unit == "%" else 0.02])
    out = [f'<rect x="{ml}" y="{mt}" width="{cell * len(us)}" height="{cell * len(vs)}" fill="#f4f5f7"/>']
    nv = len(vs)
    tips = len(us) * len(vs) <= 3000          # hover values only on smaller maps, to keep pages light
    for j, row in enumerate(vals):
        for i, v in enumerate(row):
            x = ml + i * cell
            y = mt + row_of(j) * cell
            stroke = ' stroke="#000" stroke-width="0.6"' if (v is not None and unit == "%" and abs(v) > tol) else ""
            if v is None and not tips:
                continue
            tip = (f'<title>{plane["u_axis"]}={us[i]:g}, {plane["v_axis"]}={vs[j]:g} mm: '
                   f'{"below threshold in both" if v is None else _nice(v) + " " + unit}</title>') if tips else ""
            out.append(f'<rect x="{x}" y="{y}" width="{cell}" height="{cell}" fill="{_diverging(v, lim)}"{stroke}>'
                       f'{tip}</rect>')
    if marker:
        mu, mv = marker
        if mu in us and mv in vs:
            x = ml + us.index(mu) * cell + cell / 2
            y = mt + row_of(vs.index(mv)) * cell + cell / 2
            out.append(f'<circle cx="{x}" cy="{y}" r="{cell * 0.9:.1f}" fill="none" stroke="{INK}" stroke-width="1.5"/>')
    out.append(f'<text x="{ml}" y="{h - 18}" fill="{MUTED}">{plane["u_axis"]}: {us[0]:g} to {us[-1]:g} mm</text>')
    u_lo, u_hi = ends.get(plane["u_axis"], ("", ""))
    v_lo, v_hi = ends.get(plane["v_axis"], ("", ""))
    top, bottom = (v_lo, v_hi) if v_down else (v_hi, v_lo)
    mid_y = mt + cell * nv / 2 + 4
    out.append(f'<text x="{ml - 6}" y="{mt + 10}" text-anchor="end" font-weight="700" fill="{INK}">{top}</text>')
    out.append(f'<text x="{ml - 6}" y="{mt + cell * nv - 2}" text-anchor="end" font-weight="700" fill="{INK}">{bottom}</text>')
    out.append(f'<text x="{ml - 18}" y="{mid_y}" text-anchor="end" font-weight="700" fill="{INK}">{u_lo}</text>')
    out.append(f'<text x="{ml + cell * len(us) + 4}" y="{mid_y}" font-weight="700" fill="{INK}">{u_hi}</text>')
    out.append(f'<text x="{ml}" y="{h - 5}" fill="{MUTED}">{plane["v_axis"]}: {vs[0]:g} to {vs[-1]:g} mm ({"down" if v_down else "up"}); '
               f'colour ±{_nice(lim)} {unit}</text>')
    return _frame(w, h, "".join(out), f"Difference map, {plane['fixed_axis']} = {plane['fixed_mm']:g} mm")


def fixed_histogram(hist, title="Distribution of local dose differences"):
    """Histogram with the same bins for every plan: hist = {"tol", "span", "counts"} (bins in tolerances)."""
    counts = (hist or {}).get("counts") or []
    total = sum(counts)
    if not total:
        return "<p class='muted'>No points. Press “Compare all again” on the Dose grids page if this import was compared with an older app version.</p>"
    tol, span = hist["tol"], hist["span"]
    w, h, ml, mr, mt, mb = 560, 230, 56, 12, 16, 44
    pw, ph = w - ml - mr, h - mt - mb
    n = len(counts)
    top = max(counts)
    sx = lambda v: ml + (v + span) / (2 * span) * pw       # noqa: E731  (v in tolerances)
    out = []
    for i in range(5):
        y = mt + ph - i * ph / 4
        out.append(f'<line x1="{ml}" x2="{w - mr}" y1="{y:.1f}" y2="{y:.1f}" stroke="{GRID}"/>')
        out.append(f'<text x="{ml - 6}" y="{y + 4:.1f}" text-anchor="end" fill="{MUTED}">{100.0 * top * i / 4 / total:.3g} %</text>')
    bw = 2 * span / n
    for i, c in enumerate(counts):
        if not c:
            continue
        a, b = -span + i * bw, -span + (i + 1) * bw
        inside = abs((a + b) / 2) < 1
        bh = max(c / top * ph, 1.5)
        ends = (" or beyond" if i in (0, n - 1) else "")
        out.append(f'<rect x="{sx(a) + 1:.1f}" y="{mt + ph - bh:.1f}" width="{sx(b) - sx(a) - 2:.1f}" height="{bh:.1f}" '
                   f'fill="{OK if inside else BAD}"><title>{_nice(a * tol)} to {_nice(b * tol)} %{ends}: {c} points '
                   f'({100.0 * c / total:.3g} %)</title></rect>')
    for v in (-1, 1):
        out.append(f'<line x1="{sx(v):.1f}" x2="{sx(v):.1f}" y1="{mt - 4}" y2="{mt + ph}" stroke="{BAD}" stroke-dasharray="4 3"/>')
        out.append(f'<text x="{sx(v):.1f}" y="{mt - 6}" text-anchor="middle" fill="{BAD}">{v * tol:+g} %</text>')
    for v in (-3, -2, -1, 0, 1, 2, 3):
        lab = f"{v * tol:g}" if abs(v) < 3 else ("≤ " if v < 0 else "≥ ") + f"{v * tol:g}"
        out.append(f'<text x="{sx(v):.1f}" y="{h - mb + 16}" text-anchor="middle" fill="{MUTED}">{lab}</text>')
    out.append(f'<text x="{ml + pw / 2}" y="{h - 8}" text-anchor="middle" fill="{INK}">'
               f'new − reference, % of local dose ({total:,} points)</text>')
    out.append(f'<line x1="{ml}" x2="{w - mr}" y1="{mt + ph}" y2="{mt + ph}" stroke="{INK}"/>')
    return _frame(w, h, "".join(out), title)


def profile(prof, axis, tol, title="Reference and new dose along a line through the worst point"):
    """Reference and new dose overlaid along one axis, with the percentage difference underneath."""
    pos = (prof or {}).get("pos") or []
    if len(pos) < 2:
        return "<p class='muted'>No profile.</p>"
    old, new, pct, within = prof["old"], prof["new"], prof["pct"], prof["within"]
    w, ml, mr, mt = 560, 56, 14, 22
    h1, gap, h2, mb = 190, 26, 90, 40
    h = mt + h1 + gap + h2 + mb
    pw = w - ml - mr
    lo, hi = pos[0], pos[-1]
    sx = lambda v: ml + (v - lo) / ((hi - lo) or 1) * pw     # noqa: E731
    dmax = max([v for v in old + new if v is not None] or [1]) or 1
    sy = lambda v: mt + h1 - v / dmax * h1                    # noqa: E731
    finite = [abs(p) for p in pct if p is not None and abs(p) < 1e8]
    pmax = max(max(finite or [0]), tol * 1.5)
    y0 = mt + h1 + gap + h2 / 2
    sp = lambda v: y0 - max(min(v, pmax), -pmax) / pmax * h2 / 2    # noqa: E731
    out = []
    for i in range(5):
        y = mt + h1 - i * h1 / 4
        out.append(f'<line x1="{ml}" x2="{w - mr}" y1="{y:.1f}" y2="{y:.1f}" stroke="{GRID}"/>')
        out.append(f'<text x="{ml - 6}" y="{y + 4:.1f}" text-anchor="end" fill="{MUTED}">{_nice(dmax * i / 4)}</text>')
    xw = sx(prof.get("at_mm", lo))
    out.append(f'<line x1="{xw:.1f}" x2="{xw:.1f}" y1="{mt}" y2="{mt + h1 + gap + h2}" stroke="{BAD}" stroke-dasharray="2 3"/>')
    out.append(f'<text x="{xw:.1f}" y="{mt - 8}" text-anchor="middle" fill="{BAD}">worst point</text>')

    def path(vals):
        segs, cur = [], []
        for x, v in zip(pos, vals):
            if v is None:
                if cur:
                    segs.append(cur)
                cur = []
            else:
                cur.append(f"{sx(x):.1f},{sy(v):.1f}")
        if cur:
            segs.append(cur)
        return " ".join("M" + " L".join(c) for c in segs if c)
    out.append(f'<path d="{path(old)}" fill="none" stroke="{INK}" stroke-width="3" opacity="0.35"/>')
    out.append(f'<path d="{path(new)}" fill="none" stroke="{OK}" stroke-width="1.3"/>')
    if len(pos) <= 150:
        for x, v in zip(pos, new):
            if v is not None:
                out.append(f'<circle cx="{sx(x):.1f}" cy="{sy(v):.1f}" r="1.8" fill="{OK}"/>')
    out.append(f'<line x1="{ml + 6}" x2="{ml + 30}" y1="{mt + 8}" y2="{mt + 8}" stroke="{INK}" stroke-width="3" opacity="0.35"/>'
               f'<text x="{ml + 34}" y="{mt + 12}" fill="{INK}">reference</text>'
               f'<line x1="{ml + 96}" x2="{ml + 120}" y1="{mt + 8}" y2="{mt + 8}" stroke="{OK}" stroke-width="1.3"/>'
               f'<circle cx="{ml + 108}" cy="{mt + 8}" r="1.8" fill="{OK}"/>'
               f'<text x="{ml + 124}" y="{mt + 12}" fill="{INK}">new</text>')
    out.append(f'<text x="12" y="{mt + h1 / 2}" transform="rotate(-90 12 {mt + h1 / 2})" text-anchor="middle" fill="{INK}">dose (cGy)</text>')
    # difference panel
    for v in (-tol, tol):
        out.append(f'<line x1="{ml}" x2="{w - mr}" y1="{sp(v):.1f}" y2="{sp(v):.1f}" stroke="{BAD}" stroke-dasharray="4 3"/>')
        out.append(f'<text x="{ml - 6}" y="{sp(v) + 4:.1f}" text-anchor="end" fill="{MUTED}">{v:+g}</text>')
    out.append(f'<line x1="{ml}" x2="{w - mr}" y1="{y0:.1f}" y2="{y0:.1f}" stroke="{MUTED}"/>')
    for x, p, ok in zip(pos, pct, within):
        if p is None:
            continue
        beyond = abs(p) > pmax
        out.append(f'<circle cx="{sx(x):.1f}" cy="{sp(p):.1f}" r="{2.6 if not ok else 1.8}" fill="{OK if ok else BAD}">'
                   f'<title>{axis} = {x:g} mm: {"beyond the scale" if beyond and abs(p) >= 1e8 else f"{p:+.3g} %"}</title></circle>')
    out.append(f'<text x="12" y="{y0}" transform="rotate(-90 12 {y0})" text-anchor="middle" fill="{INK}">difference (%)</text>')
    for i in range(5):
        v = lo + (hi - lo) * i / 4
        out.append(f'<text x="{sx(v):.1f}" y="{h - mb + 16}" text-anchor="middle" fill="{MUTED}">{_nice(v)}</text>')
    out.append(f'<text x="{ml + pw / 2}" y="{h - 8}" text-anchor="middle" fill="{INK}">{escape(axis)} (mm), with {escape(prof.get("fixed", ""))}</text>')
    out.append(f'<line x1="{ml}" x2="{w - mr}" y1="{mt + h1}" y2="{mt + h1}" stroke="{INK}"/>')
    return _frame(w, h, "".join(out), title)
