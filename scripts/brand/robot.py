"""The Majordome robot (design 4B: head tilt, serving tray, single thruster), drawn as SVG parts.

One source for every picture of the robot: scripts/brand/build.py renders the app's poses, the
logo and the favicons from it. Colours are placeholders ({body}, {face}...) painted per use.
"""

import re

LIGHT = dict(
    body="#161B33",
    face="#F6F1E7",
    eye="#161B33",
    brass="#C8A15A",
    fin="#A9843F",
    noz="#8E6E33",
    mon="#C8A15A",
    mous="#C8A15A",
    bg="#FFFDF8",
)
DARK = dict(LIGHT, body="#F6F1E7", face="#161B33", eye="#F6F1E7", bg="#161B33")


def flame(cx, top=54.6, w=2.9, bottom=63):
    mid = top + (bottom - top) * 0.45
    iw, ib = w * 0.45, top + (bottom - top) * 0.55
    return (
        f'<path d="M{cx - w:.1f} {top}C{cx - w:.1f} {mid:.1f} {cx} {bottom} {cx} {bottom}C{cx} {bottom} {cx + w:.1f} {mid:.1f} {cx + w:.1f} {top}Z" fill="#FF6B3D"/>'
        f'<path d="M{cx - iw:.1f} {top}C{cx - iw:.1f} {top + 1.5:.1f} {cx} {ib:.1f} {cx} {ib:.1f}C{cx} {ib:.1f} {cx + iw:.1f} {top + 1.5:.1f} {cx + iw:.1f} {top}Z" fill="#FFC857"/>'
    )


def paint(markup, colors):
    for key, value in colors.items():
        markup = markup.replace("{" + key + "}", value)
    return re.sub(r"<(\w+)([^<>]*?)/>", r"<\1\2></\1>", markup)


def svg(inner, size, cls, label, vb="0 0 64 64"):
    return (
        f'<svg class="{cls}" width="{size}" height="{size}" viewBox="{vb}" role="img" aria-label="{label}" '
        f'style="overflow: visible">{inner}</svg>'
    )


# ---------- 4B parts ----------
FLAME = f'<g class="mj-thrust"><g class="mj-flame">{flame(32, 53, 5.5, 63.8)}</g></g>'
# Sparks falling from the nozzle: distance, sideways drift, delay and radius, in drawing units.
# Only a loader shows them. They are drawn beside the body, not in it: parts turn around their own
# bounding box, which falling sparks would stretch.
EXHAUST = (
    '<g class="mj-exhaust">'
    + "".join(
        f'<circle cx="32" cy="54.5" r="{radius}" fill="{fill}" '
        f'style="--d:{fall}px;--s:{drift}px;animation-delay:{delay}s"/>'
        for fall, drift, delay, radius, fill in (
            (24, -3, 0, 1.8, "#FF8A4C"),
            (34, 3.6, 0.16, 1.3, "#FFC857"),
            (29, -5, 0.32, 1.3, "#FF6B3D"),
            (22, 4.3, 0.48, 1.8, "#FFC857"),
            (37, -1.4, 0.64, 1.1, "#FF6B3D"),
            (27, 2.2, 0.8, 1.4, "#FF8A4C"),
        )
    )
    + "</g>"
)
PILOT = f'<g class="mj-flame">{flame(32, 53, 2.2, 57.5)}</g>'.replace("#FF6B3D", "#9CC9F5").replace(
    "#FFC857", "#E8F4FF"
)
SPUTTER = f'<g class="mj-flame">{flame(32, 53, 3.6, 59.5)}</g>'
BOOT = (
    '<path d="M24 47L18.5 54.5L25 53Z M40 47L45.5 54.5L39 53Z" fill="{fin}"/>'
    '<path d="M23.5 46H40.5L38 53H26Z" fill="{brass}"/><rect x="26.5" y="52.2" width="11" height="1.8" rx="0.7" fill="{noz}"/>'
)
TORSO = (
    '<rect x="19" y="31" width="26" height="17" rx="7" fill="{body}"/>'
    '<path d="M26.5 31L32 41L37.5 31Z" fill="{face}"/>'
    '<path d="M32 34.4L25.8 31.2V37.6Z M32 34.4L38.2 31.2V37.6Z" fill="#FF6B3D"/><circle cx="32" cy="34.4" r="1.6" fill="#C2410C"/>'
    '<circle cx="32" cy="44" r="1" fill="{brass}"/>'
)
ARM_L = (
    '<rect x="14" y="32.5" width="5" height="10.5" rx="2.5" fill="{body}"/>'
    '<circle cx="16.5" cy="43.6" r="3" fill="#FFFFFF" stroke="{body}" stroke-width="0.8"/>'
)
LARM = f'<g class="mj-arm-l">{ARM_L}</g>'
RARM = (
    '<g class="mj-arm-r"><path d="M47.5 35L54.5 18.5" stroke="{body}" stroke-width="5" stroke-linecap="round"/>'
    '<circle cx="55" cy="16.6" r="2.6" fill="#FFFFFF" stroke="{body}" stroke-width="0.8"/></g>'
)
STAR = '<path d="M55.3 5.2l1 2.8 2.8 1-2.8 1-1 2.8-1-2.8-2.8-1 2.8-1z" fill="#FFC857"/>'
CHECK = '<circle cx="55.3" cy="9.6" r="2.7" fill="#2F8F65"/><path d="M54 9.6l1 1.1 2-2.3" stroke="#FFFFFF" stroke-width="0.9" stroke-linecap="round" stroke-linejoin="round" fill="none"/>'
LID = (
    '<path d="M49.8 12.4C49.8 8.2 52.4 5.8 55.3 5.8C58.2 5.8 60.8 8.2 60.8 12.4Z" fill="#E6CC92"/>'
    '<circle cx="55.3" cy="5.2" r="1.2" fill="{brass}"/>'
)


