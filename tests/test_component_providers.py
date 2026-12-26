from __future__ import annotations

import gzip
import json
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from types import SimpleNamespace

import pytest
import requests
from requests.adapters import BaseAdapter

from subforge_app.components import (
    ArtifactCandidate,
    BundledFallbackManifestProvider,
    FallbackConsentRequired,
    FallbackManifestProvider,
    ManifestValidationError,
    OfficialSourceProvider,
    ProviderHTTPError,
    ProviderIntegrityError,
    ProviderResponseError,
    SourceKind,
    parse_sha256_checksum,
)
from subforge_app.components.transfer import CancellationToken, DownloadCancelled
from subforge_app.components.whisper_models import SUPPORTED_WHISPER_MODELS
from subforge_app.components import providers as providers_module


DIGEST = "a" * 64
OTHER_DIGEST = "b" * 64


class FakeResponse:
    def __init__(
        self,
        status_code=200,
        *,
        json_data=None,
        text="",
        content=None,
        json_error=None,
        url=None,
        headers=None,
    ):
        self.status_code = status_code
        self._json_data = json_data
        self._json_error = json_error
        self.text = text
        self.content = text.encode("utf-8") if content is None else content
        self.url = url
        self.headers = headers or {}
        self.history = ()
        self.closed = False

    def json(self):
        if self._json_error is not None:
            raise self._json_error
        return self._json_data

    def close(self):
        self.closed = True


class FakeSession:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []
        self.closed = False

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        if response.url is None:
            response.url = url
        return response

    def close(self):
        self.closed = True


def asset(name, *, size=123, digest=None):
    value = {
        "name": name,
        "size": size,
        "browser_download_url": f"https://downloads.example/{name}",
    }
    if digest is not None:
        value["digest"] = digest
    return value


def release(*assets, **fields):
    return {"tag_name": "v1.2.3", "assets": list(assets), **fields}


# Saved subsets of the official GitHub release responses retrieved on 2026-07-31.
DENO_RELEASE_RESPONSE = {
    "id": 358785528,
    "tag_name": "v2.9.4",
    "updated_at": "2026-07-23T16:59:31Z",
    "assets": [
        {
            "id": 487352762,
            "name": "deno-x86_64-pc-windows-msvc.zip",
            "size": 42599274,
            "digest": "sha256:68ed08b05c56cf887e9aa509947dc3f468f7e12f47a13e5c1abd51d46d1453ef",
            "browser_download_url": "https://github.com/denoland/deno/releases/download/v2.9.4/deno-x86_64-pc-windows-msvc.zip",
        },
        {
            "id": 487352763,
            "name": "deno-x86_64-pc-windows-msvc.zip.sha256sum",
            "size": 178,
            "digest": "sha256:3ee99743d2742f3b75301036fd23e2b3eb7caabe824ad8309bcc91a3f0e5ad50",
            "browser_download_url": "https://github.com/denoland/deno/releases/download/v2.9.4/deno-x86_64-pc-windows-msvc.zip.sha256sum",
        },
    ],
}

FFMPEG_RELEASE_RESPONSE = {
    "id": 362472027,
    "tag_name": "latest",
    "updated_at": "2026-07-30T13:56:11Z",
    "assets": [
        {
            "id": 495425243,
            "name": "checksums.sha256",
            "size": 5296,
            "digest": "sha256:3b0efce3b4d4247ddf1bb114117a48ba4c90f0e3edddd0b382ef217ceafc8cfc",
            "browser_download_url": "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/checksums.sha256",
        },
        {
            "id": 495425424,
            "name": "ffmpeg-master-latest-win64-gpl.zip",
            "size": 169713849,
            "digest": "sha256:06aceb854fd277e93fe4378be3425847c4a3c0ff04911b80320a07fa5b3dd642",
            "browser_download_url": "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip",
        },
    ],
}

POT_RELEASE_RESPONSE = {
    "id": 295926782,
    "tag_name": "v0.8.1",
    "updated_at": "2026-03-12T00:37:59Z",
    "assets": [
        {
            "id": 371935137,
            "name": "bgutil-pot-windows-x86_64.exe",
            "size": 45795328,
            "digest": "sha256:25d6b05c79176aa792454c3d1727922ca47e56cf11cb1e866615d751819b14a0",
            "browser_download_url": "https://github.com/jim60105/bgutil-ytdlp-pot-provider-rs/releases/download/v0.8.1/bgutil-pot-windows-x86_64.exe",
        },
        {
            "id": 371931911,
            "name": "bgutil-ytdlp-pot-provider-rs.zip",
            "size": 6253,
            "digest": "sha256:99fd83b98fa93b193d6a3b69dc74410d76e7a2b889868c54d16121cac9060344",
            "browser_download_url": "https://github.com/jim60105/bgutil-ytdlp-pot-provider-rs/releases/download/v0.8.1/bgutil-ytdlp-pot-provider-rs.zip",
        },
    ],
}


def manifest(component_id="yt-dlp", *, expires_at="2027-01-02T00:00:00Z"):
    return {
        "schema": 1,
        "generated_at": "2027-01-01T00:00:00Z",
        "expires_at": expires_at,
        "platform": "windows-x64",
        "components": [
            {
                "id": component_id,
                "version": "v1.2.3",
                "artifacts": [
                    {
                        "url": "https://fallback.example/yt-dlp.exe",
                        "filename": "yt-dlp.exe",
                        "sha256": DIGEST,
                        "size": 123,
                        "source_type": "direct",
                    }
                ],
            }
        ],
    }


def test_artifact_candidate_is_frozen_and_validates_integrity_fields():
    candidate = ArtifactCandidate(
        "https://example.test/tool.exe",
        "tool.exe",
        DIGEST.upper(),
        10,
        "direct",
    )

    assert candidate.sha256 == DIGEST
    with pytest.raises(ValueError, match="HTTPS"):
        ArtifactCandidate("http://example.test/tool", "tool", DIGEST, 1, "direct")
    with pytest.raises(ValueError, match="64 hexadecimal"):
        ArtifactCandidate("https://example.test/tool", "tool", "bad", 1, "direct")
    with pytest.raises(ValueError, match="source_type"):
        ArtifactCandidate("https://example.test/tool", "tool", DIGEST, 1, "tar")


def test_yt_dlp_official_release_uses_exact_checksum_and_strict_tls():
    checksum_text = f"{OTHER_DIGEST}  yt-dlp_linux\n{DIGEST}  yt-dlp.exe\n"
    session = FakeSession(
        FakeResponse(
            json_data=release(
                asset("yt-dlp.exe", size=456),
                asset("SHA2-256SUMS", size=len(checksum_text.encode("utf-8"))),
            )
        ),
        FakeResponse(text=checksum_text),
    )

    candidate = OfficialSourceProvider(session=session).resolve("yt-dlp")

    assert candidate.component_id == "yt-dlp"
    assert candidate.source_kind is SourceKind.OFFICIAL
    assert candidate.artifacts[0].sha256 == DIGEST
    assert candidate.artifacts[0].size == 456
    assert candidate.artifacts[0].source_type == "direct"
    assert all(call[1]["verify"] is True for call in session.calls)
    assert all(call[1]["timeout"] == (10.0, 30.0) for call in session.calls)


def test_deno_uses_windows_x64_zip_github_digest_without_fetching_checksum_file():
    session = FakeSession(FakeResponse(json_data=DENO_RELEASE_RESPONSE))

    candidate = OfficialSourceProvider(session=session).resolve("deno")

    assert candidate.version == "v2.9.4"
    assert candidate.artifacts[0].filename == "deno-x86_64-pc-windows-msvc.zip"
    assert candidate.artifacts[0].sha256 == DENO_RELEASE_RESPONSE["assets"][0][
        "digest"
    ].removeprefix("sha256:")
    assert candidate.artifacts[0].source_type == "zip"
    assert len(session.calls) == 1


