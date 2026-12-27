"""PJob management commands - execution layer for Agent tasks."""

from __future__ import annotations

from pathlib import Path
from typing import List, Optional

import typer
from rich.console import Console
from rich.panel import Panel
from rich.syntax import Syntax
from rich.table import Table
from rich.text import Text
from rich.tree import Tree

from zima.config.manager import ConfigManager
from zima.execution.executor import PJobExecutor, resolve_effective_work_dir
from zima.execution.history import ExecutionHistory
from zima.execution.usage_collector import format_usage_line
from zima.models.actions import VALID_ACTION_CONDITIONS, VALID_POST_ACTION_TYPES, PostExecAction
from zima.models.pjob import Overrides, PJobConfig
from zima.utils import get_zima_home, validate_code_with_error

app = typer.Typer(name="pjob", help="PJob management - execute Agent tasks")
console = Console(legacy_windows=False, force_terminal=True)

actions_app = typer.Typer(
    name="actions",
    help="Manage PJob postExec actions and provider",
    invoke_without_command=True,
)
app.add_typer(actions_app, name="actions")


@actions_app.callback()
def actions_callback(
    ctx: typer.Context,
    code: str = typer.Argument(..., help="PJob code"),
):
    """Manage PJob postExec actions and provider."""
    ctx.ensure_object(dict)
    ctx.obj["pjob_code"] = code


@app.command()
def create(
    example: bool = typer.Option(False, "--example", help="Print example YAML and exit"),
    name: Optional[str] = typer.Option(None, "--name", "-n", help="Display name"),
    code: Optional[str] = typer.Option(
        None, "--code", "-c", help="Unique code (lowercase letters, numbers, hyphens)"
    ),
    agent: Optional[str] = typer.Option(None, "--agent", "-a", help="Agent code"),
    workflow: Optional[str] = typer.Option(None, "--workflow", "-w", help="Workflow code"),
    variable: Optional[str] = typer.Option(None, "--variable", "-v", help="Variable code"),
    env: Optional[str] = typer.Option(None, "--env", "-e", help="Env code"),
    pmg: Optional[str] = typer.Option(None, "--pmg", "-p", help="PMG code"),
    description: str = typer.Option("", "--description", "-d", help="Description"),
    label: Optional[List[str]] = typer.Option(
        None, "--label", "-l", help="Labels (can be used multiple times)"
    ),
    work_dir: Optional[str] = typer.Option(None, "--work-dir", help="Working directory"),
    timeout: int = typer.Option(0, "--timeout", "-t", help="Timeout in seconds (0 = no timeout)"),
    output: Optional[str] = typer.Option(None, "--output", "-o", help="Output save path"),
    from_code: Optional[str] = typer.Option(None, "--from-code", help="Copy from existing pjob"),
    force: bool = typer.Option(
        False, "--force", "-f", help="Force overwrite if PJob already exists"
    ),
):
    """Create a new PJob"""
    if example:
        from zima.templates.examples import EXAMPLES

        print(next(iter(EXAMPLES["pjob"].values())))
        raise typer.Exit(0)

    if not name:
        console.print("[red]✗[/red] --name is required")
        raise typer.Exit(1)
    if not code:
        console.print("[red]✗[/red] --code is required")
        raise typer.Exit(1)

    manager = ConfigManager()

    # 1. Validate code format
    is_valid, error = validate_code_with_error(code)
    if not is_valid:
        console.print(f"[red]✗[/red] Invalid code: {error}")
        raise typer.Exit(1)

    # 2. Check if code already exists
    if manager.config_exists("pjob", code):
        if force:
            try:
                manager.delete_config("pjob", code)
                console.print(f"[yellow]⚠[/yellow] Overwriting existing PJob '{code}'")
            except Exception as e:
                console.print(f"[red]✗[/red] Failed to overwrite: {e}")
                raise typer.Exit(1)
        else:
            console.print(f"[red]✗[/red] PJob with code '{code}' already exists")
            console.print(
                f"   Use [bold]--force[/bold] to overwrite, or [bold]zima pjob update {code}[/bold] to modify"
            )
            raise typer.Exit(1)

    # 3. Validate agent and workflow are provided (unless copying)
    if not from_code:
        if not agent:
            console.print("[red]✗[/red] --agent is required (unless using --from-code)")
            raise typer.Exit(1)
        if not workflow:
            console.print("[red]✗[/red] --workflow is required (unless using --from-code)")
            raise typer.Exit(1)

    # 4. Handle --from (copy existing)
    if from_code:
        if not manager.config_exists("pjob", from_code):
            console.print(f"[red]✗[/red] Source pjob '{from_code}' not found")
            raise typer.Exit(1)

        try:
            source_data = manager.load_config("pjob", from_code)
            source_data["metadata"]["code"] = code
            source_data["metadata"]["name"] = name
            if description:
                source_data["metadata"]["description"] = description

            # Override refs if specified
            if agent:
                source_data["spec"]["agent"] = agent
            if workflow:
                source_data["spec"]["workflow"] = workflow
            if variable:
                source_data["spec"]["variable"] = variable
            if env:
                source_data["spec"]["env"] = env
            if pmg:
                source_data["spec"]["pmg"] = pmg

            manager.save_config("pjob", code, source_data)
            console.print(f"[green]✓[/green] PJob '{code}' created from '{from_code}'")
            console.print(f"   Name: {name}")
            console.print(f"   File: {manager.get_config_path('pjob', code)}")
            return
        except Exception as e:
            console.print(f"[red]✗[/red] Failed to copy: {e}")
            raise typer.Exit(1)

    # 4. Validate required refs exist
    if not manager.config_exists("agent", agent):
        console.print(f"[red]✗[/red] Agent '{agent}' not found")
        raise typer.Exit(1)
    if not manager.config_exists("workflow", workflow):
        console.print(f"[red]✗[/red] Workflow '{workflow}' not found")
        raise typer.Exit(1)

    # 5. Build execution options
    exec_options = {}
    if work_dir:
        exec_options["workDir"] = work_dir
    if timeout != 0:
        exec_options["timeout"] = timeout

    output_options = {}
    if output:
        output_options["saveTo"] = output

    # 6. Create PJob config
    try:
        config = PJobConfig.create(
            code=code,
            name=name,
            agent=agent,
            workflow=workflow,
            description=description,
            variable=variable or "",
            env=env or "",
            pmg=pmg or "",
            labels=list(label) if label else [],
            execution=exec_options if exec_options else None,
            output=output_options if output_options else None,
        )
    except ValueError as e:
        console.print(f"[red]✗[/red] {e}")
        raise typer.Exit(1)

    # 7. Validate
    errors = config.validate()
    if errors:
        console.print("[red]✗[/red] Validation failed:")
        for error in errors:
            console.print(f"   - {error}")
        raise typer.Exit(1)

    # 8. Save
    try:
        manager.save_config("pjob", code, config.to_dict())
    except Exception as e:
        console.print(f"[red]✗[/red] Failed to save: {e}")
        raise typer.Exit(1)

    # 9. Output success
    console.print(f"[green]✓[/green] PJob '{code}' created successfully")
    console.print(f"   Name: {name}")
    console.print(f"   Agent: {agent}")
    console.print(f"   Workflow: {workflow}")
    if variable:
        console.print(f"   Variable: {variable}")
    if env:
        console.print(f"   Env: {env}")
    if pmg:
        console.print(f"   PMG: {pmg}")
    console.print(f"   File: {manager.get_config_path('pjob', code)}")


