"""Builds the metadata an exported file carries, as box payloads.

The extended-metadata editing feature's one rule about deliverables:
metadata lives in the database and reaches a file only at export. This
module is that moment.

Since the export became a JPEG XL write, there is no second pass: JPEG XL
takes metadata as boxes at encode time, so nothing is reopened or
rewritten. The exporters' base write carries the pixels, the ICC profile
and the boxes; this module *builds* the two box payloads:

- `build_exif` — a little-endian TIFF stream: IFD0 with
  `ImageDescription` (270) and `Model` (272, the roll's camera), plus the
  nested EXIF IFD with `DateTimeOriginal` (36867), `SubSecTimeOriginal`
  (37521), `LensModel` (42036), `FocalLength` (37386, RATIONAL — the first
  `<n>mm` in the lens label; none for a zoom range or a label without
  millimetres) and `ISOSpeedRatings` (34855, SHORT — only
  when the roll's ISO text is a plain integer 1..65535, optionally
  prefixed `ISO`; anything else is left to the XMP). Built with
  `tifftools` over an in-memory 1x1 placeholder image — readers take the
  tags from IFD0 and ignore the strip — because hand-rolling nested-IFD
  offsets by hand is the fiddliest part of this and there is no reason
  to do it.
- `build_xmp` — the XMP packet: `dc:description` (the caption),
  `dc:subject` (a `Film: <stock>` keyword, when the roll's film is set),
  `photoshop:City`, `photoshop:State`, the roll's `negativespace:film` and
  `negativespace:iso` (verbatim text, when set), and the
  `negativespace:provenance` record (the file's interpretability record —
  what the published TIFF's `ImageDescription` JSON used to carry, plus
  what the render actually did).

Effective values follow the live-fallback rule: the negative's explicit
value (when defined — `None`, empty and whitespace-only are not), else the
roll's; `camera`, `film` and `iso` are roll-only and always the roll's. A
field nobody set writes nothing at all — no empty placeholders in the
output file, and no Exif box when nothing is set.
"""

from __future__ import annotations

import dataclasses
import datetime
import io
import json
import re
from xml.sax.saxutils import escape

import numpy as np
import tifffile
import tifftools
from tifftools.constants import Tag

from negative_space.roll_manifest import (
    NegativeRecord,
    RollManifest,
    effective_metadata,
)

# IFD0 tag codes not already named in tiff_exif (which curates the nested
# EXIF IFD for the stitch pipeline's own two-pass write).
MODEL = 272
XMP_DESCRIPTION = 700

DATE_TIME_ORIGINAL = 36867
SUBSEC_TIME_ORIGINAL = 37521
LENS_MODEL = 42036
ISO_SPEED_RATINGS = 34855
FOCAL_LENGTH = 37386
OFFSET_TIME_ORIGINAL = 36881
GPS_IFD_POINTER = 34853

# GPS IFD tags.
GPS_VERSION_ID = 0
GPS_LATITUDE_REF = 1
GPS_LATITUDE = 2
GPS_LONGITUDE_REF = 3
GPS_LONGITUDE = 4
GPS_H_POSITIONING_ERROR = 31

_ISO_PATTERN = re.compile(r"(?:ISO\s*)?(\d{1,5})", re.IGNORECASE)

# A focal length in a lens label: a number of millimetres (`50mm`,
# `52.5 mm`). A zoom range (`24-70mm`, `24 to 70mm`) has no single focal
# length, so it is matched separately and rejected.
_FOCAL_PATTERN = re.compile(r"(?<![\d.])(\d{1,4}(?:\.\d{1,2})?)\s*mm\b", re.IGNORECASE)
_ZOOM_PATTERN = re.compile(
    r"\d+(?:\.\d+)?\s*(?:mm)?\s*(?:-|\u2013|\u2014|to)\s*\d+(?:\.\d+)?\s*mm\b",
    re.IGNORECASE,
)

# The provenance record's namespace: a JSON string in a
# `negativespace:provenance` property — what makes an exported file
# interpretable without the database.
NEGATIVE_SPACE_NS = "http://negativespace.local/ns/1.0/"
IPTC_CORE_NS = "http://iptc.org/std/Iptc4xmpCore/1.0/xmlns/"
EXIF_NS = "http://ns.adobe.com/exif/1.0/"

# The XMP keyword (`dc:subject`) carrying the roll's film stock, which
# Lightroom shows and filters on: `Film: Kodak Tri-X 400`.
FILM_KEYWORD_PREFIX = "Film: "

_OFFSET_PATTERN = re.compile(r"[+-]\d{2}:\d{2}")
_SECONDS_DENOMINATOR = 10000


