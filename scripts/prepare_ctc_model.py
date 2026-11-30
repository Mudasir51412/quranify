"""One-time local preparation of the Apache-2.0 HisnLabs/tajweed-v2 ONNX CTC model."""
import argparse
from pathlib import Path
import shutil
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
from app.config import settings

CTC_REPO_ID = "Hisnlabs/tajweed-v2"
CTC_FILES = ("config.json", "imam.py", "onnx/model-int8.onnx")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", default=settings.ctc_model_dir)
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    target = Path(args.output).resolve()
    if not target.is_relative_to(ROOT):
        raise SystemExit("Keep the prepared CTC model inside this project")
    if target.exists() and not args.force:
        if (target / ".ready").is_file():
            print(f"CTC model already prepared: {target}", flush=True)
            return
    target.mkdir(parents=True, exist_ok=True)
    from huggingface_hub import hf_hub_download
    for rel in CTC_FILES:
        cached = Path(hf_hub_download(CTC_REPO_ID, rel))
        dst = target / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(cached, dst)
    (target / ".ready").write_text(CTC_REPO_ID, encoding="utf-8")
    print(f"CTC model prepared: {target}", flush=True)


if __name__ == "__main__":
    main()
