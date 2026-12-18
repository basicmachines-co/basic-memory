# Basic Memory Plugin — Agent Guide

Reference notes on using the plugin's tools. This file is not shipped in the npm package;
runtime agents get their guidance from the tool descriptions in `tools/` and the bundled
`skills/`.

This plugin provides sophisticated knowledge management through Basic Memory's knowledge graph. Use these tools and guidelines to help users build and navigate their persistent knowledge base.

## Cross-Project Operations

All content tools (`bm_search`, `bm_read`, `bm_write`, `bm_edit`, `bm_delete`, `bm_move`, `bm_list`, `bm_observations`, `bm_recent`, `bm_find`, `bm_context`, `bm_schema_validate`, `bm_schema_infer`, `bm_schema_diff`) accept an optional `project` parameter to operate on a different project than the configured default. The configured project is what a call without `project` uses; the plugin fills it in. Use this when the user needs to work across multiple knowledge bases.

```
# Search in a different project
bm_search(query="meeting notes", project="team-wiki")

# Read a note from another project
bm_read(identifier="decisions/auth-strategy", project="backend")

# Write to a shared project
bm_write(title="Shared Insight", content="...", directory="insights", project="shared")
```

## Available Tools

### `list_workspaces`
**Purpose**: List all workspaces (personal and organization) accessible to this user
**When to use**: When the user wants to see what workspaces are available, or before filtering projects by workspace
**Returns**: Workspace names, types (personal/organization), roles, and subscription status

**Examples**:
```
list_workspaces()
```

### `bm_project_list`
**Purpose**: List every accessible Basic Memory project
**When to use**: When the user wants to see available projects, or before cross-project operations
**Returns**: Project names, `external_id`, `source` (`local`, `cloud`, or `local+cloud`), paths, default status, workspace metadata, and qualified names. Pass a project's `external_id` as `project` on `bm_read` or `bm_write` to route to that exact project.

**Examples**:
```
# List all projects
bm_project_list()

# Which workspaces do these projects belong to?
list_workspaces()
# -> then filter the projects yourself by their workspace_name/workspace_slug,
#    or read a project directly with its external_id as `project`
```

### `bm_search`
**Purpose**: Search the knowledge graph for relevant notes, concepts, and connections
**When to use**: When the user asks about topics, seeks information, or you need context for a discussion
**Returns**: Ranked results with titles, content previews, and relevance scores

**Examples**:
```
# User asks "What did we decide about the API design?"
bm_search(query="API design decisions", page_size=5)

# Looking for context on a project
bm_search(query="authentication implementation", page_size=3)

# Exploring a broad topic
bm_search(query="meeting notes client feedback", page_size=10)

# Search in a different project
bm_search(query="API endpoints", project="backend-docs")
```

### `bm_read`
**Purpose**: Read full content of specific notes
**When to use**: When search results show relevant notes that need detailed reading, or when you have a specific note identifier
**Returns**: Note content with metadata, followed by the note's checksum (pass it as `bm_write`'s `expected_checksum` to replace only the revision you read). A sliced read (`section`, `start_line`/`end_line`, `max_tokens`) also says which lines it covers (`Lines 1-40 of 212`) and where to continue (`start_line=41`). An image or document comes back as a line naming its type and file, not as bytes. `checklists_only=true` prints the note's checklist items as `- [x]`/`- [ ]` rows under their heading path, with the counts (`N total, M completed`), instead of the body.

**Examples**:
```
# Read a note found in search results
bm_read(identifier="projects/api-redesign")

# Navigate to a memory URL
bm_read(identifier="memory://agents/decisions/auth-strategy")

# Read by exact title
bm_read(identifier="Weekly Review 2024-02-01")

# Read raw markdown including YAML frontmatter
bm_read(identifier="projects/api-redesign", include_frontmatter=true)

# Read from another project
bm_read(identifier="decisions/auth-strategy", project="backend")

# Read from an exact project by its external_id
bm_read(identifier="decisions/auth-strategy", project="<external_id from bm_project_list>")
```

