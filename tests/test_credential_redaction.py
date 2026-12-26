"""脱敏簇的回归守卫。

每一条都带正向对照：先证明「秘密真的进入了被测路径」和「脱敏真的跑过」
（占位符出现在结果里），再断言「秘密不在输出里」。缺了正向对照，
`assert secret not in text` 在链路被整条删掉、输入本来就没有秘密、
或者日志压根没产生时全都恒真——这正是 S9 记录的四条假通过用例的形态。
"""

from __future__ import annotations

import dataclasses
import logging
import threading

import pytest

from core.llm.types import (
    API_SECRET_FIELDS,
    APIConfig,
    APIError,
    PROVIDER_DEFAULTS,
    api_semantic_payload,
)
from core.llm.client import LLMClient
from core.redaction import REDACTED, REDACTED_VALUE, redact_command, redact_text
from gui.api_settings_form import ApiSettingsForm, FetchModelsWorker


# ---------------------------------------------------------------- 共用脱敏工具


@pytest.mark.parametrize(
    "raw, secret",
    [
        ("Authorization: Bearer sk-proj-REALKEY-9f3c", "sk-proj-REALKEY-9f3c"),
        ("NVIDIA rejected nvapi-FAKE_TOKEN-12345678", "nvapi-FAKE_TOKEN-12345678"),
        ('{"error": {"message": "bad key sk-live-0123456789ab"}}', "sk-live-0123456789ab"),
        ('{"api_key": "totally-not-a-known-shape"}', "totally-not-a-known-shape"),
        ("api-key=header-form-secret", "header-form-secret"),
        ("access_token: opaque-access-value", "opaque-access-value"),
        ("client_secret=another-opaque-value", "another-opaque-value"),
        ("password=hunter2hunter2", "hunter2hunter2"),
        ("connecting via http://alice:hunter2@proxy.test:8080", "hunter2"),
        ("Cookie: SID=SESSION_SECRET", "SESSION_SECRET"),
        ("ERROR: unable to open cookie file C:/Users/someone/AppData/cookies.txt", "someone"),
        ("GET /watch?v=x&sig=SIGNED_VALUE", "SIGNED_VALUE"),
        ("prompt=my private whisper prompt", "my private whisper prompt"),
    ],
)
def test_redact_text_covers_every_known_secret_shape(raw: str, secret: str) -> None:
    redacted = redact_text(raw)

    # 正向对照：脱敏真的动过手（否则下面那条断言只是在描述「输入里没有秘密」）。
    assert redacted != raw, f"这条形态压根没被脱敏: {raw!r}"
    assert "redacted" in redacted, f"结果里没有占位符: {redacted!r}"
    assert secret not in redacted, f"{secret!r} 泄露: {redacted!r}"


def test_redact_text_replaces_caller_supplied_secrets_of_any_shape() -> None:
    """`extra_secrets` 是最强的一道：不依赖秘密长成什么样。"""
    raw = "HTTP 401 — {'message': 'invalid credentials for zzz-opaque-9'}"

    assert "zzz-opaque-9" in redact_text(raw), "前提：通用形态匹配盖不住这个值"

    redacted = redact_text(raw, extra_secrets=("zzz-opaque-9", None, ""))

    assert REDACTED in redacted
    assert "zzz-opaque-9" not in redacted
    assert "HTTP 401" in redacted, "脱敏不该把可诊断的部分一起吃掉"


def test_redact_text_ignores_too_short_extra_secrets() -> None:
    """三个字符的「秘密」会把正常文本切成一片占位符，反而毁掉诊断价值。"""
    assert redact_text("a permitted error message", extra_secrets=("a",)) == (
        "a permitted error message"
    )


def test_redact_text_keeps_the_diagnostic_shape() -> None:
    redacted = redact_text("ERROR: --cookies D:/private/youtube-cookies.txt rejected")

    assert redacted.startswith("ERROR: --cookies ")
    assert redacted.endswith(" rejected")
    assert "private" not in redacted


