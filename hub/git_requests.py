"""Translate JSON fields shared by the HTTP and MCP Git operations."""
from __future__ import annotations

from . import board, core


def commit(project: dict, request: dict) -> dict:
    if "expectedHead" in request and request["expectedHead"] is None:
        raise core.HubError("expectedHead 需要完整提交 SHA。", code="invalid_expected_head")
    return board.commit(project, request.get("branch", ""), request["message"], request.get("files"),
                        request.get("base"), request.get("author"), goal=request.get("goal"),
                        expected_head=request.get("expectedHead"), if_changed=request.get("ifChanged", False),
                        request_id=request.get("requestId"))


def recovery_guards(request: dict) -> dict:
    """An omitted guard is optional. An explicit null must never disable a receipt check."""
    if "expectedSha" in request and request["expectedSha"] is None:
        raise core.HubError("expectedSha 为空，请核对回执中的完整 SHA。", code="invalid_expected_sha")
    if "expectedDestination" in request and request["expectedDestination"] is None:
        raise core.HubError("expectedDestination 为空，请核对回执中的目标指纹。", code="invalid_expected_destination")
    return {"expected_sha": request.get("expectedSha"), "expected_destination": request.get("expectedDestination")}
