# Copyright (C) 2026 Frederik Pasch
# SPDX-License-Identifier: Apache-2.0

"""``vast campaign`` -- act on a campaign.

Every verb here goes through the **robovast-service**, which drives the campaign. That is
why they are the client's: acting on a campaign is an HTTP verb and nothing else -- no
kubeconfig, no Kubernetes client, no Docker. The campaign is what these act on, so the
campaign is what names them.

Starting one is not here. A campaign does not exist until it is created, so it cannot be
the address; the project's location can -- ``vast workspace run WORKSPACE [VAST]``. What
IS here is ``rerun``, which starts a campaign from a *past campaign's* record: the other
thing a campaign can be created from, named after its source exactly as ``workspace run``
is.
"""

import json
import sys

import click

from robovast.client.errors import describe_cli_exception, handle_cli_exception
from robovast.client.service_target import echo_target as _echo_target
from robovast.client.service_target import service_client
from robovast.client.tail import tail_rows
from robovast.execution.wait_exit import CampaignWaitExit, documents_exit_codes


@click.group()
def campaign():
    """Act on a campaign: list, watch, stop, read its log, re-run it.

    Every verb drives the robovast-service, so these work the same whichever
    deployment runs the campaign.

    To *start* a campaign from a project, use ``vast workspace run``.
    """


def _sole_running_campaign(client):
    """The one running campaign's id, or None; refuses when several are running.

    Campaigns run in parallel, so a bare ``stop`` is only unambiguous when exactly one
    is live. A refusal, not a bug: the caller's next move is to name the campaign.
    """
    from robovast.client.status import is_running
    from robovast.service.interface import ListCampaignsRequest
    live = [c for c in client.list_campaigns(ListCampaignsRequest(limit=100)).campaigns
            if is_running(c.phase)]
    if not live:
        return None
    if len(live) > 1:
        names = ", ".join(c.campaign_id for c in live)
        raise click.ClickException(
            f"{len(live)} campaigns are running ({names}); pass CAMPAIGN to choose one.")
    return live[0].campaign_id


def _campaign_to_act_on(client, campaign):
    """CAMPAIGN, or else the one running campaign; refuses when there is none to act on."""
    campaign_id = campaign or _sole_running_campaign(client)
    if not campaign_id:
        raise click.ClickException("no campaign is running; pass CAMPAIGN.")
    return campaign_id


@campaign.command()
@click.argument('campaign', metavar='[CAMPAIGN]', required=False, default=None)
def stop(campaign):
    """Ask a running campaign to stop.

    Goes through the robovast-service, which drives the campaign in-process, so the
    stop reaches whatever it is doing and the campaign is published as usual. What it
    leaves behind depends on which work was running; the reply says. A no-op if nothing
    is running.
    """
    try:
        with service_client() as (client, target):
            _echo_target(target)
            campaign_id = campaign or _sole_running_campaign(client)
            if campaign_id is None:
                click.echo("No running campaign found.")
                return
            result = client.stop(campaign_id)
            if result.ok:
                # The service's own reply says which work was stopped and what that
                # leaves; restating it here would be a second answer to one question.
                click.echo(f"Stop requested for '{campaign_id}': {result.message}")
            else:
                raise click.ClickException(result.message or "stop failed")
    # The bare re-raise is deliberate: click handles UsageError/ClickException itself, printing
    # usage and setting the exit code, so they must pass the broad handler below rather than be
    # folded into handle_cli_exception. pylint calls it redundant only because super-linter lints
    # with none of the project's dependencies installed, leaving click's types unresolvable --
    # the same reason .pylintrc already disables import-error.
    # pylint: disable-next=try-except-raise
    except (click.UsageError, click.ClickException):
        raise
    except Exception as e:
        handle_cli_exception(e)


@campaign.command('stop-job')
@click.argument('job_name')
@click.argument('campaign', metavar='[CAMPAIGN]', required=False, default=None)
@click.option('--reason', default=None, metavar='TEXT',
              help='Why you stopped it — stored with the run and shown in the results')
def stop_job(job_name, campaign, reason):
    """Stop ONE running job; the rest of the campaign keeps going.

    For a job that is visibly wedged and will not exit on its own. This is not how a
    campaign is ended -- that is ``vast campaign stop``, which stops all of it.

    Only a *running* job can be stopped. The kill is permanent and recorded: the runs it
    cut short report ``status='killed'`` in the campaign data, with the reason, and count
    as neither passes nor failures.
    """
    try:
        with service_client() as (client, target):
            _echo_target(target)
            campaign_id = _campaign_to_act_on(client, campaign)
            result = client.stop_job(campaign_id, job_name, reason, "cli")
            if result.ok:
                click.echo(f"Stopped job '{job_name}' of '{campaign_id}'. {result.message}")
            else:
                raise click.ClickException(result.message or "stop failed")
    # The bare re-raise is deliberate: click handles UsageError/ClickException itself, printing
    # usage and setting the exit code, so they must pass the broad handler below rather than be
    # folded into handle_cli_exception. pylint calls it redundant only because super-linter lints
    # with none of the project's dependencies installed, leaving click's types unresolvable --
    # the same reason .pylintrc already disables import-error.
    # pylint: disable-next=try-except-raise
    except (click.UsageError, click.ClickException):
        raise
    except Exception as e:
        handle_cli_exception(e)


@campaign.command()
@click.argument('job_name')
@click.argument('campaign', metavar='[CAMPAIGN]', required=False, default=None)
@click.option('--select', 'selection', default="", metavar='A,B',
              help='What to follow -- topic names in the ROS shape; empty lists the topics')
@click.option('--max-seconds', default=30, show_default=True, type=int,
              help='How long to follow before the service ends the tap')
