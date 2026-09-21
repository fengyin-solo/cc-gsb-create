"""测试公共夹具：把整机共享的网关状态指到临时目录。

整机共享的档位与槽位默认落在 ~/.codex/cc-gsb-create/runtime/，那是真实运行在用的
状态：测试往里写会改掉在跑批次的并发档位（甚至把槽位占住）。所以统一隔离。
"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _isolated_shared_runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("CC_GSB_RUNTIME_HOME", str(tmp_path / "gsb-runtime"))
    yield