def test_redact_command_redacts_values_that_look_like_flags() -> None:
    """P3 的核心：判据是「这个 flag 带不带取值」，不是「取值长得像不像 flag」。"""
    rendered = redact_command(
        [
            "D:/runtime/whisper-cli.exe",
            "--suppress-regex", "-\\d+SECRET",
            "--prompt", "-leading dash prompt",
            "--language", "en",
            "-f", "D:/private/audio.wav",
        ],
        safe_value_flags={"--language"},
        value_flags={"--suppress-regex", "--prompt", "--language", "-f"},
    )

    assert rendered.count(REDACTED_VALUE) == 3, rendered
    assert "--suppress-regex <redacted>" in rendered
    assert "--prompt <redacted>" in rendered
    assert "--language en" in rendered
    for secret in ("-\\d+SECRET", "-leading dash prompt", "D:/private/audio.wav"):
        assert secret not in rendered


def test_redact_command_redacts_inline_flag_equals_value_form() -> None:
    rendered = redact_command(
        ["whisper-cli.exe", "--prompt=-inline private prompt", "--language=en"],
        safe_value_flags={"--language"},
        value_flags={"--prompt"},
    )

    assert "--prompt=<redacted>" in rendered
    assert "--language=en" in rendered
    assert "inline private prompt" not in rendered


def test_redact_command_keeps_boolean_flags_and_their_neighbours() -> None:
    """布尔 flag 不能把紧跟其后的 flag 当成自己的取值吃掉。"""
    rendered = redact_command(
        ["ffmpeg.exe", "-y", "-vn", "-ar", "16000", "-i", "D:/private/in.mkv"],
        safe_value_flags={"-ar"},
        value_flags={"-ar", "-i"},
        boolean_flags={"-y", "-vn"},
    )

    assert rendered == "ffmpeg.exe -y -vn -ar 16000 -i <redacted>"


def test_redact_command_hides_the_executable_path_and_positionals() -> None:
    rendered = redact_command(["D:/private/tools/yt-dlp.exe", "https://example.test/v"])

    assert rendered == f"yt-dlp.exe {REDACTED_VALUE}"


def test_redact_command_tolerates_an_empty_command() -> None:
    assert redact_command([]) == ""


# ------------------------------------------------- APIConfig 的 repr 不泄露密钥


def test_api_config_repr_never_contains_the_secret_fields() -> None:
    config = APIConfig(
        provider="OpenAI-Compatible",
        base_url="https://api.openai.com/v1",
        api_key="sk-LEAK-primary",
        backup_api_key="sk-LEAK-backup",
        github_token="github-LEAK-token",
        model="gpt-4o-mini",
    )

    rendered = f"{config!r} {config} {'%s' % (config,)}"

    # 正向对照：repr 确实在渲染这个对象（不是拿到了一个空串就恒真）。
    assert "APIConfig(" in rendered
    assert "gpt-4o-mini" in rendered and "api.openai.com" in rendered
    for field_name in API_SECRET_FIELDS:
        assert field_name not in rendered, f"{field_name} 出现在 repr 里"
    for secret in ("sk-LEAK-primary", "sk-LEAK-backup", "github-LEAK-token"):
        assert secret not in rendered, f"{secret!r} 泄露进 repr"


def test_api_secret_fields_are_declared_repr_false() -> None:
    fields = {field.name: field for field in dataclasses.fields(APIConfig)}

    for name in API_SECRET_FIELDS:
        assert name in fields, f"API_SECRET_FIELDS 里的 {name} 已不是 APIConfig 字段"
        assert fields[name].repr is False, f"{name} 缺少 repr=False"


def test_api_config_still_persists_and_compares_on_the_secret_fields(tmp_path) -> None:
    """repr=False 只该影响 repr。落盘与相等性是恢复契约的一部分。"""
    path = tmp_path / "api_config.json"
    config = APIConfig(
        api_key="sk-persist-me",
        backup_api_key="sk-backup-me",
        github_token="github-persist-me",
    )
    config.save(str(path))

    assert APIConfig.load(str(path)) == config
    assert "sk-persist-me" in path.read_text(encoding="utf-8")
    assert APIConfig(api_key="a") != APIConfig(api_key="b")


