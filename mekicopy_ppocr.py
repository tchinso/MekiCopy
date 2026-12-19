"""PP-OCRv6 detection and CTC recognition with the official ONNX exports."""
from __future__ import annotations

import argparse
import hashlib
import math
import os
import tempfile
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from runtime_paths import exclusive_file_lock, writable_app_subdir
from source_languages import OCR_ENGINES


@dataclass(frozen=True)
class ModelFile:
    name: str
    repository: str
    revision: str
    size: int
    sha256: str

    @property
    def url(self) -> str:
        upstream = "inference.yml" if self.name == "rec.yml" else "inference.onnx"
        return (
            f"https://huggingface.co/PaddlePaddle/{self.repository}"
            f"/resolve/{self.revision}/{upstream}?download=true"
        )


PP_OCR_MODELS = {
    "ppocr_v6_medium": (
        ModelFile("det.onnx", "PP-OCRv6_medium_det_onnx",
                  "61323801669c338b7891481ec7bac61ce31b576a", 62_032_837,
                  "eb13b44b25bb36f89528b68720af8a61d9cf381176107f465db1757b65d086e1"),
        ModelFile("rec.onnx", "PP-OCRv6_medium_rec_onnx",
                  "50c7eacafc52fa7bcf4194e8cd08e46f8558504b", 76_554_979,
                  "9c09abf0957f7968c7586464b7397b84ad2387a0497a351af40e9acc71b673ba"),
        ModelFile("rec.yml", "PP-OCRv6_medium_rec_onnx",
                  "50c7eacafc52fa7bcf4194e8cd08e46f8558504b", 150_580,
                  "991b700facf5b50a7de193468207d5f4255b538dde0d312ae3b7c7a9b6873129"),
    ),
    "ppocr_v6_small": (
        ModelFile("det.onnx", "PP-OCRv6_small_det_onnx",
                  "28fe5895c24fd108c19eb3e8479f4ab385fbfc62", 9_880_512,
                  "d73e0058b7a8086bbd57f3d10b8bcd4ff95363f67e06e2762b5e814fe9c9410e"),
        ModelFile("rec.onnx", "PP-OCRv6_small_rec_onnx",
                  "b8f84f0b80c529de40b4fbb3544b84fa7233a513", 21_159_378,
                  "5435fd747c9e0efe15a96d0b378d5bd157e9492ed8fd80edf08f30d02fa24634"),
        ModelFile("rec.yml", "PP-OCRv6_small_rec_onnx",
                  "b8f84f0b80c529de40b4fbb3544b84fa7233a513", 150_579,
                  "ab078671bb49f06228eadccd34f1bb501e157f7a047095ffb943ba81512c77d1"),
    ),
}


def _no_op(_message: str = "") -> None:
    pass


def _valid_file(path: Path, model: ModelFile, check_cancel: Callable[[], None]) -> bool:
    try:
        if path.stat().st_size != model.size:
            return False
        digest = hashlib.sha256()
        with path.open("rb") as source:
            while chunk := source.read(1024 * 1024):
                check_cancel()
                digest.update(chunk)
        return digest.hexdigest() == model.sha256
    except OSError:
        return False


def _download_model(
    model: ModelFile,
    target: Path,
    label: str,
    progress: Callable[[str], None],
    check_cancel: Callable[[], None],
) -> None:
    request = urllib.request.Request(model.url, headers={"User-Agent": "MekiCopy/1"})
    progress(f"{label} 모델 다운로드 중")
    with tempfile.NamedTemporaryFile(dir=target.parent, suffix=".download", delete=False) as stage:
        temporary = Path(stage.name)
    try:
        size = 0
        digest = hashlib.sha256()
        last_update = time.monotonic()
        with urllib.request.urlopen(request, timeout=20) as source, temporary.open("wb") as output:
            if not source.geturl().startswith("https://"):
                raise ValueError("PP-OCRv6 download redirected away from HTTPS")
            while chunk := source.read(1024 * 1024):
                check_cancel()
                size += len(chunk)
                if size > model.size:
                    raise ValueError(f"Unexpected size for {model.name}")
                output.write(chunk)
                digest.update(chunk)
                now = time.monotonic()
                if now - last_update >= 1 or size == model.size:
                    progress(f"{label} {model.name} 다운로드 중 ({size / model.size:.0%})")
                    last_update = now
        if size != model.size or digest.hexdigest() != model.sha256:
            raise ValueError(f"PP-OCRv6 checksum mismatch: {model.name}")
        check_cancel()
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)