def test_github_token_is_sent_only_to_the_exact_api_host():
    revision = "d" * 40
    session = FakeSession(
        FakeResponse(json_data={"sha": revision}),
        FakeResponse(content=b"aff contents"),
        FakeResponse(content=b"dic contents"),
    )

    OfficialSourceProvider(session=session, github_token="secret-token").resolve(
        "hunspell:en_US"
    )

    assert session.calls[0][1]["headers"] == {
        "Authorization": "Bearer secret-token"
    }
    assert "headers" not in session.calls[1][1]
    assert "headers" not in session.calls[2][1]


def test_default_provider_reads_a_redacted_token_from_user_api_config(monkeypatch):
    from core.llm.types import APIConfig, API_SECRET_FIELDS

    config = APIConfig(github_token="configured-secret")
    monkeypatch.setattr(APIConfig, "load", classmethod(lambda cls: config))
    session = FakeSession(FakeResponse(json_data=DENO_RELEASE_RESPONSE))

    OfficialSourceProvider(session=session).resolve("deno")

    assert session.calls[0][1]["headers"] == {
        "Authorization": "Bearer configured-secret"
    }
    assert "github_token" in API_SECRET_FIELDS
    assert "configured-secret" not in repr(config)


def test_github_authorization_is_stripped_on_cross_host_redirect():
    class RedirectAdapter(BaseAdapter):
        def __init__(self):
            self.requests = []

        def send(self, request, **kwargs):
            self.requests.append((request.url, dict(request.headers)))
            response = requests.Response()
            response.request = request
            response.url = request.url
            if request.url.startswith("https://api.github.com/"):
                response.status_code = 302
                response.headers["Location"] = "https://downloads.example/release"
                response._content = b""
            else:
                response.status_code = 200
                response._content = json.dumps(DENO_RELEASE_RESPONSE).encode("utf-8")
                response.headers["Content-Type"] = "application/json"
            return response

        def close(self):
            return None

    adapter = RedirectAdapter()
    session = requests.Session()
    session.mount("https://", adapter)

    candidate = OfficialSourceProvider(
        session=session,
        github_token="redirect-secret",
    ).resolve("deno")

    assert candidate.component_id == "deno"
    assert adapter.requests[0][1]["Authorization"] == "Bearer redirect-secret"
    assert "Authorization" not in adapter.requests[1][1]


def test_ffmpeg_rolling_release_gets_safe_immutable_version_from_real_metadata():
    filename = "ffmpeg-master-latest-win64-gpl.zip"
    artifact_digest = FFMPEG_RELEASE_RESPONSE["assets"][1]["digest"].removeprefix(
        "sha256:"
    )
    checksum_text = (
        "70d8041282712764533a2835910b723ca5d726cd53a24ba12acc2b8ceebd5ee5  "
        "ffmpeg-master-latest-win64-gpl-shared.zip\n"
        f"{artifact_digest}  {filename}\n"
    )
    response = {
        **FFMPEG_RELEASE_RESPONSE,
        "assets": [dict(item) for item in FFMPEG_RELEASE_RESPONSE["assets"]],
    }
    response["assets"][0]["size"] = len(checksum_text.encode("utf-8"))
    session = FakeSession(
        FakeResponse(json_data=response),
        FakeResponse(text=checksum_text),
    )

    candidate = OfficialSourceProvider(session=session).resolve("ffmpeg")

    assert candidate.version == "rolling-362472027-20260730T135611Z-06aceb854fd2"
    assert candidate.artifacts[0].filename == filename
    assert candidate.artifacts[0].sha256 == artifact_digest
    assert candidate.artifacts[0].source_type == "zip"


def test_ffmpeg_history_lists_only_verified_master_windows_releases():
    filename = "ffmpeg-N-126856-ged27b2c498-win64-gpl.zip"
    checksum_text = f"{DIGEST}  {filename}\n"
    old_release = {
        "id": 400,
        "tag_name": "autobuild-2026-09-25-15-37",
        "updated_at": "2026-09-25T15:37:00Z",
        "assets": [
            asset("checksums.sha256", size=len(checksum_text.encode("utf-8"))),
            {
                **asset(filename, size=456, digest=f"sha256:{DIGEST}"),
                "browser_download_url": (
                    "https://github.com/BtbN/FFmpeg-Builds/releases/download/"
                    f"autobuild-2026-09-25-15-37/{filename}"
                ),
            },
        ],
    }
    history_session = FakeSession(
        FakeResponse(json_data=FFMPEG_RELEASE_RESPONSE),
        FakeResponse(json_data=[old_release]),
        FakeResponse(text=checksum_text),
    )

    choices = OfficialSourceProvider(session=history_session).available_versions(
        "ffmpeg"
    )

    assert choices is not None
    assert [(item.version, item.label) for item in choices] == [
        ("autobuild-2026-09-25-15-37", "2026-09-25 · N-126856")
    ]
    assert "checksums.sha256" in history_session.calls[-1][0]


def test_selected_ffmpeg_history_resolves_the_exact_release_asset():
    filename = "ffmpeg-N-126856-ged27b2c498-win64-gpl.zip"
    checksum_text = f"{DIGEST}  {filename}\n"
    old_release = {
        "id": 400,
        "tag_name": "autobuild-2026-09-25-15-37",
        "updated_at": "2026-09-25T15:37:00Z",
        "assets": [
            asset("checksums.sha256", size=len(checksum_text.encode("utf-8"))),
            asset(filename, size=456, digest=f"sha256:{DIGEST}"),
        ],
    }

    candidate = OfficialSourceProvider(
        session=FakeSession(
            FakeResponse(json_data=old_release),
            FakeResponse(text=checksum_text),
        )
    ).resolve("ffmpeg", version=old_release["tag_name"])

    assert candidate.version.startswith("rolling-400-")
    assert candidate.artifacts[0].filename == filename
    assert candidate.artifacts[0].sha256 == DIGEST


def test_github_release_history_omits_versions_without_trusted_assets():
    unsupported = {
        "tag_name": "v2.9.3",
        "assets": [asset("deno-x86_64-pc-windows-msvc.zip", size=123)],
    }
    choices = OfficialSourceProvider(
        session=FakeSession(
            FakeResponse(json_data=DENO_RELEASE_RESPONSE),
            FakeResponse(json_data=[unsupported]),
        )
    ).available_versions("deno")

    assert choices == ()


def test_huggingface_model_can_resolve_a_locked_historical_revision():
    revision = "1" * 40
    candidate = OfficialSourceProvider(
        session=FakeSession(
            FakeResponse(
                json_data={
                    "sha": revision,
                    "siblings": [
                        {
                            "rfilename": "ggml-base.bin",
                            "lfs": {"sha256": DIGEST, "size": 123},
                        }
                    ],
                }
            )
        )
    ).resolve("whisper-model:base", version=revision)

    assert candidate.version == revision
    assert candidate.artifacts[0].sha256 == DIGEST
    assert f"/resolve/{revision}/ggml-base.bin" in candidate.artifacts[0].url


def test_huggingface_history_lists_only_distinct_integrity_checked_revisions():
    latest, old = "1" * 40, "2" * 40
    session = FakeSession(
        FakeResponse(
            json_data={
                "sha": latest,
                "siblings": [
                    {"rfilename": "ggml-base.bin", "lfs": {"sha256": DIGEST, "size": 100}}
                ],
            }
        ),
        FakeResponse(
            json_data=[
                {"id": latest, "date": "2026-09-30T00:00:00Z"},
                {"id": old, "date": "2026-09-25T00:00:00Z"},
                {"id": old, "date": "2026-09-24T00:00:00Z"},
            ]
        ),
        FakeResponse(
            json_data={
                "sha": old,
                "siblings": [
                    {
                        "rfilename": "ggml-base.bin",
                        "lfs": {"sha256": OTHER_DIGEST, "size": 200},
                    }
                ],
            }
        ),
    )

    choices = OfficialSourceProvider(session=session).available_versions(
        "whisper-model:base"
    )

    assert choices is not None
    assert [(item.version, item.label) for item in choices] == [
        (old, f"2026-09-25 · {old[:10]}")
    ]
    assert len(session.calls) == 3


