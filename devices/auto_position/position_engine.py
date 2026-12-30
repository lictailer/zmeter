"""Pure reference-map settings and translation registration. Coordinates are native."""
from dataclasses import asdict, dataclass, field
import math
import uuid

import numpy as np
from core.measurement_io import Channel, count, finite


class PositionStopped(RuntimeError):
    pass


class RegistrationRejected(ValueError):
    """The maps were compared, but the match failed an acceptance check.

    ``measured`` keeps what was measured (shift, correlation, overlap) so the
    panel and run.json can show why the run fell back.
    """

    def __init__(self, message, measured=None):
        super().__init__(message)
        self.measured = dict(measured or {})


# Plain-language names for the translation techniques, shown in the panel.
METHOD_LABELS = {
    "intensity": "Cross-correlation (recommended)",
    "normalized": "Sliding search (slower, small maps)",
    "phase": "Phase correlation (beta.5 default; can under-report small shifts)",
}
METHOD_HELP = {
    "intensity": "Compares the whole new map with the reference using an FFT cross-correlation, with subpixel refinement. Fast for any map size.",
    "normalized": "Slides the new map over the reference one pixel at a time inside the allowed shift and picks the best match. Robust, but slow for large maps.",
    "phase": "FFT phase correlation. On smooth maps it can report small shifts too low; kept for comparison with beta.5.",
}


def checkpoint(stop):
    if stop.is_set():
        raise PositionStopped("Auto-position stopped; outputs remain at their last completed commands")


# Every map row runs from the first to the last X point (like a normal scan),
# so a lagging input (for example a lock-in time constant) shifts all rows the
# same way. References saved before this change used alternating directions.
ROW_ORDER_ONE_DIRECTION = "one_direction"
ROW_ORDER_SERPENTINE = "serpentine"
ROW_ORDERS = (ROW_ORDER_ONE_DIRECTION, ROW_ORDER_SERPENTINE)


@dataclass(frozen=True)
class MapSettings:
    x: Channel = field(default_factory=lambda: Channel("nidaq", "AO0"))
    y: Channel = field(default_factory=lambda: Channel("nidaq", "AO1"))
    signal: Channel = field(default_factory=lambda: Channel("nidaq", "AI0"))
    x_unit: str = "V"
    y_unit: str = "V"
    x_min: float = -0.05
    x_max: float = 0.05
    y_min: float = -0.05
    y_max: float = 0.05
    x_points: int = 51
    y_points: int = 51
    # Extra wait after the first move of each row (X jumps back to the row
    # start and Y steps), like a scan level's start wait. Added to settle_s.
    row_start_wait_s: float = 0.0
    settle_s: float = 0.01
    samples: int = 1
    sample_interval_s: float = 0.01

    @property
    def xs(self):
        return np.linspace(self.x_min, self.x_max, self.x_points)

    @property
    def ys(self):
        return np.linspace(self.y_min, self.y_max, self.y_points)

    def validate(self):
        for ref in (self.x, self.y, self.signal):
            ref.validate()
        if self.x == self.y or self.signal in (self.x, self.y):
            raise ValueError("X, Y and the measured input must be distinct channels")
        for name in ("x", "y"):
            if finite(getattr(self, name + "_min"), name + " minimum") >= finite(getattr(self, name + "_max"), name + " maximum"):
                raise ValueError("Each map minimum must be below its maximum")
            if not getattr(self, name + "_unit").strip():
                raise ValueError("Specify X and Y native units")
            count(getattr(self, name + "_points"), name + " pixels", 7, 512)
        count(self.samples, "Input readings per pixel", 1, 1000)
        for name in ("row_start_wait_s", "settle_s", "sample_interval_s"):
            if finite(getattr(self, name), name) < 0:
                raise ValueError("Wait times must be nonnegative")

    def point(self, point):
        x, y = (finite(v, "Point coordinate") for v in point)
        if not self.x_min <= x <= self.x_max or not self.y_min <= y <= self.y_max:
            raise ValueError("The point must lie within the measured map rectangle")
        return x, y

    @classmethod
    def from_dict(cls, data):
        data = dict(data)
        for name in ("x", "y", "signal"):
            data[name] = Channel(**data[name])
        result = cls(**data)
        result.validate()
        return result


