"""SalesPilot registration. Called once by Hermes. Does not touch the network or credentials."""

from __future__ import annotations

from pathlib import Path

from . import commands, mission, plugin_settings, schemas, tools

_HANDLERS = {
    "salespilot_onboard_business": tools.onboard_business,
    "salespilot_import_customers": tools.import_customers,
    "salespilot_qualify_lead": tools.qualify_lead,
    "salespilot_research_opportunity": tools.research_opportunity,
    "salespilot_draft_outreach": tools.draft_outreach,
    "salespilot_plan_followups": tools.plan_followups,
    "salespilot_report": tools.report,
    "salespilot_request_approval": tools.request_approval,
    "salespilot_configure_mail": commands.configure_mail,
    "salespilot_mission": mission.mission,
    "salespilot_pipeline": tools.pipeline_action,
    "salespilot_prepare_batch": commands.prepare_batch,
}


def register(ctx) -> None:
    tools.bind(ctx)
    commands.bind(ctx)
    plugin_settings.bind(ctx)
    for schema in schemas.TOOLS:
        ctx.register_tool(
            name=schema["name"],
            toolset="salespilot",
            schema=schema,
            handler=_HANDLERS[schema["name"]],
        )
    ctx.register_command(
        "salespilot-send",
        commands.slash_send,
        description="Send one reviewed email draft. Open Preview email in SalesPilot first; Hermes asks before SMTP.",
        args_hint="<draft_id> <revision>",
    )
    ctx.register_command(
        "salespilot-send-batch",
        commands.slash_send_batch,
        description="Send one prepared batch after a single attended Hermes confirmation.",
        args_hint="<business_id> <batch_nonce> <revision> <draft_ids_csv>",
    )
    skill = Path(__file__).resolve().parent / "skills" / "salespilot" / "SKILL.md"
    ctx.register_skill("salespilot", skill)
