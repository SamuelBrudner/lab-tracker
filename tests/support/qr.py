"""Scan the SVG a client receives without depending on its markup."""

from io import BytesIO

import resvg_py
import zxingcpp
from PIL import Image


def scan_qr_url(svg: str, *, width: int | None = None) -> str:
    png = resvg_py.svg_to_bytes(svg_string=svg, width=width, skip_system_fonts=True)
    with Image.open(BytesIO(png)) as image:
        codes = zxingcpp.read_barcodes(image, formats=zxingcpp.BarcodeFormat.QRCode)
    assert len(codes) == 1
    return codes[0].text
