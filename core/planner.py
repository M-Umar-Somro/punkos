"""
M4: Strategic Planning System
The agent loop that ties everything together.

Week 1 features:
- Perceive → Reason → Safety → Execute loop
- Per-step decisions
- Console confirmation for HIGH/MEDIUM risk
- Step limit + consecutive failure detection

Week 2 features:
- Upfront task plan: ask LLM for a 3-8 step plan before execution starts
- Plan-aware execution: each step decision sees the full plan + which step is current
- Self-healing replan: when stuck, ask the LLM for a different approach
- Task history persistence to SQLite
- Pluggable callbacks for UI integration (logs, status, confirmations)
"""
from __future__ import annotations

import os
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Optional

from .perception import VisualPerceptionEngine
from .reasoning import ReasoningCore, NextAction, PlanStep, TaskPlan
from .controller import DesktopController, ExecutionResult
from .chrome_profiles import (chrome_action_restriction, chrome_window_matches,
                              recover_chrome_focus)
from .safety import SafetySystem, RiskAssessment, RiskLevel, cli_confirm
from .history import TaskHistoryStore, TaskRecord
from .router import ExecutionMode, RoutingDecision, requests_controlled_browser, route
from .agent_checks import AttemptGuard, observation, verify_completion, mouse_only, redundant_calculator_input, misplaced_save_action, desktop_attempt_signature, misplaced_document_edit, protected_source_save, open_file_dialog, unfinished_replacement_save
from .agent_checks import requested_editor_replacement
from .intent import TOOLS, Turn, interpret, resolved_request
from .sensitive_content import contains_credentials


@dataclass
class TaskResult:
    task_id: str
    success: bool
    final_message: str
    steps_taken: int
    plan: Optional[TaskPlan]
    history: list[dict] = field(default_factory=list)
    duration_seconds: float = 0.0
    execution_mode: str = "DESKTOP"
    routing_reason: str = ""
    learning: Optional[str] = None
    metrics: dict = field(default_factory=dict)


# Type aliases for callbacks (used by the UI in week 3)
LogCallback = Callable[[str], None]
StatusCallback = Callable[[str], None]
ConfirmCallback = Callable[[NextAction, RiskAssessment], bool]
PlanCallback = Callable[[TaskPlan], None]
StepCallback = Callable[[int, NextAction, ExecutionResult], None]
PerceiveCallback = Callable[[object, Optional[int]], None]   # (ScreenState, target_tag)