def tap(job_name, campaign, selection, max_seconds):
    """Follow what ONE running job's simulator publishes now, for a bounded time.

    The stream form of the job's state: the simulator's own following command runs in the
    job's simulation container and its lines are printed here as they arrive. In the ROS
    shape that is ``ros2 topic echo`` of the selected topics, and ``ros2 topic list`` for an
    empty selection so you learn what to select.

    This is a probe and is recorded against the run, as ``exec_in_job`` is: a process the
    service started runs in the simulator's container for as long as the tap does. One tap
    per job at a time; a simulator with no following command is refused by name.
    """
    from robovast.service.interface import TapEnd
    try:
        with service_client() as (client, target):
            _echo_target(target)
            campaign_id = _campaign_to_act_on(client, campaign)
            names = [name for name in selection.split(",") if name.strip()]
            for item in client.tap_job(campaign_id, job_name, names, max_seconds=max_seconds,
                                       source="cli"):
                if isinstance(item, TapEnd):
                    if item.timed_out:
                        click.echo(f"tap ended: the {max_seconds}s bound was reached", err=True)
                    elif item.exit_code is None:
                        click.echo("tap ended before the command did", err=True)
                    else:
                        click.echo(f"tap ended: exit code {item.exit_code}", err=True)
                    break
                click.echo(item.line)
    # pylint: disable-next=try-except-raise
    except (click.UsageError, click.ClickException):
        raise
    except Exception as e:
        handle_cli_exception(e)


def _set_scheduling(campaign, *, priority=None, paused=None,
                    what: str = "") -> None:
    """Shared body of the three scheduling verbs: one interface call, one line back.

    Three verbs rather than one taking a mode, because that is how every other campaign
    action reads here -- but one operation behind them, because a rank and a hold are one
    fact about a campaign and setting either must not disturb the other.
    """
    try:
        with service_client() as (client, target):
            _echo_target(target)
            campaign_id = _campaign_to_act_on(client, campaign)
            result = client.set_campaign_scheduling(campaign_id, priority, paused)
            if result.ok:
                click.echo(f"{what} '{campaign_id}'. {result.message}")
            else:
                raise click.ClickException(result.message or "scheduling change failed")
    # pylint: disable-next=try-except-raise
    except (click.UsageError, click.ClickException):
        raise
    except Exception as e:
        handle_cli_exception(e)


# ``ignore_unknown_options`` so a NEGATIVE value is an argument rather than a bad option.
# Demoting is the common case -- moving a long campaign out of the way of a short one -- and
# without this ``priority -1 <id>`` fails on the value it is for, needing a ``--`` nobody
# would guess at.
@campaign.command(context_settings={'ignore_unknown_options': True})
@click.argument('value', type=int)
@click.argument('campaign', metavar='[CAMPAIGN]', required=False, default=None)
def priority(value, campaign):
    """Set which campaign the queue admits first. Higher goes first; 0 is normal.

    For getting a short campaign through while a long one is running: demote the long one
    (a negative VALUE) or promote the short one. Takes effect on the next admission pass, and
    applies to the batches the campaign has not submitted yet as well as the jobs queued now.

    Ordering only -- nothing already running stops. The campaign you demote keeps the runs it
    has and gives up only the slots they release, so no partial run is produced and no results
    are lost. To end a campaign instead, use ``vast campaign stop``.

    Needs a service that queues campaigns against each other; one with no queue refuses.
    """
    _set_scheduling(campaign, priority=value, what="Re-queued")


@campaign.command()
@click.argument('campaign', metavar='[CAMPAIGN]', required=False, default=None)
def pause(campaign):
    """Stop admitting new runs for a campaign; ``resume`` starts them again.

    The runs it has already started finish normally and their results are kept: this holds
    back what is queued, so the campaign drains rather than stopping, and the cluster is free
    for something else within one run's length. It keeps the priority it will resume at.
    """
    _set_scheduling(campaign, paused=True, what="Paused")


@campaign.command()
@click.argument('campaign', metavar='[CAMPAIGN]', required=False, default=None)
def resume(campaign):
    """Admit runs again for a paused campaign, at the priority it was paused at."""
    _set_scheduling(campaign, paused=False, what="Resumed")


@campaign.command()
@click.argument('campaign', metavar='[CAMPAIGN]', required=False, default=None)
@click.option('--follow', '-f', is_flag=True,
              help='Keep printing rows as they are written, until the campaign finishes')
@click.option('--phase', default=None, metavar='PHASE',
              help='One phase only: import, build, plugin install, variation, run, '
                   'postprocessing, share or tables')
@click.option('--min-level', default=None, metavar='LEVEL',
              help='Rows at least this severe: DEBUG, INFO, WARNING, ERROR or CRITICAL')
@click.option('--grep', default=None, metavar='RE',
              help='Rows whose message or logger matches this case-insensitive regex')
@click.option('--json', 'as_json', is_flag=True,
              help='One JSON object per row instead of the rendered line')
def log(campaign, follow, phase, min_level, grep, as_json):
    """Print a campaign's infrastructure log, as rows.

    The same rows the web UI and MCP show -- every phase of the campaign in the order it
    ran, each row ``[PHASE] <time> <LEVEL> <logger>: <message>`` with a continuation line
    indented under it. The filters narrow what is printed; ``--follow`` keeps the stream
    open and prints rows as the service writes them.

    One reader, over HTTP, and no fallback to reading the log from a campaign directory
    when no service answers -- that needs the core installed, takes a path where every
    other verb takes a campaign id, and is a second implementation of "read the log" that
    a client-only install could not reach anyway.
    """
    try:
        with service_client() as (client, target):
            _echo_target(target, err=as_json)
            campaign_id = _campaign_to_act_on(client, campaign)
            filters = {"phase": phase, "min_level": min_level, "grep": grep}
            if follow:
                chunks = client.iter_campaign_log(campaign_id, **filters)
            else:
                chunks = [client.get_campaign_logs(campaign_id, **filters)]
            tail_rows(chunks, click.echo, as_json=as_json)
    # The bare re-raise is deliberate: click handles UsageError/ClickException itself, printing
    # usage and setting the exit code, so they must pass the broad handler below rather than be
    # folded into handle_cli_exception. pylint calls it redundant only because super-linter lints
    # with none of the project's dependencies installed, leaving click's types unresolvable --
    # the same reason .pylintrc already disables import-error.
    # pylint: disable-next=try-except-raise
    except (click.UsageError, click.ClickException):
        raise
    except Exception as e:
        handle_cli_exception(e)


#: How a verdict is shown. The symbols exist so a five-line report can be scanned at a glance;
#: the words stay because a symbol alone is not something anyone can act on or search for.
_VERDICT_MARKS = {
    "ok": ("ok", "green"),
    "upgradable": ("upgradable", "yellow"),
    "unknown": ("unknown", "yellow"),
    "blocked": ("BLOCKED", "red"),
}


