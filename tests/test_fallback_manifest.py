from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta

import pytest

from subforge_app.components.fallback_manifest import (
    DEFAULT_COMPONENT_IDS,
    MANIFEST_PLATFORM,
    MANIFEST_SCHEMA,
    GitHubTokenSession,
    ManifestBuildError,
    build_manifest,
    entries_from_local_recipe,
    github_token_from_environment,
    load_local_recipe,
    load_manifest,
    main,
    mirror_upload_plan,
    render_manifest,
    renew_manifest,
    resolve_official_entries,
    rewrite_artifact_urls,
    verify_manifest_text,
)
from subforge_app.components.models import (
    ArtifactCandidate,
    ComponentCandidate,
    LicenseInfo,
    SourceKind,
)
from subforge_app.components.providers import ProviderHTTPError


GENERATED_AT = datetime(2026, 8, 15, 12, 0, tzinfo=UTC)
DIGEST = "a" * 64
OTHER_DIGEST = "b" * 64


def candidate(component_id="yt-dlp", *, version="2026.08.01", artifacts=None, license_=None):
    return ComponentCandidate(
        component_id=component_id,
        version=version,
        artifacts=artifacts
        or (
            ArtifactCandidate(
                url="https://github.com/yt-dlp/yt-dlp/releases/download/2026.08.01/yt-dlp.exe",
                filename="yt-dlp.exe",
                sha256=DIGEST,
                size=18226085,
                source_type="direct",
            ),
        ),
        source_kind=SourceKind.OFFICIAL,
        license=license_,
    )


class FakeProvider:
    """Stands in for ``OfficialSourceProvider``; never touches the network."""

    def __init__(self, candidates=None, errors=None):
        self.candidates = candidates or {"yt-dlp": candidate()}
        self.errors = errors or {}
        self.calls = []

    def resolve(self, component_id):
        self.calls.append(component_id)
        error = self.errors.get(component_id)
        if error is not None:
            raise error
        try:
            return self.candidates[component_id]
        except KeyError as exc:
            raise KeyError(f"Unsupported official component: {component_id}") from exc


def build_from(provider, component_ids=("yt-dlp",), **kwargs):
    entries = resolve_official_entries(component_ids, provider=provider)
    return build_manifest(entries, generated_at=GENERATED_AT, **kwargs)


def test_a_generated_manifest_is_readable_by_the_runtime_provider():
    """生成侧和读取侧共用一套口径：产品能解析自己刚生成的清单。"""

    manifest = build_from(FakeProvider())

    assert manifest["schema"] == MANIFEST_SCHEMA
    assert manifest["platform"] == MANIFEST_PLATFORM
    assert manifest["generated_at"] == "2026-08-15T12:00:00Z"
    assert manifest["expires_at"] == "2026-09-14T12:00:00Z"

    candidates = verify_manifest_text(render_manifest(manifest), now=GENERATED_AT)
    assert [item.component_id for item in candidates] == ["yt-dlp"]
    assert candidates[0].source_kind is SourceKind.FALLBACK
    assert candidates[0].artifacts[0].sha256 == DIGEST


def test_license_metadata_survives_the_round_trip():
    provider = FakeProvider(
        {
            "yt-dlp": candidate(
                license_=LicenseInfo(
                    "The Unlicense",
                    "https://github.com/yt-dlp/yt-dlp/blob/master/LICENSE",
                )
            )
        }
    )

    manifest = build_from(provider)

    assert manifest["components"][0]["license"]["name"] == "The Unlicense"
    parsed = verify_manifest_text(render_manifest(manifest), now=GENERATED_AT)
    assert parsed[0].license is not None
    assert parsed[0].license.name == "The Unlicense"


def test_components_are_sorted_so_regeneration_is_reproducible():
    provider = FakeProvider(
        {
            "yt-dlp": candidate(),
            "ffmpeg": candidate("ffmpeg"),
        }
    )

    manifest = build_from(provider, ("yt-dlp", "ffmpeg"))

    assert [entry["id"] for entry in manifest["components"]] == ["ffmpeg", "yt-dlp"]