@app.command("list")
def list_pjobs(
    label: Optional[List[str]] = typer.Option(None, "--label", "-l", help="Filter by labels"),
    agent_type: Optional[str] = typer.Option(None, "--agent-type", help="Filter by agent type"),
    output_format: str = typer.Option("table", "--format", help="Output format: table/json"),
):
    """List all PJobs"""
    manager = ConfigManager()

    # Load all PJobs
    configs = manager.list_configs("pjob")

    if not configs:
        console.print("[yellow]No PJobs found.[/yellow] Create one with: zima pjob create")
        return

    # Filter by labels
    if label:
        configs = [
            c
            for c in configs
            if any(lbl in c.get("metadata", {}).get("labels", []) for lbl in label)
        ]

    if not configs:
        console.print("[yellow]No PJobs match the specified filters[/yellow]")
        return

    # Check running status
    from zima.execution.history import ExecutionHistory

    history = ExecutionHistory()
    running_codes = set(r["pjob_code"] for r in history.get_all_running())

    if output_format == "json":
        import json

        output = []
        for c in configs:
            code = c.get("metadata", {}).get("code", "-")
            entry = dict(c)
            entry["_running"] = code in running_codes
            output.append(entry)
        console.print(json.dumps(output, indent=2, ensure_ascii=False))
    else:
        # Table format
        table = Table(title="PJobs")
        table.add_column("Code", style="cyan")
        table.add_column("Name", style="green")
        table.add_column("Agent", style="yellow")
        table.add_column("Workflow", style="blue")
        table.add_column("Labels", style="dim")
        table.add_column("Running")

        for config in configs:
            metadata = config.get("metadata", {})
            spec = config.get("spec", {})

            code = metadata.get("code", "-")
            name = metadata.get("name", "-")
            labels = metadata.get("labels", [])

            # Get agent workflow names
            agent_code = spec.get("agent", "-")
            workflow_code = spec.get("workflow", "-")

            labels_str = ", ".join(labels) if labels else "-"

            running_indicator = "[green]●[/green]" if code in running_codes else "-"
            table.add_row(code, name, agent_code, workflow_code, labels_str, running_indicator)

        console.print(table)


@app.command()
def show(
    code: str = typer.Argument(..., help="PJob code"),
    history: bool = typer.Option(False, "--history", help="Show execution history"),
    limit: int = typer.Option(10, "--limit", help="Number of history records"),
    output_format: str = typer.Option("yaml", "--format", help="Output format: yaml/json"),
):
    """Show PJob details"""
    manager = ConfigManager()

    if not manager.config_exists("pjob", code):
        console.print(f"[red]✗[/red] PJob '{code}' not found")
        raise typer.Exit(1)

    if history:
        # Show execution history
        hist = ExecutionHistory()
        records = hist.get_history(code, limit=limit)

        if not records:
            console.print(f"[yellow]No execution history for '{code}'[/yellow]")
            return

        table = Table(title=f"Execution History: {code}")
        table.add_column("ID", style="cyan")
        table.add_column("Status", style="green")
        table.add_column("Duration", style="yellow")
        table.add_column("Started", style="dim")

        for record in records:
            status_color = {
                "success": "green",
                "failed": "red",
                "timeout": "yellow",
                "cancelled": "dim",
            }.get(record.status, "white")

            table.add_row(
                record.execution_id,
                f"[{status_color}]{record.status}[/{status_color}]",
                f"{record.duration_seconds:.1f}s",
                record.started_at[:19] if record.started_at else "-",
            )

        console.print(table)

        # Show stats
        stats = hist.get_stats(code)
        console.print(
            f"\nStats: {stats['total']} runs, {stats['success']} success ({stats['success_rate']:.0f}%)"
        )
    else:
        # Show config
        data = manager.load_config("pjob", code)
        config = PJobConfig.from_dict(data)

        if output_format == "json":
            import json

            console.print(json.dumps(data, indent=2, ensure_ascii=False))
        else:
            # Pretty display
            console.print(Panel(f"[bold]{config.metadata.name}[/bold]", subtitle=f"code: {code}"))

            tree = Tree(f"[bold cyan]PJob: {code}[/bold cyan]")

            # Metadata
            meta_branch = tree.add("[bold]Metadata[/bold]")
            meta_branch.add(f"Name: {config.metadata.name}")
            if config.metadata.description:
                meta_branch.add(f"Description: {config.metadata.description}")
            if config.metadata.labels:
                meta_branch.add(f"Labels: {', '.join(config.metadata.labels)}")

            # Spec
            spec_branch = tree.add("[bold]Configuration[/bold]")
            spec_branch.add(f"Agent: {config.spec.agent}")
            spec_branch.add(f"Workflow: {config.spec.workflow}")
            if config.spec.variable:
                spec_branch.add(f"Variable: {config.spec.variable}")
            if config.spec.env:
                spec_branch.add(f"Env: {config.spec.env}")
            if config.spec.pmg:
                spec_branch.add(f"PMG: {config.spec.pmg}")

            # Execution
            exec_branch = tree.add("[bold]Execution Options[/bold]")
            exec_branch.add(f"Work Dir: {config.spec.execution.work_dir or 'default'}")
            exec_branch.add(f"Timeout: {config.spec.execution.timeout}s")
            exec_branch.add(f"Retries: {config.spec.execution.retries}")

            # Actions
            if config.spec.actions.post_exec:
                actions_branch = tree.add("[bold]Actions[/bold]")
                post_branch = actions_branch.add("[bold]PostExec[/bold]")
                for i, action in enumerate(config.spec.actions.post_exec):
                    detail = _format_action_detail(action)
                    post_branch.add(f"[{i}] {action.condition} / {action.type}: {detail}")

            console.print(tree)
            console.print(f"\n[dim]File: {manager.get_config_path('pjob', code)}[/dim]")