def test_huggingface_history_stops_after_a_hard_candidate_attempt_limit(monkeypatch):
    latest = SimpleNamespace(version="0" * 40, artifacts=(SimpleNamespace(sha256=DIGEST),))
    attempts = []

    def lookup(_self, _component_id, _pattern, **kwargs):
        revision = kwargs.get("revision")
        if revision is None:
            return latest
        attempts.append(revision)
        raise ProviderIntegrityError("historical revision has no trusted digest")

    monkeypatch.setattr(OfficialSourceProvider, "_hugging_face_file", lookup)
    provider = OfficialSourceProvider(session=FakeSession())
    provider._get_json_list = lambda _url: [
        {"id": f"{index:040x}"} for index in range(1, 101)
    ]

    assert provider.available_versions("whisper-model:base") == ()
    assert len(attempts) == providers_module._HUGGINGFACE_HISTORY_SCAN_LIMIT


def test_huggingface_history_does_not_retry_duplicate_failed_revisions(monkeypatch):
    latest = SimpleNamespace(version="0" * 40, artifacts=(SimpleNamespace(sha256=DIGEST),))
    repeated = "2" * 40
    attempts = []

    def lookup(_self, _component_id, _pattern, **kwargs):
        revision = kwargs.get("revision")
        if revision is None:
            return latest
        attempts.append(revision)
        raise ProviderIntegrityError("historical revision has no trusted digest")

    monkeypatch.setattr(OfficialSourceProvider, "_hugging_face_file", lookup)
    provider = OfficialSourceProvider(session=FakeSession())
    provider._get_json_list = lambda _url: [{"id": repeated}] * 100

    assert provider.available_versions("whisper-model:base") == ()
    assert attempts == [repeated]


def test_huggingface_history_propagates_rate_limits_for_retry(monkeypatch):
    latest, old = "1" * 40, "2" * 40
    provider = OfficialSourceProvider(
        session=FakeSession(
            FakeResponse(
                json_data={
                    "sha": latest,
                    "siblings": [
                        {"rfilename": "ggml-base.bin", "lfs": {"sha256": DIGEST, "size": 100}}
                    ],
                }
            ),
            FakeResponse(json_data=[{"id": old}]),
            FakeResponse(status_code=429),
            FakeResponse(status_code=429),
            FakeResponse(status_code=429),
        ),
        sleep=lambda _delay: None,
    )

    with pytest.raises(ProviderHTTPError) as error:
        provider.available_versions("whisper-model:base")

    assert error.value.status_code == 429


def test_hunspell_history_lists_old_libreoffice_file_commits():
    latest, old = "1" * 40, "2" * 40
    session = FakeSession(
        FakeResponse(json_data={"sha": latest}),
        FakeResponse(content=b"SET UTF-8\n"),
        FakeResponse(content=b"1\nlatest\n"),
        FakeResponse(
            json_data=[
                {"sha": latest, "commit": {"committer": {"date": "2026-09-30T00:00:00Z"}}},
                {"sha": old, "commit": {"committer": {"date": "2026-09-25T00:00:00Z"}}},
            ]
        ),
        FakeResponse(
            json_data=[
                {"sha": latest, "commit": {"committer": {"date": "2026-09-30T00:00:00Z"}}},
                {"sha": old, "commit": {"committer": {"date": "2026-09-25T00:00:00Z"}}},
            ]
        ),
        FakeResponse(content=b"SET UTF-8\nold\n"),
        FakeResponse(content=b"1\nold\n"),
    )

    choices = OfficialSourceProvider(session=session).available_versions(
        "hunspell:af_ZA"
    )

    assert choices is not None
    assert [(item.version, item.label) for item in choices] == [
        (old, f"2026-09-25 · {old[:10]}")
    ]
    assert len(session.calls) == 7


def test_hunspell_history_stops_after_a_hard_candidate_attempt_limit(monkeypatch):
    latest = "0" * 40
    attempts = []

    def resolve(_self, _component_id, _entry, *, version=None):
        if version is None:
            return SimpleNamespace(
                version=latest,
                artifacts=(
                    SimpleNamespace(filename="af_ZA.aff", sha256=DIGEST, size=1),
                    SimpleNamespace(filename="af_ZA.dic", sha256=OTHER_DIGEST, size=1),
                ),
            )
        attempts.append(version)
        raise ProviderIntegrityError("historical dictionary commit unavailable")

    commit_rows = [
        {"sha": f"{index:040x}", "commit": {"committer": {"date": f"2026-{index:02d}-01"}}}
        for index in range(1, 101)
    ]
    monkeypatch.setattr(OfficialSourceProvider, "_resolve_hunspell", resolve)
    provider = OfficialSourceProvider(session=FakeSession())
    provider._get_json_list = lambda _url: commit_rows

    assert provider.available_versions("hunspell:af_ZA") == ()
    assert len(attempts) == providers_module._HUNSPELL_HISTORY_SCAN_LIMIT


def test_hunspell_history_propagates_upstream_failures_but_skips_missing_commits(
    monkeypatch,
):
    latest = "1" * 40

    def resolve(_self, _component_id, _entry, *, version=None):
        if version is None:
            return SimpleNamespace(
                version=latest,
                artifacts=(
                    SimpleNamespace(filename="af_ZA.aff", sha256=DIGEST, size=1),
                    SimpleNamespace(filename="af_ZA.dic", sha256=OTHER_DIGEST, size=1),
                ),
            )
        raise ProviderHTTPError(503, "https://raw.githubusercontent.com/example")

    monkeypatch.setattr(OfficialSourceProvider, "_resolve_hunspell", resolve)
    provider = OfficialSourceProvider(session=FakeSession())
    provider._get_json_list = lambda _url: [{"sha": "2" * 40}]

    with pytest.raises(ProviderHTTPError) as error:
        provider.available_versions("hunspell:af_ZA")
    assert error.value.status_code == 503

    def missing(_self, _component_id, _entry, *, version=None):
        if version is None:
            return SimpleNamespace(
                version=latest,
                artifacts=(
                    SimpleNamespace(filename="af_ZA.aff", sha256=DIGEST, size=1),
                    SimpleNamespace(filename="af_ZA.dic", sha256=OTHER_DIGEST, size=1),
                ),
            )
        raise ProviderHTTPError(404, "https://raw.githubusercontent.com/example")

    monkeypatch.setattr(OfficialSourceProvider, "_resolve_hunspell", missing)
    provider = OfficialSourceProvider(session=FakeSession())
    provider._get_json_list = lambda _url: [{"sha": "2" * 40}]
    assert provider.available_versions("hunspell:af_ZA") == ()


def test_version_history_respects_cancellation_before_network_access():
    token = CancellationToken()
    token.cancel()
    session = FakeSession()

    with pytest.raises(DownloadCancelled):
        OfficialSourceProvider(session=session).available_versions(
            "whisper-model:base", cancellation_token=token
        )

    assert session.calls == []


def test_pot_provider_models_the_real_executable_and_plugin_zip_as_one_bundle():
    candidate = OfficialSourceProvider(
        session=FakeSession(FakeResponse(json_data=POT_RELEASE_RESPONSE))
    ).resolve("pot-provider")

    assert candidate.version == "v0.8.1"
    assert [artifact.filename for artifact in candidate.artifacts] == [
        "bgutil-pot-windows-x86_64.exe",
        "bgutil-ytdlp-pot-provider-rs.zip",
    ]
    assert [artifact.source_type for artifact in candidate.artifacts] == [
        "direct",
        "zip",
    ]
    assert [artifact.sha256 for artifact in candidate.artifacts] == [
        POT_RELEASE_RESPONSE["assets"][0]["digest"].removeprefix("sha256:"),
        POT_RELEASE_RESPONSE["assets"][1]["digest"].removeprefix("sha256:"),
    ]