def test_api_semantic_payload_excludes_github_token_name_and_value() -> None:
    payload = api_semantic_payload(
        APIConfig(
            base_url="https://gateway.test/v1",
            model="semantic-model",
            github_token="github-semantic-secret",
        )
    )

    assert payload is not None
    assert payload["model"] == "semantic-model"
    assert "github_token" not in payload
    assert "github-semantic-secret" not in repr(payload)


class _Response:
    def __init__(self, status_code: int, text: str) -> None:
        self.status_code = status_code
        self.text = text
        self.headers = {}


class _ResponseSession:
    def __init__(self, response: _Response) -> None:
        self.response = response

    def get(self, *args, **kwargs):
        return self.response


@pytest.mark.parametrize("method_name", ["check_connection", "list_models"])
def test_llm_error_objects_redact_the_full_body_before_truncating(method_name) -> None:
    secret = "opaque-secret-" + "s" * 180
    client = LLMClient(
        APIConfig(base_url="https://gateway.test/v1", api_key=secret)
    )
    client._session = _ResponseSession(_Response(401, "x" * 180 + secret))

    with pytest.raises(APIError) as caught:
        getattr(client, method_name)()

    message = str(caught.value)
    assert REDACTED in message
    assert secret[:40] not in message
    assert "HTTP 401" in message


# --------------------------------------- FetchModelsWorker：日志与 UI 都不泄露


class _ExplodingClient:
    """一个把收到的 Authorization 头回显进响应体的上游（one-api 等的常见行为）。"""

    def __init__(self, config: APIConfig) -> None:
        self.config = config

    def list_models(self, timeout: int = 10):
        raise APIError(
            "HTTP 401 — {\"error\": {\"message\": \"invalid credentials for Bearer "
            f"{self.config.api_key}\", \"code\": \"invalid_api_key\", "
            "\"hint\": \"check the key above\"}}",
            fatal=True,
        )


def test_fetch_models_worker_redacts_the_upstream_body(monkeypatch, caplog) -> None:
    """密钥既不进磁盘日志，也不进状态标签。

    直接调用 `run()`（不 `start()`）：这条用例只测 run 体内的脱敏，没有必要起
    真实 QThread，因此留在 parallel lane。
    """
    secret = "sk-proj-REALKEY-9f3c"
    monkeypatch.setattr("gui.api_settings_form.LLMClient", _ExplodingClient)
    worker = FetchModelsWorker(
        APIConfig(base_url="https://gateway.test/v1", api_key=secret)
    )
    emitted: list[str] = []
    worker.error.connect(emitted.append)

    with caplog.at_level(logging.INFO, logger="gui.api_settings_form"):
        worker.run()

    logged = caplog.text
    # 正向对照：这条路径真的跑了，日志真的写了，脱敏真的替换过。
    assert caplog.records, "没有捕获到任何日志，下面的负向断言会恒真"
    assert "[api_settings_form:FetchModelsWorker] 拉取失败" in logged
    assert emitted, "error 信号没有发出，状态标签断言会恒真"
    assert "HTTP 401" in emitted[0], "脱敏把可诊断的状态码也吃掉了"
    assert REDACTED in emitted[0], f"没有出现占位符: {emitted[0]!r}"

    for text in (logged, emitted[0]):
        assert secret not in text
        assert "sk-proj" not in text, "截断后的半截密钥同样是泄露"


def test_fetch_models_worker_redacts_before_truncating(monkeypatch) -> None:
    """先脱敏再截断：反过来会把密钥切成半截仍可读的形态送出去。"""
    secret = "sk-" + "s" * 200

    class _LongBody:
        def __init__(self, config: APIConfig) -> None:
            self.config = config

        def list_models(self, timeout: int = 10):
            raise APIError(f"HTTP 401 — Bearer {self.config.api_key}", fatal=True)

    monkeypatch.setattr("gui.api_settings_form.LLMClient", _LongBody)
    worker = FetchModelsWorker(APIConfig(base_url="https://g.test/v1", api_key=secret))
    emitted: list[str] = []
    worker.error.connect(emitted.append)

    worker.run()

    assert emitted and len(emitted[0]) <= 120
    assert REDACTED in emitted[0]
    assert "sk-ss" not in emitted[0]


