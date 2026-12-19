"""Comprehensive regression & safety tests for Atom Synergy v4 (M1-M5)."""
import importlib.util
import json
import re
import tempfile
import unittest
from pathlib import Path

import numpy as np

from auriga.core.config import Config, ConfigError
from auriga.core.presentation.lean_projection import summarize_text
from auriga.cortex.context import atom_delegation_gate, delegation_gate
from auriga.runtime.policy import delegation
from auriga.runtime.tools.builtins import create_registry
from auriga.runtime.tools.definitions import public_definitions
from auriga.runtime.tools.output_contracts import DELEGATION_RECEIPT
from test_atom_l1_gripper import GRASP, GRIP, PLACE, SUB, GripperPolicy, closing, ends, opening
from test_policy_delegation import CameraRobot, DelegationFixture, FakeMonitor, temporary

HAVE_WIRE = all(importlib.util.find_spec(name) for name in ("msgpack", "msgpack_numpy", "websockets"))


def _make_row(left_xyz=(0.1, 0.2, 0.3), right_xyz=(0.4, -0.2, 0.3), left_g=1.0, right_g=1.0):
    return dict(
        left_ee_pose=[float(left_xyz[0]), float(left_xyz[1]), float(left_xyz[2]), 1.0, 0.0, 0.0, 0.0],
        right_ee_pose=[float(right_xyz[0]), float(right_xyz[1]), float(right_xyz[2]), 1.0, 0.0, 0.0, 0.0],
        left_ee_joint_state=[float(left_g)],
        right_ee_joint_state=[float(right_g)],
    )


def _robot_state_doc(*, left_xyz=(0.1, 0.2, 0.3), right_xyz=(0.4, -0.2, 0.3),
                     left_ap=1.0, right_ap=1.0, left_cmd=None, right_cmd=None):
    left_g = dict(opening_m=float(left_ap) * 0.088807166, position_m=[left_ap * 0.0444, left_ap * 0.0444])
    right_g = dict(opening_m=float(right_ap) * 0.088807166, position_m=[right_ap * 0.0444, right_ap * 0.0444])
    if left_cmd is not None:
        left_g["goal_normalized"] = float(left_cmd)
    if right_cmd is not None:
        right_g["goal_normalized"] = float(right_cmd)
    return dict(
        arms=dict(
            left=dict(ee_pose=dict(position_m=list(left_xyz), quaternion_xyzw=[0.0, 0.0, 0.0, 1.0]), gripper=left_g),
            right=dict(ee_pose=dict(position_m=list(right_xyz), quaternion_xyzw=[0.0, 0.0, 0.0, 1.0]), gripper=right_g),
        )
    )


def _store_robot_state(harness, state_doc):
    harness.latest["robot_state_ref"] = harness.store.put_artifact(
        json.dumps(state_doc).encode(), "robot_state", "application/json", "actor",
    )


class ScriptedV4Robot(CameraRobot):
    """CameraRobot with configurable per-step physical gripper apertures & EE poses in robot_state."""

    def __init__(self, root, *, aperture_seq=None, initial_left_ap=1.0, initial_right_ap=1.0, **kw):
        super().__init__(root, **kw)
        self.aperture_seq = list(aperture_seq or [])
        self.exec_idx = 0
        self.left_ap = initial_left_ap
        self.right_ap = initial_right_ap
        self.left_xyz = [0.1, 0.2, 0.3]
        self.right_xyz = [0.4, -0.2, 0.3]

    def observe(self):
        value = super().observe()
        value["robot_state"] = _robot_state_doc(
            left_xyz=self.left_xyz, right_xyz=self.right_xyz,
            left_ap=self.left_ap, right_ap=self.right_ap,
            left_cmd=self.left_ap, right_cmd=self.right_ap,
        )
        return value

    def execute(self, action, progress_callback=None, cancel_flag=None):
        rows = action.get("actions") or []
        if rows:
            last = rows[-1]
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
        return super().execute(action, progress_callback=progress_callback, cancel_flag=cancel_flag)


class FlexibleAtomPolicy:
    """Scripted Atom policy supporting task_levels, mc_remaining_steps, mc_prompt, and counterfactual."""

    def __init__(self, handler):
        self.handler = handler
        self.resets = []
        self.calls = []
        self.metadata = dict(status="ready", server="fake", recent_mode="explicit")

    def reset(self, *, task_id, context_key, **memory):
        self.resets.append(dict(task_id=task_id, context_key=context_key, **memory))

    def infer(self, capture_paths, instruction, task_instruction=None, task_levels=None, *,
              mc_remaining_steps=None, mc_prompt=None, counterfactual=False):
        assert all(Path(p).exists() for p in capture_paths), "capture missing before inference"
        call = dict(
            index=len(self.calls),
            capture_paths=list(capture_paths),
            instruction=instruction,
            task_instruction=task_instruction,
            task_levels=task_levels,
            mc_remaining_steps=mc_remaining_steps,
            mc_prompt=mc_prompt,
            counterfactual=counterfactual,
        )
        self.calls.append(call)
        return self.handler(call)


V4_BASE = dict(
    GRIP,
    atom_synergy=True,
    atom_synergy_v4=True,
    atom_lock_passive_arm=True,
    atom_arm_arbitration=True,
    atom_empty_close_retry_max=1,
    atom_empty_close_lift_m=0.035,
    atom_adaptive_budget_multiplier=1.5,
    atom_memory="episode",
    atom_l1_min_motions=1,
    atom_l1_hold_steps=0,
    atom_l1_post_close_steps=0,
    atom_l1_physical_close_check=False,
    atom_l1_settle_within_chunk=True,
    atom_l1_max_close_settle_rows=2,
    atom_l1_max_open_settle_rows=2,
    atom_kinematic_stall_guard=True,
    monitor_min_takeover_steps=48,
    monitor_adaptive=True,
    monitor_max_skip_chunks=4,
    monitor_goal_aware=True,
)


