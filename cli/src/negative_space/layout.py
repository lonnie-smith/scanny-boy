"""Global layout solve: places every accepted-pair frame in one canvas
coordinate system via three linear least-squares problems, then one joint
nonlinear refinement of the same model.

Frame *i* maps its own pixel `p` into canvas space as
`x = s_i * R(theta_i)*p + t_i` (film
does not sit at a constant height above the stage, so a strip is not one
magnification). A `PairResult` for (a, b) contributes a **similarity**:
`p_a = sigma_ab * R(phi_ab)*p_b + u_ab`. Requiring both routes into canvas
space to agree gives three relations, each linear in the right variable:
`log s_b - log s_a = log sigma_ab`, `theta_b = theta_a + phi_ab`, and
`t_b = t_a + s_a * R(theta_a) . u_ab`. Scales are solved first (log-space,
the same idiom as `solve_gains`'s geometric-mean-1 anchor), then rotations
(one linear least-squares problem in the scalar `theta`s), then translations
(linear in `t` once `s` and `theta` are known).

Those three stages each minimise their own linearised relation between
pairwise similarity *summaries*, one variable at a time; none minimises
the number `global_rms` reports — the canvas-space distance between an
inlier's two placed predictions, over every accepted pair's inliers. The
gap is real: on a measured 4x2 grid roll the linear solve left global_rms
at 2.1-4.5 px against pairwise fits of 1.0-1.4 px median. So a fourth
stage (`_refine_placements`) refines every frame's `(s, theta, t)` jointly
against exactly that residual with `scipy.optimize.least_squares` (analytic
sparse Jacobian, plain L2), starting from the linear solution; on that roll
it brought global_rms to 1.3-2.1 px (1.2-1.7x the pair median) in well
under a second per negative. It adds no degree of freedom: same
per-frame similarity, same gauge (frame names[0] pinned at theta = 0,
t = 0 while it runs, then the scales' geometric-mean-1 anchor restored by
one exact uniform canvas scaling). It is a refinement, not a replacement —
the linear stages stay as the initial guess and as the fallback: unless
the refined placements strictly lower global_rms over every inlier, the
linear placements are kept (`Layout.refinement_applied`). The model is
still a similarity — rigid plus one isotropic
scale — never an affine, never a homography. When the stitch stage has
fitted a rig-tilt rectification (`registration.Rectification`),
the pairs and points these solves consume are
already rectified and the canvas is rectified space: the placement model
itself is unchanged, and only the frame's canvas footprint is the
rectified keystone quad rather than the affine image of the raw rectangle
(`frame_corners`).

`solve_layout` places frames geometrically; `solve_gains` is its photometric
counterpart: per-channel gains reconciling lamp drift between frames, from
one linear least-squares problem per channel in log space (one row per
usable pair: `-1` in column a, `+1` in column b, rhs `log(mean_a/mean_b)`
over the pair's shared area, weighted by `sqrt(shared_count)` — a mean over
N pixels has variance ∝ 1/N). The anchor row is all-ones with rhs 0, so the
solved gains have geometric mean 1: no frame's lamp level is privileged, and
the worst-case gain excursion — the clipping exposure, since gains above 1.0
push linear values into `encode_from_linear`'s [0, 1] clamp — is
minimized. Names are sorted internally so the solved system does not depend
on placement order.

`MAX_GLOBAL_RMS_PX` and `STRIP_SPREAD_RATIO` are measured, user-approved
constants. Production code reads
them from here and from nowhere else. `REBATE_DEVIATION_WARN` is
deliberately not defined: a generic straight-edge
detector cannot reliably find the same physical rebate edge across frames,
so this module implements no rebate detection.
"""

from __future__ import annotations

import dataclasses
import itertools
import math

import cv2
import numpy as np
from scipy.optimize import least_squares
from scipy.sparse import csr_matrix

from negative_space.events import Code
from negative_space.registration import (
    PairResult,
    Rectification,
    StitchError,
    rectify,
)
from negative_space.selection import GridSpec

MAX_GLOBAL_RMS_PX = 12.0
STRIP_SPREAD_RATIO = 0.15

# A grid whose adjacent cell pitch varies by more than this along an axis
# with enough cells to measure it, or whose rows and columns are this far
# out of alignment relative to the cell pitch, is not the grid that was
# declared — most likely a frame solved into the wrong cell. Warnings, not
# failures: the negative still publishes and the user can judge the canvas.
# (Displacement of half a cell or more is caught earlier, by the
# bijection check below; these govern sub-cell drift only.)
#
# **Unmeasured starting values**: recorded in the roll manifest's
# `stitch_params` as
# `grid_pitch_ratio_min`/`grid_alignment_ratio_max` and per-negative as
# `grid_pitch_ratio`/`grid_alignment_ratio`, to be revisited at a user gate
# once there are real scans to measure against. `GRID_ALIGNMENT_RATIO_MAX`
# is the looser guess of the pair — a quarter of a cell of row-to-row drift
# is visibly wrong but well clear of ordinary registration slop — and is
# the more likely of the two to need moving.
GRID_PITCH_RATIO_MIN = 0.6
GRID_ALIGNMENT_RATIO_MAX = 0.25

# Row weight for the layout solves: a pairwise transform from N inliers at
# residual `rms` has parameter variance proportional to rms^2 / N, so the
# natural row weight is sqrt(N) / rms — mirroring solve_gains's
# sqrt(shared_count), where a mean over N pixels has variance ∝ 1/N. The
# floor is a numerical guard, not a measured threshold — a synthetic
# fixture can fit to essentially zero residual, which without it would give
# one pair unbounded authority over the solve.
RMS_WEIGHT_FLOOR_PX = 0.1

