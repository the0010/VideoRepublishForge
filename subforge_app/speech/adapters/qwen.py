"""Adapters for the pinned Qwen3-ASR and Qwen3-ForcedAligner interfaces.

The third-party packages are imported only when an adapter is used inside an
isolated inference stage.  No Whisper options or implicit resource fallback is
translated into these calls.
"""

from __future__ import annotations

import importlib
import math
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..contracts import AlignmentUnit, SpeechError
from ..settings import qwen_inference_options


QWEN_RUNTIME_PROFILE = "qwen-transformers-4.57.6"
QWEN_ALIGN_LANGUAGES = frozenset(
    {
        "Chinese",
        "Cantonese",
        "English",
        "German",
        "Spanish",
        "French",
        "Italian",
        "Portuguese",
        "Russian",
        "Korean",
        "Japanese",
    }
)


@dataclass(frozen=True)
class QwenTranscription:
    text: str
    language: str | None
    units: tuple[AlignmentUnit, ...] = ()


@dataclass(frozen=True)
class QwenGeneration:
    """A failed row deliberately has no decoded transcript."""

    text: str | None
    language: str | None
    complete: bool
    generated_tokens: int
    budget: int


def generation_evidence(rows, budget: int, eos_ids=(151645, 151643)) -> tuple[tuple[bool, int], ...]:
    """Inspect generated tokens only; prompts and batch padding are not EOS."""
    result = []
    for row in rows:
        end = next((index + 1 for index, token in enumerate(row) if token in eos_ids), None)
        result.append((end is not None, end if end is not None else min(len(row), budget)))
    return tuple(result)


def _torch(torch_module: Any | None = None) -> Any:
    return torch_module if torch_module is not None else importlib.import_module("torch")


def _qwen(qwen_module: Any | None = None) -> Any:
    return qwen_module if qwen_module is not None else importlib.import_module("qwen_asr")


def preflight_cuda_bfloat16(torch_module: Any | None = None) -> Any:
    """Require the selected default profile's CUDA and bfloat16 capability."""

    torch = _torch(torch_module)
    cuda = getattr(torch, "cuda", None)
    if cuda is None or not callable(getattr(cuda, "is_available", None)) or not cuda.is_available():
        raise SpeechError(
            "gpu_profile_unavailable",
            "The selected speech runtime requires a working CUDA GPU profile.",
        )
    supported = getattr(cuda, "is_bf16_supported", None)
    if not callable(supported) or not supported():
        raise SpeechError(
            "gpu_profile_unavailable",
            "The selected GPU does not support the required bfloat16 profile.",
        )
    return torch


def _finite_time(value: Any, name: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"Qwen returned an invalid {name} timestamp")
    try:
        result = float(value)
    except (TypeError, ValueError) as error:
        raise ValueError(f"Qwen returned an invalid {name} timestamp") from error
    if not math.isfinite(result):
        raise ValueError(f"Qwen returned an invalid {name} timestamp")
    return result


def _as_items(result: Any) -> tuple[Any, ...]:
    if isinstance(result, BaseException):
        raise SpeechError("inference_failed", "Qwen returned an exception instead of a result.")
    items = getattr(result, "items", None)
    if items is not None:
        result = items
    try:
        return tuple(result)
    except TypeError as error:
        raise ValueError("Qwen returned an invalid alignment result") from error


def _alignment_units(result: Any) -> tuple[AlignmentUnit, ...]:
    units: list[AlignmentUnit] = []
    for item in _as_items(result):
        text = getattr(item, "text", None)
        start = getattr(item, "start_time", None)
        end = getattr(item, "end_time", None)
        if not isinstance(text, str):
            raise ValueError("Qwen returned an alignment item without text")
        units.append(AlignmentUnit(text, _finite_time(start, "start"), _finite_time(end, "end")))
    return tuple(units)


