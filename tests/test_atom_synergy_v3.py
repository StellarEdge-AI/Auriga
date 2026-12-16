"""Comprehensive regression tests for Atom Synergy v3 (P0 token/cache hygiene + P1/Confidence-Synergy)."""
import io
import json
import math
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch
import urllib.error

import numpy as np

from auriga.core.config import Config, ConfigError
from auriga.core.presentation.actor_output import ActorOutput
from auriga.core.presentation.actor_payload import lean_v2_display
from auriga.core.presentation.actor_presentation import ActorPresentation
from auriga.core.presentation.lean_compact import LeanCompact, TOOLS as LEAN_COMPACT_TOOLS
from auriga.core.presentation.lean_projection import SUMMARIZED_TOOLS, project_request, summarize_text
from auriga.core.storage.store import Store
from auriga.core.tool_output import StructuredText, ToolResponse
from auriga.cortex.context.actor_instructions import OPTIONAL_PLANNING_INSTRUCTIONS, instructions as actor_instructions
from auriga.cortex.session.codex import CodexSession
from auriga.cortex.session.model_proxy import ModelRequestProxy
from auriga.robot.model.arx_contract import EE_CHUNK_POSE_CONVENTION, FRAME_ID, validate_ee_chunk
from auriga.robot.motion.ee_chunk_motion import clamp_passive_arms
from auriga.runtime.policy import delegation
from auriga.runtime.policy.confidence_signals import (
    assess_chunk_health,
    calibrate_probability,
    compute_mc_remaining_steps,
    select_replan_steps,
    should_run_adaptive_monitor,
)
from auriga.runtime.policy.progress_monitor import GptProgressMonitor, SEQUENCE_TEXT_GOAL_AWARE, sequence_prompt
from auriga.runtime.tools.builtins import create_registry
from auriga.runtime.tools.definitions import public_definitions
from auriga.runtime.tools.output_contracts import CONTRACTS
from auriga.runtime.tools.registry import validator_for
from test_atom_l1_gripper import GRASP, GRIP, PLACE, SUB, GripperPolicy, closing, ends, opening
from test_policy_delegation import DelegationFixture, FakeMonitor, FakePolicy, temporary


def _make_row(left_xyz=(0.1, 0.2, 0.3), right_xyz=(0.4, -0.2, 0.3), left_g=1.0, right_g=1.0):
    return dict(
        left_ee_pose=[*left_xyz, 1.0, 0.0, 0.0, 0.0],
        right_ee_pose=[*right_xyz, 1.0, 0.0, 0.0, 0.0],
        left_ee_joint_state=[left_g],
        right_ee_joint_state=[right_g],
    )


class P0ReceiptHygieneTests(unittest.TestCase):
    def test_lean_v2_offloads_huge_collision_witnesses_and_preserves_diagnostics(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp), dict(run_id="r", episode_id="e", env_instance_id="v", env_generation=1))
            witnesses = [
                dict(
                    kind="self_collision",
                    trajectory_sample_index=i,
                    link_names=["link4", "link2"],
                    sphere_indices=[i % 10, (i + 3) % 10],
                    sphere_centers_m=[[0.1, 0.2, 0.3], [0.11, 0.2, 0.3]],
                    effective_sphere_radii_m=[0.05, 0.05],
                    penetration_m=0.05 - i * 1e-4,
                )
                for i in range(250)
            ]
            payload = dict(
                receipt=dict(
                    status="failed",
                    effective_tolerances=dict(position_m=0.01, orientation_rad=0.15),
                    object_state_delta=dict(moved=False),
                    endpoint_residual_m=dict(dx_m=0.004, dy_m=-0.002, dz_m=0.011),
                    failure_feedback=dict(
                        arm="left",
                        candidates=[
                            dict(
                                stage="trajopt",
                                position_error_m=0.003,
                                orientation_error_rad=0.04,
                                constraint_witness=dict(
                                    available=True,
                                    samples_checked=64,
                                    joint_limit_violations=[dict(joint_name="joint4", margin_rad=-0.02)],
                                    collision_model_witnesses=witnesses,
                                ),
                            )
                        ],
                    ),
                )
            )
            raw_size = len(json.dumps(payload))
            out = ActorOutput(store, ActorPresentation(store), payload_profile="lean_v2")
            wire = out.present(
                ToolResponse([StructuredText(payload, "action_display")], data=payload, kind="action"),
                tool="robot_action",
            )
            displayed = json.loads(wire["contentItems"][0]["text"])
            disp_size = len(wire["contentItems"][0]["text"])
            self.assertLess(disp_size, raw_size * 0.10)
            cw = displayed["receipt"]["failure_feedback"]["candidates"][0]["constraint_witness"]
            self.assertEqual(len(cw["collision_model_witnesses"]), 3)
            self.assertEqual(cw["collision_model_witness_count"], 250)
            self.assertEqual(cw["collision_model_witnesses_omitted_count"], 247)
            self.assertTrue(cw["collision_model_witnesses_ref"].startswith("artifact:"))
            # Control-critical diagnostics 100% preserved:
            self.assertEqual(cw["joint_limit_violations"], [dict(joint_name="joint4", margin_rad=-0.02)])
            self.assertEqual(displayed["receipt"]["effective_tolerances"], dict(position_m=0.01, orientation_rad=0.15))
            self.assertEqual(displayed["receipt"]["object_state_delta"], dict(moved=False))
            self.assertEqual(displayed["receipt"]["endpoint_residual_m"], dict(dx_m=0.004, dy_m=-0.002, dz_m=0.011))
            # Artifact is readable with full 250 entries:
            _, raw_art = store.resolve_artifact(cw["collision_model_witnesses_ref"], allowed_scopes=("actor",))
            self.assertEqual(len(json.loads(raw_art)["collision_model_witnesses"]), 250)
            # exact=True (detail='full') keeps full witnesses untouched:
            wire_full = out.present(
                ToolResponse([StructuredText(payload, "action_display")], data=payload, kind="action"),
                tool="robot_action",
                exact=True,
            )
            full_cw = json.loads(wire_full["contentItems"][0]["text"])["receipt"]["failure_feedback"]["candidates"][0]["constraint_witness"]
            self.assertEqual(len(full_cw["collision_model_witnesses"]), 250)
            store.close()

    def test_lean_v2_compacts_trajectory_feedback_samples_keeping_worst_error(self):
        samples = [dict(native_step=i, arms=dict(left=dict(q_rad=[i * 0.01] * 6))) for i in range(25)]
        payload = dict(
            trajectory_feedback=dict(
                available=True,
                trajectory_feedback_ref="artifact:tf-1",
                final_measured_jaws=dict(arms=dict(left=dict(position_m=[0.02, 0.02]))),
                measured_command_error=dict(native_step=11, arm="left", max_abs_joint_error_rad=0.19),
                measured=dict(samples=samples),
                planned=dict(samples=samples),
                unexecuted_candidates=[dict(arm="left", samples=samples)],
                overlays=dict(measured=dict(camera_id="cam_head")),
            )
        )
        projected = lean_v2_display(payload, tool="robot_action")
        tf = projected["trajectory_feedback"]
        self.assertEqual([s["native_step"] for s in tf["measured"]["samples"]], [0, 11, 24])
        self.assertEqual(tf["measured"]["samples_total"], 25)
        self.assertEqual(tf["measured"]["samples_omitted_count"], 22)
        self.assertEqual([s["native_step"] for s in tf["planned"]["samples"]], [0, 11, 24])
        self.assertEqual([s["native_step"] for s in tf["unexecuted_candidates"][0]["samples"]], [0, 24])
        self.assertEqual(tf["measured_command_error"]["native_step"], 11)
        self.assertEqual(tf["final_measured_jaws"], dict(arms=dict(left=dict(position_m=[0.02, 0.02]))))


