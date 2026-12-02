"""Доступ к пространству с телефона/других устройств: один пароль, подписанная кука, без БД и юзеров.

Включается переменной SPACE_ACCESS_PASSWORD в space-data/.env. Без неё — как раньше,
только с этого ПК (127.0.0.1). Кука — HMAC-SHA256 от срока действия, ключ выведен из
пароля: сменил пароль — все старые куки умерли. Пользователей/ролей нет и не нужно.

Модель угроз: домашний Wi-Fi (соседи/гостевые устройства не должны ходить по пространству),
не интернет. По открытому HTTP токен перехватывается — для доступа извне нужен VPN/TLS,
см. docs/space.md.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import time
from pathlib import Path

COOKIE = "space_token"
DAYS = 30  # сколько живёт кука
ENV_KEY = "SPACE_ACCESS_PASSWORD"


# Пароль живёт в space-data/.env и перечитывается при изменении файла —
# смена пароля действует сразу, сервер перезапускать не нужно.
_env_cache: dict = {"mtime": None, "found": False, "value": None}


class PasswordError(ValueError):
    """Пользовательская ошибка смены пароля (текст показывается в форме)."""


def _env_path() -> Path:
    return Path(os.environ.get("SPACE_DATA") or Path(__file__).resolve().parents[3] / "space-data") / ".env"


def password() -> str | None:
    path = _env_path()
    try:
        mtime = path.stat().st_mtime
        if _env_cache["mtime"] != mtime:
            found, value = False, None
            for line in path.read_text(encoding="utf-8-sig").splitlines():
                if line.strip().startswith("SPACE_ACCESS_PASSWORD="):
                    found = True
                    value = line.split("=", 1)[1].strip().strip('"').strip("'") or None
            _env_cache.update(mtime=mtime, found=found, value=value)
        if _env_cache["found"]:
            return _env_cache["value"]
    except OSError:
        pass
    return os.environ.get("SPACE_ACCESS_PASSWORD") or None


def enabled() -> bool:
    return bool(password())


def check_password(candidate: str) -> bool:
    """Сравнение за постоянное время; без настроенного пароля вход не нужен."""
    want = password()
    return bool(want) and hmac.compare_digest(candidate, want)


def _key() -> bytes:
    return hashlib.sha256(("space-access:" + (password() or "")).encode("utf-8")).digest()


def make_token(now: int | None = None) -> str:
    exp = int(now or time.time()) + DAYS * 86400
    sig = hmac.new(_key(), str(exp).encode("ascii"), hashlib.sha256).hexdigest()[:32]
    return f"{exp}.{sig}"


def check_token(token: str | None, now: int | None = None) -> bool:
    if not token or "." not in token:
        return False
    exp_s, sig = token.split(".", 1)
    try:
        exp = int(exp_s)
    except ValueError:
        return False
    if exp < int(now or time.time()):
        return False
    want = hmac.new(_key(), str(exp).encode("ascii"), hashlib.sha256).hexdigest()[:32]
    return hmac.compare_digest(sig, want)


# ---------------------------------------------------------------- смена пароля из интерфейса

def reload() -> None:
    """Следующий password() перечитает .env (не ждём смены mtime)."""
    _env_cache["mtime"] = None


def issue_cookie(resp):
    """Кука вошедшего на 30 дней — для ответа, который должен оставить сессию открытой."""
    resp.set_cookie(COOKIE, make_token(), max_age=DAYS * 86400, httponly=True, samesite="lax")
    return resp


def set_password(new: str) -> None:
    """Записать пароль в space-data/.env (атомарно), прочие строки и комментарии не трогая.
    Переменная окружения обновляется тоже: без строки в .env password() берёт её — там не
    должен остаться старый пароль."""
    path = _env_path()
    lines = path.read_text(encoding="utf-8-sig").splitlines() if path.exists() else []
    out: list[str] = []
    done = False
    for line in lines:
        if line.strip().startswith(ENV_KEY + "="):
            if not done:
                out.append(ENV_KEY + "=" + new)
                done = True
            continue
        out.append(line)
    if not done:
        if out and out[-1].strip():
            out.append("")
        out.append(ENV_KEY + "=" + new)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as f:
        f.write(("\n".join(out) + "\n").encode("utf-8"))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    os.environ[ENV_KEY] = new
    reload()


def change_password(current: str | None, new: str, repeat: str) -> bool:
    """Из формы «Настройки → Доступ»: проверить и записать. True — пароль уже был (смена),
    False — задан впервые. Бросает PasswordError с текстом для пользователя."""
    if new != repeat:
        raise PasswordError("Новые пароли не совпадают.")
    if len(new) < 8:
        raise PasswordError("Пароль короче 8 символов.")
    if new.strip() != new or any(ch in new for ch in "\"'\r\n\t"):
        raise PasswordError("В пароле не должно быть кавычек, переводов строки и пробелов по краям.")
    had = enabled()
    if had:
        if not check_password(current or ""):
            raise PasswordError("Текущий пароль неверен.")
        if hmac.compare_digest(new, password()):
            raise PasswordError("Новый пароль совпадает с текущим.")
    try:
        set_password(new)
    except OSError:
        raise PasswordError("Не удалось записать space-data/.env") from None
    return had
