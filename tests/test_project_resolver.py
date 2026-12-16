"""Tests for ProjectResolver - unified project resolution logic."""

import uuid

import pytest

from basic_memory.config import ProjectEntry
from basic_memory.project_constraint import ProjectConstraintError
from basic_memory.project_resolver import (
    ProjectResolver,
    ResolvedProject,
    ResolutionMode,
)


class TestProjectResolver:
    """Test ProjectResolver class."""

    def test_env_constraint_has_highest_priority(self, monkeypatch):
        """Environment constraint should win over explicit/default."""
        monkeypatch.setenv("BASIC_MEMORY_MCP_PROJECT", "constrained-project")
        resolver = ProjectResolver.from_env(default_project="default-project")

        result = resolver.resolve(project="explicit-project")

        assert result.project == "constrained-project"
        assert result.mode == ResolutionMode.ENV_CONSTRAINT
        assert result.is_resolved is True

    def test_explicit_project_has_second_priority(self):
        """Explicit project parameter should override default."""
        resolver = ProjectResolver(default_project="default-project")

        result = resolver.resolve(project="explicit-project")

        assert result.project == "explicit-project"
        assert result.mode == ResolutionMode.EXPLICIT

    def test_default_project_is_used_as_fallback(self):
        """Default project should be used when explicit is missing."""
        resolver = ProjectResolver(default_project="my-default")

        result = resolver.resolve(project=None)

        assert result.project == "my-default"
        assert result.mode == ResolutionMode.DEFAULT

    def test_no_resolution_when_no_default(self):
        """Without explicit/default, resolution should return NONE."""
        resolver = ProjectResolver(default_project=None)

        result = resolver.resolve(project=None)

        assert result.project is None
        assert result.mode == ResolutionMode.NONE
        assert result.is_resolved is False

    def test_require_project_success(self):
        """require_project returns result when project resolves."""
        resolver = ProjectResolver(default_project="required-project")

        result = resolver.require_project()

        assert result.project == "required-project"
        assert result.is_resolved is True

    def test_require_project_raises_on_failure(self):
        """require_project raises ValueError when project cannot resolve."""
        resolver = ProjectResolver(default_project=None)

        with pytest.raises(ValueError, match="No project specified"):
            resolver.require_project()

    def test_require_project_without_a_default_is_actionable(self, config_manager):
        """The refusal names the projects to pass and how to configure a default."""
        config = config_manager.load_config()
        config.default_project = None
        config.projects = {}
        config_manager.save_config(config)

        resolver = ProjectResolver(default_project=None)

        with pytest.raises(ValueError) as exc_info:
            resolver.require_project()

        message = str(exc_info.value)
        assert "no default project configured" in message
        assert "bm project default" in message
        assert "none configured" in message

    def test_require_project_lists_the_local_projects(self, config_manager):
        """A refusal names the projects already configured, so a caller can just pass one."""
        config = config_manager.load_config()
        config.default_project = None
        config.projects = {"alpha": ProjectEntry(path="/tmp/alpha")}
        config_manager.save_config(config)

        resolver = ProjectResolver(default_project=None)

        with pytest.raises(ValueError) as exc_info:
            resolver.require_project()

        assert "alpha" in str(exc_info.value)

    def test_require_project_custom_error_message(self):
        """require_project uses custom error message."""
        resolver = ProjectResolver(default_project=None)

        with pytest.raises(ValueError, match="Custom error message"):
            resolver.require_project(error_message="Custom error message")

    def test_from_env_without_env_var(self, monkeypatch):
        """from_env without BASIC_MEMORY_MCP_PROJECT set."""
        monkeypatch.delenv("BASIC_MEMORY_MCP_PROJECT", raising=False)
        resolver = ProjectResolver.from_env(default_project="test")

        assert resolver.constrained_project is None
        result = resolver.resolve(project="explicit")
        assert result.mode == ResolutionMode.EXPLICIT

    def test_from_env_with_env_var(self, monkeypatch):
        """from_env with BASIC_MEMORY_MCP_PROJECT set."""
        monkeypatch.setenv("BASIC_MEMORY_MCP_PROJECT", "env-project")
        resolver = ProjectResolver.from_env()

        assert resolver.constrained_project == "env-project"

    def test_from_env_reads_strict_selection(self, monkeypatch):
        """--strict-project reaches the resolver the same way the pin does."""
        monkeypatch.setenv("BASIC_MEMORY_MCP_PROJECT", "env-project")
        monkeypatch.setenv("BASIC_MEMORY_MCP_PROJECT_STRICT", "true")
        assert ProjectResolver.from_env().strict is True

        monkeypatch.delenv("BASIC_MEMORY_MCP_PROJECT_STRICT")
        assert ProjectResolver.from_env().strict is False


