"""共同的样本文件边界；管理接口和合成引擎使用同一套路径规则。"""

import os
from pathlib import Path, PureWindowsPath


PLUGIN_DATA_DIR = Path("data/plugin_data/astrbot_plugin_universal_tts")
SAMPLE_REL_DIR = "files/voice_clone_samples"
SAMPLE_EXTS = frozenset({".mp3", ".wav"})


def _invalid_part(part: str) -> bool:
    if part == ".." or ":" in part or part.endswith((" ", ".")):
        return True
    if os.name == "nt":
        # 即使带 .wav 后缀，Windows 设备名也不是普通的样本文件。
        is_reserved = getattr(os.path, "isreserved", None)
        return is_reserved(part) if is_reserved else PureWindowsPath(part).is_reserved()
    return False


def resolve_sample(raw: str, data_dir: Path = PLUGIN_DATA_DIR) -> Path:
    """返回样本目录中的绝对路径。允许文件尚不存在（导入、上传和改名）。"""
    if not isinstance(raw, str) or not raw.strip() or "\0" in raw:
        raise ValueError("样本路径无效")
    ref = Path(raw.strip().replace("\\", "/"))
    parts = ref.parts[1:] if ref.anchor else ref.parts
    if (ref.suffix.lower() not in SAMPLE_EXTS or any(_invalid_part(part) for part in parts)
            or (PureWindowsPath(raw).drive and not ref.is_absolute())):
        raise ValueError("需要样本目录内的 mp3 或 wav 文件")

    try:
        data = data_dir.resolve()
        root = data / SAMPLE_REL_DIR
        if root.resolve() != root:
            raise ValueError("样本目录不应是符号链接或目录联接")
        if ref.is_absolute():
            candidates = (ref,)
        elif len(ref.parts) == 1:
            candidates = (root / ref,)
        else:
            # 标准相对路径，以及旧配置使用的 data/... 或 plugin_data/...。
            candidates = (data / ref, Path.cwd() / ref, Path.cwd() / "data" / ref)
        for candidate in candidates:
            if candidate.is_relative_to(root) and candidate.resolve() == candidate:
                return candidate
    except (OSError, RuntimeError) as exc:
        raise ValueError("样本路径解析失败") from exc
    raise ValueError("路径不在音色样本目录内，或经过符号链接")