def test_one_unresolvable_component_fails_the_whole_manifest():
    """默认不接受"少装一个"：静默缺组件的兜底清单比没有清单更难排查。"""

    provider = FakeProvider(errors={"ffmpeg": KeyError("boom")})
    provider.candidates["ffmpeg"] = candidate("ffmpeg")

    with pytest.raises(ManifestBuildError) as error:
        resolve_official_entries(("yt-dlp", "ffmpeg"), provider=provider)

    assert "ffmpeg" in str(error.value)


def test_allow_partial_keeps_the_components_that_did_resolve():
    provider = FakeProvider(errors={"ffmpeg": KeyError("boom")})

    entries = resolve_official_entries(
        ("yt-dlp", "ffmpeg"), provider=provider, allow_partial=True
    )

    assert [entry["id"] for entry in entries] == ["yt-dlp"]


def test_every_component_failing_is_still_an_error_under_allow_partial():
    provider = FakeProvider(errors={"yt-dlp": KeyError("boom")})

    with pytest.raises(ManifestBuildError):
        resolve_official_entries(("yt-dlp",), provider=provider, allow_partial=True)


def test_duplicate_component_ids_are_requested_only_once():
    provider = FakeProvider()

    entries = resolve_official_entries(("yt-dlp", "yt-dlp"), provider=provider)

    assert provider.calls == ["yt-dlp"]
    assert len(entries) == 1


def test_mirror_rewrite_changes_urls_but_never_digests():
    """镜像只换地址：摘要一旦被重算，兜底就成了绕过完整性校验的后门。"""

    entries = resolve_official_entries(("yt-dlp",), provider=FakeProvider())

    rewritten = rewrite_artifact_urls(
        entries, mirror_base_url="https://mirror.example.com/linguaforge/"
    )

    artifact = rewritten[0]["artifacts"][0]
    assert artifact["url"] == "https://mirror.example.com/linguaforge/yt-dlp/yt-dlp.exe"
    assert artifact["sha256"] == DIGEST
    assert artifact["size"] == entries[0]["artifacts"][0]["size"]
    # 原始条目不能被就地改写，上传清单还要靠它给出官方地址。
    assert entries[0]["artifacts"][0]["url"].startswith("https://github.com/")


def test_build_rejects_a_mutable_release_url_bound_to_a_fixed_digest():
    provider = FakeProvider(
        {
            "ffmpeg": candidate(
                "ffmpeg",
                artifacts=(
                    ArtifactCandidate(
                        url=(
                            "https://github.com/BtbN/FFmpeg-Builds/releases/download/"
                            "latest/ffmpeg-master-latest-win64-gpl.zip"
                        ),
                        filename="ffmpeg-master-latest-win64-gpl.zip",
                        sha256=DIGEST,
                        size=169713849,
                        source_type="zip",
                    ),
                ),
            )
        }
    )

    with pytest.raises(ManifestBuildError, match="mutable"):
        build_from(provider, ("ffmpeg",))


def test_mirror_rewrite_maps_a_colon_component_id_to_a_windows_safe_directory():
    provider = FakeProvider(
        {
            "hunspell:en_US": candidate(
                "hunspell:en_US",
                artifacts=(
                    ArtifactCandidate(
                        url="https://raw.githubusercontent.com/LibreOffice/dictionaries/abc/en/en_US.aff",
                        filename="en_US.aff",
                        sha256=DIGEST,
                        size=4096,
                        source_type="direct",
                    ),
                ),
            )
        }
    )
    entries = resolve_official_entries(("hunspell:en_US",), provider=provider)

    rewritten = rewrite_artifact_urls(
        entries, mirror_base_url="https://mirror.example.com"
    )

    assert (
        rewritten[0]["artifacts"][0]["url"]
        == "https://mirror.example.com/hunspell-en_US/en_US.aff"
    )


def test_url_prefix_rewrite_keeps_the_official_url_as_the_proxy_path():
    entries = resolve_official_entries(("yt-dlp",), provider=FakeProvider())

    rewritten = rewrite_artifact_urls(entries, url_prefix="https://proxy.example.com/")

    assert rewritten[0]["artifacts"][0]["url"] == (
        "https://proxy.example.com/"
        "https://github.com/yt-dlp/yt-dlp/releases/download/2026.08.01/yt-dlp.exe"
    )