# Stage 3, the joint refinement (`_refine_placements`). `LAYOUT_REFINEMENT`
# names the method in the roll manifest's `stitch_params`.
LAYOUT_REFINEMENT = "joint-similarity-l2"
# Plain least squares, deliberately not a robust loss: the cost is then
# exactly global_rms^2, the number the gate and the manifest report, and the
# inliers it runs over already passed RANSAC at RANSAC_REPROJ_PX against
# their own pair. What remains between pairs is systematic model error
# (residual distortion, film bow) concentrated toward frame edges, which a
# robust loss would down-weight exactly where seams sit.
REFINEMENT_LOSS = "linear"
# No inlier subsampling: measured on a real 4x2 grid roll (10 negatives,
# 15-16 accepted pairs, 3.8k-42.7k inliers, up to 7.1k in one pair), the
# refinement over every inlier took 11-105 ms per negative, and capping
# pairs at 1000 (or 250) inliers moved the result by under 0.001 px (0.01
# px) for a saving nobody would notice.
# Numerical settings, not measured thresholds.
REFINEMENT_TOL = 1e-10
REFINEMENT_MAX_NFEV = 50

_MAX_PAIR_ROTATION_DEG = 45.0


def _row_weight(pair: PairResult) -> float:
    return math.sqrt(pair.inliers) / max(pair.rms_residual_px, RMS_WEIGHT_FLOOR_PX)


def _rotation_matrix(angle_deg: float) -> np.ndarray:
    angle_rad = np.deg2rad(angle_deg)
    cos_a, sin_a = np.cos(angle_rad), np.sin(angle_rad)
    return np.array([[cos_a, -sin_a], [sin_a, cos_a]])


def _angle_deg(rotation: np.ndarray) -> float:
    return float(np.degrees(np.arctan2(rotation[1, 0], rotation[0, 0])))


@dataclasses.dataclass(frozen=True)
class FramePlacement:
    name: str
    rotation_deg: float
    translation: tuple[float, float]
    scale: float = 1.0

    def matrix(self) -> np.ndarray:
        rotation = self.scale * _rotation_matrix(self.rotation_deg)
        translation = np.array(self.translation).reshape(2, 1)
        return np.hstack([rotation, translation])


@dataclasses.dataclass(frozen=True)
class Layout:
    placements: list[FramePlacement]
    canvas_size: tuple[int, int]  # (width, height)
    global_rms_px: float
    used_pairs: list[PairResult]
    strip_spread_ratio: float
    # Unit vector, canvas space: the strip's long axis, for composite.py's
    # strip-axis feather. None when fewer than two placements, the centres
    # are coincident, or strip_spread_ratio says the layout is not
    # strip-shaped — an axis fitted to a blob would feather along an
    # arbitrary direction. The weight formula it feeds is symmetric under a
    # sign flip of the axis, so no sign canonicalisation is needed here.
    strip_axis: tuple[float, float] | None
    # 2D grid stitching. All
    # four are None unless a non-strip grid was passed to `solve_layout`
    # and cell assignment succeeded; on assignment failure every field is
    # None and the blend falls back to the distance transform.
    grid_axes: tuple[tuple[float, float], tuple[float, float]] | None = None
    cells: dict[str, tuple[int, int]] | None = None  # name -> (row, col)
    grid_pitch_ratio: float | None = None  # None when no axis has 3+ positions
    grid_alignment_ratio: float | None = None
    # Stage 3 diagnostics: the linear solve's own global_rms over the same
    # inliers, and whether the joint refinement's placements were kept (False
    # when it had nothing to refine or did not strictly improve global_rms,
    # in which case `placements` are the linear solution).
    linear_global_rms_px: float | None = None
    refinement_applied: bool = False

    def feather_axes(self) -> tuple[tuple[float, float], ...]:
        """The axes the composite feather ramps along, normalised in one
        place for composite.py: the two grid axes when this layout solved
        into a grid, else the one strip axis, else nothing at all (the
        distance-transform fallback). As with `strip_axis`, the weight
        formula is symmetric under a sign flip, so neither axis carries a
        canonical sign."""
        if self.grid_axes is not None:
            return self.grid_axes
        if self.strip_axis is not None:
            return (self.strip_axis,)
        return ()


def check_connectivity(names: list[str], pairs: list[PairResult]) -> None:
    """Union-find over accepted pairs. Raises
    StitchError(STITCH_UNDERCONSTRAINED, ...) naming every frame not in the
    component containing names[0]."""
    parent = {name: name for name in names}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(x: str, y: str) -> None:
        root_x, root_y = find(x), find(y)
        if root_x != root_y:
            parent[root_x] = root_y

    for pair in pairs:
        if pair.accepted:
            union(pair.a, pair.b)

    root = find(names[0])
    unreachable = [name for name in names if find(name) != root]
    if unreachable:
        raise StitchError(
            Code.STITCH_UNDERCONSTRAINED,
            f"frames not reachable from {names[0]!r}: {unreachable}",
        )


def frame_corners(
    placement: FramePlacement,
    frame_size: tuple[int, int],
    rectification: Rectification | None = None,
) -> np.ndarray:
    """The frame's four corners in canvas space, (4, 2).

    With a rectification, the corners first map through `W`: the frame's
    canvas footprint is the rectified keystone quad, not the affine image
    of the raw rectangle. Without one this is exactly the pre-rectification
    computation, bit for bit — the regression the rectification=None path
    pins."""
    height, width = frame_size
    corners_local = np.array(
        [[0, 0], [width, 0], [width, height], [0, height]], dtype=np.float64
    )
    if rectification is not None:
        corners_local = rectify(corners_local, rectification)

    matrix = placement.matrix()
    rotation, translation = matrix[:, :2], matrix[:, 2]
    return corners_local @ rotation.T + translation


