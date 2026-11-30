"""One-time, local conversion of the Quran checkpoint for faster GPU inference."""
import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
from app.config import settings

WHISPER_SMALL_ALIGNMENT_HEADS = [
    [5, 3], [5, 9], [8, 0], [8, 4], [8, 7],
    [8, 8], [9, 0], [9, 7], [9, 9], [10, 5],
]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", default=settings.optimized_model_dir)
    parser.add_argument("--quantization", default="float16", choices=["float16", "int8_float16", "int8"])
    args = parser.parse_args()
    target = Path(args.output).resolve()
    if not target.is_relative_to(ROOT):
        raise SystemExit("Keep the converted model inside this project")
    if target.exists():
        raise SystemExit(f"Output already exists; refusing to overwrite: {target}")
    from ctranslate2.converters import TransformersConverter
    from transformers import WhisperProcessor
    converter = TransformersConverter(
        settings.model_id, copy_files=["preprocessor_config.json"])
    converter.convert(str(target), quantization=args.quantization)
    cfg_path = target / "config.json"
    if cfg_path.is_file():
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        # Calibrated Whisper-small alignment heads improve DTW word timestamps
        # and avoid extracting 72 uncalibrated cross-attention heads.
        if len(cfg.get("alignment_heads") or []) != len(WHISPER_SMALL_ALIGNMENT_HEADS):
            cfg["alignment_heads"] = WHISPER_SMALL_ALIGNMENT_HEADS
            cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    processor = WhisperProcessor.from_pretrained(settings.model_id)
    processor.tokenizer.backend_tokenizer.save(str(target / "tokenizer.json"))
    # Auto-selection ignores a conversion until its completion marker exists.
    (target / ".ready").write_text(settings.model_id, encoding="utf-8")
    print(f"Live model prepared: {target}", flush=True)


if __name__ == "__main__":
    main()
