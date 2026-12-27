"""Google AI Studio Build Mode Bridge API & Orchestrator (stdlib-only)."""

from __future__ import annotations

__all__ = [
    "AistudioBridgeClient",
    "AistudioBridgeServer",
    "BridgeOrchestrator",
    "BridgeStore",
]


def __getattr__(name: str):
    if name == "AistudioBridgeClient":
        from aistudio_bridge.client import AistudioBridgeClient

        return AistudioBridgeClient
    if name == "AistudioBridgeServer":
        from aistudio_bridge.server import AistudioBridgeServer

        return AistudioBridgeServer
    if name == "BridgeOrchestrator":
        from aistudio_bridge.orchestrator import BridgeOrchestrator

        return BridgeOrchestrator
    if name == "BridgeStore":
        from aistudio_bridge.store import BridgeStore

        return BridgeStore
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