class SynergyV4ConfigSchemaAndPromptsTests(unittest.TestCase):
    def test_v4_defaults_omitted_and_validation_enforced(self):
        cfg = Config()
        wo = cfg.wall_oss
        self.assertFalse(wo.atom_synergy_v4)
        self.assertFalse(wo.atom_arm_arbitration)
        self.assertEqual(wo.atom_arm_conflict_min_disp_m, 0.08)
        self.assertEqual(wo.atom_arm_conflict_ratio, 1.8)
        self.assertEqual(wo.atom_empty_close_retry_max, 0)
        self.assertEqual(wo.atom_empty_close_lift_m, 0.035)
        self.assertEqual(wo.atom_adaptive_budget_multiplier, 1.0)
        snap = cfg.to_dict()["wall_oss"]
        for key in (
            "atom_synergy_v4", "atom_arm_arbitration", "atom_arm_conflict_min_disp_m",
            "atom_arm_conflict_ratio", "atom_empty_close_retry_max", "atom_empty_close_lift_m",
            "atom_adaptive_budget_multiplier",
        ):
            self.assertNotIn(key, snap, key)

        with self.assertRaisesRegex(ConfigError, "wall_oss_atom_synergy_v4_requires_atom_synergy"):
            Config.from_dict(dict(wall_oss=dict(GRIP, atom_synergy=False, atom_synergy_v4=True)))
        with self.assertRaisesRegex(ConfigError, "wall_oss_atom_arm_arbitration_requires_adapter_atom"):
            Config.from_dict(dict(wall_oss=dict(adapter="wallx", atom_arm_arbitration=True)))
        with self.assertRaisesRegex(ConfigError, "wall_oss_atom_empty_close_retry_requires_adapter_atom"):
            Config.from_dict(dict(wall_oss=dict(adapter="wallx", atom_empty_close_retry_max=1)))

    def test_v4_preset_json_parity_no_secrets_and_v3_untouched(self):
        root = Path(__file__).resolve().parents[1]
        v3_raw = (root / "configs" / "atom-synergy-v3.json").read_text()
        v4_raw = (root / "configs" / "atom-synergy-v4.json").read_text()
        for forbidden in ("/home/", "/root/", "/oss/", "sk-", "api_key", "codex_home",
                          "server_url", "monitor_base_url", "monitor_key_file", "vggt_endpoint"):
            self.assertNotIn(forbidden, v4_raw, forbidden)
        v3_doc = json.loads(v3_raw)
        v4_doc = json.loads(v4_raw)
        for section in ("version", "features", "model", "images", "storage"):
            self.assertEqual(v4_doc[section], v3_doc[section], section)
        v4_wo = dict(v4_doc["wall_oss"])
        self.assertIs(v4_wo.pop("atom_synergy_v4"), True)
        self.assertIs(v4_wo.pop("atom_arm_arbitration"), True)
        self.assertEqual(v4_wo.pop("atom_empty_close_retry_max"), 1)
        self.assertEqual(v4_wo.pop("atom_empty_close_lift_m"), 0.035)
        self.assertEqual(v4_wo.pop("atom_adaptive_budget_multiplier"), 1.5)
        # Trajectory correction: the brake tail at the policy hand-back is executed, and grasp snap is executed with
        # shifts of at most 2 cm, only when the policy's grasp row is within 5 cm of the planner's point.
        self.assertEqual(v4_wo.pop("fusion_mode"), "exec")
        self.assertEqual(v4_wo.pop("atom_grasp_snap"), "exec")
        self.assertEqual(v4_wo.pop("atom_grasp_snap_max_shift_m"), 0.02)
        self.assertEqual(v4_wo.pop("atom_grasp_snap_near_m"), 0.05)
        # Supervisor group: a check after every chunk and a single takeover verdict stops the call; the takeover
        # deferral, adaptive cadence, goal-aware prompt and request overrides stay at their code defaults.
        v3_wo = dict(v3_doc["wall_oss"])
        self.assertEqual(v4_wo.pop("atom_l1_monitor_every_chunks"), 1)
        self.assertEqual(v4_wo.pop("monitor_takeover_consecutive"), 1)
        for key in ("atom_l1_monitor_every_chunks", "monitor_takeover_consecutive", "monitor_min_takeover_steps",
                    "monitor_adaptive", "monitor_max_skip_chunks", "monitor_goal_aware",
                    "monitor_reasoning_effort", "monitor_max_tokens"):
            self.assertNotIn(key, v4_wo, key)
            v3_wo.pop(key, None)
        self.assertEqual(v4_wo, v3_wo)

        v4_doc["wall_oss"]["server_url"] = "ws://127.0.0.1:19655"
        v4_doc["wall_oss"]["monitor_base_url"] = "http://127.0.0.1:18890/v1"
        v4_doc["wall_oss"]["monitor_key_file"] = "/tmp/dummy.env"
        cfg = Config.from_dict(v4_doc)
        self.assertTrue(cfg.wall_oss.atom_synergy_v4)
        self.assertTrue(cfg.wall_oss.atom_arm_arbitration)
        self.assertEqual(cfg.wall_oss.atom_empty_close_retry_max, 1)
        self.assertEqual(cfg.wall_oss.atom_empty_close_lift_m, 0.035)
        self.assertEqual(cfg.wall_oss.atom_adaptive_budget_multiplier, 1.5)

        # v3 atom_settings length stays 13; v4 appends element 13 (True):
        v3_doc["wall_oss"]["server_url"] = "ws://127.0.0.1:19655"
        v3_doc["wall_oss"]["monitor_base_url"] = "http://127.0.0.1:18890/v1"
        v3_doc["wall_oss"]["monitor_key_file"] = "/tmp/dummy.env"
        cfg_v3 = Config.from_dict(v3_doc)
        atom_v3 = delegation_gate.atom_settings(cfg_v3.wall_oss)
        atom_v4 = delegation_gate.atom_settings(cfg.wall_oss)
        self.assertFalse(delegation_gate.synergy_v4_enabled(atom_v3))
        self.assertTrue(delegation_gate.synergy_v4_enabled(atom_v4))
        # Elements 0 (policy steps between supervisor checks) and 12 (takeover deferral) follow the supervisor group.
        self.assertEqual(len(atom_v3), 13)
        self.assertEqual(atom_v4[1:12], atom_v3[1:12])
        self.assertEqual((atom_v4[0], atom_v4[12]), (24, 0))
        # Grasp snap of the v4 preset: element 16 = (largest shift m, proximity gate m); absent in v3.
        self.assertEqual(delegation_gate.grasp_snap(atom_v4), (0.02, 0.05))
        self.assertIsNone(delegation_gate.grasp_snap(atom_v3))

    def test_v4_schema_examples_prompts_and_zero_benchmark_task_names(self):
        cfg = Config.from_dict(dict(
            features=dict(wall_oss=True, tool_catalog_profile="layered_v1", task_plan_required=False),
            wall_oss=dict(V4_BASE, server_url="ws://127.0.0.1:19655"),
        ))
        registry = create_registry((), runtime=cfg)
        spec = registry.spec("robot_policy_delegate", role="actor")
        schema = spec.definition["inputSchema"]
        props = schema["properties"]
        self.assertIn("subtask_queue", props)
        self.assertEqual(props["subtask_queue"]["type"], "array")
        self.assertEqual(props["subtask_queue"]["maxItems"], 5)
        self.assertNotIn("default", props["lock_passive_arm"])
        q_props = props["subtask_queue"]["items"]["properties"]
        for req_field in (
            "sub_task", "left_arm_motion", "right_arm_motion", "left_arm_ends_on",
            "right_arm_ends_on", "next_motions", "delegation_mode", "lock_passive_arm",
            "omit_global_task", "subtask_note",
        ):
            self.assertIn(req_field, q_props, req_field)
            self.assertTrue(q_props[req_field].get("description"), req_field)

        # All 3 generic v4 examples must validate cleanly, and Example 0 must NOT hardcode omit_global_task=True:
        self.assertEqual(len(schema["examples"]), 3)
        for ex in schema["examples"]:
            registry.validate("robot_policy_delegate", ex, role="actor")
            self.assertNotIn("omit_global_task", ex)
            for q_item in ex.get("subtask_queue") or ():
                self.assertNotIn("omit_global_task", q_item)

        # Prompts cover all v4.1 calibrated boundary pillars and contain ZERO benchmark task names / forbidden tokens / task nouns:
        desc = spec.definition["description"]
        dev = delegation_gate.developer_instructions(cfg)
        for needle in (
            "omit_global_task=false", "omit_global_task=true", "indirect symbolic puzzle",
            "whole_step", "subtask_queue", "coarse_handoff", "lock_passive_arm", "0.02..0.05 m",
            "perforation", "multi-tier unfastened freestanding", "One-Strike",
        ):
            self.assertIn(needle, desc, needle)
            self.assertIn(needle, dev, needle)
        for old_nag in ("1..3-step", "immediately re-delegate", "Mandatory Return"):
            self.assertNotIn(old_nag, desc, old_nag)
            self.assertNotIn(old_nag, dev, old_nag)
        blob = " ".join((
            desc, dev,
            json.dumps(atom_delegation_gate.FIELD_HELP_L1_SYNERGY_V4),
            json.dumps(atom_delegation_gate.SUBTASK_QUEUE_ITEM_HELP),
            json.dumps(atom_delegation_gate.EXAMPLES_L1_SYNERGY_V4),
        ))
        for task_name in (
            "make_toast", "fold_clothes", "arrange_largest_number", "hang_mugs", "stack_bowls",
            "sweep_blocks", "plug_in_charger", "fasten_screws", "organize_table", "classify_objects",
            "insert_peg", "build_tower", "play_stacking_toy", "fill_pen_holder", "pack_objects_into_box",
            "RoboDojo",
        ):
            self.assertNotIn(task_name.lower(), blob.lower(), task_name)
        from robocoliseum_fixtures import forbidden_tokens_in
        from test_policy_delegation import PickPlaceV9Check
        self.assertEqual(forbidden_tokens_in(blob), [])
        for noun in PickPlaceV9Check.NOUNS:
            self.assertIsNone(re.search(rf"\b{noun}(e?s)?\b", blob, re.I), noun)

        # Output contract & lean_projection cover all v4 receipt telemetry fields:
        rprops = DELEGATION_RECEIPT["properties"]
        for key in ("arm_arbitration", "empty_close_retries", "adaptive_budget_extended_steps",
                    "queue_summary", "next_action_guidance"):
            self.assertIn(key, rprops, key)
        summary = summarize_text("robot_policy_delegate", json.dumps(dict(
            request=dict(sub_task="Move red cube."),
            receipt=dict(
                delegation_id="d1", status="finished", stop_reason="motions_done",
                policy_steps_used=96, max_policy_steps=288, inference_calls=4,
                queue_summary=dict(total_subtasks=2, completed_subtasks=2, stopped_at_index=None),
                arm_arbitration=dict(resolved_mode="swapped_active_arm", requested_active_arm="left",
                                     effective_active_arm="right", active_disp_m=0.01, passive_disp_m=0.14),
                empty_close_retries=1,
                adaptive_budget_extended_steps=72,
            ),
        )))
        for token in ("queue_summary", "swapped_active_arm", "empty_close_retries", "adaptive_budget_extended_steps"):
            self.assertIn(token, summary)


