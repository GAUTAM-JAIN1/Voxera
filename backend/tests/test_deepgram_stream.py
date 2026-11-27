import json

import pytest
from fastapi import FastAPI, WebSocket
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from backend.services import deepgram_stream as ds


def _results(text, is_final, speech_final=False, conf=0.9):
    return json.dumps({"type": "Results", "is_final": is_final, "speech_final": speech_final,
                       "channel": {"alternatives": [{"transcript": text, "confidence": conf}]}})


def test_interim_and_final_parsing():
    assert ds.parse_deepgram_message(_results("namaste", False)) == {"type": "interim", "text": "namaste"}
    out = ds.parse_deepgram_message(_results("menu kya hai", True, True))
    assert out == {"type": "final", "text": "menu kya hai", "speech_final": True, "confidence": 0.9}


def test_empty_results_dropped_but_empty_speech_final_kept():
    assert ds.parse_deepgram_message(_results("", False)) is None
    assert ds.parse_deepgram_message(_results("", True, False)) is None
    assert ds.parse_deepgram_message(_results("", True, True))["speech_final"] is True


def test_utterance_end_and_garbage():
    assert ds.parse_deepgram_message(json.dumps({"type": "UtteranceEnd"})) == {"type": "utterance_end"}
    assert ds.parse_deepgram_message("not json") is None
    assert ds.parse_deepgram_message(json.dumps({"type": "Metadata"})) is None


def test_control_whitelist():
    assert ds.parse_control_message('{"type": "KeepAlive"}') == "KeepAlive"
    assert ds.parse_control_message('{"type": "Finalize"}') == "Finalize"
    assert ds.parse_control_message('{"type": "CloseStream"}') is None
    assert ds.parse_control_message("x") is None


def test_url_has_expected_params(monkeypatch):
    monkeypatch.setenv("DEEPGRAM_MODEL", "nova-3")
    monkeypatch.setenv("DEEPGRAM_LANGUAGE", "hi")
    url = ds.build_deepgram_url()
    for part in ("model=nova-3", "language=hi", "encoding=linear16", "sample_rate=16000",
                 "endpointing=350", "utterance_end_ms=1000", "interim_results=true", "vad_events=true"):
        assert part in url
    assert "Token" not in url and "api_key" not in url


def test_missing_key_closes_4403(monkeypatch):
    monkeypatch.setattr(ds.settings, "DEEPGRAM_API_KEY", "", raising=False)
    app = FastAPI()

    @app.websocket("/ws/voice/stt")
    async def _ep(ws: WebSocket):
        await ds.proxy_stt_socket(ws)

    with pytest.raises(WebSocketDisconnect) as exc:
        with TestClient(app).websocket_connect("/ws/voice/stt") as sock:
            sock.receive_text()
    assert exc.value.code == 4403
