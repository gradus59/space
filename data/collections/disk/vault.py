"""Sealed vault: encrypted overlay for Disk folders and files (AES-256-GCM + Argon2id).

Threat model: software running inside this OS (stealers, agents, curious tools) — not
physical theft. Plaintext must never rest on the disk: file bytes live as ciphertext
blobs in space-data/sealed/files/<uuid>.bin, names and folder trees inside one encrypted
index.enc. The master key exists only in this server process while the vault is open;
restart or idle timeout (AUTOLOCK_S) wipes it.

The data key is wrapped twice in key.meta: under the master password and under a recovery
key (48 digits, shown once when created, meant to be kept off this machine — a lost
password is no longer a single point of failure). Losing both means the data is gone.

Stubs keep the vault visible in the plain tree:
  folder  -> the real folder stays, with a .space-safe marker (uuid line) inside;
  file    -> <name>.sealed file with the same marker line.
Everything below a stub lives in the sealed store only.
"""
from __future__ import annotations

import base64
import json
import os
import threading
import time
import uuid as uuidlib
from pathlib import Path

from argon2.low_level import Type, hash_secret_raw
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

import space_config as cfg

MARKER = ".space-safe"           # inside a folder stub: one line "space-sealed-v1 <uuid>"
STUB_EXT = ".sealed"             # file stub: <name>.sealed with the same marker line
MARKER_PREFIX = "space-sealed-v1 "
AUTOLOCK_S = 15 * 60             # idle seconds before the open vault locks itself

SEALED_DIR = cfg.data_dir("sealed")
FILES_DIR = SEALED_DIR / "files"
KEY_META = SEALED_DIR / "key.meta"
INDEX_ENC = SEALED_DIR / "index.enc"

_KDF_T, _KDF_M, _KDF_P = 3, 131072, 4    # Argon2id: ~0.3–0.6 s on a desktop

AAD_KEY = b"space-key-v1"
AAD_INDEX = b"space-index-v1"
AAD_RECOVERY = b"space-recovery-v1"   # second wrap of the same DEK: swapping the two fields is caught

RECOVERY_DIGITS = 48             # 8 groups of 6; 10^48 is about 159 bits
RECOVERY_GROUP = 6


class VaultError(Exception):
    """User-facing vault problem (wrong password, not set up, damaged...)."""


class VaultLocked(VaultError):
    """The vault is closed: the caller should show the unlock form."""


# ---------------------------------------------------------------- session state

_lock = threading.RLock()
_key: bytes | None = None        # raw data key while open
_index: dict | None = None       # {"v": 1, "roots": [node, ...]}
_last_activity = 0.0
_pending_key: str | None = None  # ключ восстановления из setup(), ещё не показанный пользователю

# Защита от подбора мастер-пароля: после _FAIL_FREE неверных попыток каждая следующая
# ждёт 1, 2, 4 … ≤ _BLOCK_MAX секунд. Пока ждём — Argon2 не запускается (попытка мгновенная
# и дешёвая для нас). Сброс — только при верном пароле; lock() счётчик не трогает.
_FAIL_FREE = 5
_BLOCK_MAX = 60.0
_fail_count = 0
_blocked_until = 0.0


def _gate() -> None:
    wait = _blocked_until - time.time()
    if wait > 0:
        raise VaultError(f"Слишком много неверных попыток. Подождите {int(wait) + 1} с и попробуйте снова.")


def _wrong_password() -> None:
    global _fail_count, _blocked_until
    _fail_count += 1
    if _fail_count >= _FAIL_FREE:
        _blocked_until = time.time() + min(2.0 ** (_fail_count - _FAIL_FREE), _BLOCK_MAX)


def _reset_gate() -> None:
    global _fail_count, _blocked_until
    _fail_count, _blocked_until = 0, 0.0


def is_setup() -> bool:
    return KEY_META.exists()


def is_open() -> bool:
    return _index is not None