class M1SubtaskQueueTests(DelegationFixture):
    def test_subtask_queue_admission_validation_fails_fast_at_zero_steps(self):
        # Unavailable under v3 (atom_synergy_v4=False): rejected both at schema & _request admission:
        policy = GripperPolicy([(closing(4), [1.0] * 32)])
        harness_v3, robot_v3 = self.harness(temporary(self), policy, wall_oss=dict(V4_BASE, atom_synergy_v4=False))
        harness_v3.tool_registry = create_registry((), runtime=harness_v3)
        with self.assertRaisesRegex(ValueError, "invalid_tool_arguments|subtask_queue_unavailable_at_this_setting"):
            self.delegate(
                harness_v3, call="q0", sub_task=SUB, left_arm_motion=GRASP, **ends("close"),
                subtask_queue=[dict(sub_task="Step 2.", left_arm_motion=GRASP, **ends("close"))],
            )
        with self.assertRaisesRegex(ValueError, "subtask_queue_unavailable_at_this_setting"):
            delegation._request(
                dict(observation_id="obs_1", sub_task=SUB, left_arm_motion=GRASP, **ends("close"),
                     subtask_queue=[dict(sub_task="Step 2.", left_arm_motion=GRASP, **ends("close"))]),
                harness_v3.config.wall_oss, 500,
            )
        self.assertEqual(robot_v3.received, [])

        # Malformed items fail fast at admission under v4 (0 steps spent):
        harness, robot = self.harness(temporary(self), policy, wall_oss=V4_BASE)
        good_item = dict(sub_task="Move cube.", left_arm_motion="Grasp cube.", **ends("close"))
        bad_cases = [
            ("too_many", [good_item] * 6),
            ("missing_subtask", [dict(left_arm_motion="Grasp cube.", **ends("close"))]),
            ("both_still", [dict(sub_task="Move cube.", **ends("none"))]),
            ("bad_ends", [dict(sub_task="Move cube.", left_arm_motion="Grasp cube.", left_arm_ends_on="drop", right_arm_ends_on="none")]),
            ("unknown_key", [dict(good_item, bogus=123)]),
            ("nested_queue", [dict(good_item, subtask_queue=[good_item])]),
            ("coarse_3_motions", [dict(
                sub_task="Insert cylinder.", left_arm_motion="Grasp.", **ends("close"),
                delegation_mode="coarse_handoff",
                next_motions=[
                    dict(left_arm_motion="Lift.", **ends("none")),
                    dict(left_arm_motion="Place.", **ends("open")),
                ],
            )]),
        ]
        for label, bad_q in bad_cases:
            with self.subTest(case=label), self.assertRaises(ValueError):
                self.delegate(
                    harness, call=f"bad-{label}", sub_task=SUB, left_arm_motion=GRASP,
                    **ends("close"), subtask_queue=bad_q,
                )
        self.assertEqual(robot.received, [])

    def test_subtask_queue_chains_three_subtasks_autonomously_with_episode_memory_and_aggregation(self):
        # 3 subtasks x 2 motions each = 6 inferences total (grasp close -> place open, x3)
        def make_moving_rows(grip_seq):
            return [_make_row(left_xyz=(0.1 + 0.008 * i, 0.2, 0.3), left_g=grip_seq[i]) for i in range(32)]

        scripts = [closing(4), opening(4)] * 3
        def handler(call):
            idx = call["index"]
            g = scripts[idx] if idx < len(scripts) else [1.0] * 32
            return dict(status="inference_completed", actions=make_moving_rows(g), chunk_length=32,
                        sim_frame=idx * 10, inference_seconds=0.01, memory_frame_ids=[0], q_l2=0.82)

        policy = FlexibleAtomPolicy(handler)
        harness, robot = self.harness(
            temporary(self), policy, robot_class=ScriptedV4Robot,
            wall_oss=dict(V4_BASE, atom_mc_min_probability=0.25, atom_mc_prompt="as_sent",
                          atom_mc_calibration_temperature=5.3, atom_empty_close_retry_max=0),
        )
        harness.tool_registry = create_registry((), runtime=harness)
        harness.delegate_monitor = FakeMonitor(["done", "done", "done"])
        resp = self.delegate(
            harness, call="q-chain",
            sub_task="Place red cube on left mat.",
            left_arm_motion="Grasp red cube.", **ends("close"),
            next_motions=[dict(left_arm_motion="Place red cube on left mat.", **ends("open"))],
            omit_global_task=True,
            subtask_queue=[
                dict(
                    sub_task="Place blue cube on center mat.",
                    left_arm_motion="Grasp blue cube.", **ends("close"),
                    next_motions=[dict(left_arm_motion="Place blue cube on center mat.", **ends("open"))],
                    omit_global_task=True,
                ),
                dict(
                    sub_task="Place green cube on right mat.",
                    left_arm_motion="Grasp green cube.", **ends("close"),
                    next_motions=[dict(left_arm_motion="Place green cube on right mat.", **ends("open"))],
                    omit_global_task=True,
                ),
            ],
        )
        receipt = resp.data["receipt"]
        self.assertEqual(receipt["status"], "finished")
        self.assertEqual(receipt["stop_reason"], "motions_done")
        qs = receipt["queue_summary"]
        self.assertEqual((qs["total_subtasks"], qs["completed_subtasks"], qs["stopped_at_index"]), (3, 3, None))
        self.assertEqual(qs["pending_subtasks"], [])
        self.assertEqual(len(qs["per_subtask_receipts"]), 3)
        self.assertEqual(receipt["inference_calls"], 6)
        self.assertEqual(len(receipt["chunk_action_ids"]), 6)
        self.assertEqual(len(set(receipt["chunk_action_ids"])), 6)  # all action_ids globally unique
        self.assertEqual(receipt["policy_steps_used"], sum(r["policy_steps_used"] for r in qs["per_subtask_receipts"]))
        # All 3 subtasks preserved the same episode_key for long-term keyframe continuity:
        self.assertEqual(len(policy.resets), 3)
        self.assertEqual(len({r["episode_key"] for r in policy.resets}), 1)
        self.assertTrue(all(r["memory"] == "episode" for r in policy.resets))
        # Every subtask refreshed observation_id:
        started_events = harness.store.events_by_type(("policy_delegation.subtask_started",))
        self.assertEqual(len(started_events), 2)
        self.assertNotEqual(started_events[0]["payload"]["observation_id"], started_events[1]["payload"]["observation_id"])
        # Episode summary accounts for all aggregated steps:
        ep_sum = harness.store.read_state("runtime", "policy_delegation")
        self.assertEqual(ep_sum["policy_native_steps"], receipt["policy_steps_used"])
        self.assertNotIn("next_action_guidance", receipt)  # clean full completion needs no recovery hint

    def test_subtask_queue_stops_immediately_on_failure_low_conf_coarse_and_low_budget(self):
        # 1) Stop immediately on atom_low_confidence at step 0 of subtask 1:
        def handler_low_conf(call):
            idx = call["index"]
            if idx == 0:
                rows = [_make_row(left_xyz=(0.1 + 0.008 * i, 0.2, 0.3), left_g=closing(4)[i]) for i in range(32)]
                return dict(status="inference_completed", actions=rows, chunk_length=32, sim_frame=0, q_l2=0.85)
            rows = [_make_row(left_xyz=(0.1 + 0.008 * i, 0.2, 0.3), left_g=1.0) for i in range(32)]
            return dict(status="inference_completed", actions=rows, chunk_length=32, sim_frame=24, q_l2=0.001)

        policy1 = FlexibleAtomPolicy(handler_low_conf)
        harness1, _ = self.harness(
            temporary(self), policy1, robot_class=ScriptedV4Robot,
            wall_oss=dict(V4_BASE, atom_mc_min_probability=0.25, atom_mc_prompt="as_sent",
                          atom_mc_calibration_temperature=5.3, atom_empty_close_retry_max=0),
        )
        harness1.tool_registry = create_registry((), runtime=harness1)
        harness1.delegate_monitor = FakeMonitor([])
        resp1 = self.delegate(
            harness1, call="q-lc",
            sub_task="Step 0.", left_arm_motion="Grasp 0.", **ends("close"),
            subtask_queue=[
                dict(sub_task="Step 1.", left_arm_motion="Grasp 1.", **ends("close")),
                dict(sub_task="Step 2.", left_arm_motion="Grasp 2.", **ends("close")),
            ],
        )
        r1 = resp1.data["receipt"]
        self.assertEqual(r1["status"], "stopped")  # subtask 0 ran chunks -> stopped, not rejected
        self.assertEqual(r1["stop_reason"], "atom_low_confidence")
        self.assertEqual(r1["queue_summary"]["completed_subtasks"], 1)
        self.assertEqual(r1["queue_summary"]["stopped_at_index"], 1)
        self.assertEqual([p["index"] for p in r1["queue_summary"]["pending_subtasks"]], [2])
        self.assertIn("next_action_guidance", r1)
        self.assertGreater(len(resp1.content), 1)  # final observation delivered since steps > 0

        # 2) Stop immediately after coarse_handoff without running subsequent queued items:
        def handler_ok(call):
            rows = [_make_row(left_xyz=(0.1 + 0.008 * i, 0.2, 0.3), left_g=closing(4)[i]) for i in range(32)]
            return dict(status="inference_completed", actions=rows, chunk_length=32, sim_frame=0, q_l2=0.85)

        policy2 = FlexibleAtomPolicy(handler_ok)
        harness2, _ = self.harness(temporary(self), policy2, robot_class=ScriptedV4Robot,
                                   wall_oss=dict(V4_BASE, atom_empty_close_retry_max=0))
        harness2.tool_registry = create_registry((), runtime=harness2)
        harness2.delegate_monitor = FakeMonitor([])
        r2 = self.delegate(
            harness2, call="q-ch",
            sub_task="Coarse step 0.", left_arm_motion="Grasp 0.", **ends("close"),
            delegation_mode="coarse_handoff",
            subtask_queue=[dict(sub_task="Step 1.", left_arm_motion="Grasp 1.", **ends("close"))],
        ).data["receipt"]
        self.assertEqual(r2["queue_summary"]["completed_subtasks"], 1)
        self.assertEqual(r2["queue_summary"]["stopped_at_index"], 0)
        self.assertEqual(len(r2["queue_summary"]["pending_subtasks"]), 1)
        self.assertEqual(len(policy2.calls), 1)
        self.assertIn("next_action_guidance", r2)

        # 3) Stop before queued subtask when remaining native steps < 40:
        policy3 = FlexibleAtomPolicy(handler_ok)
        harness3, _ = self.harness(temporary(self), policy3, robot_class=ScriptedV4Robot, step_limit=45,
                                   wall_oss=dict(V4_BASE, atom_empty_close_retry_max=0))
        harness3.tool_registry = create_registry((), runtime=harness3)
        harness3.delegate_monitor = FakeMonitor([])
        r3 = self.delegate(
            harness3, call="q-low-rem",
            sub_task="Step 0.", left_arm_motion="Grasp 0.", **ends("close"),
            subtask_queue=[dict(sub_task="Step 1.", left_arm_motion="Grasp 1.", **ends("close"))],
        ).data["receipt"]
        self.assertEqual(r3["queue_summary"]["completed_subtasks"], 1)
        self.assertEqual(r3["queue_summary"]["stopped_at_index"], 1)
        self.assertEqual(len(r3["queue_summary"]["pending_subtasks"]), 1)
        self.assertEqual(len(policy3.calls), 1)

        # 4) Stop immediately on safety_stop (ik_failure_stop):
        policy4 = FlexibleAtomPolicy(handler_ok)
        harness4, _ = self.harness(temporary(self), policy4, robot_class=ScriptedV4Robot,
                                   chunk_status="stopped", chunk_reason="ik_failure_stop",
                                   wall_oss=dict(V4_BASE, atom_empty_close_retry_max=0))
        harness4.tool_registry = create_registry((), runtime=harness4)
        harness4.delegate_monitor = FakeMonitor([])
        r4 = self.delegate(
            harness4, call="q-ik",
            sub_task="Step 0.", left_arm_motion="Grasp 0.", **ends("close"),
            subtask_queue=[dict(sub_task="Step 1.", left_arm_motion="Grasp 1.", **ends("close"))],
        ).data["receipt"]
        self.assertEqual(r4["stop_reason"], "safety_stop")
        self.assertEqual(r4["queue_summary"]["completed_subtasks"], 0)
        self.assertEqual(r4["queue_summary"]["stopped_at_index"], 0)
        self.assertEqual(len(policy4.calls), 1)

        # 5) Stop immediately on monitor_takeover:
        def handler_open_hold(call):
            rows = [_make_row(left_xyz=(0.1 + 0.008 * i, 0.2, 0.3), left_g=1.0) for i in range(32)]
            return dict(status="inference_completed", actions=rows, chunk_length=32, sim_frame=call["index"] * 24)

        policy5 = FlexibleAtomPolicy(handler_open_hold)
        harness5, _ = self.harness(
            temporary(self), policy5, robot_class=ScriptedV4Robot,
            wall_oss=dict(V4_BASE, atom_empty_close_retry_max=0, monitor_adaptive=False,
                          monitor_min_takeover_steps=0, monitor_takeover_consecutive=1,
                          atom_l1_monitor_every_chunks=1),
        )
        harness5.tool_registry = create_registry((), runtime=harness5)
        harness5.delegate_monitor = FakeMonitor(["takeover"])
        r5 = self.delegate(
            harness5, call="q-tk",
            sub_task="Step 0.", left_arm_motion="Push 0.", **ends("none"),
            subtask_queue=[dict(sub_task="Step 1.", left_arm_motion="Grasp 1.", **ends("close"))],
        ).data["receipt"]
        self.assertEqual(r5["stop_reason"], "monitor_takeover")
        self.assertEqual(r5["queue_summary"]["completed_subtasks"], 0)
        self.assertEqual(r5["queue_summary"]["stopped_at_index"], 0)
        self.assertEqual(len(r5["queue_summary"]["pending_subtasks"]), 1)
        self.assertEqual(len(policy5.calls), 1)
        self.assertIn("next_action_guidance", r5)