@app.command()
def update(
    code: str = typer.Argument(..., help="PJob code"),
    agent: Optional[str] = typer.Option(None, "--agent", "-a", help="Update agent"),
    workflow: Optional[str] = typer.Option(None, "--workflow", "-w", help="Update workflow"),
    variable: Optional[str] = typer.Option(None, "--variable", "-v", help="Update variable"),
    env: Optional[str] = typer.Option(None, "--env", "-e", help="Update env"),
    pmg: Optional[str] = typer.Option(None, "--pmg", "-p", help="Update pmg"),
    timeout: Optional[int] = typer.Option(None, "--timeout", "-t", help="Update timeout"),
    work_dir: Optional[str] = typer.Option(None, "--work-dir", help="Update work directory"),
    output: Optional[str] = typer.Option(None, "--output", "-o", help="Update output path"),
    add_label: Optional[List[str]] = typer.Option(None, "--add-label", help="Add labels"),
    remove_label: Optional[List[str]] = typer.Option(None, "--remove-label", help="Remove labels"),
):
    """Update PJob configuration"""
    manager = ConfigManager()

    if not manager.config_exists("pjob", code):
        console.print(f"[red]✗[/red] PJob '{code}' not found")
        raise typer.Exit(1)

    try:
        data = manager.load_config("pjob", code)
        config = PJobConfig.from_dict(data)

        # Update refs
        if agent:
            if not manager.config_exists("agent", agent):
                console.print(f"[red]✗[/red] Agent '{agent}' not found")
                raise typer.Exit(1)
            config.spec.agent = agent
        if workflow:
            if not manager.config_exists("workflow", workflow):
                console.print(f"[red]✗[/red] Workflow '{workflow}' not found")
                raise typer.Exit(1)
            config.spec.workflow = workflow
        if variable:
            config.spec.variable = variable
        if env:
            config.spec.env = env
        if pmg:
            config.spec.pmg = pmg

        # Update execution options
        if timeout is not None:
            config.spec.execution.timeout = timeout
        if work_dir:
            config.spec.execution.work_dir = work_dir

        # Update output
        if output:
            config.spec.output.save_to = output

        # Update labels
        if add_label:
            for label in add_label:
                if label not in config.metadata.labels:
                    config.metadata.labels.append(label)
        if remove_label:
            config.metadata.labels = [
                lbl for lbl in config.metadata.labels if lbl not in remove_label
            ]

        # Save
        manager.save_config("pjob", code, config.to_dict())
        console.print(f"[green]✓[/green] PJob '{code}' updated successfully")

    except Exception as e:
        console.print(f"[red]✗[/red] Failed to update: {e}")
        raise typer.Exit(1)


@app.command()
def delete(
    code: str = typer.Argument(..., help="PJob code"),
    force: bool = typer.Option(False, "--force", "-f", help="Force delete without confirmation"),
):
    """Delete a PJob"""
    manager = ConfigManager()

    if not manager.config_exists("pjob", code):
        console.print(f"[red]✗[/red] PJob '{code}' not found")
        raise typer.Exit(1)

    if not force:
        confirm = typer.confirm(f"Are you sure you want to delete PJob '{code}'?")
        if not confirm:
            console.print("Cancelled")
            raise typer.Exit(0)

    try:
        manager.delete_config("pjob", code)
        console.print(f"[green]✓[/green] PJob '{code}' deleted")
    except Exception as e:
        console.print(f"[red]✗[/red] Failed to delete: {e}")
        raise typer.Exit(1)