@dataclasses.dataclass(frozen=True)
class ExportMetadata:
    """The metadata one exported file should carry, already resolved to
    effective values. `None` fields are omitted from the file entirely."""

    camera: str | None = None
    lens: str | None = None
    city: str | None = None
    state: str | None = None
    caption: str | None = None
    film: str | None = None
    iso: str | None = None
    # The intended capture time, parsed from the manifest's ISO string.
    date_time_original: datetime.datetime | None = None
    # Frame log import: the logged UTC offset (`±HH:MM`; only carried when
    # the logged time is what DateTimeOriginal holds), the place, and uids.
    offset_time_original: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    gps_accuracy_m: float | None = None
    location_name: str | None = None
    address: str | None = None
    framelog_roll_uid: str | None = None
    framelog_frame_uid: str | None = None

    @property
    def has_any(self) -> bool:
        return any(
            getattr(self, field.name) is not None for field in dataclasses.fields(self)
        )


def parse_iso(text: str | None) -> int | None:
    """The EXIF `ISOSpeedRatings` value for a free-text ISO, or `None`.
    Accepts a plain integer (`"400"`) or one with an `ISO` prefix
    (`"ISO 400"`); anything else (`"400/27"`, `"pushed to 1600"`, `"0"`,
    `"70000"`) yields `None` and so no EXIF tag — the text still reaches
    the XMP."""
    if text is None:
        return None
    match = _ISO_PATTERN.fullmatch(text.strip())
    if match is None:
        return None
    value = int(match.group(1))
    return value if 1 <= value <= 65535 else None


def parse_focal_length(lens: str | None) -> tuple[int, int] | None:
    """The EXIF `FocalLength` RATIONAL (numerator, denominator, in mm) for
    a free-text lens label, or `None`. Takes the first `<number>mm` in the
    label (`"Nikkor 105mm f/2.5"` -> 105/1, `"52.5mm"` -> 525/10); the
    aperture (`f/1.4`) is never mistaken for it. A zoom range
    (`"24-70mm f/2.8"`), a label without a millimetre figure, and a zero
    yield `None` — no tag rather than a guess."""
    if lens is None or _ZOOM_PATTERN.search(lens):
        return None
    match = _FOCAL_PATTERN.search(lens)
    if match is None:
        return None
    text = match.group(1)
    whole, _, fraction = text.partition(".")
    denominator = 10 ** len(fraction)
    numerator = int(whole + fraction)
    if numerator == 0:
        return None
    return numerator, denominator


def export_metadata_for(
    manifest: RollManifest, negative: NegativeRecord
) -> ExportMetadata:
    """Resolves the roll/negative live fallback into one export record."""
    effective = effective_metadata(manifest.metadata, negative.metadata)
    intended_text = negative.capture_time.intended_datetime_original
    try:
        date_time_original = (
            datetime.datetime.fromisoformat(intended_text) if intended_text else None
        )
    except ValueError:
        date_time_original = None
    capture = negative.capture_time
    offset = (
        capture.logged_offset
        if capture.logged_datetime_original and capture.logged_offset
        else None
    )
    if offset is not None and not _OFFSET_PATTERN.fullmatch(offset):
        offset = None
    place = negative.place
    has_fix = place.latitude is not None and place.longitude is not None
    return ExportMetadata(
        offset_time_original=offset,
        latitude=place.latitude if has_fix else None,
        longitude=place.longitude if has_fix else None,
        gps_accuracy_m=place.gps_accuracy_m if has_fix else None,
        location_name=place.location_name or None,
        address=place.address or None,
        framelog_roll_uid=manifest.metadata.framelog_roll_uid or None,
        framelog_frame_uid=negative.framelog_frame_uid or None,
        camera=effective.get("camera"),
        lens=effective.get("lens"),
        city=effective.get("city"),
        state=effective.get("state"),
        caption=effective.get("caption"),
        film=effective.get("film"),
        iso=effective.get("iso"),
        date_time_original=date_time_original,
    )


def _xmp_coordinate(value: float, hemispheres: str) -> str:
    """XMP GPS coordinate text, `DDD,MM.mmmmmK` (e.g. `41,52.6860N`)."""
    ref = hemispheres[0] if value >= 0 else hemispheres[1]
    degrees, minutes = _split_minutes(abs(value))
    return f"{degrees},{minutes:.5f}{ref}"


def _split_minutes(absolute: float) -> tuple[int, float]:
    degrees = int(absolute)
    minutes = round((absolute - degrees) * 60, 5)
    if minutes >= 60:
        degrees, minutes = degrees + 1, 0.0
    return degrees, minutes