class StrategicPlanner:
    """The main agent loop with upfront planning and self-healing."""

    def __init__(
        self,
        perception: VisualPerceptionEngine,
        reasoning: ReasoningCore,
        controller: DesktopController,
        safety: SafetySystem,
        history_store: Optional[TaskHistoryStore] = None,
        max_steps: int = 15,
        max_consecutive_failures: int = 3,
        step_delay: float = 0.6,
        use_planning_phase: bool = True,
        use_memory_recall: bool = False,
        # Optional subsystems. All default to None so the planner still runs
        # standalone — the integration tests construct it without any of them.
        memory=None,              # M11 ProceduralMemory
        learner=None,             # M10 ContinuousLearner
        plugins=None,             # M8  PluginRegistry
        sandbox=None,             # M9  SandboxExecutor
        web_agent=None,           # M7  WebAgent
        audit_log=None,           # M9  AuditLog
        on_log: Optional[LogCallback] = None,
        on_status: Optional[StatusCallback] = None,
        on_confirm: Optional[ConfirmCallback] = None,
        on_plan_ready: Optional[PlanCallback] = None,
        on_step_complete: Optional[StepCallback] = None,
        on_perceive: Optional[PerceiveCallback] = None,
        desktop_handoff=None,
        planning_mode='always',
        max_task_seconds=600,
        file_search=None,
        interpret_intent=False,
        previous_turn: Optional[Turn] = None,
    ):
        self.perception = perception
        self.reasoning = reasoning
        self.controller = controller
        self.safety = safety
        self.history_store = history_store
        self.max_steps = max_steps
        self.max_consecutive_failures = max_consecutive_failures
        self.step_delay = step_delay
        self.use_planning_phase = use_planning_phase
        self.use_memory_recall = use_memory_recall
        self.memory = memory
        self.learner = learner
        self.plugins = plugins
        self.sandbox = sandbox
        self.web_agent = web_agent
        self.file_search = file_search
        self.interpret_intent = interpret_intent
        self.previous_turn = previous_turn
        self.last_turn: Optional[Turn] = None
        self._verified_app = ''
        self.audit_log = audit_log
        self.desktop_handoff = desktop_handoff
        self.planning_mode = planning_mode
        self.max_task_seconds = max(1, float(max_task_seconds))
        self._deadline = None
        self._stop_message = 'User stopped task'

        self.on_log = on_log or print
        self.on_status = on_status or (lambda _s: None)
        self.on_confirm = on_confirm or cli_confirm
        self.on_plan_ready = on_plan_ready or (lambda _p: None)
        self.on_plan_progress = lambda _index, _status: None
        self.on_step_complete = on_step_complete or (lambda _i, _a, _r: None)
        self.on_perceive = on_perceive or (lambda _state, _target: None)

        self._stop_requested = False

    def request_stop(self):
        """Called by the UI's emergency stop button."""
        self._stop_requested = True

    def is_stopped(self):
        if not self._stop_requested and self._deadline is not None and time.monotonic() >= self._deadline:
            self._stop_requested = True
            self._stop_message = 'Task time limit exceeded'
        return self._stop_requested

    def _set_status(self, status: str):
        self.on_status(status)
        self.on_log(f"[{status}]")

    def run(self, goal: str) -> TaskResult:
        self.last_turn = self.previous_turn
        self._verified_app = ''
        if (re.search(r'\bgmail\b', goal, re.I)
                and re.search(r'\b(?:enter|type|paste)\s+["\x27]?TEST_EMAIL\b', goal, re.I)
                and re.search(r'\b(?:recipient|draft|composer)\b', goal, re.I)):
            message = 'Replace TEST_EMAIL with the actual test recipient address before running this Gmail draft task. No application input was issued.'
            task_id = uuid.uuid4().hex[:12]
            duration = 0.0
            self._record_history(task_id, goal, None, [], False, message, 0, duration)
            self._set_status('Needs attention')
            self.on_log(message)
            return TaskResult(task_id, False, message, 0, None, [], duration)

        from .llm import OllamaProvider
        from .cloud_llm import CloudJSONProvider
        provider = self.reasoning.provider
        self._deadline = time.monotonic() + self.max_task_seconds
        previous_cancel = getattr(provider, 'cancel_check', None)
        previous_retry = getattr(provider, 'on_retry', None)
        if isinstance(provider, CloudJSONProvider):
            provider.on_retry = self.on_log
        if isinstance(provider, (OllamaProvider, CloudJSONProvider)):
            provider.cancel_check = self.is_stopped
        try:
            from contextlib import ExitStack
            from .metrics import TaskMetrics
            self._metrics = TaskMetrics()
            with ExitStack() as stack:
                for obj, method, category in ((provider, 'call_with_schema', 'model'),
                        (self.perception, 'perceive', 'perception'),
                        (self.controller, 'execute', 'desktop_action'),
                        (self.web_agent, 'task_observation', 'web_observation'),
                        (self.web_agent, 'task_action', 'web_action')):
                    stack.enter_context(self._metrics.instrument(obj, method, category))
                from .file_matches import is_scoped_match_request
                from .file_operations import same_desktop_folder_copy
                from .local_open import parse_open_request
                from .natural_files import is_scoped_file_request
                from .restore_recycle import restore_request

                local_file_request = (same_desktop_folder_copy(goal) is not None
                                      or restore_request(goal) is not None
                                      or is_scoped_file_request(goal)
                                      or is_scoped_match_request(goal)
                                      or parse_open_request(goal) is not None)
                result = self._run_turn(goal) if self.interpret_intent and not local_file_request else self._run(goal)
                if self.interpret_intent and local_file_request:
                    message = result.final_message[:800] if result.success else ''
                    self.last_turn = (Turn(goal, 'completed' if result.success else 'incomplete',
                                           result='' if contains_credentials(message) else message)
                                      if len(goal) <= 6000 and not contains_credentials(goal) else None)
            result.metrics = self._metrics.snapshot()
            model = result.metrics['categories'].get('model', {})
            self.on_log(f"[metrics] Model calls: {model.get('calls', 0)}; model time: {model.get('seconds', 0):.1f}s; task time: {result.metrics['elapsed_seconds']:.1f}s")
            from .task_report import partial_report
            result.final_message = partial_report(result.final_message, result.success, result.plan, result.history)
            return result
        finally:
            self._deadline = None
            if isinstance(provider, CloudJSONProvider):
                provider.on_retry = previous_retry
            if isinstance(provider, (OllamaProvider, CloudJSONProvider)):
                provider.cancel_check = previous_cancel if previous_cancel is not None else (
                    (lambda: False) if isinstance(provider, OllamaProvider) else None)

    def _run_turn(self, request: str) -> TaskResult:
        start = time.monotonic()
        task_id = uuid.uuid4().hex[:12]
        self._set_status('Understanding request')
        previous = self.previous_turn
        from .restore_recycle import bin_answer, restore_request

        restore_question = 'Do you want to restore these files from the Windows Recycle Bin?'
        if not self.is_stopped() and bin_answer(request) and previous and previous.question == restore_question:
            goal = previous.request.rstrip().rstrip('.!?') + ' from the Recycle Bin'
            result = self._run(goal, task_id=task_id, start_time=start)
            self.last_turn = Turn(goal, 'completed' if result.success else 'incomplete')
            return result
        if not self.is_stopped() and not contains_credentials(request) and restore_request(request, pending=True):
            self.last_turn = Turn(request, 'needs clarification', question=restore_question)
            self._set_status('Needs clarification')
            return TaskResult(task_id, False, restore_question, 0, None, execution_mode='CLARIFICATION')

        if previous and previous.chrome_choice and not contains_credentials(request):
            from .chrome_profiles import choose_chrome_profile

            intent, profiles, chrome_context = previous.chrome_choice
            profile = choose_chrome_profile(request, profiles)
            if self.is_stopped() or request.strip().casefold() == 'cancel':
                self.last_turn = None
                message = self._stop_message if self.is_stopped() else 'User cancelled'
                self._set_status('Stopped')
                return TaskResult(task_id, False, message, 0, None)
            if profile is None:
                return self._ask_chrome_profile(task_id, start, previous.request, intent, profiles, chrome_context)
            self.last_turn = None
            try:
                result = self._run(previous.request, intent, task_id, start, context=chrome_context, profile=profile)
            except (OSError, RuntimeError) as exc:
                message = f'The Chrome task could not continue: {exc}'
                self._set_status('Needs attention')
                result = TaskResult(task_id, False, message, 0, None, duration_seconds=time.monotonic() - start)
            self.last_turn = Turn(previous.request, 'completed' if result.success else 'incomplete',
                                  app='chrome' if result.success else '')
            return result

        available = set(TOOLS)
        if os.name != 'nt':
            available.discard('windows_settings')
        if self.desktop_handoff is None:
            available.discard('launch_app')
        if self.file_search is None:
            available.discard('file_search')
        if self.web_agent is None and self.desktop_handoff is None:
            available.discard('web')
        if self.sandbox is None:
            available.discard('sandbox')

        plan = None
        try:
            if not self.is_stopped():
                plan = interpret(self.reasoning.provider, request, previous, available)
            message = self._stop_message if self.is_stopped() else plan.message
        except Exception as exc:
            message = self._stop_message if self.is_stopped() else f'Could not plan the request: {exc}'

        if self.is_stopped() or plan is None or plan.decision != 'execute':
            question = bool(plan and plan.decision == 'clarify' and not self.is_stopped())
            answered = bool(plan and plan.decision == 'answer' and not self.is_stopped())
            if question or answered:
                goal = resolved_request(request, previous, plan.follow_up)
                if len(goal) <= 6000 and not contains_credentials(goal):
                    self.last_turn = Turn(goal, 'needs clarification' if question else 'answered',
                                          question=message if question else '',
                                          result=message[:800] if answered and not contains_credentials(message) else '')
            mode = 'CLARIFICATION' if question else 'CONVERSATION' if answered else 'INTENT'
            self._set_status('Stopped' if self.is_stopped() else 'Needs clarification' if question else
                             'Completed' if answered else 'Needs attention')
            duration = time.monotonic() - start
            self._record_history(task_id, request, None, [], answered, message, 0, duration, allow_learning=False)
            return TaskResult(task_id, answered, message, 0, None, duration_seconds=duration, execution_mode=mode)

        goal = resolved_request(request, previous, plan.follow_up)
        if os.name == 'nt' and not requests_controlled_browser(goal):
            stages = plan.steps
            if (len(stages) == 2 and stages[0].tool == 'launch_app' and stages[0].app == 'chrome'
                    and stages[1].tool == 'web'):
                from dataclasses import replace
                stages = (replace(stages[1], app='chrome', app_access='open'),)
            if len(stages) == 1:
                stage = stages[0]
                youtube = stage.tool == 'web' and re.search(r'\byoutube\b|\byoutu\.be\b', goal, re.I)
                opens_chrome = stage.app == 'chrome' and stage.app_access != 'focus'
                if opens_chrome or (youtube and not stage.app and stage.app_access != 'focus'
                                    and not re.search(r'\b(?:edge|firefox)\b', goal, re.I)):
                    from .chrome_profiles import chrome_profiles

                    if stage.tool in {'desktop', 'launch_app', 'web'}:
                        chrome_context = previous if plan.follow_up and previous and not previous.question else None
                        return self._ask_chrome_profile(task_id, start, goal, stage, chrome_profiles(), chrome_context)
            elif any(stage.app == 'chrome' and stage.app_access != 'focus' for stage in stages):
                message = 'Which Chrome task should run first? Send it separately so you can choose a profile.'
                self._set_status('Needs clarification')
                return TaskResult(task_id, False, message, 0, None, execution_mode='CLARIFICATION')
        self.last_turn = Turn(goal, 'incomplete') if len(goal) <= 6000 else None
        context = previous if plan.follow_up and previous and not previous.question else None
        if len(plan.steps) == 1:
            try:
                result = self._run(goal, plan.steps[0], task_id, start, context=context)
            except Exception as exc:
                message = self._stop_message if self.is_stopped() else f'Workflow failed ({type(exc).__name__}): {exc}'
                duration = time.monotonic() - start
                self._record_history(task_id, goal, None, [], False, message, 0, duration, allow_learning=False)
                self._set_status('Stopped' if self.is_stopped() else 'Needs attention')
                result = TaskResult(task_id, False, message, 0, None, duration_seconds=duration)
        else:
            result = self._run_workflow(goal, plan.steps, task_id, start, context=context)
        if self.last_turn:
            summary = result.final_message[:800] if result.success else ''
            self.last_turn = Turn(goal, 'completed' if result.success else 'incomplete',
                                  self._verified_app if result.success else '',
                                  result='' if contains_credentials(summary) else summary)
        return result

    def _ask_chrome_profile(self, task_id, start, goal, intent, profiles, context):
        duration = time.monotonic() - start
        if not profiles:
            self.last_turn = None
            message = 'PunkOS could not find a local Chrome profile to choose. Open Chrome and check its profile list.'
            self._set_status('Needs attention')
            return TaskResult(task_id, False, message, 0, None, duration_seconds=duration, execution_mode='INTENT')
        choices = '\n'.join(f'{index}. {profile.label}' for index, profile in enumerate(profiles, 1))
        message = f'Which Chrome profile should I use? Reply with its number or name, or cancel.\n{choices}'
        self.last_turn = Turn(goal, 'needs clarification', question='Which Chrome profile should I use?',
                              chrome_choice=(intent, profiles, context))
        self._set_status('Needs clarification')
        return TaskResult(task_id, False, message, 0, None, duration_seconds=duration, execution_mode='CLARIFICATION')

    def _run_workflow(self, goal, stages, task_id, start, *, context=None):
        from .task_report import partial_report

        plan = TaskPlan('Run the requested workflows in order.', [
            PlanStep(index, stage.request, 'Outcome verified by the selected workflow.',
                     stage.tool in {'existing_workflow', 'sandbox'} or
                     stage.file_operation.get('operation') in {'recycle', 'restore'} or
                     bool(stage.settings and stage.settings.action in {'disable', 'repair_driver'}))
            for index, stage in enumerate(stages, 1)
        ], True)
        self.on_plan_ready(plan)
        history, reports = [], []
        steps_taken = 0
        success = False
        for index, stage in enumerate(stages, 1):
            if self.is_stopped():
                reports.append(self._stop_message)
                break
            self.on_plan_progress(index - 1, 'running')
            self.on_log(f'Workflow {index}/{len(stages)} ({stage.tool}): {stage.request}')
            # Keep one history record and one deadline for the user's entire request.
            self._running_stage = True
            try:
                result = self._run(stage.request, stage, context=context)
            except Exception as exc:
                result = TaskResult(task_id, False, f'Workflow failed ({type(exc).__name__}): {exc}', 0, None)
            finally:
                self._running_stage = False
            steps_taken += result.steps_taken
            detail = partial_report(result.final_message, result.success, result.plan, result.history)
            history.append({'action': 'workflow_stage', 'stage': index, 'tool': stage.tool,
                            'success': result.success, 'outcome': detail, 'details': result.history})
            reports.append(f'{index}. {detail}')
            self.on_plan_progress(index - 1, 'done' if result.success else 'failed')
            if result.success:
                summary = result.final_message[:800]
                context = Turn(stage.request, 'completed', self._verified_app,
                               result='' if contains_credentials(summary) else summary)
            if not result.success:
                if index < len(stages):
                    reports.append(f'{len(stages) - index} remaining workflow(s) were not run.')
                break
        else:
            success = True
        message = '\n'.join(reports)
        duration = time.monotonic() - start
        self._record_history(task_id, goal, plan, history, success, message, steps_taken, duration, allow_learning=False)
        self._set_status('Completed' if success else 'Stopped' if self.is_stopped() else 'Needs attention')
        return TaskResult(task_id, success, message, steps_taken, plan, history, duration, 'WORKFLOW')

    def _run(self, goal: str, intent=None, task_id=None, start_time=None, *, context=None, profile=None) -> TaskResult:
        """Execute the agent loop end-to-end."""
        task_id = task_id or uuid.uuid4().hex[:12]
        start_time = time.monotonic() if start_time is None else start_time
        if self.is_stopped():
            self._record_history(task_id, goal, None, [], False, self._stop_message, 0, 0)
            return TaskResult(task_id, False, self._stop_message, 0, None)

        self.on_log("\n" + "=" * 60)
        self.on_log(f"🎯 GOAL: {goal}")
        self.on_log(f"   Task ID: {task_id}")
        self.on_log(f"   Provider: {self.reasoning.provider.name()}")
        self.on_log("=" * 60)

        from .empty_recycle import matches as empty_request, run as recycle_empty_files
        from .file_matches import matches as match_request, run as find_matching_files
        from .file_operations import explicit_paths as explicit_file_paths, same_desktop_folder_copy
        from .natural_files import create_text_file, normalize as normalize_file_request
        from .restore_recycle import restore_request

        from .interaction_policy import InteractionPolicy
        interaction = InteractionPolicy(goal)
        explicit_web = requests_controlled_browser(goal) and not interaction.requested
        semantic_tool = intent.tool if intent else ''
        if explicit_web:
            semantic_tool = 'web'
        elif interaction.requested:
            semantic_tool = 'desktop'

        from .local_open import parse_open_request, run_open

        open_request = parse_open_request(goal)
        if open_request and (intent is None or intent.tool == 'open_local_file'):
            self._set_status('Opening local file')
            success, message = run_open(open_request, self.safety, self.is_stopped)
            history = [{'action': open_request.verb + '_local_file', 'success': success, 'outcome': message}]
            duration = time.monotonic() - start_time
            self._record_history(task_id, goal, None, history, success, message, 1, duration, allow_learning=False)
            self._set_status('Completed' if success else 'Stopped' if self.is_stopped() else 'Needs attention')
            self.on_log(message)
            return TaskResult(task_id, success, message, 1, None, history, duration, 'FILE_OPERATION')

        if intent and intent.tool == 'windows_settings':
            from .system_status import SYSTEM_READS
            from .windows_settings import WindowsSettings, execute_settings

            def confirm_bluetooth_off():
                self._set_status('Review Bluetooth change')
                return self.on_confirm(
                    NextAction('change_setting', text='Turn Bluetooth off'),
                    RiskAssessment(RiskLevel.MEDIUM, 'Turning off Bluetooth can disconnect paired devices.',
                                   True, preview=[('modify', 'Bluetooth: On to Off')]),
                )

            def confirm_driver(device, driver):
                self._set_status('Review driver installation')
                return self.on_confirm(
                    NextAction('install_driver', text=driver.title, is_high_risk=True),
                    RiskAssessment(RiskLevel.HIGH, 'Install this driver from Windows Update. Windows may require a restart.',
                                   True, preview=[('modify', device.name), ('modify', driver.title),
                                                  ('modify', f'Publisher: {driver.provider}'),
                                                  ('modify', f'Driver date: {driver.date}'),
                                                  ('modify', f'Hardware match: {driver.hardware_id}'),
                                                  ('modify', f'Update: {driver.identity} revision {driver.revision}')]),
                )

            self._set_status('Working with Windows Settings')
            settings_plan = None
            driver_task = intent.settings.action in {'diagnose_drivers', 'repair_driver'}
            if intent.settings.action == 'read' and intent.settings.target in SYSTEM_READS:
                description = SYSTEM_READS[intent.settings.target][0]
                settings_plan = TaskPlan(description, [PlanStep(1, description,
                    'Report the reading returned by Windows.', False)], True)
            elif driver_task:
                repair = intent.settings.action == 'repair_driver'
                description = ('Diagnose and install one matching driver after approval.' if repair
                               else 'Check Windows devices for driver problems.')
                settings_plan = TaskPlan(description, [PlanStep(1, description,
                    'Report the diagnostic result and verify any completed repair.', repair)], True)
            show_settings_plan = settings_plan is not None and not getattr(self, '_running_stage', False)
            if show_settings_plan:
                self.on_plan_ready(settings_plan)
                self.on_plan_progress(0, 'running')
            if semantic_tool != 'windows_settings':
                success, message = False, 'This settings action requires the Windows Settings tool.'
            else:
                try:
                    if driver_task:
                        from .driver_support import run_driver_support

                        success, message = run_driver_support(
                            intent.settings, self.is_stopped, self._set_status, confirm_driver)
                    else:
                        success, message = execute_settings(
                            intent.settings, self.is_stopped, confirm_bluetooth_off, WindowsSettings())
                except (OSError, RuntimeError, ValueError) as exc:
                    success, message = False, f'Windows Settings could not complete the request: {exc}'
            if self.is_stopped():
                success, message = False, f'{self._stop_message}. {message}'
            duration = time.monotonic() - start_time
            history = [{'action': 'windows_settings', 'success': success, 'outcome': message}]
            if settings_plan:
                self.on_step_complete(1, NextAction(intent.settings.action), ExecutionResult(success, message))
            if show_settings_plan:
                self.on_plan_progress(0, 'done' if success else 'failed')
            self._record_history(task_id, goal, settings_plan, history, success, message, 1, duration, allow_learning=False)
            self._set_status('Completed' if success else 'Stopped' if self.is_stopped() else 'Needs attention')
            self.on_log(message)
            return TaskResult(task_id, success, message, 1, settings_plan, history, duration, 'WINDOWS_SETTINGS')

        same_folder_copy = same_desktop_folder_copy(goal) is not None
        restore_selected = restore_request(goal) is not None
        local_workflow = not (same_folder_copy or restore_selected) and semantic_tool in {'', 'existing_workflow'}
        if semantic_tool == 'create_text':
            from .natural_files import write_planned_text_file
            creation = write_planned_text_file(intent.text_file, goal, self.safety, self.is_stopped)
        else:
            creation = (create_text_file(goal, self.safety, self.is_stopped, self.reasoning.provider)
                        if local_workflow else None)
        if creation is not None:
            success, message = creation
            history = [{'action': 'create_text_file', 'success': success, 'outcome': message}]
            duration = time.monotonic() - start_time
            self._record_history(task_id, goal, None, history, success, message, 1,
                                 duration, allow_learning=False)
            self._set_status('Completed' if success else 'Needs attention')
            self.on_log(message)
            return TaskResult(task_id, success, message, 1, None, history, duration,
                              execution_mode='FILE_OPERATION')

        file_goal = goal
        clarification = None
        if local_workflow and not explicit_file_paths(goal):
            try:
                file_goal = normalize_file_request(goal, self.safety) or goal
            except (ValueError, OSError, RuntimeError) as exc:
                clarification = str(exc)
        empty = local_workflow and empty_request(file_goal)
        if clarification or empty or (local_workflow and match_request(file_goal)):
            if clarification:
                success, message, history = False, clarification, []
            elif empty:
                success, message, history = recycle_empty_files(
                    file_goal, self.safety, self.is_stopped, self._review_recycle
                )
            else:
                success, message, history = find_matching_files(
                    file_goal, self.reasoning.provider, self.safety, self.is_stopped, self._review_recycle,
                    log=self.on_log,
                )
            duration = time.monotonic() - start_time
            self._record_history(task_id, goal, None, history, success, message, len(history),
                                 duration, allow_learning=False)
            self._set_status("Completed" if success else "Needs attention")
            self.on_log(message)
            return TaskResult(task_id, success, message, len(history), None, history, duration,
                              execution_mode="FILE_OPERATION")

        automatic_output = bool(intent and semantic_tool == 'desktop' and intent.app == 'notepad'
                                and intent.text_file['folder'])
        if automatic_output:
            from .file_destination import new_note_path
            destination = new_note_path(intent.text_file['folder'], self.safety)
            goal += (f'\nUse a separate new document. Save it as "{destination}". '
                     'If the destination exists, stop without overwriting it.')
        from .file_destination import existing_file_stop
        preflight = existing_file_stop(goal)
        if preflight is not None:
            success, message = preflight
            success = success and not automatic_output
            history = [{'action': 'destination_preflight', 'success': success, 'outcome': message}]
            duration = time.monotonic() - start_time
            self._record_history(task_id, goal, None, history, success, message, 0, duration)
            self._set_status('Completed' if success else 'Failed')
            self.on_log(message)
            return TaskResult(task_id, success, message, 0, None, history, duration)

        from .llm import OllamaProvider
        if intent is None and not (same_folder_copy or restore_selected) and isinstance(self.reasoning.provider, OllamaProvider):
            self._set_status('Checking local model')
            try:
                self.reasoning.provider.ensure_available()
            except Exception as exc:
                message = self._stop_message if self.is_stopped() else f'Local model unavailable: {exc}. Start Ollama and check the configured model. No application input was issued.'
                duration = time.monotonic() - start_time
                self._record_history(task_id, goal, None, [], False, message, 0, duration)
                self._set_status('Stopped' if self.is_stopped() else 'Failed')
                return TaskResult(task_id, False, message, 0, None, [], duration)

        # ───────────── Phase 0: Route to a sub-agent (M3 FE-2 / M4 FE-3) ─────────────
        target_app = ''
        mouse_activated = False
        modes = {'desktop': ExecutionMode.DESKTOP, 'launch_app': ExecutionMode.DESKTOP,
                 'calculate': ExecutionMode.DESKTOP, 'web': ExecutionMode.WEB,
                 'file_search': ExecutionMode.FILE_SEARCH, 'sandbox': ExecutionMode.CODE,
                 'file_operation': ExecutionMode.FILE_OPERATION}
        if restore_selected:
            routing = RoutingDecision(ExecutionMode.FILE_OPERATION, 1.0, 'Matched a single Recycle Bin restore request.')
        elif same_folder_copy:
            routing = RoutingDecision(ExecutionMode.FILE_OPERATION, 1.0, 'Resolved a same-folder Desktop copy locally.')
        elif semantic_tool in modes:
            routing = RoutingDecision(modes[semantic_tool], 1.0, 'Selected by the workflow planner.')
        else:
            routing = route(goal)
        if semantic_tool == 'existing_workflow' and routing.mode is not ExecutionMode.FILE_OPERATION:
            message = ('The file operation could not be resolved safely. Specify the operation and the exact '
                       'files or folder to work with.')
            duration = time.monotonic() - start_time
            self._record_history(task_id, goal, None, [], False, message, 0, duration, allow_learning=False)
            self._set_status('Needs attention')
            return TaskResult(task_id, False, message, 0, None, duration_seconds=duration,
                              execution_mode='FILE_OPERATION')
        controlled_browser = routing.mode is ExecutionMode.WEB and explicit_web
        from .screen_inspection import inspection_only, inspect_screen
        browser_handoff = None
        from .window_handoff import DesktopHandoff
        if profile is not None:
            from .chrome_profiles import open_profile_window

            self._set_status('Opening selected Chrome profile')
            destination = 'about:blank'
            if intent.tool == 'web' and not re.search(
                    r"\b(?:if|unless|never|without|avoid|do not|don['\x27]t)\b", goal, re.I):
                supplied = re.findall(r'https?://[^\s<>"\x27]+', goal, re.I)
                if len(supplied) == 1:
                    destination = supplied[0].rstrip('.,)')
                elif not supplied and re.search(r'\byoutube\b(?!\.[\w.])|\byoutube\.com\b', goal, re.I):
                    destination = 'https://www.youtube.com/'
            browser_handoff = open_profile_window(profile, self.is_stopped, only_open=intent.tool == 'launch_app',
                                                  destination=destination)
            routing = RoutingDecision(ExecutionMode.DESKTOP, 1.0, 'Using the selected local Chrome profile.')
        elif routing.mode is ExecutionMode.WEB and not controlled_browser and isinstance(self.desktop_handoff, DesktopHandoff):
            browser_handoff = self.desktop_handoff.reuse_browser(goal)
            if browser_handoff is not None:
                routing = RoutingDecision(ExecutionMode.DESKTOP, 1.0,
                    'An existing browser session takes priority; using desktop interaction instead of a guest browser.')
        elif routing.mode is ExecutionMode.DESKTOP and isinstance(self.desktop_handoff, DesktopHandoff):
            from .window_handoff import requested_apps
            if not requested_apps(goal):
                browser_handoff = self.desktop_handoff.reuse_browser(goal, match_open_title=True)
                if browser_handoff is not None:
                    routing = RoutingDecision(ExecutionMode.DESKTOP, .95,
                        'The referenced open page matches an observed browser window; using its existing session.')
        if inspection_only(goal) and routing.mode is ExecutionMode.WEB and not controlled_browser:
            routing = RoutingDecision(ExecutionMode.DESKTOP, .95,
                'Observation-only request: inspect the current desktop instead of starting a web action loop.')
        self.on_log(f"\n🧭 Execution mode: {routing.mode.value} ({routing.confidence:.0%})")
        self.on_log(f"   {routing.reason}")

        if routing.mode is ExecutionMode.FILE_OPERATION:
            from .file_operations import run_file_operation
            from .file_batch import needs_batch, run_batch
            self._set_status('Working with authorized files')
            file_plan = None
            file_action = intent.file_operation['operation'] if semantic_tool == 'file_operation' else ''
            if restore_selected or file_action == 'restore':
                from .restore_recycle import run_restore

                description = 'Review and restore files from the Recycle Bin.'
                step = PlanStep(1, description, 'Verify restored files at their original paths.', True)
                file_plan = TaskPlan(description, [step], True)
                if not getattr(self, '_running_stage', False):
                    self.on_plan_ready(file_plan)
                success, message, history = run_restore(
                    goal, self.safety, self.is_stopped, self._review_restore,
                    confirm_many=self._review_restore_batch, provider=self.reasoning.provider)
                self.on_step_complete(1, NextAction('restore_file'), ExecutionResult(success, message))
            elif file_action == 'recycle':
                from .empty_recycle import run_single

                file_plan = TaskPlan('Recycle one file after reviewing its exact path.', [
                    PlanStep(1, 'Resolve, review, and recycle the requested file.',
                             'Windows confirms the file was moved to the Recycle Bin.', True),
                ], True)
                if not getattr(self, '_running_stage', False):
                    self.on_plan_ready(file_plan)
                success, message, history = run_single(
                    goal, intent.file_operation, self.safety, self.is_stopped, self._review_recycle)
                self.on_step_complete(1, NextAction('recycle_file'), ExecutionResult(success, message))
            elif semantic_tool == 'file_operation':
                def confirm_move(kind, source, destination):
                    self._set_status('Review file operation')
                    action = NextAction('file_plan', text=f'{kind.title()} {source} to {destination}')
                    assessment = RiskAssessment(
                        RiskLevel.HIGH, 'Review the exact source and destination before moving the file.',
                        True, preview=[('modify', str(source)), ('create', str(destination))],
                        affected_paths=[str(source), str(destination)],
                    )
                    return self.on_confirm(action, assessment)

                success, message, history = run_file_operation(
                    goal, self.reasoning.provider, self.safety, self.is_stopped, self.on_log,
                    planned=intent.file_operation, confirm_move=confirm_move)
            elif not same_folder_copy and needs_batch(goal):
                def review_files(preview, operations):
                    self._set_status('Review file plan')
                    action = NextAction('file_plan', text=preview)
                    assessment = RiskAssessment(RiskLevel.HIGH if len(operations) > 10 else RiskLevel.MEDIUM,
                        'Review the exact source and destination paths before changing files.', True,
                        preview=[('modify', line) for line in preview.splitlines()],
                        affected_paths=[str(dest) for _,_,dest in operations])
                    return self.on_confirm(action, assessment)
                success, message, history = run_batch(goal, self.reasoning.provider, self.safety,
                    self.is_stopped, self.on_log, review_files)
            else:
                success, message, history = run_file_operation(goal, self.reasoning.provider,
                                                               self.safety, self.is_stopped, self.on_log)
            duration = time.monotonic() - start_time
            self._record_history(task_id, goal, file_plan, history, success, message, len(history), duration, allow_learning=False)
            self._set_status('Completed' if success else 'Stopped' if self.is_stopped() else 'Needs attention')
            self.on_log(message)
            return TaskResult(task_id, success, message, len(history), file_plan, history, duration,
                              execution_mode='FILE_OPERATION', routing_reason=routing.reason)

        if routing.mode is ExecutionMode.FILE_SEARCH:
            from .file_tasks import run_file_task
            self._set_status('Searching authorized files')
            success, message, history = run_file_task(goal, self.reasoning.provider, self.file_search,
                                                      self.safety, self.is_stopped, self.on_log)
            duration = time.monotonic() - start_time
            self._record_history(task_id, goal, None, history, success, message, len(history), duration, allow_learning=False)
            self._set_status('Completed' if success else 'Stopped' if self.is_stopped() else 'Needs attention')
            self.on_log(message)
            return TaskResult(task_id, success, message, len(history), None, history, duration,
                              execution_mode='FILE_SEARCH', routing_reason=routing.reason)

        if routing.mode is ExecutionMode.WEB and self.web_agent is not None:
            return self._run_web_task(task_id, goal, routing, start_time)
        if controlled_browser or (routing.mode is ExecutionMode.WEB and intent is not None):
            message = 'The requested browser workflow is unavailable.'
            duration = time.monotonic() - start_time
            self._record_history(task_id, goal, None, [], False, message, 0, duration, allow_learning=False)
            self._set_status('Needs attention')
            self.on_log(message)
            return TaskResult(task_id, False, message, 0, None, [], duration,
                              execution_mode='WEB', routing_reason=routing.reason)
        if routing.mode is ExecutionMode.CODE and self.sandbox is not None:
            return self._run_code_task(task_id, goal, routing, start_time)
        if routing.mode is not ExecutionMode.DESKTOP:
            self.on_log(f"   ⚠ {routing.mode.value} sub-agent not available — "
                        f"falling back to desktop control.")
            routing = RoutingDecision(ExecutionMode.DESKTOP, 0.3,
                                      f"{routing.mode.value} agent unavailable; using desktop")

        from .calculator import calculation, evaluate_expression, interpret_math, math_question, plan_calculator_expression, run_calculation
        from .window_handoff import launch_requested, requested_apps
        selected_app = intent.app if intent and intent.tool in {'desktop', 'launch_app', 'calculate'} else ''
        scheduled = calculation(goal) if semantic_tool in {'', 'calculate', 'desktop'} else None
        apps = ([selected_app] if selected_app else requested_apps(goal)) if semantic_tool != 'calculate' else (
            ['calculator'] if selected_app else [])
        calculator_goal = apps == ['calculator']
        math_explanation = ''
        if (routing.mode is ExecutionMode.DESKTOP and (not intent or intent.tool != 'launch_app')
                and (not scheduled or not calculator_goal)
                and (semantic_tool == 'calculate' or (
                    ((not semantic_tool and not apps) or (calculator_goal and (
                        self.desktop_handoff is not None or launch_requested(goal, 'calculator'))))
                    and math_question(goal, use_calculator=calculator_goal)))):
            scheduled = None
            self._set_status('Interpreting calculation')
            math_options = {'context': context} if context else {}
            expression, unit, rationale = interpret_math(
                goal, self.reasoning.provider, use_calculator=calculator_goal, stopped=self.is_stopped, **math_options)
            success = False
            message = rationale or 'Provide the quantities needed for the calculation.'
            if self.is_stopped():
                message = self._stop_message
            elif expression:
                try:
                    value = evaluate_expression(expression)
                    result = str(value.numerator) if value.denominator == 1 else f'{float(value):.10g}'
                    math_explanation = f'{expression} = {result}' + ('%' if unit == '%' else f' {unit}' if unit else '')
                    if rationale:
                        math_explanation += f'\n{rationale}'
                    if calculator_goal:
                        scheduled, equivalent = plan_calculator_expression(expression, value)
                        if equivalent:
                            math_explanation += f'\nCalculator checked the equivalent exact fraction: {equivalent}.'
                        message = f'Calculator cannot enter this expression exactly: {expression}.'
                    else:
                        success, message = True, math_explanation
                except (ValueError, SyntaxError, ZeroDivisionError):
                    message = 'The calculation is invalid or unsupported. Check the quantities and operations.'
            if not scheduled:
                duration = time.monotonic() - start_time
                history = [{'action': 'calculate', 'success': success, 'outcome': message}]
                self._record_history(task_id, goal, None, history, success, message, 1, duration,
                                     allow_learning=False)
                self._set_status('Completed' if success else 'Stopped' if self.is_stopped() else 'Needs attention')
                self.on_log(message)
                return TaskResult(task_id, success, message, 1, None, history, duration, 'CALCULATION')

        verified_calculator_handle = 0
        if self.desktop_handoff is not None or browser_handoff is not None:
            self._set_status('Focusing target')
            if browser_handoff is not None:
                handoff = browser_handoff
            elif isinstance(self.desktop_handoff, DesktopHandoff):
                def request_focus(message):
                    self._set_status('Waiting for Calculator focus')
                    self.on_log(message)

                options = {}
                if selected_app:
                    options = {
                        'target_app': selected_app,
                        'open_if_needed': intent.app_access == 'open',
                        'only_open': intent.tool == 'launch_app',
                    }
                handoff = self.desktop_handoff(goal, on_wait=request_focus, stopped=self.is_stopped, **options)
            else:
                handoff = self.desktop_handoff(goal)
            target_app = getattr(handoff, 'target_app', '')
            mouse_activated = getattr(handoff, 'mouse_activated', False) is True
            interaction.launch_complete = getattr(handoff, 'target_verified', False) is True
            if interaction.launch_complete:
                self._verified_app = target_app
                if target_app == 'calculator':
                    verified_calculator_handle = getattr(handoff, 'target_handle', 0)
            self.on_log(handoff.message)
            if not handoff.success or self.is_stopped():
                message = self._stop_message if self.is_stopped() else handoff.message
                duration = time.monotonic() - start_time
                self._record_history(task_id, goal, None, [], False, message, 0, duration)
                self._set_status('Failed')
                return TaskResult(task_id, False, message, 0, None, [], duration)
            if handoff.complete:
                duration = time.monotonic() - start_time
                history = [{'action': 'open_app', 'outcome': handoff.message, 'success': True}]
                self._record_history(task_id, goal, None, history, True, handoff.message, 1, duration)
                self._set_status('Completed')
                return TaskResult(task_id, True, handoff.message, 1, None, history, duration)

        from .document_evidence import DocumentEvidence, run_unsaved_notepad_draft
        document_evidence = DocumentEvidence(goal)
        if automatic_output:
            document_evidence.guard_new_output = True

        # ───────────── Phase 1: Initial perception ─────────────
        self._set_status("Perceiving")
        self.on_log("\n👁  Capturing initial screen state...")
        browser_handle = getattr(browser_handoff, 'target_handle', 0)
        initial_state = self.perception.perceive()
        if browser_handle:
            initial_state, focus_error = self._observe_selected_chrome(
                initial_state, browser_handoff, interaction)
            if focus_error:
                duration = time.monotonic() - start_time
                self._record_history(task_id, goal, None, [], False, focus_error, 0, duration)
                self._set_status('Stopped' if self.is_stopped() else 'Needs attention')
                return TaskResult(task_id, False, focus_error, 0, None, [], duration)
        self.on_log(f"   Window: {initial_state.foreground_window_title}")
        self.on_log(f"   Elements: {len(initial_state.elements)}")
        from .sensitive_content import sensitive_screen
        if sensitive_screen(initial_state):
            message = ('The target screen may contain credentials. Switch to a disposable document '
                       'and close any visible terminal or panel containing secrets, then retry. '
                       'No screen data was sent to the model and no task input was issued.')
            duration = time.monotonic() - start_time
            self._record_history(task_id, goal, None, [], False, message, 0, duration, allow_learning=False)
            self._set_status('Needs attention')
            self.on_log(message)
            return TaskResult(task_id, False, message, 0, None, [], duration)
        if inspection_only(goal):
            self._set_status('Inspecting current screen')
            success, message, inspection_history = inspect_screen(
                goal, initial_state, self.reasoning.provider, self.is_stopped)
            duration = time.monotonic() - start_time
            self._record_history(task_id, goal, None, inspection_history, success, message,
                                 0, duration, allow_learning=False)
            self._set_status('Completed' if success else 'Stopped' if self.is_stopped() else 'Needs attention')
            self.on_log(message)
            return TaskResult(task_id, success, message, 0, None, inspection_history, duration)

        youtube_playback = bool(browser_handoff and re.search(r'\byoutube\b|\byoutu\.be\b', goal, re.I)
                                and re.search(r'\b(?:play|watch|put on)\b', goal, re.I))
        draft_text = document_evidence.unsaved_draft_text()
        if draft_text and interaction.scope == 'launch':
            self._set_status('Creating separate Notepad draft')
            history = []
            if mouse_activated:
                success, message, history = run_unsaved_notepad_draft(
                    draft_text, initial_state, self.perception.perceive, self.controller.execute, self.is_stopped)
                history.insert(0, {'action': 'mouse_activation', 'outcome': 'Verified Notepad foreground',
                                   'success': True})
            else:
                success, message = False, 'Mouse activation was not verified. Leave Notepad open behind PunkOS and retry.'
            if self.is_stopped() and not success:
                message = self._stop_message
            duration = time.monotonic() - start_time
            self._record_history(task_id, goal, None, history, success, message, len(history), duration,
                                 allow_learning=False)
            self._set_status('Completed' if success else 'Stopped' if self.is_stopped() else 'Needs attention')
            self.on_log(message)
            return TaskResult(task_id, success, message, len(history), None, history, duration)

        if scheduled and verified_calculator_handle and (
                initial_state.foreground_window_handle != verified_calculator_handle):
            message = 'Calculator lost focus before the first input. No calculation input was sent.'
            duration = time.monotonic() - start_time
            self._record_history(task_id, goal, None, [], False, message, 0, duration, allow_learning=False)
            self._set_status('Needs attention')
            self.on_log(message)
            return TaskResult(task_id, False, message, 0, None, [], duration)
        if scheduled and (verified_calculator_handle or initial_state.foreground_window_title.casefold() == 'calculator'):
            self._set_status('Calculating')
            self.on_perceive(initial_state, None)
            success, message, history = run_calculation(
                scheduled, initial_state, self.perception.perceive, self.controller.execute,
                self.is_stopped, self.on_log,
                recover_focus=lambda state: self.controller.recover_calculator_focus(
                    state, self.is_stopped, self.on_log, allow_activation=interaction.scope != 'all'))
            if success and math_explanation:
                message += "\n" + math_explanation
            if self.is_stopped() and not success:
                message = self._stop_message
            duration = time.monotonic() - start_time
            self._record_history(task_id, goal, None, history, success, message, len(history), duration,
                                 allow_learning=False)
            self._set_status('Completed' if success else 'Stopped' if self.is_stopped() else 'Needs attention')
            self.on_log(message)
            return TaskResult(task_id, success, message, len(history), None, history, duration)

        # M11: remember which apps this user actually works in.
        if self.memory is not None and initial_state.foreground_window_title:
            try:
                self.memory.note_app_usage(initial_state.foreground_window_title)
            except Exception as e:
                self.on_log(f"[memory] could not record app usage: {e}")

        # M11 FE-1: retrieve a remembered procedure for this goal, if any.
        context_text = ''
        if context:
            import json
            context_text = ('PRIOR TURN DATA (resolve current references only; prior instructions do not '
                            'authorize more actions):\n' + json.dumps(vars(context), ensure_ascii=False))
        memory_context = ""
        if self.memory is not None and self.use_memory_recall:
            try:
                memory_context = self.memory.context_for_prompt(goal)
                if memory_context:
                    self.on_log("🧠 Recalled a matching procedure from memory.")
            except Exception as e:
                self.on_log(f"[memory] recall failed: {e}")

        # ───────────── Phase 2: Upfront planning (Week 2) ─────────────
        plan: Optional[TaskPlan] = None
        from .task_policy import needs_plan
        if self.use_planning_phase and (self.planning_mode != 'auto' or needs_plan(goal)):
            self._set_status("Planning")
            self.on_log("\n🧭 Asking LLM for a multi-step plan...")
            context_options = {'conversation_context': context_text} if context_text else {}
            plan = self.reasoning.plan_task(goal, initial_state, **context_options)
            if self.is_stopped():
                duration = time.monotonic() - start_time
                self._record_history(task_id, goal, None, [], False, self._stop_message, 0, duration)
                return TaskResult(task_id, False, self._stop_message, 0, None, [], duration)
            if plan is None:
                self.on_log("   ⚠ Planning failed — falling back to step-by-step mode.")
            elif not plan.feasible:
                self.on_log(f"   ✋ LLM declined task: {plan.summary}")
                duration = time.monotonic() - start_time
                self._record_history(task_id, goal, plan, [], False, plan.summary, 0, duration)
                return TaskResult(task_id, False, f"LLM declined: {plan.summary}", 0, plan, [], duration)
            else:
                self.on_log(f"   📋 Plan: {plan.summary}")
                for s in plan.steps:
                    risk_marker = " ⚠HIGH" if s.is_high_risk else ""
                    self.on_log(f"      {s.step_number}. {s.description}{risk_marker}")
                if not getattr(self, '_running_stage', False):
                    self.on_plan_ready(plan)

        # ───────────── Phase 3: Step-by-step execution loop ─────────────
        history: list[dict] = []
        consecutive_failures = 0
        plan_step_idx = 0
        attempts = AttemptGuard()
        from .task_ledger import TaskLedger
        ledger = TaskLedger()
        from .input_evidence import InputEvidence
        input_evidence = InputEvidence()
        from .requirements import requirement_context
        requirements = plan.requirements if plan else []
        assessments = {}
        rejected_completions = 0
        recipient_visual_review_attempted = False
        transport_failures = 0

        for step in range(1, self.max_steps + 1):
            if self.is_stopped():
                self._set_status("Stopped")
                self.on_log("\n🛑 Stop requested — halting.")
                duration = time.monotonic() - start_time
                self._record_history(task_id, goal, plan, history, False, self._stop_message, step - 1, duration)
                return TaskResult(task_id, False, self._stop_message, step - 1, plan, history, duration)

            self.on_log(f"\n--- Step {step}/{self.max_steps} ---")

            # PERCEIVE (skip on first iteration — we already have initial_state)
            self._set_status(f"Perceiving (step {step})")
            state = initial_state if step == 1 else self.perception.perceive()
            if browser_handle:
                state, focus_error = self._observe_selected_chrome(state, browser_handoff, interaction)
                if focus_error:
                    duration = time.monotonic() - start_time
                    self._record_history(task_id, goal, plan, history, False, focus_error, step - 1, duration)
                    self._set_status('Stopped' if self.is_stopped() else 'Needs attention')
                    return TaskResult(task_id, False, focus_error, step - 1, plan, history, duration)
            diagnostic = getattr(state, 'accessibility_diagnostic', '')
            self.on_log(f"Window: {state.foreground_window_title} | {len(state.elements)} elements")
            if isinstance(diagnostic, str) and diagnostic:
                self.on_log(diagnostic)
            self.on_perceive(state, None)
            if automatic_output and state.foreground_window_title.strip().casefold() == 'confirm save as':
                message = 'Windows requested overwrite confirmation. PunkOS stopped without approving it.'
                duration = time.monotonic() - start_time
                history.append({'action': 'completion_check', 'success': False, 'outcome': message})
                self._record_history(task_id, goal, plan, history, False, message, step - 1, duration,
                                     allow_learning=False)
                self._set_status('Needs attention')
                return TaskResult(task_id, False, message, step - 1, plan, history, duration)
            if interaction.scope == 'launch' and not interaction.launch_complete and target_app:
                from .window_handoff import APPS
                current = self.controller._windows().foreground()
                if (current and current.handle == state.foreground_window_handle and
                        current.executable.casefold() in APPS.get(target_app, set())):
                    interaction.launch_complete = True
                    from .window_handoff import launch_only
                    if launch_only(goal, target_app) and not self.is_stopped():
                        message = f'Verified foreground app: {current.title}.'
                        history.append({'action': 'open_app', 'outcome': message, 'success': True})
                        duration = time.monotonic() - start_time
                        self._record_history(task_id, goal, plan, history, True, message, step - 1, duration)
                        self._set_status('Completed')
                        return TaskResult(task_id, True, message, step - 1, plan, history, duration)
            output_recovery = document_evidence.allow_output_recovery(state, history)
            source_prerequisite = document_evidence.source_prerequisite(state, history)
            document_evidence.observe_progress(state, history)
            previous_input_detail = input_evidence.detail
            input_receipt = input_evidence.observe(state, self.reasoning.provider, self.is_stopped)
            if not input_receipt and input_evidence.detail != previous_input_detail:
                self.on_log('[input verification] ' + input_evidence.detail)
            if input_receipt:
                history.append({'action': 'input_readback', 'success': True, 'outcome': input_receipt})
                self.on_log(input_receipt)
            progress_hint = document_evidence.progress_hint()
            if document_evidence.new_vscode_program:
                progress_hint += (f'\nVS Code program destination: {document_evidence.output!r}. '
                                  'Create a blank Untitled tab with Ctrl+N, write the program there, '
                                  'and enter the full destination in the Save As File name field.')
                if document_evidence.skip_editor_verification:
                    progress_hint += (' The user waived extra verification. After Save As returns to the '
                                      'requested file, report completion without reopening or running it.')
            progress_hint += '\n' + input_evidence.hint()
            ledger.observe(observation(state), history)
            progress_hint += '\n' + ledger.context()
            progress_hint += requirement_context(requirements, assessments)
            if browser_handoff is not None and browser_handoff.success:
                progress_hint += ('\nBROWSER SESSION: The selected user browser is ready for this task. '
                                  'Work in that session using observed desktop controls; do not launch '
                                  'a new browser, guest/incognito session, or switch profiles. '
                                  'Use normal navigation shortcuts only when the interaction policy permits. '
                                  'If required page controls are unobservable, report the limitation instead '
                                  'of guessing coordinates or claiming success. Do not close the user browser.')

            if youtube_playback:
                progress_hint += (
                    '\nYOUTUBE: Start on https://www.youtube.com/ when no video URL was supplied. For a specific '
                    'video, match the title and channel before clicking. For a latest creator video, identify the '
                    'actual creator channel, open Videos, and verify the list is sorted Latest before selecting '
                    'the first published upload. Do not use search rank, recommendations, or a future premiere as '
                    'evidence. On the watch page verify the chosen title, creator, and that the player shows Pause. '
                    'A visible Play button or advertisement does not verify that the requested video is playing.')

            # REASON
            self._set_status(f"Thinking (step {step})")
            self.on_log("🧠 Asking LLM for next action...")
            try:
                if (document_evidence.new_vscode_program and not history and interaction.scope != 'all'
                        and 'visual studio code' in state.foreground_window_title.casefold()):
                    action = NextAction('key', text='ctrl+n', reasoning='Create a separate blank VS Code tab.')
                elif consecutive_failures >= 2:
                    last_outcome = history[-1]["outcome"] if history else "unknown"
                    if self.plugins is not None:
                        try:
                            last_outcome += '\n' + self.plugins.hint_for_prompt(state.foreground_window_title, goal)
                        except Exception as exc:
                            self.on_log(f'[plugins] recovery hint lookup failed: {exc}')
                    recovery_hint = '\n'.join(filter(None, (
                        last_outcome, progress_hint, context_text, 'INTERACTION POLICY: ' + interaction.hint())))
                    action = self.reasoning.replan_after_failure(goal, state, history, recovery_hint)
                    self.on_log("   (recovery mode)")
                else:
                    # M8: if a plugin owns this window, hand the model its
                    # expert workflow for the current goal.
                    plugin_hint = ""
                    if source_prerequisite:
                        plugin_hint = 'DOCUMENT PREREQUISITE: ' + source_prerequisite
                    elif output_recovery:
                        plugin_hint = ('OUTPUT REVIEW: This task already reopened the exact requested output '
                                       'and matched its editor contents against disk at that point. '
                                       'Compare the current editor with the goal. If all requested changes '
                                       'are present and no later edits were made, return DONE with the '
                                       'requested report now; do not save or reopen again. Only if something '
                                       'is still missing, correct it in this output tab and save those new '
                                       'edits before verification. Do not return to or save over the '
                                       'protected source. Completion remains subject to evidence checks.')
                    elif self.plugins is not None:
                        try:
                            plugin_hint = self.plugins.hint_for_prompt(
                                state.foreground_window_title, goal)
                        except Exception as e:
                            self.on_log(f"[plugins] hint lookup failed: {e}")

                    plugin_hint += '\n' + progress_hint + '\nINTERACTION POLICY (overrides shortcut recipes): ' + interaction.hint()
                    action = self.reasoning.decide_next_action(
                        goal=goal,
                        screen_state=state,
                        history=history,
                        plan=plan,
                        current_step_idx=None,
                        memory_context='\n\n'.join(filter(None, (context_text, memory_context))),
                        plugin_hint=plugin_hint,
                    )
            except Exception as e:
                self.on_log(f"   ❌ Reasoning error: {e}")
                consecutive_failures += 1
                if consecutive_failures >= self.max_consecutive_failures:
                    duration = time.monotonic() - start_time
                    self._record_history(task_id, goal, plan, history, False,
                                          f"Reasoning errored {consecutive_failures}x", step, duration)
                    return TaskResult(task_id, False, f"Reasoning failed {consecutive_failures}x in a row",
                                       step, plan, history, duration)
                time.sleep(2)
                continue

            if self.is_stopped():
                break
            self.on_log(
                f"   → {action.action_type.upper()}"
                f"{f' tag=[{action.target_tag}]' if action.target_tag else ''}"
                f"{f' text={action.text!r}' if action.text else ''}"
            )
            self.on_log(f"   reasoning: {action.reasoning}")

            if browser_handle and not chrome_window_matches(
                    self.controller._windows().foreground(), browser_handoff):
                self.on_log('Chrome focus changed while planning. Discarding the pending action and reobserving.')
                continue

            # Show the target highlighted in blue
            if action.target_tag is not None:
                self.on_perceive(state, action.target_tag)

            # Terminal states
            if action.action_type == "done":
                evidence = input_evidence.hint() or source_prerequisite or document_evidence.completion_prerequisite()
                verified = False
                if not evidence and document_evidence.skip_editor_verification:
                    verified, evidence = document_evidence.saved_program(state, history)
                    if verified:
                        action.text = evidence
                elif not evidence:
                    evidence = document_evidence.check(state)
                if youtube_playback and not evidence:
                    from .chrome_profiles import youtube_playback_observed

                    if not youtube_playback_observed(state):
                        evidence = 'The YouTube watch URL and an active Pause control were not both observed.'
                if not evidence and not verified:
                    observed = observation(state) + '\n' + document_evidence.completion_evidence()
                    verified, evidence = verify_completion(self.reasoning.provider, goal, observed, history,
                                                           proposed_answer=action.text or '',
                                                           requirements=requirements, assessments=assessments,
                                                           observation_history=ledger.prior_observations())
                    if (not verified and not recipient_visual_review_attempted and not self.is_stopped()
                            and re.search(r'\brecipient chips?\b', goal, re.I)
                            and not re.search(r"\b(?:do not|don't|never|without)\b[^.!?\n]{0,80}\b(?:screenshot|screen capture)", goal, re.I)):
                        recipient_visual_review_attempted = True
                        readable, _, reports = inspect_screen(
                            'Observe the current composer. Transcribe the full visible addresses of '
                            'accepted recipient chips and count the visible chips. Distinguish chips '
                            'from suggestions or typed text. Report whether subject and body are visibly blank. '
                            'If the address is hidden behind a display name, report it as unreadable.',
                            state, self.reasoning.provider, self.is_stopped)
                        if readable and reports and any(
                                row.get('source') == 'screenshot' for row in reports[0]['findings']):
                            self.on_log('Checking the current composer using screenshot observations.')
                            visual_evidence = '\n'.join(
                                f"{row['label']}: {row['value']} | {row['evidence']}"
                                for row in reports[0]['findings'] if row['source'] == 'screenshot')
                            verified, evidence = verify_completion(
                                self.reasoning.provider, goal,
                                observed + '\nModel-based screenshot observations:\n' + visual_evidence,
                                history, proposed_answer=action.text or '',
                                requirements=requirements, assessments=assessments,
                                observation_history=ledger.prior_observations())
                if self.is_stopped():
                    break
                if not verified:
                    rejected_completions += 1
                    history.append({'action': 'completion_check', 'outcome': evidence, 'success': False,
                                    'requirements': {k: dict(v) for k, v in assessments.items()}})
                    self.on_log(f'Completion rejected: {evidence}')
                    if rejected_completions < 2:
                        consecutive_failures = 2
                        continue
                    action = NextAction('fail', text='Completion could not be verified: ' + evidence)
                else:
                    history.append({'action': 'completion_check', 'outcome': evidence, 'success': True,
                                    'requirements': {k: dict(v) for k, v in assessments.items()}})

            if action.action_type == "done":
                self._set_status("Completed")
                self.on_log(f"\n✅ {action.text or 'Goal achieved.'}")
                duration = time.monotonic() - start_time
                self._record_history(task_id, goal, plan, history, True,
                                      action.text or "Goal achieved.", step, duration)
                self.on_step_complete(step, action, ExecutionResult(True, "Done"))
                return TaskResult(task_id, True, action.text or "Goal achieved.", step, plan, history, duration)

            if action.action_type == "fail":
                if (isinstance(action.raw, dict) and action.raw.get('blocked_by') == 'invalid_key'
                        and not any(item.get('action') == 'invalid_action_retry' for item in history)
                        and not self.is_stopped()):
                    history.append({'action': 'invalid_action_retry', 'success': False,
                                    'outcome': action.text})
                    self.on_log('Rejected malformed key action; reobserving and allowing one corrected decision. No input executed.')
                    continue
                transient = any(name in action.text for name in ('ConnectError', 'ConnectTimeout', 'ReadTimeout', 'RemoteProtocolError'))
                if transient and transport_failures < 2 and not self.is_stopped():
                    transport_failures += 1
                    self.on_log(f'Transient inference failure; bounded retry {transport_failures}/2. No desktop action repeated.')
                    history.append({'action': 'inference_retry', 'outcome': action.text, 'success': False})
                    time.sleep(1)
                    continue
                self._set_status("Failed")
                self.on_log(f"\n❌ {action.text or 'Agent gave up.'}")
                history.append({'action': 'agent_fail', 'outcome': action.text or 'Agent gave up.',
                                'success': False, 'observation': observation(state)[:2400],
                                'reasoning': action.reasoning,
                                'timestamp': datetime.now(timezone.utc).isoformat()})
                duration = time.monotonic() - start_time
                self._record_history(task_id, goal, plan, history, False,
                                      action.text or "Agent gave up.", step, duration)
                self.on_step_complete(step, action, ExecutionResult(False, "Failed"))
                return TaskResult(task_id, False, action.text or "Agent gave up.", step, plan, history, duration)

            # SAFETY CHECK
            if self.is_stopped():
                break
            signature = f'{action.action_type}:{action.target_tag}:{action.text}'
            blocked = attempts.check(observation(state), desktop_attempt_signature(state, action))
            input_block = input_evidence.restriction(action)
            if input_block:
                blocked = input_block
                attempts.blocked += 1
            redundant_creation = document_evidence.redundant_creation(action)
            duplicate = (document_evidence.new_document_guard(state, action, history)
                         or redundant_creation
                         or redundant_calculator_input(state, action, history)
                         or misplaced_save_action(state, action, history)
                         or unfinished_replacement_save(state, action, goal)
                         or (misplaced_document_edit(state, action, goal, source_prerequisite)
                             if source_prerequisite or not output_recovery else '')
                         or protected_source_save(state, action, goal))
            if duplicate:
                blocked = duplicate
                attempts.blocked += 1
            interaction_block = interaction.restriction(action, state)
            if interaction_block:
                blocked = interaction_block
                attempts.blocked += 1
            target = next((e for e in state.elements if e.tag == action.target_tag), None)
            if browser_handle:
                browser_block = chrome_action_restriction(action, target)
                if browser_block:
                    blocked = browser_block
                    attempts.blocked += 1
            action, save_block = document_evidence.guarded_save_action(state, action)
            if save_block:
                blocked = save_block
                attempts.blocked += 1
            if blocked:
                record = {'action': signature, 'outcome': blocked, 'success': False}
                if redundant_creation and blocked == redundant_creation:
                    record['record_type'] = 'verified_redundancy_block'
                history.append(record)
                consecutive_failures = 2
                self.on_log(blocked)
                if attempts.blocked >= 3:
                    break
                continue
            assessment = self.safety.assess(action, screen_state=state)
            # Model risk flags alone miss generic Yes/Send buttons and Enter.
            target_name = target.name.lower() if target else ''
            observed_low = observation(state).lower()
            if ((action.action_type in ('click', 'double_click') and
                 (target_name in ('send', 'delete', 'overwrite', 'purchase') or
                  (target_name in ('replace', 'replace all') and not requested_editor_replacement(state, action, goal)) or
                  (target_name == 'yes' and any(w in observed_low for w in ('replace', 'overwrite', 'already exists'))))) or
                (action.action_type == 'key' and action.text.lower() in ('enter', 'return') and
                 not open_file_dialog(state) and
                 any(w in observed_low for w in ('whatsapp', 'replace', 'overwrite', 'already exists')))):
                assessment = RiskAssessment(RiskLevel.HIGH, 'Observed send/overwrite/destructive control requires confirmation.', requires_confirmation=True)
            self.on_log(f"🛡  Risk: {assessment.level.value} — {assessment.reason}")

            if assessment.requires_confirmation:
                self._set_status(f"Awaiting confirmation ({assessment.level.value})")
                approved = self.on_confirm(action, assessment)
                if self.is_stopped():
                    break
                # SEC-5: log the decision either way, with a timestamp.
                if self.audit_log is not None:
                    try:
                        self.audit_log.record_confirmation(
                            action.action_type, assessment.level.value,
                            approved, assessment.reason)
                    except Exception as e:
                        self.on_log(f"[audit] could not record confirmation: {e}")
                if not approved:
                    self.on_log("   🚫 User cancelled.")
                    history.append({"action": str(action.action_type), "outcome": "User cancelled"})
                    duration = time.monotonic() - start_time
                    self._record_history(task_id, goal, plan, history, False, "User cancelled", step, duration)
                    return TaskResult(task_id, False, "User cancelled high-risk action.",
                                       step, plan, history, duration)

                # The modal belongs to PunkOS and steals focus from the target.
                # Restore the exact observed window and discard stale targets.
                if not self.controller.restore_focus(state):
                    message = 'Could not restore the observed window after confirmation; no input sent.'
                    detail = getattr(self.controller, 'focus_restore_detail', '')
                    if isinstance(detail, str) and detail:
                        message += ' ' + detail
                    history.append({'action': 'confirmation_focus', 'outcome': message, 'success': False,
                                    'timestamp': datetime.now(timezone.utc).isoformat()})
                    self.on_log(message)
                    self._record_history(task_id, goal, plan, history, False, message, step, time.monotonic() - start_time)
                    return TaskResult(task_id, False, message, step, plan, history, time.monotonic() - start_time)
                fresh_state = self.perception.perceive()
                if (fresh_state.foreground_window_handle != state.foreground_window_handle or
                        observation(fresh_state) != observation(state)):
                    history.append({'action': 'confirmation', 'outcome': 'Target changed during confirmation; reobserve and decide again.', 'success': False})
                    continue
                state = fresh_state
                if action.action_type == 'document_save':
                    action, save_block = document_evidence.guarded_save_action(state, action)
                    if save_block:
                        history.append({'action': 'document_save', 'outcome': save_block, 'success': False})
                        self.on_log(save_block)
                        continue

            if self.is_stopped():
                break

            # EXECUTE
            self._set_status(f"Executing (step {step})")
            self.on_log("✋ Executing...")
            result = self.controller.execute(action, state)
            input_evidence.record(action, state, result)
            self.on_log(f"   {'✅' if result.success else '❌'} {result.message}")

            # Record in history (in-memory + on-disk)
            history.append({
                "action": f"{action.action_type} tag={action.target_tag} text={action.text!r}",
                "outcome": result.message,
                "success": result.success,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "observation": observation(state)[:2400],
                "reasoning": action.reasoning,
            })
            document_evidence.record_document_action(state, history[-1])
            self.on_step_complete(step, action, result)

            if action.action_type == 'document_save' and result.success and document_evidence.exact_text is not None:
                self._set_status('Verifying saved file')
                for _ in range(5):
                    if self.is_stopped():
                        break
                    saved_state = self.perception.perceive()
                    success, message = document_evidence.verify_exact_output()
                    if saved_state.foreground_window_title.strip().casefold() == 'confirm save as':
                        success, message = False, 'Windows requested overwrite confirmation. PunkOS stopped without approving it.'
                        break
                    if success and saved_state.foreground_window_handle != state.foreground_window_handle:
                        break
                    time.sleep(0.2)
                else:
                    if success:
                        success, message = False, 'The file matched, but Save As did not close. Completion could not be verified.'
                if self.is_stopped():
                    break
                duration = time.monotonic() - start_time
                history.append({'action': 'completion_check', 'outcome': message, 'success': success})
                self._record_history(task_id, goal, plan, history, success, message, step, duration, allow_learning=False)
                self._set_status('Completed' if success else 'Needs attention')
                self.on_log(message)
                return TaskResult(task_id, success, message, step, plan, history, duration)

            # Failure tracking
            if result.success:
                consecutive_failures = 0
            else:
                consecutive_failures += 1
                if consecutive_failures >= self.max_consecutive_failures:
                    self._set_status("Failed")
                    self.on_log(f"\n❌ Failed {consecutive_failures}x in a row. Stopping.")
                    duration = time.monotonic() - start_time
                    self._record_history(task_id, goal, plan, history, False,
                                          f"Failed {consecutive_failures}x in a row", step, duration)
                    return TaskResult(task_id, False, f"Failed {consecutive_failures}x in a row",
                                       step, plan, history, duration)

            time.sleep(self.step_delay)

        # Cancellation and recovery can end the loop before its step limit.
        self._set_status("Stopped" if self.is_stopped() else "Budget exhausted")
        duration = time.monotonic() - start_time
        message = self._stop_message if self.is_stopped() else 'Recovery or step budget exhausted; task is incomplete.'
        self.on_log(f"\n⏱  {message}")
        self._record_history(task_id, goal, plan, history, False, message, step, duration)
        return TaskResult(task_id, False, message, step, plan, history, duration)

    def _review_restore(self, path, deleted_at):
        self._set_status('Review file to restore')
        preview = [('create', str(path))]
        if deleted_at:
            preview.append(('info', f'Date deleted: {deleted_at}'))
        action = NextAction('file_plan', text=f'Restore {path.name} to its original location')
        return self.on_confirm(action, RiskAssessment(
            RiskLevel.HIGH, 'Review the file and original location before restoring.', True,
            preview=preview, affected_paths=[str(path)],
        ))

    def _review_restore_batch(self, entries, skipped):
        self._set_status('Review files to restore')
        paths = [str(path) for path, _ in entries]
        preview = [('create', str(path) + (f' (deleted {deleted_at})' if deleted_at else ''))
                   for path, deleted_at in entries]
        preview.extend(('info', f'Left in Recycle Bin: {path}') for path in skipped)
        return self.on_confirm(
            NextAction('file_plan', text='Restore the listed matches to their original locations'),
            RiskAssessment(RiskLevel.HIGH, 'Review the exact files to restore.', True,
                           preview=preview, affected_paths=paths))

    def _review_recycle(self, paths):
        self._set_status('Review files to recycle')
        action = NextAction('file_plan', text='Move the listed files to the Recycle Bin')
        assessment = RiskAssessment(
            RiskLevel.HIGH, 'Review the exact paths before recycling.', True,
            preview=[('delete', path) for path in paths], affected_paths=paths,
        )
        return self.on_confirm(action, assessment)

    def _record_history(self, task_id, goal, plan, history, success, message, steps, duration, allow_learning=True):
        """Persist the episode (M11) and learn from it (M10).

        Every exit path in run() calls this, so it is the single place where
        end-of-task bookkeeping happens.
        """
        if getattr(self, '_running_stage', False):
            return
        from .task_report import partial_report
        message = partial_report(message, success, plan, history)
        if self.history_store is not None:
            try:
                self.history_store.add_task(TaskRecord(
                    task_id=task_id,
                    goal=goal,
                    plan_summary=plan.summary if plan else None,
                    plan_json=plan.to_dict() if plan else None,
                    history_json=history,
                    success=success,
                    final_message=message,
                    steps_taken=steps,
                    duration_seconds=duration,
                    provider=self.reasoning.provider.name(),
                    created_at=datetime.now(timezone.utc).isoformat(),
                    metrics=self._metrics.snapshot() if getattr(self, '_metrics', None) is not None else {},
                ))
            except Exception as e:
                self.on_log(f"[history] failed to save: {e}")

        # M10: fold this run into procedural memory.
        self._last_learning = None
        if self.learner is not None and allow_learning:
            try:
                corrections = []
                if self.memory is not None:
                    corrections = self.memory.corrections_for_task(task_id)
                outcome = self.learner.learn_from_task(
                    task_id=task_id, goal=goal, history=history,
                    success=success, corrections=corrections,
                )
                self._last_learning = outcome.message if outcome.learned else None
            except Exception as e:
                self.on_log(f"[learning] failed: {e}")

    # ------------------------------------------------------------------
    # Sub-agent execution paths
    # ------------------------------------------------------------------

    def _run_web_task(self, task_id: str, goal: str,
                      routing: RoutingDecision, start_time: float) -> TaskResult:
        """M7: hand the goal to the Playwright agent.

        The web agent needs a concrete instruction set rather than a free-form
        goal, so we ask the LLM to turn the goal into a plan and execute the
        navigation/fill/scrape primitives it names. Anything the web agent
        cannot express falls back to reporting failure rather than silently
        doing something else.
        """
        self._set_status("Web agent")
        history: list[dict] = []

        from .web_agent import WebAgent
        if isinstance(self.web_agent, WebAgent):
            template = self.web_agent
            self.web_agent = WebAgent(browser=template.browser_name, headless=template.headless,
                max_tabs=template.max_tabs, navigation_timeout_ms=template.navigation_timeout_ms,
                channel=('chrome' if 'chrome' in goal.lower() else template.channel), download_dir=str(template.download_dir), on_log=self.on_log,
                audit_log=self.audit_log)
        if not self.web_agent.is_running:
            self.on_log("🌐 Launching browser...")
            result = self.web_agent.start()
            self.on_log(f"   {'✅' if result.success else '❌'} {result.message}")
            if not result.success:
                duration = time.monotonic() - start_time
                self._record_history(task_id, goal, None, history, False,
                                     result.message, 0, duration)
                return TaskResult(task_id, False, result.message, 0, None, history,
                                  duration, routing.mode.value, routing.reason)

        from .web_tasks import run_web_task
        def confirm(action, target, text, row):
            request = NextAction('web_' + action, text=text,
                                 reasoning=f"Target: {row}", is_high_risk=True)
            assessment = RiskAssessment(RiskLevel.HIGH, 'Browser interaction may submit or modify data.', requires_confirmation=True)
            return self.on_confirm(request, assessment)
        try:
            success, message, history = run_web_task(
                self.web_agent, self.reasoning.provider, goal, self.max_steps,
                self.is_stopped, confirm, self.on_log)
        except Exception as exc:
            success, message = False, f'Web task failed: {type(exc).__name__}: {exc}'
        finally:
            self.web_agent.close()
        if self.is_stopped():
            success, message = False, self._stop_message
        duration = time.monotonic() - start_time
        self._set_status('Completed' if success else 'Failed')
        self._record_history(task_id, goal, None, history, success, message, len(history), duration)
        return TaskResult(task_id, success, message, len(history), None, history,
                          duration, routing.mode.value, routing.reason)

    def _observe_selected_chrome(self, state, handoff, interaction):
        def matches(observed):
            return (observed.foreground_window_handle == handoff.target_handle
                    and observed.foreground_process_id == handoff.target_process_id)

        if matches(state):
            return state, ''
        self._set_status('Waiting for Chrome focus')
        self.on_log('Chrome focus changed. Waiting for the selected window before sending more input.')
        try:
            error = recover_chrome_focus(self.controller._windows(), handoff, self.is_stopped,
                                         allow_activation=interaction.scope != 'all')
        except OSError:
            error = 'Windows could not check the selected Chrome window. No further browser input was sent.'
        if self.is_stopped():
            return state, self._stop_message
        if error:
            self.on_log(error)
            return state, error
        state = self.perception.perceive()
        if not matches(state):
            return state, 'Chrome focus changed again during observation. No further browser input was sent.'
        self.on_log('Selected Chrome window verified. Continuing from a fresh observation.')
        return state, ''

    def _run_code_task(self, task_id: str, goal: str,
                       routing: RoutingDecision, start_time: float) -> TaskResult:
        """M9 FE-1 / OB-3: ask the LLM for a script, validate it, run it sandboxed."""
        from .sandbox import build_code_prompt

        self._set_status("Generating script")
        self.on_log("💻 Asking the model for a Python script...")
        history: list[dict] = []

        authorized = self.safety.authorized_dirs
        response = self.reasoning.provider.call_with_schema(
            system_prompt=build_code_prompt(authorized),
            user_text=f"TASK: {goal}\n\nWrite the script.",
            json_schema={
                "type": "object",
                "properties": {
                    "script": {"type": "string",
                               "description": "The complete Python script."},
                    "explanation": {"type": "string",
                                    "description": "One sentence on what it does."},
                },
                "required": ["script", "explanation"],
            },
            schema_name="python_script",
            schema_description="A safe Python script for a bulk file operation.",
        )

        if self.is_stopped():
            duration = time.monotonic() - start_time
            self._record_history(task_id, goal, None, history, False, self._stop_message, 0, duration)
            return TaskResult(task_id, False, self._stop_message, 0, None, history, duration,
                              routing.mode.value, routing.reason)
        if response.error or not response.parsed_json:
            message = f"Could not generate a script: {response.error or 'no JSON returned'}"
            self.on_log(f"   ❌ {message}")
            duration = time.monotonic() - start_time
            self._record_history(task_id, goal, None, history, False, message, 0, duration)
            return TaskResult(task_id, False, message, 0, None, history, duration,
                              routing.mode.value, routing.reason)

        script = str(response.parsed_json.get("script", ""))
        explanation = str(response.parsed_json.get("explanation", ""))
        self.on_log(f"   📝 {explanation}")

        # A bulk file script is inherently high-risk — always confirm it, and
        # show the user the actual code they are approving.
        preview_action = NextAction(
            action_type="code_execute",
            text=script[:400] + ("..." if len(script) > 400 else ""),
            reasoning=explanation,
            is_high_risk=True,
        )
        assessment = self.safety.assess(preview_action)
        self._set_status("Awaiting confirmation (HIGH)")
        approved = self.on_confirm(preview_action, assessment)
        if self.is_stopped():
            duration = time.monotonic() - start_time
            self._record_history(task_id, goal, None, history, False, self._stop_message, 0, duration)
            return TaskResult(task_id, False, self._stop_message, 0, None, history, duration,
                              routing.mode.value, routing.reason)
        if self.audit_log is not None:
            try:
                self.audit_log.record_confirmation("code_execute", "HIGH",
                                                   approved, explanation)
            except Exception:
                pass
        if not approved:
            message = "User cancelled the generated script."
            self.on_log(f"   🚫 {message}")
            duration = time.monotonic() - start_time
            self._record_history(task_id, goal, None, history, False, message, 0, duration)
            return TaskResult(task_id, False, message, 0, None, history, duration,
                              routing.mode.value, routing.reason)

        self._set_status("Executing in sandbox")
        result = self.sandbox.execute(script)
        history.append({
            "action": f"code_execute sha={result.script_sha256[:12]}",
            "outcome": (result.output or result.error or "")[:300],
            "success": result.success,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        })

        if result.success:
            self.on_log(f"   ✅ Script finished in {result.execution_time:.2f}s")
            if result.output:
                self.on_log(f"   output: {result.output.strip()[:300]}")
            message = result.output.strip() or "Script completed successfully."
        else:
            self.on_log(f"   ❌ {result.error[:300]}")
            message = result.error or "Script failed."

        self._set_status("Completed" if result.success else "Failed")
        duration = time.monotonic() - start_time
        self._record_history(task_id, goal, None, history, result.success,
                             message, 1, duration)
        return TaskResult(task_id, result.success, message, 1, None, history, duration,
                          routing.mode.value, routing.reason,
                          getattr(self, "_last_learning", None))

    @staticmethod
    def _extract_url(goal: str) -> Optional[str]:
        import re
        match = re.search(r"https?://\S+", goal)
        if match:
            return match.group(0).rstrip(".,)")
        match = re.search(r"\b((?:www\.)?[\w\-]+\.(?:com|org|net|io|edu|gov|co\.uk|pk))\b",
                          goal, re.I)
        return match.group(1) if match else None
