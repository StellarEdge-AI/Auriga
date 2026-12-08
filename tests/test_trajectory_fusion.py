"""wall_oss.fusion_mode (runtime/policy/trajectory_fusion.py): the brake tail at the policy -> actor hand-back and the
shadow chunk records. CPU only: the pure functions, config validation, and the delegation loop with a fake policy whose
predicted rows move along +x."""
import math
import unittest

from auriga.core.config import Config, ConfigError
from auriga.runtime.policy import trajectory_fusion as tf
from test_atom_l1_gripper import GRIP, GRASP, PLACE, SUB, GripperPolicy, ends
from test_policy_delegation import CameraRobot, DelegationFixture, FakeMonitor, temporary


def moving(count=32, step=0.005, start=0.3, grip_left=0.8):
    """Rows moving along +x by ``step`` metres per row (both arms), fixed orientation and grippers."""
    return [dict(left_ee_pose=[start + step * i, 0.2, 0.9, 1.0, 0.0, 0.0, 0.0],
                 right_ee_pose=[start + step * i, -0.2, 0.9, 1.0, 0.0, 0.0, 0.0],
                 left_ee_joint_state=[grip_left], right_ee_joint_state=[1.0]) for i in range(count)]


class BrakeRowsCheck(unittest.TestCase):
    def test_decelerates_along_the_predicted_path(self):
        predicted = moving()
        rows, info = tf.brake_rows(predicted, 24, k=4)
        self.assertEqual(len(rows), 4)
        x0 = predicted[23]["left_ee_pose"][0]
        steps = [rows[0]["left_ee_pose"][0] - x0] + [b["left_ee_pose"][0] - a["left_ee_pose"][0] for a, b in zip(rows, rows[1:])]
        for got, want in zip(steps, [0.005, 0.00375, 0.0025, 0.00125]):
            self.assertAlmostEqual(got, want, places=9)
        # The path is the policy's own: y, z and orientation unchanged; grippers held at the last executed value.
        for row in rows:
            self.assertEqual(row["left_ee_pose"][1:3], [0.2, 0.9])
            self.assertAlmostEqual(math.sqrt(sum(v * v for v in row["left_ee_pose"][3:])), 1.0, places=12)
            self.assertEqual((row["left_ee_joint_state"], row["right_ee_joint_state"]), ([0.8], [1.0]))
        self.assertAlmostEqual(info["arms"]["left"]["v0_m"], 0.005, places=12)
        self.assertNotIn("skipped", info)

    def test_stops_at_the_end_of_a_short_predicted_path(self):
        predicted = moving(count=26)  # 2 predicted rows after 24 executed: 10 mm of path, the brake wants 12.5 mm
        rows, info = tf.brake_rows(predicted, 24, k=4)
        self.assertAlmostEqual(rows[-1]["left_ee_pose"][0], predicted[-1]["left_ee_pose"][0], places=12)
        self.assertAlmostEqual(info["arms"]["left"]["brake_path_m"], 0.010, places=12)

    def test_orientation_follows_the_path(self):
        predicted = moving()
        half = [math.cos(math.pi / 8), 0.0, 0.0, math.sin(math.pi / 8)]
        for row in predicted[24:]:
            row["left_ee_pose"][3:] = half
        rows, _ = tf.brake_rows(predicted, 24, k=4)
        # First brake step covers exactly the first predicted segment: its orientation is that row's.
        for got, want in zip(rows[0]["left_ee_pose"][3:], half):
            self.assertAlmostEqual(got, want, places=9)

    def test_skips(self):
        self.assertEqual(tf.brake_rows(moving(step=0.0), 24)[1]["skipped"], "already_still")
        self.assertEqual(tf.brake_rows(moving(count=24), 24)[1]["skipped"], "no_predicted_rows")
        self.assertEqual(tf.brake_rows(moving(), 0)[1]["skipped"], "no_executed_rows")
        self.assertIsNone(tf.brake_rows(moving(step=0.0), 24)[0])

    def test_reasons(self):
        for reason in ("monitor_takeover", "monitor_done", "max_policy_steps", "motions_done"):
            self.assertTrue(tf.brake_applies("exec", reason))
            self.assertTrue(tf.brake_applies("shadow", reason))
            self.assertFalse(tf.brake_applies("off", reason))
        for reason in ("episode_ended", "safety_stop", "chunk_failed", "chunk_unknown", "cancelled", "policy_error",
                       "native_budget_exhausted"):
            self.assertFalse(tf.brake_applies("exec", reason))

    def test_chunk_summary(self):
        summary = tf.chunk_summary(moving(count=5))
        self.assertEqual(summary["rows"], 5)
        self.assertAlmostEqual(summary["arms"]["left"]["path_m"], 0.02, places=12)
        self.assertAlmostEqual(summary["arms"]["right"]["last_step_m"], 0.005, places=12)


