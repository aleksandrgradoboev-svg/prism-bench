"""Сборка адаптера по имени из models.yaml (access.adapter) + креды из окружения.

Креды — только из env (не в репозитории); .env подхватывается автоматически (см.
harness/settings.py):
  openrouter    OPENROUTER_API_KEY
  openai_compat OPENAI_COMPAT_API_KEY (необязательно для локали) + endpoint из access
  gigachat      GIGACHAT_AUTH_KEY [+ GIGACHAT_SCOPE]
  yandexgpt     YANDEX_API_KEY + YANDEX_FOLDER_ID
  yandex_responses  YANDEX_API_KEY + YANDEX_FOLDER_ID (Responses API: gpt-oss и др.)
"""

from __future__ import annotations

import os
from pathlib import Path

from harness.settings import credentials_env

from ..transport import RequestsTransport, Transport
from .base import Adapter
from .gigachat import GigaChatAdapter
from .openai_compat import OpenAICompatAdapter
from .yandex_responses import YandexResponsesAdapter
from .yandexgpt import YandexGPTAdapter

ADAPTERS = ("openrouter", "openai_compat", "gigachat", "yandexgpt", "yandex_responses")

# Какие переменные окружения требует каждый адаптер, чтобы вообще построиться.
# Единый источник для предполётных проверок (prism doctor / ping): пусто — кред
# не нужно (openai_compat ходит на локальный endpoint, ключ опционален).
ADAPTER_REQUIRED_KEYS: dict[str, list[str]] = {
    "openrouter": ["OPENROUTER_API_KEY"],
    "openai_compat": [],
    "gigachat": ["GIGACHAT_AUTH_KEY"],
    "yandexgpt": ["YANDEX_API_KEY", "YANDEX_FOLDER_ID"],
    "yandex_responses": ["YANDEX_API_KEY", "YANDEX_FOLDER_ID"],
}

_OPENROUTER_BASE = "https://openrouter.ai/api/v1"

# Допустимые уровни рассуждений (access.reasoning_effort). Значение уходит в тело как есть;
# набор гейтит prism check — иначе опечатка всплыла бы 400-й уже на боевом прогоне.
REASONING_EFFORTS = ("none", "low", "medium", "high", "xhigh", "max")

# Какой прокси использовать на адаптер: RU — отечественный (Yandex, GigaChat),
# INTL — зарубежный (OpenRouter). openai_compat — локальный сервер, без прокси.
_PROXY_ENV = {
    "yandexgpt": "PRISM_PROXY_RU",
    "yandex_responses": "PRISM_PROXY_RU",
    "gigachat": "PRISM_PROXY_RU",
    "openrouter": "PRISM_PROXY_INTL",
}


class AdapterConfigError(RuntimeError):
    """Не хватает кред/настроек для адаптера (понятная ошибка вместо падения в сети)."""


def _require(env: dict, key: str, adapter: str) -> str:
    val = env.get(key)
    if not val:
        raise AdapterConfigError(f"адаптер {adapter}: в окружении нет {key}")
    return val


def _merged_ca_bundle(extra_pem: str) -> str:
    """НАША правка: публичные корни certifi + PEM площадки одним файлом.

    requests с путём в verify доверяет ТОЛЬКО этому файлу: дай ему один внутренний CA — и
    внешние каналы (OpenRouter, AITUNNEL, Yandex) отвалятся на TLS. Поэтому склеиваем.
    Файл кладётся во временный каталог под именем от хэша содержимого — пересобирается сам.
    """
    import hashlib
    import tempfile

    import certifi

    with open(certifi.where(), "rb") as f:
        public = f.read()
    with open(extra_pem, "rb") as f:
        extra = f.read()
    blob = public.rstrip(b"\n") + b"\n" + extra
    path = os.path.join(
        tempfile.gettempdir(), f"prism-ca-{hashlib.sha256(blob).hexdigest()[:16]}.pem"
    )
    if not os.path.isfile(path):
        with open(path, "wb") as f:
            f.write(blob)
    return path


def _resolve_endpoint(endpoint: str | None, env: dict) -> str | None:
    """НАША правка: endpoint "env:ИМЯ" — адрес из окружения/.env (адрес шлюза — свойство площадки)."""
    if not endpoint or not endpoint.startswith("env:"):
        return endpoint
    name = endpoint[len("env:") :].strip()
    val = env.get(name) or os.environ.get(name)
    if not val:
        raise AdapterConfigError(f"адрес канала: в окружении и .env нет {name}")
    return val


