"""Async lifecycle controller for Bilibili LLM recommendations.

The controller has no layout code.  It binds a form's two allowed input fields
to a request-local snapshot, so a late worker result can never alter another
draft, while edits to the current content do not invalidate that captured result.
"""

from __future__ import annotations

import hashlib
import threading
from dataclasses import dataclass, replace
from typing import Callable, Mapping

from PyQt5.QtCore import QObject, QTimer, pyqtSignal as Signal

from core.bili_recommendations import (
    CategoryCandidate,
    CategoryRecommendation,
    TagGroupCandidate,
    TagRecommendation,
    VideoSubmissionRecommendation,
    api_config_available,
    recommend_category,
    recommend_tags,
    recommend_video_submission,
)
from core.llm.types import APIConfig
from media_sink.models import MAX_TAG_COUNT
from subforge_app.run_snapshot import freeze_term_table
from subforge_app.tag_groups import TagGroup


_CATEGORY = "category"
_TAGS = "tags"
_IDLE = "idle"
_REQUESTING = "requesting"
_SUCCESS = "success"
_EMPTY = "empty"
_FAILED = "failed"
_EXPIRED = "expired"
_CANCELLED = "cancelled"


@dataclass
class _RecommendationState:
    status: str = _IDLE
    active_request_id: int = 0
    previous_status: str = _IDLE
    cancel_event: threading.Event | None = None