def _report_rerunnable(client, label, campaign_id, *, exit_when_blocked):
    """Print the pre-flight for *campaign_id*; return True when it is re-runnable.

    Answers before a retrigger rather than after: config version, host/container protocol,
    recorded images, third-party plugins and asset providers -- all five at once, because they
    fail independently and fixing one to discover the next is the thing this replaces.

    ``unknown`` is not a failure. A campaign recorded before a given field existed cannot say
    what it used, and refusing it on that basis would refuse exactly the old campaigns worth
    re-running.
    """
    _echo_target(label)
    report = client.check_retrigger(campaign_id)

    click.echo(f"campaign: {report.campaign_id}")
    for name, axis in sorted(report.axes.items()):
        word, colour = _VERDICT_MARKS.get(axis.verdict, (axis.verdict, None))
        click.echo(f"  {name:<10} {click.style(word, fg=colour):<20} {axis.detail}")
    click.echo("")
    if report.runnable:
        click.echo(click.style("re-runnable", fg="green")
                   + f" -- vast campaign rerun {report.campaign_id}")
        return True
    click.echo(click.style(f"NOT re-runnable: {', '.join(report.blocking)}", fg="red"))
    if exit_when_blocked:
        sys.exit(1)
    return False


@campaign.command('rerun')
@click.argument('campaign_id')
@click.option('--check', 'check_only', is_flag=True,
              help='Report whether this campaign can be re-run, and launch nothing. '
                   'Costs nothing: it answers from what the campaign recorded. Exits '
                   'non-zero when an axis is genuinely blocked.')
@click.option('--force', is_flag=True,
              help='Ask the service to launch even though the pre-flight reports a blocking '
                   'axis. What is being overridden is printed before the launch. A launch '
                   'record lacking an image digest is not overridden: see --to-workspace.')
@click.option('--to-workspace', 'to_workspace', default='', metavar='NAME',
              help='Do not launch. Materialise the campaign as a workspace with its config '
                   'migrated as far as it could be and a marker at every decision left, to '
                   'finish by hand. For a config no ladder step can carry forward, or a '
                   'campaign whose launch record lacks an image digest: launched from the '
                   'workspace, it resolves and records its images afresh.')
def rerun(campaign_id, check_only, force, to_workspace):  # pylint: disable=redefined-outer-name
    """Launch a NEW campaign from what CAMPAIGN_ID recorded. The source is not modified.

    Reuses the frozen config and exactly the image digests the source's launch recorded --
    every container, the sidecar and the auxiliary helpers -- resolving none of them again, so
    it runs the same code rather than today's. A source whose record lacks any of those
    digests is refused, naming each; --to-workspace rebuilds it for a fresh launch. A config
    older than the current version is migrated into the staging copy; the archived one is left
    exactly as its author wrote it.

    The service runs the pre-flight itself and refuses on a blocking axis, naming what is
    missing -- so a re-run that could only fail in the backend is answered before the launch.
    ``--force`` tells it to proceed anyway, which is worth having for an axis you have decided
    you understand -- every axis but a missing image digest, which leaves nothing to replay.
    """
    try:
        with service_client() as (client, label):
            if check_only:
                _report_rerunnable(client, label, campaign_id, exit_when_blocked=True)
                return
            _echo_target(label)
            if to_workspace:
                _materialize_work_order(client, campaign_id, to_workspace)
                return
            # Read the pre-flight to EXPLAIN the launch, not to gate it: the service runs it
            # again and is what refuses. So this prints the axes a refusal will not mention --
            # the ones that pass with a caveat, and, under --force, the ones being overridden.
            report = client.check_retrigger(campaign_id)
            if force:
                for name in report.blocking:
                    click.echo(click.style(f"  forcing past {name}: ", fg="red")
                               + report.axes[name].detail, err=True)
            for name, axis in sorted(report.axes.items()):
                if axis.verdict in ("upgradable", "unknown"):
                    click.echo(f"note: {name}: {axis.detail}", err=True)
            ref = client.retrigger_campaign(campaign_id, force)
    except Exception as e:  # noqa: BLE001
        handle_cli_exception(e)
        return

    click.echo(f"re-ran {campaign_id} as {ref.campaign_id}")
    if getattr(ref, "note", ""):
        click.echo(f"note: {ref.note}")
    click.echo(f"  next: vast campaign wait {ref.campaign_id}")


def _materialize_work_order(client, campaign_id: str, workspace_name: str):
    """Hand the campaign over as a workspace to finish by hand.

    Separate from the launch path because it is the opposite outcome: nothing is started, and what
    the caller gets is a file with work left in it. Printing the markers here rather than only in
    the service log is the point -- each one is a decision somebody has to make, and they are
    usually in different places in the file.
    """
    result = client.materialize_retrigger_workspace(campaign_id, workspace_name)
    click.echo(f"workspace '{result.workspace_id}' created from {campaign_id}")
    click.echo(f"  {result.config_path}: migrated as far as version {result.reached}")
    if result.capability:
        click.echo(f"  stopped at: {result.capability}")
    if not result.markers:
        click.echo(click.style("  no unresolved markers — validate and launch it normally",
                               fg="green"))
        return
    click.echo(click.style(f"  {len(result.markers)} decision(s) left:", fg="yellow"))
    for marker in result.markers:
        click.echo(f"    {marker.path}: {marker.reason}")
    click.echo("")
    click.echo("This will NOT validate until every marker is resolved, which is deliberate: a "
               "partly-migrated config that loaded would run a different experiment.")
    # The workspace is on the service, so the check is the service's: a local `vast configuration
    # validate` needs the file on this disk and the core installed.
    click.echo(f"  next: resolve them in {result.config_path}, then 'vast workspace validate "
               f"{result.workspace_id} {result.config_path}'")




@campaign.command()
@click.argument('campaign')
@click.option('--interval', default=10.0, show_default=True,
              help='Seconds between status polls.')
@click.option('--timeout', type=float, default=None,
              help='Give up after this many seconds (default: wait indefinitely).')
