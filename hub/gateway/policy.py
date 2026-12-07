"""Policy engine: decisions are made here, outside the model.

Rules are read from config (policy-as-code, versioned in git). For production you
can move the same rules into OPA/Rego or Cedar without changing callers.
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Decision:
    allowed: bool
    reason: str
    obligations: list[str] = field(default_factory=list)


class PolicyEngine:
    def __init__(self, cfg: dict):
        self.cfg = cfg

    def use_case(self, uc_id: str) -> dict | None:
        return self.cfg["use_cases"].get(uc_id)

    def domain(self, uc: dict) -> dict:
        return self.cfg["domains"][uc["domain"]]

    def check_entitlement(self, claims: dict, uc: dict) -> Decision:
        if claims.get("uc") and claims["uc"] != uc["id"]:
            return Decision(False, f"token is bound to use case {claims['uc']}")
        if not set(claims.get("groups", [])) & set(self.domain(uc)["groups"]):
            return Decision(False, f"{claims.get('sub')} is not entitled to {uc['id']}")
        return Decision(True, "entitled")

    def allowed_models(self, uc: dict) -> list[str]:
        """Use-case preference order, filtered by data-residency rules."""
        allowed_hosting = self.cfg["data_classifications"][uc["data_classification"]]["allowed_hosting"]
        return [m for m in uc["models"] if self.cfg["models"][m]["hosting"] in allowed_hosting]

    def tool_meta(self, tool_id: str) -> dict | None:
        server, _, name = tool_id.partition(".")
        srv = self.cfg.get("mcp_servers", {}).get(server)
        if not srv or name not in srv["tools"]:
            return None
        return {**srv["tools"][name], "server": server, "name": name, "url": srv["url"]}

    def check_tool(self, claims: dict, uc: dict, tool_id: str) -> Decision:
        """User entitled AND tool in use-case allow-list AND tool in token scope."""
        ent = self.check_entitlement(claims, uc)
        if not ent.allowed:
            return ent
        meta = self.tool_meta(tool_id)
        if meta is None:
            return Decision(False, f"{tool_id} is not in the tool registry")
        if tool_id not in uc["tools"]:
            return Decision(False, f"{tool_id} is not allowed for use case {uc['id']}")
        if tool_id not in claims.get("scope", []):
            return Decision(False, f"token has no scope for {tool_id}")
        if meta["write"]:
            mode = uc["tier"]["write_tools"]
            if mode == "deny":
                return Decision(False, f"write tools are denied at risk tier {uc['risk_tier']}")
            if mode == "approval":
                return Decision(True, "write tool needs human approval", ["approval"])
            return Decision(True, "write allowed")
        return Decision(True, "allowed")

    def can_approve(self, claims: dict, uc: dict, requester: str) -> Decision:
        if claims.get("act"):
            return Decision(False, "approvals must come from a person, not an agent")
        if claims.get("sub") == requester:
            return Decision(False, "requester cannot approve their own action")
        if not set(claims.get("groups", [])) & set(self.domain(uc).get("approvers", [])):
            return Decision(False, "not in the domain's approver group")
        return Decision(True, "approver")
