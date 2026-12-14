"""The preview's tone adjustment: a scan-start contrast curve plus
midtone contrast, brightness, and zone/toe-shoulder trims, applied where
the display encode happens.

The published TIFF holds normalized log density; its preview display is a
deliberately flat, contrast-free inversion (`previews.py`). That is honest
but hard to judge, so the Edit screen offers a nondestructive tone
adjustment — recorded in the ops log as a `tone` op (`repo.TONE_OP`). The
display LUT composes it into the preview's 8-bit encode, and the export's
render (`render.py`) bakes the same curve into the exported pixels at
full resolution — the same `curve_values`, so preview and export cannot
drift apart. The published TIFF itself is never
touched; the curve owns pixels only where a *rendering* is made.

Colour shaping (global/regional CMY, cast removal) composes in the same
per-channel tables after the camera matrix and Adobe RGB encode on the
export path; dye separation is the one control that is not a LUT
(see `color.py` and `previews.py`).

The math is a simplified port of NegPy's print curve
(`NegPy/negpy/features/exposure/logic.py`, `CharacteristicCurve` /
`_apply_print_curve_kernel`), operating on the *positive display value*
v ∈ [0, DISPLAY_CEILING] after `1 - val` when a tone curve is active
(`DISPLAY_CEILING = 1 + NORMALIZED_HEADROOM_LOW`):

- **Grade** — fixed at the scan-start default (`NEUTRAL_GRADE_R`); not
  user-adjustable. Contrast lives in snap.
- **Density** — an input-pivot offset before the grade rotation (the
  Brightness slider in the app, reversed so higher is brighter).
- **Snap** — anchor-preserving variable midtone contrast (the Contrast
  slider).
- **Zone density** — mid-sparing sigmoid offsets on the quarter and
  three-quarter tones, read on the post-Snap value.
- **Knees** — fixed open toe/shoulder rolloff at the scan-start default,
  applied in *input* display space before the grade step so contrast does
  not tighten the highlight shoulder.

Three uint16 → float tables (one per channel when colour is active)
compose steps 1–7; the endpoint rescale is shared across channels so
cast removal and CMY are not self-cancelling.
"""

from __future__ import annotations

import dataclasses

import numpy as np

from negative_space import color, normalization

# Grade (ISO-R paper range).
GRADE_MIN = 50.0
GRADE_MAX = 180.0
GRADE_REFERENCE = 115.0
GRADE_SLOPE_REF = 1.55
SLOPE_MIN = 0.5
SLOPE_MAX = 4.0

# Snap (midtone gamma trim).
SNAP_MIN = -0.8
SNAP_MAX = 1.5
SNAP_WIDTH = 0.6

# Print density — NegPy's range, higher is denser (darker).
DENSITY_MIN = 0.0
DENSITY_MAX = 2.0
DENSITY_REFERENCE = 1.0
DENSITY_PIVOT_SHIFT = 0.2

# Zone density.
SHADOW_DENSITY_MIN = -0.9
SHADOW_DENSITY_MAX = 0.9
HIGHLIGHT_DENSITY_MIN = -0.5
HIGHLIGHT_DENSITY_MAX = 0.5
ZONE_SHADOW_CENTRE = 0.25
ZONE_HIGHLIGHT_CENTRE = 0.75
ZONE_SHARPNESS = 9.0
ZONE_DENSITY_SCALE = 0.28

# Toe and shoulder knees.
TOE_MIN = -1.0
TOE_MAX = 1.0
TOE_WIDTH_MIN = 0.1
TOE_WIDTH_MAX = 5.0
SHOULDER_MIN = -1.0
SHOULDER_MAX = 1.0
SHOULDER_WIDTH_MIN = 0.1
SHOULDER_WIDTH_MAX = 5.0
WIDTH_REFERENCE = 2.5
# Same derivation as render.DISPLAY_CEILING.
DISPLAY_CEILING = 1.0 + normalization.NORMALIZED_HEADROOM_LOW
# Input-referred knees (pre-grade display space).
# shoulder: -1 = no rolloff, 0 = mild default, +1 = heavy highlight compression
SHOULDER_KNEE = (DISPLAY_CEILING, 0.85, 0.50)
# toe: -1 = no rolloff, 0 = mild default, +1 = heavy shadow compression
TOE_KNEE = (0.0, 0.06, 0.35)

