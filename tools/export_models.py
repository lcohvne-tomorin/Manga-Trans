"""把本机已下载的日文 OCR 模型导出到 data/models/，让整个文件夹能拷到别的电脑离线用。

用法（在项目根目录）：

    .venv/Scripts/python.exe tools/export_models.py

导出后 `data/models/manga-ocr-base/` 约 420MB（只带一份权重）。
打包时把它一起拷走，目标机器上 `setup.bat` 就会跳过下载。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

REPO = "kha-white/manga-ocr-base"
# 只导这两类：配置 + 一份权重。safetensors 与 pytorch_model.bin 内容等价，带一个就够
CONFIG_FILES = ["config.json", "preprocessor_config.json", "special_tokens_map.json",
                "tokenizer_config.json", "vocab.txt"]
WEIGHT_FILES = ["model.safetensors", "pytorch_model.bin"]


def human(n: int) -> str:
    return f"{n / 1024 / 1024:.1f} MB"


def main() -> int:
    from huggingface_hub import snapshot_download
    from huggingface_hub.errors import LocalEntryNotFoundError

    dst = ROOT / "data" / "models" / "manga-ocr-base"

    print("查找本机已缓存的模型…")
    try:
        src = Path(snapshot_download(REPO, allow_patterns=CONFIG_FILES + WEIGHT_FILES,
                                     local_files_only=True))
    except LocalEntryNotFoundError:
        print("\n[失败] 本机 HuggingFace 缓存里没有这个模型。", file=sys.stderr)
        print("       先在能联网的机器上正常跑一次（或执行 setup.bat），再回来导出。", file=sys.stderr)
        return 1
    except Exception as e:
        print(f"\n[失败] 读取缓存出错：{e}", file=sys.stderr)
        return 1

    print(f"缓存位置：{src}")

    from manga_trans.ocr import copy_model_files

    try:
        files, total = copy_model_files(src, dst)
    except Exception as e:
        print(f"\n[失败] 复制模型文件出错：{e}", file=sys.stderr)
        return 1

    for name in files:
        print(f"  {(dst / name).stat().st_size / 1024 / 1024:9.1f} MB  {name}")

    print(f"\n完成：{dst}")
    print(f"共 {human(total)}，打包时把整个 data/models 一起拷走即可。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
