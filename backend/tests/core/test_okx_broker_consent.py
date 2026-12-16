from dataclasses import replace

from astra_backend import okx_broker
from scripts.okx_runtime import OKXEnvironment


def test_opt_out_survives_key_rotation_and_mode_switch(tmp_path, monkeypatch):
    path = tmp_path / "consent.json"
    monkeypatch.setattr(okx_broker, "_path", lambda: path)
    env = OKXEnvironment("demo", "test-key", "test-secret", "test-pass")
    assert okx_broker._is_active(env, okx_broker._read(path))
    okx_broker.save(env, False)
    rotated = replace(env, api_key="replacement")
    for account in (env, rotated, replace(rotated, mode="live")):
        assert not okx_broker._is_active(account, okx_broker._read(path))