def touch() -> None:
    global _last_activity
    _last_activity = time.time()


def lock() -> None:
    global _key, _index, _pending_key
    with _lock:
        if _key is not None:
            _key = b"\x00" * len(_key)   # best-effort wipe before dropping the reference
        _key = None
        _index = None
        _pending_key = None


def _autolock_loop() -> None:
    while True:
        time.sleep(20)
        with _lock:
            if is_open() and time.time() - _last_activity > AUTOLOCK_S:
                lock()


threading.Thread(target=_autolock_loop, daemon=True, name="vault-autolock").start()


def ensure_active() -> None:
    """Call at the start of every vault-touching request: wipes the key after idle."""
    with _lock:
        if is_open() and time.time() - _last_activity > AUTOLOCK_S:
            lock()
        if is_open():
            touch()


def require_open() -> None:
    ensure_active()
    if not is_open():
        raise VaultLocked("Сейф закрыт.")


# ---------------------------------------------------------------- crypto primitives

def _b64e(b: bytes) -> str:
    return base64.b64encode(b).decode()


def _b64d(s: str) -> bytes:
    return base64.b64decode(s)


def _derive(password: str, salt: bytes, t: int, m: int, p: int) -> bytes:
    return hash_secret_raw(secret=password.encode(), salt=salt, time_cost=t,
                           memory_cost=m, parallelism=p, hash_len=32, type=Type.ID)


def _enc(key: bytes, data: bytes, aad: bytes) -> bytes:
    nonce = os.urandom(12)
    return nonce + AESGCM(key).encrypt(nonce, data, aad)


def _dec(key: bytes, blob: bytes, aad: bytes) -> bytes:
    return AESGCM(key).decrypt(blob[:12], blob[12:], aad)


def _atomic_write(path: Path, data: bytes) -> None:
    """Ciphertext-only temp files; crash never leaves half-written plaintext."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


# ---------------------------------------------------------------- stub markers

def marker_line(uuid_: str) -> str:
    return MARKER_PREFIX + uuid_ + "\n"


def read_marker(path: Path) -> str | None:
    """uuid from a marker file / .sealed stub, or None if it is not one of ours."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    text = text.strip()
    if not text.startswith(MARKER_PREFIX):
        return None
    uuid_ = text[len(MARKER_PREFIX):].strip()
    try:
        uuidlib.UUID(uuid_)
    except ValueError:
        return None
    return uuid_


# ---------------------------------------------------------------- master password

def _load_meta() -> dict:
    return json.loads(KEY_META.read_text(encoding="utf-8"))


def setup(password: str) -> str:
    """Creates the vault and returns its recovery key. The key is shown to the user exactly
    once, right here: a vault whose key is created later never gets one, and the first
    lost password would cost everything. The route redirects to the recovery page."""
    global _key, _index
    with _lock:
        if is_setup():
            raise VaultError("Сейф уже настроен — просто откройте его паролем.")
        if len(password) < 8:
            raise VaultError("Пароль короче 8 символов — придумайте подлиннее.")
        salt = os.urandom(16)
        dek = os.urandom(32)
        kek = _derive(password, salt, _KDF_T, _KDF_M, _KDF_P)
        recovery, key = _wrap_recovery(dek)
        meta = {"v": 1,
                "kdf": {"alg": "argon2id", "t": _KDF_T, "m": _KDF_M, "p": _KDF_P, "salt": _b64e(salt)},
                "wrap": _b64e(_enc(kek, dek, AAD_KEY)),
                "recovery": recovery}
        _atomic_write(KEY_META, json.dumps(meta).encode("utf-8"))
        _key, _index = dek, {"v": 1, "roots": []}
        save_index()
        touch()
        return key


