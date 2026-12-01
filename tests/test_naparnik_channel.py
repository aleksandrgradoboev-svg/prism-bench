"""Канал «Напарник» (НАШЕ, этап 6г): ключ канала из файла и своя сессия на каждый прогон — офлайн."""

from __future__ import annotations

import pytest

from harness.generate.adapters.registry import AdapterConfigError, build_adapter
from harness.generate.run import GenerationRunner
from harness.generate.types import ChatMessage, LLMResult
from harness.loaders import ModelAccess, ModelEntry, load_generation


class Recorder:
    def __init__(self):
        self.headers: list[dict] = []

    def request(self, method, url, *, headers, json=None, data=None, timeout=None):
        from harness.generate.transport import HttpResponse

        self.headers.append(dict(headers))
        body = {
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "model": "naparnik",
        }
        return HttpResponse(status_code=200, body=body, text="")


def test_api_key_from_file(tmp_path):
    key = tmp_path / "gateway.token"
    key.write_text("tok-123\n", encoding="utf-8")
    a = build_adapter("openai_compat", endpoint="http://gw/v1", api_key_file=str(key), env={})
    assert a.api_key == "tok-123"


def test_missing_key_file_is_config_error(tmp_path):
    with pytest.raises(AdapterConfigError, match="сервис стенда не поднят"):
        build_adapter(
            "openai_compat", endpoint="http://gw/v1", api_key_file=str(tmp_path / "нет"), env={}
        )


def test_session_header_sent_only_when_set():
    rec = Recorder()
    a = build_adapter(
        "openai_compat",
        endpoint="http://gw/v1",
        session_header="x-session-id",
        env={},
        transport=rec,
    )
    a.chat("naparnik", [ChatMessage.user("q")])
    assert "x-session-id" not in rec.headers[-1]  # сессию ставит оркестратор перед прогоном
    a.session_id = "prism-B1-n-0-abc"
    a.chat("naparnik", [ChatMessage.user("q")])
    assert rec.headers[-1]["x-session-id"] == "prism-B1-n-0-abc"


class Sessioned:
    """Сценарный адаптер с каналом сессий: запоминает session_id каждого обращения."""

    session_header = "x-session-id"

    def __init__(self):
        self.session_id = None
        self.seen: list[str] = []

    def chat(self, model_id, messages, **kw):
        self.seen.append(self.session_id)
        return LLMResult(
            success=True, content="```bsl\nФункция Ф() Экспорт\nКонецФункции\n```", tokens_total=5
        )


@pytest.mark.parametrize("edition", ["core", "agent"])
def test_each_run_gets_own_session(edition):
    models = {
        "n": ModelEntry(
            id="naparnik@test",
            name="N",
            vendor="1c",
            access=ModelAccess(adapter="openai_compat", session_header="x-session-id"),
            capabilities={"supports_seed": False, "supports_tools": True},
        )
    }
    params = {"max_tokens": 1000, "concurrency": 1, "model_params": {"n": {"runs": 3}}}
    adapter = Sessioned()
    runner = GenerationRunner(models=models, params=params, adapter_factory=lambda k, e: adapter)
    runner.run_experiment("A", model_keys=["n"], task_ids=["A1"], edition_name=edition, write=False)
    assert len(adapter.seen) == 3 and len(set(adapter.seen)) == 3  # три прогона — три диалога
    assert all(s and s.startswith("prism-A1-n-") for s in adapter.seen)


def test_catalog_entry():
    m = load_generation().models["naparnik"]
    assert m.access.session_header == "x-session-id" and m.access.api_key_file
    assert m.capabilities["supports_tools"] and not m.capabilities["supports_seed"]
