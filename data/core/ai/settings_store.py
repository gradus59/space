"""AI settings of the space (user data): which pi agent (provider/model) serves which task.

Stored in space-data/settings.json. Films add-with-AI reads "films_model", recipes (parser of
pasted text, nutrition hints) read "recipes_model", news (batch classification) read
"news_model" from here;
space_llm runs it through `pi -p`, so every call still lands in the agent journal.
"""
from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

import space_config as cfg

SETTINGS_PATH = cfg.SPACE_DATA / "settings.json"
# Suggestions for the model picker: our local provider + proven remote ids + ~/.pi/agent/models.json
PRESETS = ["space/gemma-4-e4b-it-qat", "zai/glm-5.3", "zai/glm-5.3-flash", "zai/glm-4.7"]
DEFAULTS = {"films_model": "space/gemma-4-e4b-it-qat", "recipes_model": "space/gemma-4-e4b-it-qat",
            "news_model": "mimo/mimo-v2.6-flash",  # разбор новостей; thinking :low см. news_agent
            "console_cwd": "",
            "rec_trigger_added": "2", "rec_trigger_watched": "2"}  # фильмы: порог пересчёта рекомендаций


def load() -> dict:
    try:
        data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {**DEFAULTS, **data}
    except (OSError, ValueError):
        pass
    return dict(DEFAULTS)


def _write(data: dict) -> None:
    tmp = SETTINGS_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(SETTINGS_PATH)


def save(model: str) -> str:
    """Агент для фильмов (историческое имя; новое — save_value)."""
    return save_value("films_model", model)


def save_value(key: str, value: str) -> str:
    """Сохранить модель для задачи (films_model, recipes_model). Пустое значение не принимаем."""
    value = value.strip()
    if not value:
        raise ValueError("пустая модель")
    if key not in DEFAULTS or key == "console_cwd":
        raise ValueError(f"неизвестный ключ: {key}")
    data = load()
    data[key] = value
    _write(data)
    return value


def set_value(key: str, value: str) -> str:
    """Сохранить строковый ключ (например, console_cwd), не трогая остальные."""
    data = load()
    data[key] = value
    _write(data)
    return value


def get(key: str) -> str:
    value = load().get(key) or DEFAULTS.get(key)
    return value if isinstance(value, str) and value.strip() else DEFAULTS[key]


def get_int(key: str, default: int) -> int:
    """Числовой ключ (интервал обновления новостей в минутах, срок хранения шума в днях)."""
    try:
        return int(str(load().get(key) or "").strip())
    except ValueError:
        return default


def router_model_levels() -> dict[str, list[str]]:
    """Available pi thinking levels, following model-level map defaults."""
    agent = Path.home() / ".pi" / "agent"
    result = {model: ["off"] for model in model_presets()}
    for filename, nested in (("models-store.json", False), ("models.json", True)):
        try:
            data = json.loads((agent / filename).read_text(encoding="utf-8"))
            providers = data.get("providers", {}) if nested else data
            for pid, provider in providers.items():
                for model in provider.get("models", []):
                    if not isinstance(model, dict) or not model.get("id"):
                        continue
                    key = f"{pid}/{model['id']}"
                    if model.get("reasoning"):
                        mapping = model.get("thinkingLevelMap") or {}
                        levels = [x for x in ("off", "minimal", "low", "medium", "high")
                                  if mapping.get(x, x) is not None]
                        levels += [x for x in ("xhigh", "max") if mapping.get(x) is not None]
                        result[key] = levels
                    elif "reasoning" in model:
                        result[key] = ["off"]
        except (OSError, ValueError, AttributeError, TypeError):
            continue
    return result


def add_router_preset(pid: str, name: str, thinker_model: str, thinker_level: str,
                      doer_model: str, doer_level: str) -> None:
    pid, name = pid.strip(), name.strip()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", pid):
        raise ValueError("ID: латинские строчные буквы, цифры, дефис и подчёркивание")
    if not name or len(name) > 100:
        raise ValueError("Укажите название длиной до 100 символов")
    levels = router_model_levels()
    for model, level in ((thinker_model, thinker_level), (doer_model, doer_level)):
        if level not in levels.get(model, []):
            raise ValueError("Модель или уровень размышления недоступны")
    data = load()
    presets = data.get("router_presets", [])
    if not isinstance(presets, list):
        raise ValueError("Некорректный список пресетов в настройках")
    if any(isinstance(p, dict) and p.get("id") == pid for p in presets):
        raise ValueError("Пресет с таким ID уже существует")
    presets.append({"id": pid, "name": name, "thinker": {"model": thinker_model, "level": thinker_level},
                    "doer": {"model": doer_model, "level": doer_level}})
    data["router_presets"] = presets
    _write(data)


def delete_router_preset(pid: str) -> None:
    """Remove only the requested preset, preserving the other settings."""
    data = load()
    presets = data.get("router_presets", [])
    if not isinstance(presets, list):
        raise ValueError("Некорректный список пресетов в настройках")
    remaining = [p for p in presets if not isinstance(p, dict) or p.get("id") != pid]
    if len(remaining) == len(presets):
        raise ValueError("Пресет не найден")
    data["router_presets"] = remaining
    _write(data)


def model_presets() -> list[str]:
    """Модели для выбора: пресеты, свои провайдеры из ~/.pi/agent/models.json
    и кеш каталога pi из ~/.pi/agent/models-store.json (то, что pi показывает в /model:
    google/zai/deepseek…). Читается при каждом обращении — страница подтягивает
    свежий список без перезапуска сервера."""
    agent = Path.home() / ".pi" / "agent"
    ids: list[str] = []

    def collect(path: Path, key: str | None) -> None:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        providers = data.get("providers", {}) if key else data
        for pid, pdata in providers.items():
            if not isinstance(pdata, dict):
                continue
            for m in pdata.get("models", []):
                mid = m.get("id") if isinstance(m, dict) else m
                if mid:
                    ids.append(f"{pid}/{mid}")

    collect(agent / "models.json", "providers")      # свои провайдеры (ai_studio, mimo, lmstudio…)
    collect(agent / "models-store.json", None)        # кеш каталога pi (обновляется сам)
    out, seen = [], set()
    for p in PRESETS + ids:
        if p not in seen:
            seen.add(p)
            out.append(p)
    return out
