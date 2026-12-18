"""Comprehensive regression & safety tests for System 2 <-> Action Model Pareto tiers (P2-P5)."""
import asyncio
from copy import deepcopy
import json
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from auriga.apps.evaluation.episode import episode_summary, record_evaluation, wait_benchmark
from auriga.apps.evaluation.native_evidence import load_native_evidence
from auriga.apps.gateway.server import native_terminal_admission_stop
from auriga.apps.gateway.workbench import Workbench
from auriga.apps.library.scoring import classify_episode_result, load_effective_summary
from auriga.core.config import Config, ConfigError, OMITTED_DEFAULT_FIELDS
from auriga.cortex.context import atom_delegation_gate, delegation_gate
from auriga.cortex.session.model_proxy import ModelRequestProxy
from auriga.cortex.session.pure_vla import PureVlaSession
from auriga.runtime.harness import Harness
from auriga.runtime.tools.builtins import create_registry
from test_atom_l1_gripper import GRASP, GRIP, PLACE, SUB, GripperPolicy, closing, ends, opening
from test_atom_synergy_v4 import FlexibleAtomPolicy, ScriptedV4Robot, V4_BASE, _make_row, _robot_state_doc
from test_policy_delegation import CameraRobot, DelegationFixture, FakeMonitor, temporary

REPO = Path(__file__).resolve().parents[1]


class BoundedHorizonRobot(ScriptedV4Robot):
    """Robot with explicit native_step_limit, WaitAction support, and official evaluation output."""

    def __init__(self, root, *, native_step_limit=120, eval_score=0.75, eval_success=False,
                 enable_wait_cap=True, **kw):
        super().__init__(root, **kw)
        self.native_step_limit = native_step_limit
        self.eval_score = eval_score
        self.eval_success = eval_success
        self.enable_wait_cap = enable_wait_cap
        self.native_steps = 0
        self.wait_actions = []
        self.ee_chunk_actions = []
        self.all_actions = []

    def start(self):
        caps = super().start()
        caps = deepcopy(caps)
        caps["action_budget"] = dict(native_step_limit=self.native_step_limit)
        if self.enable_wait_cap:
            caps["bounded_wait"] = dict(max_native_steps=50, native_control_hz=25.0)
            path_kinds = list(caps.get("path_kinds") or ["backend_free"])
            if "hold" not in path_kinds:
                path_kinds.append("hold")
            caps["path_kinds"] = path_kinds
        return caps

    def execute(self, action, progress_callback=None, cancel_flag=None):
        self.all_actions.append(action)
        if "hold_native_steps" in action:
            steps = int(action["hold_native_steps"])
            remaining = max(0, self.native_step_limit - self.native_steps)
            executed = min(steps, remaining)
            self.native_steps += executed
            self.sim_step += executed
            self.native += executed
            self.wait_actions.append((action["action_id"], executed))
            ended = self.native_steps >= self.native_step_limit
            terminal = dict(
                ended=ended,
                reason="native_step_limit" if ended else None,
                success=self.eval_success if ended else None,
                native_action_count=self.native_steps,
                native_step_limit=self.native_step_limit,
            )
            obs = self.observe()
            return dict(
                status="completed",
                reason=None,
                executed_native_steps=executed,
                physics_advanced=executed > 0,
                terminal_observation=obs,
                episode_terminal=terminal,
            )
        rows = action.get("actions") or []
        self.ee_chunk_actions.append(action)
        remaining = max(0, self.native_step_limit - self.native_steps)
        executed = min(len(rows), remaining) if rows else 0
        self.native_steps += executed
        self.sim_step += executed
        self.native += executed
        if rows and executed > 0:
            last = rows[executed - 1]
            self.left_xyz = list(last["left_ee_pose"][:3])
            self.right_xyz = list(last["right_ee_pose"][:3])
            self.left_ap = float(last["left_ee_joint_state"][0])
            self.right_ap = float(last["right_ee_joint_state"][0])
        if self.exec_idx < len(self.aperture_seq):
            override = self.aperture_seq[self.exec_idx]
            if override is not None:
                if "left" in override:
                    self.left_ap = float(override["left"])
                if "right" in override:
                    self.right_ap = float(override["right"])
        self.exec_idx += 1
        ended = self.native_steps >= self.native_step_limit
        terminal = dict(
            ended=ended,
            reason="native_step_limit" if ended else None,
            success=self.eval_success if ended else None,
            native_action_count=self.native_steps,
            native_step_limit=self.native_step_limit,
        )
        obs = self.observe()
        capture = self._capture(max(1, executed))
        return dict(
            status="completed",
            reason=None,
            executed_native_steps=executed,
            physics_advanced=executed > 0,
            terminal_observation=obs,
            policy_capture=capture,
            episode_terminal=terminal,
        )

    def evaluate(self, final_check=True):
        return dict(
            task_success=bool(self.eval_success),
            normalized_score=float(self.eval_score),
            valid_episode=True,
            evaluator_actions=self.native_steps,
            success_authority="robodojo_environment",
        )

    def save_video(self):
        return dict(videos=[])

    def close(self):
        return dict(native_close_acknowledged=True, returncode=0)


