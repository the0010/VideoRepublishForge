"""Lazy adapters for the frozen local speech inference APIs."""

from __future__ import annotations

__all__ = ["QwenASRAdapter", "QwenForcedAlignerAdapter"]


def __getattr__(name: str):
    if name in {"QwenASRAdapter", "QwenForcedAlignerAdapter"}:
        from .qwen import QwenASRAdapter, QwenForcedAlignerAdapter

        return {
            "QwenASRAdapter": QwenASRAdapter,
            "QwenForcedAlignerAdapter": QwenForcedAlignerAdapter,
        }[name]
    raise AttributeError(name)