def test_rate_limit_and_broken_json_are_reported():
    with pytest.raises(ProviderHTTPError) as rate_limit:
        OfficialSourceProvider(
            session=FakeSession(*(FakeResponse(status_code=429) for _ in range(3))),
            sleep=lambda _delay: None,
        ).resolve("yt-dlp")
    assert rate_limit.value.status_code == 429

    with pytest.raises(ProviderResponseError, match="invalid JSON"):
        OfficialSourceProvider(
            session=FakeSession(FakeResponse(json_error=ValueError("broken")))
        ).resolve("yt-dlp")


def test_official_discovery_retries_rate_limit_using_retry_after_seconds():
    sleeps = []
    session = FakeSession(
        FakeResponse(status_code=429, headers={"Retry-After": "2"}),
        FakeResponse(json_data=DENO_RELEASE_RESPONSE),
    )

    candidate = OfficialSourceProvider(
        session=session,
        sleep=sleeps.append,
        random=lambda: 0.5,
    ).resolve("deno")

    assert candidate.component_id == "deno"
    assert sleeps == [2.0]
    assert len(session.calls) == 2


def test_github_403_rate_limit_retries_only_when_retry_after_is_present():
    sleeps = []
    session = FakeSession(
        FakeResponse(status_code=403, headers={"Retry-After": "1"}),
        FakeResponse(json_data=DENO_RELEASE_RESPONSE),
    )

    candidate = OfficialSourceProvider(
        session=session,
        sleep=sleeps.append,
    ).resolve("deno")

    assert candidate.component_id == "deno"
    assert sleeps == [1.0]


def test_official_discovery_respects_retry_after_http_date():
    now = datetime(2026, 8, 24, 12, tzinfo=UTC)
    sleeps = []
    session = FakeSession(
        FakeResponse(
            status_code=503,
            headers={"Retry-After": format_datetime(now + timedelta(seconds=7))},
        ),
        FakeResponse(json_data=DENO_RELEASE_RESPONSE),
    )

    OfficialSourceProvider(
        session=session,
        sleep=sleeps.append,
        now=lambda: now,
    ).resolve("deno")

    assert sleeps == [7.0]


def test_official_discovery_does_not_retry_earlier_than_a_long_retry_after():
    sleeps = []
    session = FakeSession(
        FakeResponse(status_code=429, headers={"Retry-After": "120"}),
        FakeResponse(json_data=DENO_RELEASE_RESPONSE),
    )

    with pytest.raises(ProviderHTTPError):
        OfficialSourceProvider(
            session=session,
            sleep=sleeps.append,
        ).resolve("deno")

    assert sleeps == []
    assert len(session.calls) == 1


def test_official_discovery_uses_bounded_exponential_jitter_without_retry_after():
    sleeps = []
    session = FakeSession(
        FakeResponse(status_code=500),
        FakeResponse(status_code=502),
        FakeResponse(json_data=DENO_RELEASE_RESPONSE),
    )

    OfficialSourceProvider(
        session=session,
        sleep=sleeps.append,
        random=lambda: 1.0,
    ).resolve("deno")

    assert sleeps == [0.5, 1.0]


def test_official_discovery_retries_transient_request_failures():
    sleeps = []
    session = FakeSession(
        requests.Timeout("temporary"),
        FakeResponse(json_data=DENO_RELEASE_RESPONSE),
    )

    candidate = OfficialSourceProvider(
        session=session,
        sleep=sleeps.append,
        random=lambda: 0.0,
    ).resolve("deno")

    assert candidate.component_id == "deno"
    assert sleeps == [0.25]


def test_missing_release_asset_and_checksum_are_rejected():
    with pytest.raises(ProviderResponseError, match="yt-dlp.exe"):
        OfficialSourceProvider(
            session=FakeSession(FakeResponse(json_data=release(asset("SHA2-256SUMS"))))
        ).resolve("yt-dlp")

    with pytest.raises(ProviderIntegrityError, match="SHA2-256SUMS"):
        OfficialSourceProvider(
            session=FakeSession(FakeResponse(json_data=release(asset("yt-dlp.exe"))))
        ).resolve("yt-dlp")


def test_checksum_parser_requires_exact_filename_and_rejects_duplicates():
    assert parse_sha256_checksum(
        f"{OTHER_DIGEST}  path/tool.exe\n{DIGEST}  tool.exe", "tool.exe"
    ) == DIGEST

    with pytest.raises(ProviderIntegrityError, match="No SHA-256"):
        parse_sha256_checksum(f"{DIGEST}  path/tool.exe", "tool.exe")
    with pytest.raises(ProviderIntegrityError, match="duplicate"):
        parse_sha256_checksum(f"{DIGEST}  tool.exe\n{DIGEST} *tool.exe", "tool.exe")
    with pytest.raises(ProviderIntegrityError, match="conflicting"):
        parse_sha256_checksum(
            f"{DIGEST}  tool.exe\n{OTHER_DIGEST} *tool.exe", "tool.exe"
        )


def test_checksum_response_must_match_the_release_asset_size():
    provider = OfficialSourceProvider(
        session=FakeSession(
            FakeResponse(
                json_data=release(
                    asset("yt-dlp.exe", size=456),
                    asset("SHA2-256SUMS", size=5),
                )
            ),
            FakeResponse(text=f"{DIGEST}  yt-dlp.exe\n"),
        )
    )

    with pytest.raises(ProviderResponseError, match="release asset size"):
        provider.resolve("yt-dlp")


def test_checksum_asset_metadata_cannot_exceed_the_text_limit():
    provider = OfficialSourceProvider(
        session=FakeSession(
            FakeResponse(
                json_data=release(
                    asset("yt-dlp.exe", size=456),
                    asset("SHA2-256SUMS", size=2 * 1024 * 1024),
                )
            ),
            FakeResponse(text=f"{DIGEST}  yt-dlp.exe\n"),
        )
    )

    with pytest.raises(ProviderResponseError, match="text limit"):
        provider.resolve("yt-dlp")


@pytest.mark.parametrize(
    ("component_id", "asset_name"),
    [
        ("whisper-cpu", "whisper-bin-x64.zip"),
        ("whisper-cuda", "whisper-cublas-12.4.0-bin-x64.zip"),
    ],
)
def test_release_assets_without_trusted_digest_fail_integrity(
    component_id, asset_name
):
    provider = OfficialSourceProvider(
        session=FakeSession(FakeResponse(json_data=release(asset(asset_name))))
    )

    with pytest.raises(ProviderIntegrityError, match="trusted SHA-256"):
        provider.resolve(component_id)


def test_cuda_asset_selection_picks_the_highest_version_not_the_last_alphabetically():
    # 同一 release 里并列多个 CUDA 构建时，字典序会把 12.4.0 排在 12.10.0 之后，
    # 于是装到的不是最新运行时；版本号必须按数字段比较。
    session = FakeSession(
        FakeResponse(
            json_data=release(
                asset(
                    "whisper-cublas-12.4.0-bin-x64.zip",
                    digest=f"sha256:{DIGEST}",
                ),
                asset(
                    "whisper-cublas-12.10.0-bin-x64.zip",
                    digest=f"sha256:{OTHER_DIGEST}",
                ),
                asset("whisper-bin-x64.zip", digest=f"sha256:{DIGEST}"),
            )
        )
    )

    candidate = OfficialSourceProvider(session=session).resolve("whisper-cuda")

    assert candidate.artifacts[0].filename == "whisper-cublas-12.10.0-bin-x64.zip"
    assert candidate.artifacts[0].sha256 == OTHER_DIGEST