class ParetoConfigAndPresetTests(unittest.TestCase):
    def test_new_wall_oss_fields_default_omitted_and_validated(self):
        cfg = Config()
        wo = cfg.wall_oss
        self.assertIsNone(wo.atom_pareto_tier)
        self.assertIsNone(wo.atom_max_actor_calls)
        self.assertFalse(wo.atom_finalize_on_call_cap)
        snap = cfg.to_dict()["wall_oss"]
        for key in ("atom_pareto_tier", "atom_max_actor_calls", "atom_finalize_on_call_cap"):
            self.assertNotIn(key, snap, key)
            self.assertIn(("wall_oss", key), OMITTED_DEFAULT_FIELDS)

        with self.assertRaisesRegex(ConfigError, "wall_oss_atom_pareto_tier_requires_adapter_atom"):
            Config.from_dict(dict(wall_oss=dict(adapter="wallx", atom_pareto_tier="balanced")))
        with self.assertRaisesRegex(ConfigError, "wall_oss_atom_pareto_tier_pure_vla_requires_gate_none"):
            Config.from_dict(dict(wall_oss=dict(GRIP, atom_pareto_tier="pure_vla")))
        with self.assertRaisesRegex(ConfigError, "wall_oss_atom_max_actor_calls_requires_adapter_atom"):
            Config.from_dict(dict(wall_oss=dict(adapter="wallx", atom_max_actor_calls=10)))
        with self.assertRaisesRegex(ConfigError, "wall_oss_atom_finalize_on_call_cap_requires_atom_max_actor_calls"):
            Config.from_dict(dict(wall_oss=dict(adapter="atom", atom_finalize_on_call_cap=True)))

        # Default window trim mode still rejects < 24; anchor_preserving allows down to 4:
        with self.assertRaisesRegex(ConfigError, "trim_max_inline_images_requires_0_or_at_least_24"):
            Config.from_dict(dict(images=dict(trim_mode="window", trim_max_inline_images=16)))
        with self.assertRaisesRegex(ConfigError, "trim_max_inline_images_requires_0_or_at_least_4"):
            Config.from_dict(dict(images=dict(trim_mode="anchor_preserving", trim_max_inline_images=3)))
        for limit in (4, 8, 16):
            ok = Config.from_dict(dict(images=dict(trim_mode="anchor_preserving", trim_max_inline_images=limit)))
            self.assertEqual(ok.images.trim_max_inline_images, limit)

    def test_anchor_preserving_small_image_limits_in_model_proxy(self):
        # window mode continues to reject 8 (preserving existing contract); anchor_preserving accepts 4/8/16:
        with self.assertRaises(ValueError):
            ModelRequestProxy("http://127.0.0.1:9", image_trim_mode="window", max_inline_images=8)
        for limit in (4, 8, 16):
            proxy = ModelRequestProxy("http://127.0.0.1:9", image_trim=True,
                                      image_trim_mode="anchor_preserving", max_inline_images=limit)
            try:
                img = dict(type="input_image", image_url="data:image/webp;base64," + "A" * 200)
                items = []
                for step in range(8):
                    items.append(dict(type="function_call", call_id=f"c{step}", name="robot_observe", arguments="{}"))
                    items.append(dict(type="function_call_output", call_id=f"c{step}",
                                      output=[deepcopy(img), deepcopy(img), deepcopy(img)]))
                req = dict(model="gpt-6.2-sol", input=items)
                body = json.dumps(req).encode()
                trimmed, _ = proxy._prepare_responses_body(dict(identity=dict(native_thread_id="t")), req, body)
                self.assertLessEqual(len(proxy.wire.image_locations(trimmed)), limit)
            finally:
                proxy.close()

    def test_p2_p3_p4_p5_presets_load_validate_and_contain_zero_secrets(self):
        expected = {
            "exp-pareto-p2-balanced.json": dict(
                tier="balanced", calls=26, fin=True, effort="medium", self_briefing=False,
                ext_perc=True, block=4, imgs=16, max_steps=240, frac=0.85, mon=4, l1_mon=3,
                takeover_consec=2, min_takeover=48,
            ),
            "exp-pareto-p3-vla-primary.json": dict(
                tier="vla_primary", calls=10, fin=True, effort="low", self_briefing=False,
                ext_perc=False, block=2, imgs=8, max_steps=400, frac=0.95, mon=6, l1_mon=5,
                takeover_consec=2, min_takeover=96,
            ),
            "exp-pareto-p4-oneturn-vla.json": dict(
                tier="oneturn_vla", calls=1, fin=True, effort="low", self_briefing=False,
                ext_perc=False, block=2, imgs=4, max_steps=1400, frac=1.0, mon=4, l1_mon=4,
                takeover_consec=99, min_takeover=48,
            ),
            "exp-pareto-p5-pure-vla.json": dict(
                tier="pure_vla", calls=None, fin=False, effort="low", self_briefing=False,
                ext_perc=False, block=2, imgs=4, max_steps=1400, frac=1.0,
            ),
            "exp-pareto-p3-macro-10turn.json": dict(
                tier="vla_primary", calls=10, fin=True, effort="low", self_briefing=False,
                ext_perc=False, block=2, imgs=8, max_steps=2000, frac=0.8, mon=4, l1_mon=None,
                takeover_consec=2, min_takeover=0, gate="pickplace_v9",
            ),
            "exp-pareto-p2-macro-26turn.json": dict(
                tier="balanced", calls=26, fin=True, effort="medium", self_briefing=False,
                ext_perc=True, block=4, imgs=16, max_steps=2000, frac=0.8, mon=4, l1_mon=None,
                takeover_consec=2, min_takeover=0, gate="pickplace_v9",
            ),
            "exp-pareto-p1-macro-full.json": dict(
                tier=None, calls=None, fin=False, effort="high", self_briefing=True,
                ext_perc=True, block=10, imgs=60, max_steps=2000, frac=0.8, mon=4, l1_mon=None,
                takeover_consec=2, min_takeover=0, gate="pickplace_v9",
            ),
        }
        for filename, spec in expected.items():
            raw = (REPO / "configs" / filename).read_text()
            for forbidden in ("/home/", "/root/", "/oss/", "sk-", "api_key", "codex_home",
                              "server_url", "monitor_base_url", "monitor_key_file", "vggt_endpoint"):
                self.assertNotIn(forbidden, raw, f"{filename} leaked {forbidden}")
            doc = json.loads(raw)
            doc["wall_oss"]["server_url"] = "ws://127.0.0.1:19655"
            if spec["tier"] != "pure_vla":
                doc["wall_oss"]["monitor_base_url"] = "http://127.0.0.1:18890/v1"
                doc["wall_oss"]["monitor_key_file"] = "/tmp/dummy.env"
            doc["run"] = dict(benchmark=True)
            cfg = Config.from_dict(doc).validate_launch()
            self.assertEqual(cfg.wall_oss.atom_pareto_tier, spec["tier"])
            self.assertEqual(cfg.wall_oss.atom_max_actor_calls, spec["calls"])
            self.assertEqual(cfg.wall_oss.atom_finalize_on_call_cap, spec["fin"])
            self.assertEqual(cfg.model.effort, spec["effort"])
            self.assertEqual(cfg.model.max_completed_responses, 180)
            self.assertEqual(cfg.features.self_briefing, spec["self_briefing"])
            self.assertEqual(cfg.features.external_perception, spec["ext_perc"])
            self.assertEqual(cfg.features.lean_projection_block, spec["block"])
            self.assertEqual(cfg.images.trim_max_inline_images, spec["imgs"])
            self.assertEqual(cfg.wall_oss.call_budget_max_steps, spec["max_steps"])
            self.assertEqual(cfg.wall_oss.call_budget_fraction, spec["frac"])
            if spec["tier"] != "pure_vla":
                self.assertEqual(cfg.wall_oss.monitor_every_chunks, spec["mon"])
                self.assertEqual(cfg.wall_oss.atom_l1_monitor_every_chunks, spec["l1_mon"])
                self.assertEqual(cfg.wall_oss.monitor_takeover_consecutive, spec["takeover_consec"])
                self.assertEqual(cfg.wall_oss.monitor_min_takeover_steps, spec["min_takeover"])
            else:
                self.assertEqual(cfg.wall_oss.gate, "none")
                self.assertEqual(cfg.wall_oss.instruction_levels, "l3")
                self.assertIsNone(cfg.wall_oss.ik_failure_stop_steps)

    def test_pareto_prompts_are_zero_task_name_agents_md_compliant(self):
        from robocoliseum_fixtures import forbidden_tokens_in
        from test_policy_delegation import PickPlaceV9Check

        for tier, calls, expected_needles in (
            ("balanced", 26, ("Pareto tier (balanced)", "26 LLM call(s)", "subtask_queue")),
            ("vla_primary", 10, ("Pareto tier (vla_primary)", "10 LLM call(s)", "1..2-step terminal fixes")),
            ("oneturn_vla", 1, ("Pareto tier (oneturn_vla)", "1-Turn Whole-Task VLA Plan", "subtask_queue")),
        ):
            cfg = Config.from_dict(dict(
                features=dict(wall_oss=True, tool_catalog_profile="layered_v1", task_plan_required=False),
                wall_oss=dict(V4_BASE, server_url="ws://127.0.0.1:19655",
                              atom_pareto_tier=tier, atom_max_actor_calls=calls,
                              atom_finalize_on_call_cap=True),
            ))
            registry = create_registry((), runtime=cfg)
            desc = registry.spec("robot_policy_delegate", role="actor").definition["description"]
            dev = delegation_gate.developer_instructions(cfg)
            for needle in expected_needles:
                self.assertIn(needle, desc, f"{tier}: missing {needle} in tool description")
            self.assertIn(tier, dev)
            blob = desc + "\n" + dev
            for task_name in (
                "make_toast", "fold_clothes", "arrange_largest_number", "hang_mugs", "stack_bowls",
                "sweep_blocks", "plug_in_charger", "fasten_screws", "organize_table", "classify_objects",
                "insert_peg", "build_tower", "play_stacking_toy", "fill_pen_holder", "pack_objects_into_box",
                "RoboDojo",
            ):
                self.assertNotIn(task_name.lower(), blob.lower(), f"{tier}: leaked {task_name}")
            self.assertEqual(forbidden_tokens_in(blob), [])
            for noun in PickPlaceV9Check.NOUNS:
                self.assertIsNone(re.search(rf"\b{noun}(e?s)?\b", blob, re.I), f"{tier}: leaked noun {noun}")


