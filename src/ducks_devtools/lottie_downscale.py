#!/usr/bin/env python3
"""Shrink the images embedded in a Lottie file to the size they are actually shown at.

Lottie files exported from After Effects often carry their artwork as embedded
bitmaps (``assets[].p = "data:image/...;base64,..."``) at the composition's full
resolution, say 1000×1000. If the app never draws the animation larger than,
say, 300 px, every extra pixel is decoded memory, download size and texture
sampling on every frame, with nothing more on screen.

For each embedded image the tool:

1. computes the largest scale it is ever drawn at (layer scale × ``parent``
   chain × pre-composition layers, at the WORST keyframe) and, from that, how many
   pixels it covers when the whole composition is ``--max-px`` wide, times a
   ``--margin`` (default 1.5);
2. if the bitmap has more pixels than that, resamples it (Lanczos in
   premultiplied alpha, in floating point) and re-encodes it as WebP in the same
   mode as the original (lossless stays lossless);
3. compensates EVERY layer that uses it: scale ÷ f and anchor × f, so the
   artwork lands in the same place at the same size. That holds for the three
   main players: Flutter's ``lottie`` package draws the bitmap at its own size,
   Skottie and lottie-web at the asset's ``w``/``h``, which are updated with it.

Why a margin: a bitmap exactly at screen size (1 texel per pixel) comes out
SOFTER than the original, because the layer lands on a fractional position and
bilinear filtering mixes neighbours. Measured with Skottie: at 1× the result was
visibly blurred (PSNR 31.8 dB against the original); at 1.5× it scored 38.1 dB and
was closer to a supersampled reference than the original itself; at 2× there was
little left to save.

Left untouched (nothing to gain, or a risk of changing the drawing): images
already drawn at ≥ 85 % of the needed size, layers with masks, effects, layer
styles, skew, expressions, and layers that are the ``parent`` of another layer
(compensating them would move the child). Assets that nothing references are
dropped.

Usage::

    lottie-downscale INPUT.json OUTPUT.json --max-px 640 [--report report.json]

Exit codes: 0 ok (with or without changes), 2 unreadable or invalid input.
Requires numpy and Pillow (``pip install ducks-devtools[lottie]``).
"""
from __future__ import annotations

import argparse
import base64
import io
import json
import math
import sys
from dataclasses import dataclass, field
from typing import Any, Final

import numpy as np
from PIL import Image

# Below this factor rewriting the image does not pay for the re-encoding.
MIN_FACTOR: Final = 0.85
# Headroom over the display size so bilinear filtering does not soften the image.
MARGIN: Final = 1.5


def _vec(v: Any) -> tuple[float, float]:
    if isinstance(v, (int, float)):
        return float(v), float(v)
    return float(v[0]), float(v[1] if len(v) > 1 else v[0])


def _animated(prop: dict[str, Any]) -> bool:
    k = prop.get("k")
    return prop.get("a") == 1 or (isinstance(k, list) and bool(k) and isinstance(k[0], dict))


def max_scale(ks: dict[str, Any]) -> tuple[float, float]:
    """Largest |scale| of a layer (fraction, x and y) over all keyframes."""
    s = ks.get("s")
    if s is None:
        return 1.0, 1.0
    if not _animated(s):
        x, y = _vec(s["k"])
        return abs(x) / 100, abs(y) / 100
    mx = my = 0.0
    for kf in s["k"]:
        for key in ("s", "e"):
            if key in kf:
                x, y = _vec(kf[key])
                mx, my = max(mx, abs(x)), max(my, abs(y))
    return mx / 100, my / 100


def _has_skew(ks: dict[str, Any]) -> bool:
    sk = ks.get("sk")
    if sk is None:
        return False
    if _animated(sk):
        return any(abs(_vec(kf.get("s", [0]))[0]) > 1e-6 for kf in sk["k"])
    return abs(_vec(sk["k"])[0]) > 1e-6


def _has_expression(ks: dict[str, Any]) -> bool:
    return any(isinstance(p, dict) and "x" in p for p in ks.values())


@dataclass
class AssetUse:
    scale: float = 0.0
    layers: list[dict[str, Any]] = field(default_factory=list)
    blocked: str | None = None


def _chain(layers: list[dict[str, Any]]) -> dict[int, tuple[float, float]]:
    """Accumulated scale (own × parents) of each layer, by list index."""
    by_ind = {c["ind"]: c for c in layers if "ind" in c}

    def of(c: dict[str, Any], visited: frozenset[int]) -> tuple[float, float]:
        x, y = max_scale(c.get("ks", {}))
        parent = c.get("parent")
        if parent is not None and parent in by_ind and parent not in visited:
            px, py = of(by_ind[parent], visited | {parent})
            x, y = x * px, y * py
        return x, y

    return {i: of(c, frozenset({c.get("ind", -1)})) for i, c in enumerate(layers)}