def _solve_linear(
    names: list[str], accepted_pairs: list[PairResult]
) -> tuple[list[FramePlacement], list[str]]:
    """Stages 0-2: the three sequential linear least-squares solves, from
    each accepted pair's similarity fit alone. Returns the (unshifted)
    placements — frame names[0] at theta = 0, t = 0 — and the names the
    scale anchor covered, whose solved scales have geometric mean 1."""
    index = {name: i for i, name in enumerate(names)}
    n = len(names)

    # Step 0: per-frame scale. One row per accepted pair whose similarity
    # scale is usable (-1 in column a, +1 in column b, rhs log sigma_ab), in
    # log space so the system is linear, plus an all-ones anchor row at rhs
    # 0 — solve_gains's idiom exactly — so the solved scales' geometric mean
    # is 1 and no frame's magnification is privileged. A non-positive
    # similarity scale means a reflected fit, which the reflection guard in
    # similarity_from_correspondences should already have excluded; such a
    # row is dropped, not raised on, the same way solve_gains drops a
    # degenerate channel mean.
    scale_rows = []
    scale_rhs = []
    scale_row_weights = []
    scale_covered: set[str] = set()
    for pair in accepted_pairs:
        if pair.similarity_scale <= 0:
            continue
        weight = _row_weight(pair)
        row = np.zeros(n)
        row[index[pair.a]] = -weight
        row[index[pair.b]] = weight
        scale_rows.append(row)
        scale_rhs.append(weight * math.log(pair.similarity_scale))
        scale_row_weights.append(weight)
        scale_covered.add(pair.a)
        scale_covered.add(pair.b)

    if scale_rows:
        scale_anchor_weight = math.sqrt(sum(w * w for w in scale_row_weights))
        scale_anchor = np.zeros(n)
        for name in scale_covered:
            scale_anchor[index[name]] = scale_anchor_weight
        scale_rows.append(scale_anchor)
        scale_rhs.append(0.0)

        log_scales, *_ = np.linalg.lstsq(
            np.array(scale_rows), np.array(scale_rhs), rcond=None
        )
        scales = np.exp(log_scales)
    else:
        scales = np.ones(n)

    # Step 1: rotations. One row per accepted pair (-1 in column a, +1 in
    # column b, rhs phi_ab, taken from the pair's similarity fit now that
    # scale is no longer forced to 1), plus one anchor row fixing theta_0
    # = 0.
    rotation_rows = []
    rotation_rhs = []
    rotation_row_weights = []
    for pair in accepted_pairs:
        phi_ab_deg = _angle_deg(pair.similarity_transform[:, :2])
        if not abs(phi_ab_deg) < _MAX_PAIR_ROTATION_DEG:
            # Data from `register_pair` (RANSAC output), not an internal
            # invariant: a wildly wrong pair fit is a residual problem, and
            # raising the stable code keeps it CLAHE-retry eligible.
            raise StitchError(
                Code.STITCH_RESIDUAL_TOO_HIGH,
                f"pair {pair.a}-{pair.b} rotation {phi_ab_deg:.1f} degrees "
                f"exceeds {_MAX_PAIR_ROTATION_DEG} degrees",
            )
        weight = _row_weight(pair)
        row = np.zeros(n)
        row[index[pair.a]] = -weight
        row[index[pair.b]] = weight
        rotation_rows.append(row)
        rotation_rhs.append(weight * np.deg2rad(phi_ab_deg))
        rotation_row_weights.append(weight)

    rotation_anchor_weight = math.sqrt(sum(w * w for w in rotation_row_weights))
    anchor_row = np.zeros(n)
    anchor_row[0] = rotation_anchor_weight
    rotation_rows.append(anchor_row)
    rotation_rhs.append(0.0)

    theta, *_ = np.linalg.lstsq(
        np.array(rotation_rows), np.array(rotation_rhs), rcond=None
    )

    # Step 2: translations. With s and theta known,
    # t_b - t_a = s_a * R(theta_a) . u_ab is linear in t (u_ab likewise
    # taken from the pair's similarity fit). Two rows per accepted pair (x
    # and y), plus two anchor rows fixing t_0 = (0, 0).
    translation_rows = []
    translation_rhs = []
    translation_row_weights = []
    for pair in accepted_pairs:
        rotation_a = _rotation_matrix(np.degrees(theta[index[pair.a]]))
        u_ab = pair.similarity_transform[:, 2]
        predicted = scales[index[pair.a]] * (rotation_a @ u_ab)
        weight = _row_weight(pair)
        translation_row_weights.append(weight)

        row_x = np.zeros(2 * n)
        row_x[2 * index[pair.a]] = -weight
        row_x[2 * index[pair.b]] = weight
        translation_rows.append(row_x)
        translation_rhs.append(weight * predicted[0])

        row_y = np.zeros(2 * n)
        row_y[2 * index[pair.a] + 1] = -weight
        row_y[2 * index[pair.b] + 1] = weight
        translation_rows.append(row_y)
        translation_rhs.append(weight * predicted[1])

    translation_anchor_weight = math.sqrt(sum(w * w for w in translation_row_weights))
    anchor_x = np.zeros(2 * n)
    anchor_x[0] = translation_anchor_weight
    translation_rows.append(anchor_x)
    translation_rhs.append(0.0)

    anchor_y = np.zeros(2 * n)
    anchor_y[1] = translation_anchor_weight
    translation_rows.append(anchor_y)
    translation_rhs.append(0.0)

    t_flat, *_ = np.linalg.lstsq(
        np.array(translation_rows), np.array(translation_rhs), rcond=None
    )
    translations = t_flat.reshape(n, 2)

    placements = [
        FramePlacement(
            name=names[i],
            rotation_deg=float(np.degrees(theta[i])),
            translation=(float(translations[i, 0]), float(translations[i, 1])),
            scale=float(scales[i]),
        )
        for i in range(n)
    ]
    return placements, sorted(scale_covered)


