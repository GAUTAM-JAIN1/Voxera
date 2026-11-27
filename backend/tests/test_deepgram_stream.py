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
                 "endpointing=550", "utterance_end_ms=1200", "interim_results=true", "vad_events=true"):
        assert part in url
    assert "Token" not in url and "api_key" not in url


def test_url_sample_rate_and_keyword_boosting():
    # nova-3 uses keyterm
    url_nova3 = ds.build_deepgram_url(model="nova-3", sample_rate=48000, keywords=["CPVC Pipe", "Bib Cock"])
    assert "sample_rate=48000" in url_nova3
    assert "keyterm=CPVC+Pipe" in url_nova3 or "keyterm=CPVC%20Pipe" in url_nova3
    assert "keyterm=Bib+Cock" in url_nova3 or "keyterm=Bib%20Cock" in url_nova3

    # nova-2 uses keywords
    url_nova2 = ds.build_deepgram_url(model="nova-2", sample_rate=48000, keywords=["Canter", "Container"])
    assert "sample_rate=48000" in url_nova2
    assert "keywords=Canter" in url_nova2
    assert "keywords=Container" in url_nova2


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


def test_get_agent_keywords_loads_from_db_without_import_error(tmp_path, monkeypatch):
    import asyncio
    from decimal import Decimal
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from backend import database
    from backend.database import Base
    from backend.models import Agent, CatalogItem, User
    from backend.services import catalog_cache

    async def _go():
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'dg_kw.db'}")
        factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with factory() as s:
            s.add(User(id="u1", name="U", email="u@t.test", password_hash="x"))
            s.add(Agent(id="a-kw", user_id="u1", name="Biryani House", business_type="order"))
            s.add(CatalogItem(id="c1", agent_id="a-kw", owner_id="u1", name="Mutton Biryani",
                              category="Main", price=Decimal("440"), in_stock=True, aliases=["mutton", "briyani"]))
            s.add(CatalogItem(id="c2", agent_id="a-kw", owner_id="u1", name="Coca-Cola",
                              category="Drinks", price=Decimal("40"), in_stock=True, aliases=["thanda", "coke"]))
            await s.commit()

        catalog_cache._clear_cache_for_tests()
        monkeypatch.setattr(database, "async_session_factory", factory)
        terms = await ds.get_agent_keywords("a-kw")
        await engine.dispose()
        return terms

    terms = asyncio.run(_go())
    assert "Mutton Biryani" in terms
    assert "mutton" in terms
    assert "Coca-Cola" in terms
    assert "thanda" in terms
    assert len(terms) >= 6
