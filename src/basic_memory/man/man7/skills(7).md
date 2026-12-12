---
title: skills(7)
type: manpage
section: 7
name: skills
summary: Basic Memory skills over MCP - the bundled memory-* skills, and serving your own notes as skills with bm project skills
generated: hand
---

# skills(7)

## NAME

**skills**: the skills a Basic Memory MCP server serves, and how to serve your own notes as skills

## DESCRIPTION

A skill is a `SKILL.md` file of instructions an assistant loads when a task
calls for it. The Basic Memory MCP server serves skills as resources, and
supports the MCP skills extension (SEP-2640), so a client that supports it can
list and load them.

There are two kinds:

- **Bundled skills** ship with Basic Memory, such as `memory-notes`,
  `memory-capture` and `memory-start`. Each is served as
  `skill://<name>/SKILL.md`, with its reference files beside it. They are always
  on.
- **Note skills** are notes in your own projects. They are off until you turn
  them on for a project.

## NOTE SKILLS

A note becomes a skill when its frontmatter has `type: skill` and the Agent
Skills `name` and `description` fields:

```
---
title: Weekly Review
type: skill
name: weekly-review
description: Run a weekly review of open tasks and decisions in this project.
---

# Weekly Review

1. Search for notes tagged #task updated this week.
2. Summarize the decisions.
```

Turn note skills on for one project in a shell:

```
bm project skills research
```

The project's skill notes are then served as
`skill://<project>/<name>/SKILL.md`, for example
`skill://research/weekly-review/SKILL.md`. The note's markdown is the skill,
byte for byte. Edits show up on the next request. Clients that cache the skill
list need a restart to see a new skill.

Turn them off again with:

```
bm project skills research --off
```

## WHY IT IS OFF BY DEFAULT

Any agent that can write a note in a project can write a skill note, and other
agents follow skills as instructions. Serving a project's notes as skills is
the user's decision, not the note author's. Turn it on only for projects whose
notes you trust as instructions.

## GOTCHAS

- A note with `type: skill` but no `name` or `description`, or with frontmatter
  that does not parse, is not served. The server logs the reason.
- Two notes in one project that declare the same `name` are both left out until
  one is renamed.
- Skills from different projects never collide: the project is part of the URI.
  A client looking for a skill by purpose matches on its `name`.
- A server pinned to one project (`bm mcp --project`) serves only that project's
  skills, and only if it is turned on.

## SEE ALSO

- see_also [[setup(7)]]
- see_also [[bm-write(3)]]
