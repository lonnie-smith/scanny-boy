"""Derived colour-adjustment quantities for the preview curve.

Pure functions, no I/O, no image — the colour-relevant slice of a
negative's `normalization` record is read here; curve composition lives in
`tone.py`; manifest knowledge stays out of both.
"""

from __future__ import annotations

import dataclasses
import itertools

import numpy as np

# Cast removal — NegPy's cast_removal_max_offset, same normalized units.
# CAST_MAX_OFFSET bounds BOTH ends' ties.
CAST_REMOVAL_MIN = 0.0
CAST_REMOVAL_MAX = 1.0
CAST_REMOVAL_HIGHLIGHTS_MIN = 0.0
CAST_REMOVAL_HIGHLIGHTS_MAX = 1.0
CAST_MAX_OFFSET = 0.1

# Dye separation and damping — NegPy's clamp; ref spread mapped to display.
DYE_SEPARATION_MIN = 0.5
DYE_SEPARATION_MAX = 1.5
SEPARATION_DAMPING_MIN = 0.0
SEPARATION_DAMPING_MAX = 1.0
SEPARATION_REF_SPREAD = 0.15
SEPARATION_K_MAX = 3.0
# Muted-side vibrance at full damping when dye_separation > 1. G=3 breaks
# monotonicity near the reference at k=1.5; 2.0 leaves headroom.
SEPARATION_DAMPING_GAIN = 2.0

# Rec.709 luma weights — used for lightness-neutral mean removal and dye
# separation so a colour move does not change perceived brightness.
LUMA_WEIGHTS = (0.2126, 0.7152, 0.0722)

# Balance axes — two vectors perpendicular to grey (1, 1, 1) and to each
# other, under the Rec.709 luma inner product <u, v> = sum(w_i * u_i * v_i)
# with w = LUMA_WEIGHTS — *not* the Euclidean dot product, under which
# these axes are neither unit nor orthogonal.  Both have luma of exactly
# zero.  Positive warmth = yellow; positive tint = magenta.  Unit under the
# W inner product (Euclidean norm is about 3.396 for warm, 2.328 for
# magenta — see color_test.py's derivation, which reconstructs both to
# full precision from LUMA_WEIGHTS and checks these constants against it).
# Stored as literal constants and derived in tests, not at import.
WARM_AXIS = (1.0919857630, 0.0, -3.2154594629)
MAGENTA_AXIS = (1.5846879677, -0.6310390565, 1.5846879677)

# Balance scale — converts the slider's [-1, 1] range into a density
# offset.  The axes above are W-unit but not Euclidean-unit (WARM_AXIS's
# Euclidean norm is ~3.396), so this scale is chosen to keep a ±1 warmth
# move at roughly the same Euclidean density magnitude as the old
# Euclidean-unit axis gave (0.04 = 0.04 * |unit vector|): 0.04 /
# 3.3958227963 (WARM_AXIS's Euclidean norm).  One shared scale for both
# sliders, as before.  This is a provisional starting value, not measured
# on real rolls — chunk 9's Adobe-RGB luma-drift measurement is
# outstanding (DECISIONS.md §"Balance and channel curves" > "Tuning").
BALANCE_SCALE = 0.0117791777

# Channel curve — per-channel offsets at display values 0.25, 0.5, 0.75,
# with ends pinned at 0 and 1.  Monotone cubic (PCHIP) interpolation.
CURVE_OFFSET_MAX = 0.2
CURVE_MIN_GAP = 0.02

COLOR_PARAM_KEYS = (
    "warmth",
    "tint",
    "curve_red_25",
    "curve_red_50",
    "curve_red_75",
    "curve_green_25",
    "curve_green_50",
    "curve_green_75",
    "curve_blue_25",
    "curve_blue_50",
    "curve_blue_75",
    "cast_removal",
    "cast_removal_highlights",
    "dye_separation",
    "separation_damping",
    "auto_neutral",
)