# Scan-start default: slope ~1, open knees, mild midtone contrast.
NEUTRAL_GRADE_R = GRADE_MAX
NEUTRAL_SNAP_GAMMA = 0.15
NEUTRAL_TOE = -1.0
NEUTRAL_SHOULDER = -1.0

MAX_CODE = 65535

TONE_PARAM_KEYS = (
    "snap_gamma",
    "density",
    "shadow_density",
    "highlight_density",
)

# Internal curve shape — fixed at scan-start NEUTRAL, not stored in tone ops.
_CURVE_PARAM_KEYS = (
    "grade_r",
    "toe",
    "toe_width",
    "shoulder",
    "shoulder_width",
)


@dataclasses.dataclass(frozen=True)
class ToneParams:
    grade_r: float = NEUTRAL_GRADE_R
    snap_gamma: float = NEUTRAL_SNAP_GAMMA
    density: float = DENSITY_REFERENCE
    shadow_density: float = 0.0
    highlight_density: float = 0.0
    toe: float = NEUTRAL_TOE
    toe_width: float = WIDTH_REFERENCE
    shoulder: float = NEUTRAL_SHOULDER
    shoulder_width: float = WIDTH_REFERENCE


NEUTRAL = ToneParams()


def resolved_positive_tone(
    tone_params: dict[str, float] | None,
) -> ToneParams:
    """The tone curve the positive display applies.

    A missing tone op (``None``, or ``--reset``) means the default
    scan-start curve — ``NEUTRAL`` — not the flat identity ramp.
    ``curve_values(None)`` remains the explicit identity primitive for the
    negative view and tests.

    User tone ops carry only the four ``TONE_PARAM_KEYS``; curve shape
    fields always come from ``NEUTRAL``."""
    if tone_params is None:
        return NEUTRAL
    merged = dataclasses.asdict(NEUTRAL)
    for key in TONE_PARAM_KEYS:
        if key in tone_params:
            merged[key] = tone_params[key]
    return ToneParams(**merged)


def grade_slope(grade_r: float) -> float:
    """The straight-line midtone slope for one ISO-R grade value."""
    return min(SLOPE_MAX, max(SLOPE_MIN, GRADE_SLOPE_REF * GRADE_REFERENCE / grade_r))


def base_slope_and_pivot(tone_params: ToneParams) -> tuple[float, float]:
    """The achromatic straight-line slope and input pivot — the two
    quantities every per-channel colour solve is defined against.
    Extracted from `_curve_raw` so the
    colour stage's auto solve reads the same two numbers the curve applies;
    one definition, no drift."""
    slope = grade_slope(tone_params.grade_r)
    pivot_in = 0.5 + (tone_params.density - DENSITY_REFERENCE) * DENSITY_PIVOT_SHIFT
    return slope, pivot_in


def _expit(x: np.ndarray | float) -> np.ndarray | float:
    return 0.5 * (1.0 + np.tanh(0.5 * np.asarray(x, dtype=np.float64)))


def _neutral_shaping(tone_params: ToneParams) -> ToneParams:
    return dataclasses.replace(
        tone_params,
        snap_gamma=0.0,
        density=DENSITY_REFERENCE,
        shadow_density=0.0,
        highlight_density=0.0,
        toe=0.0,
        shoulder=0.0,
        toe_width=WIDTH_REFERENCE,
        shoulder_width=WIDTH_REFERENCE,
    )


def _knee_from_slider(
    value: float, at_neg1: float, at_zero: float, at_pos1: float
) -> float:
    """Three-point knee mapping on the existing [-1, 1] slider range."""
    if value <= 0.0:
        return at_zero + value * (at_zero - at_neg1)
    return at_zero + value * (at_pos1 - at_zero)


def _roll_high(v: np.ndarray, knee: float, width: float) -> np.ndarray:
    """Compress everything above `knee` toward 1.0. C1-continuous at the
    knee, monotone, and asymptotic — never reaching 1.0."""
    if knee >= 1.0:
        return np.minimum(v, 1.0)
    head = (1.0 - knee) * (width / WIDTH_REFERENCE)
    if head <= 0.0:
        return np.where(v <= knee, v, np.float32(1.0))
    t = np.maximum((v - knee) / head, 0.0)
    rolled = knee + head * (1.0 - np.exp(-np.minimum(t, 700.0)))
    return np.where(v <= knee, v, rolled)


