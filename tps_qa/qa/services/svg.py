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
    w = ml + cell * len(us) + 10
    h = mt + cell * len(vs) + mb
    finite = [abs(v) for row in vals for v in row if v is not None and abs(v) < 1e8]
    lim = max(finite + [tol * 2 if unit == "%" else 0.02])
    out = [f'<rect x="{ml}" y="{mt}" width="{cell * len(us)}" height="{cell * len(vs)}" fill="#f4f5f7"/>']
    nv = len(vs)
    tips = len(us) * len(vs) <= 3000          # hover values only on smaller maps, to keep pages light
    for j, row in enumerate(vals):
        for i, v in enumerate(row):
            x = ml + i * cell
            y = mt + (nv - 1 - j) * cell          # larger v at the top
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
            y = mt + (nv - 1 - vs.index(mv)) * cell + cell / 2
            out.append(f'<circle cx="{x}" cy="{y}" r="{cell * 0.9:.1f}" fill="none" stroke="{INK}" stroke-width="1.5"/>')
    out.append(f'<text x="{ml}" y="{h - 18}" fill="{MUTED}">{plane["u_axis"]}: {us[0]:g} to {us[-1]:g} mm</text>')
    out.append(f'<text x="{ml}" y="{h - 5}" fill="{MUTED}">{plane["v_axis"]}: {vs[0]:g} to {vs[-1]:g} mm (up); '
               f'colour ±{_nice(lim)} {unit}</text>')
    return _frame(w, h, "".join(out), f"Difference map, {plane['fixed_axis']} = {plane['fixed_mm']:g} mm")
