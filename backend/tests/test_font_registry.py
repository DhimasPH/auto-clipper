"""SP4 G0: the subtitle font registry is the one list of fonts (spec 5.2)."""
import hashlib
import json
import struct
from pathlib import Path

FONTS = Path(__file__).resolve().parents[1] / "fonts"
REGISTRY_PATH = FONTS / "fonts.json"

EXPECTED_FAMILIES = {
    "Arimo", "Cousine", "Anton", "Montserrat", "Roboto",
    "Oswald", "Poppins", "Bebas Neue", "Permanent Marker",
}
SINGLE_WEIGHT = {"Anton", "Bebas Neue", "Permanent Marker"}


def _registry() -> dict:
    return json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))


def _tables(data: bytes) -> dict:
    count = struct.unpack(">H", data[4:6])[0]
    out = {}
    for i in range(count):
        tag, _checksum, offset, length = struct.unpack(">4sIII", data[12 + 16 * i:28 + 16 * i])
        out[tag.decode("latin-1")] = (offset, length)
    return out


def _face_facts(path: Path) -> dict:
    """Family (name id 1), style (2), PostScript name (6) and weight class, without fontTools."""
    data = path.read_bytes()
    tables = _tables(data)
    name_off, _ = tables["name"]
    _fmt, count, string_off = struct.unpack(">HHH", data[name_off:name_off + 6])
    names = {}
    for i in range(count):
        rec = data[name_off + 6 + 12 * i:name_off + 18 + 12 * i]
        platform, _enc, lang, name_id, length, offset = struct.unpack(">6H", rec)
        if platform == 3 and lang == 0x409 and name_id in (1, 2, 6):
            start = name_off + string_off + offset
            names[name_id] = data[start:start + length].decode("utf-16-be")
    os2_off, _ = tables["OS/2"]
    weight = struct.unpack(">H", data[os2_off + 4:os2_off + 6])[0]
    return {"family": names.get(1), "style": names.get(2), "postscript": names.get(6),
            "weight": weight, "variable": "fvar" in tables}


def _faces():
    for fam in _registry()["families"]:
        for weight in ("regular", "bold"):
            if fam[weight]:
                yield fam, weight, fam[weight]


def test_registry_lists_the_promised_families_and_default():
    reg = _registry()
    assert {f["family"] for f in reg["families"]} == EXPECTED_FAMILIES
    assert reg["default"] == "Arimo"
    aliases = {a: f["family"] for f in reg["families"] for a in f["aliases"]}
    assert aliases == {"Arial": "Arimo", "Courier New": "Cousine", "Impact": "Anton"}
    for fam in reg["families"]:
        assert (fam["bold"] is None) == (fam["family"] in SINGLE_WEIGHT), fam["family"]


def test_every_face_file_exists_and_matches_its_hash():
    for fam, _weight, face in _faces():
        path = FONTS / face["file"]
        assert path.is_file(), face["file"]
        assert hashlib.sha256(path.read_bytes()).hexdigest() == face["sha256"], face["file"]


def test_every_face_is_static_and_named_as_the_registry_says():
    for fam, weight, face in _faces():
        facts = _face_facts(FONTS / face["file"])
        assert facts["family"] == fam["family"], face["file"]
        assert facts["postscript"] == face["postscript"], face["file"]
        assert facts["style"] == ("Bold" if weight == "bold" else "Regular"), face["file"]
        assert facts["weight"] == (700 if weight == "bold" else 400), face["file"]
        assert not facts["variable"], face["file"]


def test_each_family_ships_its_license_file():
    for fam in _registry()["families"]:
        lic = FONTS / fam["license"]
        assert lic.is_file() and lic.stat().st_size > 1000, fam["license"]


def test_no_font_file_outside_the_registry():
    listed = {face["file"] for _f, _w, face in _faces()}
    assert {p.name for p in FONTS.glob("*.ttf")} == listed
