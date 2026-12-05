"""Tests for lottie-downscale: the compensation maths, the blocking rules, end to end."""
from __future__ import annotations

import base64
import copy
import io
import json

import pytest

pytest.importorskip("numpy")
Image = pytest.importorskip("PIL.Image")

from ducks_devtools import lottie_downscale as o  # noqa: E402


def _webp(w: int, h: int, lossless: bool = False) -> str:
    im = Image.new("RGBA", (w, h), (200, 30, 90, 255))
    b = io.BytesIO()
    im.save(b, "WEBP", lossless=lossless, quality=80)
    return "data:image/webp;base64," + base64.b64encode(b.getvalue()).decode("ascii")


def _doc(layers: list[dict], assets: list[dict], w: int = 1000) -> dict:
    return {"v": "5.7.4", "w": w, "h": w, "ip": 0, "op": 30, "fr": 30, "layers": layers, "assets": assets}


def _img(ref: str = "img", **extra) -> dict:
    c = {"ty": 2, "refId": ref, "ind": 1,
         "ks": {"s": {"a": 0, "k": [100, 100, 100]}, "a": {"a": 0, "k": [100, 50, 0]}}}
    c.update(extra)
    return c


def _bitmap(asset: dict) -> tuple[int, int]:
    return Image.open(io.BytesIO(base64.b64decode(asset["p"].split(",", 1)[1]))).size


def test_max_scale_static_and_animated() -> None:
    assert o.max_scale({}) == (1.0, 1.0)
    assert o.max_scale({"s": {"a": 0, "k": [50, 80, 100]}}) == (0.5, 0.8)
    anim = {"s": {"a": 1, "k": [{"t": 0, "s": [20, 30]}, {"t": 9, "s": [-120, 40]}]}}
    assert o.max_scale(anim) == (1.2, 0.4)  # sign (mirroring) does not count


def test_compensate_divides_scale_and_multiplies_anchor() -> None:
    c = _img()
    o.compensate(c, 0.5, 0.25)
    assert c["ks"]["s"]["k"][:2] == [200, 400]
    assert c["ks"]["s"]["k"][2] == 100  # z untouched
    assert c["ks"]["a"]["k"][:2] == [50, 12.5]


def test_compensate_creates_default_scale() -> None:
    c = {"ty": 2, "refId": "x", "ks": {}}
    o.compensate(c, 0.5, 0.5)
    assert c["ks"]["s"]["k"][:2] == [200, 200]


def test_compensate_keyframes_and_anchor_tangents() -> None:
    c = {"ty": 2, "refId": "x", "ks": {
        "s": {"a": 1, "k": [{"t": 0, "s": [100, 100]}, {"t": 5, "s": [50, 50]}]},
        "a": {"a": 1, "k": [{"t": 0, "s": [10, 20], "to": [4, 2], "ti": [-4, -2]},
                            {"t": 5, "s": [30, 40]}]}}}
    o.compensate(c, 0.5, 0.5)
    assert [kf["s"] for kf in c["ks"]["s"]["k"]] == [[200, 200], [100, 100]]
    kf0 = c["ks"]["a"]["k"][0]
    assert kf0["s"] == [5, 10] and kf0["to"] == [2, 1] and kf0["ti"] == [-2, -1]


@pytest.mark.parametrize("extra, reason", [
    ({"hasMask": True}, "mask"),
    ({"ef": [{"ty": 5}]}, "effect"),
    ({"sy": [{"ty": 1}]}, "layer style"),
])
def test_blocks_mask_effect_style(extra: dict, reason: str) -> None:
    uses, _ = o.collect_uses(_doc([_img(**extra)], [{"id": "img"}]))
    assert uses["img"].blocked == reason


def test_blocks_skew_expression_and_parent() -> None:
    skew = _img()
    skew["ks"]["sk"] = {"a": 0, "k": 15}
    assert o.collect_uses(_doc([skew], []))[0]["img"].blocked == "skew"
    expr = _img()
    expr["ks"]["r"] = {"a": 0, "k": 0, "x": "wiggle(1,2)"}
    assert o.collect_uses(_doc([expr], []))[0]["img"].blocked == "expression"
    parent = _img()
    child = {"ty": 4, "ind": 2, "parent": 1, "ks": {}}
    assert o.collect_uses(_doc([parent, child], []))[0]["img"].blocked == "parent of another layer"


