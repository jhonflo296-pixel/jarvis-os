from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from typing import Any

from jarvis.core.contracts import (
    ApprovalGrant,
    ApprovalRequest,
    RiskLevel,
    canonical_params_sha256,
)


class ApprovalManager:
    """Manages R1/R2 human approvals bound strictly to task_id, tool, params hash, TTL & single-use."""

    def __init__(self, ttl_seconds: int = 180) -> None:
        self.ttl_seconds = ttl_seconds
        self._lock = threading.Lock()
        self._requests: dict[str, ApprovalRequest] = {}
        self._grants: dict[str, ApprovalGrant] = {}

    def create_request(
        self,
        *,
        task_id: str,
        step_id: str,
        tool_name: str,
        risk_level: RiskLevel,
        arguments: dict[str, Any],
        reason: str,
    ) -> ApprovalRequest:
        now = datetime.now(timezone.utc)
        req = ApprovalRequest(
            task_id=task_id,
            step_id=step_id,
            tool_name=tool_name,
            risk_level=risk_level,
            arguments_preview=dict(arguments),
            params_sha256=canonical_params_sha256(arguments),
            reason=reason,
            created_at=now,
            expires_at=now + timedelta(seconds=self.ttl_seconds),
            status="pending",
        )
        with self._lock:
            self._requests[req.approval_id] = req
        return req

    def list_pending(self) -> list[ApprovalRequest]:
        now = datetime.now(timezone.utc)
        with self._lock:
            out: list[ApprovalRequest] = []
            for req in self._requests.values():
                if req.status == "pending":
                    if now > req.expires_at:
                        req.status = "expired"
                    else:
                        out.append(req)
            return out

    def decide(self, approval_id: str, approve: bool, actor: str = "user") -> ApprovalGrant | None:
        now = datetime.now(timezone.utc)
        with self._lock:
            req = self._requests.get(approval_id)
            if not req or req.status != "pending":
                return None
            if now > req.expires_at:
                req.status = "expired"
                return None
            if not approve:
                req.status = "rejected"
                return None
            req.status = "approved"
            grant = ApprovalGrant(
                approval_id=req.approval_id,
                task_id=req.task_id,
                tool_name=req.tool_name,
                params_sha256=req.params_sha256,
                granted_by=actor,
                granted_at=now,
                expires_at=req.expires_at,
                used=False,
            )
            self._grants[grant.approval_id] = grant
            return grant

    def get_grant(self, approval_id: str | None) -> ApprovalGrant | None:
        if not approval_id:
            return None
        with self._lock:
            return self._grants.get(approval_id)

    def consume_grant(self, approval_id: str) -> bool:
        with self._lock:
            grant = self._grants.get(approval_id)
            if not grant or grant.used or datetime.now(timezone.utc) > grant.expires_at:
                return False
            grant.used = True
            return True