def test_fetch_models_worker_redacts_credentials_in_the_base_url(monkeypatch, caplog) -> None:
    class _Empty:
        def __init__(self, config: APIConfig) -> None:
            pass

        def list_models(self, timeout: int = 10):
            return ["gpt-4o-mini"]

    monkeypatch.setattr("gui.api_settings_form.LLMClient", _Empty)
    worker = FetchModelsWorker(
        APIConfig(base_url="https://alice:hunter2hunter2@gateway.test/v1", api_key="")
    )

    with caplog.at_level(logging.INFO, logger="gui.api_settings_form"):
        worker.run()

    assert "拉取模型列表" in caplog.text
    assert "提取到 1 个模型 id" in caplog.text
    assert "hunter2hunter2" not in caplog.text
    assert "gateway.test" in caplog.text, "只该去掉凭据，不该去掉地址"


@pytest.mark.serial
def test_api_settings_shutdown_cancels_and_joins_an_in_flight_fetch(
    qtbot, monkeypatch
) -> None:
    """宿主析构前线程必须真正停止，不能只把引用挪到全局集合。"""
    started = threading.Event()
    released = threading.Event()
    cancelled = threading.Event()

    class _BlockingClient:
        def __init__(self, _config: APIConfig) -> None:
            pass

        def list_models(self, timeout: int = 10):
            started.set()
            released.wait(timeout=2)
            return []

        def cancel(self) -> None:
            cancelled.set()
            released.set()

        def close(self) -> None:
            released.set()

    monkeypatch.setattr("gui.api_settings_form.LLMClient", _BlockingClient)
    widget = ApiSettingsForm(APIConfig(base_url="https://gateway.test/v1"))
    qtbot.addWidget(widget)
    picker = widget.model_picker
    picker._on_fetch()
    worker = picker._worker
    assert worker is not None and started.wait(timeout=1), "正向对照：真实 QThread 必须已进入请求"

    try:
        widget.shutdown()
        assert cancelled.is_set(), "关闭流程没有请求取消在途 HTTP 客户端"
        assert worker.isRunning() is False, "shutdown 返回时 QThread 仍在运行"
        assert picker._worker is None
    finally:
        released.set()
        worker.wait(2000)


# --------------------------------- 拉取完的 worker 不留残骸（S8 P3）
#
# `self._worker = FetchModelsWorker(..., parent=self)` 只覆盖 Python 侧引用，
# C++ 侧仍作为控件子对象存活；每个残骸随身带一份含明文密钥的 `APIConfig`，
# 反复拉取就一次攒一个，直到整个设置页销毁。


class _InstantClient:
    def __init__(self, config: APIConfig) -> None:
        self.config = config

    def list_models(self, timeout: int = 10):
        return ["gpt-4o-mini"]

    def close(self) -> None:
        return None


def _surviving_workers(picker) -> list:
    from PyQt5.QtCore import QCoreApplication, QEvent

    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    return [child for child in picker.children() if isinstance(child, FetchModelsWorker)]


@pytest.mark.serial
def test_finished_fetch_workers_do_not_pile_up_on_the_widget(qtbot, monkeypatch) -> None:
    """真实 QThread 的 `finished` 必须把 worker 交还给事件循环销毁。"""
    monkeypatch.setattr("gui.api_settings_form.LLMClient", _InstantClient)
    widget = ApiSettingsForm(APIConfig(base_url="https://gateway.test/v1"))
    qtbot.addWidget(widget)
    picker = widget.model_picker

    for _ in range(3):
        picker._on_fetch()
        qtbot.waitUntil(lambda: picker._worker is None, timeout=3000)

    # 正向对照：这三次拉取真的跑完了，模型真的被写进了下拉框。
    assert picker.combo.findText("gpt-4o-mini") >= 0, "拉取根本没生效，下面的断言会恒真"
    assert _surviving_workers(picker) == [], "拉取完的 worker 仍作为子对象活着"