@app.command()
def run(
    code: str = typer.Argument(..., help="PJob code"),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Show what would be executed without running"
    ),
    set_var: Optional[List[str]] = typer.Option(
        None, "--set-var", help="Override variable values (key=value)"
    ),
    set_env: Optional[List[str]] = typer.Option(
        None, "--set-env", help="Override environment variables (key=value)"
    ),
    set_param: Optional[List[str]] = typer.Option(
        None, "--set-param", help="Override agent parameters (key=value)"
    ),
    work_dir: Optional[str] = typer.Option(None, "--work-dir", help="Override working directory"),
    keep_temp: bool = typer.Option(False, "--keep-temp", help="Keep temporary files"),
    dedup_off: bool = typer.Option(
        False,
        "--dedup-off",
        help="Skip the duplicate-execution check (force run even if the same PR is already being or was recently reviewed)",
    ),
    failure_guard_off: bool = typer.Option(
        False,
        "--failure-guard-off",
        help=(
            "Bypass the failure-guard cooldown for this run (operator override; "
            "the dedup guard still applies unless --dedup-off is also given)"
        ),
    ),
    timeout: Optional[int] = typer.Option(None, "--timeout", "-t", help="Override timeout"),
    skip_validation: bool = typer.Option(
        False, "--skip-validation", help="Skip pre-execution validation"
    ),
):
    """Execute a PJob (runs in background by default)"""
    manager = ConfigManager()

    if not manager.config_exists("pjob", code):
        console.print(f"[red]✗[/red] PJob '{code}' not found")
        raise typer.Exit(1)

    # Load config (needed for validation AND for state file metadata)
    data = manager.load_config("pjob", code)
    config = PJobConfig.from_dict(data)

    # Validate and normalize explicit --work-dir override (#293)
    resolved_work_dir_override: Optional[str] = None
    if work_dir is not None:
        if not work_dir.strip():
            console.print("[red]✗[/red] Invalid --work-dir: path cannot be empty")
            raise typer.Exit(1)
        resolved_work_dir_override = resolve_effective_work_dir(work_dir)
        candidate_wd = Path(resolved_work_dir_override)
        if candidate_wd.exists() and not candidate_wd.is_dir():
            err_line = Text()
            err_line.append("✗ ", style="red")
            err_line.append(f"Work directory '{candidate_wd}' is a file, not a directory")
            console.print(err_line)
            raise typer.Exit(1)

    # Pre-execution validation
    if not skip_validation:
        try:
            validation_errors = []
            if config.spec.agent and not manager.config_exists("agent", config.spec.agent):
                validation_errors.append(f"Agent '{config.spec.agent}' not found")
            if config.spec.workflow and not manager.config_exists("workflow", config.spec.workflow):
                validation_errors.append(f"Workflow '{config.spec.workflow}' not found")
            if config.spec.variable and not manager.config_exists("variable", config.spec.variable):
                validation_errors.append(f"Variable '{config.spec.variable}' not found")
            if config.spec.env and not manager.config_exists("env", config.spec.env):
                validation_errors.append(f"Env '{config.spec.env}' not found")
            if config.spec.pmg and not manager.config_exists("pmg", config.spec.pmg):
                validation_errors.append(f"PMG '{config.spec.pmg}' not found")

            check_dir = resolved_work_dir_override or config.spec.execution.work_dir
            if check_dir:
                wd = Path(check_dir).expanduser()
                if wd.exists() and not wd.is_dir():
                    validation_errors.append(f"Work directory '{wd}' is a file, not a directory")
                elif not wd.exists() and not dry_run:
                    warn_line = Text()
                    warn_line.append("⚠ ", style="yellow")
                    warn_line.append(f"Work directory '{wd}' does not exist, creating...")
                    console.print(warn_line)
                    wd.mkdir(parents=True, exist_ok=True)

            if validation_errors:
                console.print("[red]✗[/red] Validation failed:")
                for error in validation_errors:
                    err_item = Text("   ")
                    err_item.append("•", style="red")
                    err_item.append(f" {error}")
                    console.print(err_item, soft_wrap=True)
                raise typer.Exit(1)
        except typer.Exit:
            raise
        except Exception as e:
            console.print(f"[yellow]⚠[/yellow] Pre-execution validation warning: {e}")

    # Build overrides
    overrides = Overrides()
    if set_var:
        for var in set_var:
            if "=" in var:
                key, value = var.split("=", 1)
                keys = key.split(".")
                target = overrides.variable_values
                for k in keys[:-1]:
                    if k not in target:
                        target[k] = {}
                    target = target[k]
                target[keys[-1]] = value
    if set_env:
        for env in set_env:
            if "=" in env:
                key, value = env.split("=", 1)
                overrides.env_vars[key] = value
    if set_param:
        for param in set_param:
            if "=" in param:
                key, value = param.split("=", 1)
                overrides.agent_params[key] = value
    if failure_guard_off:
        overrides.failure_guard_off = True
    if resolved_work_dir_override:
        overrides.work_dir = resolved_work_dir_override

    # ==================================================================
    # Dry-run: render only, no background spawn
    # ==================================================================
    if dry_run:
        executor = PJobExecutor()
        try:
            result = executor.execute(
                pjob_code=code,
                overrides=overrides,
                dry_run=True,
                keep_temp=keep_temp,
            )
            console.print(Panel("[bold yellow]DRY RUN[/bold yellow]"))
            if result.prompt_content:
                console.print(
                    Panel(
                        result.prompt_content,
                        title="[bold]Rendered Workflow[/bold]",
                        border_style="blue",
                    )
                )
            if result.work_dir:
                console.print(
                    f"\nWork Dir: {result.work_dir}",
                    markup=False,
                    highlight=False,
                    soft_wrap=True,
                )
            console.print("\nCommand that would be executed:")
            console.print(Syntax(" ".join(result.command), "bash"))
            console.print("\nEnvironment variables:")
            import re

            _SENSITIVE_RE = re.compile(
                r"(TOKEN|SECRET|PASSWORD|CREDENTIAL|PRIVATE_KEY|API_KEY|_PAT\b)",
                re.IGNORECASE,
            )
            _PATH_RE = re.compile(r"(^PATH$|_PATH$|C_INCLUDE|EXEPATH|POSH_THEMES)", re.IGNORECASE)
            for key, value in result.env.items():
                is_sensitive = bool(_SENSITIVE_RE.search(key)) and not _PATH_RE.search(key)
                if is_sensitive:
                    masked = value[:8] + "***" if len(value) > 8 else "***"
                    console.print(f"  {key}={masked}")
                else:
                    console.print(f"  {key}={value}")
        except Exception as e:
            import traceback

            console.print(f"[red]✗[/red] Dry-run failed: {e}")
            console.print(
                Panel(
                    Syntax(traceback.format_exc(), "python"),
                    title="[red]Stack Trace[/red]",
                    border_style="red",
                )
            )
            raise typer.Exit(1)
        return

    # ==================================================================
    # Background execution (default)
    # ==================================================================
    import json
    import subprocess
    import sys
    import uuid
    from datetime import datetime, timezone

    from zima.execution.history import ExecutionHistory

    execution_id = str(uuid.uuid4())[:8]
    log_dir = get_zima_home() / "logs" / "background"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"{code}-{execution_id}.log"
    started_at = datetime.now(timezone.utc).astimezone().isoformat()

    # Build command via dry-run to capture what would execute
    executor = PJobExecutor()
    try:
        dry_result = executor.execute(
            pjob_code=code,
            overrides=overrides,
            dry_run=True,
            keep_temp=keep_temp,
        )
    except Exception as e:
        console.print(f"[red]✗[/red] Failed to prepare execution: {e}")
        raise typer.Exit(1)

    # 1. Write initial state file BEFORE spawning
    history = ExecutionHistory()
    history.write_runtime_state(
        code,
        execution_id,
        {
            "execution_id": execution_id,
            "pjob_code": code,
            "status": "running",
            "pid": None,
            "command": dry_result.command,
            "started_at": started_at,
            "finished_at": None,
            "duration_seconds": None,
            "returncode": None,
            "stdout_preview": "",
            "stderr_preview": "",
            "error_detail": "",
            "log_path": str(log_path),
            "work_dir": dry_result.work_dir,
            "agent": config.spec.agent,
            "workflow": config.spec.workflow,
        },
    )

    # 2. Build subprocess command
    overrides_json = json.dumps(overrides.to_dict()) if not overrides.is_empty() else "{}"
    cmd = [
        sys.executable,
        "-m",
        "zima.execution.background_runner",
        code,
        "--execution-id",
        execution_id,
        "--overrides",
        overrides_json,
    ]
    if keep_temp:
        cmd.append("--keep-temp")

    if dedup_off:
        cmd.append("--dedup-off")

    kwargs = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True

    with open(log_path, "w", encoding="utf-8") as log_file:
        process = subprocess.Popen(
            cmd,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            close_fds=True,
            **kwargs,
        )

    # 3. Update state file with actual PID
    history.update_runtime_state(code, execution_id, pid=process.pid)

    # 4. Print summary
    console.print(f"\n[green]✓[/green] PJob '{code}' started")
    console.print(f"   Execution ID: {execution_id}")
    console.print(f"   PID: {process.pid}")
    if dry_result.work_dir:
        console.print(
            f"   Work Dir: {dry_result.work_dir}",
            markup=False,
            highlight=False,
            soft_wrap=True,
        )
    console.print(f"   Log: {log_path}")
    console.print(f"   Status: [bold]zima pjob status {code}[/bold]")


