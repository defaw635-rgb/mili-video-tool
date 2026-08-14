from __future__ import annotations

import ntpath
import os
import string
import threading
import getpass
from pathlib import Path


VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".avi", ".m4v", ".webm", ".ts"}


class PathAccessError(ValueError):
    pass


def normalize_windows_path(value: str) -> str:
    raw = str(value or "").strip().replace("/", "\\")
    if not raw or "\x00" in raw:
        raise PathAccessError("目录不能为空。")
    normalized = ntpath.normpath(raw)
    if not (ntpath.isabs(normalized) or normalized.startswith("\\\\")):
        raise PathAccessError("只允许使用完整的服务器目录或 UNC 共享目录。")
    return normalized


def path_key(value: str) -> str:
    return normalize_windows_path(value).casefold()


def local_drive_roots() -> tuple[str, ...]:
    """Return every drive letter exposed to the server's Windows session.

    ``os.listdrives`` does not require opening the drive, so disconnected network
    drives and removable drives without media can still be shown as unavailable
    instead of silently disappearing from the browser.
    """
    if os.name != "nt":
        return ()
    list_drives = getattr(os, "listdrives", None)
    if callable(list_drives):
        try:
            return tuple(normalize_windows_path(item) for item in list_drives())
        except OSError:
            pass
    try:
        from ctypes import windll

        mask = int(windll.kernel32.GetLogicalDrives())
        return tuple(f"{letter}:\\" for index, letter in enumerate(string.ascii_uppercase) if mask & (1 << index))
    except Exception:
        return ()


def drive_kind(value: str) -> str:
    if value.startswith("\\\\"):
        return "nas"
    if os.name != "nt":
        return "folder"
    try:
        from ctypes import windll

        kind = int(windll.kernel32.GetDriveTypeW(value))
        return {2: "removable", 3: "local", 4: "network", 5: "optical", 6: "ramdisk"}.get(kind, "drive")
    except Exception:
        return "drive"


