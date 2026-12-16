---
title: bm-project-list(3)
type: manpage
section: 3
name: bm-project-list
summary: list the projects you can reach, grouped by workspace
generated: registry
tool: bm_project_list
verified: 1.0.0 mcp
---

# bm-project-list(3)

## NAME

**bm-project-list** — list the projects you can reach, grouped by workspace

## SYNOPSIS

```
bm_project_list(output_format="text")
```

## DESCRIPTION

Lists every project this server can address. Local projects come first; with
Basic Memory Cloud credentials, cloud projects follow, grouped by workspace. Each
row carries the project's name, its qualified `workspace/project` name and its
external id, any of which can be passed as `project` to the other tools.

JSON output has `projects`, `default_project` and `constrained_project`. A server
started for one project (`BASIC_MEMORY_MCP_PROJECT`) lists only that project.
`default_project` is the default you configured locally, and it is null when you
have not set one: no project is chosen for you.

The shell counterpart is `bm project list`.

## PARAMETERS

- **output_format** (string, optional, default: "text") — `text` renders the result to read; `json` returns the same result as structured content, in the shape this tool's description gives. A refusal is an error in both formats, and an image or document comes back as the file itself, not as structured content. The default differs per tool.

## EXAMPLES

```
bm_project_list()
# → Available projects:
#   - demo (local) [b2a21302…]
#   - main (local) [9b4d5944…]
```

## GOTCHAS

- A server started with `bm mcp --project` lists only that project, and JSON
  output names it as `constrained_project`.
- `--strict-project` changes what the other tools do, not this one: a call that
  names a project other than the pin is refused instead of being applied
  silently. Pass the pinned name; the default listing prints the name alone, so
  use `output_format='json'` for the pin's external id. To work in another
  project, start the server pinned to it, or without `--project`.

## SEE ALSO

- see_also [[bm-project-create(3)]]
- see_also [[bm-recent(3)]]
- see_also [[bm-project-delete(3)]]