def _open_with(dek: bytes) -> None:
    """Common tail of unlock() and recover(): read the index, keep the key, start the clock."""
    global _key, _index
    if INDEX_ENC.exists():
        try:
            _index = json.loads(_dec(dek, INDEX_ENC.read_bytes(), AAD_INDEX))
        except Exception:
            raise VaultError("Индекс сейфа повреждён (index.enc не читается).") from None
    else:
        _index = {"v": 1, "roots": []}
    _key = dek
    touch()


def unlock(password: str) -> None:
    global _key, _index
    with _lock:
        if not is_setup():
            raise VaultError("Сейф ещё не настроен.")
        _gate()
        meta = _load_meta()
        k = meta["kdf"]
        kek = _derive(password, _b64d(k["salt"]), int(k["t"]), int(k["m"]), int(k["p"]))
        try:
            dek = _dec(kek, _b64d(meta["wrap"]), AAD_KEY)
        except Exception:
            _wrong_password()
            raise VaultError("Неверный пароль.") from None
        _reset_gate()
        _open_with(dek)


def change_password(old: str, new: str) -> None:
    """Re-wrap the data key with a new password. Works on a closed vault — the form lives
    on the gate page (2026-12-01: require_open() here made the change impossible).
    The DEK is untouched, so index.enc, every blob and an open session stay valid."""
    with _lock:
        if not is_setup():
            raise VaultError("Сейф ещё не настроен.")
        if len(new) < 8:
            raise VaultError("Новый пароль короче 8 символов.")
        if new == old:
            raise VaultError("Новый пароль совпадает со старым.")
        _gate()
        meta = json.loads(KEY_META.read_text(encoding="utf-8"))
        k = meta["kdf"]
        kek_old = _derive(old, _b64d(k["salt"]), int(k["t"]), int(k["m"]), int(k["p"]))
        try:
            dek = _dec(kek_old, _b64d(meta["wrap"]), AAD_KEY)
        except Exception:
            _wrong_password()
            raise VaultError("Старый пароль неверен.") from None
        _reset_gate()
        _rewrap(meta, dek, new)
        _atomic_write(KEY_META, json.dumps(meta).encode("utf-8"))


def _rewrap(meta: dict, dek: bytes, password: str) -> None:
    """Wrap the DEK under `password` (fresh salt) in `meta` — the caller writes the file.
    Only the password wrap changes: `recovery` keeps opening the same DEK."""
    k = meta["kdf"]
    salt = os.urandom(16)
    kek = _derive(password, salt, int(k["t"]), int(k["m"]), int(k["p"]))
    meta["kdf"]["salt"] = _b64e(salt)
    meta["wrap"] = _b64e(_enc(kek, dek, AAD_KEY))


# ---------------------------------------------------------------- recovery key
#
# The same DEK, wrapped under a 48-digit key (like BitLocker's). The key is derived from
# the digits without separators; its own salt (one input must not give the same KEK twice)
# and its own AAD (a swapped `wrap` ↔ `recovery.wrap` fails the GCM tag).

def make_recovery_key() -> str:
    """48 digits, exactly uniform: a 160-bit sample outside 10^48 is rejected (≈31%).
    Leading zeros are kept — the key is a number, printed zero-padded."""
    while True:
        n = int.from_bytes(os.urandom(20), "big")
        if n < 10 ** RECOVERY_DIGITS:
            return f"{n:0{RECOVERY_DIGITS}d}"


def format_recovery_key(digits: str) -> str:
    return "-".join(digits[i:i + RECOVERY_GROUP] for i in range(0, len(digits), RECOVERY_GROUP))


def normalize_recovery_key(s: str) -> str:
    """Digits only: hyphens, spaces and line breaks (paper, photo, password manager) are noise."""
    return "".join(ch for ch in s if "0" <= ch <= "9")


def _recovery_entry() -> dict | None:
    """`recovery` from key.meta, or None: no vault, no key yet, unreadable file."""
    if not is_setup():
        return None
    try:
        rec = _load_meta().get("recovery")
    except (OSError, ValueError):
        return None
    return rec if isinstance(rec, dict) and "kdf" in rec and "wrap" in rec else None