def test_the_two_mirror_modes_are_mutually_exclusive():
    entries = resolve_official_entries(("yt-dlp",), provider=FakeProvider())

    with pytest.raises(ManifestBuildError):
        rewrite_artifact_urls(
            entries,
            mirror_base_url="https://mirror.example.com",
            url_prefix="https://proxy.example.com",
        )


@pytest.mark.parametrize(
    "url",
    [
        "http://mirror.example.com",
        "mirror.example.com",
        "https://user:pass@mirror.example.com",
        "https://mirror.example.com/?token=1",
    ],
)
def test_an_unsafe_mirror_base_is_rejected(url):
    entries = resolve_official_entries(("yt-dlp",), provider=FakeProvider())

    with pytest.raises(ManifestBuildError):
        rewrite_artifact_urls(entries, mirror_base_url=url)


def test_the_upload_plan_pairs_official_and_mirrored_addresses():
    entries = resolve_official_entries(("yt-dlp",), provider=FakeProvider())
    rewritten = rewrite_artifact_urls(
        entries, mirror_base_url="https://mirror.example.com"
    )

    plan = mirror_upload_plan(entries, rewritten)

    assert plan == [
        (
            "yt-dlp",
            DIGEST,
            18226085,
            "https://github.com/yt-dlp/yt-dlp/releases/download/2026.08.01/yt-dlp.exe",
            "https://mirror.example.com/yt-dlp/yt-dlp.exe",
        )
    ]


def test_an_expired_manifest_can_be_renewed_offline():
    """过期是最常见的失效原因，续期不该要求重新联网解析。"""

    stale = build_from(FakeProvider())
    stale_text = render_manifest(stale)
    later = GENERATED_AT + timedelta(days=90)

    with pytest.raises(ManifestBuildError):
        verify_manifest_text(stale_text, now=later)

    renewed = renew_manifest(stale, generated_at=later, ttl=timedelta(days=7))

    assert renewed["expires_at"] == "2026-11-20T12:00:00Z"
    assert renewed["components"] == stale["components"]
    verify_manifest_text(render_manifest(renewed), now=later)


def test_renewal_rewrites_mirror_urls_without_contacting_the_official_source():
    stale = build_from(FakeProvider())

    renewed = renew_manifest(
        stale,
        generated_at=GENERATED_AT,
        mirror_base_url="https://mirror.example.com",
    )

    assert (
        renewed["components"][0]["artifacts"][0]["url"]
        == "https://mirror.example.com/yt-dlp/yt-dlp.exe"
    )


def test_a_manifest_with_a_plain_http_artifact_is_refused():
    stale = build_from(FakeProvider())
    stale["components"][0]["artifacts"][0]["url"] = "http://mirror.example.com/yt-dlp.exe"

    with pytest.raises(ManifestBuildError):
        renew_manifest(stale, generated_at=GENERATED_AT)


def test_a_manifest_with_a_truncated_digest_is_refused():
    stale = build_from(FakeProvider())
    stale["components"][0]["artifacts"][0]["sha256"] = "abc"

    with pytest.raises(ManifestBuildError):
        renew_manifest(stale, generated_at=GENERATED_AT)


def write_recipe(tmp_path, components):
    payload = tmp_path / "yt-dlp.exe"
    payload.write_bytes(b"binary payload")
    recipe = tmp_path / "recipe.json"
    recipe.write_text(json.dumps({"components": components}), encoding="utf-8")
    return recipe, hashlib.sha256(b"binary payload").hexdigest(), len(b"binary payload")


def test_a_local_recipe_hashes_the_real_file_on_disk(tmp_path):
    """连官方 API 都摸不到的机器，也要能用本机已有制品发一份兜底清单。"""

    recipe, digest, size = write_recipe(
        tmp_path,
        [
            {
                "id": "yt-dlp",
                "version": "2026.08.01",
                "artifacts": [{"path": "yt-dlp.exe", "source_type": "direct"}],
            }
        ],
    )

    entries = entries_from_local_recipe(
        load_local_recipe(recipe),
        root=recipe.parent,
        mirror_base_url="https://mirror.example.com",
    )

    assert entries[0]["artifacts"][0] == {
        "url": "https://mirror.example.com/yt-dlp/yt-dlp.exe",
        "filename": "yt-dlp.exe",
        "sha256": digest,
        "size": size,
        "source_type": "direct",
    }