def collect_uses(doc: dict[str, Any]) -> tuple[dict[str, AssetUse], set[str]]:
    assets = {a["id"]: a for a in doc.get("assets", [])}
    uses: dict[str, AssetUse] = {}
    referenced: set[str] = set()

    def walk(layers: list[dict[str, Any]], mult: float, stack: tuple[str, ...]) -> None:
        chain = _chain(layers)
        parents = {c["parent"] for c in layers if "parent" in c}
        for i, c in enumerate(layers):
            ref = c.get("refId")
            if ref is None:
                continue
            referenced.add(ref)
            ex, ey = chain[i]
            scale = max(ex, ey) * mult
            if c.get("ty") == 0 and ref in assets and ref not in stack:
                walk(assets[ref].get("layers", []), scale, stack + (ref,))
            elif c.get("ty") == 2:
                use = uses.setdefault(ref, AssetUse())
                use.scale = max(use.scale, scale)
                # A pre-composition used twice repeats the SAME layer: compensate it once.
                if not any(x is c for x in use.layers):
                    use.layers.append(c)
                ks = c.get("ks", {})
                reason = None
                if c.get("hasMask") or c.get("masksProperties"):
                    reason = "mask"
                elif c.get("ef"):
                    reason = "effect"
                elif c.get("sy"):
                    reason = "layer style"
                elif _has_skew(ks):
                    reason = "skew"
                elif _has_expression(ks):
                    reason = "expression"
                elif "ind" in c and c["ind"] in parents:
                    reason = "parent of another layer"
                if reason and not use.blocked:
                    use.blocked = reason

    walk(doc.get("layers", []), 1.0, ())
    return uses, referenced


def _scale_prop(prop: dict[str, Any], fx: float, fy: float, divide: bool) -> None:
    """Multiply (or divide) the first two components of a property."""

    def apply(v: Any) -> Any:
        # 4 decimals: 1e-4 px/% error, invisible, and the JSON does not bloat.
        if isinstance(v, (int, float)):
            return round(v / fx if divide else v * fx, 4)
        v = list(v)
        v[0] = round(v[0] / fx if divide else v[0] * fx, 4)
        if len(v) > 1:
            v[1] = round(v[1] / fy if divide else v[1] * fy, 4)
        return v

    if not _animated(prop):
        prop["k"] = apply(prop["k"])
        return
    for kf in prop["k"]:
        for key in ("s", "e"):
            if key in kf:
                kf[key] = apply(kf[key])
        if not divide:  # spatial tangents of the anchor move with it
            for key in ("ti", "to"):
                if key in kf:
                    kf[key] = apply(kf[key])


def compensate(layer: dict[str, Any], fx: float, fy: float) -> None:
    ks = layer.setdefault("ks", {})
    if "s" not in ks:
        ks["s"] = {"a": 0, "k": [100, 100, 100]}
    _scale_prop(ks["s"], fx, fy, divide=True)
    if "a" in ks:
        _scale_prop(ks["a"], fx, fy, divide=False)


def _is_lossless(data: bytes) -> bool:
    return b"VP8L" in data[:64] and b"VP8 " not in data[:64]


def _lanczos_premultiplied(rgba: Image.Image, width: int, height: int) -> Image.Image:
    """Lanczos in premultiplied alpha, in floating point, without overshoot at alpha edges.

    Lanczos' negative lobe overshoots at an alpha step (the cut edge of a sliced
    piece of artwork): alpha reaches ~1.18. In 8 bits (Pillow's ``RGBa``) alpha is
    clipped to 255 but colour × alpha is not clipped in the same proportion, so
    the pixel comes back up to ~35/255 lighter and the edge of one slice shows as
    a light seam over its neighbour. Here the straight colour comes from dividing
    by the NOT YET clipped alpha (the colour/alpha ratio does not overshoot with
    it) and only then is alpha clipped to [0, 1].
    """
    a = np.asarray(rgba, dtype=np.float32) / 255.0
    pre = np.concatenate([a[..., :3] * a[..., 3:4], a[..., 3:4]], axis=-1)
    channels = [
        np.asarray(Image.fromarray(np.ascontiguousarray(pre[..., k]), "F")
                   .resize((width, height), Image.Resampling.LANCZOS), dtype=np.float32)
        for k in range(4)
    ]
    raw_alpha = channels[3][..., None]
    colour = np.stack(channels[:3], axis=-1)
    straight = np.clip(np.divide(colour, raw_alpha, out=np.zeros_like(colour),
                                 where=raw_alpha > 1e-6), 0.0, 1.0)
    out = np.concatenate([straight, np.clip(raw_alpha, 0.0, 1.0)], axis=-1)
    return Image.fromarray(np.rint(out * 255.0).astype(np.uint8), "RGBA")