class M2ArmArbitrationTests(DelegationFixture):
    def test_bimanual_unlock_when_both_arms_actively_coordinating(self):
        # Requested left active (moves 0.06 m), passive right moves 0.14 m (ratio 2.33 >= 1.8), right jaw open:
        def handler(call):
            g = closing(6)
            rows = [
                _make_row(
                    left_xyz=(0.1 + 0.06 * (i / 23.0), 0.2, 0.3),
                    right_xyz=(0.4 + 0.14 * (i / 23.0), -0.2, 0.3),
                    left_g=g[i], right_g=1.0,
                )
                for i in range(32)
            ]
            return dict(status="inference_completed", actions=rows, chunk_length=32, sim_frame=0)

        policy = FlexibleAtomPolicy(handler)
        harness, robot = self.harness(temporary(self), policy, robot_class=ScriptedV4Robot,
                                      wall_oss=dict(V4_BASE, atom_empty_close_retry_max=0))
        harness.tool_registry = create_registry((), runtime=harness)
        harness.delegate_monitor = FakeMonitor([])
        # Omit lock_passive_arm (v4 default):
        resp = self.delegate(harness, call="arb-bi", sub_task=SUB, left_arm_motion=GRASP, **ends("close"))
        receipt = resp.data["receipt"]
        self.assertEqual(receipt["stop_reason"], "motions_done")
        self.assertEqual(receipt["arm_arbitration"]["resolved_mode"], "bimanual_unlocked")
        self.assertFalse(receipt["arm_arbitration"]["passive_arm_holding"])
        self.assertEqual(len(policy.calls), 1)  # 0 extra GPU calls
        # Executed EEChunkAction is NOT clamped:
        self.assertNotIn("locked_arms", robot.received[0])

    def test_single_arm_swap_counterfactual_adopts_swapped_arm_and_locks_new_passive(self):
        # Primary asks left (dead: 0.005 m) while right moves 0.14 m -> counterfactual swaps to right -> right grasps & places!
        def handler(call):
            atom = call["task_levels"]["atom"]
            if call["index"] == 0:
                assert atom["left"] is not None and atom["right"] is None
                rows = [_make_row(left_xyz=(0.1, 0.2, 0.3), right_xyz=(0.4 + 0.14 * (i / 23.0), -0.2, 0.3))
                        for i in range(32)]
                return dict(status="inference_completed", actions=rows, chunk_length=32, sim_frame=0, q_l2=0.55)
            if call["counterfactual"]:
                assert atom["right"] is not None and atom["left"] is None
                g = closing(5)
                rows = [_make_row(left_xyz=(0.1, 0.2, 0.3), right_xyz=(0.4 + 0.12 * (i / 23.0), -0.2, 0.3),
                                  left_g=1.0, right_g=g[i]) for i in range(32)]
                return dict(status="inference_completed", actions=rows, chunk_length=32, sim_frame=0, q_l2=0.86)
            # Motion 1 (Place) should now run on the swapped RIGHT arm!
            assert atom["right"] == PLACE and atom["left"] is None
            g = opening(5)
            rows = [_make_row(left_xyz=(0.1, 0.2, 0.3), right_xyz=(0.52 + 0.10 * (i / 23.0), -0.2, 0.3),
                              left_g=1.0, right_g=g[i]) for i in range(32)]
            return dict(status="inference_completed", actions=rows, chunk_length=32, sim_frame=24, q_l2=0.90)

        policy = FlexibleAtomPolicy(handler)
        harness, robot = self.harness(
            temporary(self), policy, robot_class=ScriptedV4Robot,
            wall_oss=dict(V4_BASE, atom_mc_min_probability=0.25, atom_mc_prompt="as_sent",
                          atom_mc_calibration_temperature=1.0, atom_empty_close_retry_max=0),
        )
        harness.tool_registry = create_registry((), runtime=harness)
        harness.delegate_monitor = FakeMonitor(["done"])
        resp = self.delegate(
            harness, call="arb-swap", sub_task=SUB, left_arm_motion=GRASP, **ends("close"),
            next_motions=[dict(left_arm_motion=PLACE, **ends("open"))],
        )
        receipt = resp.data["receipt"]
        self.assertEqual(receipt["stop_reason"], "motions_done")
        arb = receipt["arm_arbitration"]
        self.assertEqual(arb["resolved_mode"], "swapped_active_arm")
        self.assertEqual((arb["requested_active_arm"], arb["effective_active_arm"]), ("left", "right"))
        self.assertTrue(policy.calls[1]["counterfactual"])
        # Newly passive LEFT arm is locked in executed EEChunkAction:
        self.assertEqual(robot.received[0]["locked_arms"], ["left"])
        self.assertEqual(robot.received[1]["locked_arms"], ["left"])
        # Motion 1 ended on RIGHT arm open:
        self.assertEqual([ev["arm"] for ev in receipt["end_events"]], ["right", "right"])

    def test_aborts_cleanly_at_zero_steps_when_active_dead_and_swap_invalid(self):
        def handler(call):
            if call["index"] == 0:
                rows = [_make_row(left_xyz=(0.1, 0.2, 0.3), right_xyz=(0.4 + 0.14 * (i / 23.0), -0.2, 0.3))
                        for i in range(32)]
                return dict(status="inference_completed", actions=rows, chunk_length=32, sim_frame=0, q_l2=0.55)
            # Counterfactual swap has low confidence (0.10 < 0.25):
            rows = [_make_row(left_xyz=(0.1, 0.2, 0.3), right_xyz=(0.4 + 0.14 * (i / 23.0), -0.2, 0.3))
                    for i in range(32)]
            return dict(status="inference_completed", actions=rows, chunk_length=32, sim_frame=0, q_l2=0.10)

        policy = FlexibleAtomPolicy(handler)
        harness, robot = self.harness(
            temporary(self), policy, robot_class=ScriptedV4Robot,
            wall_oss=dict(V4_BASE, atom_mc_min_probability=0.25, atom_mc_prompt="as_sent",
                          atom_mc_calibration_temperature=1.0, atom_empty_close_retry_max=0),
        )
        harness.tool_registry = create_registry((), runtime=harness)
        harness.delegate_monitor = FakeMonitor([])
        resp = self.delegate(harness, call="arb-abort", sub_task=SUB, left_arm_motion=GRASP, **ends("close"))
        receipt = resp.data["receipt"]
        self.assertEqual(receipt["status"], "rejected")
        self.assertEqual(receipt["stop_reason"], "passive_arm_conflict")
        self.assertEqual(receipt["policy_steps_used"], 0)
        self.assertEqual(robot.received, [])
        self.assertEqual(receipt["arm_arbitration"]["resolved_mode"], "aborted_conflict")
        self.assertIn("next_action_guidance", receipt)
        self.assertEqual(len(resp.content), 1)  # 0-step abort skips resending unchanged observation
        self.assertFalse(any(path.exists() for path in robot.captures))

    def test_physical_holding_guard_never_unlocks_or_swaps_holding_passive_arm(self):
        # Right passive arm is CLOSED/HOLDING (aperture 0.35 -> 0.031 m < 0.045 m):
        def handler(call):
            g = closing(5)
            rows = [_make_row(left_xyz=(0.1, 0.2, 0.3), right_xyz=(0.4 + 0.16 * (i / 23.0), -0.2, 0.3),
                              left_g=g[i], right_g=0.35) for i in range(32)]
            return dict(status="inference_completed", actions=rows, chunk_length=32, sim_frame=0)

        policy = FlexibleAtomPolicy(handler)
        harness, robot = self.harness(
            temporary(self), policy, robot_class=ScriptedV4Robot,
            initial_left_ap=1.0, initial_right_ap=0.35,
            wall_oss=dict(V4_BASE, atom_empty_close_retry_max=0),
        )
        harness.tool_registry = create_registry((), runtime=harness)
        harness.delegate_monitor = FakeMonitor([])
        resp = self.delegate(harness, call="arb-hold", sub_task=SUB, left_arm_motion=GRASP, **ends("close"))
        receipt = resp.data["receipt"]
        self.assertEqual(receipt["arm_arbitration"]["resolved_mode"], "holding_guard_kept_locked")
        self.assertTrue(receipt["arm_arbitration"]["passive_arm_holding"])
        self.assertLess(receipt["arm_arbitration"]["passive_aperture_m"], 0.045)
        self.assertEqual(len(policy.calls), 1)  # NEVER ran swap
        self.assertEqual(robot.received[0]["locked_arms"], ["right"])  # NEVER unlocked

    def test_explicit_lock_passive_arm_true_is_never_overridden(self):
        def handler(call):
            g = closing(5)
            rows = [_make_row(left_xyz=(0.1 + 0.05 * (i / 23.0), 0.2, 0.3),
                              right_xyz=(0.4 + 0.16 * (i / 23.0), -0.2, 0.3),
                              left_g=g[i], right_g=1.0) for i in range(32)]
            return dict(status="inference_completed", actions=rows, chunk_length=32, sim_frame=0)

        policy = FlexibleAtomPolicy(handler)
        harness, robot = self.harness(temporary(self), policy, robot_class=ScriptedV4Robot,
                                      wall_oss=dict(V4_BASE, atom_empty_close_retry_max=0))
        harness.tool_registry = create_registry((), runtime=harness)
        harness.delegate_monitor = FakeMonitor([])
        resp = self.delegate(harness, call="arb-explicit", sub_task=SUB, left_arm_motion=GRASP,
                             **ends("close"), lock_passive_arm=True)
        receipt = resp.data["receipt"]
        self.assertEqual(receipt["arm_arbitration"]["resolved_mode"], "explicit_lock_kept")
        self.assertEqual(robot.received[0]["locked_arms"], ["right"])
        self.assertEqual(len(policy.calls), 1)

    @unittest.skipUnless(HAVE_WIRE, "msgpack, msgpack_numpy and websockets are policy-client dependencies")
    def test_atom_session_counterfactual_infer_does_not_corrupt_memory_or_atom_index(self):
        from xpolicylab_fake_server import FakeAtomServer
        from test_xpolicylab_client import STATE, images
        from auriga.runtime.policy.policy_workers.xpolicylab_ws_client import AtomSession, XPolicyLabClient

        native = "Organize the items on the table."
        sub = "Pick up the red cube and place it on the left mat."
        left_levels = dict(global_task=native, sub_task=sub, atom={"left": "Grasp the red cube.", "right": None})
        right_levels = dict(global_task=native, sub_task=sub, atom={"left": None, "right": "Grasp the red cube."})

        for recent_mode in ("explicit", "strict"):
            with self.subTest(recent_mode=recent_mode):
                server = FakeAtomServer()
                self.addCleanup(server.close)
                client = XPolicyLabClient(server.url, evaluation_id="eval-v4", trial_id="trial-v4", timeout_s=5.0)
                self.addCleanup(client.close)
                session = AtomSession(client, replan_steps=24, instruction_levels="model_choice",
                                      recent_mode=recent_mode)
                session.reset(task_id="generic_task", context_key="ctx-v4", memory="episode", episode_key="ep-1")
                # Advance past 60 frames so frame pruning has exercised (clock=72, 15 recent frames):
                session.add_frames([images(0)["cam_head"]], sim_steps=[0], step_ticks=1)
                session.infer(images(0), STATE, sub, native, left_levels, mc_remaining_steps=144, mc_prompt="as_sent")
                session.add_frames([images(k % 200)["cam_head"] for k in range(1, 73)],
                                   sim_steps=list(range(1, 73)), step_ticks=1)
                primary = session.infer(images(1), STATE, sub, native, left_levels,
                                        mc_remaining_steps=144, mc_prompt="as_sent")
                snap_before = (
                    session.clock, session.atom_index, list(session.atom_starts), session.inferences,
                    sorted(session.frames.keys()), session.short_term, session.stride, session.atom_key,
                )
                primary_obs = server.observations[-1]
                cf = session.infer(images(1), STATE, sub, native, right_levels,
                                   mc_remaining_steps=144, mc_prompt="as_sent", counterfactual=True)
                snap_after = (
                    session.clock, session.atom_index, list(session.atom_starts), session.inferences,
                    sorted(session.frames.keys()), session.short_term, session.stride, session.atom_key,
                )
                cf_obs = server.observations[-1]
                self.assertEqual(server.errors, [])
                self.assertTrue(cf["counterfactual"])
                self.assertEqual(snap_before, snap_after)
                self.assertEqual(cf_obs["sim_frame"], primary_obs["sim_frame"])
                self.assertEqual(cf_obs["atom_index"], primary_obs["atom_index"])
                self.assertEqual(
                    [f["sim_frame"] for f in cf_obs["atom_memory_v1"]["recent"]],
                    [f["sim_frame"] for f in primary_obs["atom_memory_v1"]["recent"]],
                )
                self.assertEqual(
                    [f["sim_frame"] for f in cf_obs["atom_memory_v1"]["atoms"]],
                    [f["sim_frame"] for f in primary_obs["atom_memory_v1"]["atoms"]],
                )
                self.assertEqual(cf_obs["atom_task"], right_levels["atom"])
                # Subsequent chunk advances cleanly with zero corruption:
                session.add_frames([images(k % 200)["cam_head"] for k in range(73, 97)],
                                   sim_steps=list(range(73, 97)), step_ticks=1)
                nxt = session.infer(images(2), STATE, sub, native, right_levels,
                                    mc_remaining_steps=120, mc_prompt="as_sent")
                self.assertEqual(server.errors, [])
                self.assertEqual(nxt["sim_frame"], 96)
                self.assertEqual(nxt["atom_index"], primary["atom_index"])