class BiliRecommendationController(QObject):
    """Coordinate independent category and tag recommendation lifecycles."""

    INPUT_DEBOUNCE_MS = 800
    context_changed = Signal()

    def __init__(
        self,
        form,
        *,
        api_config_provider: Callable[[], APIConfig | None],
        launch_worker: Callable[..., object],
        page_visible: Callable[[], bool],
        notify_error: Callable[[str], None],
        automatic_request_allowed: Callable[[], bool] | None = None,
        compact_prompt_provider: Callable[[], bool] | None = None,
        combined_requests: bool = False,
        knowledge_options_provider: Callable[[], Mapping[str, object]] | None = None,
        context_revision_provider: Callable[[], object] | None = None,
        automatic_request_callback: Callable[[int], None] | None = None,
        external_request_state_provider: Callable[[], Mapping[str, object]] | None = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._form = form
        self._api_config_provider = api_config_provider
        self._launch_worker = launch_worker
        self._page_visible = page_visible
        self._notify_error = notify_error
        self._automatic_request_allowed = automatic_request_allowed or (lambda: True)
        self._compact_prompt_provider = compact_prompt_provider or (lambda: True)
        self._combined_requests = bool(combined_requests)
        self._knowledge_options_provider = knowledge_options_provider or (lambda: {})
        self._context_revision_provider = context_revision_provider or (lambda: None)
        self._automatic_request_callback = automatic_request_callback
        self._external_request_state_provider = external_request_state_provider or (
            lambda: {}
        )
        self._context_id = 0
        self._request_id = 0
        self._automatic = {_CATEGORY: True, _TAGS: True}
        self._completed_signatures: dict[str, tuple[object, ...] | None] = {
            _CATEGORY: None,
            _TAGS: None,
        }
        self._states = {_CATEGORY: _RecommendationState(), _TAGS: _RecommendationState()}
        self._auto_timer = QTimer(parent)
        self._auto_timer.setSingleShot(True)
        self._auto_timer.timeout.connect(self._start_automatic_requests)

        form.recommendation_content_changed.connect(self._content_changed)
        form.category_catalog_changed.connect(self._category_catalog_changed)
        form.tag_groups_changed.connect(self._tag_groups_changed)
        if self._combined_requests:
            form.category_recommendation_requested.connect(
                lambda: self.request_combined(manual=True)
            )
            form.tag_recommendation_requested.connect(
                lambda: self.request_combined(manual=True)
            )
        else:
            form.category_recommendation_requested.connect(
                lambda: self.request(_CATEGORY, manual=True)
            )
            form.tag_recommendation_requested.connect(
                lambda: self.request(_TAGS, manual=True)
            )
        self._render_all()

    def set_automatic_enabled(self, *, category: bool, tags: bool) -> None:
        self._automatic[_CATEGORY] = bool(category)
        self._automatic[_TAGS] = bool(tags)
        self.check_automatic(delay_ms=0)

    def reset_context(
        self, *, preserve_category: bool = False, preserve_tags: bool = False
    ) -> None:
        """Start a new draft context and cancel results that belong to the old one."""
        preserved_context = (
            self.snapshot_context()
            if preserve_category or preserve_tags
            else None
        )
        preserved_form = (
            preserved_context.get("form")
            if isinstance(preserved_context, dict)
            else None
        )
        preserved_states = (
            preserved_context.get("states")
            if isinstance(preserved_context, dict)
            else None
        )
        preserved_signatures = (
            preserved_context.get("signatures")
            if isinstance(preserved_context, dict)
            else None
        )
        self._context_id += 1
        self._auto_timer.stop()
        for kind, state in self._states.items():
            if state.cancel_event is not None:
                state.cancel_event.set()
            state.status = _IDLE
            state.previous_status = _IDLE
            self._completed_signatures[kind] = None
            # A cancelled worker can still be physically running.  Its request
            # id remains the per-kind busy gate until the release callback, so
            # a new draft cannot overlap an old request of the same kind.
            if not state.active_request_id:
                state.cancel_event = None
        self._form.clear_recommendations()
        if (
            (preserve_category or preserve_tags)
            and isinstance(preserved_form, dict)
            and isinstance(preserved_states, dict)
            and isinstance(preserved_signatures, dict)
        ):
            restored = self._form.recommendation_snapshot()
            if preserve_category:
                for key in (
                    "category_tid",
                    "category_name",
                    "category_state",
                    "category_manually_edited",
                ):
                    if key in preserved_form:
                        restored[key] = preserved_form[key]
                state = self._states[_CATEGORY]
                status = preserved_states.get(_CATEGORY, _IDLE)
                if status not in {
                    _SUCCESS, _EMPTY, _FAILED, _EXPIRED, _CANCELLED
                }:
                    status = _IDLE
                state.status = str(status)
                state.previous_status = state.status
                restored["category_state"] = state.status
                self._completed_signatures[_CATEGORY] = preserved_signatures.get(
                    _CATEGORY
                )
            if preserve_tags:
                for key in (
                    "tag_groups",
                    "tags",
                    "tag_state",
                    "tags_manually_edited",
                ):
                    if key in preserved_form:
                        restored[key] = preserved_form[key]
                state = self._states[_TAGS]
                status = preserved_states.get(_TAGS, _IDLE)
                if status not in {
                    _SUCCESS, _EMPTY, _FAILED, _EXPIRED, _CANCELLED
                }:
                    status = _IDLE
                state.status = str(status)
                state.previous_status = state.status
                restored["tag_state"] = state.status
                self._completed_signatures[_TAGS] = preserved_signatures.get(
                    _TAGS
                )
            self._form.restore_recommendation_snapshot(restored)
        self._render_all()

    def snapshot_context(self) -> dict[str, object]:
        """Capture only reusable finished results for a page-local archive record."""
        form_snapshot = self._form.recommendation_snapshot()
        current_signature = self._context_signature()
        states: dict[str, str] = {}
        signatures: dict[str, tuple[object, ...] | None] = {}
        for kind, edited_key, state_key in (
            (_CATEGORY, "category_manually_edited", "category_state"),
            (_TAGS, "tags_manually_edited", "tag_state"),
        ):
            state = self._states[kind]
            if bool(form_snapshot.get(edited_key, False)):
                cached = form_snapshot.get(state_key, _SUCCESS)
                cached_status = self._normalise_cached_status(
                    kind,
                    cached
                    if cached
                    in {_SUCCESS, _EMPTY, _FAILED, _EXPIRED, _CANCELLED}
                    else _SUCCESS,
                    form_snapshot,
                )
                states[kind] = cached_status
                form_snapshot[state_key] = cached_status
                signatures[kind] = current_signature
            # The busy gate can outlive a cancelled worker or a completed result
            # that is still waiting for release. Reuse the prior snapshot only
            # while this record is genuinely waiting for a recommendation.
            elif state.active_request_id and state.status == _REQUESTING:
                # A refresh does not own the previous finished suggestion.
                # Keep that suggestion when a draft is saved mid-request; only
                # the unfinished request itself must be forgotten.
                previous = state.previous_status
                signature = self._completed_signatures[kind]
                if signature is not None and previous in {
                    _SUCCESS, _EMPTY, _FAILED, _EXPIRED, _CANCELLED
                }:
                    cached_status = self._normalise_cached_status(
                        kind, previous, form_snapshot
                    )
                    states[kind] = cached_status
                    signatures[kind] = signature
                    form_snapshot[state_key] = cached_status
                else:
                    states[kind] = _IDLE
                    signatures[kind] = None
                    if kind == _CATEGORY:
                        form_snapshot.update(
                            category_tid=None,
                            category_name="",
                            category_state=_IDLE,
                            category_manually_edited=False,
                        )
                    else:
                        form_snapshot.update(
                            tag_groups=(),
                            tags=(),
                            tag_state=_IDLE,
                            tags_manually_edited=False,
                        )
            else:
                states[kind] = self._normalise_cached_status(
                    kind,
                    state.status
                    if state.status
                    in {_SUCCESS, _EMPTY, _FAILED, _EXPIRED, _CANCELLED}
                    else _IDLE,
                    form_snapshot,
                )
                signatures[kind] = self._completed_signatures[kind]
        return {"form": form_snapshot, "states": states, "signatures": signatures}

    def restore_context(self, snapshot: object) -> None:
        """Switch to cached finished results without reviving requests or busy gates."""
        self.reset_context()
        if not isinstance(snapshot, dict):
            return
        form_snapshot = snapshot.get("form")
        states = snapshot.get("states")
        signatures = snapshot.get("signatures")
        if not isinstance(form_snapshot, dict) or not isinstance(states, dict) or not isinstance(signatures, dict):
            self.check_automatic(delay_ms=0)
            return
        restored = self._form.recommendation_snapshot()
        per_kind_fields = {
            _CATEGORY: (
                "category_tid",
                "category_name",
                "category_state",
                "category_manually_edited",
            ),
            _TAGS: ("tag_groups", "tags", "tag_state", "tags_manually_edited"),
        }
        for kind, fields in per_kind_fields.items():
            cached_status = states.get(kind)
            cached_signature = signatures.get(kind)
            if cached_signature is None or cached_status not in {
                _SUCCESS,
                _EMPTY,
                _FAILED,
                _EXPIRED,
                _CANCELLED,
            }:
                continue
            for key in fields:
                if key in form_snapshot:
                    restored[key] = form_snapshot[key]
            cached_status = self._normalise_cached_status(
                kind, cached_status, form_snapshot
            )
            restored[fields[-2]] = cached_status
            self._states[kind].status = cached_status
            self._completed_signatures[kind] = cached_signature
        self._form.restore_recommendation_snapshot(restored)
        self._render_all()
        self.check_automatic(delay_ms=0)

    @staticmethod
    def _normalise_cached_status(
        kind: str, status: str, form_snapshot: dict[str, object]
    ) -> str:
        if status != _EXPIRED:
            return status
        if kind == _CATEGORY:
            has_candidates = form_snapshot.get("category_tid") is not None
        else:
            has_candidates = bool(
                form_snapshot.get("tag_groups") or form_snapshot.get("tags")
            )
        return _SUCCESS if has_candidates else _EMPTY

    def refresh_view(self) -> None:
        """Reapply controller-owned states after the form restores a snapshot."""
        self._render_all()

    def has_active_requests(self) -> bool:
        """Return whether a controller-owned worker still holds a busy gate."""
        return any(state.active_request_id for state in self._states.values())

    def adopt_completed_results(self, *, category: bool, tags: bool) -> None:
        """Cache recommendations returned by a combined title request."""
        signature = self._context_signature()
        form_snapshot = self._form.recommendation_snapshot()
        for kind, included, value_keys in (
            (_CATEGORY, category, ("category_tid",)),
            (_TAGS, tags, ("tag_groups", "tags")),
        ):
            if not included:
                continue
            has_value = any(bool(form_snapshot.get(key)) for key in value_keys)
            status = _SUCCESS if has_value else _EMPTY
            self._states[kind].status = status
            self._completed_signatures[kind] = signature
            if kind == _CATEGORY:
                self._form.set_category_recommendation_state(status, busy=False)
            else:
                self._form.set_tag_recommendation_state(status, busy=False)
        self._render_all()
        self.context_changed.emit()

    def adopt_external_state(
        self, *, category: bool, tags: bool, state: str
    ) -> None:
        """Keep page-owned automatic results in the visible controller cache."""
        signature = self._context_signature()
        for kind, included in ((_CATEGORY, category), (_TAGS, tags)):
            if not included:
                continue
            self._states[kind].status = state
            self._completed_signatures[kind] = signature
            if kind == _CATEGORY:
                self._form.set_category_recommendation_state(state, busy=False)
            else:
                self._form.set_tag_recommendation_state(state, busy=False)
        self._render_all()
        self.context_changed.emit()

    def _context_signature(self) -> tuple[object, ...]:
        title, description = self._form.recommendation_text()
        return self.context_signature_for(
            title=title,
            description=description,
            categories=self._form.recommendation_categories(),
            groups=self._form.recommendation_tag_groups(),
            context_revision=self._context_revision_provider(),
        )

    def context_signature_for(
        self,
        *,
        title: str,
        description: str,
        categories,
        groups,
        context_revision: object,
    ) -> tuple[object, ...]:
        """Build the same cache signature for a record not shown in the form."""
        config = self._api_config_provider()
        if config is None:
            api_signature = ""
        else:
            # Credentials participate only in an in-memory digest comparison;
            # neither the raw values nor the digest are logged or persisted.
            api_values = (
                getattr(config, "provider", ""),
                getattr(config, "base_url", ""),
                getattr(config, "api_key", ""),
                getattr(config, "model", ""),
                getattr(config, "backup_provider", ""),
                getattr(config, "backup_base_url", ""),
                getattr(config, "backup_api_key", ""),
                getattr(config, "backup_model", ""),
                getattr(config, "backup_enabled", False),
                getattr(config, "backup_trigger", ""),
                getattr(config, "codex_cli_path", ""),
                getattr(config, "temperature", None),
                getattr(config, "timeout", None),
                getattr(config, "force_json", None),
                getattr(config, "max_tokens", None),
                getattr(config, "try_schema_in_compatible", None),
                getattr(config, "try_reasoning_effort", None),
                getattr(config, "reasoning_effort", ""),
            )
            api_signature = hashlib.sha256(repr(api_values).encode("utf-8")).hexdigest()
        categories = tuple(categories)
        groups = tuple(
            (group.name, tuple(group.tags))
            for group in groups
        )
        return (
            api_signature,
            str(title),
            str(description),
            categories,
            groups,
            context_revision,
        )

    def completed_context_snapshot(
        self,
        form_snapshot: dict[str, object],
        *,
        category: bool,
        tags: bool,
        signature: tuple[object, ...],
    ) -> dict[str, object]:
        """Package completed/manual candidates with their owning record signature."""
        form = dict(form_snapshot)
        states: dict[str, str] = {}
        signatures: dict[str, tuple[object, ...] | None] = {}
        for kind, included, manually_edited, value_keys, state_key in (
            (
                _CATEGORY,
                category,
                "category_manually_edited",
                ("category_tid",),
                "category_state",
            ),
            (
                _TAGS,
                tags,
                "tags_manually_edited",
                ("tag_groups", "tags"),
                "tag_state",
            ),
        ):
            manual = bool(form.get(manually_edited, False))
            if not included and not manual:
                existing_status = form.get(state_key, _IDLE)
                if existing_status in {
                    _SUCCESS,
                    _EMPTY,
                    _FAILED,
                    _EXPIRED,
                    _CANCELLED,
                }:
                    status = self._normalise_cached_status(
                        kind, str(existing_status), form
                    )
                    states[kind] = status
                    signatures[kind] = signature
                    form[state_key] = status
                else:
                    states[kind] = _IDLE
                    signatures[kind] = None
                    form[state_key] = _IDLE
                continue
            has_value = any(bool(form.get(key)) for key in value_keys)
            status = _SUCCESS if has_value else _EMPTY
            states[kind] = status
            signatures[kind] = signature
            form[state_key] = status
        return {"form": form, "states": states, "signatures": signatures}

    def _candidate_manually_edited(self, kind: str) -> bool:
        snapshot_getter = getattr(self._form, "candidate_snapshot", None)
        if not callable(snapshot_getter):
            return False
        snapshot = snapshot_getter()
        return (
            snapshot.category_manually_edited
            if kind == _CATEGORY
            else snapshot.tags_manually_edited
        )

    def check_automatic(self, *, delay_ms: int = 0) -> None:
        """Schedule missing recommendations only when the page can use them."""
        if self._automatic_request_callback is not None:
            self._automatic_request_callback(max(0, delay_ms))
            return
        if (
            not self._page_visible()
            or not self._automatic_request_allowed()
            or not self._can_recommend()
        ):
            return
        if not any(
            self._automatic[kind]
            and self._states[kind].status == _IDLE
            and not self._candidate_manually_edited(kind)
            for kind in (_CATEGORY, _TAGS)
        ):
            return
        self._auto_timer.start(max(0, delay_ms))

    def request(self, kind: str, *, manual: bool = False) -> bool:
        if kind not in self._states:
            return False
        state = self._states[kind]
        if not manual and (
            not self._automatic_request_allowed()
            or self._candidate_manually_edited(kind)
        ):
            return False
        if not self._can_recommend():
            if manual:
                self._notify_error("请先配置 API")
            return False

        if state.active_request_id:
            return False
        if manual and self._external_request_busy():
            return False

        title, description = self._form.recommendation_text()
        if not title.strip():
            return False
        config = self._api_config_provider()
        if config is None:
            if manual:
                self._notify_error("请先配置 API")
            return False
        config_snapshot = replace(config)
        compact_prompt = bool(self._compact_prompt_provider())
        knowledge_options = self._knowledge_options_snapshot()
        if knowledge_options is None:
            return False
        self._request_id += 1
        request_id = self._request_id
        context_id = self._context_id
        cancel_event = threading.Event()
        state.previous_status = state.status
        state.status = _REQUESTING
        state.active_request_id = request_id
        state.cancel_event = cancel_event
        self._render(kind)

        if kind == _CATEGORY:
            candidates = tuple(
                CategoryCandidate(tid, name)
                for tid, name in self._form.recommendation_categories()
            )

            def operation() -> object:
                return recommend_category(
                    config_snapshot,
                    title=title,
                    description=description,
                    candidates=candidates,
                    stop_checker=cancel_event.is_set,
                    compact_prompt=compact_prompt,
                    **knowledge_options,
                )

            def completed(result: object) -> None:
                self._category_completed(
                    request_id,
                    context_id,
                    candidates,
                    result,
                )
        else:
            groups = tuple(self._form.recommendation_tag_groups())
            candidates = tuple(
                TagGroupCandidate(index, group.name, group.tags)
                for index, group in enumerate(groups)
            )

            def operation() -> object:
                return recommend_tags(
                    config_snapshot,
                    title=title,
                    description=description,
                    groups=candidates,
                    stop_checker=cancel_event.is_set,
                    compact_prompt=compact_prompt,
                    **knowledge_options,
                )

            def completed(result: object) -> None:
                self._tags_completed(
                    request_id,
                    context_id,
                    groups,
                    result,
                )

        def failed(_error: object) -> None:
            self._failed(kind, request_id, context_id)

        def released() -> None:
            self._released(kind, request_id)

        self._launch_worker(operation, completed, failed, released)
        return True

    def request_combined(self, *, manual: bool = False) -> bool:
        """Request selected category and tag suggestions with one worker/API call."""
        if not self._combined_requests:
            return False
        if not manual and (
            not self._automatic_request_allowed()
            or not self._page_visible()
        ):
            return False
        if manual and self._external_request_busy():
            return False
        title, description = self._form.recommendation_text()
        if not title.strip():
            return False
        if not self._can_recommend():
            if manual:
                self._notify_error("请先配置 API")
            return False
        if any(state.active_request_id for state in self._states.values()):
            return False

        if manual:
            include_category = True
            include_tags = True
        else:
            include_category = bool(
                self._automatic[_CATEGORY]
                and self._states[_CATEGORY].status == _IDLE
                and not self._candidate_manually_edited(_CATEGORY)
            )
            include_tags = bool(
                self._automatic[_TAGS]
                and self._states[_TAGS].status == _IDLE
                and not self._candidate_manually_edited(_TAGS)
            )
        if not include_category and not include_tags:
            return False

        config = self._api_config_provider()
        if config is None:
            if manual:
                self._notify_error("请先配置 API")
            return False
        config_snapshot = replace(config)
        compact_prompt = bool(self._compact_prompt_provider())
        knowledge_options = self._knowledge_options_snapshot()
        if knowledge_options is None:
            return False
        categories = tuple(
            CategoryCandidate(tid, name)
            for tid, name in self._form.recommendation_categories()
        )
        groups = tuple(self._form.recommendation_tag_groups())
        tag_candidates = tuple(
            TagGroupCandidate(index, group.name, group.tags)
            for index, group in enumerate(groups)
        )
        included_kinds = tuple(
            kind
            for kind, included in (
                (_CATEGORY, include_category),
                (_TAGS, include_tags),
            )
            if included
        )
        self._request_id += 1
        request_id = self._request_id
        context_id = self._context_id
        cancel_event = threading.Event()
        for kind in included_kinds:
            state = self._states[kind]
            state.previous_status = state.status
            state.status = _REQUESTING
            state.active_request_id = request_id
            state.cancel_event = cancel_event
            self._render(kind)

        def operation() -> object:
            return recommend_video_submission(
                config_snapshot,
                title=title,
                description=description,
                source_lang="",
                target_lang="",
                categories=categories,
                groups=tag_candidates,
                include_title=False,
                include_category=include_category,
                include_tags=include_tags,
                compact_prompt=compact_prompt,
                stop_checker=cancel_event.is_set,
                **knowledge_options,
            )

        def completed(result: object) -> None:
            if not all(
                self._result_is_current(kind, request_id, context_id)
                for kind in included_kinds
            ):
                return
            if not isinstance(result, VideoSubmissionRecommendation):
                self._combined_failed(request_id, context_id, included_kinds)
                return
            if include_category:
                self._category_completed(
                    request_id,
                    context_id,
                    categories,
                    CategoryRecommendation(result.tid),
                )
            if include_tags:
                self._tags_completed(
                    request_id,
                    context_id,
                    groups,
                    TagRecommendation(tuple(result.group_ids), tuple(result.tags)),
                )

        def failed(_error: object) -> None:
            self._combined_failed(request_id, context_id, included_kinds)

        def released() -> None:
            self._combined_released(request_id, included_kinds)

        self._launch_worker(operation, completed, failed, released)
        return True

    def _knowledge_options_snapshot(self) -> dict[str, object] | None:
        try:
            options = self._knowledge_options_provider()
            if not isinstance(options, Mapping):
                raise TypeError("knowledge options provider must return a mapping")
            snapshot = dict(options)
            for key in ("glossary", "proper_noun_manager"):
                if key in snapshot:
                    snapshot[key] = freeze_term_table(snapshot[key])
            return snapshot
        except Exception:
            self._notify_error("无法读取推荐所需的术语配置")
            return None

    def cancel_all(self) -> None:
        self._auto_timer.stop()
        for state in self._states.values():
            if state.cancel_event is not None:
                state.cancel_event.set()

    def cancel_pending_requests(self) -> None:
        """Cancel this submission's pending recommendations and retain candidates."""
        snapshot = self.snapshot_context()
        form_snapshot = snapshot.get("form")
        cached_states = snapshot.get("states")
        cached_signatures = snapshot.get("signatures")
        if not isinstance(form_snapshot, dict):
            form_snapshot = self._form.recommendation_snapshot()
        if not isinstance(cached_states, dict):
            cached_states = {}
        if not isinstance(cached_signatures, dict):
            cached_signatures = {}

        self._auto_timer.stop()
        self._context_id += 1
        current_signature = self._context_signature()
        state_keys = {_CATEGORY: "category_state", _TAGS: "tag_state"}
        for kind, state in self._states.items():
            state_key = state_keys[kind]
            active = bool(state.active_request_id)
            if active and state.cancel_event is not None:
                state.cancel_event.set()

            if active:
                status = cached_states.get(kind, _IDLE)
                signature = cached_signatures.get(kind)
                if status == _IDLE:
                    status = _CANCELLED
                    if signature is None:
                        signature = current_signature
                state.status = status
                state.previous_status = status
                self._completed_signatures[kind] = signature
                form_snapshot[state_key] = status
            elif state.status == _IDLE:
                status = cached_states.get(kind, _IDLE)
                signature = cached_signatures.get(kind)
                if status == _IDLE:
                    status = _CANCELLED
                    if signature is None:
                        signature = current_signature
                state.status = status
                self._completed_signatures[kind] = signature
                form_snapshot[state_key] = status
            else:
                # Completed states and their cache signatures belong to the
                # current draft and remain available after the preflight.
                form_snapshot[state_key] = state.status

        self._form.restore_recommendation_snapshot(form_snapshot)
        self._render_all()
        self.context_changed.emit()

    def _start_automatic_requests(self) -> None:
        if self._automatic_request_callback is not None:
            self._automatic_request_callback(0)
            return
        if not self._page_visible():
            return
        if self._combined_requests:
            self.request_combined(manual=False)
            return
        for kind in (_CATEGORY, _TAGS):
            state = self._states[kind]
            if self._automatic[kind] and state.status == _IDLE:
                self.request(kind, manual=False)

    def _content_changed(self) -> None:
        self.check_automatic(delay_ms=self.INPUT_DEBOUNCE_MS)
        self.context_changed.emit()

    def invalidate_content(self) -> None:
        """Recheck missing recommendations after a bulk form restore."""
        self._content_changed()

    def _category_catalog_changed(self) -> None:
        self.context_changed.emit()

    def _tag_groups_changed(self) -> None:
        self.context_changed.emit()

    def _category_completed(
        self,
        request_id: int,
        context_id: int,
        candidates: tuple[CategoryCandidate, ...],
        result: object,
    ) -> None:
        if not self._result_is_current(_CATEGORY, request_id, context_id):
            return
        state = self._states[_CATEGORY]
        if not isinstance(result, CategoryRecommendation):
            self._failed(_CATEGORY, request_id, context_id)
            return
        if self._candidate_manually_edited(_CATEGORY):
            state.status = _SUCCESS
            self._completed_signatures[_CATEGORY] = self._context_signature()
            self._render(_CATEGORY)
            self.context_changed.emit()
            return
        by_tid = {candidate.tid: candidate.display_name for candidate in candidates}
        if result.tid is None:
            self._form.set_category_recommendation(None)
            state.status = _EMPTY
        elif result.tid in by_tid:
            self._form.set_category_recommendation(result.tid, by_tid[result.tid])
            state.status = _SUCCESS
        else:
            self._failed(_CATEGORY, request_id, context_id)
            return
        self._completed_signatures[_CATEGORY] = self._context_signature()
        self._render(_CATEGORY)
        self.context_changed.emit()

    def _tags_completed(
        self,
        request_id: int,
        context_id: int,
        groups: tuple[TagGroup, ...],
        result: object,
    ) -> None:
        if not self._result_is_current(_TAGS, request_id, context_id):
            return
        state = self._states[_TAGS]
        if not isinstance(result, TagRecommendation):
            self._failed(_TAGS, request_id, context_id)
            return
        if self._candidate_manually_edited(_TAGS):
            state.status = _SUCCESS
            self._completed_signatures[_TAGS] = self._context_signature()
            self._render(_TAGS)
            self.context_changed.emit()
            return
        selected_groups = tuple(
            groups[group_id]
            for group_id in result.group_ids
            if 0 <= group_id < len(groups) and groups[group_id].tags
        )[:3]
        if not selected_groups and not result.tags:
            state.status = _EMPTY
        else:
            state.status = _SUCCESS
        self._form.set_tag_recommendations(
            selected_groups, result.tags[:MAX_TAG_COUNT]
        )
        self._completed_signatures[_TAGS] = self._context_signature()
        self._render(_TAGS)
        self.context_changed.emit()

    def _failed(self, kind: str, request_id: int, context_id: int) -> None:
        state = self._states[kind]
        if context_id != self._context_id or state.active_request_id != request_id:
            return
        if state.cancel_event is not None and state.cancel_event.is_set():
            return
        if state.previous_status in {_SUCCESS, _EMPTY, _EXPIRED}:
            state.status = state.previous_status
        else:
            state.status = _FAILED
            self._completed_signatures[kind] = self._context_signature()
        self._render(kind)
        self._notify_error("分区推荐失败" if kind == _CATEGORY else "标签推荐失败")
        self.context_changed.emit()

    def _combined_failed(
        self, request_id: int, context_id: int, included_kinds: tuple[str, ...]
    ) -> None:
        if context_id != self._context_id:
            return
        active_states = [
            self._states[kind]
            for kind in included_kinds
            if self._states[kind].active_request_id == request_id
        ]
        if len(active_states) != len(included_kinds):
            return
        if any(
            state.cancel_event is not None and state.cancel_event.is_set()
            for state in active_states
        ):
            return
        for kind, state in zip(included_kinds, active_states):
            if state.previous_status in {_SUCCESS, _EMPTY, _EXPIRED}:
                state.status = state.previous_status
            else:
                state.status = _FAILED
                self._completed_signatures[kind] = self._context_signature()
        self._render_all()
        self._notify_error("分区和标签推荐失败")
        self.context_changed.emit()

    def _combined_released(
        self, request_id: int, included_kinds: tuple[str, ...]
    ) -> None:
        released = False
        for kind in included_kinds:
            state = self._states[kind]
            if state.active_request_id != request_id:
                continue
            state.active_request_id = 0
            state.cancel_event = None
            released = True
        if released:
            self._render_all()
            # Evaluate automatic work only after every participating field has
            # released the common busy gate.
            self.check_automatic(delay_ms=0)

    def _released(self, kind: str, request_id: int) -> None:
        state = self._states[kind]
        if state.active_request_id == request_id:
            state.active_request_id = 0
            state.cancel_event = None
            self._render(kind)
            # A context change may have happened while this worker was winding
            # down.  Its initial auto-check was correctly blocked by the busy
            # gate; retry the scheduling decision once the gate is released.
            self.check_automatic(delay_ms=0)

    def _result_is_current(
        self,
        kind: str,
        request_id: int,
        context_id: int,
    ) -> bool:
        state = self._states[kind]
        return bool(
            state.active_request_id == request_id
            and context_id == self._context_id
            and state.cancel_event is not None
            and not state.cancel_event.is_set()
        )

    def _can_recommend(self) -> bool:
        title, _description = self._form.recommendation_text()
        return bool(title.strip()) and api_config_available(self._api_config_provider())

    def _external_request_state(self) -> Mapping[str, object]:
        try:
            state = self._external_request_state_provider()
        except Exception:
            return {}
        return state if isinstance(state, Mapping) else {}

    def _external_request_busy(self) -> bool:
        return bool(self._external_request_state().get("busy", False))

    def _render(self, kind: str) -> None:
        state = self._states[kind]
        external = self._external_request_state()
        external_kinds = external.get("included_kinds", ())
        if not isinstance(external_kinds, (set, frozenset, tuple, list)):
            external_kinds = ()
        externally_included = kind in external_kinds
        busy = (
            bool(state.active_request_id)
            or externally_included
            or bool(external.get("busy", False))
        )
        rendered_state = _REQUESTING if externally_included else state.status
        if kind == _CATEGORY:
            self._form.set_category_recommendation_state(
                rendered_state, busy=busy
            )
        else:
            self._form.set_tag_recommendation_state(
                rendered_state, busy=busy
            )

    def _render_all(self) -> None:
        self._render(_CATEGORY)
        self._render(_TAGS)


__all__ = ["BiliRecommendationController"]