class P0CacheSchemaAndTaskPlanTests(unittest.TestCase):
    def test_lean_projection_and_compact_support_robot_policy_delegate_and_pins(self):
        self.assertIn("robot_policy_delegate", SUMMARIZED_TOOLS)
        self.assertIn("robot_policy_delegate", LEAN_COMPACT_TOOLS)
        delegate_reply = dict(
            request=dict(sub_task="Put mug on coaster."),
            receipt=dict(
                delegation_id="d1",
                status="finished",
                stop_reason="motions_done",
                policy_steps_used=48,
                max_policy_steps=200,
                inference_calls=2,
                motions_given=2,
                motion_reached=2,
                final_observation_id="obs_9",
                passive_arm_lock=dict(locked_arms=["left"], clamped_rows=48, max_suppressed_pos_delta_m=0.221),
                atom_mc=dict(min_probability=0.3, q_l2_first=0.82, q_l2_min=0.79, q_l2_last=0.80),
                monitor=dict(last=dict(policy_steps=48, verdict="normal", confidence=0.9)),
                kinematic_health=dict(warnings=[], stalled_chunks=0, aperture_slip_detected=False),
            ),
        )
        summary = summarize_text("robot_policy_delegate", json.dumps(delegate_reply))
        self.assertIn("motions_done", summary)
        self.assertIn("passive_arm_lock", summary)
        self.assertIn("0.221", summary)

        # Verify LeanCompact pins reference call_id and project_request keeps pinned call unchanged across blocks:
        lc = LeanCompact(anchor_period=2)
        ref_obs = dict(
            bundle=dict(observation_id="obs_1", sim_step=0, cameras=[dict(camera_id="cam_head")]),
            robot_state=dict(arms=dict(left=dict(joint_names=["j1"]))),
            camera_calibration=dict(cameras=dict(cam_head=dict(fx=500))),
            camera_pose_sample=dict(cameras=dict(cam_head=dict(pos=[0, 0, 1]))),
        )
        resp = dict(contentItems=[dict(type="inputText", text=json.dumps(ref_obs))])
        # Call 0 (anchor), call 1 (non-anchor, holds reference -> must be pinned!)
        lc.apply("robot_observe", {}, dict(contentItems=[dict(type="inputText", text="{}")]), epoch=1, thread="t", call_id="c0")
        lc.apply("robot_policy_delegate", {}, resp, epoch=1, thread="t", call_id="c1")
        self.assertIn("c1", lc.pinned_calls())
        req = dict(input=[
            dict(type="function_call", call_id="c0", name="robot_observe", arguments="{}"),
            dict(type="function_call_output", call_id="c0", output=[dict(type="input_text", text=json.dumps(ref_obs))]),
            dict(type="function_call", call_id="c1", name="robot_policy_delegate", arguments="{}"),
            dict(type="function_call_output", call_id="c1", output=[dict(type="input_text", text=json.dumps(ref_obs))]),
            dict(type="function_call", call_id="c2", name="robot_policy_delegate", arguments="{}"),
            dict(type="function_call_output", call_id="c2", output=[dict(type="input_text", text=json.dumps(delegate_reply))]),
        ])
        projected = project_request(req, k=1, block=2, keep=lc.pinned_calls())
        # Step 2 (call_id='c1') is closed non-anchor in block 1, but pinned -> kept verbatim!
        self.assertEqual(projected["input"][3]["output"][0]["text"], json.dumps(ref_obs))

    def test_layered_v1_catalog_trims_guide_duplication_and_exposes_tool_guide(self):
        full = public_definitions(catalog_profile="full_v1")
        layered = public_definitions(catalog_profile="layered_v1", task_plan_required=False)
        full_chars = sum(len(json.dumps(item)) for item in full)
        layered_chars = sum(len(json.dumps(item)) for item in layered)
        self.assertLess(layered_chars, full_chars * 0.65)
        by_name = {item["name"]: item for item in layered}
        self.assertIn("tool_guide", by_name)
        self.assertTrue(by_name["tool_guide"].get("deferLoading"))
        for deferred in ("operation_memory", "robot_contact_overlay", "history_list_actions", "task_plan"):
            self.assertTrue(by_name[deferred].get("deferLoading"), deferred)
        self.assertIn("Available request.kind values:", by_name["geometry_query"]["description"])
        # Every tool_guide example validates:
        self.assertEqual(
            list(validator_for(by_name["tool_guide"]["inputSchema"]).iter_errors(by_name["tool_guide"]["inputSchema"]["examples"][0])),
            [],
        )

    def test_anchor_preserving_trim_keeps_initial_anchor_pinned(self):
        with tempfile.TemporaryDirectory() as tmp:
            proxy = ModelRequestProxy("http://127.0.0.1:9", image_trim=True, image_trim_mode="anchor_preserving",
                                      max_inline_images=24)
            # Build 12 steps x 3 images = 36 images (exceeds limit 24)
            img = dict(type="input_image", image_url="data:image/webp;base64," + "A" * 200)
            items = []
            for step in range(12):
                items.append(dict(type="function_call", call_id=f"c{step}", name="robot_observe", arguments="{}"))
                items.append(dict(type="function_call_output", call_id=f"c{step}", output=[deepcopy(img), deepcopy(img), deepcopy(img)]))
            req = dict(model="gpt-6.2-sol", input=items)
            body = json.dumps(req).encode()
            state = dict(identity=dict(native_thread_id="t1"))
            trimmed, _ = proxy._prepare_responses_body(state, req, body)
            # Step 0 images (first 3 images) remain pinned as real input_image items!
            step0_out = trimmed["input"][1]["output"]
            self.assertTrue(all(p.get("type") == "input_image" for p in step0_out))
            # Forwarded inline image count is well under limit:
            self.assertLessEqual(len(proxy.wire.image_locations(trimmed)), 24)
            proxy.close()

    def test_task_plan_required_false_instructions_and_config(self):
        cfg = Config.from_dict(dict(features=dict(task_plan_required=False)))
        self.assertFalse(cfg.features.task_plan_required)
        self.assertEqual(cfg.to_dict()["features"]["task_plan_required"], False)
        # Default omits task_plan_required for golden identity:
        self.assertNotIn("task_plan_required", Config().to_dict()["features"])
        text = actor_instructions("obs", None, task_plan_required=False)
        self.assertIn(OPTIONAL_PLANNING_INSTRUCTIONS, text)
        # Workbench manifest & prompt_record provenance must reflect config.features.task_plan_required (never hardcoded True):
        wb_src = (Path(__file__).resolve().parents[1] / "auriga" / "apps" / "gateway" / "workbench.py").read_text()
        self.assertNotIn('"required_before_robot_actions": True', wb_src)
        self.assertNotIn("required_before_robot_actions=True", wb_src)
        self.assertIn("bool(self.config.features.task_plan_required)", wb_src)

    def test_instructions_uncached_tokens_extraction_supports_muze_and_explicit_formats(self):
        # Live muze attribution format: {'input_tokens': 9428, 'cached_tokens': 0} (no uncached_tokens key)
        u_muze = dict(attribution=dict(request_fields=dict(instructions=dict(input_tokens=9428, cached_tokens=0))))
        self.assertEqual(ModelRequestProxy._instructions_uncached_tokens(u_muze), 9428)
        u_partial = dict(attribution=dict(request_fields=dict(instructions=dict(input_tokens=9428, cached_tokens=4000))))
        self.assertEqual(ModelRequestProxy._instructions_uncached_tokens(u_partial), 5428)
        # Explicit uncached_tokens key still honored directly:
        u_explicit = dict(attribution=dict(request_fields=dict(instructions=dict(uncached_tokens=1234))))
        self.assertEqual(ModelRequestProxy._instructions_uncached_tokens(u_explicit), 1234)
        self.assertIsNone(ModelRequestProxy._instructions_uncached_tokens(None))
        self.assertIsNone(ModelRequestProxy._instructions_uncached_tokens(dict(input_tokens=100)))


