"""Tests for the normalization transfer, the encode, the meters, and the
rebate detector.

The golden-value tests against NegPy's own implementation — the
highest-value tests here, since the port is subtle and NegPy is the
reference — need the `negpy` package importable; they skip when it is not
installed, and run with the rebate detector disabled (NegPy has no
equivalent).
"""

from __future__ import annotations

import numpy as np
import pytest

from negative_space import normalization as nz
from negative_space.normalization import (
    ANALYSIS_BLOCK_PX,
    NORMALIZED_HEADROOM_HIGH,
    NORMALIZED_HEADROOM_LOW,
    Bounds,
    NormalizationError,
    analyze_bounds,
    block_median_grid,
    build_params,
    clamp_bounds,
    decode_normalized,
    detect_rebate,
    encode_normalized,
    headroom_clip_fractions,
    measure_anchor,
    measure_clip_fractions,
    measure_shadow_refs,
    measure_textural_range,
    normalize_log_image,
    observed_extrema,
    resolve_analysis_region,
    to_log_density,
    withhold_dense_border,
    withhold_opaque,
)

FILL_LOG = -6.0  # what an uncovered canvas pixel becomes: log10(1e-6)


# --- N-1: the transfer ------------------------------------------------------


def test_to_log_density_clamps_nan_and_infinities_to_the_bounds():
    values = np.array(
        [
            [np.nan, np.inf, -np.inf],
            [0.5, 0.0, 2.0],
        ],
        dtype=np.float32,
    )
    result = to_log_density(values)
    # NaN and -inf land on the floor, +inf on the ceiling — clamped to the
    # bounds, never through them.
    assert result[0, 0] == pytest.approx(np.log10(1e-6), abs=1e-6)
    assert result[0, 1] == pytest.approx(0.0, abs=1e-6)
    assert result[0, 2] == pytest.approx(np.log10(1e-6), abs=1e-6)
    assert result[1, 0] == pytest.approx(np.log10(0.5), abs=1e-6)
    assert result[1, 1] == pytest.approx(np.log10(1e-6), abs=1e-6)
    assert result[1, 2] == pytest.approx(0.0, abs=1e-6)


def test_normalize_log_image_maps_floor_and_ceil_exactly_and_is_unclamped():
    bounds = Bounds(floors=(-2.0, -2.1, -2.2), ceils=(-0.1, -0.2, -0.3))
    img = np.stack(
        np.meshgrid(
            np.linspace(-2.0, -0.1, 16, dtype=np.float32),
            np.linspace(-2.1, -0.2, 16, dtype=np.float32),
            np.linspace(-2.2, -0.3, 16, dtype=np.float32),
            indexing="ij",
        ),
        axis=-1,
    )
    normalized = normalize_log_image(img, bounds)
    for channel in range(3):
        assert float(normalized[..., channel].min()) == pytest.approx(0.0, abs=1e-6)
        assert float(normalized[..., channel].max()) == pytest.approx(1.0, abs=1e-6)

    # Unclamped outside: a value denser than the floor goes negative, a
    # value thinner than the ceiling goes above one.
    beyond = np.array([[[[-2.5, -0.05, -0.2]]]], dtype=np.float32)[0]
    normalized_beyond = normalize_log_image(beyond, bounds)
    assert normalized_beyond[0, 0, 0] < 0.0
    assert normalized_beyond[0, 0, 1] > 1.0


def test_degenerate_ceil_equals_floor_channel_does_not_divide_by_zero():
    bounds = Bounds(floors=(-1.0, -1.0, -1.0), ceils=(-1.0, -0.5, -1.0))
    img = np.full((4, 4, 3), -1.0, dtype=np.float32)
    normalized = normalize_log_image(img, bounds)
    assert np.all(np.isfinite(normalized))
    # The sign-preserving epsilon guard: a zero span maps to 0, not NaN.
    assert np.all(normalized[..., 0] == 0.0)


# --- N-1: the encode --------------------------------------------------------


def test_decode_then_encode_round_trips_every_representable_code():
    codes = np.arange(65536, dtype=np.uint16)
    decoded = decode_normalized(codes)
    reencoded = encode_normalized(decoded)
    # uint16 comparison: exact for every code, the way linear_test.py
    # proves it for the linear transfer.
    assert np.array_equal(reencoded, codes)


def test_values_at_the_headroom_rails_survive_the_encode():
    span = 1.0 + NORMALIZED_HEADROOM_LOW + NORMALIZED_HEADROOM_HIGH
    low_rail = -NORMALIZED_HEADROOM_LOW
    high_rail = 1.0 + NORMALIZED_HEADROOM_HIGH
    codes = encode_normalized(np.array([low_rail, high_rail], dtype=np.float32))
    assert int(codes[0]) == 0
    assert int(codes[1]) == 65535
    # And the decode recovers the rails exactly.
    decoded = decode_normalized(codes)
    assert float(decoded[0]) == pytest.approx(low_rail, abs=1e-6)
    assert float(decoded[1]) == pytest.approx(high_rail, abs=1e-6)

    # Beyond them they clip — documented, not accidental.
    beyond = encode_normalized(
        np.array([low_rail - 0.1, high_rail + 0.1], dtype=np.float32)
    )
    assert int(beyond[0]) == 0
    assert int(beyond[1]) == 65535
    assert span == pytest.approx(1.25)


def test_encode_clips_nan_to_the_dense_end_not_mid_scale():
    codes = encode_normalized(np.array([np.nan], dtype=np.float32))
    assert int(codes[0]) == 0


def test_observed_extrema_report_the_input_without_a_second_pass():
    values = np.array([[[-0.3, 0.2, -1.0], [0.5, -2.0, 0.0]]], dtype=np.float32)
    mins, maxs = observed_extrema(values)
    assert mins == pytest.approx((-0.3, -2.0, -1.0))
    assert maxs == pytest.approx((0.5, 0.2, 0.0))


def test_headroom_clip_fractions_count_only_the_excursions():
    values = np.zeros((100, 100, 3), dtype=np.float32)
    values[0, 0] = (-0.5, 0.0, 2.0)  # R below the low rail, B above the high
    values[0, 1] = (-0.15, 1.10, 0.5)  # R and B exactly on the rails: kept
    highlights, shadows = headroom_clip_fractions(values)
    assert highlights == pytest.approx((1 / 10000, 0.0, 0.0))
    assert shadows == pytest.approx((0.0, 0.0, 1 / 10000))


# --- N-1: the block-median prefilter ----------------------------------------