def test_cuda_asset_selection_still_picks_the_only_match():
    # 正向对照：只有一个匹配资产时选择结果不变。
    session = FakeSession(
        FakeResponse(
            json_data=release(
                asset(
                    "whisper-cublas-12.4.0-bin-x64.zip",
                    digest=f"sha256:{DIGEST}",
                ),
            )
        )
    )

    candidate = OfficialSourceProvider(session=session).resolve("whisper-cuda")

    assert candidate.artifacts[0].filename == "whisper-cublas-12.4.0-bin-x64.zip"


def test_cuda_asset_selection_ignores_newer_incompatible_cuda_abi():
    session = FakeSession(
        FakeResponse(
            json_data=release(
                asset(
                    "whisper-cublas-12.10.0-bin-x64.zip",
                    digest=f"sha256:{DIGEST}",
                ),
                asset(
                    "whisper-cublas-13.1.0-bin-x64.zip",
                    digest=f"sha256:{OTHER_DIGEST}",
                ),
            )
        )
    )

    candidate = OfficialSourceProvider(session=session).resolve("whisper-cuda")

    assert candidate.artifacts[0].filename == "whisper-cublas-12.10.0-bin-x64.zip"


def test_cuda_asset_selection_fails_when_catalog_abi_has_no_compatible_asset():
    provider = OfficialSourceProvider(
        session=FakeSession(
            FakeResponse(
                json_data=release(
                    asset(
                        "whisper-cublas-13.1.0-bin-x64.zip",
                        digest=f"sha256:{DIGEST}",
                    )
                )
            ),
            FakeResponse(json_data=[]),
        )
    )

    with pytest.raises(ProviderResponseError, match="catalog CUDA ABI 12"):
        provider.resolve("whisper-cuda")


def test_pot_bundle_rejects_either_asset_without_github_digest():
    response = {**POT_RELEASE_RESPONSE, "assets": [dict(item) for item in POT_RELEASE_RESPONSE["assets"]]}
    del response["assets"][1]["digest"]

    with pytest.raises(ProviderIntegrityError, match="trusted SHA-256"):
        OfficialSourceProvider(
            session=FakeSession(FakeResponse(json_data=response))
        ).resolve("pot-provider")


@pytest.mark.parametrize("entry", SUPPORTED_WHISPER_MODELS, ids=lambda entry: entry.name)
def test_hugging_face_models_use_allowlisted_file_mapping_and_locked_lfs_digest(entry):
    revision = "c" * 40
    session = FakeSession(
        FakeResponse(
            json_data={
                "sha": revision,
                "siblings": [
                    {
                        "rfilename": entry.upstream_filename,
                        "lfs": {"sha256": DIGEST, "size": 999},
                    }
                ],
            }
        )
    )

    candidate = OfficialSourceProvider(session=session).resolve(entry.component_id)

    assert candidate.version == revision
    assert f"/resolve/{revision}/" in candidate.artifacts[0].url
    assert candidate.component_id == entry.component_id
    assert candidate.artifacts[0].url.endswith(
        f"/{revision}/{entry.upstream_filename}"
    )
    assert candidate.artifacts[0].filename == entry.local_filename
    assert "/api/models/ggerganov/whisper.cpp/" in session.calls[0][0]


def test_silero_vad_resolves_against_the_dedicated_vad_repository():
    # The weights repository has never carried VAD models, so querying it can
    # only ever report "model file was not found".
    revision = "e" * 40
    session = FakeSession(
        FakeResponse(
            json_data={
                "sha": revision,
                "siblings": [
                    {
                        "rfilename": "ggml-silero-v5.1.2.bin",
                        "lfs": {"sha256": DIGEST, "size": 885098},
                    },
                    {
                        "rfilename": "ggml-silero-v6.2.0.bin",
                        "lfs": {"sha256": OTHER_DIGEST, "size": 885098},
                    },
                ],
            }
        )
    )

    candidate = OfficialSourceProvider(session=session).resolve("whisper-vad:silero")

    api_url = session.calls[0][0]
    assert "/api/models/ggml-org/whisper-vad/" in api_url
    assert "ggerganov/whisper.cpp" not in api_url
    assert candidate.artifacts[0].url == (
        "https://huggingface.co/ggml-org/whisper-vad/resolve/"
        f"{revision}/ggml-silero-v6.2.0.bin"
    )
    assert candidate.artifacts[0].filename == "ggml-silero-v6.2.0.bin"
    assert candidate.artifacts[0].sha256 == OTHER_DIGEST


def test_hugging_face_picks_the_highest_version_not_the_last_alphabetically():
    # Lexicographic order puts "v10" before "v6"; version order must not.
    revision = "f" * 40
    session = FakeSession(
        FakeResponse(
            json_data={
                "sha": revision,
                "siblings": [
                    {
                        "rfilename": "ggml-silero-v6.2.0.bin",
                        "lfs": {"sha256": DIGEST, "size": 111},
                    },
                    {
                        "rfilename": "ggml-silero-v10.0.0.bin",
                        "lfs": {"sha256": OTHER_DIGEST, "size": 222},
                    },
                ],
            }
        )
    )

    candidate = OfficialSourceProvider(session=session).resolve("whisper-vad:silero")

    assert candidate.artifacts[0].filename == "ggml-silero-v10.0.0.bin"
    assert candidate.artifacts[0].sha256 == OTHER_DIGEST


@pytest.mark.parametrize(
    "component_id",
    [
        "whisper-model:not-listed",
        "whisper-model:base/../../other",
        "whisper-model:ggml-base",
        "whisper-model:base-q5_0",
    ],
)
def test_unknown_whisper_model_is_rejected_without_network(component_id):
    session = FakeSession()

    with pytest.raises(KeyError, match="Unsupported official component"):
        OfficialSourceProvider(session=session).resolve(component_id)

    assert session.calls == []


def test_hugging_face_missing_lfs_digest_fails_integrity():
    provider = OfficialSourceProvider(
        session=FakeSession(
            FakeResponse(
                json_data={
                    "sha": "c" * 40,
                    "siblings": [{"rfilename": "ggml-silero-v6.2.0.bin"}],
                }
            )
        )
    )

    with pytest.raises(ProviderIntegrityError, match="LFS SHA-256"):
        provider.resolve("whisper-vad:silero")


def test_hunspell_uses_locked_commit_and_hashes_both_files():
    revision = "d" * 40
    session = FakeSession(
        FakeResponse(json_data={"sha": revision}),
        FakeResponse(content=b"aff contents"),
        FakeResponse(content=b"dic contents"),
    )

    candidate = OfficialSourceProvider(session=session).resolve("hunspell:en_US")

    assert candidate.version == revision
    assert {item.filename for item in candidate.artifacts} == {
        "en_US.aff",
        "en_US.dic",
    }
    assert all(f"/{revision}/en/" in item.url for item in candidate.artifacts)
    assert candidate.license.name == "See upstream dictionary license"
    assert revision in candidate.license.url


def test_arbitrary_supported_hunspell_uses_its_catalog_paths():
    revision = "e" * 40
    session = FakeSession(
        FakeResponse(json_data={"sha": revision}),
        FakeResponse(content=b"rules"),
        FakeResponse(content=b"2\nbonjour\nsalut"),
    )

    candidate = OfficialSourceProvider(session=session).resolve("hunspell:fr")

    assert candidate.component_id == "hunspell:fr"
    assert [artifact.filename for artifact in candidate.artifacts] == ["fr.aff", "fr.dic"]
    assert all(
        f"/{revision}/fr_FR/dictionaries/fr." in artifact.url
        for artifact in candidate.artifacts
    )
    assert candidate.license.url.endswith(f"/{revision}/fr_FR/dictionaries")


def test_controlled_hunspell_archive_resolves_without_network():
    session = FakeSession()

    candidate = OfficialSourceProvider(session=session).resolve("hunspell:pl_PL")

    assert candidate.version == "archive-a75ed0597475"
    assert candidate.license is None
    assert candidate.artifacts == (
        ArtifactCandidate(
            "https://github.com/SubtitleEdit/support-files/releases/download/hunspell/pl_PL_2026-04-01.zip",
            "pl_PL.zip",
            "a75ed0597475beddd346adb003521057ed8387eee856cf37a124d72b6c45068d",
            1286723,
            "zip",
        ),
    )
    assert session.calls == []