def ensure_ppocr_models(
    engine: str,
    *,
    bundled_roots: tuple[Path, ...] = (),
    cache_root: Path | None = None,
    progress: Callable[[str], None] = _no_op,
    check_cancel: Callable[[], None] = _no_op,
    allow_download: bool = True,
) -> Path:
    """Locate a verified set or prepare a shared set on demand."""
    files = PP_OCR_MODELS[engine]
    for root in bundled_roots:
        directory = root / engine
        if all(_valid_file(directory / item.name, item, check_cancel) for item in files):
            return directory
    if not allow_download:
        raise FileNotFoundError(f"검증된 {OCR_ENGINES[engine]} 모델이 없습니다.")

    root = cache_root if cache_root is not None else writable_app_subdir("MekiCopy", "models")
    directory = root / engine
    directory.mkdir(parents=True, exist_ok=True)
    with exclusive_file_lock(directory / ".download.lock", timeout=600, check_cancel=check_cancel):
        for item in files:
            check_cancel()
            target = directory / item.name
            if not _valid_file(target, item, check_cancel):
                _download_model(item, target, OCR_ENGINES[engine], progress, check_cancel)
    return directory


class PaddleOcrEngine:
    def __init__(self, model_root: Path, *, allow_cuda: bool = False) -> None:
        import numpy as np
        import onnxruntime as ort
        import yaml

        config = yaml.safe_load((model_root / "rec.yml").read_text(encoding="utf-8"))
        vocabulary = config["PostProcess"]["character_dict"]
        self._characters = ("", *vocabulary, " ")
        providers = ["CPUExecutionProvider"]
        if allow_cuda:
            providers.insert(0, "CUDAExecutionProvider")
        options = ort.SessionOptions()
        options.intra_op_num_threads = min(4, os.cpu_count() or 1)
        self._detector = ort.InferenceSession(str(model_root / "det.onnx"), options, providers=providers)
        self._recognizer = ort.InferenceSession(str(model_root / "rec.onnx"), options, providers=providers)
        self._detector_input = self._detector.get_inputs()[0].name
        self._recognizer_input = self._recognizer.get_inputs()[0].name
        self._mean = np.array([0.485, 0.456, 0.406], dtype=np.float32)
        self._std = np.array([0.229, 0.224, 0.225], dtype=np.float32)

    def run_ocr_with_boxes(
        self, image, *, check_cancel: Callable[[], None] = _no_op
    ) -> list[dict[str, object]]:
        """Recognize each detected box and keep its corners in input pixels."""
        result = []
        for box in self._detect(image):
            check_cancel()
            text = self._recognize(_crop_box(image, box))
            if text:
                result.append({"text": text, "quad": box.tolist()})
        return result

    def run_ocr(self, image, *, check_cancel: Callable[[], None] = _no_op) -> list[dict[str, str]]:
        return [
            {"text": item["text"]}
            for item in self.run_ocr_with_boxes(image, check_cancel=check_cancel)
        ]

    def _detect(self, image):
        import cv2
        import numpy as np

        height, width = image.shape[:2]
        # Maintain enough detail for short subtitle crops while bounding CPU work
        # on fullscreen captures and retaining the model's stride of 32.
        factor = min(max(1.0, 192 / min(height, width)), 1600 / max(height, width))
        scaled_w = max(32, round(width * factor / 32) * 32)
        scaled_h = max(32, round(height * factor / 32) * 32)
        resized = cv2.resize(image, (scaled_w, scaled_h))
        normalized = (resized.astype(np.float32) / 255 - self._mean) / self._std
        inputs = np.ascontiguousarray(normalized.transpose(2, 0, 1)[None])
        probability = self._detector.run(None, {self._detector_input: inputs})[0][0, 0]
        contours, _ = cv2.findContours(
            (probability > 0.2).astype(np.uint8), cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE
        )
        map_h, map_w = probability.shape
        scale = np.array([width / map_w, height / map_h], dtype=np.float32)
        boxes = []
        for contour in contours[:3000]:
            center, (box_w, box_h), angle = rect = cv2.minAreaRect(contour)
            if min(box_w, box_h) < 3 or _box_score(probability, cv2.boxPoints(rect)) < 0.45:
                continue
            # The rotated bounding rectangle of an outward offset grows by
            # the same amount on all four sides (DB's area/perimeter rule).
            distance = 1.4 * box_w * box_h / (2 * (box_w + box_h))
            expanded = cv2.boxPoints((center, (box_w + 2 * distance, box_h + 2 * distance), angle))
            boxes.append(_order_corners(expanded * scale))
        return _reading_order(boxes)

    def _recognize(self, image) -> str:
        import cv2
        import numpy as np

        height, width = image.shape[:2]
        resized_width = min(3200, math.ceil(48 * width / height))
        resized = cv2.resize(image, (resized_width, 48))
        inputs = np.zeros((1, 3, 48, max(320, resized_width)), dtype=np.float32)
        inputs[0, :, :, :resized_width] = resized.transpose(2, 0, 1) / np.float32(127.5) - 1
        scores = self._recognizer.run(None, {self._recognizer_input: inputs})[0][0]
        if scores.shape[-1] != len(self._characters):
            raise RuntimeError("PP-OCRv6 model and character dictionary do not match")
        ids = scores.argmax(axis=-1)
        keep = ids != 0
        keep[1:] &= ids[1:] != ids[:-1]
        return "".join(self._characters[index] for index in ids[keep]).strip()


