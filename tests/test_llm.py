# LLMClient의 실제 Ollama 호출 설정과 오류 전달을 검증하는 테스트
import pytest
import requests

from src.llm import LLMClient


class _Resp:
    def __init__(self, status, body):
        self.status_code = status
        self.ok = status < 400
        self._body = body

    def json(self):
        return self._body


def _client(monkeypatch, resp, sent):
    def post(url, json=None, timeout=None):
        sent.update(json=json, timeout=timeout)
        return resp

    monkeypatch.setattr(requests, "post", post)
    llm = LLMClient()
    llm._available = True
    return llm


def test_request_uses_local_model_settings(monkeypatch):
    sent = {}
    llm = _client(monkeypatch, _Resp(200, {"response": "ok"}), sent)
    assert llm.generate("q") == "ok"
    assert sent["json"]["think"] is False
    assert sent["json"]["options"]["num_ctx"] == llm.cfg.ollama_num_ctx
    assert sent["timeout"] == llm.cfg.ollama_timeout


def test_http_error_is_not_silently_swallowed(monkeypatch):
    llm = _client(monkeypatch, _Resp(404, {"error": "model not found"}), {})
    with pytest.raises(RuntimeError, match="model not found"):
        llm.generate("q")


def test_num_gpu_sent_only_when_set(monkeypatch):
    sent = {}
    llm = _client(monkeypatch, _Resp(200, {"response": "ok"}), sent)
    monkeypatch.setattr(llm.cfg, "ollama_num_gpu", "")
    llm.generate("q")
    assert "num_gpu" not in sent["json"]["options"]
    monkeypatch.setattr(llm.cfg, "ollama_num_gpu", "0")
    llm.generate("q")
    assert sent["json"]["options"]["num_gpu"] == 0