def trayset(lid_tf="", content="", spark_cls="mj-spark", spark=STAR):
    return (
        f'<g class="mj-trayset"><g class="{spark_cls}">{spark}</g>{content}'
        f'<rect x="47.5" y="12.4" width="15.5" height="2" rx="1" fill="{{brass}}"/>'
        f'<g transform="{lid_tf or "translate(0 0)"}"><g class="mj-lid">{LID}</g></g></g>'
    )


HEAD_BASE = (
    '<rect x="31.2" y="5.5" width="1.6" height="5" fill="{brass}"/><circle class="mj-ant" cx="32" cy="5" r="2.6" fill="{brass}"/>'
    '<rect x="12.4" y="15.5" width="3.6" height="8.5" rx="1.8" fill="{brass}"/><rect x="48" y="15.5" width="3.6" height="8.5" rx="1.8" fill="{brass}"/>'
    '<rect x="15" y="9.5" width="34" height="21" rx="9.5" fill="{body}"/><rect x="19" y="13.5" width="26" height="11.5" rx="5.75" fill="{face}"/>'
)
MONOCLE = (
    '<circle cx="37.5" cy="19.2" r="4.6" fill="none" stroke="{mon}" stroke-width="1.3"/>'
    '<path d="M41.9 21c1.4 3 1 6-1 8.6" stroke="{mon}" stroke-width="0.8" fill="none"/>'
)
SMILE = '<path d="M28.6 27.2q3.4 2.2 6.8 0" stroke="{mous}" stroke-width="1.5" stroke-linecap="round" fill="none"/>'
CHEEKS = (
    '<ellipse cx="22.2" cy="23" rx="1.8" ry="1.1" fill="#FF6B3D" opacity="0.45"/>'
    '<ellipse cx="41.8" cy="23" rx="1.8" ry="1.1" fill="#FF6B3D" opacity="0.45"/>'
)
STROKE_EYE = 'stroke="{eye}" stroke-width="1.9" stroke-linecap="round" fill="none"'