class P1PassiveLockMemoryAndConfidenceTests(DelegationFixture):
    def test_ee_chunk_contract_and_clamp_passive_arms(self):
        rows = [_make_row(left_xyz=(0.1 + 0.01 * i, 0.2, 0.3), right_xyz=(0.4 + 0.05 * i, -0.2, 0.3),
                          left_g=1.0, right_g=0.2) for i in range(5)]
        targets = dict(right=dict(ee_pose=[0.4, -0.2, 0.3, 1.0, 0.0, 0.0, 0.0], ee_joint_state=[1.0]))
        clamped, stats = clamp_passive_arms(rows, ["right"], targets)
        self.assertEqual(stats["locked_arms"], ["right"])
        self.assertEqual(stats["clamped_rows"], 5)
        self.assertAlmostEqual(stats["max_suppressed_pos_delta_m"], 0.20, places=5)
        self.assertAlmostEqual(stats["max_suppressed_gripper_delta"], 0.80, places=5)
        for idx, row in enumerate(clamped):
            self.assertEqual(row["right_ee_pose"], targets["right"]["ee_pose"])
            self.assertEqual(row["right_ee_joint_state"], [1.0])
            self.assertAlmostEqual(row["left_ee_pose"][0], 0.1 + 0.01 * idx, places=6)
        action = dict(
            type="EEChunkAction", frame_id=FRAME_ID, pose_convention=EE_CHUNK_POSE_CONVENTION,
            actions=clamped, locked_arms=["right"], locked_arm_targets=targets,
            policy_provenance=dict(generator="test"),
        )
        self.assertEqual(len(validate_ee_chunk(action)), 5)
        with self.assertRaises(ValueError):
            validate_ee_chunk(dict(action, locked_arms=["middle"]))

    def test_confidence_signals_calibration_replan_health_and_adaptive_monitor(self):
        # Calibration identity at T=1, b=0; Temperature scaling T=5.30 compresses extreme logits cleanly:
        self.assertEqual(calibrate_probability(0.73), 0.73)
        p_t53 = calibrate_probability(0.95, temperature=5.30, logit_bias=0.0)
        self.assertGreater(p_t53, 0.55)
        self.assertLess(p_t53, 0.70)
        # Capped remaining_steps:
        self.assertEqual(compute_mc_remaining_steps(200, 1800, mode="native"), 1800)
        self.assertEqual(compute_mc_remaining_steps(200, 1800, mode="call_budget_capped", cap=500), 200)
        self.assertEqual(compute_mc_remaining_steps(900, 1800, mode="call_budget_capped", cap=500), 500)
        # Dynamic replan (24 -> 14 on ik>=2, calibrated_p<0.45, or inter-chunk vel flip):
        self.assertEqual(select_replan_steps(24, 100, dynamic_min_steps=14, calibrated_p=0.8, soft_warn_p=0.45), 24)
        self.assertEqual(select_replan_steps(24, 100, dynamic_min_steps=14, calibrated_p=0.35, soft_warn_p=0.45), 14)
        self.assertEqual(select_replan_steps(24, 100, dynamic_min_steps=14, last_chunk_ik_failed=2), 14)
        self.assertEqual(select_replan_steps(24, 100, dynamic_min_steps=14, last_chunk_vel_flip=True), 14)
        # Stall, vel reversal, tracking residual, aperture_slip (cmd_end <= 0.80), empty_close, & S3b p_hazard:
        stalled_rows = [_make_row(left_xyz=(0.1, 0.2, 0.3), left_g=0.55) for _ in range(16)]
        state_before = dict(arms=dict(left=dict(gripper=dict(opening_normalized=0.45))))
        state_after = dict(arms=dict(left=dict(
            ee_pose=dict(position_m=[0.125, 0.2, 0.3]),  # 25 mm tracking residual > 14 mm
            gripper=dict(opening_normalized=0.01),
        )))
        health = assess_chunk_health(
            stalled_rows, ["left"],
            chunk_ik=dict(left=dict(failed_steps=5, max_consecutive_failed_steps=4)),
            robot_state_before=state_before, robot_state_after=state_after,
            q_raw=0.20, q_start_raw=0.85,
        )
        self.assertIn("ee_stall_3cm", health["hazard_flags"])
        self.assertIn("ee_tracking_residual", health["hazard_flags"])
        self.assertIn("ik_stress", health["hazard_flags"])
        self.assertIn("aperture_slip", health["hazard_flags"])
        self.assertGreater(health["p_hazard"], 0.22)
        # Rising confidence (q_raw > q_start_raw) clips q_drop_start at 0.0 so p_hazard never inflates:
        h_flat = assess_chunk_health(stalled_rows, ["left"], q_raw=0.80, q_start_raw=0.80)
        h_rise = assess_chunk_health(stalled_rows, ["left"], q_raw=0.80, q_start_raw=0.20)
        self.assertEqual(h_flat["p_hazard"], h_rise["p_hazard"])
        # Velocity reversal detection across consecutive chunks:
        fwd_rows = [_make_row(left_xyz=(0.1 + 0.01 * i, 0.2, 0.3)) for i in range(8)]
        rev_rows = [_make_row(left_xyz=(0.17 - 0.01 * i, 0.2, 0.3)) for i in range(8)]
        h_fwd = assess_chunk_health(fwd_rows, ["left"])
        h_rev = assess_chunk_health(rev_rows, ["left"], prev_end_vel=h_fwd["end_velocities"])
        self.assertTrue(h_rev["inter_chunk_vel_reversal"])
        self.assertIn("inter_chunk_vel_reversal", h_rev["hazard_flags"])
        # Adaptive monitor: skips below min_takeover_steps when healthy, wakes immediately on ik_stress or p_hazard>=0.22:
        run_healthy, reason_h = should_run_adaptive_monitor(
            chunks_since_check=1, every=2, steps=24, min_takeover_steps=48, budget=200,
            chunk_health=dict(hazard_flags=[], p_hazard=0.05), max_skip_chunks=4, supervision_mode="adaptive")
        self.assertFalse(run_healthy)
        self.assertEqual(reason_h, "below_min_takeover_steps")
        run_ik, reason_ik = should_run_adaptive_monitor(
            chunks_since_check=1, every=2, steps=24, min_takeover_steps=48, budget=200,
            chunk_health=dict(hazard_flags=["ik_stress"], p_hazard=0.35), max_skip_chunks=4, supervision_mode="adaptive")
        self.assertTrue(run_ik)
        self.assertIn("ik_stress", reason_ik)
        run_phaz, reason_ph = should_run_adaptive_monitor(
            chunks_since_check=1, every=2, steps=72, min_takeover_steps=48, budget=200,
            chunk_health=dict(hazard_flags=[], p_hazard=0.28), max_skip_chunks=4, supervision_mode="adaptive")
        self.assertTrue(run_phaz)
        self.assertIn("p_hazard=0.28", reason_ph)

    def test_progress_monitor_goal_aware_and_reasoning_effort_fallback(self):
        prompt = sequence_prompt(dict(task_instruction="Stack blocks.", instruction="Place block on plate.",
                                      steps=48, budget=200, cameras=("cam_head",), goal_aware=True))
        self.assertIn("PHYSICAL SUBGOAL ACHIEVEMENT", prompt)
        self.assertIn("NEVER return done merely because the gripper opened", prompt)

        seen_payloads = []
        class FakeResp:
            def read(self):
                return json.dumps(dict(choices=[dict(message=dict(content='{"verdict":"normal","confidence":0.9,"reason":"ok"}'))])).encode()

        def fake_urlopen(req, timeout=None):
            payload = json.loads(req.data.decode())
            seen_payloads.append(payload)
            if "reasoning_effort" in payload:
                raise urllib.error.HTTPError(req.full_url, 400, "Bad Request", {}, io.BytesIO(b"unsupported"))
            return FakeResp()

        monitor = GptProgressMonitor("http://127.0.0.1:9/v1", "k", "gpt-6.2-sol", retries=1,
                                     reasoning_effort="low", max_tokens=200, goal_aware=True)
        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            res = monitor.check(dict(task_instruction="T", instruction="I", steps=48, budget=200),
                                dict(cam_head=b"\xff\xd8\xff\xe0test"))
        self.assertEqual(res["verdict"], "normal")
        self.assertEqual(len(seen_payloads), 2)
        self.assertEqual(seen_payloads[0]["reasoning_effort"], "low")
        self.assertEqual(seen_payloads[0]["max_tokens"], 200)
        self.assertNotIn("reasoning_effort", seen_payloads[1])

    def test_zero_step_mc_rejection_is_rejected_without_redundant_observation_and_uses_capped_steps(self):
        class CappedPolicy(FakePolicy):
            def __init__(self, scores):
                super().__init__()
                self.scores = iter(scores)
                self.rem = []

            def infer(self, capture_paths, instruction, task_instruction=None, task_levels=None, *, mc_remaining_steps, mc_prompt=None):
                self.rem.append(mc_remaining_steps)
                return dict(super().infer(capture_paths, instruction), q_l2=next(self.scores))

        policy = CappedPolicy([0.15])
        harness, robot = self.harness(temporary(self), policy, wall_oss=dict(
            adapter="atom", replan_steps=24, atom_mc_min_probability=0.5,
            atom_mc_remaining_steps_mode="call_budget_capped", atom_mc_remaining_steps_cap=500,
            atom_mc_calibration_temperature=1.2, atom_mc_calibration_bias=-0.1,
        ))
        robot.step_limit = 2000
        resp = self.delegate(harness, instruction="Grasp mug.", max_policy_steps=160)
        receipt = resp.data["receipt"]
        self.assertEqual(receipt["status"], "rejected")
        self.assertEqual(receipt["stop_reason"], "atom_low_confidence")
        self.assertEqual(receipt["policy_steps_used"], 0)
        # Capped to call budget (160) rather than episode budget (2000)!
        self.assertEqual(policy.rem, [160])
        # No redundant observation/images attached on 0-step MC rejection:
        self.assertEqual(len(resp.content), 1)
        self.assertIn("calibrated_first", receipt["atom_mc"])
        self.assertIn("risk_factors", receipt["atom_mc"])

    def test_manual_action_epoch_invalidates_episode_key(self):
        policy = FakePolicy()
        harness, _ = self.harness(temporary(self), policy, wall_oss=dict(
            adapter="atom", atom_memory="episode", atom_invalidate_memory_on_manual_action=True,
        ))
        key0 = delegation.episode_key(harness, harness.config.wall_oss)
        harness.manual_action_epoch += 1
        key1 = delegation.episode_key(harness, harness.config.wall_oss)
        self.assertNotEqual(key0, key1)
        self.assertTrue(key1.endswith("-m1"))

    def test_synergy_v3_config_schema_passive_lock_and_no_episode_ban(self):
        cfg_path = Path(__file__).resolve().parents[1] / "configs" / "atom-synergy-v3.json"
        doc = json.loads(cfg_path.read_text())
        # Fill dummy server/monitor URLs for validation (public config ships without host endpoints):
        doc["wall_oss"]["server_url"] = "ws://127.0.0.1:8765"
        doc["wall_oss"]["monitor_base_url"] = "http://127.0.0.1:8000/v1"
        doc["wall_oss"]["monitor_key_file"] = "/tmp/dummy.env"
        cfg = Config.from_dict(doc)
        self.assertTrue(cfg.wall_oss.atom_synergy)
        self.assertTrue(cfg.wall_oss.atom_lock_passive_arm)
        self.assertEqual(cfg.wall_oss.atom_l1_post_close_steps, 24)
        self.assertFalse(cfg.wall_oss.atom_l1_physical_close_check)
        self.assertFalse(cfg.model.native_memories)
        self.assertFalse(cfg.features.task_plan_required)
        self.assertEqual(cfg.features.tool_catalog_profile, "layered_v1")
        self.assertEqual(cfg.features.actor_payload_profile, "lean_v2")

        # Validate synergy ToolSpec schema, examples, and absence of DwholeStepNR episode-wide ban:
        registry = create_registry((), runtime=cfg)
        spec = registry.spec("robot_policy_delegate", role="actor")
        desc = spec.definition["description"]
        self.assertNotIn("for the rest of the episode do steps like it yourself", desc)
        self.assertIn("coarse_handoff", desc)
        self.assertIn("lock_passive_arm", desc)
        self.assertIn("atom_low_confidence", desc)
        for ex in spec.definition["inputSchema"]["examples"]:
            registry.validate("robot_policy_delegate", ex, role="actor")

        # Execute a synergy call with 1 active arm and 1 idle arm -> passive arm locked transparently (no double-clamp):
        class SwingingPolicy(GripperPolicy):
            def infer(self, capture_paths, instruction, task_instruction=None, task_levels=None):
                res = super().infer(capture_paths, instruction, task_instruction, task_levels)
                # Inject a huge 0.25 m sympathetic swing on the idle right arm:
                for row in res["actions"]:
                    row["right_ee_pose"] = [0.65, -0.2, 0.3, 1.0, 0.0, 0.0, 0.0]
                return res

        policy = SwingingPolicy([(closing(5), [1.0] * 32)])
        harness, robot = self.harness(temporary(self), policy, wall_oss=dict(
            GRIP, atom_synergy=True, atom_lock_passive_arm=True,
            atom_l1_min_motions=1, atom_l1_hold_steps=0,
            atom_l1_post_close_steps=0, atom_l1_physical_close_check=False,
            monitor_min_takeover_steps=48, monitor_adaptive=True, atom_kinematic_stall_guard=True,
        ))
        harness.tool_registry = create_registry((), runtime=harness)
        harness.delegate_monitor = FakeMonitor([])
        # Store a robot_state artifact with right EE pose at [0.4, -0.2, 0.3] so passive-arm lock captures the real start target:
        state_doc = dict(
            arms=dict(
                left=dict(ee_pose=dict(position_m=[0.1, 0.2, 0.3], quaternion_xyzw=[0.0, 0.0, 0.0, 1.0]),
                          gripper=dict(opening_normalized=1.0)),
                right=dict(ee_pose=dict(position_m=[0.4, -0.2, 0.3], quaternion_xyzw=[0.0, 0.0, 0.0, 1.0]),
                           gripper=dict(opening_normalized=1.0)),
            )
        )
        harness.latest["robot_state_ref"] = harness.store.put_artifact(
            json.dumps(state_doc).encode(), "robot_state", "application/json", "actor",
        )
        # Verify EEChunkAction receives raw unclamped rows alongside locked_arms/locked_arm_targets (single clamp in
        # execute_ee_chunk, never double-clamped in delegation.py):
        seen_actions = []
        orig_execute = harness.execute
        def spy_execute(action, correlation, **kw):
            seen_actions.append(action)
            return orig_execute(action, correlation, **kw)
        harness.execute = spy_execute
        resp = self.delegate(
            harness, call="syn1", sub_task=SUB, left_arm_motion=GRASP,
            **ends("close"), delegation_mode="coarse_handoff", lock_passive_arm=True, supervision_mode="adaptive",
        )
        receipt = resp.data["receipt"]
        self.assertEqual(receipt["stop_reason"], "motions_done")
        self.assertEqual(receipt["delegation_mode"], "coarse_handoff")
        self.assertIn("kinematic_health", receipt)
        self.assertIn("handoff_state", receipt)
        self.assertIn("passive_arm_lock", receipt)
        self.assertEqual(receipt["passive_arm_lock"]["locked_arms"], ["right"])
        self.assertGreater(receipt["passive_arm_lock"]["clamped_rows"], 0)
        self.assertGreater(receipt["passive_arm_lock"]["max_suppressed_pos_delta_m"], 0.20)
        self.assertTrue(receipt["passive_arm_lock"]["suppressed_large_motion"])
        # Raw rows passed to EEChunkAction still carry the 0.65 swing so execute_ee_chunk clamps once with true delta:
        self.assertEqual(seen_actions[0]["locked_arms"], ["right"])
        self.assertAlmostEqual(seen_actions[0]["actions"][0]["right_ee_pose"][0], 0.65, places=5)
        # Verify output_contracts matches emitted synergy receipt fields (no stale oscillatory_chunks):
        from auriga.runtime.tools.output_contracts import DELEGATION_RECEIPT
        rprops = DELEGATION_RECEIPT["properties"]
        self.assertIn("delegation_mode", rprops)
        self.assertIn("handoff_state", rprops)
        self.assertIn("tcp_pose_m", rprops["handoff_state"]["description"])
        self.assertIn("measured_aperture_m", rprops["handoff_state"]["description"])
        self.assertIn("opening_normalized", rprops["handoff_state"]["description"])
        self.assertIn("vel_flip_chunks", rprops["kinematic_health"]["description"])
        self.assertIn("max_p_hazard", rprops["kinematic_health"]["description"])
        self.assertNotIn("oscillatory_chunks", rprops["kinematic_health"]["description"])

    def test_terminal_open_goal_aware_verification_branches(self):
        from test_policy_delegation import CameraRobot
        # 1. Final 'open' with goal-aware terminal check returning 'takeover' -> stops as monitor_takeover (not false motions_done)
        opening = lambda at: [0.0] * at + [1.0] * (32 - at)
        policy1 = GripperPolicy([(opening(5), [1.0] * 32)])
        harness1, _ = self.harness(temporary(self), policy1, robot_class=CameraRobot, wall_oss=dict(
            GRIP, atom_synergy=True, atom_l1_min_motions=1, atom_l1_hold_steps=0,
            atom_l1_post_close_steps=0, atom_l1_physical_close_check=False,
            monitor_goal_aware=True, monitor_adaptive=True, monitor_min_takeover_steps=48,
        ))
        harness1.tool_registry = create_registry((), runtime=harness1)
        harness1.delegate_monitor = FakeMonitor(["takeover"])
        r1 = self.delegate(harness1, call="to1", sub_task=SUB, left_arm_motion="Place object and release.",
                           **ends("open"), delegation_mode="whole_step").data["receipt"]
        self.assertEqual(r1["stop_reason"], "monitor_takeover")
        self.assertEqual(r1["monitor"]["verdicts"]["takeover"], 1)

        # 2. Final 'open' with terminal check returning 'normal' (mid-task regrip) continues to next chunk, then 'done' -> motions_done!
        policy2 = GripperPolicy([(opening(5), [1.0] * 32), (opening(5), [1.0] * 32)])
        harness2, _ = self.harness(temporary(self), policy2, robot_class=CameraRobot, wall_oss=dict(
            GRIP, atom_synergy=True, atom_l1_min_motions=1, atom_l1_hold_steps=0,
            atom_l1_post_close_steps=0, atom_l1_physical_close_check=False,
            monitor_goal_aware=True, monitor_adaptive=True, monitor_min_takeover_steps=48,
        ))
        harness2.tool_registry = create_registry((), runtime=harness2)
        harness2.delegate_monitor = FakeMonitor(["normal", "done"])
        r2 = self.delegate(harness2, call="to2", sub_task=SUB, left_arm_motion="Turn nut onto screw and release.",
                           **ends("open"), delegation_mode="whole_step").data["receipt"]
        self.assertEqual(r2["stop_reason"], "motions_done")
        self.assertEqual(r2["inference_calls"], 2)
        self.assertIn("confirmed seated/done", r2["stop_detail"])