@app.command()
def status(
    code: str = typer.Argument(..., help="PJob code"),
):
    """Show execution status for a PJob (running + recent history)"""
    from datetime import datetime

    from zima.execution.history import ExecutionHistory

    history = ExecutionHistory()
    all_records = history.list_executions(code)

    if not all_records:
        console.print(f"[yellow]No execution history for '{code}'[/yellow]")
        return

    running = [r for r in all_records if r.get("status") == "running"]
    completed = [r for r in all_records if r.get("status") != "running"]

    console.print(f"\n[bold]{code} — {len(all_records)} executions[/bold]")

    table = Table()
    table.add_column("ID", style="cyan")
    table.add_column("Status")
    table.add_column("PID", style="magenta")
    table.add_column("Started", style="dim")
    table.add_column("Duration")
    table.add_column("Log")

    status_styles = {
        "running": ("● running", "yellow"),
        "success": ("✓ success", "green"),
        "failed": ("✗ failed", "red"),
        "timeout": ("⏱ timeout", "yellow"),
        "cancelled": ("⊘ cancelled", "dim"),
        "dead": ("☠ dead", "red"),
    }

    def _fmt_duration(rec):
        if rec.get("status") == "running":
            try:
                start = datetime.fromisoformat(rec["started_at"])
                elapsed = (datetime.now().astimezone() - start).total_seconds()
                mins, secs = divmod(int(elapsed), 60)
                return f"{mins}m {secs}s"
            except Exception:
                return "-"
        dur = rec.get("duration_seconds")
        if dur is None:
            return "-"
        mins, secs = divmod(int(dur), 60)
        return f"{mins}m {secs}s"

    def _log_name(rec):
        path = rec.get("log_path", "")
        if path:
            return Path(path).name
        return "-"

    for rec in running:
        label, color = status_styles.get(rec.get("status", ""), (rec.get("status", "?"), "white"))
        table.add_row(
            rec.get("execution_id", "-"),
            f"[{color}]{label}[/{color}]",
            str(rec.get("pid", "-")),
            rec.get("started_at", "-")[:19],
            _fmt_duration(rec),
            _log_name(rec),
        )

    for rec in completed[:5]:
        label, color = status_styles.get(rec.get("status", ""), (rec.get("status", "?"), "white"))
        table.add_row(
            rec.get("execution_id", "-"),
            f"[{color}]{label}[/{color}]",
            str(rec.get("pid", "-")),
            rec.get("started_at", "-")[:19],
            _fmt_duration(rec),
            _log_name(rec),
        )

    console.print(table)
    parts = []
    if running:
        parts.append(f"{len(running)} running")
    if completed:
        parts.append(f"{len(completed)} completed")
    console.print(f"   {', '.join(parts)}")


@app.command(name="ps")
def list_running():
    """List all currently running PJobs"""
    from datetime import datetime

    from zima.execution.history import ExecutionHistory, _is_pid_alive

    history = ExecutionHistory()
    running = history.get_all_running()

    if not running:
        console.print("[yellow]No running PJobs[/yellow]")
        return

    alive = [r for r in running if _is_pid_alive(r.get("pid"))]

    if not alive:
        console.print("[yellow]No running PJobs (all state files point to dead processes)[/yellow]")
        return

    console.print("\n[bold]Running PJobs[/bold]")

    table = Table()
    table.add_column("Code", style="cyan")
    table.add_column("ID", style="cyan")
    table.add_column("PID", style="magenta")
    table.add_column("Started", style="dim")
    table.add_column("Duration")
    table.add_column("Agent", style="yellow")
    table.add_column("Log")
    table.add_column("Status")

    for rec in alive:
        started = rec.get("started_at", "-")
        if len(started) > 19:
            started = started[:19]

        duration = "-"
        try:
            start_dt = datetime.fromisoformat(rec["started_at"])
            elapsed = (datetime.now().astimezone() - start_dt).total_seconds()
            mins, secs = divmod(int(elapsed), 60)
            duration = f"{mins}m {secs}s"
        except Exception:
            pass

        log_name = "-"
        log_path = rec.get("log_path", "")
        if log_path:
            log_name = Path(log_path).name

        table.add_row(
            rec.get("pjob_code", "-"),
            rec.get("execution_id", "-"),
            str(rec.get("pid", "-")),
            started,
            duration,
            rec.get("agent", "-"),
            log_name,
            "[yellow]● running[/yellow]",
        )

    console.print(table)
    console.print(f"   {len(alive)} running")