FACES = {
    "friendly": (
        '<g class="mj-eyes-open"><circle cx="26.5" cy="19.2" r="3.1" fill="{eye}"/><circle cx="37.5" cy="19.2" r="3.1" fill="{eye}"/>'
        '<circle cx="27.5" cy="18.1" r="0.9" fill="{face}"/><circle cx="38.5" cy="18.1" r="0.9" fill="{face}"/></g>'
        + SMILE
    ),
    "flip": (
        '<g class="mj-f-normal"><circle cx="26.5" cy="19.2" r="3.1" fill="{eye}"/><circle cx="37.5" cy="19.2" r="3.1" fill="{eye}"/>'
        '<circle cx="27.5" cy="18.1" r="0.9" fill="{face}"/><circle cx="38.5" cy="18.1" r="0.9" fill="{face}"/>'
        + SMILE
        + "</g>"
        '<g class="mj-f-flip"><path d="M24 16.8l4 2.4-4 2.4 M40 16.8l-4 2.4 4 2.4" stroke="{eye}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" fill="none"/>'
        '<path d="M28.2 26.2h7.6q0 3.6-3.8 3.6t-3.8-3.6z" fill="{mous}"/></g>'
    ),
    "happy": (
        f'<path d="M23.6 20.4q2.9-3.4 5.8 0 M34.6 20.4q2.9-3.4 5.8 0" {STROKE_EYE}/>'
        '<path d="M28.2 26.2h7.6q0 3.4-3.8 3.4t-3.8-3.4z" fill="{mous}"/>' + CHEEKS
    ),
    "sad": (
        '<circle cx="26.5" cy="20.6" r="2.5" fill="{eye}"/><circle cx="37.5" cy="20.6" r="2.5" fill="{eye}"/>'
        '<path d="M23.4 16.4L28.6 14.8 M40.6 16.4L35.4 14.8" stroke="{eye}" stroke-width="1.4" stroke-linecap="round"/>'
        '<path d="M28.6 28.8q3.4-2.4 6.8 0" stroke="{mous}" stroke-width="1.5" stroke-linecap="round" fill="none"/>'
    ),
    "think": (
        '<circle cx="28" cy="17.6" r="2.6" fill="{eye}"/><circle cx="39" cy="17.6" r="2.6" fill="{eye}"/>'
        '<path d="M29.2 27.9q2.4-1.2 5.6-.2" stroke="{mous}" stroke-width="1.5" stroke-linecap="round" fill="none"/>'
    ),
    "search": (
        '<g class="mj-pupils"><circle cx="26.5" cy="19.2" r="2.6" fill="{eye}"/><circle cx="37.5" cy="19.2" r="2.6" fill="{eye}"/></g>'
        '<circle cx="32" cy="27.6" r="1.3" fill="{mous}"/>'
    ),
    "wait": (
        '<circle cx="25.6" cy="20.4" r="2.6" fill="{eye}"/><circle cx="36.6" cy="20.4" r="2.6" fill="{eye}"/>'
        '<rect x="22.4" y="15.4" width="7.6" height="4" fill="{face}"/><rect x="33.4" y="15.4" width="7.6" height="4" fill="{face}"/>'
        '<path d="M22.6 19.2h7 M33.6 19.2h7" stroke="{eye}" stroke-width="1.2" stroke-linecap="round"/>'
        '<path d="M29.4 27.8h5.2" stroke="{mous}" stroke-width="1.5" stroke-linecap="round"/>'
    ),
    "alert": (
        '<circle cx="26.5" cy="19.2" r="3.5" fill="{eye}"/><circle cx="37.5" cy="19.2" r="3.5" fill="{eye}"/>'
        '<circle cx="27.6" cy="18" r="1" fill="{face}"/><circle cx="38.6" cy="18" r="1" fill="{face}"/>'
        '<circle cx="32" cy="27.6" r="1.7" fill="{mous}"/>'
    ),
    "sleep": (
        f'<path d="M23.6 19.2q2.9 2.6 5.8 0 M34.6 19.2q2.9 2.6 5.8 0" {STROKE_EYE}/>'
        '<path d="M31 27.6h2" stroke="{mous}" stroke-width="1.5" stroke-linecap="round"/>'
    ),
    "focus": (
        '<g class="mj-eyes-open"><circle cx="26.5" cy="19.6" r="2.7" fill="{eye}"/><circle cx="37.5" cy="19.6" r="2.7" fill="{eye}"/>'
        '<circle cx="27.4" cy="18.7" r="0.8" fill="{face}"/><circle cx="38.4" cy="18.7" r="0.8" fill="{face}"/></g>'
        '<path d="M23.2 15.2L29.2 16.6 M40.8 15.2L34.8 16.6" stroke="{eye}" stroke-width="1.6" stroke-linecap="round"/>'
        '<path d="M33.6 27.6q1.2 2.4 2.6 0" fill="#FF8A8A"/>'
        '<path d="M28.6 27.6h7.6" stroke="{mous}" stroke-width="1.5" stroke-linecap="round"/>'
    ),
}