def test_unknown_hunspell_is_rejected_without_network():
    session = FakeSession()
    with pytest.raises(KeyError, match="Unsupported official component"):
        OfficialSourceProvider(session=session).resolve("hunspell:not-listed")
    assert session.calls == []


def test_fallback_manifest_requires_explicit_consent():
    with pytest.raises(FallbackConsentRequired):
        FallbackManifestProvider(
            "https://fallback.example/manifest.json",
            user_consented=False,
            session=FakeSession(),
        )


def test_bundled_fallback_manifest_requires_consent_and_reads_local_file(tmp_path):
    path = tmp_path / "fallback_manifest.json"
    path.write_text(json.dumps(manifest()), encoding="utf-8")

    with pytest.raises(FallbackConsentRequired):
        BundledFallbackManifestProvider(
            user_consented=False,
            manifest_path=path,
        )

    candidate = BundledFallbackManifestProvider(
        user_consented=True,
        manifest_path=path,
        now=lambda: datetime(2027, 1, 1, 12, tzinfo=UTC),
    ).resolve("yt-dlp")

    assert candidate.source_kind is SourceKind.FALLBACK
    assert candidate.artifacts[0].sha256 == DIGEST


def test_bundled_fallback_manifest_does_not_expire(tmp_path):
    path = tmp_path / "fallback_manifest.json"
    path.write_text(json.dumps(manifest()), encoding="utf-8")

    candidate = BundledFallbackManifestProvider(
        user_consented=True,
        manifest_path=path,
        now=lambda: datetime(2037, 1, 1, tzinfo=UTC),
    ).resolve("yt-dlp")

    assert candidate.component_id == "yt-dlp"


def test_bundled_fallback_reuses_parent_initialization_without_network(tmp_path):
    path = tmp_path / "fallback_manifest.json"
    path.write_text(json.dumps(manifest()), encoding="utf-8")
    provider = BundledFallbackManifestProvider(
        user_consented=True,
        manifest_path=path,
        now=lambda: datetime(2027, 1, 1, 12, tzinfo=UTC),
    )

    assert hasattr(provider, "session")
    assert provider.manifest_url is None
    assert provider.resolve("yt-dlp").component_id == "yt-dlp"


def test_shipped_fallback_manifest_contains_every_safely_pinned_release_component():
    provider = BundledFallbackManifestProvider(
        user_consented=True,
        now=lambda: datetime(2026, 8, 23, 16, tzinfo=UTC),
    )

    candidates = [
        provider.resolve(component_id)
        for component_id in (
            "yt-dlp",
            "deno",
            "pot-provider",
            "whisper-cpu",
            "whisper-cuda",
        )
    ]

    assert [candidate.component_id for candidate in candidates] == [
        "yt-dlp",
        "deno",
        "pot-provider",
        "whisper-cpu",
        "whisper-cuda",
    ]
    assert all(candidate.source_kind is SourceKind.FALLBACK for candidate in candidates)

    with pytest.raises(ManifestValidationError, match="does not contain"):
        provider.resolve("ffmpeg")


def test_shipped_fallback_manifest_contains_no_mutable_release_urls():
    provider = BundledFallbackManifestProvider(
        user_consented=True,
        now=lambda: datetime(2026, 8, 23, 16, tzinfo=UTC),
    )

    data = json.loads(provider.manifest_path.read_text(encoding="utf-8"))

    assert all(
        "/releases/download/latest/" not in artifact["url"]
        for component in data["components"]
        for artifact in component["artifacts"]
    )


def test_fallback_manifest_success_is_never_labeled_official():
    session = FakeSession(FakeResponse(json_data=manifest()))
    provider = FallbackManifestProvider(
        "https://fallback.example/manifest.json",
        user_consented=True,
        session=session,
        now=lambda: datetime(2027, 1, 1, 12, tzinfo=UTC),
    )

    candidate = provider.resolve("yt-dlp")

    assert candidate.source_kind is SourceKind.FALLBACK
    assert candidate.artifacts[0].sha256 == DIGEST
    assert session.calls[0][1]["verify"] is True


def test_fallback_manifest_rejects_a_mutable_url_bound_to_a_fixed_digest():
    data = manifest("ffmpeg")
    data["components"][0]["artifacts"][0]["url"] = (
        "https://github.com/BtbN/FFmpeg-Builds/releases/download/"
        "latest/ffmpeg-master-latest-win64-gpl.zip"
    )

    provider = FallbackManifestProvider(
        "https://fallback.example/manifest.json",
        user_consented=True,
        session=FakeSession(FakeResponse(json_data=data)),
        now=lambda: datetime(2027, 1, 1, 12, tzinfo=UTC),
    )

    with pytest.raises(ManifestValidationError, match="mutable"):
        provider.resolve("ffmpeg")


def test_fallback_manifest_rejects_expired_missing_hash_and_component_mismatch():
    expired = FallbackManifestProvider(
        "https://fallback.example/expired.json",
        user_consented=True,
        session=FakeSession(
            FakeResponse(json_data=manifest(expires_at="2027-01-01T01:00:00Z"))
        ),
        now=lambda: datetime(2027, 1, 1, 2, tzinfo=UTC),
    )
    with pytest.raises(ManifestValidationError, match="expired"):
        expired.resolve("yt-dlp")

    missing_hash = manifest()
    del missing_hash["components"][0]["artifacts"][0]["sha256"]
    with pytest.raises(ManifestValidationError, match="sha256"):
        FallbackManifestProvider(
            "https://fallback.example/no-hash.json",
            user_consented=True,
            session=FakeSession(FakeResponse(json_data=missing_hash)),
            now=lambda: datetime(2027, 1, 1, 12, tzinfo=UTC),
        ).resolve("yt-dlp")

    with pytest.raises(ManifestValidationError, match="requested component"):
        FallbackManifestProvider(
            "https://fallback.example/wrong-component.json",
            user_consented=True,
            session=FakeSession(FakeResponse(json_data=manifest("ffmpeg"))),
            now=lambda: datetime(2027, 1, 1, 12, tzinfo=UTC),
        ).resolve("yt-dlp")


# --- 批次 8b：S3 P3 ---


class _Redirected:
    """A response whose history records every hop that led to it."""

    def __init__(self, *hop_urls, final_url, json_data=None, content=b""):
        self.status_code = 200
        self.history = tuple(_Hop(url) for url in hop_urls)
        self.url = final_url
        self._json_data = json_data
        self.content = content
        self.text = ""
        self.closed = False

    def json(self):
        return self._json_data

    def close(self):
        self.closed = True


class _Hop:
    def __init__(self, url):
        self.url = url


def test_a_redirect_chain_that_dips_into_http_is_refused():
    session = FakeSession(
        _Redirected(
            "https://api.github.com/start",
            "http://mirror.example/insecure",
            final_url="https://api.github.com/final",
            json_data={"sha": "d" * 40},
        )
    )

    with pytest.raises(ProviderResponseError, match="HTTPS"):
        OfficialSourceProvider(session=session).resolve("hunspell:en_US")


def test_an_all_https_redirect_chain_is_accepted():
    """正向对照：整条链都是 HTTPS 时重定向不得被拒。"""

    revision = "d" * 40
    session = FakeSession(
        _Redirected(
            "https://api.github.com/start",
            final_url="https://api.github.com/final",
            json_data={"sha": revision},
        ),
        _Redirected(
            "https://raw.githubusercontent.com/start",
            final_url="https://cdn.example/aff",
            content=b"aff contents",
        ),
        FakeResponse(content=b"dic contents"),
    )

    candidate = OfficialSourceProvider(session=session).resolve("hunspell:en_US")

    assert candidate.version == revision