def test_block_median_grid_vanishes_a_single_hot_pixel():
    rng = np.random.default_rng(7)
    img = (rng.uniform(-2.0, -0.5, size=(2100, 2100, 3))).astype(np.float32)
    img[40, 40] = -6.0  # one hot (dense) pixel, e.g. a dust pinhole
    grid = block_median_grid(img)
    assert grid.shape == (350, 350, 3)
    # The hot pixel's own block does not contain it: the block median sits
    # inside the scene's range, not at the outlier's value.
    assert grid[40 // ANALYSIS_BLOCK_PX, 40 // ANALYSIS_BLOCK_PX].min() > -2.0


def test_block_median_grid_passthrough_below_the_passthrough_size():
    img = np.full((64, 48, 3), -1.0, dtype=np.float32)
    grid = block_median_grid(img)
    assert grid.shape == (64, 48, 3)
    assert np.array_equal(grid, img)


@pytest.mark.parametrize(
    ("shape", "expected_grid"),
    [
        ((1049, 1049, 3), (175, 175)),
        ((2000, 1500, 3), (334, 250)),
        ((1024, 1024, 3), (1024, 1024)),  # at the passthrough size, block 1
    ],
)
def test_analysis_grid_block_sizes_and_grid_shape(shape, expected_grid):
    block_rows, block_cols = nz.analysis_grid_block_sizes(shape)
    grid_rows = -(-shape[0] // block_rows)
    grid_cols = -(-shape[1] // block_cols)
    assert (grid_rows, grid_cols) == expected_grid


def test_analysis_cell_is_the_same_size_at_every_canvas_shape():
    """The invariant the pinned block exists for, and the one the retired
    long-side-bounded rule did not hold: the *cell* is fixed and the grid's
    dimensions are what grow with the canvas. The old rule ran the cell
    from 6 px on one frame to 22 px on a 5×2 while shrinking the grid from
    667k cells to 304k.
    """
    canvases = {
        "1x1": (6000, 4000),
        "2x1 strip": (10000, 4000),
        "2x2": (10000, 6667),
        "4x2": (18000, 6667),
        "5x2": (22000, 6667),
        "5x2 shot rotated": (14667, 10000),
    }
    cells = {}
    for label, (width, height) in canvases.items():
        block_rows, block_cols = nz.analysis_grid_block_sizes((height, width, 3))
        assert (block_rows, block_cols) == (ANALYSIS_BLOCK_PX, ANALYSIS_BLOCK_PX), label
        cells[label] = (-(-height // block_rows)) * (-(-width // block_cols))

    # Cell count therefore tracks canvas *area*, not aspect ratio: a 5×2
    # holds 6.1x the samples of one frame because it holds 6.1x the film.
    for label, (width, height) in canvases.items():
        assert cells[label] == pytest.approx(
            width * height / ANALYSIS_BLOCK_PX**2, rel=0.01
        ), label
    # And the same negative shot rotated 90° meters on the same grid.
    assert cells["5x2 shot rotated"] == pytest.approx(cells["5x2"], rel=0.01)


# --- N-2: the meters ---------------------------------------------------------


def _ramp_scene(
    height: int,
    width: int,
    floor_mean: float,
    ceil_mean: float,
    offsets: tuple[float, float, float],
) -> np.ndarray:
    """A log-density scene whose channels share one neutral ramp, offset per
    channel by the orange-mask cast `offsets`. Per-channel floors are
    floor_mean + offset, ceils ceil_mean + offset."""
    ramp = np.linspace(floor_mean, ceil_mean, height * width, dtype=np.float32)
    rng = np.random.default_rng(11)
    ramp = ramp[rng.permutation(height * width)].reshape(height, width)
    return np.stack([ramp + offset for offset in offsets], axis=-1)


def test_ramp_recovers_known_per_channel_floors_and_ceilings():
    """The scene's channels share one neutral ramp, offset per channel by
    the cast d = (0, +0.1, -0.1). The luma axis reads the scene shifted by
    the luma-weighted mean of the cast (LUMA_G and LUMA_B dominate), the
    colour deviations are relative to that shift, and the median recentre
    cancels median(d) = 0 — so each channel's bound lands on its own ramp
    end plus the luma shift."""
    floor_mean, ceil_mean = -2.0, -0.2
    offsets = (0.0, 0.1, -0.1)
    luma_shift = (
        nz.LUMA_R * offsets[0] + nz.LUMA_G * offsets[1] + nz.LUMA_B * offsets[2]
    )
    img = _ramp_scene(200, 200, floor_mean, ceil_mean, offsets)
    keep = np.ones(img.shape[:2], dtype=bool)
    bounds = analyze_bounds(img, keep)
    assert bounds.floors == pytest.approx(
        tuple(floor_mean + luma_shift + d for d in offsets), abs=0.02
    )
    assert bounds.ceils == pytest.approx(
        tuple(ceil_mean + luma_shift + d for d in offsets), abs=0.02
    )


def test_mono_image_yields_zero_per_channel_deviation_at_any_clip():
    img = _ramp_scene(128, 128, -2.0, -0.2, (0.0, 0.0, 0.0))
    keep = np.ones(img.shape[:2], dtype=bool)
    bounds = analyze_bounds(img, keep)
    assert bounds.floors[0] == bounds.floors[1] == bounds.floors[2]
    assert bounds.ceils[0] == bounds.ceils[1] == bounds.ceils[2]


def test_orange_mask_cast_is_recovered_and_the_normalized_output_is_neutral():
    offsets = (0.10, -0.05, -0.30)  # red thin, blue dense: the orange mask
    img = _ramp_scene(256, 256, -2.0, -0.2, offsets)
    keep = np.ones(img.shape[:2], dtype=bool)
    bounds = analyze_bounds(img, keep)
    normalized = normalize_log_image(img, bounds)
    # The three channels' normalized values coincide: the cast is gone.
    spread = normalized.max(axis=(0, 1)) - normalized.min(axis=(0, 1))
    channel_spread = np.ptp(normalized, axis=2)
    assert float(channel_spread.max()) == pytest.approx(0.0, abs=1e-4)
    del spread


def test_fill_corners_do_not_destroy_the_bounds():
    """The test that matters: a canvas whose uncovered corners
    sit at log10(1e-6) = -6.0 produces the *same* bounds as the same canvas
    cropped to its valid rect — and without the region restriction the
    whole stretch is garbage."""
    interior = _ramp_scene(256, 256, -2.0, -0.2, (0.0, 0.1, -0.1))
    canvas = np.full((320, 320, 3), FILL_LOG, dtype=np.float32)
    canvas[32:288, 32:288] = interior

    keep = resolve_analysis_region(canvas.shape[:2], (32, 32, 256, 256))
    bounds = analyze_bounds(canvas, keep)
    cropped_bounds = analyze_bounds(interior, np.ones(interior.shape[:2], dtype=bool))
    assert bounds.floors == pytest.approx(cropped_bounds.floors, abs=1e-5)
    assert bounds.ceils == pytest.approx(cropped_bounds.ceils, abs=1e-5)

    # And without the region, the fill wins the floor percentile.
    unguarded = analyze_bounds(canvas, np.ones(canvas.shape[:2], dtype=bool))
    assert unguarded.floors[0] < FILL_LOG + 0.5


def test_saturated_red_object_is_not_read_as_film_cast():
    """The whole reason the chroma gate exists: a dense end dominated by a
    saturated red object must not set the red floor."""
    img = _ramp_scene(256, 256, -2.0, -0.2, (0.0, 0.0, 0.0))
    # A saturated red patch at the dense end: channel 0 far denser than the
    # scene's floor, the others near the thin end.
    img[10:40, 10:40, 0] = -2.6
    img[10:40, 10:40, 1] = -0.25
    img[10:40, 10:40, 2] = -0.25

    keep = np.ones(img.shape[:2], dtype=bool)
    bounds = analyze_bounds(img, keep)
    reference = analyze_bounds(
        _ramp_scene(256, 256, -2.0, -0.2, (0.0, 0.0, 0.0)),
        np.ones((256, 256), dtype=bool),
    )
    # The red floor is not dragged to the object's density, and the bounds
    # stay close to the object-free scene's.
    assert bounds.floors[0] > -2.5
    assert bounds.floors == pytest.approx(reference.floors, abs=0.15)
    assert bounds.ceils == pytest.approx(reference.ceils, abs=0.15)


def test_degenerate_bounds_raise_normalization_error():
    img = np.full((64, 64, 3), -1.0, dtype=np.float32)
    keep = np.ones(img.shape[:2], dtype=bool)
    with pytest.raises(NormalizationError) as exc_info:
        analyze_bounds(img, keep)
    assert exc_info.value.code.value == "NORMALIZE_DEGENERATE_BOUNDS"


def test_metering_functions_measure_the_region():
    img = _ramp_scene(128, 128, -2.0, -0.2, (0.0, 0.0, 0.0))
    keep = np.ones(img.shape[:2], dtype=bool)
    shadow_refs = measure_shadow_refs(img, keep)
    # Shadow refs are the per-channel P98: near the thin end, above the
    # anchor and far above the dense end.
    assert all(-0.5 < ref <= 0.0 for ref in shadow_refs)
    anchor = measure_anchor(img, keep)
    assert -1.2 < anchor < -0.8
    textural_range = measure_textural_range(img, keep)
    # P10-P90 of a uniform ramp over [-2.0, -0.2] spans ~80% of the range.
    assert textural_range == pytest.approx(0.8 * 1.8, abs=0.1)


def test_metering_functions_ignore_excluded_cells():
    img = _ramp_scene(128, 128, -2.0, -0.2, (0.0, 0.0, 0.0))
    keep = np.ones(img.shape[:2], dtype=bool)
    # A dense outlier outside the region must not move the meters.
    img[0, 0] = -6.0
    keep[0, 0] = False
    reference = analyze_bounds(_ramp_scene(128, 128, -2.0, -0.2, (0.0, 0.0, 0.0)), keep)
    bounds = analyze_bounds(img, keep)
    assert bounds.floors == pytest.approx(reference.floors, abs=1e-5)


def test_measure_clip_fractions_counts_a_synthetic_blown_region():
    linear = np.full((100, 100, 3), 0.5, dtype=np.float32)
    linear[:10, :10, 0] = 1.0  # 1% of red at sensor white
    linear[:5, :5, 2] = 0.995  # 0.25% of blue, above the clip level
    fractions = measure_clip_fractions(linear)
    assert fractions == pytest.approx((0.01, 0.0, 0.0025), abs=1e-9)

    codes = (linear * 65535).astype(np.uint16)
    assert measure_clip_fractions(codes) == pytest.approx(fractions, abs=1e-6)


# --- N-2: the rebate detector ------------------------------------------------


def _scene_grid(
    height: int,
    width: int,
    base: float = -0.4,
    dense: float = -2.0,
    seed: int = 3,
) -> np.ndarray:
    """A log grid whose thin end sits at `base` and whose dense end at
    `dense`, with a smooth gradient (so it is not featureless)."""
    rng = np.random.default_rng(seed)
    x = np.linspace(dense, base, width, dtype=np.float32)
    rows = np.tile(x, (height, 1))
    rows += rng.uniform(-0.02, 0.02, size=rows.shape).astype(np.float32)
    return np.stack([rows] * 3, axis=-1)


def _add_strip(grid: np.ndarray, cells: dict[str, slice], value: float) -> None:
    for channel in range(3):
        grid[cells["rows"], cells["cols"], channel] = value


def test_rebate_strip_along_one_edge_is_detected_and_excluded():
    grid = _scene_grid(200, 200)
    _add_strip(grid, {"rows": slice(0, 20), "cols": slice(0, 200)}, -0.05)
    keep = np.ones(grid.shape[:2], dtype=bool)
    new_keep, rebate = detect_rebate(grid, keep)
    assert rebate.detected
    assert not rebate.clipped
    assert rebate.base_density is not None
    assert all(d == pytest.approx(-0.05, abs=0.05) for d in rebate.base_density)
    assert not new_keep[:20].any()
    assert new_keep.sum() == 200 * 180

    # The detector's whole contract: bounds after exclusion match the same
    # frame with the strip cropped away.
    bounds = analyze_bounds(grid, new_keep)
    cropped = _scene_grid(180, 200)
    cropped_bounds = analyze_bounds(cropped, np.ones((180, 200), dtype=bool))
    assert bounds.floors == pytest.approx(cropped_bounds.floors, abs=0.05)
    assert bounds.ceils == pytest.approx(cropped_bounds.ceils, abs=0.05)


def test_no_rebate_nothing_fires():
    grid = _scene_grid(200, 200)
    keep = np.ones(grid.shape[:2], dtype=bool)
    new_keep, rebate = detect_rebate(grid, keep)
    assert not rebate.detected
    assert rebate.mask_fraction == 0.0
    assert rebate.base_density is None
    assert np.array_equal(new_keep, keep)


@pytest.mark.parametrize(
    "strips",
    [
        [{"rows": slice(0, 15), "cols": slice(0, 200)}],
        [
            {"rows": slice(0, 15), "cols": slice(0, 200)},
            {"rows": slice(185, 200), "cols": slice(0, 200)},
        ],
        [
            {"rows": slice(0, 15), "cols": slice(0, 200)},
            {"rows": slice(185, 200), "cols": slice(0, 200)},
            {"rows": slice(0, 200), "cols": slice(185, 200)},
        ],
    ],
    ids=["one-edge", "two-opposite-edges", "three-edges"],
)
def test_rebate_on_one_two_and_three_edges(strips):
    grid = _scene_grid(200, 200)
    for strip in strips:
        _add_strip(grid, strip, -0.05)
    keep = np.ones(grid.shape[:2], dtype=bool)
    new_keep, rebate = detect_rebate(grid, keep)
    assert rebate.detected
    for strip in strips:
        assert not new_keep[strip["rows"], strip["cols"]].any()


def test_deep_featureless_shadow_close_to_base_does_not_fire():
    """A thin, featureless scene region touching the border — but separated
    from the base's density by less than the separation gate — does not
    fire: with no distinct base population the thinnest cells are not
    separated from the scene distribution."""
    grid = _scene_grid(200, 200, base=-0.4, dense=-2.0)
    # A "night sky": uniformly thin, 0.03 D thinner than the scene's own
    # thin end — inside the candidate band, featureless, border-touching.
    _add_strip(grid, {"rows": slice(0, 30), "cols": slice(0, 200)}, -0.45)
    keep = np.ones(grid.shape[:2], dtype=bool)
    _new_keep, rebate = detect_rebate(grid, keep)
    assert not rebate.detected


def test_deep_featureless_shadow_far_from_base_fires_mildly():
    """And when the separation is real, it fires — the documented false
    positive: some real shadow is withheld from the meters and the ceiling
    compresses slightly. It never invents data, and it never crashes."""
    grid = _scene_grid(200, 200, base=-0.4, dense=-2.0)
    _add_strip(grid, {"rows": slice(0, 30), "cols": slice(0, 200)}, -0.1)
    keep = np.ones(grid.shape[:2], dtype=bool)
    new_keep, rebate = detect_rebate(grid, keep)
    assert rebate.detected
    assert not new_keep[:30].any()
    # The ceiling compresses onto the scene's own thin end, not the strip's.
    bounds = analyze_bounds(grid, new_keep)
    assert bounds.ceils[0] == pytest.approx(-0.4, abs=0.05)


def test_sprocket_holes_are_excluded_along_with_the_base():
    grid = _scene_grid(200, 200)
    _add_strip(grid, {"rows": slice(0, 20), "cols": slice(0, 200)}, -0.05)
    # Sprocket holes: film-free, therefore *thinner* than base, contiguous
    # with it inside the strip.
    for start in range(10, 200, 30):
        _add_strip(grid, {"rows": slice(4, 12), "cols": slice(start, start + 12)}, 0.05)
    keep = np.ones(grid.shape[:2], dtype=bool)
    new_keep, rebate = detect_rebate(grid, keep)
    assert rebate.detected
    assert not new_keep[:20].any()
    # The ceiling lands on base rather than on the hole: the recorded
    # bounds are computed on the *excluded* keep, so the holes cannot set
    # them.
    bounds = analyze_bounds(grid, new_keep)
    assert bounds.ceils[0] == pytest.approx(-0.4, abs=0.05)


def test_clipped_rebate_is_excluded_but_records_no_base_density():
    grid = _scene_grid(200, 200)
    _add_strip(grid, {"rows": slice(0, 20), "cols": slice(0, 200)}, 0.0)
    keep = np.ones(grid.shape[:2], dtype=bool)
    new_keep, rebate = detect_rebate(grid, keep)
    assert rebate.detected
    assert rebate.clipped
    assert rebate.base_density is None
    assert not new_keep[:20].any()


def test_detector_is_deterministic():
    grid = _scene_grid(150, 150)
    _add_strip(grid, {"rows": slice(0, 15), "cols": slice(0, 150)}, -0.05)
    keep = np.ones(grid.shape[:2], dtype=bool)
    first_keep, first_rebate = detect_rebate(grid, keep)
    second_keep, second_rebate = detect_rebate(grid, keep)
    assert np.array_equal(first_keep, second_keep)
    assert first_rebate == second_rebate


def test_empty_keep_is_handled_cleanly():
    grid = _scene_grid(64, 64)
    keep = np.zeros(grid.shape[:2], dtype=bool)
    new_keep, rebate = detect_rebate(grid, keep)
    assert not rebate.detected
    assert not new_keep.any()


# --- the dense-border detector ------------------------------------------------


def test_dense_stripe_along_one_edge_is_detected_and_excluded():
    """The R1 failure: a featureless dense stripe along a border latched the
    floor percentile (P0.01 luma, P1 colour) and darkened the whole frame.
    The detector withholds it, and the bounds then match the same frame
    with the stripe cropped away."""
    grid = _scene_grid(200, 200)
    _add_strip(grid, {"rows": slice(0, 8), "cols": slice(0, 200)}, -2.6)
    keep = np.ones(grid.shape[:2], dtype=bool)
    new_keep, dense_border = withhold_dense_border(grid, keep)
    assert dense_border.detected
    assert not new_keep[:8].any()
    assert new_keep.sum() == 200 * 192

    bounds = analyze_bounds(grid, new_keep)
    cropped = _scene_grid(192, 200)
    cropped_bounds = analyze_bounds(cropped, np.ones((192, 200), dtype=bool))
    assert bounds.floors == pytest.approx(cropped_bounds.floors, abs=0.05)
    assert bounds.ceils == pytest.approx(cropped_bounds.ceils, abs=0.05)

    # And without the detector, the stripe owns the floor percentile: the
    # unguarded read latches the stripe's density.
    unguarded = analyze_bounds(grid, keep)
    assert unguarded.floors[0] < -2.4


def test_fading_dense_stripe_is_eaten_band_by_band():
    """Edge fog fades with distance from the edge: one pass withholds only
    its densest band, the next pass re-anchors behind it, and the residue —
    a gradient ending at the scene's own dense end, indistinguishable from
    scene content — is what the separation gate correctly spares. The
    latched floor error drops from ~0.6 D (unguarded) to ~0.15 D."""
    grid = _scene_grid(200, 200)
    fading = np.linspace(-2.6, -2.0, 24, dtype=np.float32)
    for row, value in enumerate(fading):
        _add_strip(
            grid, {"rows": slice(row, row + 1), "cols": slice(0, 200)}, float(value)
        )
    keep = np.ones(grid.shape[:2], dtype=bool)
    new_keep, dense_border = withhold_dense_border(grid, keep)
    assert dense_border.detected
    assert not new_keep[:16].any()

    bounds = analyze_bounds(grid, new_keep)
    cropped = _scene_grid(176, 200)
    cropped_bounds = analyze_bounds(cropped, np.ones((176, 200), dtype=bool))
    assert bounds.floors == pytest.approx(cropped_bounds.floors, abs=0.2)
    assert bounds.ceils == pytest.approx(cropped_bounds.ceils, abs=0.02)

    # The unguarded read latches the gradient's dense core.
    unguarded = analyze_bounds(grid, keep)
    assert unguarded.floors[0] < -2.5
    assert bounds.floors[0] > unguarded.floors[0]


def test_no_dense_stripe_nothing_fires():
    grid = _scene_grid(200, 200)
    keep = np.ones(grid.shape[:2], dtype=bool)
    new_keep, dense_border = withhold_dense_border(grid, keep)
    assert not dense_border.detected
    assert dense_border.mask_fraction == 0.0
    assert np.array_equal(new_keep, keep)


def test_scene_dense_end_touching_a_border_does_not_fire():
    """The false-positive guard: `_scene_grid`'s own dense end sits *at* the
    left border — thin, featureless-ish, denser than the bulk — but it is
    part of the scene's continuous distribution, so the separation gate
    withholds nothing."""
    grid = _scene_grid(200, 200)
    keep = np.ones(grid.shape[:2], dtype=bool)
    new_keep, dense_border = withhold_dense_border(grid, keep)
    assert not dense_border.detected
    assert np.array_equal(new_keep, keep)


def test_large_dense_border_region_does_not_fire():
    """Bounded damage: a candidate larger than the area cap is scene content
    (a night shot's black sky), not contamination, and is left alone."""
    grid = _scene_grid(200, 200)
    _add_strip(grid, {"rows": slice(0, 60), "cols": slice(0, 200)}, -2.6)
    keep = np.ones(grid.shape[:2], dtype=bool)
    new_keep, dense_border = withhold_dense_border(grid, keep)
    assert not dense_border.detected
    assert np.array_equal(new_keep, keep)


def test_dense_detector_is_deterministic_and_handles_empty_keep():
    grid = _scene_grid(150, 150)
    _add_strip(grid, {"rows": slice(0, 8), "cols": slice(0, 150)}, -2.6)
    keep = np.ones(grid.shape[:2], dtype=bool)
    first_keep, first_finding = withhold_dense_border(grid, keep)
    second_keep, second_finding = withhold_dense_border(grid, keep)
    assert np.array_equal(first_keep, second_keep)
    assert first_finding == second_finding

    empty = np.zeros((64, 64), dtype=bool)
    new_keep, finding = withhold_dense_border(_scene_grid(64, 64), empty)
    assert not finding.detected
    assert np.array_equal(new_keep, empty)


# --- the opaque-holder gate ---------------------------------------------------


# --- BLACK_POINT_REFINEMENT: the film-extent pass -----------------------------


def _carrier_grid(
    *,
    height: int = 400,
    width: int = 400,
    base_lo: float = -1.1,
    base_hi: float = -0.7,
    seed: int = 5,
) -> np.ndarray:
    """A film *luma* grid, uniform over [base_lo, base_hi] — flat per
    0.05-decade bin, so the film mode is large and the detector's gates
    behave predictably. Callers make it a colour grid with `_colour` (or
    slice `[..., :1]` for a mono grid)."""
    rng = np.random.default_rng(seed)
    return rng.uniform(base_lo, base_hi, (height, width)).astype(np.float32)


def _colour(luma: np.ndarray) -> np.ndarray:
    return np.stack([luma] * 3, axis=-1)


def _add_ramped_band(
    grid: np.ndarray,
    *,
    band_rows: int = 15,
    band_density: float = -3.0,
    dense_rows: int = 5,
    dense_end: float = -2.5,
    ramp_rows: int = 25,
    ramp_end: float = -1.1,
    seed: int = 5,
) -> None:
    """A carrier band plus the monotone ramp joining it to the film, along
    the grid's top edge. The ramp's cell counts *increase* toward the film
    (fewer rows per density bin in the dense half), so the valley — the
    emptiest bin between the lobes — lands in the ramp's dense half and the
    convergence loop always has ramp left over behind the mask."""
    rng = np.random.default_rng(seed)
    width = grid.shape[1]
    grid[:band_rows] = rng.normal(band_density, 0.02, (band_rows, width)).astype(
        np.float32
    )
    dense = np.linspace(band_density, dense_end, dense_rows, dtype=np.float32)
    grid[band_rows : band_rows + dense_rows] = dense[:, None] + rng.normal(
        0, 0.02, (dense_rows, width)
    ).astype(np.float32)
    thin = np.linspace(dense_end, ramp_end, ramp_rows, dtype=np.float32)
    start = band_rows + dense_rows
    grid[start : start + ramp_rows] = thin[:, None] + rng.normal(
        0, 0.02, (ramp_rows, width)
    ).astype(np.float32)


def test_film_extent_band_with_ramp_is_located_and_inset():
    """E-1/E-2: a carrier band with its ramp along one edge. The valley
    lands between the lobes; the mask covers the band and the ramp cells
    below it; the per-edge insets name that edge; and the convergence loop
    pushes the inset past the mask-derived value, eating the ramp the mask
    could not see, until the floor reads the film alone."""
    luma = _carrier_grid()
    _add_ramped_band(luma)
    grid = _colour(luma)
    keep = np.ones(grid.shape[:2], dtype=bool)

    lum = nz.luma_of_log(grid)
    valley = nz._find_valley(lum, keep)
    assert valley is not None
    # Between the lobes: denser than the film's thin content, thinner than
    # the carrier band.
    assert -3.0 < valley < -1.1

    new_keep, extent = nz.withhold_non_film(grid, keep)
    assert extent.detected
    assert extent.valley == pytest.approx(valley, abs=1e-6)
    assert extent.insets[0] > nz.FILM_EXTENT_MARGIN_CELLS
    assert extent.convergence_steps > 0
    # The ramp (and band) run to grid row 44; the inset rect must clear it.
    assert not new_keep[:45].any()
    # The floor after the pass reads the film's own dense end.
    rect = nz._inset_rect(keep, extent.insets)
    assert np.percentile(lum[rect], nz.BASE_LUMA_CLIP) == pytest.approx(-1.1, abs=0.05)


def test_film_extent_no_op_on_a_unimodal_grid():
    """The no-op path is the important one. A grid with no carrier —
    a plain unimodal dense tail — must return `keep` unchanged, with
    `detected=False` and zero insets."""
    grid = _colour(_carrier_grid())
    keep = np.ones(grid.shape[:2], dtype=bool)
    new_keep, extent = nz.withhold_non_film(grid, keep)
    assert not extent.detected
    assert extent.valley is None
    assert extent.insets == (0, 0, 0, 0)
    assert extent.region_fraction == 1.0
    assert extent.convergence_steps == 0
    # Contents identical (equality of contents matters here, not
    # identity -- the no-op returns the input array, as the detectors
    # beside it do).
    assert np.array_equal(new_keep, keep)


def test_film_extent_interior_dark_object_is_not_withheld():
    """The gate that keeps the pass off scene content: a dense object in
    the frame's interior at carrier density forms a lobe and survives the
    histogram, but no component of it touches the region border, so
    nothing is withheld."""
    luma = _carrier_grid()
    rng = np.random.default_rng(9)
    luma[190:230, 190:230] = rng.normal(-3.4, 0.15, (40, 40)).astype(np.float32)
    grid = _colour(luma)
    keep = np.ones(grid.shape[:2], dtype=bool)
    new_keep, extent = nz.withhold_non_film(grid, keep)
    # The valley statistic genuinely fires — it is the border gate that
    # refuses the mask.
    assert nz._find_valley(nz.luma_of_log(grid), keep) is not None
    assert not extent.detected
    assert extent.insets == (0, 0, 0, 0)
    assert np.array_equal(new_keep, keep)


def test_film_extent_lobe_below_the_fraction_gate_is_not_detected():
    """A contaminant too small to reach the floor percentile cannot move
    it, and is not worth a rect: below FILM_EXTENT_MIN_LOBE_FRACTION the
    detector declines."""
    luma = _carrier_grid()
    luma[:8, :8] = -3.3  # 64 cells on a 160k-cell region: below 0.0005
    grid = _colour(luma)
    keep = np.ones(grid.shape[:2], dtype=bool)
    new_keep, extent = nz.withhold_non_film(grid, keep)
    assert not extent.detected
    assert np.array_equal(new_keep, keep)


def test_film_extent_ramp_cut_by_the_region_is_still_found_by_the_probe():
    """The convergence loop's whole justification: a ramp whose core is
    outside `keep` seeds no component, so that edge's mask-derived inset
    is 0 — and the
    convergence probe, which walks all four edges, finds it anyway."""
    luma = _carrier_grid(height=400, width=500)
    _add_ramped_band(luma)  # top edge: fires the detector, provides seeds
    # A left-edge ramp whose core (cols 0..3, denser) sits outside keep and
    # whose in-keep cells (cols 4..24) sit above the valley.
    left = np.linspace(-2.4, -1.05, 25, dtype=np.float32)
    luma[:, :25] = left[None, :] + np.random.default_rng(6).normal(
        0, 0.01, (400, 25)
    ).astype(np.float32)
    grid = _colour(luma)
    keep = np.zeros(grid.shape[:2], dtype=bool)
    keep[:, 4:] = True

    new_keep, extent = nz.withhold_non_film(grid, keep)
    assert extent.detected
    assert extent.convergence_steps > 0
    # The top edge also has mask cells (the band); the left edge's inset
    # came from the probe, not the mask — it exceeds the margin-only value
    # the mask left it.
    assert extent.insets[0] > nz.FILM_EXTENT_MARGIN_CELLS
    assert extent.insets[2] > nz.FILM_EXTENT_MARGIN_CELLS
    assert not new_keep[:, :25].any()


def test_film_extent_clean_edges_converge_without_moving():
    """A detected band over otherwise clean film: the loop probes all four
    edges and exits having moved only what the ramp required — here,
    nothing beyond the mask — with convergence_steps recording the travel."""
    luma = _carrier_grid()
    # Band with no ramp behind it: the mask covers it all, the probe has
    # nothing to eat, and steps stay 0. (Jittered, so the seed threshold
    # below the valley still reaches the band's own cells.)
    rng = np.random.default_rng(7)
    luma[:15] = rng.normal(-3.2, 0.02, (15, luma.shape[1])).astype(np.float32)
    grid = _colour(luma)
    keep = np.ones(grid.shape[:2], dtype=bool)
    new_keep, extent = nz.withhold_non_film(grid, keep)
    assert extent.detected
    assert extent.convergence_steps == 0
    assert extent.insets[0] == 15 + nz.FILM_EXTENT_MARGIN_CELLS
    assert not new_keep[:15].any()


def test_film_extent_max_steps_is_honoured_on_an_adversarial_gradient():
    """A monotone gradient rising toward the withheld edge moves the floor
    at every step; the loop must stop at FILM_EXTENT_MAX_STEPS regardless,
    insets capped at mask + margin + MAX_STEPS * step."""
    rng = np.random.default_rng(5)
    height = width = 400
    luma = np.empty((height, width), dtype=np.float32)
    film = np.linspace(-1.2, -0.6, height - 15, dtype=np.float32)
    luma[15:] = film[:, None] + rng.normal(0, 0.01, (height - 15, width)).astype(
        np.float32
    )
    luma[:15] = rng.normal(-3.0, 0.02, (15, width)).astype(np.float32)
    grid = _colour(luma)
    keep = np.ones(grid.shape[:2], dtype=bool)

    _new_keep, extent = nz.withhold_non_film(grid, keep)
    assert extent.detected
    assert extent.convergence_steps == nz.FILM_EXTENT_MAX_STEPS
    assert extent.insets[0] == 15 + nz.FILM_EXTENT_MARGIN_CELLS + (
        nz.FILM_EXTENT_MAX_STEPS * nz.FILM_EXTENT_CONVERGENCE_STEP_CELLS
    )


def test_film_extent_region_below_the_fraction_gate_still_applies():
    """A rect that keeps less than
    FILM_EXTENT_MIN_REGION_FRACTION of the region is not refused — a region
    that is more than half non-film has a floor that is certainly wrong —
    it applies and records the fraction. The warning is the stitch stage's."""
    rng = np.random.default_rng(5)
    height = width = 200
    luma = rng.uniform(-0.95, -0.85, (height, width)).astype(np.float32)
    # Carrier on two edges, each band as deep as the band-shape gate
    # allows: an L, shallow by nearest-edge depth.
    depth = nz.FILM_EXTENT_MAX_BAND_DEPTH_CELLS - 4
    luma[:depth] = rng.normal(-3.0, 0.15, (depth, width)).astype(np.float32)
    luma[:, :depth] = rng.normal(-3.0, 0.15, (height, depth)).astype(np.float32)
    grid = _colour(luma)
    keep = np.ones(grid.shape[:2], dtype=bool)

    new_keep, extent = nz.withhold_non_film(grid, keep)
    assert extent.detected
    assert extent.region_fraction < nz.FILM_EXTENT_MIN_REGION_FRACTION
    assert new_keep.any()


def test_film_extent_deep_scene_lobe_is_not_a_carrier():
    """The band-shape gate (Dec 6 roll, 20261206-222433): a sky -- the
    densest content on the negative -- meets the bottom edge and forms a
    second dense mode, and specular rail lines of the same density run off
    the top edge. Both touch the border and seed components, but they
    reach far deeper than any carrier band, so the lobe is scene content
    and the pass is a no-op, instead of insetting the region to nothing."""
    rng = np.random.default_rng(11)
    luma = _carrier_grid(height=600, width=600)
    # The sky: a ragged dense region along the bottom edge, ~100 rows deep.
    sky_top = (500 + 30 * np.sin(np.linspace(0, 6, 600))).astype(int)
    for col, top in enumerate(sky_top):
        luma[top:, col] = rng.normal(-2.0, 0.05, 600 - top)
    # Two thin rail lines from the top edge reaching ~180 rows in.
    for start in (150, 170):
        for row in range(180):
            luma[row, start + row // 3 : start + row // 3 + 2] = -2.0
    grid = _colour(luma)
    keep = np.ones(grid.shape[:2], dtype=bool)

    assert nz._find_valley(nz.luma_of_log(grid), keep) is not None
    new_keep, extent = nz.withhold_non_film(grid, keep)
    assert not extent.detected
    assert extent.insets == (0, 0, 0, 0)
    assert np.array_equal(new_keep, keep)


def test_film_extent_band_at_the_depth_limit_is_still_a_carrier():
    """The gate's boundary: a band exactly FILM_EXTENT_MAX_BAND_DEPTH_CELLS
    deep is still a carrier, and one cell deeper is not."""
    rng = np.random.default_rng(7)
    for extra, detected in ((0, True), (1, False)):
        # Tall enough that the film, not the band, is the histogram mode.
        luma = _carrier_grid(height=1000)
        # Cells 0..depth from the edge, so the deepest is `depth` away.
        rows = nz.FILM_EXTENT_MAX_BAND_DEPTH_CELLS + extra + 1
        luma[:rows] = rng.normal(-3.2, 0.02, (rows, luma.shape[1])).astype(np.float32)
        grid = _colour(luma)
        keep = np.ones(grid.shape[:2], dtype=bool)
        _new_keep, extent = nz.withhold_non_film(grid, keep)
        assert extent.detected is detected


def test_component_depth_is_nearest_edge():
    """An L along two edges is as deep as its thickness, not its length."""
    component = np.zeros((100, 100), dtype=bool)
    component[:10, :] = True
    component[:, :10] = True
    assert nz._component_depth(component, (0, 99, 0, 99)) == 9
    blob = np.zeros((100, 100), dtype=bool)
    blob[40:60, 0:50] = True  # touches the left edge, 49 cells in
    assert nz._component_depth(blob, (0, 99, 0, 99)) == 49


def test_film_extent_region_below_viability_raises():
    """And when the applied rect would leave fewer than
    NEUTRAL_MIN_PIXELS cells to meter, the pass fails loud rather than
    metering nothing, naming the region rather than the meters."""
    rng = np.random.default_rng(5)
    height = width = 40
    luma = rng.uniform(-0.86, -0.84, (height, width)).astype(np.float32)
    luma[:35] = rng.normal(-3.0, 0.4, (35, width)).astype(np.float32)
    grid = _colour(luma)
    keep = np.ones(grid.shape[:2], dtype=bool)

    with pytest.raises(NormalizationError, match="film-extent inset"):
        nz.withhold_non_film(grid, keep)


def test_film_extent_empty_keep_is_handled_cleanly():
    grid = _colour(_carrier_grid(height=64, width=64))
    keep = np.zeros(grid.shape[:2], dtype=bool)
    new_keep, extent = nz.withhold_non_film(grid, keep)
    assert not extent.detected
    assert not new_keep.any()


def test_rebate_insets_agreement_records_the_cross_check():
    """None when no rebate component was detected on any inset edge;
    otherwise whether every such component lies inboard of the inset."""
    keep = np.ones((100, 100), dtype=bool)
    rebate = np.zeros((100, 100), dtype=bool)
    rebate[:5, :] = True  # hugging the top edge, depth 5
    deep = np.zeros((100, 100), dtype=bool)
    deep[10:15, :] = True  # starting exactly at the inset line, depth 10

    # No insets: nothing to agree with.
    assert nz.rebate_insets_agreement(rebate, keep, (0, 0, 0, 0)) is None
    # No rebate: nothing to check.
    assert (
        nz.rebate_insets_agreement(np.zeros_like(rebate), keep, (10, 0, 0, 0)) is None
    )
    # Rebate inside the inset band: the inset ate rebate material --
    # disagrees.
    assert nz.rebate_insets_agreement(rebate, keep, (10, 0, 0, 0)) is False
    # Rebate starting exactly at the inset line: agrees.
    assert nz.rebate_insets_agreement(deep, keep, (10, 0, 0, 0)) is True
    # Rebate deeper than the inset line, reaching past it: the inset
    # stopped short of the rebate's outer edge -- disagrees.
    assert nz.rebate_insets_agreement(rebate, keep, (3, 0, 0, 0)) is False
    # A component on a non-inset edge (and reaching no inset edge) is not
    # checked.
    right = np.zeros((100, 100), dtype=bool)
    right[40:60, 95:] = True
    assert nz.rebate_insets_agreement(right, keep, (10, 0, 0, 0)) is None


def test_film_extent_on_a_mono_collapsed_grid():
    """One channel, `luma_of_log` returns it unchanged — the pass reads
    `shape[-1]`-agnostic luma like its neighbours."""
    luma = _carrier_grid().copy()
    # Jittered, so the seed threshold below the valley still reaches the
    # band's own cells.
    luma[:15] = (
        np.random.default_rng(7)
        .normal(-3.2, 0.02, (15, luma.shape[1]))
        .astype(np.float32)
    )
    grid = luma[..., np.newaxis]
    keep = np.ones(grid.shape[:2], dtype=bool)
    new_keep, extent = nz.withhold_non_film(grid, keep)
    assert extent.detected
    assert not new_keep[:15].any()


# --- the opaque-holder gate ---------------------------------------------------


def test_opaque_holder_block_is_withheld_whatever_its_shape():
    """The failure the gate exists for: a section of completely opaque
    negative holder in the analysis region. It clamps to -6.0, which is
    three-and-a-half decades past the scene's own dense end, and the floor
    percentile is pinned there. It is also a *block*, not a stripe, so the
    dense-border detector's shape gates cannot touch it."""
    grid = _scene_grid(200, 200)
    _add_strip(grid, {"rows": slice(0, 40), "cols": slice(0, 60)}, -6.0)
    keep = np.ones(grid.shape[:2], dtype=bool)

    # The dense-border detector is powerless here: the block is too large
    # and too square for its area and thinness gates.
    dense_keep, dense_border = withhold_dense_border(grid, keep)
    assert not dense_border.detected
    assert np.array_equal(dense_keep, keep)

    new_keep, opaque = withhold_opaque(grid, keep)
    assert opaque.detected
    assert not new_keep[:40, :60].any()
    assert opaque.threshold == pytest.approx(-0.4 - 3.2, abs=0.05)

    # The contract: bounds after the withhold match the frame that never
    # had the holder in it.
    bounds = analyze_bounds(grid, new_keep)
    clean = _scene_grid(200, 200)
    clean_bounds = analyze_bounds(clean, keep)
    assert bounds.floors == pytest.approx(clean_bounds.floors, abs=0.05)
    assert bounds.ceils == pytest.approx(clean_bounds.ceils, abs=0.05)

    # And unguarded, the holder owns the floor outright.
    unguarded = analyze_bounds(grid, keep)
    assert unguarded.floors[0] < -5.0


def test_one_cell_sliver_of_holder_still_pins_the_unguarded_floor():
    """`BASE_LUMA_CLIP` is 0.01 percent, so the sliver does not have to be
    big to own the floor -- one cell along a 200-cell edge is 0.5 percent of
    the region, fifty times what it takes."""
    grid = _scene_grid(200, 200)
    _add_strip(grid, {"rows": slice(0, 1), "cols": slice(0, 200)}, -6.0)
    keep = np.ones(grid.shape[:2], dtype=bool)
    assert analyze_bounds(grid, keep).floors[0] < -5.0

    new_keep, opaque = withhold_opaque(grid, keep)
    assert opaque.detected
    assert analyze_bounds(grid, new_keep).floors[0] > -2.5


def test_opaque_gate_unblinds_the_dense_border_detector():
    """The second-order damage: `DENSE_BORDER_ANCHOR_PERCENTILE` (P0.1)
    lands inside the holder, so the 0.2-wide candidate band covers holder
    only and the edge fog the mirror exists to catch sits three decades
    outside it. With the holder gone first, the stripe is found again."""
    grid = _scene_grid(200, 200)
    _add_strip(grid, {"rows": slice(0, 8), "cols": slice(0, 200)}, -2.6)
    _add_strip(grid, {"rows": slice(100, 140), "cols": slice(0, 30)}, -6.0)
    keep = np.ones(grid.shape[:2], dtype=bool)

    # Holder present, gate not run: the stripe is invisible to the mirror.
    blinded_keep, blinded = withhold_dense_border(grid, keep)
    assert not blinded.detected
    assert np.array_equal(blinded_keep, keep)

    # Gate first, then the mirror: the stripe is withheld as it was before
    # the holder ever entered the region.
    opaque_keep, opaque = withhold_opaque(grid, keep)
    assert opaque.detected
    final_keep, dense_border = withhold_dense_border(grid, opaque_keep)
    assert dense_border.detected
    assert not final_keep[:8].any()


def test_dilation_removes_the_straddling_edge_cells():
    """A block median straddling the holder boundary is a median over both
    populations, so it lands between them -- above the gate, and
    contaminated. One cell of dilation takes it with the holder."""
    grid = _scene_grid(200, 200)
    _add_strip(grid, {"rows": slice(0, 20), "cols": slice(0, 200)}, -6.0)
    # The straddler: one row of half-holder, half-film medians.
    _add_strip(grid, {"rows": slice(20, 21), "cols": slice(0, 200)}, -3.2)
    keep = np.ones(grid.shape[:2], dtype=bool)
    new_keep, opaque = withhold_opaque(grid, keep)
    assert opaque.detected
    # -3.2 sits above the -3.6 threshold, so only dilation reaches it.
    assert not new_keep[20].any()
    assert new_keep[21].all()


def test_deep_film_density_is_not_withheld():
    """The gate must not reach real film. A negative whose dense end runs
    2.6 decades below base -- denser than colour negative Dmax, in
    black-and-white territory -- keeps every cell."""
    grid = _scene_grid(200, 200, base=-0.4, dense=-3.0)
    keep = np.ones(grid.shape[:2], dtype=bool)
    new_keep, opaque = withhold_opaque(grid, keep)
    assert not opaque.detected
    assert opaque.mask_fraction == 0.0
    assert opaque.threshold is None
    assert np.array_equal(new_keep, keep)


def test_opaque_gate_is_deterministic_and_handles_empty_keep():
    grid = _scene_grid(150, 150)
    _add_strip(grid, {"rows": slice(0, 20), "cols": slice(0, 40)}, -6.0)
    keep = np.ones(grid.shape[:2], dtype=bool)
    first_keep, first_finding = withhold_opaque(grid, keep)
    second_keep, second_finding = withhold_opaque(grid, keep)
    assert np.array_equal(first_keep, second_keep)
    assert first_finding == second_finding

    empty = np.zeros((64, 64), dtype=bool)
    new_keep, finding = withhold_opaque(_scene_grid(64, 64), empty)
    assert not finding.detected
    assert np.array_equal(new_keep, empty)


def test_wholly_opaque_region_raises_rather_than_metering_the_holder():
    """A rect entirely on the holder is a layout failure, and the relative
    gate structurally cannot see it: the anchor *is* the holder, so nothing
    is decades below anything. `OPAQUE_MIN_ANCHOR_ABOVE_CLAMP` is the
    absolute check that catches it, and it names the layout rather than
    leaving `analyze_bounds` to report a degenerate channel."""
    grid = np.full((100, 100, 3), -6.0, dtype=np.float32)
    keep = np.ones((100, 100), dtype=bool)
    with pytest.raises(NormalizationError, match="holds no film"):
        withhold_opaque(grid, keep)

    # Left to fall through, the case does fail -- just not informatively.
    with pytest.raises(NormalizationError, match="degenerate"):
        analyze_bounds(grid, keep)


def test_underexposed_scan_is_not_mistaken_for_a_holder_rect():
    """The absolute check's margin: a badly underexposed scan whose base
    sits a decade and a half down is still film, and still metered."""
    grid = _scene_grid(200, 200, base=-1.5, dense=-3.5)
    keep = np.ones(grid.shape[:2], dtype=bool)
    new_keep, opaque = withhold_opaque(grid, keep)
    assert not opaque.detected
    assert np.array_equal(new_keep, keep)


def test_mono_collapsed_grid_is_gated_the_same():
    """One channel, and `luma_of_log` returns it unchanged. The gate reads
    `shape[-1]`-agnostic luma like its neighbours."""
    grid = _scene_grid(200, 200)[..., :1]
    grid[0:30, 0:50, 0] = -6.0
    keep = np.ones(grid.shape[:2], dtype=bool)
    new_keep, opaque = withhold_opaque(grid, keep)
    assert opaque.detected
    assert not new_keep[:30, :50].any()


# --- the clamp ------------------------------------------------------------------


def _population(
    floor_mean: float = -1.5,
    ceil_mean: float = -0.4,
    count: int = 4,
    spread: float = 0.05,
) -> list[Bounds]:
    return [
        Bounds(
            floors=tuple(floor_mean + (i - count / 2) * spread for _ in range(3)),
            ceils=tuple(ceil_mean + (i % 2) * spread for _ in range(3)),
        )
        for i in range(count)
    ]


def test_clamp_pulls_the_fill_outlier_back_to_the_population():
    """The neg-08 safety net: floors at -6.0 are pulled to the population's
    window — `max(CLAMP_K_MAD * MAD, CLAMP_MIN_WINDOW)` around the median."""
    references = _population()
    outlier = Bounds(
        floors=(-6.0, -6.0, -6.0),
        ceils=(-0.4, -0.4, -0.4),
    )
    clamped, did = clamp_bounds(outlier, references)
    assert did
    median_floor = float(np.median([b.floors[0] for b in references]))
    assert clamped.floors[0] == pytest.approx(median_floor - nz.CLAMP_MIN_WINDOW)
    # The thin end was fine and stays exactly where the frame measured it.
    assert clamped.ceils == pytest.approx(outlier.ceils, abs=1e-9)


def test_clamp_spares_frames_within_the_window():
    references = _population(floor_mean=-1.5, spread=0.1)
    # One stop denser than the median: legitimate per-frame exposure
    # variation, inside the clamp window, must survive untouched.
    legit = Bounds(floors=(-1.9, -1.9, -1.9), ceils=(-0.4, -0.4, -0.4))
    clamped, did = clamp_bounds(legit, references)
    assert not did
    assert clamped == legit


def test_clamp_needs_a_population():
    outlier = Bounds(floors=(-6.0, -6.0, -6.0), ceils=(-0.4, -0.4, -0.4))
    clamped, did = clamp_bounds(outlier, _population(count=nz.CLAMP_MIN_SAMPLES - 1))
    assert not did
    assert clamped == outlier


def test_clamp_that_would_degenerate_a_channel_is_discarded():
    """A safety net must never make things worse: a clamp that would leave a
    channel with ceil <= floor returns the frame's own bounds."""
    references = _population(floor_mean=-1.0, ceil_mean=-0.9, spread=0.0)
    nonsense = Bounds(floors=(-1.2, -1.2, -1.2), ceils=(-2.0, -2.0, -2.0))
    clamped, did = clamp_bounds(nonsense, references)
    assert not did
    assert clamped == nonsense


# --- the resolution region ----------------------------------------------------


def test_resolve_analysis_region_prefers_crop_roi_over_valid_rect():
    keep = resolve_analysis_region((10, 10), (0, 0, 10, 10), crop_roi=(2, 2, 4, 4))
    assert keep.sum() == 16
    assert not keep[:2].any()
    assert keep[2:6, 2:6].all()


def test_resolve_analysis_region_with_no_rect_is_the_whole_grid():
    keep = resolve_analysis_region((6, 8), None)
    assert keep.shape == (6, 8)
    assert keep.all()


def test_resolve_analysis_region_clamps_and_falls_back_on_degenerate_rects():
    clamped = resolve_analysis_region((10, 10), (8, 8, 50, 50))
    assert clamped.sum() == 4
    degenerate = resolve_analysis_region((10, 10), (5, 5, 0, 0))
    assert degenerate.all()


# --- normalize_params ------------------------------------------------------------


def test_build_params_carries_every_constant_and_the_format_version():
    params = build_params()
    # The neutral-residual meter's constants join build_params() because
    # the residual the auto solve reads is recorded per negative against
    # them.
    assert params["format_version"] == 5
    assert params["analysis_block_px"] == ANALYSIS_BLOCK_PX
    assert params["analysis_passthrough_px"] == nz.ANALYSIS_PASSTHROUGH_PX
    assert params["base_luma_clip"] == nz.BASE_LUMA_CLIP
    assert params["base_color_clip"] == nz.BASE_COLOR_CLIP
    assert params["normalized_headroom_low"] == NORMALIZED_HEADROOM_LOW
    assert params["normalized_headroom_high"] == NORMALIZED_HEADROOM_HIGH
    assert params["normalized_fill"] == 1.0 + NORMALIZED_HEADROOM_HIGH
    assert params["scan_clip_level"] == nz.SCAN_CLIP_LEVEL
    assert params["scan_clip_warn"] == nz.SCAN_CLIP_WARN
    assert params["dense_border_anchor_percentile"] == nz.DENSE_BORDER_ANCHOR_PERCENTILE
    assert params["dense_border_tolerance"] == nz.DENSE_BORDER_TOLERANCE
    assert params["dense_border_min_area_cells"] == nz.DENSE_BORDER_MIN_AREA_CELLS
    assert params["dense_border_min_area_fraction"] == nz.DENSE_BORDER_MIN_AREA_FRACTION
    assert params["dense_border_max_width_cells"] == nz.DENSE_BORDER_MAX_WIDTH_CELLS
    # Retired with the pinned cell: both scaled with the canvas.
    assert "dense_border_max_area_fraction" not in params
    assert "dense_border_max_bbox_fraction" not in params
    assert "analysis_grid" not in params
    assert params["dense_border_min_separation"] == nz.DENSE_BORDER_MIN_SEPARATION
    assert (
        params["dense_border_outside_percentile"] == nz.DENSE_BORDER_OUTSIDE_PERCENTILE
    )
    assert params["dense_border_max_passes"] == nz.DENSE_BORDER_MAX_PASSES
    assert params["clamp_min_samples"] == nz.CLAMP_MIN_SAMPLES
    assert params["clamp_k_mad"] == nz.CLAMP_K_MAD
    assert params["clamp_min_window"] == nz.CLAMP_MIN_WINDOW
    # The three detector families that shape published output join
    # build_params() with the v5 bump.
    assert params["rebate_anchor_percentile"] == nz.REBATE_ANCHOR_PERCENTILE
    assert params["rebate_density_tolerance"] == nz.REBATE_DENSITY_TOLERANCE
    assert params["rebate_min_area_cells"] == nz.REBATE_MIN_AREA_CELLS
    assert params["rebate_min_area_fraction"] == nz.REBATE_MIN_AREA_FRACTION
    assert params["rebate_max_spread"] == nz.REBATE_MAX_SPREAD
    assert params["rebate_min_separation"] == nz.REBATE_MIN_SEPARATION
    assert params["opaque_max_density_below_base"] == nz.OPAQUE_MAX_DENSITY_BELOW_BASE
    assert params["opaque_dilate_cells"] == nz.OPAQUE_DILATE_CELLS
    assert params["opaque_clamp_density"] == nz.OPAQUE_CLAMP_DENSITY
    assert params["opaque_min_anchor_above_clamp"] == nz.OPAQUE_MIN_ANCHOR_ABOVE_CLAMP
    assert params["film_extent_histogram_bin"] == nz.FILM_EXTENT_HISTOGRAM_BIN
    assert params["film_extent_valley_drop"] == nz.FILM_EXTENT_VALLEY_DROP
    assert params["film_extent_lobe_rise"] == nz.FILM_EXTENT_LOBE_RISE
    assert params["film_extent_min_lobe_fraction"] == nz.FILM_EXTENT_MIN_LOBE_FRACTION
    assert params["film_extent_seed_offset"] == nz.FILM_EXTENT_SEED_OFFSET
    assert params["film_extent_margin_cells"] == nz.FILM_EXTENT_MARGIN_CELLS
    assert (
        params["film_extent_convergence_step_cells"]
        == nz.FILM_EXTENT_CONVERGENCE_STEP_CELLS
    )
    assert params["film_extent_convergence_delta"] == nz.FILM_EXTENT_CONVERGENCE_DELTA
    assert params["film_extent_max_steps"] == nz.FILM_EXTENT_MAX_STEPS
    assert (
        params["film_extent_max_band_depth_cells"]
        == nz.FILM_EXTENT_MAX_BAND_DEPTH_CELLS
    )
    assert (
        params["film_extent_min_region_fraction"] == nz.FILM_EXTENT_MIN_REGION_FRACTION
    )
    # JSON-serialisable, since it folds into processing_params.
    import json

    assert json.loads(json.dumps(params)) == params

    # The merge weights shape published output on mono rolls, so they are
    # roll invariants.
    assert params["mono_merge_weights"] == list(nz.MONO_MERGE_WEIGHTS)

    # The two meters' record.
    assert params["neutral_residual_p_norm"] == nz.NEUTRAL_RESIDUAL_P_NORM
    assert params["neutral_residual_min_cells"] == nz.NEUTRAL_RESIDUAL_MIN_CELLS
    assert params["highlight_neutral_source"] == "same_pixel_color_refs"


# --- the forward shim -------------------------------------------------------------


def test_upgrade_normalize_params_injects_missing_v1_keys():
    """A stored v1 block is upgraded in memory: stored values are kept,
    missing keys get the current defaults, and the version reads v2."""
    v1 = {"format_version": 1, "analysis_grid": 512, "base_luma_clip": 0.02}
    upgraded = nz.upgrade_normalize_params(v1)
    assert upgraded["format_version"] == nz.NORMALIZE_FORMAT_VERSION
    assert upgraded["base_luma_clip"] == 0.02
    # `analysis_grid` is the one stored value that is *not* kept: it names
    # a rule the pinned cell retired, so it is dropped rather than carried
    # forward under a meaning it no longer has.
    assert "analysis_grid" not in upgraded
    assert upgraded["base_color_clip"] == nz.BASE_COLOR_CLIP
    assert upgraded["normalized_fill"] == nz.NORMALIZED_FILL
    assert v1["format_version"] == 1  # the stored block is never mutated


def test_upgrade_normalize_params_leaves_v2_blocks_alone():
    block = build_params()
    assert nz.upgrade_normalize_params(block) == block
    assert nz.upgrade_normalize_params(nz.upgrade_normalize_params(block)) == block


def test_upgrade_normalize_params_covers_keys_added_later(monkeypatch):
    """The forward property this shim is meant to have: a key a later
    step adds to build_params() is absorbed by the same shim, with no
    second migration. Proved by faking such a key."""
    v1 = {"format_version": 1, "analysis_grid": 1024}
    monkeypatch.setattr(
        nz, "build_params", lambda: {**build_params(), "future_threshold": 1.5}
    )
    upgraded = nz.upgrade_normalize_params(v1)
    assert upgraded["future_threshold"] == 1.5
    assert upgraded["format_version"] == nz.NORMALIZE_FORMAT_VERSION


def test_upgrade_normalize_params_retires_the_canvas_scaled_keys():
    """A v3 block carries three keys the pinned cell retired, two of them
    with values `setdefault` could never overwrite. They must be dropped by
    name, or every pre-v4 roll fails the exact-dict invariant comparison."""
    v3 = {
        **build_params(),
        "format_version": 3,
        "analysis_grid": 1024,
        "dense_border_max_area_fraction": 0.05,
        "dense_border_max_bbox_fraction": 0.05,
    }
    del v3["analysis_block_px"]
    del v3["analysis_passthrough_px"]
    del v3["dense_border_min_area_cells"]
    del v3["dense_border_max_width_cells"]

    assert nz.upgrade_normalize_params(v3) == build_params()


def test_upgrade_normalize_params_also_covers_a_v2_block_missing_a_later_key(
    monkeypatch,
):
    """The real gap this shim must close: a roll stitched between a
    format_version-2 bump and a later step adding a new
    build_params() key already carries `format_version: 2` — it is not a
    v1 block — but its stored `normalize` block still lacks that key.
    Gating the shim on `format_version == 1` alone would leave such a roll
    unable to compare equal to a fresh build; the shim must upgrade any
    block missing a key, regardless of its own declared version."""
    v2_before_the_new_key = {**build_params(), "format_version": 2}
    monkeypatch.setattr(
        nz, "build_params", lambda: {**build_params(), "future_threshold": 1.5}
    )
    upgraded = nz.upgrade_normalize_params(v2_before_the_new_key)
    assert upgraded["future_threshold"] == 1.5
    assert upgraded["format_version"] == nz.NORMALIZE_FORMAT_VERSION


def test_v1_roll_invariant_survives_the_v2_build():
    """The integration property this shim exists for: a roll whose stored
    `normalize` block is v1 does not raise ROLL_INVARIANT_MISMATCH against
    a v2 candidate, through the real comparison in `roll_manifest`."""
    from negative_space.roll_manifest import (
        RollInvariants,
        RollManifest,
        RunRecord,
        check_roll_invariants,
    )

    manifest = RollManifest(
        negative_space_version="0.3.0",
        roll_id="8f14e45f-ea2e-4b3f-9c1d-2b7a6c5d4e3f",
        roll_name="Tri-X, Portland 1998",
        created_at="2026-08-02T00:00:00Z",
        updated_at="2026-08-02T00:00:00Z",
        processing_params={"normalize": {**build_params(), "format_version": 1}},
        icc_profile={"sha256": "a" * 64},
        published_icc_profile={"sha256": "a" * 64},
        runs=[
            RunRecord(
                run_id="run-1",
                short_id="aaaaaa",
                kind="stitch",
                status="complete",
                started_at="2026-08-02T00:00:00Z",
                convert_run_id="convert-1",
                input_folder=None,
                source_order=["_DSC4638.NEF"],
                work_dir="/tmp/work",
                finished_at="2026-08-02T00:10:00Z",
            )
        ],
    )
    candidate = RollInvariants(
        processing_params={"normalize": build_params()},
        icc_profile_sha256="a" * 64,
        published_icc_profile_sha256="a" * 64,
        stitch_params={},
    )
    check_roll_invariants(manifest, candidate)


def test_film_kind_is_a_plain_str_and_matches_published_profile_kind():
    """FilmKind must drop into `icc_profile.published_profile_kind`'s
    plain-string comparison unchanged."""
    from negative_space.icc_profile import ProfileKind, published_profile_kind

    assert published_profile_kind(nz.FilmKind.MONOCHROME) is ProfileKind.DENSITY_GREY
    assert published_profile_kind(nz.FilmKind.COLOUR) is ProfileKind.DENSITY
    assert nz.FilmKind.MONOCHROME == "monochrome"
    assert nz.FilmKind.COLOUR == "colour"


# --- the mono collapse -----------------------------------------------------------


def _mono_plane(side: int = 128, seed: int = 0) -> np.ndarray:
    """One log-density plane, in linear light: a smooth ramp plus noise."""
    rng = np.random.default_rng(seed)
    ys, xs = np.mgrid[0:side, 0:side]
    plane_log = (
        -1.5 + 0.8 * (xs + ys) / (2 * side) + 0.05 * rng.standard_normal((side, side))
    )
    return np.power(10.0, plane_log.astype(np.float32))


def test_collapse_to_mono_recovers_the_plane_up_to_a_constant_offset():
    """An image whose three channels are one plane under three
    different per-channel *offsets* (same silver density,
    different film-base/CFA level) collapses back to that plane, shifted
    by one constant everywhere — the weighted mean of the removed offsets,
    which step 3 adds back."""
    plane_linear = _mono_plane(seed=11)
    plane_log = np.log10(plane_linear).astype(np.float32)
    offsets = (0.05, -0.2, 0.3)
    img_log = np.stack([plane_log + o for o in offsets], axis=-1)
    covered = np.ones(img_log.shape[:2], dtype=bool)

    merged = nz.collapse_to_mono(img_log, covered)
    assert merged.shape == (*img_log.shape[:2], 1)

    residual = merged[..., 0] - plane_log
    assert float(np.ptp(residual)) < 1e-4  # constant everywhere
    expected_shift = sum(
        w * o for w, o in zip(nz.MONO_MERGE_WEIGHTS, offsets, strict=True)
    )
    assert float(np.median(residual)) == pytest.approx(expected_shift, abs=1e-4)


def test_collapse_to_mono_median_is_the_weighted_mean_of_input_medians():
    """The collapse's actual guarantee: the merged channel's median equals
    the weighted mean of the input channels' medians — not that the output
    brackets its inputs, which a weighted mean never does by construction.

    A shared plane under per-channel offsets, not independent per-channel
    noise: `median` is shift-invariant (`median(x + c) == median(x) + c`)
    but not additive over independent random variables in general, so
    proving this property needs channels whose only difference is a
    constant shift — exactly the collapse's own model of a silver
    negative."""
    plane_linear = _mono_plane(seed=13)
    plane_log = np.log10(plane_linear).astype(np.float32)
    offsets = (0.1, -0.15, 0.25)
    img_log = np.stack([plane_log + o for o in offsets], axis=-1)
    covered = np.ones(img_log.shape[:2], dtype=bool)

    merged = nz.collapse_to_mono(img_log, covered)

    input_medians = [float(np.median(img_log[..., ch])) for ch in range(3)]
    expected = sum(
        w * m for w, m in zip(nz.MONO_MERGE_WEIGHTS, input_medians, strict=True)
    )
    assert float(np.median(merged)) == pytest.approx(expected, abs=1e-4)


def test_collapse_to_mono_range_sits_inside_the_inputs_envelope():
    rng = np.random.default_rng(6)
    img_log = (-1.0 + 0.3 * rng.standard_normal((32, 32, 3))).astype(np.float32)
    covered = np.ones((32, 32), dtype=bool)

    merged = nz.collapse_to_mono(img_log, covered)

    assert float(merged.min()) >= float(img_log.min()) - 1e-5
    assert float(merged.max()) <= float(img_log.max()) + 1e-5


# --- golden values against NegPy (requires the reference implementation) -------


def test_golden_values_match_negpy():
    """Run both implementations on the same fixture array and assert
    agreement to 1e-5. The highest-value test in the plan — the port is
    subtle and NegPy is the reference. Runs with the rebate detector
    disabled, since NegPy has no equivalent."""
    negpy_normalization = pytest.importorskip("negpy.features.exposure.normalization")
    img = _ramp_scene(256, 256, -2.0, -0.2, (0.0, 0.1, -0.1))
    keep = np.ones(img.shape[:2], dtype=bool)
    bounds = analyze_bounds(img, keep)
    reference = negpy_normalization.analyze_log_exposure_bounds_from_log(
        img, keep, luma_clip=nz.BASE_LUMA_CLIP, color_clip=nz.BASE_COLOR_CLIP
    )
    assert bounds.floors == pytest.approx(reference.floors, abs=1e-5)
    assert bounds.ceils == pytest.approx(reference.ceils, abs=1e-5)


# --- one-channel plumbing ---------------------------------------------------------


def _ramp_scene_1ch(side: int = 64) -> np.ndarray:
    ys, xs = np.mgrid[0:side, 0:side]
    return (-2.5 + 1.8 * (xs + ys) / (2 * side)).astype(np.float32)[..., np.newaxis]


def test_luma_of_log_on_one_channel_is_the_channel_itself():
    img = _ramp_scene(8, 8, -2.0, -0.2, (0.0, 0.1, -0.1))
    img1 = img[..., 1:2]
    assert nz.luma_of_log(img1) == pytest.approx(img1[..., 0], abs=1e-6)


def test_analyze_bounds_on_one_channel_reduces_to_the_luma_percentile_pair():
    """The two-axis recombination degenerates on one
    channel — the colour deviation vanishes and the bounds are the luma
    percentile pair. The correct answer, reached by the generalised
    arithmetic, not a special case."""
    grid = _ramp_scene_1ch()
    keep = np.ones(grid.shape[:2], dtype=bool)
    bounds = analyze_bounds(grid, keep)
    assert len(bounds.floors) == 1
    assert len(bounds.ceils) == 1
    lum = nz.luma_of_log(grid).reshape(-1)
    luma_floor = float(np.percentile(lum, nz.BASE_LUMA_CLIP))
    luma_ceil = float(np.percentile(lum, 100.0 - nz.BASE_LUMA_CLIP))
    assert bounds.floors[0] == pytest.approx(luma_floor, abs=1e-5)
    assert bounds.ceils[0] == pytest.approx(luma_ceil, abs=1e-5)


def test_analyze_bounds_three_channel_unchanged_by_the_generalisation():
    """The percentile recombination generalised `sorted(...)[1]` to
    `np.median`; on three channels the two agree exactly, so the ported
    behaviour is untouched."""
    img = _ramp_scene(256, 256, -2.0, -0.2, (0.0, 0.1, -0.1))
    keep = np.ones(img.shape[:2], dtype=bool)
    bounds = analyze_bounds(img, keep)
    c_floors = [
        float(np.percentile(img.reshape(-1, 3)[:, ch], nz.BASE_COLOR_CLIP))
        for ch in range(3)
    ]
    c_ceils = [
        float(np.percentile(img.reshape(-1, 3)[:, ch], 100.0 - nz.BASE_COLOR_CLIP))
        for ch in range(3)
    ]
    mean_lf = float(np.percentile(nz.luma_of_log(img).reshape(-1), nz.BASE_LUMA_CLIP))
    mean_lc = float(
        np.percentile(nz.luma_of_log(img).reshape(-1), 100.0 - nz.BASE_LUMA_CLIP)
    )
    mean_cf = sorted(c_floors)[1]
    mean_cc = sorted(c_ceils)[1]
    assert bounds.floors == pytest.approx(
        tuple(mean_lf + (c_floors[ch] - mean_cf) for ch in range(3)), abs=1e-5
    )
    assert bounds.ceils == pytest.approx(
        tuple(mean_lc + (c_ceils[ch] - mean_cc) for ch in range(3)), abs=1e-5
    )


def test_measure_shadow_refs_and_extrema_on_one_channel():
    grid = _ramp_scene_1ch()
    keep = np.ones(grid.shape[:2], dtype=bool)
    refs = measure_shadow_refs(grid, keep)
    assert len(refs) == 1
    flat = np.linspace(0.0, 1.0, 8, dtype=np.float32).reshape(2, 2, 2)
    mins, maxs = observed_extrema(flat[..., np.newaxis])
    assert len(mins) == 1 and len(maxs) == 1
    assert mins[0] == pytest.approx(float(flat.min()), abs=1e-6)
    assert maxs[0] == pytest.approx(float(flat.max()), abs=1e-6)


def test_headroom_clip_fractions_on_one_channel():
    values = np.array([[[-0.2], [0.5], [1.2], [0.5]]], dtype=np.float32)
    highlights, shadows = headroom_clip_fractions(values)
    assert len(highlights) == 1 and len(shadows) == 1
    assert highlights[0] == pytest.approx(0.25, abs=1e-6)
    assert shadows[0] == pytest.approx(0.25, abs=1e-6)


def test_clamp_bounds_on_one_channel():
    references = [
        Bounds(floors=(-1.5,), ceils=(-0.4,)),
        Bounds(floors=(-1.5,), ceils=(-0.4,)),
        Bounds(floors=(-1.5,), ceils=(-0.4,)),
    ]
    outlier = Bounds(floors=(-6.0,), ceils=(-0.4,))
    clamped, did = clamp_bounds(outlier, references)
    assert did
    assert clamped.floors == pytest.approx((-1.5 - nz.CLAMP_MIN_WINDOW,), abs=1e-6)


def test_detect_rebate_base_density_on_one_channel():
    """The rebate detector's base_density records one entry per published
    channel."""
    grid = np.full((16, 16, 1), -2.0, dtype=np.float32)
    grid[:2, :] = -0.3  # a thin band touching the border: rebate-like
    keep = np.ones(grid.shape[:2], dtype=bool)
    keep, rebate = detect_rebate(grid, keep)
    assert rebate.detected
    assert rebate.base_density is not None
    assert len(rebate.base_density) == 1
    assert rebate.base_density[0] == pytest.approx(-0.3, abs=1e-5)


def test_encode_decode_round_trip_with_one_element_bounds():
    """A mono composite's recorded 1-element floors/ceils stretch the one
    channel exactly as a colour roll's three do (the round-trip property,
    at the unit level): encode then decode returns the
    normalized values within quantization."""
    grid = _ramp_scene_1ch()
    keep = np.ones(grid.shape[:2], dtype=bool)
    bounds = analyze_bounds(grid, keep)
    assert len(bounds.floors) == 1
    normalized = normalize_log_image(grid, bounds)
    codes = encode_normalized(normalized)
    # The uint16 code quantizes to ~1e-5 of the 1.25-wide normalized span.
    assert decode_normalized(codes) == pytest.approx(normalized, abs=2e-5)


# --- the neutral residual meter and highlight reference -----------------------


def _structured_grid(
    seed: int = 3, size: int = 64, red_offset: float = 0.0
) -> tuple[np.ndarray, np.ndarray]:
    """A normalized-frame grid in [0, 1]: structured blocks and a ramp,
    neutral across channels, with independent per-channel noise (the
    weight's variances and covariance need something to measure). The
    bounds are identity, so grid values ARE normalized values."""
    rng = np.random.default_rng(seed)
    u = np.broadcast_to(
        np.linspace(0.2, 0.8, size, dtype=np.float32)[None, :], (size, size)
    ).copy()
    u[: size // 4, : size // 4] = 0.3
    u[size // 2 :, size // 2 :] = 0.7
    noise = rng.normal(0.0, 1e-3, (size, size, 1)).astype(np.float32)
    red = np.clip(u + noise[..., 0] + red_offset, 0.0, 1.0)
    green = np.clip(
        u + noise[..., 0] * 0.0 + rng.normal(0.0, 1e-3, (size, size)), 0.0, 1.0
    )
    blue = np.clip(u + rng.normal(0.0, 1e-3, (size, size)), 0.0, 1.0)
    grid = np.stack([red, green, blue], axis=-1).astype(np.float32)
    keep = np.ones((size, size), dtype=bool)
    return grid, keep


_IDENTITY_BOUNDS = Bounds(floors=(0.0, 0.0, 0.0), ceils=(1.0, 1.0, 1.0))


def test_neutral_residual_on_a_neutral_frame_is_approximately_zero():
    grid, keep = _structured_grid()
    residual = nz.measure_neutral_residual(grid, keep, _IDENTITY_BOUNDS)

    assert residual is not None
    assert residual[0] == pytest.approx(0.0, abs=1e-3)
    assert residual[1] == pytest.approx(0.0, abs=1e-3)


def test_neutral_residual_on_a_cast_frame_matches_the_offset_within_ten_percent():
    """The estimator, not an identity: a constant red offset added before
    normalization is recovered to within 10% of its normalized size."""
    grid, keep = _structured_grid(red_offset=0.1)
    residual = nz.measure_neutral_residual(grid, keep, _IDENTITY_BOUNDS)

    assert residual is not None
    assert residual[0] == pytest.approx(0.1, rel=0.10)
    assert residual[1] == pytest.approx(0.0, abs=1e-3)


def test_band_neutral_mean_sees_a_uniform_cast_the_weighted_estimate_misses():
    """The reason the tone-split bands use the mean: a smooth frame with a
    constant blue offset has no chroma *structure*, so the grey-surfaces
    weight is zero everywhere and the weighted estimate declines to answer.
    The mean reports the offset."""
    ramp = np.broadcast_to(
        np.linspace(0.2, 0.8, 64, dtype=np.float32)[None, :], (64, 64)
    ).copy()
    grid = np.stack([ramp, ramp, ramp + 0.05], axis=-1).astype(np.float32)
    keep = np.ones((64, 64), dtype=bool)

    assert nz.measure_neutral_residual(grid, keep, _IDENTITY_BOUNDS) is None

    mean = nz.measure_band_neutral_mean(grid, keep, _IDENTITY_BOUNDS)
    assert mean is not None
    assert mean[0] == pytest.approx(0.0, abs=1e-6)
    assert mean[1] == pytest.approx(0.05, abs=1e-6)


def test_band_neutral_mean_reads_only_the_band():
    ramp = np.broadcast_to(
        np.linspace(0.2, 0.8, 64, dtype=np.float32)[None, :], (64, 64)
    ).copy()
    grid = np.stack([ramp, ramp, ramp], axis=-1).astype(np.float32)
    grid[:32, :, 2] += 0.04
    keep = np.ones((64, 64), dtype=bool)
    band = np.zeros((64, 64), dtype=bool)
    band[:32, :] = True

    inside = nz.measure_band_neutral_mean(grid, keep, _IDENTITY_BOUNDS, band=band)
    outside = nz.measure_band_neutral_mean(grid, keep, _IDENTITY_BOUNDS, band=~band)
    assert inside is not None and outside is not None
    assert inside[1] == pytest.approx(0.04, abs=1e-6)
    assert outside[1] == pytest.approx(0.0, abs=1e-6)


def test_band_neutral_mean_needs_enough_cells():
    grid, keep = _structured_grid()
    keep[:] = False
    keep[20:27, 20:27] = True  # 49 < NEUTRAL_RESIDUAL_MIN_CELLS

    assert nz.measure_band_neutral_mean(grid, keep, _IDENTITY_BOUNDS) is None


def test_band_neutral_mean_on_a_mono_grid_is_none():
    grid = np.full((64, 64, 1), 0.5, dtype=np.float32)
    keep = np.ones((64, 64), dtype=bool)

    assert (
        nz.measure_band_neutral_mean(grid, keep, Bounds(floors=(0.0,), ceils=(1.0,)))
        is None
    )


def test_neutral_residual_on_a_flat_grid_is_none():
    grid = np.full((64, 64, 3), 0.5, dtype=np.float32)
    keep = np.ones((64, 64), dtype=bool)

    assert nz.measure_neutral_residual(grid, keep, _IDENTITY_BOUNDS) is None


def test_neutral_residual_needs_enough_eligible_cells():
    grid, keep = _structured_grid()
    keep[:] = False
    keep[20:28, 20:28] = True  # eroded to 6x6 = 36 < NEUTRAL_RESIDUAL_MIN_CELLS

    assert nz.measure_neutral_residual(grid, keep, _IDENTITY_BOUNDS) is None


def test_neutral_residual_erosion_withholds_a_wild_border_stripe():
    """A withheld border stripe carrying a wild cast produces the same
    estimate as the same grid without it: the cells whose 3x3 neighbourhood
    would leak the stripe are eroded out of the accumulation."""
    grid, keep = _structured_grid()
    keep_stripe = keep.copy()
    keep_stripe[-3:, :] = False
    striped = grid.copy()
    striped[-3:, :, 0] = 1.0
    striped[-3:, :, 1] = 0.0
    striped[-3:, :, 2] = 0.0
    clean = grid.copy()

    striped_estimate = nz.measure_neutral_residual(
        striped, keep_stripe, _IDENTITY_BOUNDS
    )
    clean_estimate = nz.measure_neutral_residual(clean, keep_stripe, _IDENTITY_BOUNDS)

    assert striped_estimate is not None
    assert striped_estimate == pytest.approx(clean_estimate, abs=1e-9)


def test_the_meters_decline_a_single_channel_grid():
    grid = np.full((32, 32, 1), 0.5, dtype=np.float32)
    keep = np.ones((32, 32), dtype=bool)

    assert (
        nz.measure_neutral_residual(grid, keep, Bounds(floors=(0.0,), ceils=(1.0,)))
        is None
    )
    assert nz.measure_highlight_refs(grid, keep) is None


def test_measure_highlight_refs_agrees_with_analyze_bounds():
    """On a grid whose dense-end neutral band is trustworthy, the returned
    triple is exactly the c_floors list analyze_bounds uses: the floors'
    deviations from their own median equal the refs' deviations. "Neutral"
    here means the base-anchored chroma is small — the dense content must
    carry the thin end's own colour balance, which is what the gated set
    selects for."""
    rng = np.random.default_rng(5)
    size = 64
    # Bright, strongly coloured content everywhere...
    u = np.linspace(0.4, 0.9, size, dtype=np.float32)
    grid = np.empty((size, size, 3), dtype=np.float32)
    grid[..., 0] = u[None, :]
    grid[..., 1] = 0.5 * u[None, :]
    grid[..., 2] = 0.25 * u[None, :]
    # ...and a dense patch carrying the thin end's own colour balance,
    # scaled down in level: the band the dense end reads.
    thin_end = np.asarray([0.9, 0.45, 0.225], dtype=np.float32)
    patch = (slice(size // 2, size), slice(0, size // 8))
    level = 0.2 + rng.normal(
        0.0, 1e-3, (patch[0].stop - patch[0].start, patch[1].stop - patch[1].start)
    ).astype(np.float32)
    grid[patch] = level[..., None] * thin_end[None, None, :]
    keep = np.ones((size, size), dtype=bool)

    refs = nz.measure_highlight_refs(grid, keep)
    assert refs is not None

    bounds = nz.analyze_bounds(grid, keep)
    floors = np.asarray(bounds.floors)
    assert (floors - np.median(floors)).tolist() == pytest.approx(
        (np.asarray(refs) - np.median(refs)).tolist(), abs=1e-9
    )


def test_measure_highlight_refs_returns_none_without_trustworthy_neutrals():
    """The dense band holding only strongly coloured content is the
    fallback signal, and `None` here matches `analyze_bounds`' plain
    percentile fallback there."""
    size = 64
    u = np.linspace(0.1, 0.9, size, dtype=np.float32)
    grid = np.empty((size, size, 3), dtype=np.float32)
    grid[..., 0] = 0.9 * u[None, :]
    grid[..., 1] = 0.2 * u[None, :]
    grid[..., 2] = 0.1 * u[None, :]
    keep = np.ones((size, size), dtype=bool)

    assert nz.measure_highlight_refs(grid, keep) is None


def test_measure_highlight_refs_prefers_a_threaded_base_refs():
    """With a roll anchor threaded in, the dense-end chroma is
    measured against the measured film base rather than a scene
    percentile — the same thin end the published pixels use. Here the
    anchor's deviations match the band's true chroma, so the gated set is
    found where the percentile anchor missed it."""
    size = 64
    u = np.linspace(0.3, 0.9, size, dtype=np.float32)
    grid = np.empty((size, size, 3), dtype=np.float32)
    grid[..., 0] = u[None, :]
    grid[..., 1] = u[None, :]
    grid[..., 2] = u[None, :] - 0.6  # a uniform blue-density cast
    grid[..., 2] = np.clip(grid[..., 2], 0.0, 1.0)
    keep = np.ones((size, size), dtype=bool)
    # The roll's measured base: exactly the cast the frame carries.
    base_refs = (0.0, 0.0, -0.6)

    assert nz.measure_highlight_refs(grid, keep, base_refs) is not None


# --- base_refs at the consumption site --------------------------------------


def test_analyze_bounds_with_base_refs_none_matches_omitting_it():
    """A regression lock: `base_refs=None` is identical to omitting the
    argument — the behaviour every other test in this file assumes."""
    img = _ramp_scene(256, 256, -2.0, -0.2, (0.0, 0.1, -0.1))
    keep = np.ones(img.shape[:2], dtype=bool)
    omitted = analyze_bounds(img, keep)
    explicit = analyze_bounds(img, keep, base_refs=None)
    assert explicit == omitted


def test_analyze_bounds_with_base_refs_sets_ceils_deviations_and_keeps_mean_lc():
    """The roll anchor supplies `c_ceils`; only deviations survive
    recombination and `mean_lc` stays on the luma axis."""
    img = _ramp_scene(256, 256, -2.0, -0.2, (0.0, 0.1, -0.1))
    keep = np.ones(img.shape[:2], dtype=bool)
    base_refs = (-0.42, -0.12, -0.99)
    without = analyze_bounds(img, keep)
    with_refs = analyze_bounds(img, keep, base_refs=base_refs)
    mean_lc = float(
        np.percentile(nz.luma_of_log(img).reshape(-1), 100.0 - nz.BASE_LUMA_CLIP)
    )
    mean_cc = float(np.median(base_refs))
    assert with_refs.ceils == pytest.approx(
        tuple(mean_lc + (base_refs[ch] - mean_cc) for ch in range(3)), abs=1e-5
    )
    assert with_refs.floors == pytest.approx(without.floors, abs=1e-5)
    assert with_refs.ceils != without.ceils


def test_analyze_bounds_base_refs_are_exposure_invariant_at_consumption():
    """A common-mode shift in `base_refs` cancels in the
    recombination — asserted at the consumption site, not only measurement."""
    img = _ramp_scene(256, 256, -2.0, -0.2, (0.0, 0.1, -0.1))
    keep = np.ones(img.shape[:2], dtype=bool)
    base_refs = (-0.42, -0.12, -0.99)
    reference = analyze_bounds(img, keep, base_refs=base_refs)
    shifted = tuple(v + 0.37 for v in base_refs)
    assert analyze_bounds(img, keep, base_refs=shifted) == reference


def test_analyze_bounds_three_array_base_refs_falls_back_on_mono():
    """A 3-array `base_refs` on a 1-channel image silently falls back."""
    grid = _ramp_scene_1ch()
    keep = np.ones(grid.shape[:2], dtype=bool)
    base_refs = (-0.42, -0.12, -0.99)
    fallback = analyze_bounds(grid, keep)
    assert analyze_bounds(grid, keep, base_refs=base_refs) == fallback


def test_upgrade_normalize_params_upgrades_a_stored_v2_block_to_v3():
    """A roll stitched before the neutral-residual meter's constants were
    added carries `format_version: 2` and lacks the three new keys; the
    shim must still compare it equal to a fresh build."""
    from negative_space import normalization

    v2 = normalization.build_params()
    v2 = {
        key: value
        for key, value in v2.items()
        if key
        not in (
            "neutral_residual_p_norm",
            "neutral_residual_min_cells",
            "highlight_neutral_source",
        )
    }
    v2["format_version"] = 2

    upgraded = normalization.upgrade_normalize_params(v2)

    assert upgraded == normalization.build_params()
    assert normalization.upgrade_normalize_params(upgraded) == upgraded