@dataclasses.dataclass(frozen=True)
class ColorParams:
    warmth: float = 0.0
    tint: float = 0.0
    curve_red_25: float = 0.0
    curve_red_50: float = 0.0
    curve_red_75: float = 0.0
    curve_green_25: float = 0.0
    curve_green_50: float = 0.0
    curve_green_75: float = 0.0
    curve_blue_25: float = 0.0
    curve_blue_50: float = 0.0
    curve_blue_75: float = 0.0
    cast_removal: float = 0.0
    cast_removal_highlights: float = 0.0
    dye_separation: float = 1.0
    separation_damping: float = 0.0
    auto_neutral: float = 1.0


NEUTRAL_COLOR = ColorParams()


@dataclasses.dataclass(frozen=True)
class Metering:
    """The colour-relevant slice of a negative's `normalization` record.

    `highlight_refs_norm` is the dense end's same-pixel neutral reference,
    normalized exactly as the shadow one; `None` when the negative's record
    predates it or when the dense-end neutral band
    held no trustworthy set — which is load-bearing information, not an
    error.

    `highlight_floor_delta` is docs/ROLL_HIGHLIGHT_LOCK.md's render-time
    correction, `floor_old[ch] - floor_new[ch]` in log10 D — `None` when no
    roll highlight lock applies (a mono negative, or a roll with no
    qualifying negative). `ranges` and `highlight_refs_norm` above are
    already computed against the *corrected* floor when one applies —
    `read_metering`'s `highlight_lock` argument threads through to every
    consumer of this object, cast removal and the global CMY sliders
    included, so what those controls tie against is the same colour the
    render actually shows (§2.3 of that plan: "one effective-bounds
    function, not ad hoc patches"). `highlight_floor_delta` itself is what
    `render.py`/`tone.py` apply to the *decoded pixels*, immediately after
    `normalization.decode_normalized` and before anything else — see
    `remap_dense_end`."""

    ranges: tuple[float, ...]
    shadow_refs_norm: tuple[float, ...] | None
    highlight_refs_norm: tuple[float, ...] | None = None
    highlight_floor_delta: tuple[float, ...] | None = None
    auto_neutral_shadow: tuple[float, float] | None = None
    auto_neutral_highlight: tuple[float, float] | None = None


def _corrected_floors_and_delta(
    floors: list, ceils: list, highlight_lock, record: dict
) -> tuple[list, tuple[float, ...] | None]:
    """docs/ROLL_HIGHLIGHT_LOCK.md §2: the corrected dense-end floor this
    record's `ranges`/`*_refs_norm` should be measured against, plus the
    `(floor_old - floor_new)` delta `render.py`/`tone.py` apply to decoded
    pixels. `floors` unchanged and delta `None` whenever there is nothing
    to correct — no lock passed in, or a non-3-channel record (mono, or a
    malformed block `read_metering`'s caller already gave up on).

    `highlight_lock` accepts either a `highlight_lock.HighlightLock`
    instance or the roll manifest's raw `highlight_lock` dict — every
    caller of `read_metering` already has one or the other lying around
    (the manifest dict when it just loaded the roll, the dataclass when it
    is threading one through from somewhere that already converted), and
    making this boundary accept both means neither call site has to import
    `highlight_lock` just to convert a `None`.

    `highlight_refs` is this record's own (possibly `None`) recorded
    measurement, passed straight through to `corrected_floors` — see that
    function for why a qualifying negative's real amplitude and a
    non-qualifying negative's green-only approximation are not
    interchangeable."""
    if highlight_lock is None or len(floors) != 3 or len(ceils) != 3:
        return floors, None
    from negative_space.highlight_lock import (
        HighlightLock,
        base_offset_for,
        corrected_floors,
    )

    lock = (
        highlight_lock
        if isinstance(highlight_lock, HighlightLock)
        else HighlightLock.from_dict(highlight_lock)
    )
    if lock is None:
        return floors, None

    try:
        floors_f = tuple(float(v) for v in floors)
        ceils_f = tuple(float(v) for v in ceils)
    except (TypeError, ValueError):
        return floors, None
    highlight_refs = record.get("highlight_refs")
    refs_f = None
    if isinstance(highlight_refs, list) and len(highlight_refs) == 3:
        try:
            refs_f = tuple(float(v) for v in highlight_refs)
        except (TypeError, ValueError):
            refs_f = None
    offset = base_offset_for(record)
    new_floors = corrected_floors(floors_f, ceils_f, lock, refs_f, offset)
    delta = tuple(old - new for old, new in zip(floors_f, new_floors, strict=True))
    if all(abs(d) < 1e-12 for d in delta):
        return list(new_floors), None
    return list(new_floors), delta