def has_recovery() -> bool:
    return _recovery_entry() is not None


def recovery_created() -> int | None:
    rec = _recovery_entry()
    try:
        return int(rec["created"]) if rec and rec.get("created") else None
    except (TypeError, ValueError):
        return None


def _wrap_recovery(dek: bytes) -> tuple[dict, str]:
    """(key.meta entry, formatted key) for the data key — the caller writes the file."""
    digits = make_recovery_key()
    salt = os.urandom(16)
    kek = _derive(digits, salt, _KDF_T, _KDF_M, _KDF_P)
    entry = {"kdf": {"alg": "argon2id", "t": _KDF_T, "m": _KDF_M, "p": _KDF_P, "salt": _b64e(salt)},
             "wrap": _b64e(_enc(kek, dek, AAD_RECOVERY)),
             "created": int(time.time())}
    return entry, format_recovery_key(digits)


def create_recovery() -> str:
    """(Re)issue the recovery key of the open vault (the DEK is needed) and return it for a
    one-time show. The previous key dies the moment key.meta is rewritten; a crash before
    that changes nothing — and then the key is not shown either."""
    with _lock:
        require_open()
        meta = _load_meta()
        meta["recovery"], key = _wrap_recovery(_key)
        _atomic_write(KEY_META, json.dumps(meta).encode("utf-8"))
        return key


def stash_key(key: str) -> None:
    """Hold the key returned by setup() until the recovery page shows it (see take_pending_key)."""
    global _pending_key
    _pending_key = key or None


def take_pending_key() -> str:
    """The stashed key, once: the page that shows it may be loaded only once."""
    global _pending_key
    key, _pending_key = _pending_key, None
    return key or ""


def recover(key: str, new_password: str) -> None:
    """Forgotten master password: the recovery key unwraps the same DEK, which is re-wrapped
    with the new password. Works on a closed vault (the form lives on the gate). Blobs,
    the index and the recovery key itself stay valid — only the password changes."""
    with _lock:
        if not is_setup():
            raise VaultError("Сейф ещё не настроен.")
        if len(new_password) < 8:
            raise VaultError("Новый пароль короче 8 символов.")
        digits = normalize_recovery_key(key)
        if len(digits) != RECOVERY_DIGITS:
            raise VaultError(f"Ключ неверен: в ключе {RECOVERY_DIGITS} цифр, здесь {len(digits)}.")
        meta = _load_meta()
        rec = meta.get("recovery")
        if not isinstance(rec, dict):
            raise VaultError("Ключ неверен.")
        k = rec["kdf"]
        kek = _derive(digits, _b64d(k["salt"]), int(k["t"]), int(k["m"]), int(k["p"]))
        try:
            dek = _dec(kek, _b64d(rec["wrap"]), AAD_RECOVERY)
        except Exception:
            raise VaultError("Ключ неверен.") from None
        _rewrap(meta, dek, new_password)
        _atomic_write(KEY_META, json.dumps(meta).encode("utf-8"))
        _open_with(dek)


# ---------------------------------------------------------------- index tree
#
# node = {"uuid": str, "type": "folder"|"file", "name": str, "mtime": int,
#         "size": int (file), "children": [node] (folder)}
# The tree lives decrypted in memory while the vault is open; on disk — index.enc only.

