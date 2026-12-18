"""Zero-LLM Pure-VLA session for Pareto tier P5 (``wall_oss.atom_pareto_tier = 'pure_vla'``).

Executes the configured visuomotor policy directly through ``Harness.handle_tool``
(``robot_policy_delegate`` with the episode's native Global Task instruction only,
no VLM supervisor, no Codex subprocess, no model relay) and records exact zero-token
accounting so official RoboDojo evaluation and ``load_effective_summary`` score the
episode identically to System 2 runs with ``total_tokens == 0`` and ``relay_calls == 0``.
"""
from __future__ import annotations

import threading
import time

from ..agents.base import (
    STATE_CLOSED,
    STATE_COMPLETED,
    STATE_FAILED,
    STATE_IDLE,
    STATE_INTERRUPTED,
    STATE_NOT_STARTED,
    STATE_REPLAY,
    STATE_RUNNING,
    AgentCapabilities,
    AgentSession,
)
from .usage import TOKEN_FIELDS

_INFRA_STOP_REASONS = frozenset((
    "policy_error",
    "policy_timeout",
    "policy_input_unavailable",
    "chunk_unknown",
))


def _zero_tokens():
    return {key: 0 for key in TOKEN_FIELDS}


class PureVlaSession(AgentSession):
    """In-process zero-LLM ``AgentSession`` that drives ``robot_policy_delegate`` directly."""

    backend_kind = "pure_vla"
    capabilities = AgentCapabilities(terminal_attach=False, steer=False, compaction_signal="none")
    context_delivery = "delta"

    def __init__(self, config, root, store, harness, *, price_card=None):
        self.config = config
        self.root = root
        self.store = store
        self.harness = harness
        self.model = "pure_vla"
        self.provider = "none"
        self.effort = "none"
        self.price_card = price_card
        self.model_proxy = None
        self.model_limit_reached = threading.Event()
        self.thread_id = None
        self.turn_id = None
        self.state = STATE_NOT_STARTED
        self.turn_done = threading.Event()
        self.turn_result = None
        self.last_activity_at = time.monotonic()
        self.on_disconnect = None
        self.on_context_reset = None
        self.transport_recovery_gate = None
        self.tool_parallel_safe = None
        self.tool_parallel_hints = {}
        self._lock = threading.Lock()
        self._interrupted = threading.Event()
        self._worker = None

    def start(self, tools, instructions, thread_id=None):
        with self._lock:
            ep_id = (self.store.identity or {}).get("episode_id", "ep")
            self.thread_id = thread_id or f"pure-vla-{ep_id}"
            self.state = STATE_IDLE
            self.last_activity_at = time.monotonic()
        zeros = _zero_tokens()
        self.store.set_state(
            "runtime",
            "agent",
            dict(backend=self.backend_kind, thread_id=self.thread_id, zero_llm=True),
        )
        self.store.set_state(
            "runtime",
            "token_usage",
            dict(
                total=dict(zeros),
                last=None,
                model_context_window=None,
                thread_id=self.thread_id,
                turn_id=None,
                raw_ref=None,
            ),
        )
        self.store.set_state(
            "runtime",
            "model_requests",
            dict(
                completed_calls=0,
                http_attempt_count=0,
                counting="delivered_usable_generation_completions_v1",
                limit=self.config.model.max_completed_responses,
                timeout_s=None,
                max_retries=0,
                retry_policy="none",
                transport_blocked=False,
                transport_error=None,
                transport_recovery=dict(policy=None, rounds=0),
                served_models={},
            ),
        )
        self.store.set_state(
            "runtime",
            "model_usage_relay",
            dict(
                total=dict(zeros),
                last=None,
                model_context_window=None,
                thread_id=self.thread_id,
                turn_id=None,
                raw_ref=None,
                unknown_calls=0,
                calls=0,
            ),
        )
        return self.thread_id

    def enter_replay(self, thread_id=None):
        with self._lock:
            self.thread_id = thread_id
            self.state = STATE_REPLAY

    def run_turn(self, prompt, *, extra_items=None):
        with self._lock:
            if self.state == STATE_RUNNING:
                raise ValueError("turn_already_active")
            if self.state in (STATE_CLOSED, STATE_NOT_STARTED):
                raise ValueError("session_not_connected")
            self._interrupted.clear()
            self.turn_done.clear()
            self.turn_id = "pure-vla-turn-1"
            self.turn_result = None
            self.state = STATE_RUNNING
            self.last_activity_at = time.monotonic()
            thread_id = self.thread_id
            turn_id = self.turn_id
        self.store.event(
            "agent.turn_started",
            dict(thread_id=thread_id, turn_id=turn_id, mode="pure_vla_zero_llm"),
            dict(thread_id=thread_id, turn_id=turn_id),
        )
        worker = threading.Thread(
            target=self._drive_episode,
            args=(thread_id, turn_id),
            name="pure-vla-driver",
            daemon=True,
        )
        self._worker = worker
        worker.start()
        return turn_id

    def _drive_episode(self, thread_id, turn_id):
        status = STATE_COMPLETED
        error = None
        try:
            call_idx = 0
            while not self.harness.native_ended() and self.harness.accepting and not self._interrupted.is_set():
                if self.harness.latest is None:
                    status = STATE_FAILED
                    error = dict(message="pure_vla_missing_initial_observation")
                    break
                call_idx += 1
                call_id = f"pure-vla-call-{call_idx:02d}"
                delegation_id = f"delegation-{call_id}"
                self.last_activity_at = time.monotonic()
                response = self.harness.handle_tool(
                    dict(
                        threadId=thread_id,
                        turnId=turn_id,
                        callId=call_id,
                        tool="robot_policy_delegate",
                        arguments=dict(
                            observation_id=self.harness.latest["observation_id"],
                            delegation_id=delegation_id,
                        ),
                    )
                )
                self.last_activity_at = time.monotonic()
                if self.harness.native_ended():
                    break
                receipt = None
                try:
                    receipt = self.store.read("policy_delegation_receipt", delegation_id)
                except KeyError:
                    receipt = None
                stop_reason = (receipt or {}).get("stop_reason")
                stop_detail = (receipt or {}).get("stop_detail")
                if not response.get("success", False) or stop_reason in _INFRA_STOP_REASONS:
                    status = STATE_FAILED
                    error = dict(message=f"pure_vla_{stop_reason or 'tool_error'}: {stop_detail or 'delegation_failed'}")
                    break
                if stop_reason == "cancelled" or self._interrupted.is_set():
                    status = STATE_INTERRUPTED
                    break
                # Continue looping only if policy stopped cleanly before native limit and native steps remain;
                # cap iterations to prevent unbounded looping if chunks execute 0 steps.
                steps_used = (receipt or {}).get("policy_steps_used")
                if not isinstance(steps_used, int) or steps_used <= 0 or call_idx >= 8:
                    break
            if (status == STATE_COMPLETED and not self.harness.native_ended()
                    and self.harness.accepting and not self._interrupted.is_set()):
                self.harness.finalize_to_native_terminal(
                    reason="pure_vla_finalize",
                    correlation=dict(thread_id=thread_id, turn_id=turn_id),
                )
                self.last_activity_at = time.monotonic()
            if self._interrupted.is_set() and not self.harness.native_ended() and status == STATE_COMPLETED:
                status = STATE_INTERRUPTED
        except Exception as exc:
            status = STATE_FAILED
            error = dict(message=f"pure_vla_exception: {type(exc).__name__}: {exc}")
        finally:
            result = dict(status=status)
            if error is not None:
                result["error"] = error
            with self._lock:
                self.turn_result = result
                self.state = status
                self.last_activity_at = time.monotonic()
                self.turn_done.set()
            self.store.event(
                "agent.turn_completed",
                dict(thread_id=thread_id, turn_id=turn_id, status=status, **({"error": error} if error else {})),
                dict(thread_id=thread_id, turn_id=turn_id),
            )

    def interrupt(self):
        self._interrupted.set()
        self.harness.request_stop()
        worker = self._worker
        if worker is not None and worker.is_alive() and worker is not threading.current_thread():
            worker.join(timeout=15)

    def close(self):
        self.interrupt()
        with self._lock:
            self.state = STATE_CLOSED

    def owned_processes(self):
        return []

    def provenance(self):
        return dict(
            kind=self.backend_kind,
            backend=self.backend_kind,
            zero_llm=True,
            policy_adapter=self.config.wall_oss.adapter,
        )

    def completed_final_answer(self):
        return None