def _roll_low(v: np.ndarray, knee: float, width: float) -> np.ndarray:
    """Mirror of `_roll_high`: compress everything below `knee` toward 0.0."""
    if knee <= 0.0:
        return np.maximum(v, 0.0)
    head = knee * (width / WIDTH_REFERENCE)
    if head <= 0.0:
        return np.where(v >= knee, v, np.float32(0.0))
    t = np.maximum((knee - v) / head, 0.0)
    rolled = knee - head * (1.0 - np.exp(-np.minimum(t, 700.0)))
    return np.where(v >= knee, v, rolled)


def _zone_weights(
    v: np.ndarray | float,
) -> tuple[np.ndarray | float, np.ndarray | float]:
    """Independent shadow and highlight zone weights at 0.25 / 0.75."""
    w_sh = _expit(ZONE_SHARPNESS * (ZONE_SHADOW_CENTRE - v))
    w_hi = _expit(ZONE_SHARPNESS * (v - ZONE_HIGHLIGHT_CENTRE))
    return w_sh, w_hi


def _curve_raw(
    values: np.ndarray,
    tone_params: ToneParams | None,
    color_params: color.ColorParams,
    *,
    channel: int | None,
    metering: color.Metering,
    apply_color: bool,
    flat_tone: bool = False,
) -> np.ndarray:
    """Steps 2–6 on display values; global CMY is applied before the flip
    in `build_channel_tables`. `channel=None` is the achromatic path.

    When `flat_tone` is true (no tone op recorded), the grade, snap, zone
    density, toe and shoulder are skipped — identity plus colour shaping
    only."""
    pivot_out = 0.5
    if flat_tone:
        base_slope = 1.0
        pivot_in = pivot_out
    else:
        assert tone_params is not None
        base_slope, pivot_in = base_slope_and_pivot(tone_params)

    v = values
    if apply_color and channel is not None:
        if color.auto_neutral_active(color_params, metering):
            auto_s, auto_p = color.auto_neutral_cast_slopes(
                color_params, metering, base_slope, pivot_in
            )[channel]
            v = pivot_out + auto_s * (v - auto_p)
        slope, pivot_in = color.cast_slopes(
            color_params, metering, base_slope, pivot_in
        )[channel]
    else:
        slope = base_slope

    if not flat_tone:
        assert tone_params is not None
        toe_knee = _knee_from_slider(tone_params.toe, *TOE_KNEE)
        shoulder_knee = _knee_from_slider(tone_params.shoulder, *SHOULDER_KNEE)
        v = _roll_low(v, toe_knee, tone_params.toe_width)
        v = _roll_high(v, shoulder_knee, tone_params.shoulder_width)

    v = pivot_out + slope * (v - pivot_in)
    if not flat_tone:
        assert tone_params is not None
        if tone_params.snap_gamma != 0.0:
            v = v + tone_params.snap_gamma * SNAP_WIDTH * np.tanh(
                (v - pivot_out) / SNAP_WIDTH
            )

    if not flat_tone:
        assert tone_params is not None
        w_sh, w_hi = _zone_weights(v)
        v = v - ZONE_DENSITY_SCALE * (
            tone_params.shadow_density * w_sh + tone_params.highlight_density * w_hi
        )
    return v