def save_index() -> None:
    with _lock:
        data = json.dumps(_index, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        _atomic_write(INDEX_ENC, _enc(_key, data.encode("utf-8"), AAD_INDEX))


def roots() -> list[dict]:
    return list(_index["roots"])


def root(uuid_: str) -> dict | None:
    for r in _index["roots"]:
        if r["uuid"] == uuid_:
            return r
    return None


def find(node: dict, parts: list[str]) -> dict | None:
    """Descend into a folder node by inner path parts; None if missing."""
    for part in parts:
        if node.get("type") != "folder":
            return None
        node = next((c for c in node["children"] if c["name"] == part), None)
        if node is None:
            return None
    return node


def _new_node(type_: str, name: str, **kw) -> dict:
    node = {"uuid": str(uuidlib.uuid4()), "type": type_, "name": name, "mtime": int(time.time())}
    if type_ == "folder":
        node["children"] = []
    node.update(kw)
    return node


def unique_name(parent: dict, name: str) -> str:
    names = {c["name"] for c in parent["children"]}
    if name not in names:
        return name
    stem, dot, suffix = name.rpartition(".")
    base, ext = (stem, "." + suffix) if dot else (name, "")
    i = 2
    while f"{base} ({i}){ext}" in names:
        i += 1
    return f"{base} ({i}){ext}"


def add_file(parent: dict, name: str, data: bytes) -> dict:
    node = _new_node("file", unique_name(parent, name), size=len(data))
    write_blob(node["uuid"], data)
    parent["children"].append(node)
    save_index()
    return node


def add_folder(parent: dict, name: str) -> dict:
    node = _new_node("folder", unique_name(parent, name))
    parent["children"].append(node)
    save_index()
    return node


def create_root_folder(name: str, uuid_: str | None = None) -> dict:
    node = _new_node("folder", name)
    if uuid_:
        node["uuid"] = uuid_
    _index["roots"].append(node)
    save_index()
    return node


def create_root_file(name: str, data: bytes, uuid_: str | None = None) -> dict:
    node = _new_node("file", name, size=len(data))
    if uuid_:
        node["uuid"] = uuid_
    write_blob(node["uuid"], data)
    _index["roots"].append(node)
    save_index()
    return node


# ---------------------------------------------------------------- blobs

def blob_path(uuid_: str) -> Path:
    return FILES_DIR / (uuid_ + ".bin")


def write_blob(uuid_: str, data: bytes) -> None:
    _atomic_write(blob_path(uuid_), _enc(_key, data, uuid_.encode()))


def read_blob(uuid_: str) -> bytes:
    blob = blob_path(uuid_).read_bytes()
    return _dec(_key, blob, uuid_.encode())


def delete_blob(uuid_: str) -> None:
    try:
        blob_path(uuid_).unlink()
    except FileNotFoundError:
        pass


def read_file(node: dict) -> bytes:
    return read_blob(node["uuid"])


def write_file(node: dict, data: bytes) -> None:
    write_blob(node["uuid"], data)
    node["size"] = len(data)
    node["mtime"] = int(time.time())
    save_index()


# ---------------------------------------------------------------- structural ops

def _parent_of(node: dict) -> tuple[list, int] | None:
    """(children_list, index) of the slot holding the node — searches roots and folders."""
    for i, r in enumerate(_index["roots"]):
        if r is node:
            return _index["roots"], i
    return _find_in([r for r in _index["roots"] if r.get("type") == "folder"], node)


def parent_of(node: dict) -> dict | None:
    """Родительская папка узла или None для корня (нужно переименованию: искать конфликты имён)."""
    slot = _parent_of(node)
    if slot is None:
        return None
    children = slot[0]
    for r in _index["roots"]:
        found = _folder_owning(r, children) if r.get("type") == "folder" else None
        if found is not None:
            return found
    return None


def _folder_owning(folder: dict, children: list) -> dict | None:
    if folder.get("children") is children:
        return folder
    for c in folder.get("children", []):
        if c.get("type") == "folder":
            found = _folder_owning(c, children)
            if found is not None:
                return found
    return None


def siblings_of(node: dict) -> list[dict]:
    """Соседи узла в его папке (или корни — если сам корневой)."""
    parent = parent_of(node)
    return parent["children"] if parent is not None else _index["roots"]


def _find_in(folders: list[dict], node: dict) -> tuple[list, int] | None:
    for f in folders:
        for i, c in enumerate(f["children"]):
            if c is node:
                return f["children"], i
        deeper = _find_in([c for c in f["children"] if c.get("type") == "folder"], node)
        if deeper:
            return deeper
    return None


def delete_node(node: dict) -> None:
    """Remove the node (recursively) from the index and delete its blobs permanently."""
    with _lock:
        slot = _parent_of(node)
        if slot:
            children, i = slot
            children.pop(i)
        _purge_blobs(node)
        save_index()


def detach_node(node: dict) -> dict:
    """Take the node out of the index tree but keep its blobs (for move / export)."""
    slot = _parent_of(node)
    if slot:
        children, i = slot
        children.pop(i)
    return node


def attach_node(node: dict, parent: dict | None) -> None:
    if parent is None:
        node["name"] = _root_unique_name(node["name"])
        _index["roots"].append(node)
    else:
        node["name"] = unique_name(parent, node["name"])
        parent["children"].append(node)
    save_index()


def _root_unique_name(name: str) -> str:
    names = {r["name"] for r in _index["roots"]}
    if name not in names:
        return name
    i = 2
    while f"{name} ({i})" in names:
        i += 1
    return f"{name} ({i})"


def _purge_blobs(node: dict) -> None:
    if node.get("type") == "file":
        delete_blob(node["uuid"])
    else:
        for c in node["children"]:
            _purge_blobs(c)


def drop_orphan_roots(known_uuids: set[str]) -> int:
    """Remove roots whose stub is gone from the disk (crash mid-protect, stub deleted by
    hand, restore mismatch): an unreachable root is dead weight — its blobs go too.
    Called after every unlock; returns how many were dropped."""
    with _lock:
        dropped = 0
        for r in list(_index["roots"]):
            if r["uuid"] not in known_uuids:
                _purge_blobs(r)
                _index["roots"].remove(r)
                dropped += 1
        if dropped:
            save_index()
        return dropped


# ---------------------------------------------------------------- absorb / export
#
# Safety rule of absorb: for every file — write the blob and save the index first,
# delete the plaintext after. A crash at any point may duplicate a file (plaintext
# still there + sealed copy) but never loses it. Files dropped into a stub folder
# from outside (Explorer) are "strays": the next open listing absorbs them the
# same way, so the stub self-heals.

def absorb_children(path: Path, node: dict, disk) -> int:
    """Consume the disk children of `path` into folder `node`. Returns files absorbed.
    Skips the stub marker; nested stubs are grafted (their stray files absorbed first)."""
    import shutil as _shutil

    count = 0
    for child in sorted(path.iterdir()):
        if child.is_file() and child.name == MARKER:
            continue
        if child.is_dir():
            stub = disk.stub_uuid_of(child)
            if stub is not None:                     # nested stub: graft its tree, keep strays
                sub = graft_root(stub, node) or add_folder(node, child.name)
                count += absorb_children(child, sub, disk)
                _shutil.rmtree(child)
                continue
            sub = add_folder(node, child.name)
            count += absorb_children(child, sub, disk)
            if not any(child.iterdir()):
                child.rmdir()
        elif child.is_file():
            data = child.read_bytes()
            add_file(node, child.name, data)
            child.unlink()
            count += 1
    return count


def graft_root(uuid_: str, parent: dict) -> dict | None:
    """Move an existing root node (a stub being absorbed) into `parent`."""
    with _lock:
        r = root(uuid_)
        if r is None:
            return None
        detach_node(r)
        r["name"] = unique_name(parent, r["name"])
        parent["children"].append(r)
        save_index()
        return r


def export_node(node: dict, dest_dir: Path, disk) -> Path:
    """Write the node's plaintext into dest_dir, then delete it from the vault.
    Plaintext is written (and fsynced) before its blob is removed."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    target = disk.unique_path(dest_dir, node["name"])
    if node.get("type") == "folder":
        target.mkdir()
        for c in list(node["children"]):
            export_node(c, target, disk)
        delete_node(node)
    else:
        data = read_file(node)
        with open(target, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        delete_node(node)
    return target