@documents_exit_codes(CampaignWaitExit)
def wait(campaign, interval, timeout):
    """Block until CAMPAIGN is over; the exit code says how it ended, or why the wait did.

    {exit_codes}

    The service drives every campaign, so its phase *is* the campaign's. Prints each
    phase change as it happens and exits when the campaign reaches a terminal one — past
    postprocessing, not merely past the last run.

    Exists so a *caller* can wait without holding a request open, and is why the MCP
    offers no campaign-wait tool: an agent harness can background this command and be
    notified when it exits, hours or days later, where a blocking tool call would occupy
    the conversation for as long as the campaign ran — and still not outlive the session.
    The loop itself is ``wait_for_campaign_status`` in ``robovast.execution.campaign_wait``,
    shared with every other surface that waits.

    **A stall ends the wait too** (``STALLED``), because a stalled campaign never reaches a
    terminal phase: it holds ``running`` for its whole life, so a waiter that stopped only
    on terminality would never return and nobody would be told. The verdict is
    ``stall_report``'s (``robovast.client.status``), not a second opinion computed here.

    **An ``error``-level health finding ends it too** (``HEALTH_FINDING``), and earlier: a
    stall is only visible once a run is past its declared budget, and needs one to have been
    declared at all, while a simulator saying "sim time is not advancing" is true within a
    minute and needs no budget. Whatever a finding means is the simulator's business -- this reads one
    word, ``level``, and passes the rest through.

    Only a **new** stall or a **new** finding exits. A campaign already stalled when this
    command starts is not news -- whoever ran it has just been told -- and exiting on the
    first poll would make ``vast campaign wait`` unusable for exactly the state it reports: the message
    says to re-run it after diagnosing, and a fresh waiter would exit immediately, forever. So
    the first observation is recorded and only a rising edge stops the wait; for findings the
    edge is per ``check``, so one check firing repeatedly is one exit and not a stream.
    """
    from robovast.client.status import (HEALTH_NEXT_STEP, Phase, error_findings,
                                        finding_summary, is_terminal, stall_report)
    from robovast.execution.campaign_wait import wait_for_campaign_status
    from robovast.execution.poll_health import PollsStopped

    seen = {"stalled": None, "checks": None}
    fired: dict = {}

    def stop_when(current):
        # Both edges are taken every poll, whichever ends up firing: a baseline that moved only on
        # the branch that was reached would let the other one exit on a condition it inherited.
        stalled = stall_report(current).get("stalled") is True
        previous, seen["stalled"] = seen["stalled"], stalled
        findings = error_findings(current)
        baseline = seen["checks"]
        if baseline is None:
            # The baseline poll. Whatever a simulator is already complaining about is the state the
            # caller was just told to come back from, so it cannot be what sends them away again.
            seen["checks"] = {f.check for f in findings}
        else:
            # A finding first when both are true, matching `campaign_report.campaign_next_step`: it names a fault
            # class ("sim time is not advancing") where a stall says only "nothing finished in
            # time".
            fresh = [f for f in findings if f.check not in baseline]
            if fresh:
                fired["finding"] = fresh[0]
                return True
        return stalled and previous is False

    try:
        with service_client() as (client, label):
            _echo_target(label)
            status = wait_for_campaign_status(
                campaign, client=client, interval=interval, timeout=timeout,
                feedback=click.echo, stop_when=stop_when)
    except TimeoutError as e:
        # Not a failure of the campaign, which is still running: the caller asked to stop
        # waiting. A distinct exit code keeps the two apart for a script branching on it.
        click.echo(str(e), err=True)
        raise SystemExit(CampaignWaitExit.STOPPED_WAITING) from e
    except PollsStopped as e:
        # Same category -- the wait ended, the campaign did not -- so the same code, but
        # the message must not read as a campaign problem: nothing is known about the
        # campaign here, because nothing answered.
        click.echo(str(e), err=True)
        raise SystemExit(CampaignWaitExit.STOPPED_WAITING) from e
    except Exception as e:  # noqa: BLE001
        handle_cli_exception(e)
        return
    if not is_terminal(status.phase):
        # stop_when fired: the campaign is alive, and something about it is worth stopping a
        # wait for. Distinct from every other exit here, all of which mean the campaign is over
        # or unreachable -- and the message has to say so, or "the waiter returned" reads as
        # "the run ended".
        finding = fired.get("finding")
        if finding is not None:
            click.echo(f"{campaign}: {finding_summary(finding)}", err=True)
            # Said before anything else about what to do: a waiter stopping must never read as
            # a run stopping, and this exit is reached by *reading* a run, with a fixed
            # read-only command the service chose. Nothing touched the job.
            click.echo(f"{campaign}: the run was NOT touched — this is what the run's own "
                       f"simulator reported about itself.", err=True)
        else:
            click.echo(f"{campaign}: {stall_report(status).get('stall_reason', 'no progress')}",
                       err=True)
        click.echo(
            f"{campaign}: the campaign is STILL RUNNING and nothing is waiting on it now. "
            f"When you are done diagnosing, background `vast campaign wait {campaign}` again, or "
            f"end it with `vast campaign stop {campaign}`.", err=True)
        if finding is not None:
            # A check the simulator says it did NOT run, reported here and only here in the wait:
            # this exit means one check fired, and a reader is entitled to know which others
            # reached no verdict before concluding that the rest of the run is fine.
            for note in status.health_skipped or []:
                click.echo(f"{campaign}: check did not run — {note}", err=True)
            # The stall message carries its ladder inside `stall_reason`; a finding has no such
            # sentence of its own. Deliberately NOT the stall's step, which reused to send a
            # reader off to ask what the job was doing -- the question this finding just answered.
            click.echo(f"{campaign}: next: {HEALTH_NEXT_STEP}", err=True)
            raise SystemExit(CampaignWaitExit.HEALTH_FINDING)
        raise SystemExit(CampaignWaitExit.STALLED)
    click.echo(f"{campaign}: {status.phase}")
    if status.phase == Phase.UNKNOWN:
        # `unknown` is terminal, so the wait ends -- but it does not mean the campaign
        # failed. The service has no phase for this id at all: either it is a typo, or the
        # campaign died before it ever wrote to the store. FAILED would read as "the campaign
        # ran and failed", sending the caller to look for a failure that never happened. A
        # code of its own, because a script branches on it.
        click.echo(
            f"{campaign}: the service knows no phase for this campaign — check the id, "
            f"or see 'vast campaign log {campaign}' if it died before recording one.",
            err=True)
        raise SystemExit(CampaignWaitExit.NO_PHASE)
    if status.error:
        click.echo(f"{campaign}: {status.error}", err=True)
    if status.postprocessing_error:
        # A campaign whose runs passed but whose postprocessing failed still *finished*;
        # saying only "finished" here would send the caller looking for CSVs that a
        # successful exit code promised and nothing produced.
        click.echo(f"{campaign}: postprocessing failed: {status.postprocessing_error}",
                   err=True)
    raise SystemExit(CampaignWaitExit.FINISHED if status.phase == Phase.FINISHED
                     else CampaignWaitExit.FAILED)




