"""SP4 G0: a real FFmpeg + libass run picks the registry file for every face (spec 5.3)."""
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from backend import font_registry
from backend.crop_utils import words_to_standard_ass

ROOT = Path(__file__).resolve().parents[2]
REGISTRY = json.loads((Path(font_registry.FONTS_DIR) / "fonts.json").read_text(encoding="utf-8"))
SELECT = re.compile(r"fontselect: \((?P<requested>[^,]+), (?P<weight>\d+), \d+\) -> (?P<postscript>[^,]+),")


def _ffmpeg():
    local = ROOT / "node_modules" / "ffmpeg-static" / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
    return str(local) if local.exists() else shutil.which("ffmpeg")


FFMPEG = _ffmpeg()
pytestmark = pytest.mark.skipif(FFMPEG is None, reason="FFmpeg not available")


def _selected_faces(tmp_path: Path, subtitle_config: dict) -> set:
    words = [{"word": "Halo", "start": 0.0, "end": 0.8}]
    ass = words_to_standard_ass(words, 320, 568, clip_start=0.0, clip_end=1.0, subtitle_config=subtitle_config)
    (tmp_path / "t.ass").write_text(ass, encoding="utf-8")
    vf = f"ass='t.ass':fontsdir='{font_registry.ass_fontsdir_value()}'"
    result = subprocess.run(
        [FFMPEG, "-hide_banner", "-loglevel", "verbose", "-f", "lavfi", "-i", "color=c=black:s=320x568:d=1",
         "-vf", vf, "-frames:v", "1", "-f", "null", "-"],
        cwd=tmp_path, capture_output=True, text=True, timeout=120,
    )
    found = {m.group("postscript").strip() for m in SELECT.finditer(result.stderr)}
    assert found, result.stderr[-3000:]
    return found


FACES = [
    (fam["family"], weight, fam[weight]["postscript"])
    for fam in REGISTRY["families"] for weight in ("regular", "bold") if fam[weight]
]


@pytest.mark.parametrize("family,weight,postscript", FACES)
def test_each_registry_face_renders_from_the_bundled_file(tmp_path, family, weight, postscript):
    cfg = {"style": "standard", "font_family": family, "font_weight": "bold" if weight == "bold" else "normal"}
    assert _selected_faces(tmp_path, cfg) == {postscript}


def test_a_stored_arial_choice_renders_arimo_bold(tmp_path):
    cfg = {"style": "standard", "font_family": "Arial", "font_weight": "bold"}
    assert _selected_faces(tmp_path, cfg) == {"Arimo-Bold"}


def test_a_stored_impact_choice_renders_anton_without_fake_bold(tmp_path):
    cfg = {"style": "standard", "font_family": "Impact", "font_weight": "bold"}
    assert _selected_faces(tmp_path, cfg) == {"Anton-Regular"}
