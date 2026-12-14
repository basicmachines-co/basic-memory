---
title: bm-recent(3)
type: manpage
section: 3
name: bm-recent
summary: show what changed lately in a project
generated: registry
tool: bm_recent
verified: 1.0.0 mcp
---

# bm-recent(3)

## NAME

**bm-recent** — show what changed lately in a project

## SYNOPSIS

```
bm_recent(project, since="7d", items=None, page=1, page_size=10,
          output_format="text")
```

## DESCRIPTION

Lists the notes, observations or relations (`items`) of `project` that changed
within `since`, newest first, paged. JSON output carries `results`, `page`,
`page_size` and `has_more`. A project that was never indexed returns no rows plus
`guidance` that says how to index it, so a miss is not mistaken for an empty
project.

The shell spelling is `bm tool recent`.

## PARAMETERS

- **project** (string, required) — Required project name, 'workspace/project', or project external id. Discover projects with bm_project_list(). When you supply project, give the path within that project. Do not prepend the project name or ID. A leading folder is always a folder, even when it matches a project: with project='main', path='docs/note.md' is the folder docs, while path='main/docs/note.md' is a nested folder named main. A name, 'workspace/project' and a UUID all follow this one rule. A server started with --project and --strict-project refuses a value that is not provably that project: pass the pinned name or external id. To use another project, start the server pinned to it (`bm mcp --project <that project>`) or without `--project`.
- **since** (string, optional, default: "7d") — How far back to look: '7d', '24h', '2 days ago', 'last week', or a date. Windows shorter than one day are widened to one day.
- **items** (array | null, optional, default: None) — What to return: notes, observations, relations, or a mix. Default: notes.
- **page** (integer, optional, default: 1) — Page number, counted from 1. A result that has more names the call that fetches the next page.
- **page_size** (integer, optional, default: 10) — Results per page. A result that has more names the next call.
- **output_format** (string, optional, default: "text") — `text` renders the result to read; `json` returns the same result as structured content, in the shape this tool's description gives. A refusal is an error in both formats, and an image or document comes back as the file itself, not as structured content. The default differs per tool.

## EXAMPLES

```
bm_recent(since="1d", project="demo")
# → ## Recent Activity: demo (1d)
#   **📄 Recent Notes & Documents (1):**
#     • launch-plan (plans) [id: 686e696d…]
```

## SEE ALSO

- see_also [[bm-search(3)]]
- see_also [[bm-context(3)]]
- see_also [[bm-project-list(3)]]