class _StreamingResponse:
    def __init__(self, chunks, *, declared=None, url="https://raw.example/file"):
        self.status_code = 200
        self.url = url
        self.history = ()
        self.headers = {} if declared is None else {"Content-Length": str(declared)}
        self._chunks = list(chunks)
        self.text = ""
        self.closed = False

    def iter_content(self, chunk_size=None):
        return iter(self._chunks)

    def close(self):
        self.closed = True

    @property
    def content(self):  # pragma: no cover - the streaming path must be used
        raise AssertionError("inline downloads must not buffer the whole body first")


def test_gzip_github_json_uses_decoded_bytes_instead_of_transfer_content_length():
    content = json.dumps(DENO_RELEASE_RESPONSE).encode("utf-8")
    compressed_length = len(gzip.compress(content))
    response = _StreamingResponse([content], declared=compressed_length)
    response.headers["Content-Encoding"] = "gzip"

    candidate = OfficialSourceProvider(session=FakeSession(response)).resolve("deno")

    assert compressed_length != len(content)
    assert candidate.component_id == "deno"


def test_encoded_transfer_length_does_not_define_the_decoded_body_limit():
    response = _StreamingResponse([b"data"], declared=10**9)
    response.headers["Content-Encoding"] = "gzip"
    provider = OfficialSourceProvider(session=FakeSession(response))

    assert provider._get_bytes("https://raw.example/file", max_bytes=4) == b"data"


def test_encoded_body_still_rejects_actual_decoded_bytes_over_the_limit():
    response = _StreamingResponse([b"12345"], declared=3)
    response.headers["Content-Encoding"] = "gzip"
    provider = OfficialSourceProvider(session=FakeSession(response))

    with pytest.raises(ProviderResponseError, match="inline limit"):
        provider._get_bytes("https://raw.example/file", max_bytes=4)


def test_encoded_body_still_must_match_the_expected_decoded_bytes():
    response = _StreamingResponse([b"data"], declared=3)
    response.headers["Content-Encoding"] = "gzip"
    provider = OfficialSourceProvider(session=FakeSession(response))

    with pytest.raises(ProviderResponseError, match="release asset size"):
        provider._get_text("https://raw.example/file", expected_bytes=5)


@pytest.mark.parametrize("declared", ["not-a-number", -1])
def test_encoded_body_still_rejects_invalid_content_length(declared):
    response = _StreamingResponse([b"data"])
    response.headers = {
        "Content-Encoding": "gzip",
        "Content-Length": str(declared),
    }
    provider = OfficialSourceProvider(session=FakeSession(response))

    with pytest.raises(ProviderResponseError, match="invalid Content-Length"):
        provider._get_bytes("https://raw.example/file", max_bytes=1024)


def test_an_oversized_inline_file_is_refused_before_it_is_fully_buffered():
    session = FakeSession(
        FakeResponse(json_data={"sha": "d" * 40}),
        _StreamingResponse([b"x" * 1024] * 8),
    )
    provider = OfficialSourceProvider(session=session)
    provider_max = 4096
    original = type(provider)._get_bytes

    def capped(self, url, *, max_bytes=provider_max):
        return original(self, url, max_bytes=max_bytes)

    provider._get_bytes = capped.__get__(provider, type(provider))

    with pytest.raises(ProviderResponseError, match="inline limit"):
        provider.resolve("hunspell:en_US")


def test_a_declared_oversized_length_is_refused_without_reading_the_body():
    session = FakeSession(_StreamingResponse([], declared=10**9))
    provider = OfficialSourceProvider(session=session)

    with pytest.raises(ProviderResponseError, match="inline limit"):
        provider._get_bytes("https://raw.example/file", max_bytes=1024)


@pytest.mark.parametrize("encoding", [None, "identity"])
def test_unencoded_inline_file_rejects_a_mismatched_content_length(encoding):
    response = _StreamingResponse([b"four"], declared=5)
    if encoding is not None:
        response.headers["Content-Encoding"] = encoding
    provider = OfficialSourceProvider(session=FakeSession(response))

    with pytest.raises(ProviderResponseError, match="Content-Length"):
        provider._get_bytes("https://raw.example/file", max_bytes=1024)


@pytest.mark.parametrize("declared", ["not-a-number", -1])
def test_inline_file_rejects_invalid_content_length(declared):
    response = _StreamingResponse([b"data"])
    response.headers = {"Content-Length": str(declared)}
    provider = OfficialSourceProvider(session=FakeSession(response))

    with pytest.raises(ProviderResponseError, match="invalid Content-Length"):
        provider._get_bytes("https://raw.example/file", max_bytes=1024)


def test_checksum_text_is_streamed_with_a_bounded_response_size():
    provider = OfficialSourceProvider(
        session=FakeSession(_StreamingResponse([b"x" * (1024 * 1024 + 1)]))
    )

    with pytest.raises(ProviderResponseError, match="text limit"):
        provider._get_text("https://downloads.example/checksums.sha256")


def test_a_normal_sized_dictionary_download_is_unchanged():
    """正向对照：正常大小的词典仍然按流式读完并算出摘要。"""

    revision = "d" * 40
    session = FakeSession(
        FakeResponse(json_data={"sha": revision}),
        _StreamingResponse([b"aff ", b"contents"], declared=12),
        _StreamingResponse([b"dic contents"]),
    )

    candidate = OfficialSourceProvider(session=session).resolve("hunspell:en_US")

    assert [item.size for item in candidate.artifacts] == [12, 12]


# ---------------------------------------------------------------------------
# Stage 6: provider cancellation and deterministic response closure
# ---------------------------------------------------------------------------


def test_provider_cancelled_before_request_does_not_touch_the_session():
    token = CancellationToken()
    token.cancel()
    session = FakeSession()

    with pytest.raises(DownloadCancelled):
        OfficialSourceProvider(session=session).resolve(
            "deno", cancellation_token=token
        )

    assert session.calls == []
    assert session.closed is False


def test_provider_cancelled_after_response_closes_without_parsing_json():
    token = CancellationToken()

    class UnparsedResponse(FakeResponse):
        def json(self):
            pytest.fail("a response observed after cancellation must not be parsed")

    response = UnparsedResponse(json_data=DENO_RELEASE_RESPONSE)

    class CancellingSession(FakeSession):
        def get(self, url, **kwargs):
            result = super().get(url, **kwargs)
            token.cancel()
            return result

    session = CancellingSession(response)

    with pytest.raises(DownloadCancelled):
        OfficialSourceProvider(session=session).resolve(
            "deno", cancellation_token=token
        )

    assert response.closed is True
    assert len(session.calls) == 1


def test_provider_cancellation_interrupts_retry_wait_without_another_request():
    class CancellingWaitToken(CancellationToken):
        def __init__(self):
            super().__init__()
            self.waits = []

        def wait(self, delay):
            self.waits.append(delay)
            self.cancel()
            return super().wait(delay)

    token = CancellingWaitToken()
    first = FakeResponse(status_code=503, headers={"Retry-After": "30"})
    second = FakeResponse(json_data=DENO_RELEASE_RESPONSE)
    session = FakeSession(first, second)

    with pytest.raises(DownloadCancelled):
        OfficialSourceProvider(session=session).resolve(
            "deno", cancellation_token=token
        )

    assert token.waits == [30.0]
    assert len(session.calls) == 1
    assert first.closed is True
    assert second.closed is False


def test_provider_retry_keeps_injected_sleep_observable_with_a_token():
    token = CancellationToken()
    first = FakeResponse(status_code=503, headers={"Retry-After": "2"})
    session = FakeSession(first, FakeResponse(json_data=DENO_RELEASE_RESPONSE))
    sleeps = []

    def record_sleep(delay):
        assert first.closed is True
        sleeps.append(delay)

    candidate = OfficialSourceProvider(
        session=session,
        sleep=record_sleep,
    ).resolve("deno", cancellation_token=token)

    assert candidate.component_id == "deno"
    assert sleeps == [2.0]
    assert len(session.calls) == 2