class CallCapFinalizerTests(DelegationFixture):
    def _build_harness(self, root, policy, *, wall_oss_extra, robot_kwargs=None):
        robot = BoundedHorizonRobot(root, **(robot_kwargs or {}))
        cfg = Config.from_dict(dict(
            features=dict(wall_oss=True, task_plan_required=False, enable_wait=True,
                          observation_profile="rgb_proprio_v1", motion_review=False,
                          external_perception=False),
            wall_oss=dict(V4_BASE, server_url="ws://127.0.0.1:19655", **wall_oss_extra),
        ))
        from auriga.core.storage.store import Store
        store = Store(Path(root), dict(run_id="pareto-test", episode_id="ep-1",
                                       env_instance_id="env-1", env_generation=1))
        self.addCleanup(store.close)
        harness = Harness(store, robot, config=cfg, task_plan_required=False)
        harness.delegate_policy = policy
        harness.delegate_monitor = FakeMonitor(["done"])
        harness.start()
        harness.thread_id = "thread-pareto"
        return harness, robot, store

    def test_vla_primary_call_cap_pads_to_native_ended_and_scores_without_penalty(self):
        root = temporary(self)
        script = [(closing(4), [1.0] * 32), (opening(4), [1.0] * 32)]
        policy = GripperPolicy(script)
        harness, robot, store = self._build_harness(
            root, policy,
            wall_oss_extra=dict(atom_pareto_tier="vla_primary", atom_max_actor_calls=10,
                                atom_finalize_on_call_cap=True, call_budget_max_steps=400,
                                call_budget_fraction=0.95),
            robot_kwargs=dict(native_step_limit=120, eval_score=0.67, eval_success=False),
        )
        # Simulate that Call #10 just completed before this tool call:
        store.set_state("runtime", "model_requests", dict(completed_calls=10))
        response = harness.handle_tool(dict(
            threadId="thread-pareto", turnId="turn-1", callId="call-10",
            tool="robot_policy_delegate",
            arguments=dict(
                observation_id=harness.latest["observation_id"],
                sub_task=SUB,
                left_arm_motion=GRASP,
                **ends("close"),
                next_motions=[dict(left_arm_motion=PLACE, **ends("open"))],
            ),
        ))
        self.assertTrue(response["success"])
        self.assertTrue(harness.native_ended())
        self.assertEqual(robot.native_steps, 120)
        self.assertGreater(len(robot.wait_actions), 0)
        # Official scoring preserves true native score with scored_episode=True and zero task_limit penalty:
        evaluation = record_evaluation(store, harness.identity, robot.evaluate(final_check=True))
        (Path(root) / "evaluation.json").write_text(json.dumps(evaluation))
        fake_session = SimpleNamespace(
            thread_id="thread-pareto", turn_result=dict(status="completed"),
            model="gpt-6.2-sol", provider="fixture", price_card=None,
            model_limit_reached=None, model_proxy=None, backend_kind="codex",
        )
        summary = episode_summary(store, harness.identity, fake_session, harness,
                                  benchmark=True, final_status="completed", started_at=0.0)
        summary["cleanup_status"] = "completed"
        summary = classify_episode_result(summary, "completed")
        (Path(root) / "summary.json").write_text(json.dumps(summary))
        effective = load_effective_summary(Path(root))
        self.assertTrue(effective["scored_episode"])
        self.assertEqual(effective["primary_outcome"], "scored_failure")
        self.assertAlmostEqual(effective["normalized_score"], 0.67, places=4)
        self.assertEqual(effective["native_episode"]["ended"], True)

    def test_oneturn_vla_return_home_when_both_arms_empty_vs_skipped_when_holding(self):
        # Case A: Both arms open & away from start -> smooth return-home executes before hold padding!
        root_open = temporary(self)
        def open_handler(call):
            # Move left arm +0.20 m away while keeping both grippers open (1.0):
            return dict(actions=[_make_row(left_xyz=(0.30, 0.20, 0.30), right_xyz=(0.40, -0.20, 0.30),
                                           left_g=1.0, right_g=1.0) for _ in range(32)],
                        sim_frame=call["index"] * 24, chunk_length=32, q_l2=0.8)
        policy_open = FlexibleAtomPolicy(open_handler)
        harness_open, robot_open, store_open = self._build_harness(
            root_open, policy_open,
            wall_oss_extra=dict(atom_pareto_tier="oneturn_vla", atom_max_actor_calls=1,
                                atom_finalize_on_call_cap=True, call_budget_max_steps=1400,
                                call_budget_fraction=1.0, monitor_takeover_consecutive=99,
                                atom_mc_min_probability=0.0),
            robot_kwargs=dict(native_step_limit=120, eval_score=1.0, eval_success=True),
        )
        store_open.set_state("runtime", "model_requests", dict(completed_calls=1))
        harness_open.handle_tool(dict(
            threadId="thread-pareto", turnId="turn-1", callId="call-open",
            tool="robot_wait",
            arguments=dict(observation_id=harness_open.latest["observation_id"], native_steps=10),
        ))
        # Move arm away manually via one EEChunk before simulating call cap so we test return-home cleanly:
        root_open2 = temporary(self)
        harness_open2, robot_open2, store_open2 = self._build_harness(
            root_open2, policy_open,
            wall_oss_extra=dict(atom_pareto_tier="oneturn_vla", atom_max_actor_calls=1,
                                atom_finalize_on_call_cap=True, call_budget_max_steps=1400,
                                call_budget_fraction=1.0, monitor_takeover_consecutive=99,
                                atom_mc_min_probability=0.0, monitor_every_chunks=1,
                                atom_l1_monitor_every_chunks=1),
            robot_kwargs=dict(native_step_limit=120, eval_score=1.0, eval_success=True),
        )
        store_open2.set_state("runtime", "model_requests", dict(completed_calls=1))
        harness_open2.handle_tool(dict(
            threadId="thread-pareto", turnId="turn-1", callId="call-del-open",
            tool="robot_policy_delegate",
            arguments=dict(
                observation_id=harness_open2.latest["observation_id"],
                sub_task=SUB,
                left_arm_motion="Push the object.",
                left_arm_ends_on="none",
                right_arm_ends_on="none",
            ),
        ))
        self.assertTrue(harness_open2.native_ended())
        fin_events = store_open2.events_by_type(("pareto.call_cap_finalized",))
        self.assertEqual(len(fin_events), 1)
        self.assertTrue(fin_events[0]["payload"]["return_home_attempted"])
        self.assertFalse(fin_events[0]["payload"]["return_home_skipped_holding"])
        # Final left EE returned cleanly back to initial x=0.10:
        self.assertAlmostEqual(robot_open2.left_xyz[0], 0.10, places=3)

        # Case B: Left gripper closed/holding an object -> return-home MUST be skipped (never drop held object!):
        root_hold = temporary(self)
        def hold_handler(call):
            return dict(actions=[_make_row(left_xyz=(0.30, 0.20, 0.30), right_xyz=(0.40, -0.20, 0.30),
                                           left_g=0.35, right_g=1.0) for _ in range(32)],
                        sim_frame=call["index"] * 24, chunk_length=32, q_l2=0.8)
        policy_hold = FlexibleAtomPolicy(hold_handler)
        harness_hold, robot_hold, store_hold = self._build_harness(
            root_hold, policy_hold,
            wall_oss_extra=dict(atom_pareto_tier="oneturn_vla", atom_max_actor_calls=1,
                                atom_finalize_on_call_cap=True, call_budget_max_steps=1400,
                                call_budget_fraction=1.0, monitor_takeover_consecutive=99,
                                atom_mc_min_probability=0.0, monitor_every_chunks=1,
                                atom_l1_monitor_every_chunks=1),
            robot_kwargs=dict(native_step_limit=120, eval_score=0.5, eval_success=False),
        )
        store_hold.set_state("runtime", "model_requests", dict(completed_calls=1))
        harness_hold.handle_tool(dict(
            threadId="thread-pareto", turnId="turn-1", callId="call-del-hold",
            tool="robot_policy_delegate",
            arguments=dict(
                observation_id=harness_hold.latest["observation_id"],
                sub_task=SUB,
                left_arm_motion="Hold the object.",
                left_arm_ends_on="none",
                right_arm_ends_on="none",
            ),
        ))
        self.assertTrue(harness_hold.native_ended())
        fin_hold = store_hold.events_by_type(("pareto.call_cap_finalized",))
        self.assertEqual(len(fin_hold), 1)
        self.assertFalse(fin_hold[0]["payload"]["return_home_attempted"])
        self.assertTrue(fin_hold[0]["payload"]["return_home_skipped_holding"])
        # Left gripper stayed closed (0.35) and held its pose (0.30) — object was NEVER dropped!
        self.assertAlmostEqual(robot_hold.left_ap, 0.35, places=3)
        self.assertAlmostEqual(robot_hold.left_xyz[0], 0.30, places=3)

    def test_oneturn_vla_terminal_release_takeover_does_not_abort_subtask_queue(self):
        root = temporary(self)
        # Subtask 0 (close + open), 1 oneturn_vla continuation retry (close + open), Subtask 1 (close + open):
        script = [
            (closing(4), [1.0] * 32), (opening(4), [1.0] * 32),
            (closing(4), [1.0] * 32), (opening(4), [1.0] * 32),
            (closing(4), [1.0] * 32), (opening(4), [1.0] * 32),
        ]
        base_policy = GripperPolicy(script)

        def mc_handler(call):
            out = base_policy.infer(
                call["capture_paths"], call["instruction"],
                task_instruction=call["task_instruction"], task_levels=call["task_levels"],
            )
            out["q_l2"] = 0.85
            return out

        policy = FlexibleAtomPolicy(mc_handler)
        harness, robot, store = self._build_harness(
            root, policy,
            wall_oss_extra=dict(atom_pareto_tier="oneturn_vla", atom_max_actor_calls=1,
                                atom_finalize_on_call_cap=True, call_budget_max_steps=1400,
                                call_budget_fraction=1.0, monitor_takeover_consecutive=99,
                                atom_mc_min_probability=0.0, monitor_goal_aware=True),
            robot_kwargs=dict(native_step_limit=300, eval_score=1.0, eval_success=True,
                              aperture_seq=[dict(left=0.45), dict(left=1.0),
                                            dict(left=0.45), dict(left=1.0),
                                            dict(left=0.45), dict(left=1.0)]),
        )
        # Supervisor emits takeover on terminal release check of subtask 0, then done on subtask 1:
        harness.delegate_monitor = FakeMonitor([
            "takeover",
            "takeover",
            "done",
        ])
        store.set_state("runtime", "model_requests", dict(completed_calls=1))
        res = harness.handle_tool(dict(
            threadId="thread-pareto", turnId="turn-1", callId="call-q",
            tool="robot_policy_delegate",
            arguments=dict(
                observation_id=harness.latest["observation_id"],
                sub_task="Subtask 0",
                left_arm_motion=GRASP,
                **ends("close"),
                next_motions=[dict(left_arm_motion=PLACE, **ends("open"))],
                subtask_queue=[dict(
                    sub_task="Subtask 1",
                    left_arm_motion=GRASP,
                    **ends("close"),
                    next_motions=[dict(left_arm_motion=PLACE, **ends("open"))],
                )],
            ),
        ))
        self.assertTrue(res["success"])
        receipt = store.read("policy_delegation_receipt", "delegation-call-q")
        self.assertEqual(receipt["queue_summary"]["total_subtasks"], 2)
        self.assertEqual(receipt["queue_summary"]["completed_subtasks"], 2)
        self.assertIn("continuing oneturn_vla", receipt["queue_summary"]["per_subtask_receipts"][0]["stop_detail"])
        self.assertTrue(harness.native_ended())
        self.assertEqual(robot.native_steps, 300)

    def test_hook2_proxy_admission_call_cap_and_wait_benchmark_finalization(self):
        # When Call N only called a read-only tool, Call N+1 is refused locally by model_proxy.admission_call_cap
        # (0 upstream calls) and wait_benchmark cleanly finalizes to native_episode.ended == True.
        root = temporary(self)
        policy = GripperPolicy([(closing(4), [1.0] * 32)])
        harness, robot, store = self._build_harness(
            root, policy,
            wall_oss_extra=dict(atom_pareto_tier="vla_primary", atom_max_actor_calls=2,
                                atom_finalize_on_call_cap=True),
            robot_kwargs=dict(native_step_limit=80, eval_score=0.5, eval_success=False),
        )
        proxy = SimpleNamespace(
            request_count=2,
            admission_closed=dict(reason="atom_pareto_call_cap", cancelled_calls=0),
            admission_refusals=1,
            transport_blocked=False,
            close_admission=lambda reason: dict(reason="atom_pareto_call_cap", cancelled_calls=0),
        )
        harness.model_proxy = proxy
        import threading
        done_ev = threading.Event()
        done_ev.set()
        fake_session = SimpleNamespace(
            state="failed", turn_done=done_ev, thread_id="thread-pareto", turn_id="turn-1",
            turn_result=dict(status="failed", error=dict(message="episode_closed")),
            model="gpt-6.2-sol", provider="fixture", price_card=None,
            model_limit_reached=threading.Event(), model_proxy=proxy, backend_kind="codex",
        )
        wb = SimpleNamespace(
            session=fake_session, harness=harness, store=store, config=harness.config,
            identity=harness.identity, control_lock=asyncio.Lock(),
            current_unknown_actions=lambda: False, has_active_programs=lambda: False,
        )
        asyncio.run(wait_benchmark(wb, asyncio.Event()))
        self.assertTrue(harness.native_ended())
        self.assertEqual(robot.native_steps, 80)
        # native_terminal_admission_stop recognizes closure so server.py records zero infrastructure_error:
        closure = native_terminal_admission_stop(harness)
        self.assertIsNotNone(closure)
        self.assertEqual(closure["refused_requests"], 1)

    def test_stationary_ee_chunk_fallback_when_wait_disabled(self):
        root = temporary(self)
        def hold_handler(call):
            return dict(actions=[_make_row(left_xyz=(0.25, 0.15, 0.28), right_xyz=(0.40, -0.20, 0.30),
                                           left_g=0.30, right_g=1.0) for _ in range(32)],
                        sim_frame=call["index"] * 24, chunk_length=32, q_l2=0.8)
        policy = FlexibleAtomPolicy(hold_handler)
        harness, robot, store = self._build_harness(
            root, policy,
            wall_oss_extra=dict(atom_pareto_tier="vla_primary", atom_max_actor_calls=1,
                                atom_finalize_on_call_cap=True, monitor_every_chunks=1,
                                atom_l1_monitor_every_chunks=1),
            robot_kwargs=dict(native_step_limit=100, eval_score=0.5, eval_success=False,
                              enable_wait_cap=False),
        )
        store.set_state("runtime", "model_requests", dict(completed_calls=1))
        harness.handle_tool(dict(
            threadId="thread-pareto", turnId="turn-1", callId="call-ee-fallback",
            tool="robot_policy_delegate",
            arguments=dict(
                observation_id=harness.latest["observation_id"],
                sub_task=SUB,
                left_arm_motion="Hold the object.",
                left_arm_ends_on="none",
                right_arm_ends_on="none",
            ),
        ))
        self.assertTrue(harness.native_ended())
        self.assertEqual(robot.native_steps, 100)
        self.assertEqual(len(robot.wait_actions), 0)
        stationary_chunks = [a for a in robot.ee_chunk_actions
                             if (a.get("policy_provenance") or {}).get("generator") == "atom_pareto_stationary_hold"]
        self.assertGreater(len(stationary_chunks), 0)
        # Held pose and closed gripper were preserved across stationary fallback chunks:
        self.assertAlmostEqual(robot.left_xyz[0], 0.25, places=3)
        self.assertAlmostEqual(robot.left_ap, 0.30, places=3)

    def test_hook1_on_robot_wait_and_hook3_on_completed_text_turn(self):
        # Hook 1 on robot_wait when call cap already reached:
        root1 = temporary(self)
        harness1, robot1, store1 = self._build_harness(
            root1, GripperPolicy([]),
            wall_oss_extra=dict(atom_pareto_tier="balanced", atom_max_actor_calls=26,
                                atom_finalize_on_call_cap=True),
            robot_kwargs=dict(native_step_limit=90, eval_score=0.8, eval_success=False),
        )
        store1.set_state("runtime", "model_requests", dict(completed_calls=26))
        res = harness1.handle_tool(dict(
            threadId="thread-pareto", turnId="turn-1", callId="call-wait-26",
            tool="robot_wait",
            arguments=dict(observation_id=harness1.latest["observation_id"], native_steps=10),
        ))
        self.assertTrue(res["success"])
        self.assertTrue(harness1.native_ended())
        self.assertEqual(robot1.native_steps, 90)

        # Hook 3: actor ends turn with text at Call N without a physical tool call -> wait_benchmark finalizes
        # without ever issuing a continuation turn (run_turn call count stays 0):
        root2 = temporary(self)
        harness2, robot2, store2 = self._build_harness(
            root2, GripperPolicy([]),
            wall_oss_extra=dict(atom_pareto_tier="balanced", atom_max_actor_calls=4,
                                atom_finalize_on_call_cap=True),
            robot_kwargs=dict(native_step_limit=70, eval_score=0.5, eval_success=False),
        )
        store2.set_state("runtime", "model_requests", dict(completed_calls=4))
        import threading
        done_ev = threading.Event()
        done_ev.set()
        run_turn_calls = []
        fake_session = SimpleNamespace(
            state="completed", turn_done=done_ev, thread_id="thread-pareto", turn_id="turn-1",
            turn_result=dict(status="completed"), completed_final_answer=lambda: "Done.",
            model="gpt-6.2-sol", provider="fixture", price_card=None,
            model_limit_reached=threading.Event(), model_proxy=None, backend_kind="codex",
            run_turn=lambda *a, **kw: run_turn_calls.append((a, kw)),
        )
        wb = SimpleNamespace(
            session=fake_session, harness=harness2, store=store2, config=harness2.config,
            identity=harness2.identity, control_lock=asyncio.Lock(),
            current_unknown_actions=lambda: False, has_active_programs=lambda: False,
        )
        asyncio.run(wait_benchmark(wb, asyncio.Event()))
        self.assertEqual(run_turn_calls, [])
        self.assertTrue(harness2.native_ended())
        self.assertEqual(robot2.native_steps, 70)

    def test_real_model_proxy_admission_call_cap_refuses_locally_with_zero_upstream_calls(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading
        from urllib.error import HTTPError
        from urllib.request import Request, urlopen

        hits = []
        sse_body = (
            'event: response.completed\n'
            'data: {"type":"response.completed","response":{"id":"resp-1","status":"completed",'
            '"output":[],"usage":{"input_tokens":10,"output_tokens":5,"total_tokens":15}}}\n\n'
        ).encode()

        class Upstream(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length)
                hits.append(self.path)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(sse_body)))
                self.end_headers()
                self.wfile.write(sse_body)
            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        upstream_url = f"http://127.0.0.1:{server.server_address[1]}"

        with ModelRequestProxy(upstream_url, max_requests=180) as proxy:
            proxy.admission_call_cap = 1
            payload = json.dumps(dict(model="gpt-6.2-sol", stream=True, input=[])).encode()
            req1 = Request(proxy.base_url + "/responses", data=payload,
                           headers={"Content-Type": "application/json", "thread-id": "actor-t"})
            with urlopen(req1, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                self.assertIn(b"response.completed", resp.read())
            self.assertEqual(proxy.request_count, 1)
            self.assertEqual(len(hits), 1)
            self.assertIsNone(proxy.admission_closed)

            req2 = Request(proxy.base_url + "/responses", data=payload,
                           headers={"Content-Type": "application/json", "thread-id": "actor-t"})
            with self.assertRaises(HTTPError) as err:
                urlopen(req2, timeout=5)
            self.assertEqual(err.exception.code, 409)
            self.assertEqual(proxy.request_count, 1)
            self.assertEqual(len(hits), 1)
            self.assertEqual(proxy.admission_refusals, 1)
            self.assertEqual(proxy.admission_closed["reason"], "atom_pareto_call_cap")
            self.assertFalse(proxy.transport_blocked)

    def test_oneturn_vla_initial_input_attaches_observation_id_and_camera_views(self):
        from auriga.core.presentation.actor_presentation import ActorPresentation

        root = temporary(self)
        robot = BoundedHorizonRobot(root, native_step_limit=120)
        preset = json.loads((REPO / "configs" / "exp-pareto-p4-oneturn-vla.json").read_text())
        preset["wall_oss"]["server_url"] = "ws://127.0.0.1:19655"
        preset["wall_oss"]["monitor_base_url"] = "http://127.0.0.1:18890/v1"
        preset["wall_oss"]["monitor_key_file"] = "/tmp/dummy.env"
        preset["features"]["record_video"] = False
        preset["features"]["export_video"] = False
        preset["features"]["terminal"] = False
        preset["features"]["observation_profile"] = "rgb_proprio_v1"
        preset["features"]["motion_review"] = False
        cfg = Config.from_dict(preset)
        wb = Workbench(Path(root) / "run-p4-init", task="test_task", gpu=0, robot=robot, config=cfg)
        self.addCleanup(lambda: asyncio.run(wb.close()))
        obs = wb.harness.start()
        prompt, extra_items = wb._oneturn_vla_initial_input("Complete the task.", obs)
        self.assertIn(obs["observation_id"], prompt)
        self.assertIn("1-Turn Whole-Task VLA Plan", prompt)
        img_items = [item for item in extra_items if item.get("type") == "image"]
        self.assertEqual(len(img_items), len(obs["cameras"]))
        self.assertTrue(all(str(item.get("url", "")).startswith("data:image/") for item in img_items))
        # ActorPresentation aliases obs-... in prompt text and restores it cleanly back to the real observation_id:
        pres = wb.harness.actor_presentation
        presented_prompt = pres.present_text(prompt)
        presented_extra = pres.present(extra_items)
        self.assertIn("obs_1", presented_prompt)
        self.assertNotIn(obs["observation_id"], presented_prompt)
        self.assertEqual(pres.restore(dict(observation_id="obs_1"))["observation_id"], obs["observation_id"])
        self.assertEqual(len([i for i in presented_extra if i.get("type") == "image"]), len(obs["cameras"]))


class PureVlaZeroTokenTests(DelegationFixture):
    def test_pure_vla_end_to_end_zero_tokens_and_scored_episode(self):
        root = temporary(self)
        robot = BoundedHorizonRobot(root, native_step_limit=64, eval_score=1.0, eval_success=True)

        def pure_handler(call):
            return dict(actions=[_make_row() for _ in range(32)],
                        sim_frame=call["index"] * 16, chunk_length=32)

        policy = FlexibleAtomPolicy(pure_handler)
        preset = json.loads((REPO / "configs" / "exp-pareto-p5-pure-vla.json").read_text())
        preset["wall_oss"]["server_url"] = "ws://127.0.0.1:19655"
        preset["features"]["record_video"] = False
        preset["features"]["export_video"] = False
        preset["features"]["terminal"] = False
        preset["features"]["observation_profile"] = "rgb_proprio_v1"
        preset["features"]["motion_review"] = False
        cfg = Config.from_dict(preset)

        with patch("auriga.runtime.policy.delegate_policy.XPolicyLabProcessPolicy", return_value=policy):
            wb = Workbench(Path(root) / "run-p5", task="test_task", gpu=0, robot=robot, config=cfg)
            self.assertIsInstance(wb.session, PureVlaSession)

            async def run_all():
                await wb.start(prompt=None, benchmark=True)
                finished = await wait_benchmark(wb, asyncio.Event())
                if not finished:
                    await wb.stop("native_episode_ended")
                evaluation = await asyncio.to_thread(wb.observer_evaluate)
                (wb.root / "evaluation.json").write_text(json.dumps(evaluation, indent=2))
                summary = episode_summary(
                    wb.store, wb.identity, wb.session, wb.harness,
                    benchmark=True, final_status="completed", started_at=0.0,
                )
                cleanup = await wb.close()
                summary["cleanup"] = cleanup
                summary["cleanup_status"] = "completed"
                summary = classify_episode_result(summary, "completed")
                (wb.root / "summary.json").write_text(json.dumps(summary, indent=2))
                return summary

            summary = asyncio.run(run_all())

        effective = load_effective_summary(wb.root)
        self.assertTrue(effective["scored_episode"])
        self.assertEqual(effective["primary_outcome"], "scored_success")
        self.assertTrue(effective["task_success"])
        self.assertEqual(effective["normalized_score"], 1.0)
        self.assertTrue(effective["native_episode"]["ended"])
        self.assertEqual(effective["native_episode"]["native_action_count"], 64)
        # Strictly ZERO LLM tokens and ZERO relay calls:
        self.assertEqual(effective["token_usage"]["total"]["total_tokens"], 0)
        self.assertEqual(effective["model_requests"]["completed_calls"], 0)
        self.assertEqual(effective["model_usage_relay"]["calls"], 0)
        self.assertEqual(effective["model_usage_relay"]["total"]["total_tokens"], 0)
        # 100% VLA physical step duty cycle, zero monitor calls:
        pd = effective["policy_delegation"]
        self.assertEqual(pd["policy_native_steps"], 64)
        self.assertEqual(pd["monitor_checks"], 0)
        self.assertEqual(pd["monitor_tokens"], 0)
        # Native evidence reader accepts pure_vla manifest cleanly:
        manifest = json.loads((wb.root / "manifest.json").read_text())
        self.assertEqual(manifest["agent_backend"]["kind"], "pure_vla")
        ev = load_native_evidence(wb.root, manifest, profile="report")
        self.assertFalse(ev.log_present)

    def test_pure_vla_surfaces_policy_server_error_as_infrastructure_failure(self):
        root = temporary(self)
        robot = BoundedHorizonRobot(root, native_step_limit=64, eval_score=0.0, eval_success=False)

        def broken_handler(call):
            raise RuntimeError("ws_connection_reset")

        policy = FlexibleAtomPolicy(broken_handler)
        preset = json.loads((REPO / "configs" / "exp-pareto-p5-pure-vla.json").read_text())
        preset["wall_oss"]["server_url"] = "ws://127.0.0.1:19655"
        preset["features"]["record_video"] = False
        preset["features"]["export_video"] = False
        preset["features"]["terminal"] = False
        preset["features"]["observation_profile"] = "rgb_proprio_v1"
        preset["features"]["motion_review"] = False
        cfg = Config.from_dict(preset)

        with patch("auriga.runtime.policy.delegate_policy.XPolicyLabProcessPolicy", return_value=policy):
            wb = Workbench(Path(root) / "run-p5-err", task="test_task", gpu=0, robot=robot, config=cfg)

            async def run_err():
                await wb.start(prompt=None, benchmark=True)
                await wait_benchmark(wb, asyncio.Event())
                res = dict(wb.session.turn_result or {})
                await wb.close()
                return res

            turn_result = asyncio.run(run_err())
        self.assertEqual(turn_result["status"], "failed")
        self.assertIn("pure_vla_policy_error", turn_result["error"]["message"])
        # Must NOT have padded after an infrastructure crash!
        self.assertFalse(wb.harness.native_ended())
        self.assertEqual(robot.native_steps, 0)


if __name__ == "__main__":
    unittest.main()