def read_metering(record: dict | None, highlight_lock=None) -> Metering:
    """Never raises. Missing or incomplete records yield uncalibrated CMY
    and inert cast removal.

    `highlight_lock` is the roll's highlight-colour lock — a
    `highlight_lock.HighlightLock`, the roll manifest's raw dict, or `None`
    (docs/ROLL_HIGHLIGHT_LOCK.md): when one resolves and this record is a
    3-channel colour negative, the dense-end `floors` this function reads
    everything else against are first retargeted to the roll's highlight
    colour, and `Metering.highlight_floor_delta` records what changed so
    the render path can apply the same correction to decoded pixels."""
    default_ranges = (1.0, 1.0, 1.0)
    if not record:
        return Metering(ranges=default_ranges, shadow_refs_norm=None)
    floors = record.get("floors")
    ceils = record.get("ceils")
    if not isinstance(floors, list) or not isinstance(ceils, list):
        return Metering(ranges=default_ranges, shadow_refs_norm=None)
    if len(floors) != len(ceils) or not floors:
        return Metering(ranges=default_ranges, shadow_refs_norm=None)
    channels = len(floors)
    for value in (*floors, *ceils):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return Metering(ranges=default_ranges, shadow_refs_norm=None)

    floors, highlight_floor_delta = _corrected_floors_and_delta(
        floors, ceils, highlight_lock, record
    )

    ranges: list[float] = [
        max(abs(float(ceils[ch]) - float(floors[ch])), 1e-6) for ch in range(channels)
    ]
    shadow_refs_norm: tuple[float, ...] | None = None
    shadow_refs = record.get("shadow_refs")
    if isinstance(shadow_refs, list) and len(shadow_refs) == channels:
        normed: list[float] = []
        for ch in range(channels):
            floor = float(floors[ch])
            ceil = float(ceils[ch])
            span = ceil - floor
            if abs(span) < 1e-6:
                normed = []
                break
            ref = shadow_refs[ch]
            if isinstance(ref, bool) or not isinstance(ref, (int, float)):
                normed = []
                break
            normed.append((float(ref) - floor) / span)
        if len(normed) == channels:
            shadow_refs_norm = tuple(normed)
    highlight_refs_norm: tuple[float, ...] | None = None
    highlight_refs = record.get("highlight_refs")
    # Normalized exactly as the shadow refs: same guards, same
    # (ref - floor)/span, same anything-wrong -> None rule. `floor` here
    # is already the corrected one when a highlight lock applies, so the
    # highlight reference's normalized position moves with the same
    # correction the render shows — it is still *this negative's own* raw
    # measurement (`highlight_refs` itself is never rewritten), just read
    # against the corrected floor.
    if isinstance(highlight_refs, list) and len(highlight_refs) == channels:
        normed = []
        for ch in range(channels):
            floor = float(floors[ch])
            ceil = float(ceils[ch])
            span = ceil - floor
            if abs(span) < 1e-6:
                normed = []
                break
            ref = highlight_refs[ch]
            if isinstance(ref, bool) or not isinstance(ref, (int, float)):
                normed = []
                break
            normed.append((float(ref) - floor) / span)
        if len(normed) == channels:
            highlight_refs_norm = tuple(normed)
    from negative_space import auto_neutral

    bands = auto_neutral.read_auto_neutral(record)
    return Metering(
        ranges=tuple(ranges),
        shadow_refs_norm=shadow_refs_norm,
        highlight_refs_norm=highlight_refs_norm,
        highlight_floor_delta=highlight_floor_delta,
        auto_neutral_shadow=None if bands is None else bands.shadow,
        auto_neutral_highlight=None if bands is None else bands.highlight,
    )