@pytest.mark.serial
def test_an_in_flight_fetch_worker_is_never_discarded(qtbot, monkeypatch) -> None:
    """正向对照：在途的 worker 必须留着——否则 `shutdown()` 就没有东西可 join。"""
    started = threading.Event()
    released = threading.Event()

    class _BlockingClient:
        def __init__(self, _config: APIConfig) -> None:
            pass

        def list_models(self, timeout: int = 10):
            started.set()
            released.wait(timeout=2)
            return []

        def cancel(self) -> None:
            released.set()

        def close(self) -> None:
            released.set()

    monkeypatch.setattr("gui.api_settings_form.LLMClient", _BlockingClient)
    widget = ApiSettingsForm(APIConfig(base_url="https://gateway.test/v1"))
    qtbot.addWidget(widget)
    picker = widget.model_picker

    picker._on_fetch()
    assert started.wait(timeout=2), "正向对照：真实 QThread 必须已进入请求"
    try:
        assert picker._worker is not None
        assert len(_surviving_workers(picker)) == 1
        # 在途时再点一次「拉取」不得回收正在跑的那个。
        picker._on_fetch()
        assert picker._worker is not None
        assert len(_surviving_workers(picker)) == 1
    finally:
        released.set()
        widget.shutdown()


# ------------------------------------------------ 按服务商隔离密钥


@pytest.fixture
def form(qtbot):
    def build(**overrides) -> ApiSettingsForm:
        config = APIConfig(**overrides)
        widget = ApiSettingsForm(config)
        qtbot.addWidget(widget)
        return widget

    return build


def test_lm_studio_default_key_is_a_placeholder_not_user_data() -> None:
    """这条用例的前提：LM Studio 的默认密钥是个非空常量。前提没了就该重看下面几条。"""
    assert PROVIDER_DEFAULTS["LM Studio"]["api_key"] == "lm-studio"
    assert PROVIDER_DEFAULTS["OpenAI-Compatible"]["api_key"] == ""


def test_switching_provider_keeps_the_previous_key_without_using_it_for_another(form) -> None:
    widget = form(
        provider="OpenAI-Compatible",
        base_url="https://api.openai.com/v1",
        api_key="sk-REAL-SECRET-abcdef",
    )
    saved: list[str] = []
    widget.config_changed.connect(lambda: saved.append(widget.config.api_key))

    widget.provider_combo.setCurrentText("LM Studio")

    # 正向对照：切换真的发生了，而且承诺过的地址自动填充照旧生效。
    assert saved, "config_changed 没有发出，说明切换根本没走到 _apply"
    assert widget.config.provider == "LM Studio"
    assert widget.base_url_edit.text() == "http://localhost:1234/v1"
    assert widget.api_key_edit.text() == "lm-studio"
    assert widget.config.api_key == "lm-studio"
    assert widget.config.provider_api_keys["OpenAI-Compatible"] == "sk-REAL-SECRET-abcdef"


def test_switching_back_restores_the_original_api_key(form) -> None:
    widget = form(
        provider="OpenAI-Compatible",
        base_url="https://api.openai.com/v1",
        api_key="sk-REAL-SECRET-abcdef",
    )

    widget.provider_combo.setCurrentText("LM Studio")
    widget.api_key_edit.setText("lm-studio")  # 用户自己改成了本地占位值
    widget.provider_combo.setCurrentText("OpenAI-Compatible")

    assert widget.api_key_edit.text() == "sk-REAL-SECRET-abcdef"
    assert widget.config.api_key == "sk-REAL-SECRET-abcdef"


def test_an_empty_key_still_gets_the_lm_studio_default(form) -> None:
    """自动填充没有被一刀切掉：框里没东西可丢时照旧填。"""
    widget = form(provider="OpenAI-Compatible", api_key="")

    widget.provider_combo.setCurrentText("LM Studio")

    assert widget.api_key_edit.text() == "lm-studio"
    assert widget.config.api_key == "lm-studio"


