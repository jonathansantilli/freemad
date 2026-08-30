from __future__ import annotations

import json

from freemad.tasks.models import TaskRequest


def build_task_prompt(request: TaskRequest) -> str:
    payload = json.dumps(request.to_prompt_dict(), indent=2, sort_keys=True)
    ownership = ""
    if request.runtime_owner_id:
        ownership = (
            "Runtime ownership:\n"
            "- FREEMAD_EVOLVE_RUN_ID and COMPOSE_PROJECT_NAME are exported.\n"
            "- Every Docker container or image you create directly must include "
            "exactly "
            f"--label com.freemad.evolve.run={request.runtime_owner_id}; use it with "
            "docker run, docker create, and docker build.\n"
            "- Do not bypass ownership by invoking Docker through an absolute path.\n\n"
        )
    return (
        "You are an autonomous FREE-MAD task agent.\n"
        "Return exactly one JSON object and no surrounding prose.\n"
        "Required keys:\n"
        "- agent_id: string\n"
        "- role: string\n"
        "- stage: string\n"
        "- content: string\n"
        "Optional keys:\n"
        "- review_decision: approve|revise|reject\n"
        "- findings: [string]\n"
        "- commands: [string] for FREE-MAD to execute after your response. "
        "Do not include commands you already ran.\n"
        "- artifact_ids: [string]\n"
        "- work_items: [{work_item_id,task_id,title,description,status,...}]\n\n"
        "- sources: [{title,url,summary}]\n\n"
        + ownership
        + "Task request JSON:\n"
        + payload
    )