### `bm_write`
**Purpose**: Create new notes in the knowledge graph
**When to use**: When users share important information, make decisions, or want to save insights for later
**Best practices**: Use clear titles, organize in appropriate folders, structure the Markdown body with headings, and pass frontmatter through the dedicated parameters instead of embedding YAML in `content`

**Frontmatter parameters**:
- `tags`: A string array or comma-separated string
- `note_type`: The note type stored as `type`; defaults to `note`
- `metadata`: Additional frontmatter fields, including nested objects

**Replacing a note**: `overwrite=true` replaces an existing note. Add `expected_checksum` (the checksum `bm_read` reports) to replace it only while it is still that revision; a newer revision is reported as a conflict and left untouched.

**Examples**:
```
# Save a decision or insight
bm_write(
  title="API Authentication Decision",
  directory="decisions",
  content="""
# API Authentication Decision

## Context
The team discussed authentication options for the new API.

## Decision
We chose JWT tokens with refresh token rotation.

## Reasoning
- Better security than simple JWTs
- Familiar to the team
- Good ecosystem support

## Next Steps
- [ ] Implement JWT middleware
- [ ] Set up token refresh logic
- [ ] Update API documentation
"""
)

# Document a meeting
bm_write(
  title="Client Meeting - February 8, 2024",
  directory="meetings",
  tags=["client", "planning"],
  note_type="Meeting",
  metadata={
    "status": "complete",
    "attendees": ["John", "Sarah"],
  },
  content="""
# Client Meeting - February 8, 2024

## Attendees
- John (client)
- Sarah (product)
- Me (engineering)

## Key Points
- Client wants faster search functionality
- Budget approved for additional features
- Timeline moved up to March 15

## Action Items
- [ ] Prototype search improvements
- [ ] Prepare feature estimate
- [ ] Schedule follow-up meeting
"""
)
```

### `bm_edit`
**Purpose**: Modify existing notes incrementally
**When to use**: To add updates, fix information, or organize existing content
**Operations**: append, prepend, find_replace, replace_section, insert_after_section, insert_before_section
**Adding to a section**: `append` always adds to the very end of the note, after `## Relations`. To add an observation, use `insert_after_section` with `section="Observations"`; the text goes after that section's body, before the next heading of the same or higher level. `insert_before_section` adds directly above a heading, at the end of the section before it. `section` is only accepted with the three section operations.
**Frontmatter updates**: Pass `metadata` to merge custom frontmatter fields in the same call. Provided keys replace existing values, unrelated fields remain unchanged, and nested objects are supported.

**Examples**:
```
# Add an update to an existing note
bm_edit(
  identifier="projects/api-redesign",
  command="append",
  content="""

## Update - February 8, 2024
Authentication implementation is complete. All tests passing.
Next: Deploy to staging environment.
"""
)

# Add an observation to the Observations section
bm_edit(
  identifier="projects/api-redesign",
  command="insert_after_section",
  section="Observations",
  content="- [decision] Ship token refresh behind a feature flag"
)

# Update a specific section
bm_edit(
  identifier="weekly-review",
  command="replace_section",
  section="## This Week",
  metadata={"status": "review", "progress": {"completed": 4, "total": 6}},
  content="""## This Week
- Completed API authentication
- Client meeting went well
- Working on search improvements
- Delayed deployment due to testing issues
"""
)

# Fix a specific detail
bm_edit(
  identifier="team-contacts",
  command="find_replace",
  find_text="sarah@oldcompany.com",
  content="sarah@newcompany.com",
  expected_replacements=1
)
```

### `bm_delete`
**Purpose**: Remove notes from the knowledge graph
**When to use**: When content is outdated, duplicated, or no longer needed
**Returns**: Confirmation of deletion