def test_provider_cancellation_is_checked_between_streamed_body_chunks():
    token = CancellationToken()

    class CancellingStream(_StreamingResponse):
        def iter_content(self, chunk_size=None):
            yield b"first"
            token.cancel()
            yield b"second"

    revision = "d" * 40
    commit = FakeResponse(json_data={"sha": revision})
    streamed = CancellingStream([])
    session = FakeSession(commit, streamed)

    with pytest.raises(DownloadCancelled):
        OfficialSourceProvider(session=session).resolve(
            "hunspell:en_US", cancellation_token=token
        )

    assert commit.closed is True
    assert streamed.closed is True
    assert len(session.calls) == 2


@pytest.mark.parametrize("provider_kind", ["official", "fallback"])
def test_successful_provider_responses_close_without_closing_injected_sessions(
    provider_kind,
):
    if provider_kind == "official":
        response = FakeResponse(json_data=DENO_RELEASE_RESPONSE)
        session = FakeSession(response)
        candidate = OfficialSourceProvider(session=session).resolve("deno")
        assert candidate.source_kind is SourceKind.OFFICIAL
    else:
        response = FakeResponse(json_data=manifest())
        session = FakeSession(response)
        candidate = FallbackManifestProvider(
            "https://fallback.example/manifest.json",
            user_consented=True,
            session=session,
            now=lambda: datetime(2027, 1, 1, 12, tzinfo=UTC),
        ).resolve("yt-dlp")
        assert candidate.source_kind is SourceKind.FALLBACK

    assert response.closed is True
    assert session.closed is False


@pytest.mark.parametrize("provider_kind", ["official", "fallback"])
def test_http_error_provider_responses_are_closed(provider_kind):
    if provider_kind == "official":
        responses = [FakeResponse(status_code=404)]
        provider = OfficialSourceProvider(session=FakeSession(*responses))
        component_id = "deno"
    else:
        responses = [FakeResponse(status_code=404)]
        provider = FallbackManifestProvider(
            "https://fallback.example/manifest.json",
            user_consented=True,
            session=FakeSession(*responses),
        )
        component_id = "yt-dlp"

    with pytest.raises(ProviderHTTPError):
        provider.resolve(component_id)

    assert all(response.closed for response in responses)


@pytest.mark.parametrize("provider_kind", ["official", "fallback"])
def test_invalid_json_provider_responses_are_closed(provider_kind):
    response = FakeResponse(json_error=ValueError("broken"))
    session = FakeSession(response)
    if provider_kind == "official":
        provider = OfficialSourceProvider(session=session)
        component_id = "deno"
    else:
        provider = FallbackManifestProvider(
            "https://fallback.example/manifest.json",
            user_consented=True,
            session=session,
        )
        component_id = "yt-dlp"

    with pytest.raises(ProviderResponseError, match="invalid JSON"):
        provider.resolve(component_id)

    assert response.closed is True


def test_json_text_and_bytes_parse_failures_all_close_their_responses():
    invalid_json = FakeResponse(json_error=ValueError("broken"))
    invalid_text = _StreamingResponse([b"\xff"])

    class BrokenStream(_StreamingResponse):
        def iter_content(self, chunk_size=None):
            yield b"prefix"
            raise requests.ConnectionError("stream failed")

    broken_bytes = BrokenStream([])
    provider = OfficialSourceProvider(
        session=FakeSession(invalid_json, invalid_text, broken_bytes)
    )

    with pytest.raises(ProviderResponseError, match="invalid JSON"):
        provider._get_json("https://example.test/data.json")
    with pytest.raises(ProviderResponseError, match="UTF-8"):
        provider._get_text("https://example.test/data.txt")
    with pytest.raises(requests.ConnectionError, match="stream failed"):
        provider._get_bytes("https://example.test/data.bin")

    assert invalid_json.closed is True
    assert invalid_text.closed is True
    assert broken_bytes.closed is True


def test_redirect_refusal_closes_the_provider_response():
    response = _Redirected(
        "http://mirror.example/insecure",
        final_url="https://api.github.com/final",
        json_data=DENO_RELEASE_RESPONSE,
    )

    with pytest.raises(ProviderResponseError, match="HTTPS"):
        OfficialSourceProvider(session=FakeSession(response)).resolve("deno")

    assert response.closed is True


@pytest.mark.parametrize("component_id,filename", [
    ("whisper-cpu", "whisper-bin-x64.zip"),
    ("whisper-cuda", "whisper-bin-win-cuda-12.4.0-x64.zip"),
])
def test_whisper_latest_skips_source_only_and_prerelease_tags(component_id, filename):
    stable = release(asset(filename, digest=f"sha256:{DIGEST}"), tag_name="v1.9.2")
    latest = release(tag_name="v1.9.5")
    session = FakeSession(
        FakeResponse(json_data=latest),
        FakeResponse(json_data=[latest, None,
            release(asset(filename, digest=f"sha256:{OTHER_DIGEST}"),
                    tag_name="b5454", prerelease=True),
            release(asset(filename, digest=f"sha256:{OTHER_DIGEST}"),
                    tag_name="v1.9.4", draft=True),
            stable]),
    )
    candidate = OfficialSourceProvider(session=session).resolve(component_id)
    assert candidate.version == "v1.9.2"
    assert candidate.artifacts[0].filename == filename
    assert candidate.artifacts[0].sha256 == DIGEST
    assert session.calls[1][0].endswith("/ggml-org/whisper.cpp/releases?per_page=100")


@pytest.mark.parametrize("component_id,filename", [
    ("whisper-cpu", "whisper-bin-x64.zip"),
    ("whisper-cuda", "whisper-bin-win-cuda-12.4.0-x64.zip"),
])
def test_whisper_history_excludes_actual_latest_installable_bundle(component_id, filename):
    latest = release(tag_name="v1.9.5")
    releases = [latest, release(asset(filename, digest=f"sha256:{DIGEST}"), tag_name="v1.9.2"),
                release(asset(filename, digest=f"sha256:{OTHER_DIGEST}"), tag_name="v1.9.1")]
    provider = OfficialSourceProvider(session=FakeSession(
        FakeResponse(json_data=latest), FakeResponse(json_data=releases)))
    assert [choice.version for choice in provider.available_versions(component_id)] == ["v1.9.1"]


def test_whisper_selected_source_only_version_does_not_change_version():
    session = FakeSession(FakeResponse(json_data=release(tag_name="v1.9.5")))
    with pytest.raises(ProviderResponseError, match="Release asset not found"):
        OfficialSourceProvider(session=session).resolve("whisper-cpu", version="v1.9.5")
    assert len(session.calls) == 1


def test_whisper_compatible_stable_bundle_still_requires_official_digest():
    session = FakeSession(FakeResponse(json_data=release(tag_name="v1.9.5")),
        FakeResponse(json_data=[release(asset("whisper-bin-x64.zip"), tag_name="v1.9.2")]))
    with pytest.raises(ProviderIntegrityError, match="trusted SHA-256"):
        OfficialSourceProvider(session=session).resolve("whisper-cpu")


def test_cuda_new_and_old_names_compare_runtime_versions_and_enforce_abi():
    session = FakeSession(FakeResponse(json_data=release(
        asset("whisper-cublas-12.10.0-bin-x64.zip", digest=f"sha256:{DIGEST}"),
        asset("whisper-bin-win-cuda-12.4.0-x64.zip", digest=f"sha256:{OTHER_DIGEST}"),
        asset("whisper-bin-win-cuda-13.1.0-x64.zip", digest=f"sha256:{OTHER_DIGEST}"))))
    candidate = OfficialSourceProvider(session=session).resolve("whisper-cuda")
    assert candidate.artifacts[0].filename == "whisper-cublas-12.10.0-bin-x64.zip"
