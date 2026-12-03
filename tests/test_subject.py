"""Критерий этапа 5: один манифест — один отпечаток; смена любого слоя — другой. Без сети."""

from __future__ import annotations

import pytest

from harness import subject as subj
from harness.loaders import load_generation

GEN = load_generation()
KEY = "glm53_flash_litellm"
NAV_SPEC = {"name": "spec", "kind": "spec", "registry": "x"}
NAV_GYR = {
    "name": "gyrfalcon",
    "kind": "mcp",
    "registry": "y",
    "server": "gyrfalcon@0.1.26",
    "tools": "aaaa",
    "tool_count": 17,
}


def fp(manifest: subj.Manifest, nav=NAV_SPEC, params=None, prompts=None, models=None) -> str:
    models = models or GEN.models
    ident = subj.subject_identity(
        manifest,
        models[manifest.model],
        params if params is not None else GEN.params,
        nav,
        prompts if prompts is not None else GEN.prompts,
    )
    return subj.fingerprint(ident)


BASE = subj.Manifest(model=KEY)


def test_same_manifest_same_fingerprint():
    assert fp(BASE) == fp(subj.Manifest(model=KEY)) and len(fp(BASE)) == subj.FP_LEN


def test_manifest_name_is_not_identity():
    """Переименовать файл манифеста — не сменить испытуемого."""
    assert fp(BASE) == fp(BASE.model_copy(update={"name": "другое-имя"}))


@pytest.mark.parametrize(
    "change",
    [
        {"model": "glm53_litellm"},
        {"edition": "нет-такого-издания"},
        {"agent": "claude-code"},
        {"skills": {"repo": "x", "commit": "abc"}},
        {"rules": "README.md"},
    ],
)
def test_any_manifest_layer_changes_fingerprint(change):
    assert fp(BASE) != fp(BASE.model_copy(update=change))


def test_navigator_layer_changes_fingerprint():
    assert fp(BASE, NAV_SPEC) != fp(BASE, NAV_GYR)
    # тот же навигатор, другой набор инструментов (профиль) или версия — другой испытуемый
    assert fp(BASE, NAV_GYR) != fp(BASE, {**NAV_GYR, "tools": "bbbb"})
    assert fp(BASE, NAV_GYR) != fp(BASE, {**NAV_GYR, "server": "gyrfalcon@0.1.27"})


class FakeClient:
    def __init__(self, text: str, is_error: bool = False):
        self.text, self.is_error, self.calls = text, is_error, []

    def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        return self.text, self.is_error


PROBE = {
    "tool": "assist_bsl",
    "arguments": {"project": "B12", "task": "x"},
    "fields": ["platform_api.source_bytes"],
    "expect": {"platform_api.available": True},
    "hint": "пересобрать",
}
HELP_ON = '{"platform_api": {"available": true, "source_bytes": 42829930}}'


def test_probe_takes_fields_from_registry():
    c = FakeClient(HELP_ON)
    got = subj.probe_identity(c, PROBE)
    assert got == {"platform_api.available": True, "platform_api.source_bytes": 42829930}
    assert c.calls == [("assist_bsl", {"project": "B12", "task": "x"})]


@pytest.mark.parametrize(
    "text,is_error,needle",
    [
        ('{"platform_api": {"available": false, "source_bytes": 0}}', False, "пересобрать"),
        ('{"platform_api": {"available": true}}', False, "source_bytes"),
        ("не JSON", False, "не JSON"),
        (HELP_ON, True, "ошибка инструмента"),
    ],
)
def test_probe_refuses_navigator_without_declared_capability(text, is_error, needle):
    """Справки нет — эксперимент не стартует, а не меряет урезанный навигатор под прежним именем."""
    with pytest.raises(ValueError, match=needle):
        subj.probe_identity(FakeClient(text, is_error), PROBE)


def test_probe_result_changes_fingerprint():
    a = {**NAV_GYR, "probe": {"platform_api.source_bytes": 42829930}}
    b = {**NAV_GYR, "probe": {"platform_api.source_bytes": 40000000}}  # другая версия платформы
    assert len({fp(BASE, NAV_GYR), fp(BASE, a), fp(BASE, b)}) == 3


def test_gyrfalcon_registry_requires_platform_help():
    from harness.navigators.registry import load

    probe = load("gyrfalcon")["identity_probe"]
    assert probe["expect"] == {"platform_api.available": True}


def test_model_params_and_prompts_change_fingerprint():
    params = {
        **GEN.params,
        "model_params": {**GEN.params.get("model_params", {}), KEY: {"temperature": 0.7}},
    }
    assert fp(BASE) != fp(BASE, params=params)
    assert fp(BASE) != fp(BASE, prompts={**GEN.prompts, "B": "другой промпт"})


def test_gateway_host_only_no_secrets(monkeypatch):
    monkeypatch.setenv("LITELLM_BASE_URL", "https://user:secret@gw.example:8443/v1?token=zzz")
    ident = subj.model_identity(KEY, GEN.models[KEY], GEN.params)
    assert ident["gateway_host"] == "gw.example"
    blob = str(ident)
    assert "secret" not in blob and "zzz" not in blob


def test_gateway_change_changes_fingerprint(monkeypatch):
    monkeypatch.setenv("LITELLM_BASE_URL", "https://gw-a.example/v1")
    a = fp(BASE)
    monkeypatch.setenv("LITELLM_BASE_URL", "https://gw-b.example/v1")
    assert fp(BASE) != a


def test_load_manifest_from_subjects_dir():
    m = subj.load_manifest("subjects/glm53flash-gyrfalcon.yaml")
    assert (m.name, m.model, m.navigator, m.edition) == (
        "glm53flash-gyrfalcon",
        KEY,
        "gyrfalcon",
        "core",
    )


@pytest.mark.parametrize(
    "api,answered,mismatch",
    [
        ("glm-5.3", "glm-5.3", False),
        ("glm-5.3", "GLM-5.3", False),
        ("glm-5.3", "openai/glm-5.3", False),
        ("glm-5.3", "", False),
        ("glm-5.3", "glm-5.3-flash", True),
        ("glm-5.3", "qwen3.6", True),
    ],
)
def test_answered_mismatch(api, answered, mismatch):
    assert subj.answered_mismatch(api, answered) is mismatch


def test_stand_is_separate_from_subject():
    s = subj.stand_info()
    assert set(s) == {"harness_commit", "dirty"}
    ident = subj.subject_identity(BASE, GEN.models[KEY], GEN.params, NAV_SPEC, GEN.prompts)
    assert "harness_commit" not in str(ident)