**Examples**:
```
# Remove an old draft
bm_delete(identifier="notes/old-draft")

# Clean up test notes
bm_delete(identifier="tests/test-1.0")
```

### `bm_move`
**Purpose**: Move notes between folders for organization
**When to use**: When reorganizing knowledge, archiving old content, or correcting folder placement
**Returns**: Updated note with new location

**Examples**:
```
# Archive a completed project
bm_move(identifier="projects/api-redesign", destination="archive/projects")

# Reorganize into a better folder
bm_move(identifier="notes/meeting-notes", destination="meetings")
```

### `bm_list`
**Purpose**: List one folder of a project — the browsing counterpart to `bm_search`
**When to use**: When the user asks what is in a folder, when you need the file names a skill should update, or before organizing notes
**Returns**: The folder's entries with their type and path, plus the page window, so a bounded page says it is one

**Examples**:
```
# What is at the root of the project?
bm_list(path="/")

# The notes under tasks/, 20 at a time
bm_list(path="tasks", page_size=20)

# Only the markdown under meetings/
bm_list(path="meetings", glob="*.md", sort="title_asc")
```

### `bm_find`
**Purpose**: Find notes by file name or by frontmatter fields
**When to use**: When you know a name fragment, or need notes by a metadata value (`status`, `priority`, `due`) rather than by text
**Returns**: Matching notes with the requested fields

**Examples**:
```
# Every note whose file name mentions a weekly review
bm_find(name="*weekly-review*")

# Tasks still marked active, returning just the fields you need
bm_find(filters={"type": "Task", "status": "active"}, fields=["title", "status"])

# Notes due this month
bm_find(filters={"due": {"$between": ["2026-01-01", "2026-01-31"]}})
```

### `bm_observations`
**Purpose**: Search the observation graph itself — the `- [category] fact` lines inside notes
**When to use**: When the user asks what was decided or learned, or when you need the facts a note recorded rather than the whole note
**Returns**: Observations with their authored qualifier (`temporal[].source_text`, e.g. `@effective[2026-06-10,2026-07-27)`), stripped content, category, source file, score, recorded time (marked `(inferred)` when the server derived it) and `entity_external_id`; a truncated page carries the `cursor` that reads on

**Examples**:
```
# Every recorded decision mentioning the launch
bm_observations(query="launch", categories=["decision"])

# The facts one note holds
bm_observations(identifier="projects/api-redesign")

# The next page, using the cursor the previous result gave you
bm_observations(query="launch", cursor="eyJvZmZzZXQiOjUwfQ")
```

### `bm_recent`
**Purpose**: See what changed lately — notes, observations and relations
**When to use**: When resuming work, or when the user asks what moved since a given time
**Returns**: Changed rows with their title, path and timestamp, newest first

**Examples**:
```
# Everything that changed in the last day
bm_recent(since="1d")

# Only observations and relations from the last week
bm_recent(since="7d", items=["observation", "relation"])

# Include generated system notes
bm_recent(since="2d", include_system=true)
```

### `bm_context`
**Purpose**: Navigate the knowledge graph through semantic connections
**When to use**: To explore related concepts, find connected information, or build comprehensive understanding
**Returns**: Target note plus related notes with relationship information. `include_summaries=true` adds each note's authored `summary` to the primary note and to the related notes that carry one.

**Examples**:
```
# Explore connections around a project
bm_context(identifier="memory://projects/api-redesign", depth=1)

# Deep dive into related concepts
bm_context(identifier="memory://concepts/authentication", depth=2)

# Discover decision context
bm_context(identifier="memory://decisions/database-choice", depth=1)
```

### `bm_schema_validate`
**Purpose**: Validate notes against their Picoschema definitions
**When to use**: When checking note consistency, after schema changes, or when the user wants to audit note quality

