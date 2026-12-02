"""Builds backend/fonts from pinned Google Fonts sources (SP4 spec 5.2).

Developer tool, never run by the app. Needs network access and
`pip install -r scripts/requirements-fonts.txt`.

    python scripts/build_fonts.py

Variable fonts are cut into static Regular (400) and Bold (700) files with
explicit names, because libass picks a face by family + weight and fakes bold
when only a Regular file exists. Output is deterministic (no timestamp update).
"""
import hashlib
import io
import json
import sys
import urllib.request
from pathlib import Path

from fontTools.ttLib import TTFont
from fontTools.varLib import instancer

COMMIT = "5026800714d07231937d92eb4cceabf06e05d74e"
RAW = f"https://raw.githubusercontent.com/google/fonts/{COMMIT}/"
ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "backend" / "fonts"
DEFAULT = "Arimo"

# "variable": cut 400 and 700 from this file. "static": copy these files as they are.
FAMILIES = [
    {"family": "Arimo", "dir": "ofl/arimo", "license": "OFL.txt", "aliases": ["Arial"],
     "variable": "Arimo[wght].ttf"},
    {"family": "Cousine", "dir": "ofl/cousine", "license": "OFL.txt", "aliases": ["Courier New"],
     "static": {"regular": "Cousine-Regular.ttf", "bold": "Cousine-Bold.ttf"}},
    {"family": "Anton", "dir": "ofl/anton", "license": "OFL.txt", "aliases": ["Impact"],
     "static": {"regular": "Anton-Regular.ttf"}},
    {"family": "Montserrat", "dir": "ofl/montserrat", "license": "OFL.txt", "aliases": [],
     "variable": "Montserrat[wght].ttf"},
    {"family": "Roboto", "dir": "ofl/roboto", "license": "OFL.txt", "aliases": [],
     "variable": "Roboto[wdth,wght].ttf", "fixed_axes": {"wdth": 100}},
    {"family": "Oswald", "dir": "ofl/oswald", "license": "OFL.txt", "aliases": [],
     "variable": "Oswald[wght].ttf"},
    {"family": "Poppins", "dir": "ofl/poppins", "license": "OFL.txt", "aliases": [],
     "static": {"regular": "Poppins-Regular.ttf", "bold": "Poppins-Bold.ttf"}},
    {"family": "Bebas Neue", "dir": "ofl/bebasneue", "license": "OFL.txt", "aliases": [],
     "static": {"regular": "BebasNeue-Regular.ttf"}},
    {"family": "Permanent Marker", "dir": "apache/permanentmarker", "license": "LICENSE.txt", "aliases": [],
     "static": {"regular": "PermanentMarker-Regular.ttf"}},
]


def fetch(path: str) -> bytes:
    url = RAW + path.replace("[", "%5B").replace("]", "%5D")
    req = urllib.request.Request(url, headers={"User-Agent": "AutoClipper-FontBuild"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read()


def set_static_names(font: TTFont, family: str, style: str) -> None:
    ps_family = family.replace(" ", "")
    name = font["name"]
    name.removeNames(platformID=1)
    for name_id in (16, 17, 21, 22, 25):
        name.removeNames(nameID=name_id)
    full = family if style == "Regular" else f"{family} {style}"
    values = {1: family, 2: style, 3: f"{ps_family}-{style};{COMMIT[:7]}", 4: full, 6: f"{ps_family}-{style}"}
    for name_id, value in values.items():
        name.setName(value, name_id, 3, 1, 0x409)
    os2 = font["OS/2"]
    os2.usWeightClass = 700 if style == "Bold" else 400
    os2.fsSelection &= ~((1 << 0) | (1 << 5) | (1 << 6))
    os2.fsSelection |= (1 << 5) if style == "Bold" else (1 << 6)
    font["head"].macStyle = 1 if style == "Bold" else 0
    if "STAT" in font:
        del font["STAT"]


def save(font: TTFont, path: Path) -> None:
    font.recalcTimestamp = False
    font.save(str(path))


def postscript_name(path: Path) -> str:
    return TTFont(str(path))["name"].getDebugName(6)


def face_entry(path: Path) -> dict:
    return {"file": path.name, "postscript": postscript_name(path),
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def build_family(spec: dict) -> dict:
    family = spec["family"]
    ps_family = family.replace(" ", "")
    faces = {"regular": None, "bold": None}
    if "variable" in spec:
        source = fetch(f"{spec['dir']}/{spec['variable']}")
        for weight, style in (("regular", "Regular"), ("bold", "Bold")):
            axes = {"wght": 700 if style == "Bold" else 400, **spec.get("fixed_axes", {})}
            static = instancer.instantiateVariableFont(TTFont(io.BytesIO(source)), axes)
            set_static_names(static, family, style)
            path = OUT / f"{ps_family}-{style}.ttf"
            save(static, path)
            faces[weight] = face_entry(path)
    else:
        for weight, filename in spec["static"].items():
            path = OUT / f"{ps_family}-{'Bold' if weight == 'bold' else 'Regular'}.ttf"
            path.write_bytes(fetch(f"{spec['dir']}/{filename}"))
            faces[weight] = face_entry(path)
    license_name = f"{ps_family}-{Path(spec['license']).stem}.txt"
    (OUT / "licenses" / license_name).write_bytes(fetch(f"{spec['dir']}/{spec['license']}"))
    return {"family": family, "aliases": spec["aliases"], "license": f"licenses/{license_name}", **faces}


def main() -> int:
    (OUT / "licenses").mkdir(parents=True, exist_ok=True)
    for old in OUT.glob("*.ttf"):
        old.unlink()
    registry = {
        "source": {"repo": "google/fonts", "commit": COMMIT},
        "default": DEFAULT,
        "families": [build_family(spec) for spec in FAMILIES],
    }
    (OUT / "fonts.json").write_text(json.dumps(registry, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    sys.stdout.write(f"Wrote {len(registry['families'])} families to {OUT}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
