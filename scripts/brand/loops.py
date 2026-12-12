"""Compose looping loaders from acts. Every act starts and ends in the rest pose, so acts chain in any order."""


def T(x=0, y=0, r=0, sx=1, sy=1):
    return f"translate({x}%,{y}%) rotate({r}deg) scale({sx},{sy})"


def LIDT(x=0, y=0, r=0):
    return f"translate({x}%,{y}%) rotate({r}deg)"


def ROT(r=0):
    return f"rotate({r}deg)"


def SC(sx=1, sy=1):
    return f"scale({sx},{sy})"


TARGETS = {  # css class -> rest value (a transform, or a dict of properties)
    "mj-jump": {"transform": T()},
    "mj-all": {"transform": ROT()},
    "mj-trayset": {"transform": T()},
    "mj-lid": {"transform": LIDT()},
    "mj-arm-l": {"transform": ROT()},
    "mj-head": {"transform": T()},
    "mj-thrust": {"transform": SC()},
    "mj-ground": {"transform": "scaleX(1)", "opacity": "0.2"},
    "mj-land": {"transform": "scale(0.4)", "opacity": "0"},
    "mj-spark": {"transform": "scale(0.3)", "opacity": "0"},
    "mj-f-normal": {"opacity": "1"},
    "mj-f-flip": {"opacity": "0"},
    "mj-exhaust": {"opacity": "1"},
}


def tf(value):
    return {"transform": value}


GRIN_ON, GRIN_OFF = {"opacity": "0"}, {"opacity": "1"}


def grin(start, end):
    return {
        "mj-f-normal": [
            (start - 2, GRIN_OFF),
            (start, GRIN_ON),
            (end, GRIN_ON),
            (end + 2, GRIN_OFF),
        ],
        "mj-f-flip": [
            (start - 2, {"opacity": "0"}),
            (start, {"opacity": "1"}),
            (end, {"opacity": "1"}),
            (end + 2, {"opacity": "0"}),
        ],
    }


def airborne(start, end):
    """The sparks stay under the nozzle's resting place, so they go out while he is off it."""
    return {
        "mj-exhaust": [
            (start, {"opacity": "1"}),
            (start + 3, {"opacity": "0"}),
            (end - 3, {"opacity": "0"}),
            (end, {"opacity": "1"}),
        ]
    }