def solve_layout(
    names: list[str],
    frame_size: tuple[int, int],
    pairs: list[PairResult],
    rectification: Rectification | None = None,
    *,
    grid: GridSpec | None = None,
) -> Layout:
    """frame_size is (height, width), identical for every frame.

    `rectification`, when given, is the stitch stage's fitted rig-tilt
    rectification: `pairs` are already rectified (the caller re-registered
    them), and it is used only for
    the canvas-bounds corner mapping here.

    `grid`, when given and not a strip, runs the cell-assignment and
    regularity checks below and populates the Layout's
    grid fields; `strip_spread_ratio`/`strip_axis` are computed exactly as
    before and remain meaningful for strips and for grid=None.

    Every placement-derived field — canvas bounds, the origin shift, strip
    and grid geometry, cell assignment, `global_rms_px` — is computed from
    the placements the refinement stage chose (refined, or linear on
    fallback), never from a mix."""
    check_connectivity(names, pairs)

    accepted_pairs = [pair for pair in pairs if pair.accepted]

    linear_placements, scale_covered = _solve_linear(names, accepted_pairs)
    linear_rms = global_rms(linear_placements, accepted_pairs)

    placements = linear_placements
    refinement_applied = False
    refined = _refine_placements(
        names, accepted_pairs, linear_placements, scale_covered, frame_size
    )
    if refined is not None:
        refined_rms = global_rms(refined, accepted_pairs)
        # The fallback, on the reported objective itself (after the gauge
        # rescale, and independent of whatever the optimiser reports about
        # its own convergence): a refinement that did not strictly improve
        # global_rms is discarded, so this stage can never make a layout
        # worse than the linear one.
        if math.isfinite(refined_rms) and refined_rms < linear_rms:
            placements = refined
            refinement_applied = True

    # Canvas bounds: transform each frame's four corners, union bounding box.
    all_corners = np.vstack(
        [
            frame_corners(placement, frame_size, rectification)
            for placement in placements
        ]
    )

    min_xy = all_corners.min(axis=0)
    max_xy = all_corners.max(axis=0)

    # Subtract (min_x, min_y) so the canvas origin is (0, 0).
    shifted_placements = [
        FramePlacement(
            name=p.name,
            rotation_deg=p.rotation_deg,
            translation=(
                p.translation[0] - min_xy[0],
                p.translation[1] - min_xy[1],
            ),
            scale=p.scale,
        )
        for p in placements
    ]

    canvas_size = (
        math.ceil(max_xy[0] - min_xy[0]),
        math.ceil(max_xy[1] - min_xy[1]),
    )

    ratio, axis = _strip_geometry(shifted_placements, frame_size)
    if ratio > STRIP_SPREAD_RATIO:
        axis = None

    grid_axes = None
    cells = None
    pitch_ratio = None
    alignment_ratio = None
    if grid is not None and not grid.is_strip:
        assignment = _assign_grid_cells(shifted_placements, frame_size, grid)
        if assignment is not None:
            axes, cells, pitch_ratio, alignment_ratio = assignment
            grid_axes = axes

    return Layout(
        placements=shifted_placements,
        canvas_size=canvas_size,
        global_rms_px=global_rms(shifted_placements, accepted_pairs),
        used_pairs=accepted_pairs,
        strip_spread_ratio=ratio,
        strip_axis=axis,
        grid_axes=grid_axes,
        cells=cells,
        grid_pitch_ratio=pitch_ratio,
        grid_alignment_ratio=alignment_ratio,
        linear_global_rms_px=linear_rms,
        refinement_applied=refinement_applied,
    )


def _refinement_observations(
    accepted_pairs: list[PairResult],
) -> list[tuple[str, str, np.ndarray, np.ndarray]]:
    """Each accepted pair's inliers as `(a, b, points_a, points_b)`, in a
    canonical order and orientation (names sorted within and across pairs)
    so the refinement problem does not depend on placement order or on
    which of a pair's frames came first. Every inlier, unweighted: the cost
    is then exactly the sum `global_rms` takes the root mean of."""
    observations = []
    for pair in sorted(accepted_pairs, key=lambda p: tuple(sorted((p.a, p.b)))):
        a, b = pair.a, pair.b
        points_a, points_b = pair.inlier_points_a, pair.inlier_points_b
        if a > b:
            a, b, points_a, points_b = b, a, points_b, points_a
        if len(points_a) == 0:
            continue
        observations.append((a, b, points_a, points_b))
    return observations