class FusionConfigCheck(unittest.TestCase):
    def test_default_off_and_atom_only(self):
        self.assertEqual(Config.from_dict({}).wall_oss.fusion_mode, "off")
        Config.from_dict(dict(wall_oss=dict(GRIP, fusion_mode="exec")))
        with self.assertRaises(ConfigError):
            Config.from_dict(dict(wall_oss=dict(adapter="wallx", fusion_mode="shadow")))
        with self.assertRaises(ConfigError):
            Config.from_dict(dict(wall_oss=dict(GRIP, fusion_mode="blend")))


class MovingPolicy(GripperPolicy):
    def infer(self, capture_paths, instruction, task_instruction=None, task_levels=None):
        result = super().infer(capture_paths, instruction, task_instruction, task_levels)
        result["actions"] = moving(start=0.3 + 0.12 * (len(self.calls) - 1))
        return result


class FusionLoopCheck(DelegationFixture):
    def events(self, harness, kind):
        return [event["payload"] for event in harness.store.events(limit=2000) if event["type"] == kind]

    def run_mode(self, mode, monitor_script=("takeover",)):
        policy = MovingPolicy([])
        harness, robot = self.harness(temporary(self), policy,
                                      wall_oss=dict(GRIP, atom_l1_monitor_every_chunks=1, fusion_mode=mode),
                                      robot_class=CameraRobot)
        from auriga.runtime.tools.builtins import create_registry
        harness.tool_registry = create_registry((), runtime=harness)
        harness.delegate_monitor = FakeMonitor(list(monitor_script))
        response = self.delegate(harness, call="g1", sub_task=SUB, left_arm_motion=GRASP,
                                 next_motions=[dict(left_arm_motion=PLACE, **ends("open"))], **ends("close"))
        self.assertTrue(response.success, response.data)
        finished = self.events(harness, "policy_delegation.finished")[-1]
        return harness, robot, response.data["receipt"], finished

    def stable(self, receipt):
        return {k: v for k, v in receipt.items() if k not in ("delegation_id", "chunk_action_ids", "final_observation_id")}

    def test_off_shadow_exec(self):
        _, robot_off, receipt_off, finished_off = self.run_mode("off")
        harness_s, robot_s, receipt_s, finished_s = self.run_mode("shadow")
        harness_e, robot_e, receipt_e, finished_e = self.run_mode("exec")
        self.assertEqual(receipt_off["stop_reason"], "monitor_takeover")
        self.assertNotIn("fusion", finished_off)
        # Shadow executes exactly what off executes; the planner-facing receipt is the same in every mode.
        self.assertEqual([a["actions"] for a in robot_s.received], [a["actions"] for a in robot_off.received])
        self.assertEqual(self.stable(receipt_s), self.stable(receipt_off))
        # Exec: the same receipt except the native budget, which counts the brake's 4 native steps.
        budget_off, budget_e = receipt_off["action_budget"], receipt_e["action_budget"]
        self.assertEqual(budget_e["native_steps_used"] - budget_off["native_steps_used"], 4)
        self.assertEqual(budget_off["native_steps_remaining"] - budget_e["native_steps_remaining"], 4)
        self.assertEqual({k: v for k, v in self.stable(receipt_e).items() if k != "action_budget"},
                         {k: v for k, v in self.stable(receipt_off).items() if k != "action_budget"})
        self.assertEqual(receipt_e["policy_steps_used"], receipt_off["policy_steps_used"])
        self.assertEqual((finished_s["fusion"]["mode"], finished_s["fusion"]["executed"]), ("shadow", False))
        self.assertEqual(len(finished_s["fusion"]["rows"]), 4)
        self.assertIn("fusion_chunk", finished_s["inferences"][0])
        # Exec: one more native action of 4 rows after the policy chunks, equal to the shadow brake.
        self.assertEqual(len(robot_e.received), len(robot_off.received) + 1)
        brake = robot_e.received[-1]
        self.assertTrue(brake["action_id"].endswith("-brake"))
        self.assertEqual(brake["actions"], finished_s["fusion"]["rows"])
        self.assertEqual(brake["policy_provenance"]["generator"], "trajectory_fusion.brake")
        self.assertEqual((finished_e["fusion"]["executed"], finished_e["fusion"]["status"]), (True, "completed"))
        events = self.events(harness_e, "fusion.brake")
        self.assertEqual(len(events), 1)
        self.assertNotIn("rows", events[0])


if __name__ == "__main__":
    unittest.main()