ACTS = {
    "serve": (
        3.0,
        "Lifts the lid, a spark, a proud glance, closes it",
        {
            "mj-lid": [
                (15, tf(LIDT())),
                (35, tf(LIDT(-12, -60, -28))),
                (70, tf(LIDT(-12, -60, -28))),
                (88, tf(LIDT())),
            ],
            "mj-spark": [
                (30, {"transform": "scale(0.3)", "opacity": "0"}),
                (45, {"transform": "scale(1.15)", "opacity": "1"}),
                (65, {"transform": "scale(0.9)", "opacity": "1"}),
                (80, {"transform": "scale(0.3)", "opacity": "0"}),
            ],
            "mj-head": [(25, tf(T())), (40, tf(T(r=7))), (70, tf(T(r=7))), (85, tf(T()))],
        },
    ),
    "wave": (
        2.6,
        "Waves hello, head bobbing",
        {
            "mj-arm-l": [
                (12, tf(ROT(150))),
                (25, tf(ROT(122))),
                (38, tf(ROT(150))),
                (51, tf(ROT(122))),
                (64, tf(ROT(150))),
                (85, tf(ROT())),
            ],
            "mj-head": [(20, tf(T(r=-6))), (40, tf(T())), (60, tf(T(r=-6))), (85, tf(T()))],
        },
    ),
    "spin": (
        3.0,
        "Tosses the tray, spins it twice on a fingertip",
        {
            "mj-trayset": [
                (10, tf(T())),
                (20, tf(T(y=-35, sx=0.1))),
                (30, tf(T(y=-55, sx=-1))),
                (40, tf(T(y=-35, sx=0.1))),
                (50, tf(T(y=-55))),
                (60, tf(T(y=-35, sx=0.1))),
                (70, tf(T(y=-55, sx=-1))),
                (80, tf(T(y=-35, sx=0.1))),
                (90, tf(T())),
            ],
            "mj-head": [(15, tf(T())), (30, tf(T(r=8))), (75, tf(T(r=8))), (90, tf(T()))],
        },
    ),
    "flip": (
        3.0,
        "Crouch, blast-off, backflip with the tray kept level, lid somersault, squashy landing",
        {
            "mj-jump": [
                (8, tf(T())),
                (18, tf(T(sx=1.1, sy=0.84))),
                (26, tf(T(y=-14, sx=0.92, sy=1.12))),
                (50, tf(T(y=-40))),
                (72, tf(T(y=-8, sx=0.95, sy=1.06))),
                (78, tf(T(sx=1.14, sy=0.82))),
                (86, tf(T(y=-3, sx=0.97, sy=1.04))),
                (93, tf(T(sx=1.02, sy=0.98))),
            ],
            "mj-all": [(22, tf(ROT())), (74, tf(ROT(-360))), (100, tf(ROT(-360)))],
            "mj-trayset": [(22, tf(T())), (74, tf(T(r=360))), (100, tf(T(r=360)))],
            "mj-lid": [
                (24, tf(LIDT())),
                (50, tf(LIDT(0, -150, 180))),
                (76, tf(LIDT(0, 0, 360))),
                (100, tf(LIDT(0, 0, 360))),
            ],
            "mj-arm-l": [(14, tf(ROT())), (26, tf(ROT(160))), (70, tf(ROT(160))), (86, tf(ROT()))],
            "mj-thrust": [
                (8, tf(SC())),
                (18, tf(SC(0.7, 0.5))),
                (26, tf(SC(1.3, 2))),
                (50, tf(SC(1.1, 1.3))),
                (78, tf(SC(1.2, 1.4))),
                (90, tf(SC())),
            ],
            "mj-ground": [
                (8, {"transform": "scaleX(1)", "opacity": "0.2"}),
                (50, {"transform": "scaleX(0.45)", "opacity": "0.06"}),
                (86, {"transform": "scaleX(1)", "opacity": "0.2"}),
            ],
            "mj-land": [
                (76, {"transform": "scale(0.4)", "opacity": "0"}),
                (80, {"transform": "scale(0.8)", "opacity": "0.7"}),
                (96, {"transform": "scale(1.5)", "opacity": "0"}),
            ],
            **grin(22, 76),
            **airborne(20, 80),
        },
    ),
    "boost": (
        3.0,
        "Full thrust: rises and dances side to side, arm in the air",
        {
            "mj-jump": [
                (10, tf(T())),
                (25, tf(T(y=-18, r=-8))),
                (40, tf(T(x=6, y=-24, r=8))),
                (55, tf(T(x=-6, y=-24, r=-8))),
                (70, tf(T(x=4, y=-18, r=6))),
                (85, tf(T(y=-4, sx=1.08, sy=0.9))),
                (93, tf(T())),
            ],
            "mj-thrust": [
                (10, tf(SC())),
                (20, tf(SC(1.3, 1.9))),
                (80, tf(SC(1.3, 1.9))),
                (92, tf(SC())),
            ],
            "mj-arm-l": [
                (15, tf(ROT())),
                (28, tf(ROT(165))),
                (42, tf(ROT(140))),
                (56, tf(ROT(170))),
                (70, tf(ROT(140))),
                (86, tf(ROT())),
            ],
            "mj-ground": [
                (10, {"transform": "scaleX(1)", "opacity": "0.2"}),
                (30, {"transform": "scaleX(0.6)", "opacity": "0.08"}),
                (80, {"transform": "scaleX(0.6)", "opacity": "0.08"}),
                (93, {"transform": "scaleX(1)", "opacity": "0.2"}),
            ],
            **grin(22, 82),
            **airborne(12, 92),
        },
    ),
    "hat": (
        3.4,
        "Flips the lid onto its head like a hat, tips it, puts it back",
        {
            "mj-lid": [
                (10, tf(LIDT())),
                (28, tf(LIDT(-120, -280, -190))),
                (42, tf(LIDT(-237, -32, -368))),
                (72, tf(LIDT(-237, -32, -368))),
                (86, tf(LIDT(-120, -280, -190))),
                (100, tf(LIDT())),
            ],
            "mj-head": [(40, tf(T())), (44, tf(T(y=5))), (50, tf(T()))],
            "mj-arm-l": [(50, tf(ROT())), (58, tf(ROT(150))), (66, tf(ROT(150))), (74, tf(ROT()))],
            **grin(45, 70),
        },
    ),
    "bow": (
        2.6,
        "A deep butler's bow, hand on heart",
        {
            "mj-head": [(15, tf(T())), (35, tf(T(y=24))), (65, tf(T(y=24))), (85, tf(T()))],
            "mj-jump": [
                (15, tf(T())),
                (35, tf(T(sx=1.04, sy=0.92))),
                (65, tf(T(sx=1.04, sy=0.92))),
                (85, tf(T())),
            ],
            "mj-arm-l": [(15, tf(ROT())), (30, tf(ROT(-55))), (70, tf(ROT(-55))), (85, tf(ROT()))],
            **grin(32, 68),
        },
    ),
}