@app.command()
def cancel(
    code: str = typer.Argument(..., help="PJob code"),
    execution_id: Optional[str] = typer.Option(
        None, "--id", help="Cancel specific execution (default: cancel all running)"
    ),
):
    """Cancel running PJob(s)"""
    import os
    import signal
    import subprocess
    import sys
    import time
    from datetime import datetime

    from zima.execution.history import ExecutionHistory, _is_pid_alive

    history = ExecutionHistory()

    if execution_id:
        state = history.get_runtime_state(code, execution_id)
        if state is None:
            console.print(f"[red]✗[/red] Execution '{execution_id}' not found for '{code}'")
            raise typer.Exit(1)
        if state.get("status") != "running":
            console.print(
                f"[yellow]⚠[/yellow] Execution '{execution_id}' is not running "
                f"(status: {state.get('status')})"
            )
            raise typer.Exit(0)
        targets = [state]
    else:
        targets = history.list_executions(code, status="running")

    if not targets:
        console.print(f"[yellow]No running executions for '{code}'[/yellow]")
        return

    for state in targets:
        pid = state.get("pid")
        eid = state.get("execution_id")

        if pid is None or not _is_pid_alive(pid):
            history.update_runtime_state(
                code,
                eid,
                status="dead",
                finished_at=datetime.now().astimezone().isoformat(),
            )
            console.print(
                f"[yellow]⚠[/yellow] Execution '{eid}' — PID {pid} not found, marked as dead"
            )
            continue

        console.print(f"[yellow]Cancelling '{eid}' (PID: {pid})...[/yellow]")

        try:
            if sys.platform == "win32":
                subprocess.run(
                    ["taskkill", "/T", "/PID", str(pid)], capture_output=True, check=False
                )
                time.sleep(5)
                if _is_pid_alive(pid):
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(pid)],
                        capture_output=True,
                        check=False,
                    )
            else:
                os.kill(pid, signal.SIGTERM)
                waited = 0
                while _is_pid_alive(pid) and waited < 5:
                    time.sleep(0.5)
                    waited += 0.5
                if _is_pid_alive(pid):
                    os.kill(pid, signal.SIGKILL)

            now = datetime.now().astimezone().isoformat()
            try:
                start = datetime.fromisoformat(state["started_at"])
                dur = (datetime.now().astimezone() - start).total_seconds()
            except Exception:
                dur = None
            history.update_runtime_state(
                code,
                eid,
                status="cancelled",
                finished_at=now,
                duration_seconds=dur,
            )
            console.print(f"[green]✓[/green] Cancelled execution '{eid}'")

        except Exception as e:
            console.print(f"[red]✗[/red] Failed to cancel '{eid}': {e}")


@app.command()
def render(
    code: str = typer.Argument(..., help="PJob code"),
    output: Optional[str] = typer.Option(
        None, "--output", "-o", help="Save rendered prompt to file"
    ),
    show_command: bool = typer.Option(
        False, "--show-command", help="Show the command that would be executed"
    ),
    show_env: bool = typer.Option(False, "--show-env", help="Show environment variables"),
):
    """Render the workflow template without executing"""
    manager = ConfigManager()

    if not manager.config_exists("pjob", code):
        console.print(f"[red]✗[/red] PJob '{code}' not found")
        raise typer.Exit(1)

    executor = PJobExecutor()

    try:
        # Render prompt
        rendered = executor.render_prompt(code)

        if output:
            Path(output).write_text(rendered, encoding="utf-8")
            console.print(f"[green]✓[/green] Rendered prompt saved to: {output}")
        else:
            console.print(Panel("[bold]Rendered Prompt[/bold]"))
            console.print(Syntax(rendered, "markdown"))

        # Show command if requested
        if show_command:
            command, prompt_file, env_vars = executor.build_command(code)
            console.print(Panel("[bold]Command[/bold]"))
            console.print(Syntax(" ".join(command), "bash"))
            console.print(f"\n[dim]Prompt file: {prompt_file}[/dim]")

        # Show env if requested
        if show_env:
            _, _, env_vars = executor.build_command(code)
            console.print(Panel("[bold]Environment Variables[/bold]"))
            for key, value in env_vars.items():
                if not key.lower().endswith("key") and not key.startswith("_"):
                    console.print(f"  {key}={value}")

    except Exception as e:
        console.print(f"[red]✗[/red] Failed to render: {e}")
        raise typer.Exit(1)


