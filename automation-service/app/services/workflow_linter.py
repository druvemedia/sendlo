"""Non-blocking "best practice" warnings for a workflow — distinct from
`workflow_validation.py`'s hard errors. A workflow with lint warnings can
still be published; these only flag patterns worth a second look, the same
distinction CI tools like Terraform/Kubernetes draw between a plan error
and a best-practice lint warning.

Deliberately only covers the concrete patterns actually observed as worth
flagging so far — not an attempt at an exhaustive style-checker. New rules
get added the same way a new `StepType` does: one at a time, as a real
workflow shape shows the need.
"""

from sendlo_shared.enums import StepType

# Not from any Meta documentation — a judgment call on "long enough that a
# fan may have lost context by the time it resumes", not a platform limit.
LONG_WAIT_TIMEOUT_HOURS = 72


def _warning(step_order: int | None, message: str) -> dict:
    return {"step": step_order, "message": message}


def lint_steps(steps: list[dict]) -> list[dict]:
    active_steps = [step for step in steps if step.get("is_active", True)]
    if not active_steps:
        return []

    warnings: list[dict] = []
    step_types = [StepType(step["step_type"]) for step in active_steps]

    if step_types[-1] == StepType.WAIT_FOR_MESSAGE:
        warnings.append(
            _warning(
                active_steps[-1]["step_order"],
                "Workflow ends on WAIT_FOR_MESSAGE — if it resumes (or times out), nothing further happens.",
            )
        )

    for previous, current in zip(active_steps, active_steps[1:]):
        if StepType(previous["step_type"]) == StepType.SEND_DM and StepType(current["step_type"]) == StepType.SEND_DM:
            warnings.append(
                _warning(current["step_order"], "Two consecutive SEND_DM steps — consider merging them into one message.")
            )

    seen_send_dm = False
    seen_wait = False
    for step, step_type in zip(active_steps, step_types):
        if step_type == StepType.SEND_DM:
            seen_send_dm = True
        elif step_type == StepType.PUBLIC_REPLY and seen_send_dm:
            warnings.append(
                _warning(
                    step["step_order"],
                    "PUBLIC_REPLY runs after a SEND_DM step — the public reply will post after the DM has already been sent.",
                )
            )

        if step_type == StepType.WAIT_FOR_MESSAGE:
            seen_wait = True
            timeout_hours = step.get("config", {}).get("timeout_hours")
            if timeout_hours is not None and timeout_hours > LONG_WAIT_TIMEOUT_HOURS:
                warnings.append(
                    _warning(
                        step["step_order"],
                        f"WAIT_FOR_MESSAGE timeout is {timeout_hours}h — fans may lose context by the time it resumes.",
                    )
                )
        elif step_type == StepType.HIDE_COMMENT and seen_wait:
            warnings.append(
                _warning(
                    step["step_order"],
                    "HIDE_COMMENT runs after WAIT_FOR_MESSAGE — the comment stays visible for as long as the wait takes.",
                )
            )

    return warnings