LENS = (
    '<g class="mj-lens"><path d="M16.5 36L15.6 29.5" stroke="{body}" stroke-width="5" stroke-linecap="round"/>'
    '<circle cx="15.5" cy="27.8" r="2.8" fill="#FFFFFF" stroke="{body}" stroke-width="0.8"/>'
    '<path d="M17 26.2L20.8 23.4" stroke="#8E6E33" stroke-width="1.6" stroke-linecap="round"/>'
    '<circle cx="24.6" cy="20" r="5" fill="#F6F1E7" fill-opacity="0.35" stroke="{brass}" stroke-width="1.8"/>'
    '<circle cx="25" cy="20" r="3.2" fill="{eye}"/><circle cx="26.2" cy="18.8" r="1" fill="#F6F1E7"/></g>'
)
WATCH = (
    '<g class="mj-watch"><path d="M16.5 46.4v3" stroke="{brass}" stroke-width="0.8"/>'
    '<circle cx="16.5" cy="52.6" r="3.4" fill="{brass}"/><circle cx="16.5" cy="52.6" r="2.4" fill="#F6F1E7"/>'
    '<path d="M16.5 52.6v-1.7M16.5 52.6h1.3" stroke="#161B33" stroke-width="0.6" stroke-linecap="round"/></g>'
)
RAISED = f'<g transform="rotate(150 16.5 33.5)"><g class="mj-arm-l">{ARM_L}</g></g>'
DUSTER = (
    '<g class="mj-duster"><path d="M16.5 43.6L7.4 33.2" stroke="#8E6E33" stroke-width="1.4" stroke-linecap="round"/>'
    '<ellipse cx="6.2" cy="31" rx="2.4" ry="4.2" transform="rotate(-45 6.2 31)" fill="{brass}"/>'
    '<ellipse cx="4.4" cy="33.4" rx="1.7" ry="3.4" transform="rotate(-72 4.4 33.4)" fill="#FF6B3D"/>'
    '<ellipse cx="8.6" cy="28.8" rx="1.7" ry="3.4" transform="rotate(-18 8.6 28.8)" fill="#FF6B3D"/></g>'
)
DOTS = (
    '<g class="mjx-dots"><circle class="mj-dot" cx="12" cy="9" r="1.3" fill="{brass}"/>'
    '<circle class="mj-dot" cx="7.6" cy="4.6" r="1.8" fill="{brass}"/><circle class="mj-dot" cx="2.6" cy="-0.2" r="2.3" fill="{brass}"/></g>'
)
ZS = "".join(
    f'<path class="mj-z" style="animation-delay: {d}s" d="M{x} {y}h{s}l-{s} {s * 1.1:.1f}h{s}" stroke="{{eye_mid}}" stroke-width="1.2" '
    f'stroke-linecap="round" stroke-linejoin="round" fill="none"/>'
    for x, y, s, d in [(11, 9, 2.6, 0), (6, 3, 3.2, 0.8), (1, -3, 3.8, 1.6)]
)
SMOKE = (
    '<circle class="mj-puff" cx="29" cy="59" r="2.6" fill="#A3A9C2"/>'
    '<circle class="mj-puff" cx="35" cy="58" r="2.2" fill="#A3A9C2" style="animation-delay: .7s"/>'
)
SWEAT = '<path d="M12 9c1.4 2 2 3 2 4a2 2 0 0 1-4 0c0-1 .6-2 2-4z" fill="#9CC9F5"/>'