def _refine_placements(
    names: list[str],
    accepted_pairs: list[PairResult],
    initial: list[FramePlacement],
    scale_covered: list[str],
    frame_size: tuple[int, int],
) -> list[FramePlacement] | None:
    """Stage 3: every frame's (scale, rotation, translation) refined jointly
    against the objective `global_rms` reports — canvas-space distance
    between each inlier's two placed predictions — starting from the linear
    solution. Same model, same degrees of freedom. Returns the refined
    (unshifted) placements, or None when there is nothing to refine.

    Gauge: frame names[0]'s full similarity is held at its linear value
    (theta_0 = 0, t_0 = 0, and step 0's s_0) while the optimiser runs, which
    removes the four-dimensional similarity gauge — and the scale direction
    matters, since the cost scales with the canvas and an unpinned solve
    would shrink toward zero. Afterwards one uniform scaling of the whole
    canvas about the origin (frame 0's, so t_0 and theta_0 are untouched)
    restores step 0's anchor exactly: the covered frames' scales have
    geometric mean 1, as they do out of the linear solve.

    Parameters are per non-anchor frame `(log s * L, theta * L, tx, ty)`
    with `L` the frame diagonal, so every parameter moves a frame's far
    corner by about one pixel per unit and the trust region sees a
    well-conditioned problem. The Jacobian is analytic and sparse: each
    residual row touches the parameters of exactly the two frames of its
    pair (or one, when the other is the anchor)."""
    anchor = names[0]
    free = sorted(name for name in names if name != anchor)
    observations = _refinement_observations(accepted_pairs)
    if not free or not observations:
        return None

    column = {name: 4 * k for k, name in enumerate(free)}
    height, width = frame_size
    lever = math.hypot(width, height)
    by_name = {placement.name: placement for placement in initial}

    x0 = np.empty(4 * len(free))
    for name in free:
        placement = by_name[name]
        c = column[name]
        x0[c] = math.log(placement.scale) * lever
        x0[c + 1] = math.radians(placement.rotation_deg) * lever
        x0[c + 2 : c + 4] = placement.translation

    anchor_matrix = by_name[anchor].matrix()

    def frame_matrices(x: np.ndarray) -> dict[str, tuple[np.ndarray, np.ndarray]]:
        matrices = {anchor: (anchor_matrix[:, :2], anchor_matrix[:, 2])}
        for name in free:
            c = column[name]
            scale = math.exp(x[c] / lever)
            angle = x[c + 1] / lever
            cos_a, sin_a = math.cos(angle), math.sin(angle)
            linear = scale * np.array([[cos_a, -sin_a], [sin_a, cos_a]])
            matrices[name] = (linear, x[c + 2 : c + 4])
        return matrices

    # Row layout: observation j's residuals occupy rows
    # [offsets[j], offsets[j] + 2 * n_j), interleaved (x0, y0, x1, y1, ...).
    offsets = np.cumsum([0] + [2 * len(obs[2]) for obs in observations])
    n_rows = int(offsets[-1])

    # The sparsity pattern is fixed; only the values change per evaluation.
    # Per free frame in a pair, each x row carries d/d(log s), d/d(theta),
    # d/d(tx) and each y row d/d(log s), d/d(theta), d/d(ty).
    jac_rows, jac_cols = [], []
    for j, (a, b, points_a, _points_b) in enumerate(observations):
        count = len(points_a)
        x_rows = offsets[j] + 2 * np.arange(count)
        for name in (a, b):
            if name == anchor:
                continue
            c = column[name]
            jac_rows += [x_rows, x_rows, x_rows, x_rows + 1, x_rows + 1, x_rows + 1]
            jac_cols += [
                np.full(count, col) for col in (c, c + 1, c + 2, c, c + 1, c + 3)
            ]
    jac_rows = np.concatenate(jac_rows) if jac_rows else np.zeros(0, dtype=np.intp)
    jac_cols = np.concatenate(jac_cols) if jac_cols else np.zeros(0, dtype=np.intp)
    shape = (n_rows, len(x0))

    def residuals(x: np.ndarray) -> np.ndarray:
        matrices = frame_matrices(x)
        out = np.empty(n_rows)
        for j, (a, b, points_a, points_b) in enumerate(observations):
            linear_a, t_a = matrices[a]
            linear_b, t_b = matrices[b]
            diff = (points_a @ linear_a.T + t_a) - (points_b @ linear_b.T + t_b)
            out[offsets[j] : offsets[j + 1]] = diff.ravel()
        return out

    def jacobian(x: np.ndarray) -> csr_matrix:
        matrices = frame_matrices(x)
        data = []
        for a, b, points_a, points_b in observations:
            for name, points, sign in ((a, points_a, 1.0), (b, points_b, -1.0)):
                if name == anchor:
                    continue
                # q = s R p: d(canvas)/d(log s) = q, d(canvas)/d(theta) = J q
                # with J the 90-degree rotation; both divided by the lever
                # the parameters were scaled by.
                q = points @ matrices[name][0].T
                qx, qy = sign * q[:, 0] / lever, sign * q[:, 1] / lever
                ones = np.full(len(points), sign)
                data += [qx, -qy, ones, qy, qx, ones]
        values = np.concatenate(data) if data else np.zeros(0)
        return csr_matrix((values, (jac_rows, jac_cols)), shape=shape)

    result = least_squares(
        residuals,
        x0,
        jac=jacobian,
        method="trf",
        loss=REFINEMENT_LOSS,
        tr_solver="lsmr",
        ftol=REFINEMENT_TOL,
        xtol=REFINEMENT_TOL,
        gtol=REFINEMENT_TOL,
        max_nfev=REFINEMENT_MAX_NFEV,
    )
    if not np.all(np.isfinite(result.x)):
        return None

    matrices = frame_matrices(result.x)
    refined = []
    for name in names:
        if name == anchor:
            refined.append(by_name[anchor])
            continue
        c = column[name]
        refined.append(
            FramePlacement(
                name=name,
                rotation_deg=math.degrees(result.x[c + 1] / lever),
                translation=(float(matrices[name][1][0]), float(matrices[name][1][1])),
                scale=math.exp(result.x[c] / lever),
            )
        )

    # Restore step 0's scale anchor: one uniform scaling k of the canvas
    # about frame 0's origin is an exact similarity gauge move (every
    # relative placement is unchanged), and it only rescales the cost by k^2
    # — measured on a real 4x2 grid roll, k - 1 was +2e-5 to +1.6e-3, raising
    # global_rms by at most 0.16% over the pinned-gauge optimum. The
    # fallback in `solve_layout` compares after it, on global_rms.
    anchored = scale_covered or names
    log_mean = sum(math.log(p.scale) for p in refined if p.name in anchored) / len(
        anchored
    )
    k = math.exp(-log_mean)
    refined = [
        FramePlacement(
            name=p.name,
            rotation_deg=p.rotation_deg,
            translation=(p.translation[0] * k, p.translation[1] * k),
            scale=p.scale * k,
        )
        for p in refined
    ]
    assert abs(
        sum(math.log(p.scale) for p in refined if p.name in anchored)
    ) < 1e-9 * len(anchored), "refinement broke the geometric-mean-1 scale anchor"
    return refined