def remap_dense_end(norm: np.ndarray, channel: int, metering: Metering) -> np.ndarray:
    """docs/ROLL_HIGHLIGHT_LOCK.md §2.3: remap `normalization.decode_normalized`'s
    per-channel output from the published stretch to the roll-corrected one,
    fixing the thin end (`val = 1`) exactly — applied immediately after the
    decode and before global CMY / `1 - val` in every render path
    (`render.py`, `tone.py`), so everything downstream composes unchanged.

    `val` is already `(D - floor_old) / (ceil - floor_old)` by construction
    (that is what the published encode is), so `floor_old` and `ceil` are
    implicitly `0` and `1` in `val`'s own units — the only two free
    quantities are `delta = floor_old - floor_new` (log10 D) and `range =
    ceil - floor_new` (`Metering.ranges[channel]`, already measured against
    the corrected floor by `read_metering`):

        D          = floor_old + val * (ceil - floor_old)
        val_new    = (D - floor_new) / (ceil - floor_new)
                   = (delta + val * (range - delta)) / range

    Identity (`norm` returned unchanged, not merely equal) when this
    channel has no correction — `metering.highlight_floor_delta is None`,
    or the channel is out of range (mono, or a malformed record) — so
    calling this unconditionally on every channel of every render is safe
    and costs nothing extra on a roll with no lock."""
    delta_tuple = metering.highlight_floor_delta
    if delta_tuple is None or channel >= len(delta_tuple):
        return norm
    delta = delta_tuple[channel]
    if delta == 0.0:
        return norm
    span = metering.ranges[channel]
    if span <= 0.0 or not np.isfinite(span):
        return norm
    return (delta + norm * (span - delta)) / span


def _luma_weighted_sum(triple: tuple[float, ...]) -> float:
    return sum(value * weight for value, weight in zip(triple, LUMA_WEIGHTS))


def _luma_removed(triple: tuple[float, ...]) -> tuple[float, ...]:
    """Subtract the scalar that zeroes the Rec.709 luma-weighted sum."""
    mean = _luma_weighted_sum(triple)
    return tuple(value - mean for value in triple)


def _w_inner(u: tuple[float, ...], v: tuple[float, ...]) -> float:
    """The luma-weighted inner product <u, v> = sum(w_i * u_i * v_i), with
    w = LUMA_WEIGHTS — the inner product WARM_AXIS and MAGENTA_AXIS are
    orthonormal under, not the Euclidean dot product."""
    return sum(ui * vi * wi for ui, vi, wi in zip(u, v, LUMA_WEIGHTS))


def balance_offsets(params: ColorParams) -> tuple[float, float, float]:
    """Per-channel density offset from the warmth/tint balance sliders.

    Returns a tuple of log-density offsets (one per channel) that go
    *before* the ``1 − val`` flip and the camera matrix, exactly where
    ``balance_offsets`` applies today.  A positive offset darkens the display
    in that channel.

    The display-direction vectors ``WARM_AXIS`` and ``MAGENTA_AXIS`` are
    orthogonal to each other and to grey under Rec.709 luma, so the two
    sliders are lightness-neutral by construction.
    """
    w = params.warmth
    t = params.tint
    display = (
        BALANCE_SCALE * (w * WARM_AXIS[0] + t * MAGENTA_AXIS[0]),
        BALANCE_SCALE * (w * WARM_AXIS[1] + t * MAGENTA_AXIS[1]),
        BALANCE_SCALE * (w * WARM_AXIS[2] + t * MAGENTA_AXIS[2]),
    )
    return (-display[0], -display[1], -display[2])


def curve_offsets_in_order(offsets: tuple[float, float, float]) -> bool:
    """The ordering rule (§2.2): each knot's y must stay at least
    ``CURVE_MIN_GAP`` above the previous one, so a curve can never reverse.
    Checked over the full knot list ``(0, 0.25+o25, 0.5+o50, 0.75+o75, 1)``.
    """
    y_knots = (0.0, 0.25 + offsets[0], 0.5 + offsets[1], 0.75 + offsets[2], 1.0)
    # A tiny epsilon absorbs float round-off in the knot sums (e.g.
    # 0.25 + -0.23 lands a ULP under 0.02) without letting a real
    # reversal through.
    return all(b - a >= CURVE_MIN_GAP - 1e-9 for a, b in itertools.pairwise(y_knots))