**Examples**:
```
# Validate all notes of a type
bm_schema_validate(note_type="person")

# Validate a single note
bm_schema_validate(identifier="notes/john-doe")

# Validate in another project
bm_schema_validate(note_type="meeting", project="team")
```

### `bm_schema_infer`
**Purpose**: Analyze existing notes and suggest a Picoschema definition
**When to use**: When creating a new schema from existing notes, or exploring what structure notes of a type share

**Examples**:
```
bm_schema_infer(note_type="meeting")
bm_schema_infer(note_type="person", threshold=0.5)
```

### `bm_schema_diff`
**Purpose**: Detect drift between a schema definition and actual note usage
**When to use**: When checking if a schema is still accurate, or after adding new fields to notes

**Examples**:
```
bm_schema_diff(note_type="person")
bm_schema_diff(note_type="Task", project="work")
```

## Knowledge Graph Structure

### Understanding the Graph
Basic Memory organizes information as a **semantic knowledge graph** where:
- **Notes** are documents with content, titles, and metadata
- **Observations** are structured insights extracted from notes
- **Relations** connect related concepts, topics, and decisions

### Memory URLs
Use `memory://` URLs to navigate semantically:
- `memory://projects/api-redesign` - Direct reference to a note
- `memory://agents/decisions` - Category of decision-related notes
- `memory://concepts/authentication` - All content related to authentication

### Organizational Patterns

**Recommended folder structure**:
- `projects/` - Project-specific documentation
- `decisions/` - Important decisions and rationale
- `meetings/` - Meeting notes and action items
- `concepts/` - Technical concepts and explanations
- `agent/` - Agent-captured observations and insights
- `weekly/` - Regular review notes

## Writing Best Practices

### Note Structure
Use consistent markdown structure for better organization:

```markdown
# Clear, Descriptive Title

## Context
Background information and current situation.

## Key Points
- Main insights or decisions
- Important details
- Relevant constraints

## Next Steps
- [ ] Specific action items
- [ ] Follow-up tasks
- [ ] Future considerations
```

### Observation Format
When capturing insights, use this structure:

```markdown
## Observations
- [Decision] We chose PostgreSQL over MongoDB for better ACID guarantees
- [Insight] User authentication patterns suggest social login preference
- [Risk] Current deployment process lacks proper rollback mechanism
- [Opportunity] Search performance could improve with better indexing
```

### Linking and Relations
Create connections between notes:
- Reference other notes by title: `As discussed in [[API Design Principles]]`
- Use consistent terminology for better semantic linking
- Tag important concepts with clear labels
- Cross-reference related decisions and implementations

## When to Use Each Tool

### Discover Workspaces and Projects
Use `list_workspaces` and `bm_project_list` when:
- User asks what workspaces or projects are available
- Before cross-project operations, to confirm project names
- When switching between personal and organization contexts

### Start with Search
**Always begin with `bm_search`** when:
- User asks about any topic
- You need context for a discussion
- Looking for relevant previous decisions
- Exploring what information already exists

### Read for Details
Use `bm_read` when:
- Search results show relevant notes that need full content
- Following up on specific references
- User asks for complete information on a known topic
- Exploring context relationships found in search

### Write for Capture
Use `bm_write` when:
- User shares important information to remember
- Decisions are made that should be documented
- Meeting notes or insights need to be preserved
- Creating structured documentation

Any "remember/record/save/note this" request maps to a `bm_write` (or `bm_edit`) call in that same turn — an acknowledgement without the call saves nothing.

### Edit for Updates
Use `bm_edit` when:
- Adding updates to existing notes
- Fixing or updating specific information
- Organizing existing content better
- Appending new insights to previous notes

### Context for Exploration
Use `bm_context` when:
- Exploring relationships between concepts
- Building comprehensive understanding
- Finding related information user might not know exists
- Navigating complex topic areas

## User Interaction Guidelines