class M3EmptyCloseAndTwoStageCoarseHandoffTests(DelegationFixture):
    def test_empty_close_micro_recovery_lifts_opens_and_retries_once_without_advancing_to_place(self):
        # Chunk 0: left closes, physical aperture collapses to 0.01 (empty!) -> M3.1 lifts +0.035m & opens (12 steps).
        # Chunk 1 (re-grasp): left closes, physical aperture = 0.40 (holding!) -> advances to motion 1 (Place)!
        # Chunk 2 (Place): left opens -> motions_done!
        def handler(call):
            idx = call["index"]
            atom = call["task_levels"]["atom"]
            if idx == 0:
                assert atom["left"] == GRASP
                g = closing(4)
                rows = [_make_row(left_xyz=(0.1 + 0.005 * i, 0.2, 0.3), left_g=g[i]) for i in range(32)]
                return dict(status="inference_completed", actions=rows, chunk_length=32, sim_frame=0)
            if idx == 1:
                # Must STILL be on GRASP (NOT advanced to PLACE carrying air!):
                assert atom["left"] == GRASP
                g = closing(4)
                rows = [_make_row(left_xyz=(0.15 + 0.005 * i, 0.2, 0.31), left_g=g[i]) for i in range(32)]
                return dict(status="inference_completed", actions=rows, chunk_length=32, sim_frame=24)
            assert atom["left"] == PLACE
            g = opening(4)
            rows = [_make_row(left_xyz=(0.25 + 0.005 * i, 0.2, 0.35), left_g=g[i]) for i in range(32)]
            return dict(status="inference_completed", actions=rows, chunk_length=32, sim_frame=48)

        # Execution order on robot: [0]=Chunk0(empty 0.01), [1]=12-step recovery(open 1.0), [2]=Chunk1(holding 0.40), [3]=Chunk2(open 1.0)
        policy = FlexibleAtomPolicy(handler)
        harness, robot = self.harness(
            temporary(self), policy, robot_class=ScriptedV4Robot,
            aperture_seq=[dict(left=0.01), dict(left=1.0), dict(left=0.40), dict(left=1.0)],
            wall_oss=dict(V4_BASE, atom_empty_close_retry_max=1, atom_empty_close_lift_m=0.035),
        )
        harness.tool_registry = create_registry((), runtime=harness)
        harness.delegate_monitor = FakeMonitor(["done"])
        resp = self.delegate(
            harness, call="empty-retry-1", sub_task=SUB, left_arm_motion=GRASP, **ends("close"),
            next_motions=[dict(left_arm_motion=PLACE, **ends("open"))],
        )
        receipt = resp.data["receipt"]
        self.assertEqual(receipt["stop_reason"], "motions_done")
        self.assertEqual(receipt["empty_close_retries"], 1)
        self.assertEqual(receipt["inference_calls"], 3)
        self.assertEqual(len(robot.received), 4)  # chunk0 + recovery + chunk1 + chunk2
        rec_action = robot.received[1]
        self.assertEqual(rec_action["policy_provenance"]["generator"], "atom_empty_close_micro_recovery")
        self.assertEqual(len(rec_action["actions"]), 12)
        z_start = robot.received[0]["actions"][-1]["left_ee_pose"][2]
        z_end = rec_action["actions"][-1]["left_ee_pose"][2]
        self.assertAlmostEqual(z_end - z_start, 0.035, places=4)
        self.assertGreaterEqual(rec_action["actions"][-1]["left_ee_joint_state"][0], 0.95)
        # Passive right arm remained steady during recovery:
        self.assertEqual(rec_action["actions"][0]["right_ee_pose"][:3], rec_action["actions"][-1]["right_ee_pose"][:3])

        # Verify retry cap is strictly bounded (<= atom_empty_close_retry_max) even if re-grasp also collapses empty:
        policy2 = FlexibleAtomPolicy(handler)
        harness2, robot2 = self.harness(
            temporary(self), policy2, robot_class=ScriptedV4Robot,
            aperture_seq=[dict(left=0.01), dict(left=1.0), dict(left=0.01), dict(left=1.0)],
            wall_oss=dict(V4_BASE, atom_empty_close_retry_max=1, atom_empty_close_lift_m=0.035),
        )
        harness2.tool_registry = create_registry((), runtime=harness2)
        harness2.delegate_monitor = FakeMonitor(["done"])
        r2 = self.delegate(
            harness2, call="empty-retry-cap", sub_task=SUB, left_arm_motion=GRASP, **ends("close"),
            next_motions=[dict(left_arm_motion=PLACE, **ends("open"))],
        ).data["receipt"]
        self.assertEqual(r2["empty_close_retries"], 1)  # strictly <= 1, never loops!

    def test_two_stage_coarse_handoff_grasp_plus_transport_kinematic_settle_and_monitor_done(self):
        # 1) 2-stage coarse_handoff: motion 0 (close) -> motion 1 (none, moves 0.12m then settles 0.005m) -> motions_done + handoff_state!
        def handler_settle(call):
            idx = call["index"]
            if idx == 0:
                g = closing(4)
                rows = [_make_row(left_xyz=(0.1 + 0.004 * i, 0.2, 0.3), left_g=g[i]) for i in range(32)]
                return dict(status="inference_completed", actions=rows, chunk_length=32, sim_frame=0)
            if idx == 1:
                # Transport chunk A: moves 0.12 m cleanly:
                rows = [_make_row(left_xyz=(0.15 + 0.12 * (i / 23.0), 0.2, 0.38), left_g=0.35) for i in range(32)]
                return dict(status="inference_completed", actions=rows, chunk_length=32, sim_frame=10)
            # Transport chunk B: arrives and settles (< 0.020 m excursion):
            rows = [_make_row(left_xyz=(0.27 + 0.005 * (i / 23.0), 0.2, 0.38), left_g=0.35) for i in range(32)]
            return dict(status="inference_completed", actions=rows, chunk_length=32, sim_frame=34)

        policy1 = FlexibleAtomPolicy(handler_settle)
        harness1, _ = self.harness(
            temporary(self), policy1, robot_class=ScriptedV4Robot,
            wall_oss=dict(V4_BASE, atom_empty_close_retry_max=0, call_budget_max_steps=144),
        )
        harness1.tool_registry = create_registry((), runtime=harness1)
        harness1.delegate_monitor = FakeMonitor(["normal", "normal"])
        r1 = self.delegate(
            harness1, call="ch2-settle",
            sub_task="Grasp cylinder and carry above opening.",
            left_arm_motion="Grasp cylinder.", **ends("close"),
            next_motions=[dict(left_arm_motion="Carry cylinder right above opening.", **ends("none"))],
            delegation_mode="coarse_handoff",
        ).data["receipt"]
        self.assertEqual(r1["stop_reason"], "motions_done")
        self.assertIn("settled kinematically", r1["stop_detail"])
        self.assertEqual(r1["motion_reached"], 2)
        self.assertEqual(r1["max_policy_steps"], 288)
        self.assertIn("handoff_state", r1)
        self.assertIn("next_action_guidance", r1)

        # 2) 2-stage coarse_handoff ending on monitor_done during motion 1:
        policy2 = FlexibleAtomPolicy(handler_settle)
        harness2, _ = self.harness(
            temporary(self), policy2, robot_class=ScriptedV4Robot,
            wall_oss=dict(V4_BASE, atom_empty_close_retry_max=0, monitor_adaptive=False,
                          monitor_min_takeover_steps=0, atom_l1_monitor_every_chunks=1),
        )
        harness2.tool_registry = create_registry((), runtime=harness2)
        harness2.delegate_monitor = FakeMonitor(["done"])
        r2 = self.delegate(
            harness2, call="ch2-mon",
            sub_task="Grasp cylinder and carry above opening.",
            left_arm_motion="Grasp cylinder.", **ends("close"),
            next_motions=[dict(left_arm_motion="Carry cylinder right above opening.", **ends("none"))],
            delegation_mode="coarse_handoff",
        ).data["receipt"]
        self.assertEqual(r2["stop_reason"], "monitor_done")
        self.assertEqual(r2["motion_reached"], 2)
        self.assertIn("handoff_state", r2)
        self.assertIn("next_action_guidance", r2)


