"""公开媒体端点可读范围：目录白名单、扩展名白名单与判定。

匿名可读不等于项目目录匿名可读（``docs/adr/0071``）：项目内相对路径须同时落在目录白名单与
扩展名白名单内才由 ``server.routers.files`` 的公开端点直接服务；导出清单按同一把尺子把文件
分成公开媒体（免认证拉取）与受保护文件（带 Bearer 经 ``file-view`` 拉取）。本模块是这份
范围的唯一定义处，不依赖 HTTP 框架。
"""

from __future__ import annotations

from pathlib import Path

from lib.infra.image_utils import IMAGE_FILE_EXTENSIONS

#: 仅图片扩展名，供项目根目录的唯一媒体文件（风格参考图）判定使用。
IMAGE_EXTENSIONS: frozenset[str] = frozenset(IMAGE_FILE_EXTENSIONS)

# 目录：项目内由生成/上传流程写入、前端以媒体元素直接引用的子目录，含其嵌套子目录
# （characters/refs、characters/refs_audio、characters/derivatives、products/refs、
# reference_videos/thumbnails、renders/episode_N/<剪辑时间线> 等，bgm 是项目级 BGM）；
# versions/ 下只放行这些目录各自的快照桶。
PUBLIC_MEDIA_DIRS: frozenset[str] = frozenset(
    {
        "storyboards",
        "end_frames",
        "videos",
        "reference_videos",
        "thumbnails",
        "characters",
        "scenes",
        "props",
        "products",
        "grids",
        "audio",
        "bgm",
        "renders",
    }
)
PUBLIC_VERSIONS_DIR = "versions"
# 项目根目录下唯一的媒体文件：风格参考图（仅图片扩展名）
PUBLIC_ROOT_MEDIA_STEM = "style_reference"
# 扩展名：仅图片 / 视频 / 音频，不区分大小写；同目录下的 .json 等元数据文件不在其列。
# 目录名与根文件名区分大小写。
PUBLIC_MEDIA_EXTENSIONS: frozenset[str] = frozenset({*IMAGE_FILE_EXTENSIONS, ".mp4", ".wav", ".mp3", ".m4a"})


def is_public_media_path(relative_parts: tuple[str, ...]) -> bool:
    """项目内相对路径（按段拆分）是否属于公开端点可读的媒体。"""
    if not relative_parts or any(part.startswith(".") for part in relative_parts):
        return False
    name = Path(relative_parts[-1])
    if name.suffix.lower() not in PUBLIC_MEDIA_EXTENSIONS:
        return False
    if len(relative_parts) == 1:
        return name.stem == PUBLIC_ROOT_MEDIA_STEM and name.suffix.lower() in IMAGE_EXTENSIONS
    top = relative_parts[0]
    if top == PUBLIC_VERSIONS_DIR:
        return len(relative_parts) >= 3 and relative_parts[1] in PUBLIC_MEDIA_DIRS
    return top in PUBLIC_MEDIA_DIRS