def test_a_recipe_artifact_may_carry_its_own_address(tmp_path):
    recipe, digest, _ = write_recipe(
        tmp_path,
        [
            {
                "id": "yt-dlp",
                "version": "2026.08.01",
                "artifacts": [
                    {"path": "yt-dlp.exe", "url": "https://files.example.com/a/yt-dlp.exe"}
                ],
            }
        ],
    )

    entries = entries_from_local_recipe(load_local_recipe(recipe), root=recipe.parent)

    assert entries[0]["artifacts"][0]["url"] == "https://files.example.com/a/yt-dlp.exe"
    assert entries[0]["artifacts"][0]["sha256"] == digest


def test_a_recipe_without_any_address_is_refused(tmp_path):
    recipe, _, _ = write_recipe(
        tmp_path,
        [
            {
                "id": "yt-dlp",
                "version": "2026.08.01",
                "artifacts": [{"path": "yt-dlp.exe"}],
            }
        ],
    )

    with pytest.raises(ManifestBuildError):
        entries_from_local_recipe(load_local_recipe(recipe), root=recipe.parent)


def test_a_recipe_component_outside_the_builtin_catalog_is_refused(tmp_path):
    recipe, _, _ = write_recipe(
        tmp_path,
        [
            {
                "id": "not-a-component",
                "version": "1.0",
                "artifacts": [
                    {"path": "yt-dlp.exe", "url": "https://files.example.com/x.exe"}
                ],
            }
        ],
    )

    with pytest.raises(ManifestBuildError):
        entries_from_local_recipe(load_local_recipe(recipe), root=recipe.parent)


def test_a_recipe_pointing_at_a_missing_file_is_refused(tmp_path):
    recipe, _, _ = write_recipe(
        tmp_path,
        [
            {
                "id": "yt-dlp",
                "version": "2026.08.01",
                "artifacts": [
                    {"path": "gone.exe", "url": "https://files.example.com/gone.exe"}
                ],
            }
        ],
    )

    with pytest.raises(ManifestBuildError):
        entries_from_local_recipe(load_local_recipe(recipe), root=recipe.parent)


def test_a_recipe_without_a_version_is_refused(tmp_path):
    recipe, _, _ = write_recipe(
        tmp_path,
        [
            {
                "id": "yt-dlp",
                "artifacts": [
                    {"path": "yt-dlp.exe", "url": "https://files.example.com/a.exe"}
                ],
            }
        ],
    )

    with pytest.raises(ManifestBuildError):
        entries_from_local_recipe(load_local_recipe(recipe), root=recipe.parent)


def test_the_cli_builds_from_local_artifacts_without_touching_the_network(
    tmp_path, monkeypatch
):
    def explode(*args, **kwargs):
        raise AssertionError("--from-local 不得联网解析官方来源")

    monkeypatch.setattr(
        "subforge_app.components.fallback_manifest.OfficialSourceProvider", explode
    )
    recipe, digest, size = write_recipe(
        tmp_path,
        [
            {
                "id": "yt-dlp",
                "version": "2026.08.01",
                "artifacts": [{"path": "yt-dlp.exe", "source_type": "direct"}],
                "license": {
                    "name": "The Unlicense",
                    "url": "https://github.com/yt-dlp/yt-dlp/blob/master/LICENSE",
                },
            }
        ],
    )
    output = tmp_path / "fallback.json"

    exit_code = main(
        [
            "--output",
            str(output),
            "--from-local",
            str(recipe),
            "--mirror-base-url",
            "https://mirror.example.com",
            "--generated-at",
            "2026-08-15T12:00:00Z",
        ]
    )

    assert exit_code == 0
    text = output.read_text(encoding="utf-8")
    candidates = verify_manifest_text(text, now=GENERATED_AT)
    assert candidates[0].artifacts[0].sha256 == digest
    assert candidates[0].artifacts[0].size == size
    assert candidates[0].artifacts[0].url == "https://mirror.example.com/yt-dlp/yt-dlp.exe"


def test_the_cli_refuses_to_mix_local_artifacts_with_official_resolution(tmp_path):
    exit_code = main(
        [
            "--output",
            str(tmp_path / "out.json"),
            "--from-local",
            str(tmp_path / "recipe.json"),
            "--component",
            "yt-dlp",
        ]
    )

    assert exit_code == 1