def _xmp_packet(metadata: ExportMetadata, provenance: dict) -> str:
    """The XMP packet: the fields XMP (not EXIF) is the home of, plus the
    `negativespace:provenance` record. The provenance is always present — it
    is what makes the file interpretable without the database — while the
    user-set fields appear only when set. `dc:description` is an `Alt`
    container with the `x-default` language item, as photo managers
    expect."""
    subject = ""
    if metadata.film is not None:
        subject = (
            "<dc:subject><rdf:Bag>"
            f"<rdf:li>{escape(FILM_KEYWORD_PREFIX + metadata.film)}</rdf:li>"
            "</rdf:Bag></dc:subject>"
        )
    description_items = ""
    if metadata.caption is not None:
        description_items = (
            "<dc:description><rdf:Alt>"
            f'<rdf:li xml:lang="x-default">{escape(metadata.caption)}</rdf:li>'
            "</rdf:Alt></dc:description>"
        )
    city = (
        f"<photoshop:City>{escape(metadata.city)}</photoshop:City>"
        if metadata.city is not None
        else ""
    )
    state = (
        f"<photoshop:State>{escape(metadata.state)}</photoshop:State>"
        if metadata.state is not None
        else ""
    )
    film = (
        f"<negativespace:film>{escape(metadata.film)}</negativespace:film>"
        if metadata.film is not None
        else ""
    )
    iso = (
        f"<negativespace:iso>{escape(metadata.iso)}</negativespace:iso>"
        if metadata.iso is not None
        else ""
    )
    location = (
        f"<Iptc4xmpCore:Location>{escape(metadata.location_name)}</Iptc4xmpCore:Location>"
        if metadata.location_name is not None
        else ""
    )
    gps = ""
    if metadata.latitude is not None and metadata.longitude is not None:
        gps = (
            f"<exif:GPSLatitude>{_xmp_coordinate(metadata.latitude, 'NS')}"
            "</exif:GPSLatitude>"
            f"<exif:GPSLongitude>{_xmp_coordinate(metadata.longitude, 'EW')}"
            "</exif:GPSLongitude>"
        )
    framelog = "".join(
        f"<negativespace:{name}>{escape(value)}</negativespace:{name}>"
        for name, value in (
            ("address", metadata.address),
            ("framelogRollUid", metadata.framelog_roll_uid),
            ("framelogFrameUid", metadata.framelog_frame_uid),
        )
        if value is not None
    )
    extra_namespaces = ""
    if location:
        extra_namespaces += f'xmlns:Iptc4xmpCore="{IPTC_CORE_NS}" '
    if gps:
        extra_namespaces += f'xmlns:exif="{EXIF_NS}" '
    provenance_items = (
        f"<negativespace:provenance>{escape(json.dumps(provenance, sort_keys=True))}"
        "</negativespace:provenance>"
    )
    return (
        '<?xpacket begin="" id="W5M0MpCehiHzreSzNTczkc9d"?>'
        '<x:xmpmeta xmlns:x="adobe:ns:meta/">'
        '<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
        '<rdf:Description rdf:about="" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'xmlns:photoshop="http://ns.adobe.com/photoshop/1.0/" '
        f"{extra_namespaces}"
        f'xmlns:negativespace="{NEGATIVE_SPACE_NS}">'
        f"{description_items}{subject}{city}{state}{location}{gps}{film}{iso}"
        f"{framelog}{provenance_items}"
        "</rdf:Description>"
        "</rdf:RDF>"
        "</x:xmpmeta>"
        '<?xpacket end="w"?>'
    )


def build_xmp(metadata: ExportMetadata, provenance: dict) -> bytes:
    """The `xml ` box's payload: the XMP packet, UTF-8 bytes."""
    return _xmp_packet(metadata, provenance).encode("utf-8")


def _dms_rationals(value: float) -> list[int]:
    """Flat RATIONAL[3] (numerator, denominator pairs): whole degrees,
    whole minutes, then seconds over 10000 so precision survives."""
    absolute = abs(value)
    degrees = int(absolute)
    minutes = int((absolute - degrees) * 60)
    seconds = round((absolute - degrees - minutes / 60) * 3600 * _SECONDS_DENOMINATOR)
    if seconds >= 60 * _SECONDS_DENOMINATOR:
        seconds -= 60 * _SECONDS_DENOMINATOR
        minutes += 1
    if minutes >= 60:
        minutes -= 60
        degrees += 1
    return [degrees, 1, minutes, 1, seconds, _SECONDS_DENOMINATOR]