def _box_score(probability, corners) -> float:
    import cv2
    import numpy as np

    map_h, map_w = probability.shape
    x1, y1 = np.maximum(np.floor(corners.min(axis=0)).astype(int), 0)
    x2, y2 = np.minimum(np.ceil(corners.max(axis=0)).astype(int), (map_w - 1, map_h - 1))
    mask = np.zeros((y2 - y1 + 1, x2 - x1 + 1), dtype=np.uint8)
    cv2.fillConvexPoly(mask, np.rint(corners - (x1, y1)).astype(np.int32), 1)
    return cv2.mean(probability[y1:y2 + 1, x1:x2 + 1], mask=mask)[0]


def _order_corners(corners):
    import numpy as np

    order = np.argsort(corners[:, 0], kind="stable")
    left, right = corners[order[:2]], corners[order[2:]]
    left = left[np.argsort(left[:, 1])]
    right = right[np.argsort(right[:, 1])]
    return np.array([left[0], right[0], right[1], left[1]], dtype=np.float32)


def _reading_order(boxes):
    ordered = sorted(boxes, key=lambda box: box[0, 1])
    for index in range(1, len(ordered)):
        current = ordered[index]
        cursor = index
        while cursor:
            previous = ordered[cursor - 1]
            height = min(current[3, 1] - current[0, 1], previous[3, 1] - previous[0, 1])
            if abs(current[0, 1] - previous[0, 1]) > max(3, height / 2) or current[0, 0] >= previous[0, 0]:
                break
            ordered[cursor] = previous
            cursor -= 1
        ordered[cursor] = current
    return ordered


def _crop_box(image, box):
    import cv2
    import numpy as np

    width = max(1, round(max(np.linalg.norm(box[1] - box[0]), np.linalg.norm(box[2] - box[3]))))
    height = max(1, round(max(np.linalg.norm(box[3] - box[0]), np.linalg.norm(box[2] - box[1]))))
    target = np.array([(0, 0), (width, 0), (width, height), (0, height)], dtype=np.float32)
    transform = cv2.getPerspectiveTransform(box, target)
    crop = cv2.warpPerspective(image, transform, (width, height), borderMode=cv2.BORDER_REPLICATE)
    return cv2.rotate(crop, cv2.ROTATE_90_COUNTERCLOCKWISE) if height > width * 1.5 else crop


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Prepare PP-OCRv6 models for offline packaging.")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--prepare", type=Path, metavar="MODEL_ROOT")
    action.add_argument("--verify", type=Path, metavar="MODEL_ROOT")
    args = parser.parse_args()
    for key in PP_OCR_MODELS:
        directory = (
            ensure_ppocr_models(key, bundled_roots=(args.verify,), allow_download=False)
            if args.verify is not None else ensure_ppocr_models(key, cache_root=args.prepare)
        )
        print(directory)