def robot(
    face="friendly",
    larm=LARM,
    rarm=None,
    tray=None,
    flame_=FLAME,
    back="",
    front="",
    over="",
    monocle=True,
    head_extra="",
):
    tray = trayset() if tray is None else tray
    rarm = RARM if rarm is None else rarm
    head = HEAD_BASE + FACES[face] + (MONOCLE if monocle else "") + head_extra
    body = back + flame_ + BOOT + larm + rarm + TORSO + over + tray
    return (
        f'<g class="mj-all"><g class="mj-body">{body}'
        f'<g transform="rotate(-8 32 30)"><g class="mj-head">{head}</g></g></g>{front}</g>'
    )


def colors(dark=False):
    base = dict(DARK if dark else LIGHT)
    base["eye_mid"] = "#A3A9C2" if dark else "#5B6075"
    return base


def static(markup):
    return markup.replace(' class="mj-flame"', "").replace(' class="mj-eyes-open"', "")


# ---------- favicon: head and bow tie ----------
FAV_HEAD = (
    '<path d="M16 26L9 22.4V29.6Z M16 26L23 22.4V29.6Z" fill="#FF6B3D"/><circle cx="16" cy="26" r="1.6" fill="#C2410C"/>'
    '<g transform="rotate(-8 16 20)"><rect x="15.2" y="1.5" width="1.6" height="4" fill="{brass}"/><circle cx="16" cy="2" r="1.9" fill="{brass}"/>'
    '<rect x="2" y="9.5" width="2.6" height="6" rx="1.3" fill="{brass}"/><rect x="27.4" y="9.5" width="2.6" height="6" rx="1.3" fill="{brass}"/>'
    '<rect x="4" y="5" width="24" height="16" rx="7" fill="{body}"/><rect x="7" y="8" width="18" height="9" rx="4.5" fill="{face}"/>'
    '<circle cx="12" cy="12.5" r="2.4" fill="{eye}"/><circle cx="20" cy="12.5" r="2.4" fill="{eye}"/>'
    '<path d="M13.6 18.9q2.4 1.4 4.8 0" stroke="{brass}" stroke-width="1.3" stroke-linecap="round" fill="none"/></g>'
)


RARM_DOWN = (
    '<g class="mj-arm-r"><rect x="45" y="32.5" width="5" height="10.5" rx="2.5" fill="{body}"/>'
    '<circle cx="47.5" cy="43.6" r="3" fill="#FFFFFF" stroke="{body}" stroke-width="0.8"/></g>'
)
# Hand to the chin, drawn over the torso; a face-coloured outline separates the arm from the body of the same colour.
CHIN = (
    '<path d="M47 34.5L44.6 41.4L38.8 33.4" stroke="{face}" stroke-width="6.4" stroke-linecap="round" stroke-linejoin="round" fill="none"/>'
    '<path d="M47 34.5L44.6 41.4L38.8 33.4" stroke="{body}" stroke-width="5" stroke-linecap="round" stroke-linejoin="round" fill="none"/>'
    '<circle cx="37.8" cy="32" r="2.8" fill="#FFFFFF" stroke="{body}" stroke-width="0.8"/>'
)


def _ARM(d):
    return (
        f'<path d="{d}" stroke="{{face}}" stroke-width="6.4" stroke-linecap="round" fill="none"/>'
        f'<path d="{d}" stroke="{{body}}" stroke-width="5" stroke-linecap="round" fill="none"/>'
    )


CROSSED = (
    _ARM("M47 36.5L24.5 41")
    + '<circle cx="22.6" cy="41.3" r="2.6" fill="#FFFFFF" stroke="{body}" stroke-width="0.8"/>'
    + _ARM("M17 36.5L39.5 41")
    + '<circle cx="41.4" cy="41.3" r="2.6" fill="#FFFFFF" stroke="{body}" stroke-width="0.8"/>'
)
GROUND = (
    '<ellipse class="mj-ground" cx="32" cy="64.5" rx="12" ry="1.6" fill="{eye_mid}" opacity="0.2"/>'
)
LAND = (
    '<circle class="mj-land" cx="22" cy="62" r="2.6" fill="{eye_mid}"/>'
    '<circle class="mj-land" cx="42" cy="62" r="2.6" fill="{eye_mid}"/>'
)


def jumper(**kw):
    """The robot inside a jump wrapper, with its shadow and landing dust, for the backflip loaders."""
    return GROUND + LAND + EXHAUST + f'<g class="mj-jump">{robot(face="flip", **kw)}</g>'