@dataclasses.dataclass(frozen=True)
class GainStat:
    """Per-pair photometric evidence for `solve_gains`, measured by
    composite.py over the pair's shared valid area: the per-channel mean
    linear level of each frame, and the number of shared pixels."""

    a: str
    b: str
    mean_a: tuple[float, float, float]
    mean_b: tuple[float, float, float]
    shared_count: int


# Numerical guard, not a measured threshold: a channel mean at or below this
# carries no usable log-ratio (NegPy's gain_compensate uses the same floor).
_MIN_CHANNEL_MEAN = 1e-6


def solve_gains(
    names: list[str],
    stats: list[GainStat],
) -> dict[str, tuple[float, float, float]]:
    """Per-frame, per-channel gains reconciling photometric mismatch
    (lamp drift, exposure variation) between a negative's frames.

    For each channel independently, the log-gains solve one least-squares
    system: one row per stat whose channel means are both usable
    (`g_b - g_a = log(mean_a / mean_b)`, weighted by `sqrt(shared_count)`),
    plus one all-ones anchor row with rhs 0 fixing the gains' geometric mean
    to 1. Rows are dropped, not errored, when a channel mean is degenerate;
    frames that survive in no row for a channel keep gain 1.0. Connectivity
    of `stats` is guaranteed upstream by `check_connectivity`, so the only
    degeneracy this handles is dropped rows.

    Names are sorted before the system is built so the matrix does not
    depend on the caller's placement order — compositing a layout forward or
    reversed must produce bitwise-identical gains.
    """
    gains = {name: [1.0, 1.0, 1.0] for name in names}
    index = {name: i for i, name in enumerate(sorted(names))}

    for channel in range(3):
        rows = []
        rhs = []
        covered: set[str] = set()
        for stat in stats:
            mean_a = stat.mean_a[channel]
            mean_b = stat.mean_b[channel]
            if mean_a <= _MIN_CHANNEL_MEAN or mean_b <= _MIN_CHANNEL_MEAN:
                continue
            weight = math.sqrt(stat.shared_count)
            row = np.zeros(len(index))
            row[index[stat.a]] = -weight
            row[index[stat.b]] = weight
            rows.append(row)
            rhs.append(weight * math.log(mean_a / mean_b))
            covered.add(stat.a)
            covered.add(stat.b)

        if not rows:
            continue

        # The anchor row is weighted to the same total as the data rows so
        # the geometric-mean constraint holds effectively exactly without
        # being a hard constraint lstsq cannot trade against.
        anchor_weight = math.sqrt(sum(float(row @ row) for row in rows))
        anchor = np.zeros(len(index))
        for name in sorted(covered):
            anchor[index[name]] = anchor_weight
        rows.append(anchor)
        rhs.append(0.0)

        solution, *_ = np.linalg.lstsq(np.array(rows), np.array(rhs), rcond=None)
        for name in covered:
            gains[name][channel] = float(np.exp(solution[index[name]]))

    return {
        name: (channel_gains[0], channel_gains[1], channel_gains[2])
        for name, channel_gains in gains.items()
    }


def global_rms(placements: list[FramePlacement], pairs: list[PairResult]) -> float:
    """For every accepted pair and every one of its inlier correspondences,
    the distance between the two frames' canvas-space predictions of the
    same point. Returns the RMS over all of them."""
    placement_by_name = {placement.name: placement for placement in placements}

    squared_errors = []
    for pair in pairs:
        if not pair.accepted:
            continue
        matrix_a = placement_by_name[pair.a].matrix()
        matrix_b = placement_by_name[pair.b].matrix()
        rotation_a, translation_a = matrix_a[:, :2], matrix_a[:, 2]
        rotation_b, translation_b = matrix_b[:, :2], matrix_b[:, 2]

        canvas_from_a = pair.inlier_points_a @ rotation_a.T + translation_a
        canvas_from_b = pair.inlier_points_b @ rotation_b.T + translation_b
        diff = canvas_from_a - canvas_from_b
        if diff.size:
            squared_errors.append(np.sum(diff**2, axis=1))

    if not squared_errors:
        return 0.0
    return float(np.sqrt(np.mean(np.concatenate(squared_errors))))


def _placed_centers(
    placements: list[FramePlacement], frame_size: tuple[int, int]
) -> np.ndarray:
    """Every frame's centre in canvas space, from its solved placement."""
    height, width = frame_size
    local_center = np.array([width / 2.0, height / 2.0])
    centers = []
    for placement in placements:
        matrix = placement.matrix()
        rotation, translation = matrix[:, :2], matrix[:, 2]
        centers.append(rotation @ local_center + translation)
    return np.array(centers)


def _strip_geometry(
    placements: list[FramePlacement], frame_size: tuple[int, int]
) -> tuple[float, tuple[float, float] | None]:
    """One SVD of the placed, mean-subtracted frame centres, shared by
    `strip_spread_ratio` (the ratio of the second singular value to the
    first — a strip is near 0) and the strip axis (the first right-singular
    vector) that `solve_layout` publishes on `Layout` for composite.py's
    feather. The axis is None whenever the ratio is: fewer than two
    placements, or the largest singular value is 0 (coincident centres)."""
    centers = _placed_centers(placements, frame_size)

    if len(centers) < 2:
        return 0.0, None

    centers = centers - centers.mean(axis=0)

    _u, singular_values, vt = np.linalg.svd(centers)
    if singular_values[0] == 0:
        return 0.0, None

    axis = (float(vt[0, 0]), float(vt[0, 1]))
    ratio = float(singular_values[1] / singular_values[0])
    return ratio, axis