class M5AdaptiveBudgetExtensionTests(DelegationFixture):
    def _moving_policy(self, q_val=0.80, disp=0.10):
        def handler(call):
            idx = call["index"]
            x0 = 0.1 + 0.02 * idx
            rows = [_make_row(left_xyz=(x0 + disp * (i / 23.0), 0.2, 0.3), left_g=1.0) for i in range(32)]
            return dict(status="inference_completed", actions=rows, chunk_length=32, sim_frame=idx * 24, q_l2=q_val)
        return FlexibleAtomPolicy(handler)

    def test_adaptive_budget_extends_once_when_healthy_and_respects_guards(self):
        # 1) Healthy high-confidence run: 48 -> 72 (+24 once, never extends twice!):
        policy = self._moving_policy(q_val=0.80, disp=0.10)
        harness, _ = self.harness(
            temporary(self), policy, robot_class=ScriptedV4Robot, step_limit=1000,
            wall_oss=dict(V4_BASE, call_budget_max_steps=48, atom_adaptive_budget_multiplier=1.5,
                          atom_mc_min_probability=0.25, atom_mc_prompt="as_sent",
                          atom_mc_calibration_temperature=5.3, atom_empty_close_retry_max=0),
        )
        harness.tool_registry = create_registry((), runtime=harness)
        harness.delegate_monitor = FakeMonitor(["normal"] * 10)
        r = self.delegate(harness, call="ext-ok", sub_task=SUB, left_arm_motion="Push lever.", **ends("none")).data["receipt"]
        self.assertEqual(r["stop_reason"], "max_policy_steps")
        self.assertEqual(r["adaptive_budget_extended_steps"], 24)
        self.assertEqual(r["policy_steps_used"], 72)
        self.assertEqual(r["max_policy_steps"], 72)

        # 2) Low q_l2 (< 0.45) does NOT extend:
        policy_lowq = self._moving_policy(q_val=0.35, disp=0.10)
        harness_lq, _ = self.harness(
            temporary(self), policy_lowq, robot_class=ScriptedV4Robot, step_limit=1000,
            wall_oss=dict(V4_BASE, call_budget_max_steps=48, atom_adaptive_budget_multiplier=1.5,
                          atom_mc_min_probability=0.25, atom_mc_prompt="as_sent",
                          atom_mc_calibration_temperature=5.3, atom_empty_close_retry_max=0),
        )
        harness_lq.tool_registry = create_registry((), runtime=harness_lq)
        harness_lq.delegate_monitor = FakeMonitor(["normal"] * 10)
        r_lq = self.delegate(harness_lq, call="ext-lq", sub_task=SUB, left_arm_motion="Push lever.", **ends("none")).data["receipt"]
        self.assertEqual(r_lq["policy_steps_used"], 48)
        self.assertNotIn("adaptive_budget_extended_steps", r_lq)

        # 3) Stalled chunks (disp=0.005m -> ee_stall_3cm) does NOT extend:
        policy_stall = self._moving_policy(q_val=0.85, disp=0.005)
        harness_st, _ = self.harness(
            temporary(self), policy_stall, robot_class=ScriptedV4Robot, step_limit=1000,
            wall_oss=dict(V4_BASE, call_budget_max_steps=48, atom_adaptive_budget_multiplier=1.5,
                          atom_mc_min_probability=0.25, atom_mc_prompt="as_sent",
                          atom_mc_calibration_temperature=5.3, atom_empty_close_retry_max=0),
        )
        harness_st.tool_registry = create_registry((), runtime=harness_st)
        harness_st.delegate_monitor = FakeMonitor(["normal"] * 10)
        r_st = self.delegate(harness_st, call="ext-st", sub_task=SUB, left_arm_motion="Push lever.", **ends("none")).data["receipt"]
        self.assertEqual(r_st["policy_steps_used"], 48)
        self.assertNotIn("adaptive_budget_extended_steps", r_st)

        # 4) Episode reserve guard: step_limit=70, fraction=0.8 -> reserve=14, after 48 steps native_rem=22, 22-24=-2 < 14 -> NO extension!
        policy_res = self._moving_policy(q_val=0.85, disp=0.10)
        harness_res, _ = self.harness(
            temporary(self), policy_res, robot_class=ScriptedV4Robot, step_limit=70,
            wall_oss=dict(V4_BASE, call_budget_max_steps=48, atom_adaptive_budget_multiplier=1.5,
                          atom_mc_min_probability=0.25, atom_mc_prompt="as_sent",
                          atom_mc_calibration_temperature=5.3, atom_empty_close_retry_max=0),
        )
        harness_res.tool_registry = create_registry((), runtime=harness_res)
        harness_res.delegate_monitor = FakeMonitor(["normal"] * 10)
        r_res = self.delegate(harness_res, call="ext-res", sub_task=SUB, left_arm_motion="Push lever.", **ends("none")).data["receipt"]
        self.assertEqual(r_res["policy_steps_used"], 48)
        self.assertNotIn("adaptive_budget_extended_steps", r_res)