@campaign.command('list')
@click.option('--limit', type=int, default=20, show_default=True,
              help='How many to show, in the listed order.')
@click.option('--sort', 'sort_key', type=click.Choice(['recent', 'size']), default='recent',
              show_default=True,
              help='Order by when a campaign ended (started, while live) or by its results '
                   'size. Live campaigns lead either way.')
@click.option('--desc/--asc', 'descending', default=True, show_default=True,
              help='Newest or largest first, or the reverse. A campaign with no size is '
                   'listed last either way.')
@click.option('--json', 'as_json', is_flag=True,
              help='Print the listing as one JSON object, the fields the MCP '
                   'list_campaigns tool returns.')
def list_cmd(limit, sort_key, descending, as_json):
    """List campaigns this service knows about: live ones first, then newest first.

    The size column is what the results occupy, measured once when the campaign ended;
    ``-`` means none is recorded (a campaign still running, or one never measured).
    ``description`` is what tells two same-day ``<name>-<timestamp>`` ids apart, which is
    why the launch verbs ask for one. A live campaign's standing with the queue follows its
    phase when it is not the default -- ``prio +2``, ``paused`` -- because a held campaign
    making no progress is otherwise indistinguishable here from a wedged one.

    ``--json`` prints ``{campaigns, total, offset}`` on stdout and the target on stderr.
    """
    from robovast.client.campaign_report import \
        campaign_listing  # pylint: disable=import-outside-toplevel
    from robovast.client.progress import fmt_size  # pylint: disable=import-outside-toplevel
    try:
        from robovast.service.interface import \
            ListCampaignsRequest  # pylint: disable=import-outside-toplevel

        with service_client() as (client, label):
            _echo_target(label, err=as_json)
            listing = campaign_listing(client, ListCampaignsRequest(
                limit=limit, sort=sort_key, order='desc' if descending else 'asc'))
    except Exception as e:  # noqa: BLE001
        handle_cli_exception(e)
        return

    if as_json:
        click.echo(json.dumps(listing))
        return
    listed = listing["campaigns"]

    if not listed:
        click.echo("no campaigns")
        return
    width = max(len(c["campaign_id"]) for c in listed)
    # Two columns of their own, each as wide as the widest value in this listing and each
    # absent when no campaign has one: descriptions that line up are what makes the listing
    # scannable, and a marker on some rows only would step every one of them along.
    sizes = [fmt_size(c["results_bytes"]) if "results_bytes" in c else "-" for c in listed]
    size_width = max(len(s) for s in sizes)
    standings = {c["campaign_id"]: _queue_standing(c) for c in listed}
    mark = max(len(t) + 3 for t in standings.values()) if any(standings.values()) else 0
    # A search that ended before its last stage says where, so `finished` is not read as a
    # campaign that ran its whole line.
    phases = {c["campaign_id"]: c["status"] + (f" at {c['ended_at_stage']}"
                                               if c.get("ended_at_stage") else "")
              for c in listed}
    phase_width = max(12, *(len(p) for p in phases.values()))
    for summary, size in zip(listed, sizes):
        standing = standings[summary["campaign_id"]]
        phase = phases[summary["campaign_id"]]
        click.echo(f"  {summary['campaign_id']:<{width}}  {phase:<{phase_width}} "
                   + f"{size:>{size_width}}  "
                   + f"{f'[{standing}]' if standing else '':<{mark}}"
                   + f"{summary.get('description', '')}")


def _queue_standing(entry: dict) -> str:
    """A listing entry's rank and hold as a row shows them, or ``""`` at the default.

    The same labels the web UI's campaign card carries. Omitted at the default because a
    ``prio 0`` on every row says nothing. The service reports both only while the campaign
    is live, so a finished row never carries them.
    """
    parts = []
    if entry.get("priority"):
        parts.append(f"prio {entry['priority']:+d}")
    if entry.get("paused"):
        parts.append("paused")
    return ", ".join(parts)


@campaign.command('status')
@click.argument('campaign', metavar='[CAMPAIGN]', required=False, default=None)
@click.option('--json', 'as_json', is_flag=True,
              help='Print the status as one JSON object, the fields the MCP '
                   'get_campaign_status tool returns.')
def status_cmd(campaign, as_json):  # pylint: disable=redefined-outer-name
    """Print a campaign's phase and progress once, and exit.

    The single-read counterpart to ``vast campaign wait``: use this for a campaign you are
    not waiting on. Waiting is a separate verb because it can take days, and holding a
    request open for that is a different thing from asking once.

    Both forms read one report: the lines here are drawn from it, and ``--json`` prints the
    whole of it -- stall verdict, health findings, postprocessing, ``next_step`` -- on stdout,
    with the target on stderr.
    """
    from robovast.client.campaign_report import \
        status_report  # pylint: disable=import-outside-toplevel
    try:
        with service_client() as (client, label):
            _echo_target(label, err=as_json)
            campaign_id = _campaign_to_act_on(client, campaign)
            report = status_report(client, campaign_id)
    except Exception as e:  # noqa: BLE001
        handle_cli_exception(e)
        return

    if as_json:
        click.echo(json.dumps(report))
        return
    click.echo(f"  campaign  {campaign_id}")
    click.echo(f"  phase     {report['status']}")
    stage = report.get("search_stage")
    stop = report.get("stop") or {}
    if "stage" in stop:
        # Before the phase is read as the whole story: `finished` here ran part of the line.
        line = f"at stage {stop['idx'] + 1}/{stop['of']} {stop['stage']} ({stop.get('rule')})"
        click.echo(f"  ended     {line}: {stop.get('reason')}")
    elif stage and stage.get("of", 1) > 1:
        click.echo(f"  stage     {stage['idx'] + 1}/{stage['of']} {stage['name']}")
    if report["batch_runs_total"]:
        click.echo(f"  runs      {report['batch_runs_done']} / {report['batch_runs_total']}")
    # Only when it happened. A campaign short of a machine is slower than its plan and says so
    # nowhere else while it runs, so the one-read status is where a reader meets it.
    for node_id, why in sorted(report.get("nodes_skipped", {}).items()):
        click.echo(f"  left out  {node_id} — {why}")
    if report.get("next_step"):
        click.echo(f"  next      {report['next_step']}")