@dataclass(frozen=True)
class RegistrationSettings:
    method: str = "intensity"
    upsample: int = 20
    preprocessing: str = "intensity"
    smoothing_sigma: float = 0.0
    hann_window: bool = False
    # Largest accepted shift on each axis, as a percentage of that axis's map
    # span (field of view). 25 means a quarter of the map width/height.
    max_shift_percent: float = 25.0
    minimum_overlap: float = 0.5
    minimum_correlation: float = 0.6
    minimum_peak_margin: float = 0.01  # Bounded normalized-correlation method.

    def max_shift(self, geometry, axis):
        """Largest accepted shift along ``axis`` ("x" or "y") in native units."""
        span = getattr(geometry, axis + "_max") - getattr(geometry, axis + "_min")
        return self.max_shift_percent / 100.0 * span

    def validate(self, geometry):
        if self.method not in ("phase", "intensity", "normalized"):
            raise ValueError("Unknown translation registration method")
        if self.preprocessing not in ("intensity", "gradient"):
            raise ValueError("Unknown registration preprocessing")
        count(self.upsample, "Subpixel upsample factor", 1, 100)
        if type(self.hann_window) is not bool or not 0 <= finite(self.smoothing_sigma, "Smoothing sigma") <= 20:
            raise ValueError("Invalid smoothing/window option")
        if not 0 < finite(self.max_shift_percent, "Maximum shift (%)") < 50:
            raise ValueError("Maximum accepted shift must be above 0% and below 50% of the map size")
        if self.method == "normalized":
            lx, ly = search_limits(self, geometry)
            if (2 * ly + 1) * (2 * lx + 1) > 10000:
                raise ValueError("Sliding search would test more than 10000 shifts; lower the maximum shift (%), "
                                 "use fewer map pixels, or choose Cross-correlation")
        for name in ("minimum_overlap", "minimum_correlation", "minimum_peak_margin"):
            if not 0 <= finite(getattr(self, name), name) <= 1:
                raise ValueError(f"{name} must be between 0 and 1")
        if self.minimum_overlap == 0:
            raise ValueError("Minimum overlap must be positive")


@dataclass(frozen=True)
class PositionSettings:
    map: MapSettings = field(default_factory=MapSettings)
    registration: RegistrationSettings = field(default_factory=RegistrationSettings)
    point: tuple[float, float] = (0.0, 0.0)
    directory: str = ""
    # After each run the point becomes the center of this artificial channel.
    update_center: bool = False
    center_channel: str = ""

    def validate(self):
        self.map.validate()
        self.registration.validate(self.map)
        self.map.point(self.point)
        if not isinstance(self.directory, str):
            raise ValueError("Results directory must be text")
        if type(self.update_center) is not bool or not isinstance(self.center_channel, str):
            raise ValueError("The center setting must be a tick and the name of an artificial channel")
        if self.update_center and not self.center_channel:
            raise ValueError("Choose the artificial channel whose center is updated, or untick it")

    def to_dict(self):
        return {"schema_version": 1, **asdict(self)}

    @classmethod
    def from_dict(cls, data):
        # Setups saved before phase 2 U8 have no center setting.
        center = {key: data[key] for key in ("update_center", "center_channel") if key in data}
        if data.get("schema_version") != 1 or set(data) - set(center) != {
                "schema_version", "map", "registration", "point", "directory"}:
            raise ValueError("Auto-position setup schema 1 is required")
        registration = dict(data["registration"])
        # Setups saved before this patch store absolute max_shift_x/y limits.
        # They are dropped; the percentage limit (default 25%) applies instead.
        registration.pop("max_shift_x", None)
        registration.pop("max_shift_y", None)
        result = cls(MapSettings.from_dict(data["map"]), RegistrationSettings(**registration),
                     tuple(data["point"]), data["directory"], **center)
        result.validate()
        return result