class TestStrictProjectSelection:
    """Strict mode refuses a selector that provably names another project (#2215)."""

    def resolver(self, *, strict: bool = True) -> ProjectResolver:
        return ProjectResolver(constrained_project="main", strict=strict)

    def test_a_different_name_refuses(self):
        with pytest.raises(ProjectConstraintError, match="pinned to project 'main'"):
            self.resolver().resolve(project="other")

    def test_the_pin_and_its_permalink_spellings_resolve(self):
        for spelling in ("main", "MAIN", " main "):
            result = self.resolver().resolve(project=spelling)
            assert result.project == "main"
            assert result.mode == ResolutionMode.ENV_CONSTRAINT

    def test_an_omitted_selector_uses_the_pin(self):
        assert self.resolver().resolve(project=None).project == "main"

    def test_a_qualified_pin_defers_its_bare_name_to_the_mcp_layer(self):
        """A pin written 'team/main' answers to 'main', which only its route can prove.

        The MCP layer resolves the pin's identity and accepts the bare name; this
        layer compares spelling only, so refusing it here would contradict that
        proof (review of #2317).
        """
        result = ProjectResolver(constrained_project="team/main", strict=True).resolve(
            project="main"
        )

        assert result.project == "team/main"
        assert result.mode == ResolutionMode.ENV_CONSTRAINT

    def test_flag_off_keeps_todays_silent_pin(self):
        """Without strict mode a mismatched name is applied to the pin, as before."""
        result = self.resolver(strict=False).resolve(project="other")

        assert result.project == "main"
        assert result.mode == ResolutionMode.ENV_CONSTRAINT

    def test_a_uuid_is_deferred_to_the_mount_layer(self):
        """Only the MCP layer can prove a UUID, so the resolver never guesses."""
        other_id = str(uuid.uuid4())

        result = self.resolver().resolve(project=other_id)

        assert result.project == "main"

    def test_a_qualified_spelling_is_deferred_to_the_mount_layer(self):
        """'workspace/project' needs the session's project list, not config."""
        result = self.resolver().resolve(project="team/docs")

        assert result.project == "main"

    def test_no_constraint_means_nothing_to_refuse(self):
        resolver = ProjectResolver(strict=True)

        assert resolver.resolve(project="other").mode == ResolutionMode.EXPLICIT

    @pytest.mark.parametrize("selector", ["my-docs", "MY-DOCS", "My-Docs"])
    def test_a_spelling_another_project_claims_refuses(
        self, config_manager, tmp_path_factory, selector
    ):
        """'my-docs' is the pin's permalink and another project's exact name."""
        config = config_manager.load_config()
        config.projects["My Docs"] = ProjectEntry(path=str(tmp_path_factory.mktemp("res-a")))
        config.projects["my-docs"] = ProjectEntry(path=str(tmp_path_factory.mktemp("res-b")))
        config_manager.save_config(config)

        with pytest.raises(ProjectConstraintError, match="names more than one addressable project"):
            ProjectResolver(constrained_project="My Docs", strict=True).resolve(project=selector)

    def test_a_permalink_pin_resolves_the_name_it_canonicalizes_to(
        self, config_manager, tmp_path_factory
    ):
        """A pin written 'my-docs' for the project 'My Docs' answers to that name.

        Routing canonicalizes the pin to the configured project's name before it
        calls a client, so the name it re-supplies is the pin's own; refusing it
        would refuse the pin's own calls (review of #2317).
        """
        config = config_manager.load_config()
        config.projects["My Docs"] = ProjectEntry(path=str(tmp_path_factory.mktemp("res-c")))
        config_manager.save_config(config)

        result = ProjectResolver(constrained_project="my-docs", strict=True).resolve(
            project="My Docs"
        )

        assert result.project == "my-docs"
        assert result.mode == ResolutionMode.ENV_CONSTRAINT

    def test_the_pin_name_with_one_claimant_resolves(self, config_manager, tmp_path_factory):
        config = config_manager.load_config()
        config.projects["Solo Docs"] = ProjectEntry(path=str(tmp_path_factory.mktemp("res-d")))
        config_manager.save_config(config)

        result = ProjectResolver(constrained_project="Solo Docs", strict=True).resolve(
            project="Solo Docs"
        )

        assert result.project == "Solo Docs"
        assert result.mode == ResolutionMode.ENV_CONSTRAINT


class TestResolvedProject:
    """Test ResolvedProject dataclass."""

    def test_is_resolved_true(self):
        """is_resolved returns True when project is set."""
        result = ResolvedProject(
            project="test",
            mode=ResolutionMode.EXPLICIT,
            reason="test",
        )
        assert result.is_resolved is True

    def test_is_resolved_false(self):
        """is_resolved returns False when project is None."""
        result = ResolvedProject(
            project=None,
            mode=ResolutionMode.NONE,
            reason="test",
        )
        assert result.is_resolved is False

    def test_frozen_dataclass(self):
        """ResolvedProject is immutable."""
        result = ResolvedProject(
            project="test",
            mode=ResolutionMode.EXPLICIT,
            reason="test",
        )
        with pytest.raises(AttributeError):
            result.project = "changed"  # type: ignore