def capture_session_requests(monkeypatch):
    calls = []

    def fake_request(self, method, url, **kwargs):
        calls.append((url, dict(kwargs.get("headers") or {})))
        return "response"

    monkeypatch.setattr("requests.Session.request", fake_request)
    return calls


def test_the_github_token_reaches_the_api_host_only(monkeypatch):
    """凭据只发给 api.github.com：制品 CDN 和 Hugging Face 不该看到它。"""

    calls = capture_session_requests(monkeypatch)
    session = GitHubTokenSession("secret-token")

    session.get("https://api.github.com/repos/yt-dlp/yt-dlp/releases/latest")
    session.get("https://github.com/yt-dlp/yt-dlp/releases/download/x/yt-dlp.exe")
    session.get("https://huggingface.co/api/models/ggerganov/whisper.cpp")

    assert calls[0][1]["Authorization"] == "Bearer secret-token"
    assert "Authorization" not in calls[1][1]
    assert "Authorization" not in calls[2][1]


def test_a_lookalike_api_host_gets_no_token(monkeypatch):
    calls = capture_session_requests(monkeypatch)

    GitHubTokenSession("secret-token").get("https://api.github.com.evil.example/repos")

    assert "Authorization" not in calls[0][1]


def test_an_empty_github_token_is_refused():
    with pytest.raises(ManifestBuildError):
        GitHubTokenSession("   ")


def test_the_github_token_is_read_from_the_environment_in_order():
    assert (
        github_token_from_environment(
            {"GITHUB_TOKEN": "second", "LINGUAFORGE_GITHUB_TOKEN": "first"}
        )
        == "first"
    )
    assert github_token_from_environment({"GH_TOKEN": "third"}) == "third"
    assert github_token_from_environment({"GITHUB_TOKEN": "  "}) is None
    assert github_token_from_environment({}) is None


def test_the_cli_authenticates_when_the_environment_carries_a_token(
    tmp_path, monkeypatch
):
    sessions = []

    def fake_provider(*, session=None, **kwargs):
        sessions.append(session)
        return FakeProvider()

    monkeypatch.setattr(
        "subforge_app.components.fallback_manifest.OfficialSourceProvider", fake_provider
    )
    monkeypatch.setenv("LINGUAFORGE_GITHUB_TOKEN", "secret-token")

    exit_code = main(
        ["--output", str(tmp_path / "fallback.json"), "--component", "yt-dlp"]
    )

    assert exit_code == 0
    assert isinstance(sessions[0], GitHubTokenSession)


def test_the_cli_leaves_the_session_default_without_a_token(tmp_path, monkeypatch):
    sessions = []

    def fake_provider(*, session=None, **kwargs):
        sessions.append(session)
        return FakeProvider()

    monkeypatch.setattr(
        "subforge_app.components.fallback_manifest.OfficialSourceProvider", fake_provider
    )
    for name in ("LINGUAFORGE_GITHUB_TOKEN", "GITHUB_TOKEN", "GH_TOKEN"):
        monkeypatch.delenv(name, raising=False)

    exit_code = main(
        ["--output", str(tmp_path / "fallback.json"), "--component", "yt-dlp"]
    )

    assert exit_code == 0
    assert sessions == [None]


def test_a_403_without_a_token_explains_the_quota(tmp_path, monkeypatch, capsys):
    """403 在报文里看不出是配额用尽，会把人往"被墙了"的方向带。"""

    monkeypatch.setattr(
        "subforge_app.components.fallback_manifest.OfficialSourceProvider",
        lambda **kwargs: FakeProvider(
            errors={
                "yt-dlp": ProviderHTTPError(403, "https://api.github.com/repos/x/y")
            }
        ),
    )
    for name in ("LINGUAFORGE_GITHUB_TOKEN", "GITHUB_TOKEN", "GH_TOKEN"):
        monkeypatch.delenv(name, raising=False)

    exit_code = main(
        ["--output", str(tmp_path / "fallback.json"), "--component", "yt-dlp"]
    )

    assert exit_code == 1
    assert "60 次/小时" in capsys.readouterr().err


def test_load_manifest_rejects_a_foreign_schema(tmp_path):
    """上游 FluentYTDL 的 update-manifest 长得不一样，不能被误当成兜底清单。"""

    foreign = tmp_path / "update-manifest.json"
    foreign.write_text(
        json.dumps({"manifest_version": 1, "components": {"bin/yt-dlp": {}}}),
        encoding="utf-8",
    )

    with pytest.raises(ManifestBuildError):
        load_manifest(foreign)