def strip_spread_ratio(
    placements: list[FramePlacement], frame_size: tuple[int, int]
) -> float:
    """Placed frame centres, mean-subtracted; the ratio of the second
    singular value to the first. A strip is near 0."""
    ratio, _axis = _strip_geometry(placements, frame_size)
    return ratio


# Beyond this the SVD's right-singular vectors stop agreeing with the
# frames' own axes and the SVD cross-check is not applied: near-equal
# singular values make the SVD basis arbitrary in direction, not merely in
# ordering.
_SVD_CROSSCHECK_MAX_SPREAD = 0.5
# How many degrees the rotation-derived and SVD bases may disagree by on a
# regular grid before the assignment is treated as failed.
_SVD_CROSSCHECK_MAX_DEG = 5.0


def _snap_to_positions(projections: np.ndarray, n_positions: int) -> list[int] | None:
    """Snap each projection to the nearest of `n_positions` positions one
    pitch apart, the pitch estimated as the extent over `n_positions - 1`.
    Snap-to-nearest, not gap-cutting, is deliberate: a frame
    displaced less than half a cell snaps to its true cell (sub-cell drift
    stays measurable by the alignment check), and half a cell or more
    snaps into a neighbour, which fails the bijection outright."""
    span = float(projections.max() - projections.min())
    if n_positions < 2 or span <= 0:
        return None if n_positions > 1 else [0] * len(projections)
    pitch = span / (n_positions - 1)
    indices = np.round((projections - projections.min()) / pitch).astype(int)
    if indices.max() > n_positions - 1:
        return None
    return [int(i) for i in indices]


def _axes_from_rotations(
    placements: list[FramePlacement],
) -> tuple[tuple[float, float], tuple[float, float]]:
    """The grid's (across, down) axes from the solved frame rotations: the
    frames were stepped along the camera's own sensor axes, so the grid's
    column and row directions *are* the frames' axes. Unconditional at any
    grid shape, pitch, or cell count."""
    angles = np.radians([placement.rotation_deg for placement in placements])
    mean_angle = math.atan2(float(np.sin(angles).sum()), float(np.cos(angles).sum()))
    cos_a, sin_a = math.cos(mean_angle), math.sin(mean_angle)
    return (cos_a, sin_a), (-sin_a, cos_a)


def _grid_regularity(
    centers: np.ndarray,
    cells: dict[str, tuple[int, int]],
    placements: list[FramePlacement],
    across_axis: tuple[float, float],
    down_axis: tuple[float, float],
    grid: GridSpec,
) -> tuple[float | None, float | None]:
    """Two regularity measures over a successful assignment:
    `grid_pitch_ratio` (min/max adjacent-cell-pitch ratio, worst axis with
    three or more positions — None otherwise) and `grid_alignment_ratio`
    (the worst cross-axis row/column spread over the median pitch, 0 for a
    perfect grid)."""
    rows, cols = grid.down, grid.across
    across_projections = centers @ np.asarray(across_axis)
    down_projections = centers @ np.asarray(down_axis)

    def axis_pitch_ratio(projections: np.ndarray, index_of, n: int) -> float | None:
        """min/max gap between adjacent cell-centroid positions along one
        axis; None with fewer than three positions (a single gap has
        nothing to be compared against and the ratio is trivially 1.0)."""
        if n < 3:
            return None
        per_index: dict[int, list[float]] = {i: [] for i in range(n)}
        for projection, cell_index in zip(projections, index_of, strict=True):
            per_index[cell_index].append(projection)
        positions = sorted(float(np.mean(v)) for v in per_index.values() if v)
        gaps = [b - a for a, b in itertools.pairwise(positions)]
        if not gaps:
            return None
        return min(gaps) / max(gaps)

    col_of = [cells[placement.name][1] for placement in placements]
    row_of = [cells[placement.name][0] for placement in placements]
    across_ratio = axis_pitch_ratio(across_projections, col_of, cols)
    down_ratio = axis_pitch_ratio(down_projections, row_of, rows)
    ratios = [r for r in (across_ratio, down_ratio) if r is not None]
    pitch_ratio = min(ratios) if ratios else None

    def alignment(projections: np.ndarray, index_of, n: int) -> float:
        """The worst, over the n groups sharing an index on this axis, of
        each group's spread over the axis divided by the median pitch
        between adjacent positions."""
        per_index: dict[int, list[float]] = {i: [] for i in range(n)}
        for projection, cell_index in zip(projections, index_of, strict=True):
            per_index[cell_index].append(projection)
        positions = sorted(float(np.mean(v)) for v in per_index.values() if v)
        gaps = [b - a for a, b in itertools.pairwise(positions)]
        if not gaps:
            return 0.0
        median_pitch = float(np.median(gaps))
        if median_pitch <= 0:
            return 0.0
        return (
            max(
                (max(v) - min(v) for v in per_index.values() if len(v) > 1),
                default=0.0,
            )
            / median_pitch
        )

    across_alignment = alignment(across_projections, col_of, cols)
    down_alignment = alignment(down_projections, row_of, rows)
    alignment_ratio = max(across_alignment, down_alignment)
    return pitch_ratio, alignment_ratio


