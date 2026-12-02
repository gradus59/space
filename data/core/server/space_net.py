"""Адрес этого ПК в домашней сети — каким его видят телефон и другие устройства.

Сервер локальный: в браузере на самом ПК это 127.0.0.1, а телефону нужен адрес сетевого
интерфейса. Определение: адрес интерфейса с маршрутом по умолчанию (UDP-connect ничего не
шлёт — лишь спрашивает таблицу маршрутизации, мгновенно и без сети) плюс все адреса машины;
из них выбирается «домашний» (192.168.* приоритетнее 10.* и 172.16–31.*: VPN и виртуальные
адаптеры дают те же диапазоны, а домашний роутер почти всегда 192.168.x.x). Результат
кешируется и обновляется в фоновом потоке раз в минуту (DHCP может выдать другой адрес) —
рендер страницы никогда не ждёт сеть.
"""
from __future__ import annotations

import socket
import threading
import time

import space_config as cfg

REFRESH_S = 60
_cache: dict = {"ip": None, "at": 0.0}
_lock = threading.Lock()
_thread: threading.Thread | None = None


def lan_listening() -> bool:
    """Сервер слушает сеть (0.0.0.0), а не только этот ПК — телефону есть куда стучаться."""
    return cfg.HOST not in ("", "127.0.0.1", "localhost", "::1")


def _route_ip() -> str | None:
    for target in (("8.8.8.8", 80), ("1.1.1.1", 80)):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(target)
            return s.getsockname()[0]
        except OSError:
            continue
        finally:
            s.close()
    return None


def _machine_ips() -> set[str]:
    try:
        return {info[4][0] for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)}
    except (OSError, UnicodeError):
        return set()


def _usable(ip: str | None) -> str | None:
    """Петля и автонастройка без DHCP (169.254.*) телефону не нужны."""
    if not ip or ip.startswith("127.") or ip.startswith("169.254."):
        return None
    return ip


def _score(ip: str, hint: str | None) -> tuple[int, bool]:
    try:
        a, b = (int(x) for x in ip.split(".")[:2])
    except ValueError:
        return (-1, False)
    if a == 192 and b == 168:
        cls = 3
    elif a == 10 or (a == 172 and 16 <= b <= 31):
        cls = 2
    else:
        cls = 0
    return (cls, ip == hint)


def detect() -> str | None:
    """Честное определение: перебор адресов машины может занять десятки миллисекунд."""
    hint = _route_ip()
    pool = {ip for ip in _machine_ips() | ({hint} if hint else set()) if _usable(ip)}
    return max(pool, key=lambda ip: _score(ip, hint)) if pool else None


def refresh() -> str | None:
    ip = detect()
    with _lock:
        _cache.update(ip=ip, at=time.time())
    return ip


def _loop() -> None:
    while True:
        try:
            refresh()
        except Exception:  # noqa: BLE001 - определение адреса не должно ронять поток
            pass
        time.sleep(REFRESH_S)


def _ensure_thread() -> None:
    global _thread
    if _thread is None or not _thread.is_alive():
        _thread = threading.Thread(target=_loop, daemon=True, name="lan-ip")
        _thread.start()


def lan_ip() -> str | None:
    """Кешированный IPv4 этого ПК; None — сеть не слушается или адрес не найден."""
    if not lan_listening():
        return None
    with _lock:
        first = _cache["at"] == 0.0
        if first:
            # самый первый рендер после старта: подсказка маршрута читается мгновенно,
            # полный перебор адаптеров поток уточнит сам (запускаем сразу же)
            _cache.update(ip=_usable(_route_ip()), at=time.time())
        if first or time.time() - _cache["at"] >= REFRESH_S:
            _ensure_thread()
        return _cache["ip"]


def lan_url() -> str | None:
    """`192.168.1.x:8800` для телефона; None — пункт не показываем."""
    ip = lan_ip()
    return f"{ip}:{cfg.PORT}" if ip else None
