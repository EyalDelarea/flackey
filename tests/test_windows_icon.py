"""packaging/Flackey.ico is made by hand from app-icon.png, so a Windows build needs no image library."""
import hashlib
import struct
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# The app-icon.png that Flackey.ico was made from. After changing the PNG, make the .ico again from the
# repository root and update this hash:
#   uv run --isolated --no-project --with pillow python -c "from PIL import Image; \
#     Image.open('src/flackey/assets/app-icon.png').convert('RGBA').save('packaging/Flackey.ico', \
#     sizes=[(s, s) for s in (16, 24, 32, 48, 64, 128, 256)])"
MADE_FROM = "d3165ac7e9652717c174d1d1b6498e65d0238fe59271bb4827781dc7f8e64b95"


def test_the_ico_was_made_from_the_current_app_icon():
    png = (ROOT / "src" / "flackey" / "assets" / "app-icon.png").read_bytes()
    assert hashlib.sha256(png).hexdigest() == MADE_FROM, "app-icon.png changed: make packaging/Flackey.ico again"


def test_the_ico_has_every_size_windows_asks_for():
    ico = (ROOT / "packaging" / "Flackey.ico").read_bytes()
    reserved, kind, count = struct.unpack_from("<HHH", ico)
    assert (reserved, kind) == (0, 1)
    # A directory entry stores 256 as 0.
    assert [ico[6 + 16 * i] or 256 for i in range(count)] == [16, 24, 32, 48, 64, 128, 256]