@app.command()
def validate(
    code: str = typer.Argument(..., help="PJob code"),
    strict: bool = typer.Option(
        True, "--strict/--no-strict", help="Validate all referenced configs exist (default: True)"
    ),
    check_render: bool = typer.Option(
        False, "--check-render", help="Check if template renders successfully"
    ),
    check_workdir: bool = typer.Option(
        True,
        "--check-workdir/--no-check-workdir",
        help="Check if work directory exists (default: True)",
    ),
):
    """Validate PJob configuration"""
    manager = ConfigManager()

    if not manager.config_exists("pjob", code):
        console.print(f"[red]✗[/red] PJob '{code}' not found")
        raise typer.Exit(1)

    try:
        data = manager.load_config("pjob", code)
        config = PJobConfig.from_dict(data)

        all_errors = []
        warnings = []

        # Basic validation
        errors = config.validate()
        all_errors.extend(errors)

        # Strict validation (check refs exist) - now default
        if strict:
            # Check agent exists
            if config.spec.agent and not manager.config_exists("agent", config.spec.agent):
                all_errors.append(f"Agent '{config.spec.agent}' not found")

            # Check workflow exists
            if config.spec.workflow and not manager.config_exists("workflow", config.spec.workflow):
                all_errors.append(f"Workflow '{config.spec.workflow}' not found")

            # Check variable exists (if specified)
            if config.spec.variable and not manager.config_exists("variable", config.spec.variable):
                all_errors.append(f"Variable '{config.spec.variable}' not found")

            # Check env exists (if specified)
            if config.spec.env and not manager.config_exists("env", config.spec.env):
                all_errors.append(f"Env '{config.spec.env}' not found")

            # Check pmg exists (if specified)
            if config.spec.pmg and not manager.config_exists("pmg", config.spec.pmg):
                all_errors.append(f"PMG '{config.spec.pmg}' not found")

        # Check work directory exists
        if check_workdir and config.spec.execution.work_dir:
            work_dir = Path(config.spec.execution.work_dir)
            if not work_dir.exists():
                warnings.append(
                    f"Work directory '{work_dir}' does not exist (will be created on run)"
                )

        # Check template render
        if check_render:
            try:
                executor = PJobExecutor()
                rendered = executor.render_prompt(code)
                # Try to detect undefined variables
                if "<!-- Template render error:" in rendered:
                    all_errors.append(
                        f"Template render error: {rendered.split('<!-- Template render error:')[1].split('-->')[0].strip()}"
                    )
            except Exception as e:
                all_errors.append(f"Template render failed: {e}")

        # Output results
        if all_errors:
            console.print(f"[red]✗[/red] Validation failed for PJob '{code}':")
            for error in all_errors:
                console.print(f"   [red]•[/red] {error}")
            raise typer.Exit(1)

        # Show success
        console.print(f"[green]✓[/green] PJob '{code}' is valid")

        if strict:
            console.print("   [green]•[/green] All referenced configs exist")
        if check_render:
            console.print("   [green]•[/green] Template renders successfully")
        if not warnings:
            console.print("   [green]•[/green] Ready to execute")

        # Show warnings if any
        for warning in warnings:
            console.print(f"   [yellow]⚠[/yellow] {warning}")

    except Exception as e:
        console.print(f"[red]✗[/red] Validation error: {e}")
        raise typer.Exit(1)


@app.command()
def copy(
    source: str = typer.Argument(..., help="Source PJob code"),
    target: str = typer.Argument(..., help="Target PJob code"),
    name: str = typer.Option(..., "--name", "-n", help="New display name"),
):
    """Copy a PJob"""
    manager = ConfigManager()

    if not manager.config_exists("pjob", source):
        console.print(f"[red]✗[/red] Source PJob '{source}' not found")
        raise typer.Exit(1)

    if manager.config_exists("pjob", target):
        console.print(f"[red]✗[/red] Target PJob '{target}' already exists")
        raise typer.Exit(1)

    try:
        data = manager.load_config("pjob", source)
        data["metadata"]["code"] = target
        data["metadata"]["name"] = name

        manager.save_config("pjob", target, data)
        console.print(f"[green]✓[/green] PJob '{source}' copied to '{target}'")
        console.print(f"   Name: {name}")

    except Exception as e:
        console.print(f"[red]✗[/red] Failed to copy: {e}")
        raise typer.Exit(1)


@app.command("history")
def show_history(
    code: str = typer.Argument(..., help="PJob code"),
    limit: int = typer.Option(20, "--limit", "-n", help="Number of records to show"),
    status: Optional[str] = typer.Option(None, "--status", help="Filter by status"),
    clear: bool = typer.Option(False, "--clear", help="Clear history"),
    detail: Optional[str] = typer.Option(
        None, "--detail", help="Show detailed info for execution ID"
    ),
):
    """Show or clear execution history"""
    history = ExecutionHistory()

    if clear:
        if history.clear_history(code):
            console.print(f"[green]✓[/green] History for '{code}' cleared")
        else:
            console.print(f"[yellow]No history to clear for '{code}'[/yellow]")
        return

    # Show detailed view for a specific execution
    if detail:
        record = history.get_record(code, detail)
        if not record:
            console.print(f"[red]✗[/red] Execution '{detail}' not found for '{code}'")
            raise typer.Exit(1)

        console.print(Panel(f"[bold]Execution Detail: {detail}[/bold]", subtitle=f"PJob: {code}"))

        status_color = {
            "success": "green",
            "failed": "red",
            "timeout": "yellow",
            "cancelled": "dim",
        }.get(record.status, "white")

        console.print(f"Status: [{status_color}]{record.status}[/{status_color}]")
        console.print(f"Return Code: {record.returncode}")
        if record.pid:
            console.print(f"PID: {record.pid}")
        console.print(f"Duration: {record.duration_seconds:.1f}s")
        console.print(f"Started: {record.started_at}")
        console.print(f"Finished: {record.finished_at}")
        console.print(f"Command: {' '.join(record.command)}")
        console.print(format_usage_line(record.usage))

        if record.stderr_preview:
            console.print(
                Panel(record.stderr_preview, title="[red]stderr[/red]", border_style="red")
            )

        if record.error_detail:
            console.print(
                Panel(
                    record.error_detail,
                    title="[red]Error Detail[/red]",
                    border_style="red",
                )
            )
        return

    records = history.get_history(code, limit=limit, status=status)

    if not records:
        console.print(f"[yellow]No execution history for '{code}'[/yellow]")
        return

    table = Table(title=f"Execution History: {code}")
    table.add_column("ID", style="cyan")
    table.add_column("Status", style="green")
    table.add_column("Return", style="yellow")
    table.add_column("PID", style="magenta")
    table.add_column("Duration", style="blue")
    table.add_column("Started", style="dim")

    for record in records:
        status_color = {
            "success": "green",
            "failed": "red",
            "timeout": "yellow",
            "cancelled": "dim",
            "running": "yellow",
            "dead": "red",
        }.get(record.status, "white")

        status_label = record.status
        if record.status == "running":
            status_label = "(running)"

        table.add_row(
            record.execution_id,
            f"[{status_color}]{status_label}[/{status_color}]",
            str(record.returncode) if record.status not in ("running", "dead") else "-",
            str(record.pid) if record.pid else "-",
            f"{record.duration_seconds:.1f}s" if record.duration_seconds else "-",
            record.started_at[:19] if record.started_at else "-",
        )

    console.print(table)

    # Show stats
    stats = history.get_stats(code)
    console.print(
        f"\nStats: {stats['total']} runs, "
        f"{stats['success']} success ({stats['success_rate']:.0f}%), "
        f"avg {stats['avg_duration']:.1f}s"
    )
    console.print(f"\nUse [dim]zima pjob history {code} --detail <ID>[/dim] to see error details")