def test_build_rejects_an_empty_component_set():
    with pytest.raises(ManifestBuildError):
        build_manifest([], generated_at=GENERATED_AT)


def test_build_rejects_a_naive_timestamp():
    entries = resolve_official_entries(("yt-dlp",), provider=FakeProvider())

    with pytest.raises(ManifestBuildError):
        build_manifest(entries, generated_at=datetime(2026, 8, 15, 12, 0))


def test_build_rejects_a_non_positive_validity_window():
    entries = resolve_official_entries(("yt-dlp",), provider=FakeProvider())

    with pytest.raises(ManifestBuildError):
        build_manifest(entries, generated_at=GENERATED_AT, ttl=timedelta(0))


def test_the_cli_writes_a_manifest_the_runtime_accepts(tmp_path, monkeypatch, capsys):
    provider = FakeProvider({component: candidate(component) for component in DEFAULT_COMPONENT_IDS})
    monkeypatch.setattr(
        "subforge_app.components.fallback_manifest.OfficialSourceProvider",
        lambda *args, **kwargs: provider,
    )
    output = tmp_path / "nested" / "fallback.json"

    exit_code = main(
        [
            "--output",
            str(output),
            "--generated-at",
            "2026-08-15T12:00:00Z",
            "--ttl-days",
            "14",
        ]
    )

    assert exit_code == 0
    assert provider.calls == list(DEFAULT_COMPONENT_IDS)
    manifest = json.loads(output.read_text(encoding="utf-8"))
    assert [entry["id"] for entry in manifest["components"]] == sorted(DEFAULT_COMPONENT_IDS)
    assert manifest["expires_at"] == "2026-08-29T12:00:00Z"
    assert "已写入" in capsys.readouterr().out


def test_the_cli_reports_the_upload_plan_for_a_self_hosted_mirror(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(
        "subforge_app.components.fallback_manifest.OfficialSourceProvider",
        lambda *args, **kwargs: FakeProvider(),
    )
    output = tmp_path / "fallback.json"

    exit_code = main(
        [
            "--output",
            str(output),
            "--component",
            "yt-dlp",
            "--mirror-base-url",
            "https://mirror.example.com",
        ]
    )

    assert exit_code == 0
    printed = capsys.readouterr().out
    assert "https://mirror.example.com/yt-dlp/yt-dlp.exe" in printed
    assert DIGEST in printed


def test_the_cli_fails_loudly_instead_of_writing_a_partial_manifest(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(
        "subforge_app.components.fallback_manifest.OfficialSourceProvider",
        lambda *args, **kwargs: FakeProvider(errors={"ffmpeg": KeyError("boom")}),
    )
    output = tmp_path / "fallback.json"

    exit_code = main(["--output", str(output), "--component", "ffmpeg"])

    assert exit_code == 1
    assert not output.exists()
    assert "[FAIL]" in capsys.readouterr().err


def test_the_cli_renews_in_place_without_a_provider(tmp_path, monkeypatch):
    def explode(*args, **kwargs):
        raise AssertionError("--renew 不得联网解析官方来源")

    monkeypatch.setattr(
        "subforge_app.components.fallback_manifest.OfficialSourceProvider", explode
    )
    manifest_path = tmp_path / "fallback.json"
    manifest_path.write_text(
        render_manifest(build_from(FakeProvider())), encoding="utf-8"
    )

    exit_code = main(
        [
            "--renew",
            str(manifest_path),
            "--output",
            str(manifest_path),
            "--generated-at",
            "2026-12-01T00:00:00Z",
        ]
    )

    assert exit_code == 0
    renewed = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert renewed["generated_at"] == "2026-12-01T00:00:00Z"
    assert renewed["components"][0]["artifacts"][0]["sha256"] == DIGEST


def test_the_cli_refuses_to_mix_renewal_with_official_resolution(tmp_path):
    exit_code = main(
        [
            "--renew",
            str(tmp_path / "fallback.json"),
            "--output",
            str(tmp_path / "out.json"),
            "--component",
            "yt-dlp",
        ]
    )

    assert exit_code == 1