class PathService:
    def __init__(
        self,
        allowed_roots: tuple[str, ...] | list[str],
        *,
        include_local_drives: bool = False,
    ):
        self.include_local_drives = bool(include_local_drives)
        self._lock = threading.RLock()
        self._configured_roots: tuple[str, ...] = ()
        self.set_allowed_roots(allowed_roots)

    @staticmethod
    def _normalize_roots(candidates: tuple[str, ...] | list[str]) -> tuple[str, ...]:
        roots: list[str] = []
        seen: set[str] = set()
        for candidate in candidates:
            normalized = normalize_windows_path(candidate)
            key = normalized.casefold()
            if key not in seen:
                roots.append(normalized)
                seen.add(key)
        return tuple(roots)

    def set_allowed_roots(self, allowed_roots: tuple[str, ...] | list[str]) -> None:
        normalized = self._normalize_roots(allowed_roots)
        with self._lock:
            self._configured_roots = normalized

    @property
    def configured_roots(self) -> tuple[str, ...]:
        with self._lock:
            return self._configured_roots

    @property
    def roots(self) -> tuple[str, ...]:
        with self._lock:
            candidates = list(self._configured_roots)
        if self.include_local_drives:
            candidates.extend(local_drive_roots())
        roots = self._normalize_roots(candidates)
        # If a whole drive is available, do not show a second nested shortcut
        # (for example both D:\ and D:\混剪输出) in the root list.
        return tuple(
            root for root in roots
            if not any(
                root.casefold() != other.casefold() and self._inside(root, other)
                for other in roots
            )
        )

    @staticmethod
    def _inside(path: str, root: str) -> bool:
        try:
            return ntpath.commonpath([path.casefold(), root.casefold()]) == root.casefold()
        except ValueError:
            return False

    def validate(self, value: str, *, must_exist: bool = True, directory: bool = True) -> Path:
        normalized = normalize_windows_path(value)
        roots = self.roots
        if not roots:
            raise PathAccessError("管理员尚未配置可访问的共享目录。")
        if not any(self._inside(normalized, root) for root in roots):
            raise PathAccessError("该目录不在管理员允许访问的范围内。")
        # Path 在 Windows 上理解 UNC 与盘符；Linux 仅用于单元测试时把反斜杠还原。
        path = Path(normalized if os.name == "nt" else normalized.replace("\\", os.sep))
        if must_exist:
            try:
                if directory:
                    with os.scandir(path):
                        pass
                else:
                    path.stat()
            except FileNotFoundError as exc:
                raise PathAccessError("服务器找不到该目录，请检查盘符、NAS 路径或网络连接。") from exc
            except NotADirectoryError as exc:
                raise PathAccessError("选择的路径不是文件夹。") from exc
            except PermissionError as exc:
                raise PathAccessError(
                    "服务器进程没有权限访问该目录。请在主机双击“连接NAS.cmd”登录共享盘，"
                    "并使用同一个 Windows 账户启动服务器。"
                ) from exc
            except OSError as exc:
                raise PathAccessError(f"服务器无法访问该目录，请检查 NAS 在线状态和 Windows 凭据：{exc}") from exc
        return path

    def _root_items(self) -> list[dict]:
        items: list[dict] = []
        configured = {item.casefold() for item in self.configured_roots}
        kind_names = {
            "local": "本地磁盘",
            "network": "网络磁盘",
            "removable": "可移动磁盘",
            "optical": "光驱",
            "ramdisk": "内存磁盘",
            "nas": "NAS 共享",
            "folder": "共享目录",
            "drive": "磁盘",
        }
        for root in self.roots:
            kind = drive_kind(root)
            probe_value = root if os.name == "nt" else root.replace("\\", os.sep)
            accessible, error = self._probe_directory(probe_value)
            if len(root) == 3 and root[1:3] == ":\\":
                name = f"{kind_names.get(kind, '磁盘')} {root[:2]}"
            else:
                name = root
            items.append(
                {
                    "name": name,
                    "path": root,
                    "kind": kind,
                    "configured": root.casefold() in configured,
                    "accessible": accessible,
                    "error": error,
                }
            )
        return items

    def storage_status(self) -> dict:
        roots = self._root_items()
        return {
            "windows_account": getpass.getuser(),
            "include_local_drives": self.include_local_drives,
            "configured_roots": list(self.configured_roots),
            "roots": roots,
            "total_count": len(roots),
            "accessible_count": sum(1 for item in roots if item["accessible"]),
            "locked_count": sum(1 for item in roots if not item["accessible"]),
        }

    def browse(self, value: str | None = None) -> dict:
        if value:
            current = self.validate(value)
        else:
            roots = self._root_items()
            return {
                "is_root_list": True,
                "roots": roots,
                "current": "",
                "parent": None,
                "folders": [],
                "folder_count": len(roots),
                "warnings": [],
                "skipped_count": 0,
            }
        normalized = normalize_windows_path(str(current))
        parent_value = ntpath.dirname(normalized)
        parent = (
            parent_value
            if parent_value.casefold() != normalized.casefold()
            and any(self._inside(parent_value, root) for root in self.roots)
            else None
        )
        folders: list[dict] = []
        warnings: list[str] = []
        skipped_count = 0
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    inspection_error: str | None = None
                    try:
                        is_directory = entry.is_dir(follow_symlinks=True)
                    except OSError as exc:
                        inspection_error = self._entry_error(exc)
                        # A broken junction/reparse point must not hide all
                        # later siblings. Retry without following the target.
                        try:
                            is_directory = entry.is_dir(follow_symlinks=False)
                        except OSError:
                            is_directory = False

                    if not is_directory:
                        if inspection_error:
                            skipped_count += 1
                            warnings.append(f"{entry.name}：{inspection_error}")
                        continue

                    accessible, access_error = self._probe_directory(entry.path)
                    error = access_error or inspection_error
                    if error:
                        warnings.append(f"{entry.name}：{error}")
                    folders.append(
                        {
                            "name": entry.name,
                            "path": normalize_windows_path(entry.path),
                            "accessible": accessible and inspection_error is None,
                            "error": error,
                        }
                    )

            folders.sort(key=lambda item: item["name"].casefold())
        except PermissionError as exc:
            raise PathAccessError("服务器账号没有权限读取该目录。") from exc
        except OSError as exc:
            raise PathAccessError(f"读取目录失败：{exc}") from exc
        return {
            "is_root_list": False,
            "roots": [],
            "current": normalized,
            "parent": parent,
            "folders": folders,
            "folder_count": len(folders),
            "warnings": warnings,
            "skipped_count": skipped_count,
        }

    def browse_files(self, value: str | Path) -> dict:
        """List video files and subfolders without one bad entry aborting the page."""
        current = self.validate(str(value))
        normalized = normalize_windows_path(str(current))
        parent_value = ntpath.dirname(normalized)
        parent = (
            parent_value
            if parent_value.casefold() != normalized.casefold()
            and any(self._inside(parent_value, root) for root in self.roots)
            else None
        )
        folders: list[dict] = []
        files: list[dict] = []
        warnings: list[str] = []
        skipped_count = 0
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=True):
                            accessible, error = self._probe_directory(entry.path)
                            if error:
                                warnings.append(f"{entry.name}：{error}")
                            folders.append(
                                {
                                    "name": entry.name,
                                    "path": normalize_windows_path(entry.path),
                                    "accessible": accessible,
                                    "error": error,
                                }
                            )
                            continue
                        if not entry.is_file(follow_symlinks=True):
                            continue
                    except OSError as exc:
                        error = self._entry_error(exc)
                        warnings.append(f"{entry.name}：{error}")
                        # Preserve a visible reparse-point directory if its
                        # target cannot be followed.
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                folders.append(
                                    {
                                        "name": entry.name,
                                        "path": normalize_windows_path(entry.path),
                                        "accessible": False,
                                        "error": error,
                                    }
                                )
                                continue
                        except OSError:
                            pass
                        skipped_count += 1
                        continue

                    suffix = ntpath.splitext(entry.name)[1].casefold()
                    if suffix not in VIDEO_EXTENSIONS:
                        continue
                    try:
                        size = entry.stat(follow_symlinks=True).st_size
                    except OSError as exc:
                        size = None
                        error = self._entry_error(exc)
                        warnings.append(f"{entry.name}：{error}")
                    else:
                        error = None
                    files.append(
                        {
                            "name": entry.name,
                            "path": normalize_windows_path(entry.path),
                            "size": size,
                            "accessible": error is None,
                            "error": error,
                        }
                    )
        except PermissionError as exc:
            raise PathAccessError("服务器账号没有权限读取该目录。") from exc
        except OSError as exc:
            raise PathAccessError(f"读取目录失败：{exc}") from exc

        folders.sort(key=lambda item: item["name"].casefold())
        files.sort(key=lambda item: item["name"].casefold())
        return {
            "current": normalized,
            "parent": parent,
            "folders": folders,
            "files": files,
            "count": len(files),
            "file_count": len(files),
            "folder_count": len(folders),
            "warnings": warnings,
            "skipped_count": skipped_count,
        }

    @staticmethod
    def _entry_error(exc: OSError) -> str:
        if isinstance(exc, PermissionError):
            return "服务器账号没有权限访问；请在主机运行“连接NAS.cmd”或检查目录权限"
        detail = str(exc).strip() or exc.__class__.__name__
        return f"无法读取目录：{detail}"

    @classmethod
    def _probe_directory(cls, value: str) -> tuple[bool, str | None]:
        """Probe a child while retaining locked directories in the response."""
        try:
            with os.scandir(value):
                pass
        except OSError as exc:
            return False, cls._entry_error(exc)
        return True, None