@campaign.command('import')
@click.argument('archive', type=click.Path(exists=True, dir_okay=False))
@click.option('--force', is_flag=True, help='Replace a campaign of the same id already there.')
@click.option('--rebuild-store', is_flag=True,
              help='Reconstruct campaign.db from the results tree (the recovery for a corrupt one).')
def import_cmd(archive, force, rebuild_store):
    """Take a campaign archive into the service, and postprocess it if it needs it.

    ARCHIVE is a ``.tar.gz`` on *this* machine -- one ``vast campaign download`` or ``vast
    share download`` produced, or a colleague sent. It is uploaded to the service and
    imported there, so the campaign lands where the web UI and every other client can see
    it; the file itself is never deleted, it is yours.

    Importing is more than extracting: listings and the web UI answer from ``campaign.db``,
    not from the results tree, so a campaign that is only unpacked is invisible. And when
    the archive is a **raw** one -- carrying no postprocessing record, which is what the
    share holds and what ``vast campaign download --raw`` writes -- postprocessing is chained
    automatically: the campaign's own steps and the campaign-end pass. A downloaded archive
    carries its built tables, used as they are where this service's decoder wrote them the
    same way; any other table is built from the records the first time something names it,
    so a query answers as soon as the import lands.

    Long-running, so it returns once the import is under way: the campaign appears
    immediately at phase ``importing``. Watch it with ``vast campaign wait <campaign-id>``,
    or in the campaign view.

    It creates a campaign, which is why it is here and not in ``vast results``: an upload
    and one HTTP call, needing nothing of the local half of the tool, so a client-only
    install can import into the service it talks to.
    """
    from pathlib import Path  # pylint: disable=import-outside-toplevel

    from robovast.client.progress import fmt_size  # pylint: disable=import-outside-toplevel
    from robovast.service.interface import \
        ImportCampaignRequest  # pylint: disable=import-outside-toplevel
    from robovast.service.project_push import \
        push_campaign_archive  # pylint: disable=import-outside-toplevel

    path = Path(archive)
    try:
        with service_client() as (client, label):
            _echo_target(label)
            click.echo(f"uploading {path.name} ({fmt_size(path.stat().st_size)}) ...")
            staged = push_campaign_archive(client, path)
            ref = client.import_campaign(ImportCampaignRequest(
                archive_path=staged, force=force, rebuild_store=rebuild_store))
    except Exception as e:  # noqa: BLE001
        handle_cli_exception(e)
        return

    click.echo(f"✓ importing {ref.campaign_id}")
    if ref.note:
        click.echo(f"  {ref.note}")
    click.echo(f"  next: vast campaign wait {ref.campaign_id}")


@campaign.command('postprocess')
@click.argument('campaign', metavar='[CAMPAIGN]', required=False, default=None)
@click.option('--force', '-f', is_flag=True,
              help="Clear the campaign's built tables first, so what it declares is built "
                   "again from its records.")
@click.option('--replay', is_flag=True,
              help="Clear the campaign's built tables and build every table its records can "
                   "give, for every run, before the campaign-end pass.")
@click.option('--skip', 'skip_plugins', multiple=True, metavar='PLUGIN',
              help='Skip a postprocessing plugin (repeatable).')
def postprocess_cmd(campaign, force, replay, skip_plugins):
    """(Re)run analysis postprocessing for CAMPAIGN.

    Runs the campaign's own postprocessing steps, builds the tables it declares, grades it
    with its health checks and writes its provenance record -- on the service that holds
    it. Mirrors the web "Retrigger postprocessing" action and the MCP ``run_postprocessing``
    tool, so all three drive one implementation.

    ``--replay`` builds every table the records can give rather than the declared ones: the
    rows a live watcher wrote as the runs went, built again from the records.

    **Dispatched, not awaited.** The campaign re-enters its ``postprocessing`` phase and
    this returns -- follow it with ``vast campaign wait CAMPAIGN``. A second run is refused
    while one is in flight.
    """
    from robovast.service.interface import \
        RunPostprocessingRequest  # pylint: disable=import-outside-toplevel
    try:
        with service_client() as (client, label):
            _echo_target(label)
            campaign_id = _campaign_to_act_on(client, campaign)
            res = client.run_postprocessing(RunPostprocessingRequest(
                campaign_id=campaign_id, force=force, replay=replay, skip=list(skip_plugins)))
    except Exception as e:  # noqa: BLE001
        handle_cli_exception(e)
        return
    if not res.ok:
        raise click.ClickException(res.message or "postprocessing failed")
    click.echo(f"✓ {res.message or 'postprocessing started'}")
    click.echo(f"  next: vast campaign wait {campaign_id}")


@campaign.group('tables')
def tables_group():
    """A campaign's tables: built from its records the first time something names them."""


@tables_group.command('build')
@click.argument('campaign', metavar='CAMPAIGN')
@click.option('--table', 'tables', multiple=True, metavar='TABLE',
              help='Build only this table (repeatable); every table when omitted.')
def tables_build_cmd(campaign, tables):
    """Build CAMPAIGN's tables for every run now, in the background.

    Never needed for an answer: a table is built the first time a query, a panel or an
    export names it. This moves that cost to now, for a campaign about to be analyzed at
    length; --table keeps a large campaign from paying for tables it will not read.
    Progress is in the campaign log's TABLES section.
    """
    from robovast.service.interface import \
        BuildCampaignTablesRequest  # pylint: disable=import-outside-toplevel
    try:
        with service_client() as (client, label):
            _echo_target(label)
            res = client.build_campaign_tables(BuildCampaignTablesRequest(
                campaign_id=campaign, tables=list(tables)))
    except Exception as e:  # noqa: BLE001
        handle_cli_exception(e)
        return
    click.echo(f"✓ {res.message}")
    click.echo(f"  follow: vast campaign log {campaign}")


