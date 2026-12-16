---
title: bm-list(3)
type: manpage
section: 3
name: bm-list
summary: 'list one folder: its subfolders, then its files'
generated: registry
tool: bm_list
verified: 0.24.1 mcp
---

# bm-list(3)

## NAME

**bm-list** — list one folder: its subfolders, then its files

## SYNOPSIS

```
bm_list(project, path="/", glob=None, sort=None, page=1, page_size=10,
        output_format="text")
```

## DESCRIPTION

Lists one level of a folder: subfolders first, then files with their title,
date and id. `project` is required, including when `path="/"` lists its root.
Discover available projects with `bm_project_list`. When you supply `project`,
give the path within that project; do not prepend the project name or ID. A
leading folder is always a folder, even when it matches a project, and returned
paths are relative to the project.

Filter files with `glob` and order them with `sort`. Results are paged; the text
output ends with the call for the next page. For a recursive search by name or
frontmatter, use bm_find.

The shell counterpart is ls(1).

## PARAMETERS

- **project** (string, required) — Required project name, 'workspace/project', or project external id. Discover projects with bm_project_list(). When you supply project, give the path within that project. Do not prepend the project name or ID. A leading folder is always a folder, even when it matches a project: with project='main', path='docs/note.md' is the folder docs, while path='main/docs/note.md' is a nested folder named main. A name, 'workspace/project' and a UUID all follow this one rule. A server started with --project and --strict-project refuses a value that is not provably that project: pass the pinned name or external id. To use another project, start the server pinned to it (`bm mcp --project <that project>`) or without `--project`.
- **path** (string, optional, default: "/") — A directory in the project, e.g. 'specs' or 'specs/active'. '/' is the project root. A leading folder is always a folder, even when it matches a project name.
- **glob** (string | null, optional, default: None) — File-name glob, e.g. '*.md' or '*meeting*'.
- **sort** (string | null, optional, default: None) — File order. Folders always come first.
- **page** (integer, optional, default: 1) — Page number, counted from 1. A result that has more names the call that fetches the next page.
- **page_size** (integer, optional, default: 10) — Results per page. A result that has more names the next call.
- **output_format** (string, optional, default: "text") — `text` renders the result to read; `json` returns the same result as structured content, in the shape this tool's description gives. A refusal is an error in both formats, and an image or document comes back as the file itself, not as structured content. The default differs per tool.

## EXAMPLES

```
bm_list(path="/", project="demo")
# → Contents of '/':
#   📁 plans                          /plans

bm_list(path="plans", project="demo")
# → Contents of 'plans':
#   📄 launch-plan.md         plans/launch-plan.md | launch-plan | 2026-10-23 | id: 686e696d…
#   📄 Release Checklist.md   plans/Release Checklist.md | Release Checklist | 2026-10-23 | id: 7bf40fbe…

bm_list(path="demo/plans", sort="title_asc", output_format="json", project="demo")
# → {"nodes": [{"name": "launch-plan.md", "file_path": "demo/plans/launch-plan.md",
#    "type": "file", "title": "launch-plan", ...}, ...], "page": 1, "has_more": false}
```

## GOTCHAS

- `glob` and `sort` apply to files in a folder, including the project root `/`.

## SEE ALSO

- see_also [[ls(1)]]
- see_also [[bm-find(3)]]
- see_also [[bm-read(3)]]
