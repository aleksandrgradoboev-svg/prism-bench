"""НАША правка: модели через шлюз площадки — адрес и ключ из окружения, свой ключ канала,
отдельное имя модели в API, запрет алиасов маскировщика pii-*."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from harness.generate.adapters.registry import AdapterConfigError, build_adapter
from harness.loaders import ModelEntry, load_generation


def _entry(**access) -> dict:
    return {
        "id": "m@gw",
        "name": "m",
        "vendor": "v",
        "access": {"adapter": "openai_compat", **access},
        "capabilities": {},
    }


def test_endpoint_from_env_and_own_key():
    env = {"LITELLM_BASE_URL": "https://gw.example/v1", "LITELLM_API_KEY": "k-gw"}
    a = build_adapter(
        "openai_compat", endpoint="env:LITELLM_BASE_URL", api_key_env="LITELLM_API_KEY", env=env
    )
    assert a.base_url.rstrip("/") == "https://gw.example/v1"
    assert a.api_key == "k-gw"


def test_missing_env_endpoint_is_a_config_error_not_a_silent_default(monkeypatch):
    # адрес ищется и в os.environ: на машине с .env его туда подгружает CLI (load_runtime_env)
    # в соседнем тесте — без этой строки тест падал только там, где .env заведён
    monkeypatch.delenv("LITELLM_BASE_URL", raising=False)
    with pytest.raises(AdapterConfigError, match="LITELLM_BASE_URL"):
        build_adapter("openai_compat", endpoint="env:LITELLM_BASE_URL", env={})


def test_named_key_missing_does_not_fall_back_to_shared_key(monkeypatch):
    """Заданный api_key_env без значения — ошибка, а не тихий откат на общий ключ чужого канала."""
    monkeypatch.delenv("LITELLM_API_KEY", raising=False)
    env = {"OPENAI_COMPAT_API_KEY": "чужой", "LITELLM_BASE_URL": "https://gw.example/v1"}
    with pytest.raises(AdapterConfigError, match="LITELLM_API_KEY"):
        build_adapter(
            "openai_compat",
            endpoint="env:LITELLM_BASE_URL",
            api_key_env="LITELLM_API_KEY",
            env=env,
        )


def test_without_key_env_vendor_shared_key_is_kept():
    a = build_adapter(
        "openai_compat", endpoint="https://x/v1", env={"OPENAI_COMPAT_API_KEY": "общий"}
    )
    assert a.api_key == "общий"


def test_api_id_is_access_model_or_catalog_id():
    assert ModelEntry(**_entry(model="glm-5.3")).api_id == "glm-5.3"
    assert ModelEntry(**_entry()).api_id == "m@gw"


@pytest.mark.parametrize("field", ["id", "model"])
def test_masked_pii_models_are_rejected(field):
    data = _entry(model="pii-glm-5.3-flash") if field == "model" else _entry()
    if field == "id":
        data["id"] = "pii-glm-5.3-flash"
    with pytest.raises(ValidationError, match="pii"):
        ModelEntry(**data)


def test_catalog_gateway_entries_send_vendor_model_names():
    gen = load_generation()
    assert gen.models["glm53_litellm"].api_id == "glm-5.3"
    assert gen.models["glm53_flash_litellm"].api_id == "glm-5.3-flash"
    assert gen.models["glm53_litellm"].access.endpoint == "env:LITELLM_BASE_URL"


class _FakeTransport:
    def __init__(self):
        self.sent: dict = {}

    def request(self, method, url, *, headers, json=None, data=None, timeout=120):
        from harness.generate.transport import HttpResponse

        self.sent = json or {}
        return HttpResponse(
            status_code=200, body={"choices": [{"message": {"content": "ok"}}], "usage": {}}
        )


def test_extra_body_goes_into_request_without_overriding_own_fields():
    t = _FakeTransport()
    a = build_adapter(
        "openai_compat",
        endpoint="https://x/v1",
        extra_body={"cache": {"no-cache": True}, "model": "подмена"},
        env={},
        transport=t,
    )
    a.chat("glm-5.3", [], temperature=0.1, max_tokens=10)
    assert t.sent["cache"] == {"no-cache": True}
    assert t.sent["model"] == "glm-5.3"  # своё поле адаптера не перекрыто


def test_catalog_gateway_entries_bypass_cache():
    gen = load_generation()
    for key in ("glm53_litellm", "glm53_flash_litellm"):
        assert gen.models[key].access.extra_body == {"cache": {"no-cache": True}}


def test_ca_bundle_from_env_reaches_transport(tmp_path):
    from harness.generate.transport import RequestsTransport

    pem = tmp_path / "ca.pem"
    pem.write_text("-----BEGIN CERTIFICATE-----\n", encoding="ascii")
    a = build_adapter("openai_compat", endpoint="https://x/v1", env={"PRISM_CA_BUNDLE": str(pem)})
    assert isinstance(a.transport, RequestsTransport) and a.transport.verify.endswith(".pem")


def test_missing_ca_bundle_file_is_an_early_error(tmp_path):
    with pytest.raises(AdapterConfigError, match="PRISM_CA_BUNDLE"):
        build_adapter(
            "openai_compat",
            endpoint="https://x/v1",
            env={"PRISM_CA_BUNDLE": str(tmp_path / "нет.pem")},
        )


def test_ca_bundle_keeps_public_roots(tmp_path):
    """Внутренний CA ДОБАВЛЯЕТСЯ к корням certifi, а не заменяет их: внешние каналы живы."""
    import certifi

    pem = tmp_path / "ca.pem"
    pem.write_text(
        "-----BEGIN CERTIFICATE-----\nMARKER\n-----END CERTIFICATE-----\n", encoding="ascii"
    )
    a = build_adapter("openai_compat", endpoint="https://x/v1", env={"PRISM_CA_BUNDLE": str(pem)})
    merged = open(a.transport.verify, encoding="ascii", errors="replace").read()
    public_head = open(certifi.where(), encoding="ascii", errors="replace").read()[:200]
    assert "MARKER" in merged and public_head in merged


@pytest.mark.parametrize(
    "access",
    [
        {"adapter": "openrouter", "extra_body": {"cache": {"no-cache": True}}},
        {"adapter": "gigachat", "api_key_env": "X"},
        {"adapter": "openai_compat", "extra_body": {"stream": True}},
    ],
)
def test_channel_fields_are_validated(access):
    data = _entry()
    data["access"] = access
    with pytest.raises(ValidationError):
        ModelEntry(**data)