@tables_group.command('clear')
@click.argument('campaign', metavar='CAMPAIGN')
def tables_clear_cmd(campaign):
    """Remove CAMPAIGN's built tables to free storage; each is built again on use."""
    try:
        with service_client() as (client, label):
            _echo_target(label)
            res = client.clear_campaign_tables(campaign)
    except Exception as e:  # noqa: BLE001
        handle_cli_exception(e)
        return
    click.echo(f"✓ cleared {res.freed_bytes // (1024 * 1024)} MiB of {campaign}'s tables")


@campaign.command('delete')
@click.argument('campaigns', metavar='CAMPAIGN...', nargs=-1, required=True)
@click.option('--yes', '-y', is_flag=True, help='Skip the confirmation prompt.')
def delete_cmd(campaigns, yes):
    """Permanently delete one or more CAMPAIGNs wholesale.

    Removes each campaign's directory under the service's results root, plus, on a cluster
    service, any leftover Kubernetes Jobs. This is the full "forget this campaign" action;
    ``vast share remove`` only touches the external share, which this command leaves
    untouched.

    Each campaign is deleted or refused on its own, and reported on its own line: the
    service refuses one that is still running (stop it first) and an id that is not a
    campaign id, and deletes the rest. The exit status is non-zero if any campaign was not
    fully deleted. An id that has nothing left here counts as deleted. This is
    irreversible.
    """
    from robovast.service.interface import \
        DeleteCampaignsRequest  # pylint: disable=import-outside-toplevel

    ids = list(dict.fromkeys(campaigns))
    prompt = (f"Permanently delete campaign '{ids[0]}'?" if len(ids) == 1 else
              f"Permanently delete {len(ids)} campaigns ({', '.join(ids)})?")
    if not yes and not click.confirm(f"{prompt} This cannot be undone."):
        click.echo("Aborted.")
        return
    try:
        with service_client() as (client, label):
            _echo_target(label)
            res = client.delete_campaigns(DeleteCampaignsRequest(campaign_ids=ids))
    except Exception as e:  # noqa: BLE001
        handle_cli_exception(e)
        return
    failed = 0
    for entry in res.results:
        if entry.ok:
            click.echo(f"✓ {entry.message}")
        else:
            failed += 1
            click.echo(f"✗ {entry.campaign_id}: {entry.message}", err=True)
    if failed:
        raise click.ClickException(
            f"{failed} of {len(res.results)} campaign(s) were not fully deleted.")


@campaign.command('download')
@click.argument('campaigns', metavar='CAMPAIGN...', nargs=-1, required=True)
@click.option('--output', '-o', 'output', default=None, type=click.Path(file_okay=False),
              help='Directory to write the archives into [default: the current directory]')
@click.option('--force', '-f', is_flag=True,
              help='Overwrite an archive (or, with --extract, a directory) of the same name '
                   'that is already here')
@click.option('--extract', 'extract', is_flag=True,
              help='Extract while downloading into <output>/<campaign-id>/ and keep no '
                   'archive: the tree robovast-data opens, in one step')
@click.option('--raw', 'raw', is_flag=True,
              help='The records alone: no built tables and nothing postprocessing produced '
                   '(<campaign-id>.raw.tar.gz); an import postprocesses it afresh')
def download_cmd(campaigns, output, force, extract, raw):
    """Download campaign archives from the service, one ``.tar.gz`` each.

    That is the whole command: it fetches ``<campaign-id>.tar.gz`` and stops. Nothing is
    extracted, no results directory is written into, and no state is kept about what you
    already have -- the archive is yours, to keep, copy, unpack, or hand back with ``vast
    campaign import``. With ``--extract`` you name the destination instead: the archive is
    unpacked as it streams into ``<output>/<campaign-id>/`` and never written to disk, which
    is the shape ``robovast-data`` and a notebook open.

    The archive is the campaign as the service holds it: its records, what postprocessing
    derived, and its built tables, so a notebook or ``robovast-data`` opens it without
    building anything. ``--raw`` downloads the records alone, as
    ``<campaign-id>.raw.tar.gz``: no tables and nothing postprocessing recorded producing,
    so ``vast campaign import`` postprocesses it afresh. The share's copy, taken before
    postprocessing, is a different system with different credentials: ``vast share
    download``.

    A campaign that is **still running** downloads too, and lands as
    ``<campaign-id>.incomplete.tar.gz`` -- runs that had not finished are simply not in it.
    The service names that file, so the name cannot disagree with what is inside.

    Writes into the current directory unless ``-o`` says otherwise -- an archive is a
    file, not a results tree, so a results directory is the wrong home for it.

    One campaign that fails does not stop the others: each is reported on its own line, the
    exit summary counts what landed, and the command exits 1 when any campaign did not. A
    thin single-archive copy cannot do several, resume past a failure, or show progress on
    a multi-gigabyte transfer, so this is the one implementation.
    """
    import time  # pylint: disable=import-outside-toplevel
    from pathlib import Path  # pylint: disable=import-outside-toplevel

    from robovast.client.progress import (  # pylint: disable=import-outside-toplevel
        fmt_size, make_transfer_progress_callback)
    from robovast.service.project_push import (  # pylint: disable=import-outside-toplevel
        download_campaign_archive, extract_campaign_archive)

    out_dir = Path(output) if output else Path.cwd()
    out_dir.mkdir(parents=True, exist_ok=True)

    written = skipped = failed = 0
    try:
        with service_client() as (client, label):
            click.echo(f"Downloading {len(campaigns)} campaign archive(s) from {label} ...")
            for campaign_id in campaigns:
                name = f"{campaign_id}.raw" if raw else campaign_id
                dest = out_dir / (name if extract else f"{name}.tar.gz")
                if dest.exists() and not force:
                    click.echo(f"  {dest.name}  already here, skipping "
                               "(use --force to re-download)")
                    skipped += 1
                    continue
                start = time.monotonic()
                try:
                    # The service may name it something else -- an incomplete campaign is
                    # marked in the name -- so what landed is what gets reported, not what
                    # was asked for.
                    progress = make_transfer_progress_callback(campaign_id, start)
                    if extract:
                        dest = Path(extract_campaign_archive(client, campaign_id, str(out_dir),
                                                             progress_callback=progress,
                                                             raw=raw))
                    else:
                        dest = Path(download_campaign_archive(client, campaign_id, str(dest),
                                                              progress_callback=progress,
                                                              raw=raw))
                # Ahead of the broad handler below, which would otherwise swallow click's
                # own control flow and report a usage error as an unexpected failure.
                except (click.UsageError, click.ClickException):  # pylint: disable=try-except-raise
                    raise
                except Exception as exc:  # noqa: BLE001
                    sys.stdout.write("\n")
                    click.echo(f"  {campaign_id}  ✗  {describe_cli_exception(exc)}", err=True)
                    failed += 1
                    continue
                finally:
                    sys.stdout.write("\n")
                    sys.stdout.flush()
                size = (sum(p.stat().st_size for p in dest.rglob("*") if p.is_file())
                        if dest.is_dir() else dest.stat().st_size)
                click.echo(f"  {campaign_id}  ✓  {fmt_size(size)} "
                           f"in {time.monotonic() - start:.0f}s  ->  {dest}")
                written += 1
    # pylint: disable-next=try-except-raise
    except (click.UsageError, click.ClickException):
        raise
    except Exception as e:
        handle_cli_exception(e)
        return

    click.echo()
    parts = [f"✓ Downloaded {written} {'campaign(s)' if extract else 'archive(s)'}"]
    if skipped:
        parts.append(f"{skipped} skipped")
    if failed:
        parts.append(f"{failed} failed")
    click.echo("  ".join(parts))
    if failed:
        raise click.ClickException(
            f"{failed} of {len(campaigns)} campaign(s) did not download; see above.")