@dataclass(frozen=True)
class ReferenceMap:
    geometry: MapSettings
    point: tuple[float, float]
    image: np.ndarray
    reference_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    # How the map rows were scanned. Files without the key were acquired with
    # alternating row directions (before every row ran first to last point).
    row_order: str = ROW_ORDER_ONE_DIRECTION

    def validate(self):
        self.geometry.validate()
        self.geometry.point(self.point)
        image = valid_image(self.image)
        if image.shape != (self.geometry.y_points, self.geometry.x_points):
            raise ValueError("Reference image dimensions do not match its map geometry")

    def to_dict(self):
        return {"schema_version": 1, "reference_id": self.reference_id,
                "map": asdict(self.geometry), "point": list(self.point), "image": self.image.tolist(),
                "row_order": self.row_order}

    @classmethod
    def from_dict(cls, data):
        keys = {"schema_version", "reference_id", "map", "point", "image"}
        if data.get("schema_version") != 1 or not keys <= set(data) <= keys | {"row_order"}:
            raise ValueError("Reference map schema 1 is required; old MAT prototype files are not imported")
        row_order = data.get("row_order", ROW_ORDER_SERPENTINE)
        if row_order not in ROW_ORDERS:
            raise ValueError(f"Unknown reference row order: {row_order!r}")
        image = np.asarray(data["image"], dtype=float)
        result = cls(MapSettings.from_dict(data["map"]), tuple(data["point"]), image, str(data["reference_id"]),
                     row_order)
        result.validate()
        image.setflags(write=False)
        return result


def search_limits(settings, geometry):
    """Whole-pixel search half-widths (X, Y) for the sliding search."""
    dx = (geometry.x_max - geometry.x_min) / (geometry.x_points - 1)
    dy = (geometry.y_max - geometry.y_min) / (geometry.y_points - 1)
    return (math.floor(settings.max_shift(geometry, "x") / dx + 1e-9),
            math.floor(settings.max_shift(geometry, "y") / dy + 1e-9))


def valid_image(data):
    image = np.asarray(data, dtype=float)
    if image.ndim != 2 or min(image.shape) < 7 or not np.isfinite(image).all():
        raise ValueError("Registration needs finite 2D maps of at least 7 by 7 pixels")
    if np.ptp(image) == 0 or image.std() == 0:
        raise ValueError("The map is flat; there are no features to register")
    return image


def _preprocess(image, settings):
    from scipy.ndimage import gaussian_filter
    image = valid_image(image).copy()
    if settings.smoothing_sigma:
        image = gaussian_filter(image, settings.smoothing_sigma)
    if settings.preprocessing == "gradient":
        dy, dx = np.gradient(image)
        image = np.hypot(dx, dy)
    valid_image(image)
    return (image - image.mean()) / image.std()


def _correlation(reference, moving):
    a, b = reference - reference.mean(), moving - moving.mean()
    denominator = np.linalg.norm(a) * np.linalg.norm(b)
    return float(np.dot(a, b) / denominator) if denominator > 0 else -1.0


def _overlap_score(reference, moving, sy, sx):
    from scipy.ndimage import shift
    aligned = shift(moving, (sy, sx), order=1, mode="constant", cval=np.nan, prefilter=False)
    mask = np.isfinite(aligned)
    overlap = float(mask.mean())
    correlation = _correlation(reference[mask], aligned[mask]) if mask.sum() >= 9 else -1.0
    return correlation, overlap