# =============================================================================
# Actions subcommands
# =============================================================================


def _format_action_detail(action) -> str:
    """Format a postExec action into a human-readable detail string."""
    if action.type == "add_label":
        parts = []
        if action.add_labels:
            parts.append("+" + ", +".join(action.add_labels))
        if action.remove_labels:
            parts.append("-" + ", -".join(action.remove_labels))
        return " ".join(parts) if parts else "(no labels)"
    if action.type == "add_comment":
        return f'"{action.body[:50]}"' if action.body else "(no body)"
    return action.type


@actions_app.command("provider")
def actions_provider(
    ctx: typer.Context,
    name: Optional[str] = typer.Argument(None, help="Provider name (omit to view current)"),
):
    """Get or set the action provider for a PJob."""
    code = ctx.obj["pjob_code"]
    manager = ConfigManager()
    if not manager.config_exists("pjob", code):
        console.print(f"[red]✗[/red] PJob '{code}' not found")
        raise typer.Exit(1)
    data = manager.load_config("pjob", code)
    config = PJobConfig.from_dict(data)
    if name is None:
        console.print(f"Provider: {config.spec.actions.provider}")
    else:
        config.spec.actions.provider = name
        manager.save_config("pjob", code, config.to_dict())
        console.print(f"[green]✓[/green] Provider set to '{name}'")


@actions_app.command("list")
def actions_list(
    ctx: typer.Context,
):
    """List all postExec actions for a PJob."""
    code = ctx.obj["pjob_code"]
    manager = ConfigManager()
    if not manager.config_exists("pjob", code):
        console.print(f"[red]✗[/red] PJob '{code}' not found")
        raise typer.Exit(1)
    data = manager.load_config("pjob", code)
    config = PJobConfig.from_dict(data)
    actions = config.spec.actions.post_exec
    if not actions:
        console.print(f"[yellow]No postExec actions configured for '{code}'[/yellow]")
        return
    table = Table(title=f"PostExec Actions: {code}")
    table.add_column("Index", style="cyan", width=5)
    table.add_column("Condition", style="green")
    table.add_column("Type", style="yellow")
    table.add_column("Details")
    for i, action in enumerate(actions):
        detail = _format_action_detail(action)
        if action.repo:
            detail += f" ({action.repo}"
            if action.issue:
                detail += f" #{action.issue}"
            detail += ")"
        table.add_row(str(i), action.condition, action.type, detail)
    console.print(table)


@actions_app.command("add")
def actions_add(
    ctx: typer.Context,
    condition: str = typer.Option(..., "--condition", help="When to run: success, failure, always"),
    action_type: str = typer.Option(..., "--type", help="Action type: add_label, add_comment"),
    add_label: Optional[List[str]] = typer.Option(
        None, "--add-label", help="Labels to add (repeatable)"
    ),
    remove_label: Optional[List[str]] = typer.Option(
        None, "--remove-label", help="Labels to remove (repeatable)"
    ),
    repo: str = typer.Option("", "--repo", help="Repository (owner/repo)"),
    issue: str = typer.Option("", "--issue", help="Issue/PR number (supports {{VAR}})"),
    body: str = typer.Option("", "--body", help="Comment body (for add_comment)"),
):
    """Add a postExec action to a PJob."""
    code = ctx.obj["pjob_code"]
    manager = ConfigManager()
    if not manager.config_exists("pjob", code):
        console.print(f"[red]✗[/red] PJob '{code}' not found")
        raise typer.Exit(1)
    if condition not in VALID_ACTION_CONDITIONS:
        console.print(
            f"[red]✗[/red] Invalid condition '{condition}'. "
            f"Valid: {', '.join(sorted(VALID_ACTION_CONDITIONS))}"
        )
        raise typer.Exit(1)
    if action_type not in VALID_POST_ACTION_TYPES:
        console.print(
            f"[red]✗[/red] Invalid type '{action_type}'. "
            f"Valid: {', '.join(sorted(VALID_POST_ACTION_TYPES))}"
        )
        raise typer.Exit(1)
    if action_type == "add_label" and not add_label and not remove_label:
        console.print("[yellow]⚠[/yellow] Warning: No labels specified for add_label action")
    if action_type == "add_comment" and not body:
        console.print("[yellow]⚠[/yellow] Warning: No body specified for add_comment action")
    data = manager.load_config("pjob", code)
    config = PJobConfig.from_dict(data)
    action = PostExecAction(
        condition=condition,
        type=action_type,
        add_labels=list(add_label) if add_label else [],
        remove_labels=list(remove_label) if remove_label else [],
        repo=repo,
        issue=issue,
        body=body,
    )
    config.spec.actions.post_exec.append(action)
    manager.save_config("pjob", code, config.to_dict())
    console.print(
        f"[green]✓[/green] Action added to '{code}' (index {len(config.spec.actions.post_exec) - 1})"
    )


@actions_app.command("remove")
def actions_remove(
    ctx: typer.Context,
    index: int = typer.Option(..., "--index", help="0-based index of action to remove"),
):
    """Remove a postExec action by index."""
    code = ctx.obj["pjob_code"]
    manager = ConfigManager()
    if not manager.config_exists("pjob", code):
        console.print(f"[red]✗[/red] PJob '{code}' not found")
        raise typer.Exit(1)
    data = manager.load_config("pjob", code)
    config = PJobConfig.from_dict(data)
    actions = config.spec.actions.post_exec
    if index < 0 or index >= len(actions):
        if not actions:
            console.print(f"[red]✗[/red] PJob '{code}' has no actions")
        else:
            console.print(
                f"[red]✗[/red] Invalid index {index}. "
                f"PJob '{code}' has {len(actions)} action(s) (indices 0-{len(actions) - 1})"
            )
        raise typer.Exit(1)
    removed = actions.pop(index)
    manager.save_config("pjob", code, config.to_dict())
    console.print(f"[green]✓[/green] Removed action at index {index} ({removed.type})")
