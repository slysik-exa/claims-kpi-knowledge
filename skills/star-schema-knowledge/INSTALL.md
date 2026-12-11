# Star Schema Knowledge: how to use this skill

It teaches an LLM to design and build an ACORD-aligned star schema (facts, dimensions, measures, metric view) from
canonical silver tables, using only governed YAML knowledge. Start with `SKILL.md`.

New to it? Follow [RUNBOOK.md](RUNBOOK.md): step by step, with a check after each step.

## Claude (claude.ai or the Claude desktop app)

Settings > Capabilities > Skills > upload this zip as it is. Then ask, for example:
"Using the star schema knowledge skill, plan the claims star from silver.dbo.claim."

## Claude Code

Unzip so the folder sits at `~/.claude/skills/star-schema-knowledge/` (for you) or
`<project>/.claude/skills/star-schema-knowledge/` (for one project). It loads when a request matches its
description, or call it with `/star-schema-knowledge`.

## Any other LLM (GPT, Sonnet or Haiku through Foundry or an API)

Use `SKILL.md` as the system prompt. Give the model the files in `references/` when it asks for them (or append
them), and give it the knowledge: access to the `claims-star-knowledge` search index, or the files in
`assets/knowledge/`.

## As a Foundry agent behind your own app

Follow [FOUNDRY-AGENT.md](FOUNDRY-AGENT.md): it turns SKILL.md into a Microsoft Foundry agent with six tools that
run in your backend ([foundry/star_agent.py](foundry/star_agent.py)), and adds an approval step in your front end
before anything is built.

## The knowledge

- `assets/knowledge/`: a read-only snapshot of the claims YAML (see `SNAPSHOT.md` for its date and status).
- Live source: the claims-kpi-knowledge GitHub repo (ask the owner for access) and its two Azure AI Search indexes.
- To author knowledge for a new subject area: `assets/templates/` and the "Authoring the knowledge" section of
  `SKILL.md`.

## What it will not do

It designs and drafts. It does not create anything in a warehouse until a person approves the plan, it never writes
to canonical silver, and it never marks knowledge approved: people do that through pull requests.