def _normalized_search(reference, moving, limits, settings, stop):
    ly, lx = limits
    if (2 * ly + 1) * (2 * lx + 1) > 10000:
        raise ValueError("Normalized search exceeds 10000 candidate translations; reduce shift bounds or map resolution")
    scores = np.full((2 * ly + 1, 2 * lx + 1), -np.inf)
    ny, nx = reference.shape
    for row, sy in enumerate(range(-ly, ly + 1)):
        checkpoint(stop)
        ry, my = slice(max(0, sy), min(ny, ny + sy)), slice(max(0, -sy), min(ny, ny - sy))
        for col, sx in enumerate(range(-lx, lx + 1)):
            checkpoint(stop)
            rx, mx = slice(max(0, sx), min(nx, nx + sx)), slice(max(0, -sx), min(nx, nx - sx))
            a, b = reference[ry, rx], moving[my, mx]
            if a.size / reference.size >= settings.minimum_overlap:
                scores[row, col] = _correlation(a.ravel(), b.ravel())
    row, col = np.unravel_index(np.argmax(scores), scores.shape)
    others = scores.copy()
    others[max(0, row - 1):row + 2, max(0, col - 1):col + 2] = -np.inf
    if np.isfinite(others).any() and scores[row, col] - np.max(others) < settings.minimum_peak_margin:
        raise RegistrationRejected("Sliding-search peak is ambiguous; the map may lack distinct features")
    def refine(values, index):
        if not 0 < index < len(values) - 1:
            return 0.0
        a, b, c = values[index - 1:index + 2]
        denominator = a - 2 * b + c
        return float(np.clip(0.5 * (a - c) / denominator, -0.5, 0.5)) if np.isfinite([a, b, c]).all() and denominator < 0 else 0.0
    return row - ly + refine(scores[:, col], row), col - lx + refine(scores[row], col)


@dataclass(frozen=True)
class PositionResult:
    alignment_y_pixels: float
    alignment_x_pixels: float
    shift_x: float
    shift_y: float
    point: tuple[float, float]
    correlation: float
    overlap: float


def register_maps(reference, current, settings, stop):
    reference.validate()
    geometry = reference.geometry
    settings.validate(geometry)
    if np.shape(current) != reference.image.shape:
        raise ValueError("Current and reference maps must have identical grids")
    a, b = _preprocess(reference.image, settings), _preprocess(current, settings)
    dx = (geometry.x_max - geometry.x_min) / (geometry.x_points - 1)
    dy = (geometry.y_max - geometry.y_min) / (geometry.y_points - 1)
    checkpoint(stop)
    if settings.method == "normalized":
        lx, ly = search_limits(settings, geometry)
        sy, sx = _normalized_search(a, b, (ly, lx), settings, stop)
    else:
        from skimage.registration import phase_cross_correlation
        aa, bb = a, b
        if settings.hann_window:
            window = np.hanning(a.shape[0])[:, None] * np.hanning(a.shape[1])[None, :]
            aa, bb = a * window, b * window
        (sy, sx), _, _ = phase_cross_correlation(aa, bb, upsample_factor=settings.upsample,
                                               normalization="phase" if settings.method == "phase" else None)
    sy, sx = finite(sy, "Y alignment shift"), finite(sx, "X alignment shift")
    checkpoint(stop)
    # Registration reports the shift APPLIED TO THE IMAGE to align it. Feature
    # drift, and hence the required native-coordinate target change, is opposite.
    shift_x, shift_y = -sx * dx, -sy * dy
    correlation, overlap = _overlap_score(a, b, sy, sx)
    measured = {"shift_x": shift_x, "shift_y": shift_y, "correlation": correlation, "overlap": overlap}
    for axis, value in (("x", shift_x), ("y", shift_y)):
        limit = settings.max_shift(geometry, axis)
        if abs(value) > limit + 1e-12:
            unit = getattr(geometry, axis + "_unit")
            raise RegistrationRejected(
                f"Shift {axis.upper()} {value:+.4g} {unit} is larger than the limit \u00b1{limit:.4g} {unit} "
                f"({settings.max_shift_percent:g}% of the map)", measured)
    if overlap < settings.minimum_overlap:
        raise RegistrationRejected(f"Overlap {overlap:.3f} is below the minimum {settings.minimum_overlap:g}", measured)
    if correlation < settings.minimum_correlation:
        raise RegistrationRejected(
            f"Match correlation {correlation:.3f} is below the minimum {settings.minimum_correlation:g}", measured)
    try:
        point = geometry.point((reference.point[0] + shift_x, reference.point[1] + shift_y))
    except ValueError as exc:
        raise RegistrationRejected(f"Corrected point is outside the map ({exc})", measured) from exc
    return PositionResult(sy, sx, shift_x, shift_y, point, correlation, overlap)