def curve_values(
    values: np.ndarray,
    tone_params: ToneParams | None,
    color_params: color.ColorParams = color.NEUTRAL_COLOR,
    *,
    channel: int | None = None,
    metering: color.Metering | None = None,
    apply_color: bool = True,
    flat_tone: bool | None = None,
) -> np.ndarray:
    """Maps positive display values through the tone+colour curve. Monotone;
    endpoints pinned using grade-only anchors read on the achromatic curve
    with every colour and snap control at rest.

    `tone_params is None` selects the flat identity ramp — colour shaping
    only, no paper grade. Positive display uses `resolved_positive_tone`
    instead; ``None`` here is for the negative view and explicit tests."""
    if metering is None:
        metering = color.Metering(ranges=(1.0, 1.0, 1.0), shadow_refs_norm=None)
    if flat_tone is None:
        flat_tone = tone_params is None
    use_color = apply_color and channel is not None
    raw = _curve_raw(
        values,
        tone_params,
        color_params,
        channel=channel,
        metering=metering,
        apply_color=use_color,
        flat_tone=flat_tone,
    )
    if flat_tone:
        low = float(
            _curve_raw(
                np.array([0.0]),
                None,
                color.NEUTRAL_COLOR,
                channel=None,
                metering=metering,
                apply_color=False,
                flat_tone=True,
            )[0]
        )
        high = float(
            _curve_raw(
                np.array([DISPLAY_CEILING]),
                None,
                color.NEUTRAL_COLOR,
                channel=None,
                metering=metering,
                apply_color=False,
                flat_tone=True,
            )[0]
        )
    else:
        assert tone_params is not None
        neutral_tone = _neutral_shaping(tone_params)
        low = float(
            _curve_raw(
                np.array([0.0]),
                neutral_tone,
                color.NEUTRAL_COLOR,
                channel=None,
                metering=metering,
                apply_color=False,
                flat_tone=False,
            )[0]
        )
        high = float(
            _curve_raw(
                np.array([DISPLAY_CEILING]),
                neutral_tone,
                color.NEUTRAL_COLOR,
                channel=None,
                metering=metering,
                apply_color=False,
                flat_tone=False,
            )[0]
        )
    if high > low:
        raw = (raw - low) / (high - low)
    if apply_color and channel is not None:
        offsets = (
            color_params.curve_red_25,
            color_params.curve_red_50,
            color_params.curve_red_75,
            color_params.curve_green_25,
            color_params.curve_green_50,
            color_params.curve_green_75,
            color_params.curve_blue_25,
            color_params.curve_blue_50,
            color_params.curve_blue_75,
        )
        ch_offsets = (
            offsets[channel * 3],
            offsets[channel * 3 + 1],
            offsets[channel * 3 + 2],
        )
        raw = color.channel_curve(raw, ch_offsets)
    return np.clip(raw, 0.0, 1.0)


def build_channel_tables(
    tone_params: ToneParams | None,
    color_params: color.ColorParams = color.NEUTRAL_COLOR,
    metering: color.Metering | None = None,
    channels: int = 3,
) -> np.ndarray:
    """uint16 code → float display value, shape `(channels, 65536)`.

    On `channels == 1` every colour term is skipped and the single row is
    the achromatic curve."""
    if metering is None:
        metering = color.Metering(ranges=(1.0, 1.0, 1.0), shadow_refs_norm=None)
    apply_color = channels > 1
    codes = np.arange(MAX_CODE + 1, dtype=np.float64)
    norm = normalization.decode_normalized(codes)
    offsets = color.balance_offsets(color_params) if apply_color else (0.0,) * channels
    tables = np.empty((channels, MAX_CODE + 1), dtype=np.float64)
    for ch in range(channels):
        offset = offsets[ch] if ch < len(offsets) else 0.0
        # docs/ROLL_HIGHLIGHT_LOCK.md §2.3: the roll highlight-lock
        # correction, identity when none applies — same call `render.py`'s
        # matrix path makes, so the matrix-free preview path and the
        # matrix path agree on what "corrected" means.
        channel_norm = (
            color.remap_dense_end(norm, ch, metering) if apply_color else norm
        )
        if apply_color:
            display = np.maximum(1.0 - (channel_norm + offset), 0.0)
        else:
            display = np.maximum(1.0 - channel_norm, 0.0)
        tables[ch] = curve_values(
            display,
            tone_params,
            color_params,
            channel=ch if apply_color else None,
            metering=metering,
            apply_color=apply_color,
        )
    return tables


def build_display_lut(
    tone_params: ToneParams,
    metering: color.Metering | None = None,
    channels: int = 3,
) -> np.ndarray:
    """The uint16 normalized-density code → uint8 positive display table.

    Achromatic only — colour is not composed here. When colour is neutral
    all channel tables are identical; any row suffices for the fast path."""
    tables = build_channel_tables(tone_params, color.NEUTRAL_COLOR, metering, channels)
    return np.rint(tables[0] * 255).astype(np.uint8)