def build_adapter(
    adapter_name: str,
    *,
    endpoint: str | None = None,
    reasoning_effort: str | None = None,
    api_key_env: str | None = None,
    extra_body: dict | None = None,
    env: dict | None = None,
    transport: Transport | None = None,
    timeout: int = 120,
    api_key_file: str | None = None,
    session_header: str | None = None,
) -> Adapter:
    """Сконструировать адаптер по имени. endpoint — из access.endpoint (для openai_compat;
    "env:ИМЯ" — из окружения); reasoning_effort — из access.reasoning_effort (Responses API:
    "none" гасит reasoning); api_key_env — из access.api_key_env (свой ключ канала)."""
    env = credentials_env() if env is None else env
    endpoint = _resolve_endpoint(endpoint, env)

    # Потолок ожидания ответа. Медленной модели 120 с не хватает, и ретраи не спасают — каждая
    # попытка упирается в тот же потолок, прогон остаётся неполным. PRISM_HTTP_TIMEOUT поднимает
    # его на весь прогон (рантайм-ручка, как PRISM_CONCURRENCY); мусор в значении игнорируем,
    # чтобы опечатка в .env не валила генерацию.
    raw = os.environ.get("PRISM_HTTP_TIMEOUT", "").strip()
    if raw.isdigit():
        timeout = max(timeout, int(raw))

    # прокси на группу каналов: явный transport (тесты) приоритетнее; иначе при заданном
    # PRISM_PROXY_* строим транспорт с прокси, без него — None (адаптер берёт default_transport)
    if transport is None:
        proxy = env.get(_PROXY_ENV.get(adapter_name, ""))
        # НАША правка: PRISM_CA_BUNDLE — PEM внутреннего CA площадки (requests не видит
        # системное хранилище Windows). Заданный, но отсутствующий файл — ошибка сразу.
        ca = env.get("PRISM_CA_BUNDLE") or os.environ.get("PRISM_CA_BUNDLE")
        if ca and not os.path.isfile(ca):
            raise AdapterConfigError(f"PRISM_CA_BUNDLE: файла нет — {ca}")
        if proxy or ca:
            transport = RequestsTransport(verify=_merged_ca_bundle(ca) if ca else True, proxy=proxy)

    if adapter_name == "openrouter":
        return OpenAICompatAdapter(
            base_url=_OPENROUTER_BASE,
            api_key=_require(env, "OPENROUTER_API_KEY", adapter_name),
            transport=transport,
            timeout=timeout,
            extra_headers={
                "HTTP-Referer": "https://github.com/genlab-1c/prism",
                "X-Title": "PRISM",
            },
            reasoning_effort=reasoning_effort,
        )

    if adapter_name == "openai_compat":
        if not endpoint:
            raise AdapterConfigError("адаптер openai_compat: не задан access.endpoint")
        # НАША правка: свой ключ канала, если задан (иначе общий, как у вендора). Заданное имя,
        # которого нет в окружении, — ошибка, а не тихий откат на общий ключ чужого канала.
        if api_key_file:  # НАША правка (этап 6г): ключ выпускает сервис стенда, файлом
            path = Path(api_key_file)
            if not path.is_absolute():
                from harness.loaders import PRISM

                path = PRISM / path
            if not path.is_file() or not path.read_text(encoding="utf-8").strip():
                raise AdapterConfigError(
                    f"{adapter_name} (access.api_key_file): нет ключа в {path} — сервис стенда не поднят?"
                )
            api_key = path.read_text(encoding="utf-8").strip()
        elif api_key_env:
            api_key = _require(
                {**os.environ, **env}, api_key_env, f"{adapter_name} (access.api_key_env)"
            )
        else:
            api_key = env.get("OPENAI_COMPAT_API_KEY")
        return OpenAICompatAdapter(
            base_url=endpoint,
            api_key=api_key,
            extra_body=extra_body,
            transport=transport,
            timeout=timeout,
            reasoning_effort=reasoning_effort,
            session_header=session_header,
        )

    if adapter_name == "gigachat":
        # Российский корневой сертификат — боевой транспорт без проверки CA (см. transport.py).
        # Верхний блок прокси строит транспорт с verify=True по умолчанию, поэтому для GigaChat
        # пересобираем его с verify=False, сохраняя прокси. Фейковый транспорт из тестов
        # (не RequestsTransport) не трогаем.
        if transport is None or isinstance(transport, RequestsTransport):
            transport = RequestsTransport(verify=False, proxy=env.get("PRISM_PROXY_RU"))
        return GigaChatAdapter(
            auth_key=_require(env, "GIGACHAT_AUTH_KEY", adapter_name),
            scope=env.get("GIGACHAT_SCOPE", "GIGACHAT_API_PERS"),
            transport=transport,
            timeout=timeout,
        )

    if adapter_name == "yandexgpt":
        return YandexGPTAdapter(
            api_key=_require(env, "YANDEX_API_KEY", adapter_name),
            folder_id=_require(env, "YANDEX_FOLDER_ID", adapter_name),
            transport=transport,
            timeout=timeout,
        )

    if adapter_name == "yandex_responses":
        return YandexResponsesAdapter(
            api_key=_require(env, "YANDEX_API_KEY", adapter_name),
            folder_id=_require(env, "YANDEX_FOLDER_ID", adapter_name),
            reasoning_effort=reasoning_effort,
            transport=transport,
            timeout=max(timeout, 300),  # reasoning может быть долгим → даём время
        )

    raise AdapterConfigError(f"неизвестный адаптер {adapter_name!r}; есть: {ADAPTERS}")