class V41GuidanceAndCircuitBreakerTests(DelegationFixture):
    def test_one_strike_takeover_low_conf_circuit_breaker_and_compliance(self):
        cfg_v4 = Config.from_dict(dict(
            features=dict(wall_oss=True),
            wall_oss=dict(V4_BASE, server_url="ws://127.0.0.1:19655"),
        )).wall_oss
        cfg_v3 = Config.from_dict(dict(
            features=dict(wall_oss=True),
            wall_oss=dict(V4_BASE, atom_synergy_v4=False, server_url="ws://127.0.0.1:19655"),
        )).wall_oss

        # v3 emits no v4 guidance:
        self.assertIsNone(delegation._build_next_action_guidance(
            dict(stop_reason="monitor_takeover", delegation_mode="whole_step"), cfg_v3
        ))

        # 1) First monitor_takeover -> One-Strike guidance (no 1..3-step nagging):
        g_tk1 = delegation._build_next_action_guidance(
            dict(stop_reason="monitor_takeover", delegation_mode="whole_step"), cfg_v4, prior_calls=[]
        )
        self.assertIn("Supervisor requested takeover", g_tk1)
        self.assertIn("finish THIS failed subtask directly with robot_action", g_tk1)
        self.assertNotIn("1..3-step", g_tk1)

        # 2) First atom_low_confidence -> One-Strike confidence guidance:
        g_lc1 = delegation._build_next_action_guidance(
            dict(stop_reason="atom_low_confidence", delegation_mode="whole_step"), cfg_v4, prior_calls=[]
        )
        self.assertIn("Policy confidence gate rejected", g_lc1)
        self.assertIn("execute THIS subtask directly with robot_action", g_lc1)

        # 3) Second consecutive non-progress (takeover->takeover, takeover->low_conf, low_conf->takeover) -> circuit breaker:
        for prev_reason, curr_reason in (
            ("monitor_takeover", "monitor_takeover"),
            ("monitor_takeover", "atom_low_confidence"),
            ("atom_low_confidence", "monitor_takeover"),
            ("atom_low_confidence", "atom_low_confidence"),
        ):
            with self.subTest(prev=prev_reason, curr=curr_reason):
                g_cb = delegation._build_next_action_guidance(
                    dict(stop_reason=curr_reason, delegation_mode="whole_step"),
                    cfg_v4,
                    prior_calls=[dict(stop_reason="motions_done"), dict(stop_reason=prev_reason)],
                )
                self.assertIn("Consecutive policy delegations ended without completion", g_cb)
                self.assertIn("finish the current motion phase directly with robot_action", g_cb)

        # 4) Clean motions_done breaks the streak -> next monitor_takeover is back to One-Strike:
        g_reset = delegation._build_next_action_guidance(
            dict(stop_reason="monitor_takeover", delegation_mode="whole_step"),
            cfg_v4,
            prior_calls=[dict(stop_reason="monitor_takeover"), dict(stop_reason="motions_done")],
        )
        self.assertIn("Supervisor requested takeover", g_reset)
        self.assertNotIn("Consecutive policy delegations", g_reset)

        # 5) Partial subtask_queue with >= 1 completed subtask breaks prior takeover streak:
        g_q_prog = delegation._build_next_action_guidance(
            dict(
                stop_reason="monitor_takeover",
                delegation_mode="whole_step",
                queue_summary=dict(completed_subtasks=1, pending_subtasks=[dict(index=2, sub_task="Step 2.")]),
            ),
            cfg_v4,
            prior_calls=[dict(stop_reason="monitor_takeover")],
        )
        self.assertIn("Supervisor requested takeover", g_q_prog)
        self.assertNotIn("Consecutive policy delegations", g_q_prog)
        self.assertIn("1 queued subtask(s) remain pending", g_q_prog)

        # 6) coarse_handoff completion keeps terminal alignment + resume guidance:
        for ok_reason in ("motions_done", "monitor_done"):
            g_ch = delegation._build_next_action_guidance(
                dict(stop_reason=ok_reason, delegation_mode="coarse_handoff"), cfg_v4
            )
            self.assertIn("robot_action + geometry_query", g_ch)
            self.assertIn("0.02..0.05 m", g_ch)
            self.assertIn("robot_policy_delegate", g_ch)

        # 7) All guidance strings are free of forbidden tokens and benchmark task nouns:
        from robocoliseum_fixtures import forbidden_tokens_in
        from test_policy_delegation import PickPlaceV9Check
        samples = [
            g_tk1, g_lc1, g_reset, g_q_prog,
            delegation._build_next_action_guidance(
                dict(stop_reason="monitor_takeover", delegation_mode="whole_step"),
                cfg_v4, prior_calls=[dict(stop_reason="monitor_takeover")],
            ),
            delegation._build_next_action_guidance(
                dict(stop_reason="motions_done", delegation_mode="coarse_handoff"), cfg_v4,
            ),
            delegation._build_next_action_guidance(
                dict(stop_reason="passive_arm_conflict", delegation_mode="whole_step"), cfg_v4,
            ),
            delegation._build_next_action_guidance(
                dict(stop_reason="safety_stop", delegation_mode="whole_step",
                     queue_summary=dict(completed_subtasks=0, pending_subtasks=[dict(index=1, sub_task="Step 1.")])),
                cfg_v4,
            ),
        ]
        all_guidance = " ".join(samples)
        self.assertEqual(forbidden_tokens_in(all_guidance), [])
        for noun in PickPlaceV9Check.NOUNS:
            self.assertIsNone(re.search(rf"\b{noun}(e?s)?\b", all_guidance, re.I), noun)

    def test_episode_two_consecutive_takeovers_trigger_circuit_breaker_and_reset_on_done(self):
        def handler(call):
            rows = [_make_row(left_xyz=(0.1 + 0.008 * i, 0.2, 0.3), left_g=1.0) for i in range(32)]
            return dict(status="inference_completed", actions=rows, chunk_length=32, sim_frame=call["index"] * 24)

        policy = FlexibleAtomPolicy(handler)
        harness, _ = self.harness(
            temporary(self), policy, robot_class=ScriptedV4Robot,
            wall_oss=dict(V4_BASE, atom_empty_close_retry_max=0, monitor_adaptive=False,
                          monitor_min_takeover_steps=0, monitor_takeover_consecutive=1,
                          atom_l1_monitor_every_chunks=1),
        )
        harness.tool_registry = create_registry((), runtime=harness)
        harness.delegate_monitor = FakeMonitor(["takeover", "takeover", "done", "takeover"])

        # Call 1: first monitor_takeover -> One-Strike guidance
        r1 = self.delegate(harness, call="ep-tk1", sub_task="Push item.", left_arm_motion="Push item.", **ends("none")).data["receipt"]
        self.assertEqual(r1["stop_reason"], "monitor_takeover")
        self.assertIn("Supervisor requested takeover", r1["next_action_guidance"])
        self.assertNotIn("Consecutive policy delegations", r1["next_action_guidance"])

        # Call 2: second consecutive monitor_takeover -> circuit-breaker guidance
        r2 = self.delegate(harness, call="ep-tk2", sub_task="Push item.", left_arm_motion="Push item.", **ends("none")).data["receipt"]
        self.assertEqual(r2["stop_reason"], "monitor_takeover")
        self.assertIn("Consecutive policy delegations ended without completion", r2["next_action_guidance"])

        # Call 3: clean monitor_done -> no takeover guidance, resets consecutive streak
        r3 = self.delegate(harness, call="ep-ok3", sub_task="Press button.", left_arm_motion="Press button.", **ends("none")).data["receipt"]
        self.assertEqual(r3["stop_reason"], "monitor_done")
        self.assertNotIn("next_action_guidance", r3)

        # Call 4: monitor_takeover after clean completion -> back to One-Strike guidance
        r4 = self.delegate(harness, call="ep-tk4", sub_task="Push item.", left_arm_motion="Push item.", **ends("none")).data["receipt"]
        self.assertEqual(r4["stop_reason"], "monitor_takeover")
        self.assertIn("Supervisor requested takeover", r4["next_action_guidance"])
        self.assertNotIn("Consecutive policy delegations", r4["next_action_guidance"])


if __name__ == "__main__":
    unittest.main()