PAUSE = 0.3
LOOPS = {
    "mjx-l-serve": ["serve"],
    "mjx-l-wave": ["wave"],
    "mjx-l-spin": ["spin"],
    "mjx-l-flip": ["flip"],
    "mjx-l-boost": ["boost"],
    "mjx-l-hat": ["hat"],
    "mjx-l-bow": ["bow"],
    "mjx-show-quick": ["serve", "flip", "wave"],
    "mjx-show-full": ["serve", "wave", "spin", "flip", "boost", "hat", "bow"],
}


def duration(acts):
    return sum(ACTS[a][0] + PAUSE for a in acts)


def compose(acts):
    total = duration(acts)
    frames = {cls: [(0.0, rest), (100.0, rest)] for cls, rest in TARGETS.items()}
    t = 0.0
    for name in acts:
        d, _, tracks = ACTS[name]
        s, e = t / total * 100, (t + d) / total * 100
        for cls, track in tracks.items():
            rest = TARGETS[cls]
            frames[cls].append((s, rest))
            end = rest
            for lp, value in track:
                if lp >= 100:
                    end = value
                    continue
                frames[cls].append((s + (e - s) * lp / 100, value))
            frames[cls].append((e, end))
            if (
                end != rest
            ):  # an end pose equal to rest only visually (a full turn) snaps back unseen
                frames[cls].append((e + 0.01, rest))
        t += d + PAUSE
    return total, frames


def css():
    out = [
        "/* Majordome loaders, generated: one keyframes per moving part per loop. */",
        ".mjx-loop .mj-jump{transform-origin:50% 100%}.mjx-loop .mj-all{transform-origin:40% 61%}",
        ".mjx-loop .mj-trayset,.mjx-loop .mj-lid,.mjx-loop .mj-head{transform-origin:50% 100%}",
        ".mjx-loop .mj-arm-l{transform-origin:50% 8%}.mjx-loop .mj-thrust{transform-origin:50% 0}",
        ".mjx-loop .mj-ground,.mjx-loop .mj-land,.mjx-loop .mj-spark{transform-origin:50% 50%}",
        "/* The flame flickers all the time; bursts scale its wrapper. */",
        ".mjx-loop .mj-flame{animation-duration:.18s}",
        ".mjx-loop .mj-land{opacity:0}",
    ]
    for loop, acts in LOOPS.items():
        total, frames = compose(acts)
        for cls, fr in frames.items():
            if all(v == TARGETS[cls] for _, v in fr):
                continue
            name = f"{loop}-{cls}"
            out.append(f".{loop} .{cls}{{animation:{name} {total:.1f}s infinite}}")
            seen = {}
            for pct, value in sorted(fr, key=lambda f: f[0]):
                seen[round(pct, 3)] = value
            body = "".join(
                f"{pct:g}%{{{';'.join(f'{k}:{v}' for k, v in value.items())};animation-timing-function:ease-in-out}}"
                for pct, value in sorted(seen.items())
            )
            out.append(f"@keyframes {name}{{{body}}}")
    out.append("@media (prefers-reduced-motion:reduce){.mjx-loop *{animation:none!important}}")
    return "\n".join(out) + "\n"


if __name__ == "__main__":
    import sys

    open(sys.argv[1], "w").write(css())
    for loop, acts in LOOPS.items():
        print(loop, f"{duration(acts):.1f}s")