def channel_curve(v: np.ndarray, offsets: tuple[float, float, float]) -> np.ndarray:
    """Per-channel monotone cubic curve through three offset control points.

    Interpolates via PCHIP (Fritsch–Carlson) through the knots::

        x = (0,   0.25,        0.5,         0.75,         1)
        y = (0,   0.25 + o₂₅,  0.5 + o₅₀,   0.75 + o₇₅,   1)

    Identity above 1 (display headroom passes through).  The ordering
    rule (each knot's y at least ``CURVE_MIN_GAP`` above the previous) is
    enforced by the caller's validation; this function assumes valid
    offsets.
    """
    from scipy.interpolate import PchipInterpolator

    x_knots = np.array([0.0, 0.25, 0.5, 0.75, 1.0])
    y_knots = np.array(
        [
            0.0,
            0.25 + offsets[0],
            0.5 + offsets[1],
            0.75 + offsets[2],
            1.0,
        ]
    )

    spline = PchipInterpolator(x_knots, y_knots)

    v = np.asarray(v, dtype=np.float64)
    out = np.empty_like(v)
    mask_low = v <= 0.0
    out[mask_low] = 0.0
    mask_high = v >= 1.0
    out[mask_high] = v[mask_high]
    mask_mid = ~mask_low & ~mask_high
    if np.any(mask_mid):
        out[mask_mid] = spline(v[mask_mid])
    return out.astype(v.dtype)


def _cast_slopes_one_point_targets(
    metering: Metering,
    slope: float,
    pivot_in: float,
    shadow_targets: tuple[float, float] | None,
    highlight_targets: tuple[float, float] | None,
) -> tuple[tuple[float, float], ...]:
    """One-point tie at whichever end has a target; identity otherwise."""
    achromatic = ((slope, pivot_in),) * 3
    if shadow_targets is not None:
        anchor = pivot_in
        if metering.shadow_refs_norm is None or len(metering.shadow_refs_norm) != 3:
            return achromatic
        green_ref = 1.0 - metering.shadow_refs_norm[1]
        targets = (
            green_ref + shadow_targets[0],
            green_ref,
            green_ref + shadow_targets[1],
        )
    elif highlight_targets is not None:
        anchor = pivot_in
        if (
            metering.highlight_refs_norm is None
            or len(metering.highlight_refs_norm) != 3
        ):
            return achromatic
        green_ref = 1.0 - metering.highlight_refs_norm[1]
        targets = (
            green_ref + highlight_targets[0],
            green_ref,
            green_ref + highlight_targets[1],
        )
    else:
        return achromatic

    from negative_space import tone

    result: list[tuple[float, float]] = []
    for ch in range(3):
        if ch == 1:
            result.append((slope, pivot_in))
            continue
        target = targets[ch]
        denom = anchor - target
        if abs(denom) < 1e-6:
            slope_ch = slope
        else:
            slope_ch = float(
                np.clip(
                    slope * (anchor - green_ref) / denom,
                    tone.SLOPE_MIN,
                    tone.SLOPE_MAX,
                )
            )
        if abs(slope_ch) < 1e-6:
            pivot_ch = pivot_in
        else:
            pivot_ch = anchor - (slope / slope_ch) * (anchor - pivot_in)
        result.append((slope_ch, pivot_ch))
    return tuple(result)