class QwenASRAdapter:
    """Call only the official Qwen3ASRModel API with its defaults intact."""

    def __init__(
        self,
        model_directory: str | Path,
        *,
        aligner_directory: str | Path | None = None,
        inference_options: Any = None,
        torch_module: Any | None = None,
        qwen_module: Any | None = None,
    ) -> None:
        self.model_directory = Path(model_directory)
        self.aligner_directory = (
            Path(aligner_directory) if aligner_directory is not None else None
        )
        torch = preflight_cuda_bfloat16(torch_module)
        self.torch = torch
        qwen = _qwen(qwen_module)
        kwargs: dict[str, Any] = {
            "dtype": torch.bfloat16,
            "device_map": "cuda:0",
            **qwen_inference_options(inference_options if inference_options is not None else {}),
        }
        if self.aligner_directory is not None:
            kwargs["forced_aligner"] = str(self.aligner_directory)
            kwargs["forced_aligner_kwargs"] = {
                "dtype": torch.bfloat16,
                "device_map": "cuda:0",
            }
        self.model = qwen.Qwen3ASRModel.from_pretrained(
            str(self.model_directory), **kwargs
        )

    def transcribe_batch(self, audios: list[Any], *, context: str = "", language: str | None = None) -> tuple[QwenGeneration, ...]:
        """Pinned Transformers bridge, with row evidence before any decoding.

        Application windows are <=30 s, already mono/16 kHz. Reuse the official
        prompt, processor, generator and parser without its long-window merge,
        which discards row completion information. No installed package changes.
        """
        utilities = importlib.import_module("qwen_asr.inference.utils")
        if language is not None:
            utilities.validate_language(language)
        if any(rate != 16000 or len(samples) > 30 * rate or not len(samples) for samples, rate in audios):
            raise ValueError("Qwen batch requires nonempty application windows of at most 30 seconds")
        prompts = [self.model._build_text_prompt(context=context, force_language=language) for _ in audios]
        with self.torch.inference_mode():
            inputs = self.model.processor(text=prompts, audio=[samples for samples, _ in audios],
                                          return_tensors="pt", padding=True)
            inputs = inputs.to(self.model.model.device).to(self.model.model.dtype)
            budget = self.model.max_new_tokens
            output = self.model.model.generate(**inputs, max_new_tokens=budget)
            generated = output.sequences[:, inputs["input_ids"].shape[1]:]
            rows = generated.tolist()
            if len(rows) != len(audios):
                raise ValueError("Qwen returned an unexpected number of generation rows")
            evidence = generation_evidence(rows, budget)
            indexes = [index for index, (complete, _) in enumerate(evidence) if complete]
            # Never decode, align, cache or export an incomplete row.
            decoded = self.model.processor.batch_decode(
                generated[indexes], skip_special_tokens=True, clean_up_tokenization_spaces=False,
            ) if indexes else []
        if len(decoded) != len(indexes):
            raise ValueError("Qwen returned an unexpected number of decoded rows")
        completed = dict(zip(indexes, decoded))
        results = []
        for index, (complete, token_count) in enumerate(evidence):
            lang, text = utilities.parse_asr_output(completed[index], user_language=language) if complete else (None, None)
            results.append(QwenGeneration(text, lang, complete, token_count, budget))
        return tuple(results)

    @contextmanager
    def _reject_truncated_generation(self):
        """Inspect completion before the official wrapper decodes or aligns it.

        The pinned Transformers wrapper drops generation metadata and treats a
        partial language header as transcript text. Keep its defaults and chunk
        handling, but reject any batch row that exhausted its budget without EOS.
        """
        generator = getattr(self.model, "model", None)
        generate = getattr(generator, "generate", None)
        if not callable(generate):
            yield
            return
        missing = object()
        previous = vars(generator).get("generate", missing)

        def checked_generate(*args, **kwargs):
            output = generate(*args, **kwargs)
            input_ids = kwargs.get("input_ids", args[0] if args else None)
            budget = kwargs.get("max_new_tokens", self.model.max_new_tokens)
            # These are the defaults of the pinned Qwen model.generate API,
            # which overrides generation_config's EOS setting itself.
            eos = kwargs.get("eos_token_id", (151645, 151643))
            eos_ids = {eos} if isinstance(eos, int) else set(eos)
            generated = output.sequences[:, input_ids.shape[1]:]
            if generated.shape[1] >= budget and any(
                not eos_ids.intersection(row) for row in generated.tolist()
            ):
                raise SpeechError(
                    "asr_output_truncated",
                    f"Qwen ASR 达到每段最大生成 token 上限（{budget}），识别结果已截断。"
                    "请在 Qwen ASR 设置中调高“最大生成 token”（如 4096），然后重新转录。",
                )
            return output

        generator.generate = checked_generate
        try:
            yield
        finally:
            if previous is missing:
                del generator.generate
            else:
                generator.generate = previous

    def transcribe(
        self,
        audio: Any,
        *,
        context: str = "",
        language: str | None = None,
        timed: bool = False,
    ) -> QwenTranscription:
        if timed and self.aligner_directory is None:
            raise SpeechError(
                "aligner_required", "Qwen timestamps require the selected Qwen aligner."
            )
        arguments: dict[str, Any] = {
            "audio": audio,
            "context": context,
            "language": language,
        }
        if timed:
            arguments["return_time_stamps"] = True
        with self._reject_truncated_generation():
            results = self.model.transcribe(**arguments)
        if isinstance(results, BaseException):
            raise SpeechError("inference_failed", "Qwen returned an exception instead of a result.")
        try:
            values = tuple(results)
        except TypeError as error:
            raise ValueError("Qwen returned an invalid transcription result") from error
        if len(values) != 1:
            raise ValueError("Qwen returned an unexpected number of transcription results")
        result = values[0]
        text = getattr(result, "text", None)
        language_value = getattr(result, "language", None)
        if not isinstance(text, str):
            raise ValueError("Qwen returned a transcription without text")
        if language_value is not None and not isinstance(language_value, str):
            raise ValueError("Qwen returned an invalid language value")
        units = ()
        if timed:
            raw_units = getattr(result, "time_stamps", None)
            if raw_units is not None:
                units = _alignment_units(raw_units)
        return QwenTranscription(text=text, language=language_value, units=units)


class QwenForcedAlignerAdapter:
    """Call the official standalone aligner with a required explicit language."""

    def __init__(
        self,
        model_directory: str | Path,
        *,
        torch_module: Any | None = None,
        qwen_module: Any | None = None,
    ) -> None:
        torch = preflight_cuda_bfloat16(torch_module)
        qwen = _qwen(qwen_module)
        self.aligner = qwen.Qwen3ForcedAligner.from_pretrained(
            str(Path(model_directory)),
            dtype=torch.bfloat16,
            device_map="cuda:0",
        )

    def align(self, audio: Any, text: str, language: str) -> tuple[AlignmentUnit, ...]:
        if not isinstance(language, str) or language not in QWEN_ALIGN_LANGUAGES:
            raise SpeechError(
                "unsupported_language",
                "Choose a supported language before using the Qwen forced aligner.",
            )
        result = self.aligner.align(audio=audio, text=text, language=language)
        if isinstance(result, BaseException):
            raise SpeechError("alignment_failed", "Qwen returned an exception instead of aligned units.")
        values = tuple(result)
        if len(values) != 1:
            raise ValueError("Qwen returned an unexpected number of alignment results")
        return _alignment_units(values[0])