def _assign_grid_cells(
    placements: list[FramePlacement],
    frame_size: tuple[int, int],
    grid: GridSpec,
) -> (
    tuple[
        tuple[tuple[float, float], tuple[float, float]],
        dict[str, tuple[int, int]],
        float | None,
        float | None,
    ]
    | None
):
    """Assign each frame to its declared grid cell from the solved
    geometry alone. Returns `(grid_axes, cells, grid_pitch_ratio,
    grid_alignment_ratio)`, or None when the assignment fails — a failed
    assignment costs blend quality, not just a diagnostic: with
    `grid_axes` None and `strip_axis` already nulled by the spread ratio,
    `Layout.feather_axes()` comes back empty and the blend falls back to
    the distance transform."""
    if len(placements) != grid.count:
        return None

    centers = _placed_centers(placements, frame_size)
    across_axis_w, down_axis_h = _axes_from_rotations(placements)

    # SVD cross-check: for a regular grid the centre cloud's
    # right-singular vectors span the same pair as the frames' own axes.
    # Applied only while the singular values are well separated — near
    # equality the SVD basis is arbitrary in direction, and disagreement
    # there is not a signal.
    if len(centers) >= 2:
        centered = centers - centers.mean(axis=0)
        _u, singular_values, vt = np.linalg.svd(centered)
        if singular_values[0] > 0 and (
            singular_values[1] / singular_values[0] < _SVD_CROSSCHECK_MAX_SPREAD
        ):
            svd_axes = [
                (float(vt[0, 0]), float(vt[0, 1])),
                (float(vt[1, 0]), float(vt[1, 1])),
            ]
            for candidate in (across_axis_w, down_axis_h):
                best = max(
                    abs(candidate[0] * svd_axes[0][0] + candidate[1] * svd_axes[0][1]),
                    abs(candidate[0] * svd_axes[1][0] + candidate[1] * svd_axes[1][1]),
                )
                if math.degrees(math.acos(min(1.0, best))) > _SVD_CROSSCHECK_MAX_DEG:
                    return None

    # Brute force over the two ways to name the candidate axes (across,
    # down) vs (down, across). Sign flips change nothing: the snapping
    # groups are identical, and both the weight formula and the bijection
    # are sign-symmetric. With R == C — only 2×2 under the rebate rule —
    # both orderings succeed, and the tie-break is the frames' own width
    # direction, tried first.
    for across_axis, down_axis in (
        (across_axis_w, down_axis_h),
        (down_axis_h, across_axis_w),
    ):
        col_indices = _snap_to_positions(centers @ np.asarray(across_axis), grid.across)
        row_indices = _snap_to_positions(centers @ np.asarray(down_axis), grid.down)
        if col_indices is None or row_indices is None:
            continue
        cells = {
            placement.name: (row, col)
            for placement, row, col in zip(
                placements, row_indices, col_indices, strict=True
            )
        }
        claimed = sorted(cells.values())
        if claimed != [(r, c) for r in range(grid.down) for c in range(grid.across)]:
            continue  # not a bijection onto the R x C cells
        pitch_ratio, alignment_ratio = _grid_regularity(
            centers, cells, placements, across_axis, down_axis, grid
        )
        return (across_axis, down_axis), cells, pitch_ratio, alignment_ratio

    return None


def _largest_all_covered_rectangle(mask: np.ndarray) -> tuple[int, int, int, int]:
    """Largest all-1 axis-aligned rectangle in a 2D 0/1 array, via the
    standard per-row histogram-and-stack sweep. Returns (x, y, width,
    height) in mask coordinates."""
    n_rows, n_cols = mask.shape
    heights = np.zeros(n_cols, dtype=np.int64)

    best_area = 0
    best_rect = (0, 0, 0, 0)

    for row in range(n_rows):
        row_covered = mask[row] != 0
        heights = np.where(row_covered, heights + 1, 0)

        stack: list[tuple[int, int]] = []  # (start_col, height)
        for col in range(n_cols + 1):
            h = int(heights[col]) if col < n_cols else 0
            start = col
            while stack and stack[-1][1] >= h:
                stack_start, stack_height = stack.pop()
                width = col - stack_start
                area = stack_height * width
                if area > best_area:
                    best_area = area
                    top = row - stack_height + 1
                    best_rect = (stack_start, top, width, stack_height)
                start = stack_start
            stack.append((start, h))

    return best_rect


def largest_valid_rect(
    layout: Layout,
    frame_size: tuple[int, int],
    *,
    probe_long_edge: int = 2000,
    rectification: Rectification | None = None,
) -> tuple[int, int, int, int]:
    """Returns (x, y, width, height) in canvas pixels.

    Build a uint8 coverage mask on a canvas downscaled so its long edge is
    at most probe_long_edge, filling each frame's transformed quadrilateral
    with cv2.fillConvexPoly. Find the largest all-covered axis-aligned
    rectangle with the standard histogram-and-stack sweep. Scale the result
    back up, then shrink it by one probe cell on every side, so the
    recorded rectangle is always inside the true valid area and never
    larger than it.

    `rectification` reaches the corner mapping exactly as it does
    `solve_layout`."""
    canvas_width, canvas_height = layout.canvas_size
    probe_scale = min(1.0, probe_long_edge / max(canvas_width, canvas_height))

    probe_width = max(1, round(canvas_width * probe_scale))
    probe_height = max(1, round(canvas_height * probe_scale))

    mask = np.zeros((probe_height, probe_width), dtype=np.uint8)

    for placement in layout.placements:
        corners_canvas = frame_corners(placement, frame_size, rectification)
        corners_probe = np.round(corners_canvas * probe_scale).astype(np.int32)
        cv2.fillConvexPoly(mask, corners_probe, 1)

    probe_x, probe_y, probe_w, probe_h = _largest_all_covered_rectangle(mask)

    shrink = 1.0 / probe_scale
    full_x = probe_x / probe_scale
    full_y = probe_y / probe_scale
    full_right = (probe_x + probe_w) / probe_scale
    full_bottom = (probe_y + probe_h) / probe_scale

    x = math.ceil(full_x + shrink)
    y = math.ceil(full_y + shrink)
    right = math.floor(full_right - shrink)
    bottom = math.floor(full_bottom - shrink)

    result_width = max(0, right - x)
    result_height = max(0, bottom - y)

    return (x, y, result_width, result_height)