def cast_slopes_from_residuals(
    metering: Metering,
    slope: float,
    pivot_in: float,
    shadow: tuple[float, float] | None,
    highlight: tuple[float, float] | None,
) -> tuple[tuple[float, float], ...]:
    """Per-channel cast slopes that null tone-split `(R-G, B-G)` residuals.

    Residuals are in normalized units, as returned by
    `normalization.measure_neutral_residual`. Each end is clamped by
    `CAST_MAX_OFFSET`. One band only selects the one-point branch at that
    end; neither band is identity."""
    achromatic = ((slope, pivot_in),) * 3
    if shadow is None and highlight is None:
        return achromatic

    def _offsets(residual: tuple[float, float]) -> tuple[float, float]:
        a, b = residual
        return (
            float(np.clip(-a, -CAST_MAX_OFFSET, CAST_MAX_OFFSET)),
            float(np.clip(-b, -CAST_MAX_OFFSET, CAST_MAX_OFFSET)),
        )

    if shadow is not None and highlight is None:
        return _cast_slopes_one_point_targets(
            metering, slope, pivot_in, _offsets(shadow), None
        )
    if highlight is not None and shadow is None:
        return _cast_slopes_one_point_targets(
            metering, slope, pivot_in, None, _offsets(highlight)
        )

    if (
        metering.shadow_refs_norm is None
        or len(metering.shadow_refs_norm) != 3
        or metering.highlight_refs_norm is None
        or len(metering.highlight_refs_norm) != 3
    ):
        if shadow is not None:
            return _cast_slopes_one_point_targets(
                metering, slope, pivot_in, _offsets(shadow), None
            )
        return _cast_slopes_one_point_targets(
            metering, slope, pivot_in, None, _offsets(highlight)
        )

    from negative_space import tone

    shadow_off = _offsets(shadow)
    highlight_off = _offsets(highlight)
    g_s = 1.0 - metering.shadow_refs_norm[1]
    g_h = 1.0 - metering.highlight_refs_norm[1]
    result: list[tuple[float, float]] = []
    for ch in range(3):
        if ch == 1:
            result.append((slope, pivot_in))
            continue
        off_s = shadow_off[0 if ch == 0 else 1]
        off_h = highlight_off[0 if ch == 0 else 1]
        t_s = g_s + off_s
        t_h = g_h + off_h
        if abs(t_h - t_s) < 1e-6:
            fallback = _cast_slopes_one_point_targets(
                metering, slope, pivot_in, shadow_off, None
            )
            result.append(fallback[ch])
            continue
        slope_ch = float(
            np.clip(slope * (g_h - g_s) / (t_h - t_s), tone.SLOPE_MIN, tone.SLOPE_MAX)
        )
        if abs(slope_ch) < 1e-6:
            pivot_ch = pivot_in
        else:
            pivot_ch = t_s - (slope / slope_ch) * (g_s - pivot_in)
        result.append((slope_ch, pivot_ch))
    return tuple(result)


def auto_neutral_active(params: ColorParams, metering: Metering) -> bool:
    """Whether render-time auto-neutral correction should run."""
    if params.auto_neutral <= 0.0:
        return False
    return (
        metering.auto_neutral_shadow is not None
        or metering.auto_neutral_highlight is not None
    )


def auto_neutral_cast_slopes(
    params: ColorParams,
    metering: Metering,
    slope: float,
    pivot_in: float,
) -> tuple[tuple[float, float], ...]:
    """Render-time auto-neutral cast slopes."""
    return cast_slopes_from_residuals(
        metering,
        slope,
        pivot_in,
        metering.auto_neutral_shadow,
        metering.auto_neutral_highlight,
    )


def _one_point_cast_slopes(
    params: ColorParams,
    metering: Metering,
    slope: float,
    pivot_in: float,
) -> tuple[tuple[float, float], ...]:
    """Today's one-point tie, kept verbatim as the fallback branch —
    do not rewrite it, and do
    not let the two-point formula degenerate into it, because it does not."""
    achromatic = ((slope, pivot_in),) * 3
    if params.cast_removal <= 0.0 or metering.shadow_refs_norm is None:
        return achromatic
    if len(metering.shadow_refs_norm) != 3:
        return achromatic
    anchor = pivot_in
    green_ref = 1.0 - metering.shadow_refs_norm[1]
    from negative_space import tone

    result: list[tuple[float, float]] = []
    for ch in range(3):
        if ch == 1:
            result.append((slope, pivot_in))
            continue
        channel_ref = 1.0 - metering.shadow_refs_norm[ch]
        offset = float(
            np.clip(
                params.cast_removal * (channel_ref - green_ref),
                -CAST_MAX_OFFSET,
                CAST_MAX_OFFSET,
            )
        )
        target = green_ref + offset
        denom = anchor - target
        if abs(denom) < 1e-6:
            slope_ch = slope
        else:
            slope_ch = float(
                np.clip(
                    slope * (anchor - green_ref) / denom,
                    tone.SLOPE_MIN,
                    tone.SLOPE_MAX,
                )
            )
        if abs(slope_ch) < 1e-6:
            pivot_ch = pivot_in
        else:
            pivot_ch = anchor - (slope / slope_ch) * (anchor - pivot_in)
        result.append((slope_ch, pivot_ch))
    return tuple(result)


