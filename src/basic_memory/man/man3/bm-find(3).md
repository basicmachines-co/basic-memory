---
title: bm-find(3)
type: manpage
section: 3
name: bm-find
summary: find files by name or notes by frontmatter, recursively
generated: registry
tool: bm_find
verified: 0.24.1 mcp
---

# bm-find(3)

## NAME

**bm-find** — find files by name or notes by frontmatter, recursively

## SYNOPSIS

```
bm_find(project, path="/", name=None, filters=None, fields=None, depth=10,
        page=1, page_size=10, output_format="text")
```

## DESCRIPTION

Searches a folder and everything under it. With `name`, matches file names
against a glob (`*meeting*`). With `filters`, matches notes by frontmatter,
e.g. `{"status": "active"}` or `{"priority": {"$in": ["high"]}}`; `fields`
returns just those frontmatter values per note. `path` limits the search to a
folder within the required `project`, given as a path inside it: do not prepend
the project name or ID, and a leading folder is always a folder.

For ranked text or meaning search, use bm_search.

The shell counterpart is find(1).

## PARAMETERS

- **project** (string, required) — Required project name, 'workspace/project', or project external id. Discover projects with bm_project_list(). When you supply project, give the path within that project. Do not prepend the project name or ID. A leading folder is always a folder, even when it matches a project: with project='main', path='docs/note.md' is the folder docs, while path='main/docs/note.md' is a nested folder named main. A name, 'workspace/project' and a UUID all follow this one rule. A server started with --project and --strict-project refuses a value that is not provably that project: pass the pinned name or external id. To use another project, start the server pinned to it (`bm mcp --project <that project>`) or without `--project`.
- **path** (string, optional, default: "/") — A directory in the project, e.g. 'specs' or 'specs/active'. '/' is the project root. A leading folder is always a folder, even when it matches a project name.
- **name** (string | null, optional, default: None) — File-name glob, e.g. '*.md'. Not with `filters`.
- **filters** (object | null, optional, default: None) — Frontmatter filters as {field: condition}. Nested fields use dot notation ("schema.confidence"). A condition is a value for equality ({"status": "draft"}), null for absent-or-null ({"owner": null}), a list for contains-all ({"tags": ["a", "b"]}), or an operator object with $gt, $gte, $lt, $lte, $in, $between, $contains or $exists, e.g. {"priority": {"$in": ["high"]}}. Several operators on one field AND together.
- **fields** (array | null, optional, default: None) — Frontmatter fields to return per note (dot paths allowed), e.g. ["title", "priority"]. Needs `filters`.
- **depth** (integer, optional, default: 10) — Folder levels to search.
- **page** (integer, optional, default: 1) — Page number, counted from 1. A result that has more names the call that fetches the next page.
- **page_size** (integer, optional, default: 10) — Results per page. A result that has more names the next call.
- **output_format** (string, optional, default: "text") — `text` renders the result to read; `json` returns the same result as structured content, in the shape this tool's description gives. A refusal is an error in both formats, and an image or document comes back as the file itself, not as structured content. The default differs per tool.

## EXAMPLES

```
bm_find(path="demo/", name="*plan*", project="demo")
# → Files under 'demo/' matching '*plan*':
#   📁 plans                          /demo/plans
#   📄 launch-plan.md                 demo/plans/launch-plan.md | launch-plan | …

bm_find(path="demo/", filters={"status": "active"}, fields=["status"], project="demo")
# → 1 notes under 'demo/' match:
#   - demo/plans/launch-plan.md | launch-plan | status='active'
```

## GOTCHAS

- A `name` glob matches folders as well as files, so `*plan*` also returns the
  `plans` folder.

## SEE ALSO

- see_also [[find(1)]]
- see_also [[bm-list(3)]]
- see_also [[bm-search(3)]]
