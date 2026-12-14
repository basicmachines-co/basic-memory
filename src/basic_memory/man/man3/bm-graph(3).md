---
title: bm-graph(3)
name: bm-graph
section: 3
type: manpage
summary: read the nodes and resolved relations of one project
generated: registry
tool: bm_graph
---

# bm-graph(3)

## NAME

**bm_graph** — read a Basic Memory project graph

## SYNOPSIS

```
bm_graph(project)
```

## PARAMETERS

- **project** (string, required) — Required project name, 'workspace/project', or project external id. Discover projects with bm_project_list(). When you supply project, give the path within that project. Do not prepend the project name or ID. A leading folder is always a folder, even when it matches a project: with project='main', path='docs/note.md' is the folder docs, while path='main/docs/note.md' is a nested folder named main. A name, 'workspace/project' and a UUID all follow this one rule. A server started with --project and --strict-project refuses a value that is not provably that project: pass the pinned name or external id. To use another project, start the server pinned to it (`bm mcp --project <that project>`) or without `--project`.

## DESCRIPTION

Returns `nodes` with project-relative file paths, titles, note types, and external IDs, and `edges` with directed source and target IDs and relation types. The result includes isolated indexed entities but excludes unresolved forward references and note bodies. `project` is required and accepts a name, qualified workspace/project, or project external ID.

Use this for a full-project visualization. Prefer `bm_context` when you only need to explore one note or a small neighborhood.

## SEE ALSO

- see_also [[bm-context(3)]]
- see_also [[bm-read(3)]]