def test_scale_accumulates_parent_and_precomp_without_duplicates() -> None:
    null = {"ty": 3, "ind": 7, "ks": {"s": {"a": 0, "k": [50, 50, 100]}}}
    inner = _img(parent=7)
    pre = {"id": "pre", "layers": [null, inner]}
    root = [{"ty": 0, "refId": "pre", "ind": 1, "ks": {"s": {"a": 0, "k": [200, 200, 100]}}},
            {"ty": 0, "refId": "pre", "ind": 2, "ks": {}}]
    uses, ref = o.collect_uses(_doc(root, [pre, {"id": "img"}]))
    assert uses["img"].scale == pytest.approx(1.0)  # 2 × 0.5
    assert len(uses["img"].layers) == 1
    assert ref == {"pre", "img"}


def test_downscales_compensates_and_keeps_drawn_size() -> None:
    doc = _doc([_img()], [{"id": "img", "w": 400, "h": 200, "e": 1, "p": _webp(400, 200)}])
    original = copy.deepcopy(doc)
    report = o.downscale(doc, max_px=300)  # 300 px × 1.5 margin ÷ 1000 → factor 0.45
    a, c = doc["assets"][0], doc["layers"][0]
    assert (a["w"], a["h"]) == _bitmap(a) == (180, 90)
    # drawn size in composition units = bitmap × scale: unchanged
    assert 180 * c["ks"]["s"]["k"][0] / 100 == pytest.approx(400, abs=1e-3)
    # the anchor points at the same spot of the image (as a fraction of the bitmap)
    assert c["ks"]["a"]["k"][0] / 180 == pytest.approx(original["layers"][0]["ks"]["a"]["k"][0] / 400)
    assert report["assets"][0]["to"] == [180, 90]


def test_lossless_stays_lossless() -> None:
    doc = _doc([_img()], [{"id": "img", "w": 400, "h": 400, "p": _webp(400, 400, lossless=True)}])
    o.downscale(doc, max_px=200)
    assert b"VP8L" in base64.b64decode(doc["assets"][0]["p"].split(",", 1)[1])[:64]


def test_downscale_does_not_lighten_alpha_edges() -> None:
    """A flat-colour slice with an alpha step keeps the SAME colour on every
    semi-transparent edge pixel after resampling (8-bit premultiplied Lanczos
    used to lighten it by up to ~35/255)."""
    colour = (140, 70, 30)
    im = Image.new("RGBA", (400, 400), (0, 0, 0, 0))
    im.paste(Image.new("RGBA", (200, 400), (*colour, 255)), (0, 0))
    b = io.BytesIO()
    im.save(b, "WEBP", lossless=True)
    small = Image.open(io.BytesIO(o.resample(b.getvalue(), 131, 131))).convert("RGBA")
    w, h = small.size
    pixels = [small.getpixel((x, y)) for y in range(h) for x in range(w)]
    visible = [p for p in pixels if p[3] >= 8]
    assert visible and max(abs(p[k] - colour[k]) for p in visible for k in range(3)) <= 2
    assert max(p[3] for p in pixels) == 255


def test_already_at_size_is_untouched() -> None:
    doc = _doc([_img()], [{"id": "img", "w": 400, "h": 400, "p": _webp(400, 400)}])
    before = copy.deepcopy(doc)
    report = o.downscale(doc, max_px=600)  # factor 0.9 ≥ MIN_FACTOR
    assert doc == before
    assert "already at size" in report["assets"][0]["reason"]


def test_unreferenced_asset_is_dropped_and_blocked_stays() -> None:
    doc = _doc([_img(hasMask=True)], [
        {"id": "img", "w": 400, "h": 400, "p": _webp(400, 400)},
        {"id": "orphan", "w": 10, "h": 10, "p": _webp(10, 10)},
    ])
    report = o.downscale(doc, max_px=100)
    assert [a["id"] for a in doc["assets"]] == ["img"]
    assert report["removed"] == ["orphan"]
    assert _bitmap(doc["assets"][0]) == (400, 400)


def test_main_end_to_end_and_rejects_non_lottie(tmp_path, capsys) -> None:
    src = tmp_path / "in.json"
    src.write_text(json.dumps(_doc([_img()], [{"id": "img", "w": 400, "h": 400, "p": _webp(400, 400)}])),
                   encoding="utf-8")
    out, rep = tmp_path / "out.json", tmp_path / "rep.json"
    assert o.main([str(src), str(out), "--max-px", "200", "--report", str(rep)]) == 0
    assert json.loads(out.read_text(encoding="utf-8"))["assets"][0]["w"] == 120
    assert json.loads(rep.read_text(encoding="utf-8"))["assets"][0]["to"] == [120, 120]
    bad = tmp_path / "x.json"
    bad.write_text(json.dumps({"foo": 1}), encoding="utf-8")
    assert o.main([str(bad), str(tmp_path / "y.json"), "--max-px", "100"]) == 2
    assert "lottie_downscale_error:" in capsys.readouterr().err