def cast_slopes(
    params: ColorParams,
    metering: Metering,
    slope: float,
    pivot_in: float,
) -> tuple[tuple[float, float], ...]:
    """Per-channel (slope, pivot_in) for cast removal.

    With a highlight reference and a non-zero `cast_removal_highlights`,
    the tie has **two points**: each
    channel's line is required to print at the shadow target what green
    prints at green's shadow reference, and at the highlight target what
    green prints at green's highlight reference. Two constraints determine
    the line exactly — a genuine affine, gain *and* offset, which is
    darktable `negadoctor`'s `wb_high`/`wb_low` pair in our coordinates.
    One point is not enough: a rotation can tie one reference but cannot
    null a constant per-channel offset, because nulling it requires moving
    the line without rotating it.

    All coordinates are display space (`x_display = 1 - x_norm`). Green is
    the reference channel and is never modified, so exposure stays anchored
    — green carries 0.7152 of the Rec.709 luma (§2.4). In the two-point
    branch R and B no longer print unchanged at the anchor; that is the
    second degree of freedom being used, not a regression.

    The one-point branch (no highlight reference, or the strength at rest)
    is today's behaviour byte for byte: at `strength_h = 0` the two-point
    formula would give a *different* number, so the branches are separate
    by design, not by limit (§2.3 guard 3).

    The endpoint rescale anchors are
    read once on the achromatic curve — grade only, every density, snap,
    colour and shaping control at rest — and the same `(low, high)` pair
    rescales all three channels. A per-channel rescale would undo exactly
    the colour difference this solve just created. `pivot_out` stays 0.5
    for every channel; it is not per-channel."""
    achromatic = ((slope, pivot_in),) * 3
    # Guard 1, widened: no strength at either end.
    if params.cast_removal <= 0.0 and params.cast_removal_highlights <= 0.0:
        return achromatic
    # Guard 2: the shadow reference is the anchor equation; without it
    # there is nothing to solve.
    if metering.shadow_refs_norm is None or len(metering.shadow_refs_norm) != 3:
        return achromatic
    # Guard 3: the one-point branch, unchanged.
    if (
        metering.highlight_refs_norm is None
        or len(metering.highlight_refs_norm) != 3
        or params.cast_removal_highlights == 0.0
    ):
        return _one_point_cast_slopes(params, metering, slope, pivot_in)

    from negative_space import tone

    g_s = 1.0 - metering.shadow_refs_norm[1]
    g_h = 1.0 - metering.highlight_refs_norm[1]
    result: list[tuple[float, float]] = []
    for ch in range(3):
        if ch == 1:
            result.append((slope, pivot_in))
            continue
        r_s = 1.0 - metering.shadow_refs_norm[ch]
        r_h = 1.0 - metering.highlight_refs_norm[ch]
        t_s = g_s + float(
            np.clip(
                params.cast_removal * (r_s - g_s), -CAST_MAX_OFFSET, CAST_MAX_OFFSET
            )
        )
        t_h = g_h + float(
            np.clip(
                params.cast_removal_highlights * (r_h - g_h),
                -CAST_MAX_OFFSET,
                CAST_MAX_OFFSET,
            )
        )
        # Guard 4: the two references have collapsed onto each other and
        # the line is undetermined — that channel falls back to the
        # one-point solve.
        if abs(t_h - t_s) < 1e-6:
            fallback = _one_point_cast_slopes(params, metering, slope, pivot_in)
            result.append(fallback[ch])
            continue
        slope_ch = float(
            np.clip(slope * (g_h - g_s) / (t_h - t_s), tone.SLOPE_MIN, tone.SLOPE_MAX)
        )
        # Guard 5: after clamping, re-solve the pivot from the clamped
        # slope through the *shadow* constraint, so the shadow tie still
        # holds exactly and only the highlight tie degrades.
        # Guard 6: a vanishing slope anchors the pivot.
        if abs(slope_ch) < 1e-6:
            pivot_ch = pivot_in
        else:
            pivot_ch = t_s - (slope / slope_ch) * (g_s - pivot_in)
        result.append((slope_ch, pivot_ch))
    return tuple(result)