def _gps_ifd_tags(metadata: ExportMetadata) -> dict[int, dict]:
    """The GPS IFD, in ascending tag order (a TIFF requirement). Empty
    unless both coordinates are set."""
    if metadata.latitude is None or metadata.longitude is None:
        return {}
    ascii_type = tifftools.Datatype.ASCII
    rational = tifftools.Datatype.RATIONAL
    tags: dict[int, dict] = {
        GPS_VERSION_ID: {
            "data": [2, 3, 0, 0],
            "datatype": tifftools.Datatype.BYTE,
        },
        GPS_LATITUDE_REF: {
            "data": "N" if metadata.latitude >= 0 else "S",
            "datatype": ascii_type,
        },
        GPS_LATITUDE: {"data": _dms_rationals(metadata.latitude), "datatype": rational},
        GPS_LONGITUDE_REF: {
            "data": "E" if metadata.longitude >= 0 else "W",
            "datatype": ascii_type,
        },
        GPS_LONGITUDE: {
            "data": _dms_rationals(metadata.longitude),
            "datatype": rational,
        },
    }
    if metadata.gps_accuracy_m is not None:
        tags[GPS_H_POSITIONING_ERROR] = {
            "data": [round(metadata.gps_accuracy_m * 100), 100],
            "datatype": rational,
        }
    return dict(sorted(tags.items()))


def _exif_ifd_tags(metadata: ExportMetadata) -> dict[int, dict]:
    tags: dict[int, dict] = {}
    if metadata.date_time_original is not None:
        tags[DATE_TIME_ORIGINAL] = {
            "data": metadata.date_time_original.strftime("%Y:%m:%d %H:%M:%S"),
            "datatype": tifftools.Datatype.ASCII,
        }
        if metadata.date_time_original.microsecond:
            digits = f"{metadata.date_time_original.microsecond:06d}".rstrip("0")
            tags[SUBSEC_TIME_ORIGINAL] = {
                "data": digits,
                "datatype": tifftools.Datatype.ASCII,
            }
    if metadata.lens is not None:
        tags[LENS_MODEL] = {
            "data": metadata.lens,
            "datatype": tifftools.Datatype.ASCII,
        }
    focal_length = parse_focal_length(metadata.lens)
    if focal_length is not None:
        tags[FOCAL_LENGTH] = {
            "data": list(focal_length),
            "datatype": tifftools.Datatype.RATIONAL,
        }
    iso = parse_iso(metadata.iso)
    if iso is not None:
        tags[ISO_SPEED_RATINGS] = {
            "data": [iso],
            "datatype": tifftools.Datatype.SHORT,
        }
    if metadata.offset_time_original is not None:
        tags[OFFSET_TIME_ORIGINAL] = {
            "data": metadata.offset_time_original,
            "datatype": tifftools.Datatype.ASCII,
        }
    return dict(sorted(tags.items()))


def build_exif(metadata: ExportMetadata) -> bytes:
    """The `Exif` box's payload: a little-endian TIFF stream whose IFD0
    carries `ImageDescription` (the caption, only when set) and `Model`, with the nested EXIF IFD
    beside them. `tifftools` builds it over an in-memory 1x1 placeholder
    image — the tags live in IFD0, and readers of the box ignore the
    strip. Same tags, same effective-value fallback rules, and the same
    "a field nobody set writes nothing" behaviour as the TIFF-era second
    pass."""
    buffer = io.BytesIO()
    tifffile.imwrite(buffer, [[0]], dtype=np.uint8)
    buffer.seek(0)
    info = tifftools.read_tiff(buffer)
    add_metadata_tags(info["ifds"][0], metadata)
    out = io.BytesIO()
    tifftools.write_tiff(info, out)
    return out.getvalue()


def add_metadata_tags(ifd0: dict, metadata: ExportMetadata) -> None:
    """Sets `ImageDescription` (the caption), `Model`, and the nested EXIF and
    GPS IFDs on a `tifftools` IFD0 in place — the shared body of `build_exif`'s
    in-memory Exif box and a TIFF export's own IFD0. A field nobody set
    writes nothing."""
    # ImageDescription is the user's caption and nothing else: no caption,
    # no tag (a base TIFF's placeholder description is removed).
    if metadata.caption is not None:
        ifd0["tags"][270] = {
            "data": metadata.caption,
            "datatype": tifftools.Datatype.ASCII,
        }
    else:
        ifd0["tags"].pop(270, None)
    if metadata.camera is not None:
        ifd0["tags"][MODEL] = {
            "data": metadata.camera,
            "datatype": tifftools.Datatype.ASCII,
        }
    exif_tags = _exif_ifd_tags(metadata)
    if exif_tags:
        exif_ifd = {"tags": exif_tags, "ifds": []}
        ifd0["tags"][Tag.ExifIFD.value] = {
            "ifds": [[exif_ifd]],
            "datatype": tifftools.Datatype.LONG,
        }
    gps_tags = _gps_ifd_tags(metadata)
    if gps_tags:
        ifd0["tags"][GPS_IFD_POINTER] = {
            "ifds": [[{"tags": gps_tags, "ifds": []}]],
            "datatype": tifftools.Datatype.LONG,
        }
