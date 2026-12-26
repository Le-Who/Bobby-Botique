"""Exclude the unused ImageMath implementation from disposable Pillow 13.0.0 installs."""

import argparse
import importlib
import sys
from importlib.util import find_spec
from pathlib import Path

import PIL
from PIL import Image, ImageOps

AFFECTED_VERSION = "13.0.0"
MODULES = ("PIL.ImageMath", "PIL._imagingmath")


def prune_imagemath() -> None:
    if PIL.__version__ != AFFECTED_VERSION:
        return
    prefix = Path(sys.prefix).resolve()
    package = Path(PIL.__file__).resolve().parent
    if sys.prefix == sys.base_prefix or prefix != Path(".venv").resolve() or not package.is_relative_to(prefix):
        raise RuntimeError("Pruning requires the disposable project .venv")

    targets = []
    for name in MODULES:
        spec = find_spec(name)
        if spec is None or not spec.origin or Path(spec.origin).resolve().parent != package:
            raise RuntimeError(f"Unexpected Pillow installation for {name}")
        targets.append(Path(spec.origin))
    for target in targets:
        target.unlink()
    importlib.invalidate_caches()


def verify_image_support() -> None:
    if PIL.__version__ == AFFECTED_VERSION and any(find_spec(name) is not None for name in MODULES):
        raise RuntimeError("Pillow 13.0.0 still exposes ImageMath")
    with Image.new("RGB", (4, 2)) as original, ImageOps.contain(original, (2, 2)) as thumbnail:
        if thumbnail.size != (2, 1):
            raise RuntimeError("Pillow thumbnail smoke failed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prune", action="store_true", help="Only for a disposable image build or CI environment")
    if parser.parse_args().prune:
        prune_imagemath()
    verify_image_support()