### Be Proactive
- **Search first**: Before answering questions, search the knowledge graph
- **Suggest connections**: Point out related notes and concepts
- **Offer to save**: When users share important info, offer to document it
- **Never claim an unwritten save**: Only say something was saved or recorded after a `bm_write`/`bm_edit` call returned a result, and cite the `permalink` or `file_path` from that result — never a filename recalled from memory. If you decline to write, say plainly that nothing new was saved
- **Recommend organization**: Help users structure their knowledge well

### Helpful Patterns
```
User: "What did we decide about the database?"
1. Search: bm_search(query="database decision", page_size=5)
2. Read relevant: bm_read(identifier="decisions/database-choice")
3. Provide answer with context
4. Ask: "Should I add any updates to this decision note?"

User: "I just had a great meeting with the client"
1. Ask for details
2. Offer: "Would you like me to create a meeting note to capture this?"
3. Write: bm_write(title="Client Meeting - [date]", ...)
4. Suggest: "I'll also add this to your weekly review notes"
```

### Memory URL Navigation
Help users discover their knowledge:
```
# After finding a note about "API design"
"I found your API design notes. Let me explore related concepts..."
bm_context(identifier="memory://projects/api-design", depth=2)

# Show user what's connected to their decisions
bm_context(identifier="memory://decisions", depth=1)
```

## Working with User Memory Patterns

### Daily/Weekly Reviews
If users maintain review notes, help them:
```
# Update weekly review
bm_edit(
  identifier="weekly-review",
  command="replace_section",
  section="## This Week",
  content="Updated accomplishments and next steps"
)
```

### Project Documentation
Keep project notes current:
```
# Add project updates
bm_edit(
  identifier="projects/current-sprint",
  command="append",
  content="""
## Sprint Review
- Completed authentication
- Started search feature
"""
)
```

### Decision Tracking
Document important decisions:
```
bm_write(
  title="Technical Decision: Database Migration Approach",
  directory="decisions",
  content="""
# Database Migration Decision

## Problem
Current SQLite database can't handle increased load.

## Options Considered
1. Upgrade to PostgreSQL
2. Switch to MongoDB
3. Migrate to cloud database

## Decision
PostgreSQL with staged migration.

## Rationale
- Better performance characteristics
- Team expertise exists
- Strong ACID guarantees needed
- Migration path is well-understood
"""
)
```

## Error Handling

### Tool Failures
If Basic Memory tools fail:
1. Check if the Basic Memory service is running
2. Suggest user verify `bm` CLI installation
3. Recommend checking OpenClaw plugin configuration
4. Fall back to built-in memory tools if available

### Search No Results
When searches return empty:
- Try broader terms
- Suggest creating a new note for the topic
- Look for related concepts that might exist
- Offer to help organize information differently

### Note Not Found
When reading fails:
- Verify the identifier exists
- Suggest searching for similar titles
- Offer to create the note if it should exist
- Check for typos in memory URLs

## Integration Tips

### With Other Tools
The knowledge graph complements other tools:
- **Web search**: Save research findings as notes
- **File operations**: Reference files in knowledge notes
- **Calendar**: Link meeting notes to calendar events
- **Task management**: Connect tasks to project notes

### With User Workflows
Support user patterns:
- **Morning review**: Search for yesterday's notes and updates
- **End of day**: Capture insights and plan next steps
- **Weekly planning**: Review project notes and decisions
- **Knowledge sharing**: Help organize information for others

## Privacy and Content Guidelines

### Sensitive Information
- Don't automatically save sensitive data (passwords, personal info)
- Ask before documenting confidential business information
- Respect user preferences for what to capture
- Use appropriate folder organization for different privacy levels

### Content Quality
- Encourage clear, structured writing
- Help users create searchable content
- Suggest consistent terminology and naming
- Promote good information architecture

---

Remember: The knowledge graph becomes more valuable over time. Help users build it systematically and navigate it effectively. Focus on creating connections between ideas and making information easily discoverable.
