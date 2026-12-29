import argparse
import json
from pathlib import Path

from approvals.store import ApprovalStore
from orchestrator.graph import GovernedOrchestrator, Stage


def build_default_pipeline(
    mode: str,
    approval_store: ApprovalStore | None = None,
    auto_approve: bool = False,
    interactive: bool = False,
) -> GovernedOrchestrator:
    store = approval_store or ApprovalStore()

    def requirements(ctx: dict) -> dict:
        if ctx.get("ambiguous"):
            return {
                "normalized_req": "Clarified via HITL: create URL shortener with TTL & stats",
                "needs_replan": True,
            }
        return {"normalized_req": ctx.get("requirement", "URL shortener service")}

    def design(ctx: dict) -> dict:
        return {"architecture": "FastAPI + idempotent alias store + governed DAG"}

    def implement(ctx: dict) -> dict:
        return {"artifact": "service/main.py"}

    def verify(ctx: dict) -> dict:
        return {"tests": "passed"}

    def release(ctx: dict) -> dict:
        return {"release_status": "ready"}

    def approval_fn(stage_name: str, ctx: dict) -> bool:
        if auto_approve:
            store.record(stage_name, "CLI --approve flag", True)
            return True
        if interactive:
            answer = (
                input(
                    f"Approve stage '{stage_name}' for scenario '{ctx.get('scenario')}'? [y/N]: "
                )
                .strip()
                .lower()
            )
            approved = answer in {"y", "yes"}
            store.record(stage_name, "Interactive CLI prompt", approved)
            return approved
        store.record(stage_name, "No approval provided (default halt)", False)
        return False

    stages = [
        Stage("requirements", [], requirements),
        Stage("design", ["requirements"], design),
        Stage("implement", ["design"], implement),
        Stage("verify", ["implement"], verify),
        Stage("release", ["verify"], release, requires_approval=(mode == "brownfield")),
    ]
    return GovernedOrchestrator(stages=stages, approval_fn=approval_fn)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--scenario",
        choices=["greenfield", "brownfield", "ambiguous"],
        default="greenfield",
    )
    parser.add_argument(
        "--approve", action="store_true", help="Auto-approve HITL gates"
    )
    parser.add_argument(
        "--interactive", action="store_true", help="Prompt in terminal for HITL gates"
    )
    args = parser.parse_args()

    fixture_path = Path("fixtures/scenarios") / f"{args.scenario}.json"
    payload = json.loads(fixture_path.read_text(encoding="utf-8"))
    store = ApprovalStore()
    orch = build_default_pipeline(
        mode=args.scenario,
        approval_store=store,
        auto_approve=args.approve,
        interactive=args.interactive,
    )
    result = orch.run(payload)
    result["approvals"] = [r.__dict__ for r in store.records]
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