class DecoupledModesPresetsAndOdeVelCvTests(DelegationFixture):
    """Decoupled WALL-OSS / Atom modes (`naive_atomic_v1`), 4-way P0 preset parity, and zero-cost `ode_vel_cv` plumbing."""

    def test_naive_atomic_v1_gate_contract_budget_and_supervisor(self):
        import dataclasses
        import re
        from auriga.core.config import WallOssConfig
        from auriga.cortex.context import delegation_gate
        from test_policy_delegation import CameraRobot, PickPlaceV9Check

        gate_field = next(f for f in dataclasses.fields(WallOssConfig) if f.name == "gate")
        self.assertEqual(gate_field.metadata["choices"], delegation_gate.GATES)
        self.assertIn("naive_atomic_v1", delegation_gate.WALLX_GATES)
        self.assertIn("naive_atomic_v1", delegation_gate.SUPERVISED_GATES)
        self.assertNotIn("naive_atomic_v1", delegation_gate.ATOM_GATES)
        self.assertTrue(delegation_gate.supervised("naive_atomic_v1"))
        self.assertTrue(delegation_gate.fixed_budget("naive_atomic_v1"))
        self.assertTrue(delegation_gate.requires_instruction("naive_atomic_v1"))
        self.assertFalse(delegation_gate.level_fields("naive_atomic_v1"))
        self.assertFalse(delegation_gate.motions_only("naive_atomic_v1"))

        item = {entry["name"]: entry for entry in public_definitions(
            wall_oss_gate="naive_atomic_v1", wall_oss_call_budget=400, wall_oss_monitor=(64, 1, 0.8),
        )}["robot_policy_delegate"]
        schema = item["inputSchema"]
        self.assertEqual(schema["required"], ["observation_id", "instruction"])
        self.assertNotIn("max_policy_steps", schema["properties"])
        for atom_only in ("sub_task", "left_arm_motion", "right_arm_motion", "next_motions",
                          "delegation_mode", "lock_passive_arm", "supervision_mode", "min_confidence"):
            self.assertNotIn(atom_only, schema["properties"])
        self.assertTrue(schema["properties"]["instruction"]["description"].startswith("Required."))
        text = item["description"]
        for phrase in ("atomic or single-object", "every 64 policy steps", "1 consecutive check(s)",
                       "at most 80%", "at most 400 steps", "monitor_done", "monitor_takeover"):
            self.assertIn(phrase, text)
        # Zero 9-round pickplace_v9 heuristics or whole-episode escape hatches:
        for forbidden_heuristic in ("trained on whole manipulation tasks", "never single one out by its position",
                                    "Never send a fragment", "fails the episode at once",
                                    "re-issue the same step once", "for the whole rest of the task"):
            self.assertNotIn(forbidden_heuristic, text)

        gate_cfg = dict(adapter="wallx", gate="naive_atomic_v1", replan_steps=16, call_budget_max_steps=400,
                        call_budget_fraction=0.8, monitor_every_chunks=4, monitor_takeover_consecutive=1,
                        server_url="ws://h:1", monitor_base_url="http://monitor.invalid/v1",
                        monitor_key_file="/nonexistent/key")
        cfg = Config.from_dict(dict(features=dict(wall_oss=True), wall_oss=gate_cfg))
        guidance = delegation_gate.developer_instructions(cfg)
        self.assertIn("Atomic policy delegation (WALL-OSS)", guidance)
        self.assertIn("every 64 policy steps", guidance)
        self.assertIn("at most 400 steps", guidance)
        for forbidden_heuristic in ("trained on whole manipulation tasks", "identical objects by position",
                                    "never send fragments", "instant-fail task rule", "re-issue the same step once"):
            self.assertNotIn(forbidden_heuristic, guidance)

        blob = " ".join((text, guidance, json.dumps(delegation_gate.field_help("naive_atomic_v1")),
                         json.dumps(delegation_gate.examples("naive_atomic_v1"))))
        for noun in PickPlaceV9Check.NOUNS:
            self.assertIsNone(re.search(rf"\b{noun}(e?s)?\b", blob, re.I), noun)
        for forbidden in ("RoboDojo", "stack_bowls", "subtask_released", "max_policy_steps"):
            self.assertNotIn(forbidden, blob)

        # Config monitor validation applies to naive_atomic_v1 when wall_oss is enabled:
        with self.assertRaisesRegex(ConfigError, "monitor_requires_http_base_url"):
            Config.from_dict(dict(features=dict(wall_oss=True),
                                  wall_oss=dict(server_url="ws://h:1", gate="naive_atomic_v1", monitor_key_file="/k")))
        with self.assertRaisesRegex(ConfigError, "monitor_requires_key_file"):
            Config.from_dict(dict(features=dict(wall_oss=True),
                                  wall_oss=dict(server_url="ws://h:1", gate="naive_atomic_v1",
                                                monitor_base_url="http://h:2/v1")))

        # Budget & standard fixed-cadence monitor (goal_aware=False, no passive lock, no confidence engine):
        self.assertEqual([delegation_gate.call_budget(cfg.wall_oss, r) for r in (1000, 200, 5000, 0, None)],
                         [400, 160, 400, 1, 400])
        self.assertEqual(delegation_gate.monitor_steps(cfg.wall_oss), 64)

        harness, _ = self.harness(temporary(self), FakePolicy(), robot_class=CameraRobot, wall_oss=dict(
            gate="naive_atomic_v1", adapter="wallx", replan_steps=16, call_budget_max_steps=400,
            call_budget_fraction=0.8, monitor_every_chunks=4, monitor_takeover_consecutive=1,
            monitor_base_url="http://monitor.invalid/v1", monitor_key_file="/nonexistent/key",
        ))
        harness.tool_registry = create_registry((), runtime=harness)
        harness.delegate_monitor = FakeMonitor(["done"])
        with self.assertRaisesRegex(ValueError, "instruction_required|invalid_tool_arguments"):
            self.delegate(harness, call="na0")
        resp = self.delegate(harness, call="na1", instruction="Grasp the red object on the table.",
                             subtask_note="Single grasp step")
        receipt = resp.data["receipt"]
        self.assertEqual(receipt["status"], "finished")
        self.assertEqual(receipt["stop_reason"], "monitor_done")
        self.assertEqual(receipt["policy_steps_used"], 64)
        self.assertEqual(receipt["max_policy_steps"], 400)
        self.assertEqual(receipt["replan_steps"], 16)
        self.assertEqual(len(harness.delegate_monitor.calls), 1)
        self.assertNotIn("goal_aware", harness.delegate_monitor.calls[0][0])
        for synergy_only in ("passive_arm_lock", "kinematic_health", "atom_mc", "delegation_mode", "handoff_state"):
            self.assertNotIn(synergy_only, receipt)

    def test_four_way_experimental_presets_p0_parity_and_validation(self):
        configs_dir = Path(__file__).resolve().parents[1] / "configs"
        presets = {
            "pure_harness": configs_dir / "exp-pure-harness.json",
            "walloss_naive_atomic": configs_dir / "exp-walloss-naive-atomic.json",
            "walloss_pickplace_v9": configs_dir / "exp-walloss-pickplace-v9.json",
            "walloss_raw_none": configs_dir / "exp-walloss-raw-none.json",
            "atom_synergy_v3": configs_dir / "atom-synergy-v3.json",
        }
        docs = {}
        for name, path in presets.items():
            raw = path.read_text()
            # Zero secrets or machine-local host paths in tracked presets:
            for forbidden in ("/home/", "/root/", "/oss/", "sk-", "api_key", "codex_home",
                              "server_url", "monitor_base_url", "monitor_key_file", "vggt_endpoint"):
                self.assertNotIn(forbidden, raw, f"{name} contains forbidden token {forbidden!r}")
            docs[name] = json.loads(raw)

        # Strict 100% P0 foundation parity (features excl. wall_oss, model, images, storage):
        expected_p0_features = dict(
            actor_payload_profile="lean_v2",
            tool_catalog_profile="layered_v1",
            action_trajectory_delivery="diagnostic",
            task_plan_required=False,
            lean_projection=True,
            lean_projection_k=1,
            lean_projection_block=10,
            lean_compact=True,
        )
        expected_model = dict(name="gpt-6.2-sol", effort="high", native_memories=False)
        expected_images = dict(
            feedback_policy="adaptive",
            reuse_exact_images=True,
            trim_oversized_requests=True,
            trim_max_inline_images=60,
            trim_mode="anchor_preserving",
        )
        expected_storage = dict(scene_blob_links=True, progress_frames="exposed_only")

        for name, doc in docs.items():
            with self.subTest(preset=name):
                feat = dict(doc["features"])
                wall_oss_on = feat.pop("wall_oss")
                self.assertEqual(wall_oss_on, name != "pure_harness")
                self.assertEqual(feat, expected_p0_features)
                self.assertEqual(doc["model"], expected_model)
                self.assertEqual(doc["images"], expected_images)
                self.assertEqual(doc["storage"], expected_storage)

        # Condition 1 (pure_harness) loads standalone via Config.load with zero extra overrides:
        with patch("auriga.core.config.LOCAL_CONFIG_PATH", configs_dir / "absent.local.json"):
            pure_cfg = Config.load(presets["pure_harness"], environ={})
        self.assertFalse(pure_cfg.features.wall_oss)
        self.assertEqual(pure_cfg.model.name, "gpt-6.2-sol")
        self.assertEqual(pure_cfg.storage.progress_frames, "exposed_only")
        self.assertTrue(pure_cfg.storage.scene_blob_links)

        # Validate all VLA presets with dummy runtime endpoints & check orthogonal policy settings + schema examples:
        expected_policy = {
            "walloss_naive_atomic": ("wallx", "naive_atomic_v1", 16, 400, False, False, False, None),
            "walloss_pickplace_v9": ("wallx", "pickplace_v9", 16, 2000, False, False, False, None),
            "walloss_raw_none": ("wallx", "none", 16, 2000, False, False, False, None),
            "atom_synergy_v3": ("atom", "atom_l1_v1", 24, 144, True, True, True, 0.25),
        }
        for name, (adapter, gate, replan, cap, synergy, goal_aware, adaptive, mc_min) in expected_policy.items():
            with self.subTest(vla_preset=name):
                doc = deepcopy(docs[name])
                doc["wall_oss"]["server_url"] = "ws://127.0.0.1:19660"
                if gate != "none":
                    doc["wall_oss"]["monitor_base_url"] = "http://127.0.0.1:8000/v1"
                    doc["wall_oss"]["monitor_key_file"] = "/tmp/dummy.env"
                cfg = Config.from_dict(doc)
                self.assertEqual(Config.from_dict(cfg.to_dict()), cfg)
                wo = cfg.wall_oss
                self.assertEqual((wo.adapter, wo.gate, wo.replan_steps, wo.call_budget_max_steps,
                                  wo.atom_synergy, wo.monitor_goal_aware, wo.monitor_adaptive,
                                  wo.atom_mc_min_probability),
                                 (adapter, gate, replan, cap, synergy, goal_aware, adaptive, mc_min))
                if gate != "none":
                    self.assertEqual(wo.monitor_model, "gpt-6.2-sol")
                reg = create_registry((), runtime=cfg)
                spec = reg.spec("robot_policy_delegate", role="actor")
                self.assertFalse(spec.definition.get("deferLoading", False))
                for ex in spec.definition["inputSchema"].get("examples") or ():
                    reg.validate("robot_policy_delegate", ex, role="actor")

    def test_ode_vel_cv_end_to_end_plumbing_and_graceful_degradation(self):
        from auriga.runtime.policy.policy_workers.xpolicylab_ws_client import AtomSession

        # 1. confidence_signals guards bool / NaN / inf / None cleanly:
        rows = [_make_row(left_xyz=(0.1 + 0.01 * i, 0.2, 0.3)) for i in range(16)]
        self.assertEqual(assess_chunk_health(rows, ["left"], ode_vel_cv=0.3125)["ode_vel_cv"], 0.3125)
        for bad in (None, True, False, float("nan"), float("inf"), "0.3"):
            self.assertIsNone(assess_chunk_health(rows, ["left"], ode_vel_cv=bad)["ode_vel_cv"])

        # 2. AtomSession.infer forwards finite ode_vel_cv when present (top-level or nested atom_mc) and omits when absent:
        class StubWsClient:
            capabilities = frozenset({"explicit_recent_v1", "omit_global_task"})
            policy_meta = {"memory": {"capacity": 10, "short_term": 15, "stride": 4}}

            def __init__(self, extra_payload):
                self.extra_payload = extra_payload

            def reset(self):
                return dict(version=1, atom_index=None, atoms=[], recent=[])

            def request(self, op, payload, *, step=0):
                obs = payload["observation"]
                atom_ids = [item["sim_frame"] for item in obs["atom_memory_v1"]["atoms"]]
                actions = [_make_row() for _ in range(32)]
                res = dict(actions=actions,
                           atom_memory_v1=dict(version=1, atom_index=obs["atom_index"],
                                               atom_frame_ids=atom_ids, recent_frames=15, recent_stride=4),
                           **self.extra_payload)
                return dict(payload=res)

        imgs = {cam: np.zeros((4, 4, 3), dtype=np.uint8) for cam in ("cam_head", "cam_left_wrist", "cam_right_wrist")}
        st = dict(left_ee_pose=np.array([0.1, 0.2, 0.3, 1, 0, 0, 0.]), right_ee_pose=np.array([0.4, -0.2, 0.3, 1, 0, 0, 0.]),
                  left_ee_joint_state=np.array([1.0]), right_ee_joint_state=np.array([1.0]))

        for extra, expected_cv in (
            (dict(q_l2=0.82, ode_vel_cv=0.275), 0.275),
            (dict(q_l2=0.82, atom_mc=dict(ode_vel_cv=0.41)), 0.41),
            (dict(q_l2=0.82), None),
            (dict(q_l2=0.82, ode_vel_cv=float("nan")), None),
            (dict(q_l2=0.82, ode_vel_cv=True), None),
        ):
            session = AtomSession(StubWsClient(extra), replan_steps=24, instruction_levels="model_choice")
            session.reset(task_id="t", context_key="c")
            session.add_frames([imgs["cam_head"]], [0], step_ticks=1)
            out = session.infer(imgs, st, "Sub.", "Global.",
                                dict(global_task="Global.", sub_task="Sub.", atom=dict(left="Move.", right=None)),
                                mc_remaining_steps=100, mc_prompt="as_sent")
            if expected_cv is None:
                self.assertNotIn("ode_vel_cv", out)
            else:
                self.assertAlmostEqual(out["ode_vel_cv"], expected_cv, places=6)

        # 3. Delegation loop reads top-level & nested ode_vel_cv into kinematic_health + atom_mc and omits when absent:
        class CvPolicy(GripperPolicy):
            def __init__(self, script, extra_per_call):
                super().__init__(script)
                self._extras = iter(extra_per_call)

            def infer(self, capture_paths, instruction, task_instruction=None, task_levels=None,
                      *, mc_remaining_steps=None, mc_prompt=None):
                res = super().infer(capture_paths, instruction, task_instruction, task_levels)
                res.update(next(self._extras))
                return res

        for extra, expect_cv in ((dict(q_l2=0.85, ode_vel_cv=0.275), 0.275),
                                 (dict(q_l2=0.85, atom_mc=dict(ode_vel_cv=0.39)), 0.39),
                                 (dict(q_l2=0.85), None)):
            policy = CvPolicy([(closing(5), [1.0] * 32)], [extra])
            harness, _ = self.harness(temporary(self), policy, wall_oss=dict(
                GRIP, atom_synergy=True, atom_l1_min_motions=1, atom_l1_hold_steps=0,
                atom_l1_post_close_steps=0, atom_l1_physical_close_check=False,
                atom_kinematic_stall_guard=True, monitor_adaptive=True, monitor_min_takeover_steps=48,
                atom_mc_min_probability=0.25, atom_mc_prompt="as_sent", atom_mc_gate_inferences=1,
                atom_mc_calibration_temperature=5.3, atom_mc_remaining_steps_mode="call_budget_capped",
            ))
            harness.tool_registry = create_registry((), runtime=harness)
            harness.delegate_monitor = FakeMonitor([])
            rec = self.delegate(harness, call="cv1", sub_task=SUB, left_arm_motion=GRASP,
                                **ends("close"), delegation_mode="coarse_handoff").data["receipt"]
            if expect_cv is None:
                self.assertNotIn("max_ode_vel_cv", rec["kinematic_health"])
                self.assertNotIn("ode_vel_cv", rec["atom_mc"]["inferences"][0])
            else:
                self.assertAlmostEqual(rec["kinematic_health"]["max_ode_vel_cv"], expect_cv, places=5)
                self.assertAlmostEqual(rec["kinematic_health"]["last_ode_vel_cv"], expect_cv, places=5)
                self.assertAlmostEqual(rec["atom_mc"]["inferences"][0]["ode_vel_cv"], expect_cv, places=5)


if __name__ == "__main__":
    unittest.main()