def test_the_lm_studio_placeholder_is_cleared_when_switching_back(form) -> None:
    """占位密钥不是用户数据，切回去要还原成本来的空值。"""
    widget = form(provider="OpenAI-Compatible", api_key="")

    widget.provider_combo.setCurrentText("LM Studio")
    widget.provider_combo.setCurrentText("OpenAI-Compatible")

    assert widget.api_key_edit.text() == ""
    assert widget.config.api_key == ""


def test_a_key_typed_under_lm_studio_stays_with_lm_studio(form) -> None:
    widget = form(provider="OpenAI-Compatible", api_key="")

    widget.provider_combo.setCurrentText("LM Studio")
    widget.api_key_edit.setText("sk-TYPED-UNDER-LM")
    widget.provider_combo.setCurrentText("OpenAI-Compatible")

    assert widget.api_key_edit.text() == ""
    assert widget.config.api_key == ""
    assert widget.config.provider_api_keys["LM Studio"] == "sk-TYPED-UNDER-LM"
    widget.provider_combo.setCurrentText("LM Studio")
    assert widget.api_key_edit.text() == "sk-TYPED-UNDER-LM"


def test_a_provider_round_trip_is_lossless_for_both_sides(form) -> None:
    widget = form(provider="LM Studio", base_url="http://localhost:1234/v1", api_key="lm-studio")
    widget.provider_combo.setCurrentText("OpenAI-Compatible")
    widget.base_url_edit.setText("https://api.openai.com/v1")
    widget.api_key_edit.setText("sk-OC-KEY")
    widget._apply()

    widget.provider_combo.setCurrentText("LM Studio")
    assert widget.api_key_edit.text() == "lm-studio"

    widget.provider_combo.setCurrentText("OpenAI-Compatible")
    assert widget.api_key_edit.text() == "sk-OC-KEY"
    assert widget.config.api_key == "sk-OC-KEY"


@pytest.mark.parametrize("sample", [
    "C:/Users/A/cookies.txt, done",
    "before cookie.txt!later/cookies-final.TXT?query suffix",
    "cookie.txt!after.txt",
    "cookie/path.txt cookieXXX.txt.trailing",
    "notcookies files cookie.txtx cookies.txt.txt",
    "x/COOKİE.foo.TXT!y/cooKie-bar.txt)",
    "cookies\nfile.txt cookie.suffix.txt",
    "cookie.txt!cookie.txt and no-cookie",
])
def test_cookie_path_redaction_matches_the_previous_greedy_rule(sample):
    import re
    from core.redaction import _COOKIE_TOKEN, _redact_cookie_token
    old = re.compile(r"\S*cookies?[\w.-]*\.txt", re.IGNORECASE)
    assert _COOKIE_TOKEN.sub(_redact_cookie_token, sample) == old.sub("[redacted-cookie-file]", sample)


def test_cookie_path_redaction_matches_previous_rule_on_varied_short_tokens():
    import random
    import re
    from core.redaction import _COOKIE_TOKEN, _redact_cookie_token
    randomizer = random.Random(7314)
    pieces = ["cookie", "cookies", ".txt", ".TXT", "x", "/", "!", "-", " ", "\n", "İ", "K", "ſ"]
    old = re.compile(r"\S*cookies?[\w.-]*\.txt", re.IGNORECASE)
    for _ in range(2000):
        sample = "".join(randomizer.choice(pieces) for _ in range(randomizer.randrange(1, 9)))
        assert _COOKIE_TOKEN.sub(_redact_cookie_token, sample) == old.sub("[redacted-cookie-file]", sample)


def test_cookie_path_redaction_handles_long_unbroken_and_repeated_markers():
    no_match = "x" * 100000
    repeated = "cookie" * 20000
    assert redact_text(no_match) == no_match
    assert redact_text(repeated) == repeated
    secret = "D:/private/" + repeated + ".txt"
    assert redact_text("error " + secret + "! done") == "error [redacted-cookie-file]! done"