@campaign.command('export')
@click.argument('campaign_id', metavar='CAMPAIGN')
@click.option('--tables', 'tables', default=None, metavar='A,B',
              help='Tables to write, by their query names [default: every table the '
                   'records can give]. `runs` is always written.')
@click.option('--format', 'fmt', default='parquet',
              type=click.Choice(['parquet', 'csv']), show_default=True,
              help='One file per table: parquet (the tables as they are) or CSV.')
@click.option('--bags', default='none',
              type=click.Choice(['none', 'live', 'mcap', 'sqlite3']), show_default=True,
              help="Which recordings ship: none; each run's bag as recorded (live); each "
                   "run's whole bag, the simulator's part its recording gives written and "
                   "merged in (mcap); or that with every rosbag2 bag in sqlite3 storage.")
@click.option('--run', 'runs', multiple=True, metavar='CONFIG/RUN',
              help='Ship the recordings of this run only; repeatable [default: every run]. '
                   'Refused with --bags none.')
@click.option('--no-records', 'records', flag_value=False, default=True,
              help="Leave the campaign's records out: campaign.db, _config/, _execution/ "
                   "and every run's own files ship by default.")
@click.option('--output', '-o', 'output', default=None, type=click.Path(dir_okay=False),
              help='Where to write the file [default: <campaign>-export-<id>.tar.gz here]')
def export_cmd(campaign_id, tables, fmt, bags, runs, records, output):
    """Export CAMPAIGN as one ``.tar.gz``: its tables as files, its records, its bags.

    The service builds the export -- every table it names for every run, then the file --
    and this waits for it, downloads it and prints where it landed. For a laptop analysis
    or a hand-off: a parquet export opens with pandas or DuckDB directly, and the records
    beside it open with ``robovast-data``. ``vast campaign download`` is the other thing:
    the campaign as the service holds it, with no table in it.
    """
    import time  # pylint: disable=import-outside-toplevel
    from pathlib import Path  # pylint: disable=import-outside-toplevel

    from robovast.client.progress import (  # pylint: disable=import-outside-toplevel
        fmt_size, make_transfer_progress_callback)
    from robovast.service.interface import ExportRequest  # pylint: disable=import-outside-toplevel
    from robovast.service.project_push import \
        download_campaign_export  # pylint: disable=import-outside-toplevel

    request = ExportRequest(
        tables=[t.strip() for t in tables.split(',') if t.strip()] if tables is not None else None,
        format=fmt, bags=bags, runs=list(runs) or None, records=records)
    try:
        with service_client() as (client, label):
            _echo_target(label)
            ref = client.create_export(campaign_id, request)
            click.echo(f"Export {ref.export_id} of {campaign_id} started ...", err=True)
            start = time.monotonic()
            while True:
                status = client.get_export_status(campaign_id, ref.export_id)
                if status.done:
                    break
                written = len(status.tables)
                click.echo(f"  {time.monotonic() - start:.0f}s  {written} table(s) written"
                           f"{_bags_line(status.bags)}", err=True)
                time.sleep(2)
            if status.error:
                raise click.ClickException(f"export {ref.export_id} failed: {status.error}")
            dest = Path(output) if output else \
                Path.cwd() / f"{campaign_id}-export-{ref.export_id}.tar.gz"
            landed = download_campaign_export(
                client, campaign_id, ref.export_id, str(dest),
                progress_callback=make_transfer_progress_callback(campaign_id, start))
            sys.stdout.write("\n")
    # pylint: disable-next=try-except-raise
    except (click.UsageError, click.ClickException):
        raise
    except Exception as e:  # noqa: BLE001
        handle_cli_exception(e)
        return
    size = Path(landed).stat().st_size
    click.echo(f"  {len(status.tables)} table(s), {fmt_size(size)}{_bags_line(status.bags)}",
               err=True)
    for key, why in sorted(((status.bags.failed if status.bags else {}) or {}).items()):
        click.echo(f"  bag of {key}: as recorded, since its whole bag could not be written: "
                   f"{why}", err=True)
    for key, what in sorted(((status.bags.incomplete if status.bags else {}) or {}).items()):
        click.echo(f"  bag of {key} lacks: {what}", err=True)
    click.echo(landed)


def _bags_line(bags) -> str:
    """``, bags: 37/1000 runs written (2 failed)`` while an export writes whole bags."""
    if not bags:
        return ""
    failed = f" ({len(bags.failed)} failed)" if bags.failed else ""
    return f", bags: {bags.written}/{bags.runs} runs written{failed}, {bags.stage}"