def resample(data: bytes, width: int, height: int) -> bytes:
    im = Image.open(io.BytesIO(data))
    im.load()
    smaller = _lanczos_premultiplied(im.convert("RGBA"), width, height)
    out = io.BytesIO()
    if _is_lossless(data):
        smaller.save(out, "WEBP", lossless=True, quality=100, method=6, exact=False)
    else:
        smaller.save(out, "WEBP", quality=92, alpha_quality=100, method=6)
    return out.getvalue()


def downscale(doc: dict[str, Any], max_px: float, margin: float = MARGIN) -> dict[str, Any]:
    """Rewrite *doc* in place and return a report."""
    px_per_unit = max_px * margin / float(doc["w"])
    uses, referenced = collect_uses(doc)
    report: dict[str, Any] = {"max_px": max_px, "margin": margin, "assets": [], "removed": []}

    before = list(doc.get("assets", []))
    doc["assets"] = [a for a in before if a["id"] in referenced]
    report["removed"] = [a["id"] for a in before if a["id"] not in referenced]

    for a in doc["assets"]:
        p = a.get("p")
        if not (isinstance(p, str) and p.startswith("data:image")):
            continue
        header, b64 = p.split(",", 1)
        data = base64.b64decode(b64)
        w, h = Image.open(io.BytesIO(data)).size
        use = uses.get(a["id"])
        item: dict[str, Any] = {"id": a["id"], "from": [w, h], "to": [w, h], "kb_from": len(data) // 1024}
        if a.get("w") not in (None, w) or a.get("h") not in (None, h):
            item["warning"] = f"asset w/h ({a.get('w')}×{a.get('h')}) != bitmap ({w}×{h})"
        if use is None or use.scale <= 0:
            item["reason"] = "not visibly used"
        elif use.blocked:
            item["reason"] = use.blocked
        else:
            f = use.scale * px_per_unit
            if f >= MIN_FACTOR:
                item["reason"] = f"already at size (factor {f:.2f})"
            else:
                nw, nh = max(1, math.ceil(w * f)), max(1, math.ceil(h * f))
                new = resample(data, nw, nh)
                fx, fy = nw / w, nh / h
                for c in use.layers:
                    compensate(c, fx, fy)
                a["p"] = header + "," + base64.b64encode(new).decode("ascii")
                a["w"], a["h"] = nw, nh
                item["to"] = [nw, nh]
                item["kb_to"] = len(new) // 1024
        item["mpx_from"] = w * h / 1e6
        item["mpx_to"] = item["to"][0] * item["to"][1] / 1e6
        report["assets"].append(item)

    report["decoded_mb_from"] = round(sum(i["mpx_from"] for i in report["assets"]) * 4, 2)
    report["decoded_mb_to"] = round(sum(i["mpx_to"] for i in report["assets"]) * 4, 2)
    return report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="lottie-downscale",
        description="Shrink the images embedded in a Lottie file to the size they are shown at.",
    )
    ap.add_argument("input")
    ap.add_argument("output")
    ap.add_argument("--max-px", type=float, required=True,
                    help="width in px of the WHOLE composition at its largest use in your app")
    ap.add_argument("--margin", type=float, default=MARGIN,
                    help=f"headroom over the display size (default {MARGIN})")
    ap.add_argument("--report", help="write a JSON report of every asset")
    a = ap.parse_args(argv)
    try:
        with open(a.input, encoding="utf-8") as f:
            doc = json.load(f)
        if not isinstance(doc, dict) or "w" not in doc or "layers" not in doc:
            raise ValueError("does not look like a Lottie file (no w/layers)")
    except (OSError, ValueError) as e:
        print(f"lottie_downscale_error: {e}", file=sys.stderr)
        return 2
    report = downscale(doc, a.max_px, a.margin)
    with open(a.output, "w", encoding="utf-8", newline="\n") as f:
        json.dump(doc, f, ensure_ascii=False, separators=(",", ":"))
    if a.report:
        with open(a.report, "w", encoding="utf-8", newline="\n") as f:
            json.dump(report, f, ensure_ascii=False, indent=1)
    changed = sum(1 for i in report["assets"] if i["to"] != i["from"])
    print(f"{a.input}: {changed}/{len(report['assets'])} images downscaled, "
          f"{report['decoded_mb_from']} -> {report['decoded_mb_to']} MB decoded, "
          f"{len(report['removed'])} unused assets removed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