def damping_gain(
    k: float, damping: float, chroma: float | np.ndarray
) -> float | np.ndarray:
    """Per-pixel effective dye-separation k with muted-side vibrance boost.

    NegPy's exponent law in display space, plus a muted-only gain when
    ``k > 1`` so full damping lifts near-greys above the frame-wide slider."""
    if k <= 0.0:
        if isinstance(chroma, np.ndarray):
            return np.zeros_like(chroma, dtype=np.float32)
        return 0.0
    ref = SEPARATION_REF_SPREAD
    h = (ref - chroma) / (ref + chroma)
    base = k ** ((1.0 - damping) + damping * h)
    if k > 1.0:
        boost = 1.0 + damping * (SEPARATION_DAMPING_GAIN - 1.0) * np.maximum(h, 0.0)
    elif isinstance(chroma, np.ndarray):
        boost = np.ones_like(chroma, dtype=np.float64)
    else:
        boost = 1.0
    k_eff = np.minimum(base * boost, SEPARATION_K_MAX)
    if isinstance(chroma, np.ndarray):
        return k_eff.astype(np.float32)
    return float(k_eff)


def apply_separation(rgb: np.ndarray, params: ColorParams) -> np.ndarray:
    """Spread each pixel about its Rec.709 luma. float32 in/out."""
    out = np.asarray(rgb, dtype=np.float32)
    if params.dye_separation == 1.0 and params.separation_damping == 0.0:
        return out
    k = params.dye_separation
    damping = params.separation_damping
    luma = (
        LUMA_WEIGHTS[0] * out[..., 0:1]
        + LUMA_WEIGHTS[1] * out[..., 1:2]
        + LUMA_WEIGHTS[2] * out[..., 2:3]
    )
    diff = out - luma
    chroma = np.sqrt(
        (diff[..., 0:1] ** 2 + diff[..., 1:2] ** 2 + diff[..., 2:3] ** 2) / 3.0
    )
    if damping == 0.0:
        return luma + k * diff
    k_eff = damping_gain(k, damping, chroma)
    return luma + k_eff * diff


def _color_param_bounds() -> tuple[tuple[str, float, float], ...]:
    return (
        ("warmth", -1.0, 1.0),
        ("tint", -1.0, 1.0),
        ("curve_red_25", -CURVE_OFFSET_MAX, CURVE_OFFSET_MAX),
        ("curve_red_50", -CURVE_OFFSET_MAX, CURVE_OFFSET_MAX),
        ("curve_red_75", -CURVE_OFFSET_MAX, CURVE_OFFSET_MAX),
        ("curve_green_25", -CURVE_OFFSET_MAX, CURVE_OFFSET_MAX),
        ("curve_green_50", -CURVE_OFFSET_MAX, CURVE_OFFSET_MAX),
        ("curve_green_75", -CURVE_OFFSET_MAX, CURVE_OFFSET_MAX),
        ("curve_blue_25", -CURVE_OFFSET_MAX, CURVE_OFFSET_MAX),
        ("curve_blue_50", -CURVE_OFFSET_MAX, CURVE_OFFSET_MAX),
        ("curve_blue_75", -CURVE_OFFSET_MAX, CURVE_OFFSET_MAX),
        ("cast_removal", CAST_REMOVAL_MIN, CAST_REMOVAL_MAX),
        (
            "cast_removal_highlights",
            CAST_REMOVAL_HIGHLIGHTS_MIN,
            CAST_REMOVAL_HIGHLIGHTS_MAX,
        ),
        ("dye_separation", DYE_SEPARATION_MIN, DYE_SEPARATION_MAX),
        ("separation_damping", SEPARATION_DAMPING_MIN, SEPARATION_DAMPING_MAX),
        ("auto_neutral", 0.0, 1.0),
    )
