"""Disk: user files in plain folders (space-data/disk). No database, the folder tree is the truth.

Sealed overlay: a folder/file can be "protected" — its content moves into the encrypted
store (vault.py), while a stub keeps its place in the tree (folder with a .space-safe
marker / <name>.sealed file). While the vault is locked the stub is opaque; when open,
walk() resolves paths THROUGH stubs into the decrypted index ("virtual" paths like
Работа/bereg/схема.drawio that exist only inside the sealed store).
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import space_config as cfg
import vault

ROOT = cfg.data_dir("disk")

KIND_BY_EXT = {
    ".md": "md", ".markdown": "md",
    ".pdf": "pdf",
    ".drawio": "drawio",
    ".html": "html", ".htm": "html",
    ".png": "image", ".jpg": "image", ".jpeg": "image", ".gif": "image", ".webp": "image", ".svg": "image",
}
LABEL_BY_KIND = {"md": "MD", "pdf": "PDF", "drawio": "DRAW", "image": "IMG", "html": "HTML", "other": "FILE"}


class BadPath(ValueError):
    """Path tries to leave the disk root or is not a folder/file we expect."""


class SealedLocked(Exception):
    """A stub was touched while the vault is closed; show the unlock form instead."""

    def __init__(self, strays: int = 0):
        super().__init__("сейф закрыт")
        self.strays = strays


class SealedBroken(Exception):
    """A stub exists but the sealed store has no data for it."""


class NameError_(ValueError):
    """Новое имя не годится: текст готов для показа пользователю (страница диска)."""


# Служебные имена Windows: файл «con.txt» проводник не создаст, а rename даст мутную ошибку
_WIN_RESERVED = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
                 *[f"COM{i}" for i in range(1, 10)], *[f"LPT{i}" for i in range(1, 10)]}
_NAME_BAD_CHARS = set('<>:"/\\|?*')
_WIN_PATH_MAX = 259          # полный путь без включённой поддержки длинных путей


def check_new_name(name: str, *, is_dir: bool, rel: str = "") -> str:
    """Правила нового имени файла/папки диска. Возвращает готовый текст ошибки или "" (имя годится).
    `rel` — путь объекта: по нему считается длина полного пути в Windows."""
    name = name or ""
    if not name.strip() or set(name) <= {"."}:
        return "Дайте имя."
    if len(name) > 255:
        return "Слишком длинное имя — до 255 символов."
    if any(ch in _NAME_BAD_CHARS or ord(ch) < 32 for ch in name):
        return 'В имени нельзя использовать \\ / : * ? " < > |.'
    if name != name.strip() or name[-1] in ". ":
        return "Имя не может начинаться с пробела или заканчиваться точкой/пробелом."
    if name.lower() == vault.MARKER.lower():
        return "Это служебное имя сейфа — выберите другое."
    if not is_dir and name.lower().endswith(vault.STUB_EXT):
        return "Расширение .sealed зарезервировано за сейфом — выберите другое имя."
    if name.split(".", 1)[0].upper() in _WIN_RESERVED:
        return "Это служебное имя Windows — выберите другое."
    parent_rel = rel.rsplit("/", 1)[0] if "/" in rel else ""
    full = str(ROOT / parent_rel / name) if parent_rel else str(ROOT / name)
    if len(full) > _WIN_PATH_MAX:
        return f"Полный путь станет длиннее {_WIN_PATH_MAX} символов — Windows его не откроет."
    return ""


def norm_rel(rel: str) -> str:
    """Normalizes 'a\\b///c' -> 'a/b/c'; rejects going above the root."""
    parts = [p for p in (rel or "").replace("\\", "/").split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise BadPath("нельзя выйти за пределы диска")
    return "/".join(parts)


def safe_path(rel: str) -> Path:
    rel = norm_rel(rel)
    path = (ROOT / rel).resolve() if rel else ROOT.resolve()
    root = ROOT.resolve()
    if path != root and not path.is_relative_to(root):
        raise BadPath("нельзя выйти за пределы диска")
    return path


def sanitize_name(name: str) -> str:
    """One file/folder name, safe for Windows (no forbidden chars, no path parts)."""
    name = repair_utf8((name or "")).replace("\\", "/").rsplit("/", 1)[-1]
    name = re.sub(r'[<>:"|?*\x00-\x1f]', "_", name).strip().rstrip(". ")
    return name


def repair_utf8(name: str) -> str:
    """Browsers send non-ascii filenames as UTF-8 bytes; this starlette build decodes them
    as latin-1 ('схема' -> 'ÑÑÐµÐ¼Ð°'). Round-trip latin-1 -> UTF-8 fixes it.
    No-op for ascii and for names that are already correct ('café' survives)."""
    if not any(0x80 <= ord(ch) <= 0xFF for ch in name):
        return name
    try:
        return name.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return name


def kind_of(path: Path) -> str:
    return KIND_BY_EXT.get(path.suffix.lower(), "other")


def kind_by_name(name: str) -> str:
    return KIND_BY_EXT.get(Path(name).suffix.lower(), "other")


def unique_path(folder: Path, name: str) -> Path:
    """Uploads never overwrite: 'note.md' -> 'note (2).md' if taken."""
    cand = folder / name
    if not cand.exists():
        return cand
    stem, dot, suffix = name.rpartition(".")
    base, ext = (stem, "." + suffix) if dot else (name, "")
    i = 2
    while (folder / f"{base} ({i}){ext}").exists():
        i += 1
    return folder / f"{base} ({i}){ext}"


def read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


# ---------------------------------------------------------------- stubs

def stub_uuid_of(path: Path) -> str | None:
    """Folder stub: a real folder with the .space-safe marker inside."""
    if path.is_dir():
        marker = path / vault.MARKER
        if marker.is_file():
            return vault.read_marker(marker)
    return None


def stub_file_uuid(path: Path) -> str | None:
    """File stub: <name>.sealed whose content is our marker line."""
    if path.is_file() and path.name.lower().endswith(vault.STUB_EXT):
        return vault.read_marker(path)
    return None


def stub_display_name(path: Path) -> str:
    """'отчёт.pdf.sealed' -> 'отчёт.pdf'; folder stubs keep their name."""
    if path.is_file() and path.name.lower().endswith(vault.STUB_EXT):
        return path.name[: -len(vault.STUB_EXT)]
    return path.name


def stray_count(stub_dir: Path) -> int:
    """Files dropped into a stub folder from outside (Explorer) while the vault was closed."""
    try:
        return sum(1 for c in stub_dir.iterdir() if c.name != vault.MARKER)
    except OSError:
        return 0


# ---------------------------------------------------------------- path resolution

@dataclass
class WalkResult:
    mode: str                     # plain | locked | broken | sealed_dir | sealed_file
    path: Path | None = None      # plain path, or the stub artifact on disk
    uuid: str = ""                # stub root uuid
    node: dict | None = None      # sealed node (sealed_dir / sealed_file)
    root_name: str = ""           # display name of the stub root
    parts: tuple = ()             # inner path below the stub root

    @property
    def is_stub_top(self) -> bool:
        """The target is the stub itself (folder or file), not something inside it."""
        return not self.parts


def walk(rel: str) -> WalkResult | None:
    """Resolve a disk URL path against the plain tree and, through stubs, the sealed store.

    plain        -> real file/folder on disk
    locked       -> a stub was hit while the vault is closed (opaque)
    broken       -> a stub whose uuid is missing from the sealed index
    sealed_dir / sealed_file -> decrypted node (vault is open)
    None         -> nothing under this name
    """
    parts = [p for p in norm_rel(rel).split("/") if p]
    cur = ROOT.resolve()
    for i, part in enumerate(parts):
        cand = cur / part
        if cand.is_dir():
            u = stub_uuid_of(cand)
            if u is not None:
                return _walk_sealed(cand, u, parts[i + 1:])
            cur = cand
            continue
        if cand.is_file():
            u = stub_file_uuid(cand)
            if u is not None:
                return _walk_sealed(cand, u, parts[i + 1:])
            if i == len(parts) - 1:
                return WalkResult("plain", path=cand)
            return None
        alt = cand.with_name(cand.name + vault.STUB_EXT)
        if alt.is_file():
            u = stub_file_uuid(alt)          # stub listed under its clean name (no .sealed)
            if u is not None:
                return _walk_sealed(alt, u, parts[i + 1:])
        if stub_uuid_of(cur) is not None:      # below a stub: virtual path
            return _walk_sealed(cur, stub_uuid_of(cur), parts[i:])
        return None
    u = stub_uuid_of(cur)
    if u is not None:
        return _walk_sealed(cur, u, [])
    return WalkResult("plain", path=cur)


def _walk_sealed(stub_path: Path, uuid_: str, rest: list[str]) -> WalkResult | None:
    is_file_stub = stub_path.is_file()
    root_name = stub_display_name(stub_path)
    vault.ensure_active()
    if not vault.is_open():
        return WalkResult("locked", path=stub_path, uuid=uuid_, parts=tuple(rest))
    node = vault.root(uuid_)
    if node is None:
        return WalkResult("broken", path=stub_path, uuid=uuid_, parts=tuple(rest))
    if not rest:
        return WalkResult("sealed_file" if is_file_stub else "sealed_dir",
                          path=stub_path, uuid=uuid_, node=node, root_name=root_name, parts=())
    if is_file_stub:
        return None
    inner = vault.find(node, rest)
    if inner is None:
        return None
    return WalkResult("sealed_dir" if inner.get("type") == "folder" else "sealed_file",
                      path=stub_path, uuid=uuid_, node=inner, root_name=root_name, parts=tuple(rest))


# ---------------------------------------------------------------- listings

def _human_size(n: float) -> str:
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if n < 1024 or unit == "ГБ":
            return f"{n:.0f} {unit}" if unit == "Б" else f"{n:.1f} {unit}"
        n /= 1024
    return ""


def _human_time(ts: float) -> str:
    d = datetime.fromtimestamp(ts)
    if d.date() == datetime.now().date():
        return d.strftime("сегодня %H:%M")
    return d.strftime("%d.%m.%Y %H:%M")


@dataclass
class Entry:
    name: str
    rel: str
    is_dir: bool
    label: str
    kind: str
    size_h: str
    mtime_h: str
    sealed: str = ""      # "" | "locked" | "open"
    stub: bool = False    # top-level stub (has «Снять защиту» in its menu)


def listing(rel: str = "") -> tuple[list[Entry], list[Entry]]:
    """Two lists: folders and files, both sorted by name. Plain folders, stub entries and
    (with the vault open) virtual sealed listings all come through here."""
    w = walk(rel)
    if w is None:
        raise BadPath("не папка")
    if w.mode == "plain":
        if not w.path.is_dir():
            raise BadPath("не папка")
        return _plain_listing(w.path)
    if w.mode == "locked":
        raise SealedLocked(strays=stray_count(w.path) if w.path.is_dir() else 0)
    if w.mode == "broken":
        # self-heal: the marker was written but the root node wasn't (crash mid-protect) and
        # the plaintext is still inside — create the root under the stub's uuid and absorb.
        if w.path.is_dir() and vault.is_open() and stray_count(w.path) > 0:
            node = vault.create_root_folder(w.root_name, uuid_=w.uuid)
            vault.absorb_children(w.path, node, __import__(__name__))
            w = walk(rel)
        if w is None or w.mode != "sealed_dir":
            raise SealedBroken(
                "У этого стаба нет данных в сейфе (индекс не знает его uuid). "
                "Восстановите из бэкапа или удалите стаб.")
    if w.mode == "sealed_file":
        raise BadPath("не папка")
    # sealed_dir: the stub root itself absorbs strays dropped into it from outside
    if not w.parts:
        vault.absorb_children(w.path, w.node, disk=__import__(__name__))
    return _sealed_listing(rel, w)


def _plain_listing(folder: Path) -> tuple[list[Entry], list[Entry]]:
    root = ROOT.resolve()
    open_ = vault.is_open()
    dirs: list[Entry] = []
    files: list[Entry] = []
    for child in folder.iterdir():
        rel_child = child.relative_to(root).as_posix()
        if child.is_dir():
            u = stub_uuid_of(child)
            sealed = ("open" if open_ else "locked") if u else ""
            dirs.append(Entry(child.name, rel_child, True, "", "dir", "", _mtime(child),
                              sealed=sealed, stub=bool(u)))
        else:
            u = stub_file_uuid(child)
            if u:
                name = stub_display_name(child)
                rel_child = child.relative_to(root).as_posix()
                clean = rel_child[:-len(vault.STUB_EXT)]
                if (folder / name).exists():     # rare collision with a plain twin: keep the stub name
                    name, clean = child.name, rel_child
                kind = kind_by_name(name)
                files.append(Entry(name, clean, False, LABEL_BY_KIND.get(kind, "FILE"), kind,
                                   "", _mtime(child), sealed=("open" if open_ else "locked"), stub=True))
            else:
                kind = kind_of(child)
                st = child.stat()
                files.append(Entry(child.name, rel_child, False, LABEL_BY_KIND.get(kind, "FILE"),
                                   kind, _human_size(st.st_size), _human_time(st.st_mtime)))
    dirs.sort(key=lambda e: e.name.lower())
    files.sort(key=lambda e: e.name.lower())
    return dirs, files


def _sealed_listing(rel: str, w: WalkResult) -> tuple[list[Entry], list[Entry]]:
    prefix = norm_rel(rel)
    dirs: list[Entry] = []
    files: list[Entry] = []
    for c in w.node["children"]:
        rel_child = f"{prefix}/{c['name']}"
        when = _human_time(c.get("mtime", 0))
        if c.get("type") == "folder":
            dirs.append(Entry(c["name"], rel_child, True, "", "dir", "", when, sealed="open"))
        else:
            kind = kind_by_name(c["name"])
            files.append(Entry(c["name"], rel_child, False, LABEL_BY_KIND.get(kind, "FILE"), kind,
                               _human_size(c.get("size", 0)), when, sealed="open"))
    dirs.sort(key=lambda e: e.name.lower())
    files.sort(key=lambda e: e.name.lower())
    return dirs, files


def _mtime(path: Path) -> str:
    try:
        return _human_time(path.stat().st_mtime)
    except OSError:
        return ""


# ---------------------------------------------------------------- helpers for other modules

def all_folders() -> list[dict]:
    """Every folder usable as a move target, root first. Stub folders only while the vault
    is open (a locked stub cannot accept anything); their inner folders come from the index."""
    out = [{"rel": "", "label": "Диск"}]
    open_ = vault.is_open()
    base = ROOT.resolve()
    for dirpath, dirnames, _filenames in os.walk(base):
        keep = []
        for d in sorted(dirnames):
            sub = Path(dirpath) / d
            u = stub_uuid_of(sub)
            rel = sub.relative_to(base).as_posix()
            if u is None:
                keep.append(d)
                out.append({"rel": rel, "label": "Диск / " + rel})
            elif open_:
                out.append({"rel": rel, "label": "🔒 " + rel})
                node = vault.root(u)
                if node and node.get("type") == "folder":
                    _virtual_folders(out, rel, node)
        dirnames[:] = keep
    return out


def _virtual_folders(out: list[dict], prefix: str, node: dict) -> None:
    for c in node.get("children", []):
        if c.get("type") == "folder":
            rel = f"{prefix}/{c['name']}"
            out.append({"rel": rel, "label": "🔒 " + rel})
            _virtual_folders(out, rel, c)


def collect_stub_uuids() -> set[str]:
    """uuids of all stubs currently on the disk (folder markers + .sealed files)."""
    uuids: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(ROOT.resolve()):
        for d in dirnames:
            u = stub_uuid_of(Path(dirpath) / d)
            if u:
                uuids.add(u)
        for f in filenames:
            u = stub_file_uuid(Path(dirpath) / f)
            if u:
                uuids.add(u)
    return uuids


def counts() -> tuple[int, int]:
    """(files, folders) of the plain tree for the home page: stubs count as one item,
    marker/.sealed stub files are not files."""
    files = folders = 0
    for dirpath, dirnames, filenames in os.walk(ROOT.resolve()):
        keep = []
        for d in dirnames:
            sub = Path(dirpath) / d
            if stub_uuid_of(sub) is not None:
                folders += 1
            else:
                keep.append(d)
        dirnames[:] = keep
        folders += len(keep)
        for f in filenames:
            if f == vault.MARKER:
                continue
            if Path(f).suffix.lower() == vault.STUB_EXT and stub_file_uuid(Path(dirpath) / f):
                continue
            files += 1
    return files, folders
