"""启动期不该为「暂时用不上的重依赖」付导入代价。

`requests` 连带 urllib3、http.client 和 importlib.metadata，本机实测约 0.29 秒。
桌面程序起来的那一刻不发任何请求，这段时间纯属白等。

这里钉的是 `core.llm`：它原本在 `__init__` 里 eager 导入 `LLMClient`，于是连
`from core.llm.types import APIConfig` 都要先付这 0.29 秒（导入子模块会先执行父
包的 `__init__`）。改成 PEP 562 惰性导出之后，这条路径干净了。

**注意这不等于「启动不再导入 requests」**：`subforge_app.components.__init__`
仍然 eager 导入 `.providers`，而后者 import requests；`core.subtitle_checks.
dictionaries` 与 `gui.pages.components_settings_page` 都会走到那里。清掉那条路
径要动组件层的公共导出面和 GUI 侧的模块级导入，是另一件事。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

_PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _probe(source: str) -> str:
    """在干净的解释器里跑一段探针，返回它的 stdout。

    只能用子进程：sys.modules 在测试进程里早被别的用例填满了，
    「导入 A 会不会连带导入 B」这种问题在进程内问不出真话。
    """
    result = subprocess.run(
        [sys.executable, "-c", source],
        cwd=str(_PROJECT_ROOT),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


@pytest.mark.serial
def test_importing_core_llm_does_not_drag_requests_in():
    output = _probe(
        "import sys, core.llm;"
        "print('requests' in sys.modules, 'urllib3' in sys.modules,"
        " 'core.llm.client' in sys.modules)"
    )
    assert output == "False False False"


@pytest.mark.serial
def test_importing_the_types_module_does_not_drag_requests_in():
    """`gui.main_window` 走的就是这一行，它是当初把 requests 拖进启动期的那条边。"""
    output = _probe(
        "import sys;"
        "from core.llm.types import APIConfig;"
        "print('requests' in sys.modules)"
    )
    assert output == "False"


@pytest.mark.serial
def test_the_lazy_export_still_hands_back_the_real_client():
    """惰性化不能改变调用方的写法：`from core.llm import LLMClient` 必须照旧可用。"""
    output = _probe(
        "import sys;"
        "from core.llm import LLMClient;"
        "import core.llm.client as client_module;"
        "print(LLMClient is client_module.LLMClient, 'requests' in sys.modules)"
    )
    assert output == "True True"


@pytest.mark.serial
def test_attribute_access_on_the_package_also_resolves_the_client():
    output = _probe(
        "import core.llm;"
        "print(core.llm.LLMClient.__name__, 'LLMClient' in dir(core.llm))"
    )
    assert output == "LLMClient True"


def test_an_unknown_attribute_still_raises_attribute_error():
    """惰性 `__getattr__` 最容易搞砸的就是这条：把打错的名字变成一个 None。"""
    import core.llm

    with pytest.raises(AttributeError, match="no attribute 'NotAThing'"):
        core.llm.NotAThing


def test_the_public_export_list_is_unchanged():
    """`__all__` 是对外承诺，惰性化不许动它——`from core.llm import *` 也要照旧。"""
    import core.llm

    assert "LLMClient" in core.llm.__all__
    for name in core.llm.__all__:
        assert getattr(core.llm, name) is not None, name
