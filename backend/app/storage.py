import re
import stat
from pathlib import Path
from typing import Protocol


class FileStorage(Protocol):
    def put(self, key: str, content: bytes) -> None: ...
    def read(self, key: str) -> bytes: ...
    def delete(self, key: str) -> None: ...


def has_reparse_component(path: Path) -> bool:
    """不跟随链接检查路径各级；Windows junction/reparse 与 POSIX symlink 一律拒绝。"""
    for component in (path, *path.parents):
        try:
            info = component.lstat()
        except FileNotFoundError:
            continue  # 新对象的分区目录尚不存在，可以稍后由 put 创建。
        except OSError:
            return True
        if (stat.S_ISLNK(info.st_mode)
                or getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)
                or (hasattr(component, 'is_junction') and component.is_junction())):
            return True
    return False


class FileSystemStorage:
    """本地目录及服务器挂载目录共用实现；仅允许服务端生成的对象键。"""
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def path(self, key: str) -> Path:
        if not re.fullmatch(r'(?:workspaces/[A-Za-z0-9_-]{1,128}/)?[a-f0-9]{32}\.(xlsx|xls|bin)', key):
            raise ValueError('无效存储键')
        candidate = self.root / key
        if has_reparse_component(candidate):
            raise ValueError('存储路径不能包含链接或重解析点')
        result = candidate.resolve()
        if not result.is_relative_to(self.root) or result == self.root:
            raise ValueError('存储路径越界')
        return result

    def put(self, key: str, content: bytes) -> None:
        path = self.path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path = self.path(key)
        try:
            with path.open('xb') as stream:
                stream.write(content)
        except FileExistsError:
            raise
        except OSError:
            path.unlink(missing_ok=True)
            raise

    def read(self, key: str) -> bytes:
        return self.path(key).read_bytes()

    def size(self, key: str) -> int:
        return self.path(key).stat().st_size

    def delete(self, key: str) -> None:
        self.path(key).unlink(missing_ok=True)
