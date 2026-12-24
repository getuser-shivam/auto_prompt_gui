import threading
import tempfile
import unittest
from pathlib import Path

from workflow_engine import Workflow, WorkflowEngine, WorkflowStep


class WorkflowResumeTests(unittest.TestCase):
    def test_checkpoint_survives_engine_recreation(self):
        workflow = Workflow("persistent-test", steps=[
            WorkflowStep("One", "step one"),
            WorkflowStep("Two", "step two"),
        ])
        with tempfile.TemporaryDirectory() as directory:
            checkpoint_path = Path(directory) / "workflow_checkpoints.json"
            first = WorkflowEngine()
            first.set_checkpoint_path(checkpoint_path, workflow)
            self.assertTrue(first.save_resume_checkpoint(workflow, 1, "interrupted"))

            restored_workflow = Workflow.from_dict(workflow.to_dict())
            second = WorkflowEngine()
            self.assertEqual(second.set_checkpoint_path(checkpoint_path, restored_workflow), 1)
            self.assertEqual(second.resume_step_index, 1)

    def test_completed_workflow_removes_persistent_checkpoint(self):
        workflow = Workflow("persistent-complete", steps=[WorkflowStep("One", "step one", delay_after=0)])
        with tempfile.TemporaryDirectory() as directory:
            checkpoint_path = Path(directory) / "workflow_checkpoints.json"
            engine = WorkflowEngine()
            engine.set_checkpoint_path(checkpoint_path, workflow)
            engine.save_resume_checkpoint(workflow, 0, "interrupted")
            engine.send_and_wait_fn = lambda _prompt: "done"
            finished = threading.Event()
            engine.on_workflow_done = lambda *_args: finished.set()
            engine.start(workflow)
            self.assertTrue(finished.wait(2.0))
            self.assertFalse(checkpoint_path.exists())
            restored = WorkflowEngine()
            self.assertIsNone(restored.set_checkpoint_path(checkpoint_path, Workflow.from_dict(workflow.to_dict())))

    def test_shutdown_checkpoint_points_to_running_step(self):
        workflow = Workflow("persistent-shutdown", steps=[WorkflowStep("One", "step one", delay_after=0)])
        with tempfile.TemporaryDirectory() as directory:
            checkpoint_path = Path(directory) / "workflow_checkpoints.json"
            entered = threading.Event()
            release = threading.Event()
            engine = WorkflowEngine()
            engine.set_checkpoint_path(checkpoint_path, workflow)

            def send(_prompt):
                entered.set()
                release.wait(2.0)
                return "done"

            engine.send_and_wait_fn = send
            engine.start(workflow)
            self.assertTrue(entered.wait(2.0))
            engine.checkpoint_before_shutdown()
            release.set()
            self.assertEqual(
                WorkflowEngine().set_checkpoint_path(checkpoint_path, Workflow.from_dict(workflow.to_dict())),
                0,
            )

    def test_checkpoint_pauses_after_success_before_sending_next_step(self):
        workflow = Workflow("checkpoint-test", steps=[
            WorkflowStep("One", "step one", delay_after=0),
            WorkflowStep("Two", "step two", delay_after=0),
        ])
        engine = WorkflowEngine()
        engine.auto_retry_failed_steps = False
        engine.stop_every_x = 1
        engine.global_delay_override = 0
        checkpoint = threading.Event()
        second_entered = threading.Event()
        finished = threading.Event()
        calls = []

        def send(prompt):
            calls.append(prompt)
            if prompt == "step two":
                second_entered.set()
            return "done"

        engine.send_and_wait_fn = send
        engine.on_auto_pause = lambda completed: checkpoint.set()
        engine.on_workflow_done = lambda *_args: finished.set()

        engine.start(workflow)
        self.assertTrue(checkpoint.wait(2.0))
        self.assertTrue(engine.is_paused)
        self.assertEqual(workflow.steps[0].status, "completed")
        self.assertEqual(calls, ["step one"])
        self.assertFalse(second_entered.is_set())

        engine.resume()
        self.assertTrue(second_entered.wait(2.0))
        self.assertTrue(finished.wait(2.0))
        self.assertEqual(calls, ["step one", "step two"])

    def test_checkpoint_does_not_count_failed_steps(self):
        workflow = Workflow("checkpoint-failure-test", steps=[
            WorkflowStep("One", "step one", delay_after=0),
        ])
        engine = WorkflowEngine()
        engine.auto_retry_failed_steps = False
        engine.stop_every_x = 1
        engine.global_delay_override = 0
        checkpoint = threading.Event()
        finished = threading.Event()
        engine.send_and_wait_fn = lambda _prompt: "error: failed"
        engine.on_auto_pause = lambda *_args: checkpoint.set()
        engine.on_workflow_done = lambda *_args: finished.set()

        engine.start(workflow)
        self.assertTrue(finished.wait(2.0))
        self.assertFalse(checkpoint.is_set())
        self.assertEqual(workflow.steps[0].status, "failed")

    def test_repeat_interval_runs_only_after_a_complete_successful_pass(self):
        workflow = Workflow("repeat-test", steps=[WorkflowStep("One", "step one", delay_after=0)])
        engine = WorkflowEngine()
        engine.auto_retry_failed_steps = False
        engine.loop_mode = True
        engine.loop_interval = 0.05
        engine.global_delay_override = 0
        calls = []
        loop_wait_seen = threading.Event()
        finished = threading.Event()

        def send(prompt):
            calls.append(prompt)
            if len(calls) == 2:
                engine.cancel()
            return "done"

        engine.send_and_wait_fn = send
        engine.on_loop_wait = lambda *_args: loop_wait_seen.set()
        engine.on_workflow_done = lambda _workflow, status: (
            finished.set() if status == "cancelled" else None
        )

        engine.start(workflow)
        self.assertTrue(loop_wait_seen.wait(2.0))
        self.assertTrue(finished.wait(2.0))
        self.assertEqual(calls, ["step one", "step one"])

    def test_repeat_does_not_restart_a_failed_workflow(self):
        workflow = Workflow("repeat-failure-test", steps=[WorkflowStep("One", "step one", delay_after=0)])
        engine = WorkflowEngine()
        engine.auto_retry_failed_steps = False
        engine.loop_mode = True
        engine.loop_interval = 0.02
        engine.global_delay_override = 0
        calls = []
        statuses = []
        finished = threading.Event()

        def send(prompt):
            calls.append(prompt)
            return "error: current step failed"

        engine.send_and_wait_fn = send
        engine.on_workflow_done = lambda _workflow, status: (statuses.append(status), finished.set())

        engine.start(workflow)
        self.assertTrue(finished.wait(2.0))
        self.assertEqual(calls, ["step one"])
        self.assertEqual(statuses, ["failed"])

    def test_completed_media_upload_can_stop_repeat_before_next_cycle(self):
        """A terminal media upload must not enter the next timed cycle."""
        workflow = Workflow("media-upload-repeat-test", steps=[WorkflowStep("Upload", "upload", delay_after=0)])
        engine = WorkflowEngine()
        engine.auto_retry_failed_steps = False
        engine.loop_mode = True
        engine.loop_interval = 0.02
        engine.global_delay_override = 0
        calls = []
        loop_wait_seen = threading.Event()
        finished = threading.Event()
        statuses = []

        def upload(_prompt):
            calls.append("upload")
            # This mirrors the GUI's media step wrapper after Studio confirms
            # the upload: disable the repeat before WorkflowEngine reaches its
            # loop transition.
            engine.loop_mode = False
            return "Video uploaded privately."

        engine.send_and_wait_fn = upload
        engine.on_loop_wait = lambda *_args: loop_wait_seen.set()
        engine.on_workflow_done = lambda _workflow, status: (statuses.append(status), finished.set())

        engine.start(workflow)
        self.assertTrue(finished.wait(2.0))
        self.assertEqual(calls, ["upload"])
        self.assertEqual(statuses, ["completed"])
        self.assertFalse(loop_wait_seen.is_set())

    def test_retry_policy_can_keep_a_transient_quota_step_alive(self):
        workflow = Workflow("retry-policy-test", steps=[WorkflowStep("One", "step one", delay_after=0)])
        engine = WorkflowEngine()
        engine.auto_retry_failed_steps = False
        engine.global_delay_override = 0
        calls = []
        finished = threading.Event()

        def send(_prompt):
            calls.append("step one")
            return "error: Gemini quota temporarily unavailable" if len(calls) == 1 else "done"

        engine.send_and_wait_fn = send
        engine.retry_failed_step_fn = lambda _index, _step, _error: True
        engine.on_workflow_done = lambda *_args: finished.set()

        engine.start(workflow)
        self.assertTrue(finished.wait(6.0))
        self.assertEqual(calls, ["step one", "step one"])
        self.assertEqual(workflow.steps[0].status, "completed")

    def test_reset_steps_clears_counts_and_resume_checkpoint(self):
        workflow = Workflow("reset-test", steps=[WorkflowStep("One", "step one")])
        with tempfile.TemporaryDirectory() as directory:
            checkpoint_path = Path(directory) / "workflow_checkpoints.json"
            engine = WorkflowEngine()
            engine.set_checkpoint_path(checkpoint_path, workflow)
            step = workflow.steps[0]
            step.status = "failed"
            step.result = "old result"
            step.success_count = 4
            step.failure_count = 2
            step.retry_count = 1
            step.last_error = "old error"
            engine.save_resume_checkpoint(workflow, 0, "failed")

            self.assertTrue(engine.reset_steps(workflow))
            self.assertEqual(step.status, "pending")
            self.assertEqual(step.result, "")
            self.assertEqual(step.success_count, 0)
            self.assertEqual(step.failure_count, 0)
            self.assertEqual(step.retry_count, 0)
            self.assertIsNone(step.last_error)
            self.assertIsNone(engine.resume_step_index)
            self.assertFalse(checkpoint_path.exists())

    def test_repeat_cycle_resets_step_counts_before_next_cycle(self):
        workflow = Workflow("repeat-reset-test", steps=[WorkflowStep("One", "step one", delay_after=0)])
        engine = WorkflowEngine()
        engine.auto_retry_failed_steps = False
        engine.loop_mode = True
        engine.loop_interval = 0.02
        engine.global_delay_override = 0
        calls = []
        second_cycle_count = []
        finished = threading.Event()

        def send(_prompt):
            calls.append("step one")
            if len(calls) == 2:
                second_cycle_count.append(workflow.steps[0].success_count)
                engine.cancel()
            return "done"

        engine.send_and_wait_fn = send
        engine.on_workflow_done = lambda _workflow, status: (
            finished.set() if status == "cancelled" else None
        )
        engine.start(workflow)
        self.assertTrue(finished.wait(2.0))
        self.assertEqual(calls, ["step one", "step one"])
        self.assertEqual(second_cycle_count, [0])

    def test_next_step_waits_until_current_completion_check_returns(self):
        workflow = Workflow("sequential-test", steps=[
            WorkflowStep("One", "step one", delay_after=0),
            WorkflowStep("Two", "step two", delay_after=0),
        ])
        engine = WorkflowEngine()
        engine.auto_retry_failed_steps = False
        engine.global_delay_override = 0
        calls = []
        first_entered = threading.Event()
        finish_first = threading.Event()
        second_entered = threading.Event()
        finished = threading.Event()
        statuses = []

        def send(prompt):
            calls.append(prompt)
            if prompt == "step one":
                first_entered.set()
                if not finish_first.wait(2.0):
                    return "error: first completion check timed out"
                return "done"
            second_entered.set()
            return "done"

        engine.send_and_wait_fn = send
        engine.on_workflow_done = lambda _workflow, status: (statuses.append(status), finished.set())

        engine.start(workflow)
        self.assertTrue(first_entered.wait(2.0))
        self.assertEqual(calls, ["step one"])
        self.assertFalse(second_entered.is_set())

        finish_first.set()
        self.assertTrue(second_entered.wait(2.0))
        self.assertTrue(finished.wait(2.0))
        self.assertEqual(calls, ["step one", "step two"])
        self.assertEqual(statuses, ["completed"])
        self.assertTrue(all(step.status == "completed" for step in workflow.steps))

    def test_failed_workflow_resume_starts_at_failed_step(self):
        workflow = Workflow("resume-test", steps=[
            WorkflowStep("One", "step one"),
            WorkflowStep("Two", "step two"),
            WorkflowStep("Three", "step three"),
        ])
        engine = WorkflowEngine()
        engine.auto_retry_failed_steps = False
        engine.global_delay_override = 0
        calls = []
        statuses = []
        finished = threading.Event()

        def send(prompt):
            calls.append(prompt)
            if prompt == "step three" and calls.count("step three") == 1:
                return "error: temporary browser status timeout"
            return "done"

        def on_done(_workflow, status):
            statuses.append(status)
            finished.set()

        engine.send_and_wait_fn = send
        engine.on_workflow_done = on_done

        engine.start(workflow)
        self.assertTrue(finished.wait(2.0))
        self.assertEqual(statuses[-1], "failed")
        self.assertEqual(calls, ["step one", "step two", "step three"])
        self.assertEqual([step.status for step in workflow.steps], ["completed", "completed", "failed"])
        self.assertEqual(engine.resume_step_index, 2)

        finished.clear()
        engine.start(workflow)
        self.assertTrue(finished.wait(2.0))

        self.assertEqual(statuses[-1], "completed")
        self.assertEqual(calls, ["step one", "step two", "step three", "step three"])
        self.assertTrue(all(step.status == "completed" for step in workflow.steps))
        self.assertIsNone(engine.resume_step_index)

    def test_daily_quota_failure_is_not_blindly_retried(self):
        workflow = Workflow("quota-test", steps=[WorkflowStep("Quota blocked", "send once")])
        engine = WorkflowEngine()
        engine.auto_retry_failed_steps = True
        engine.global_delay_override = 0
        calls = []
        recoveries = []
        statuses = []
        finished = threading.Event()

        def send(_prompt):
            calls.append(_prompt)
            return (
                "error: Google AI Studio reported a daily or model usage limit. "
                "The prompt was not retried; this step remains pending."
            )

        engine.send_and_wait_fn = send
        engine.on_step_failure_recovery = lambda *_args: recoveries.append("called")
        engine.on_workflow_done = lambda _workflow, status: (statuses.append(status), finished.set())

        engine.start(workflow)
        self.assertTrue(finished.wait(2.0))

        self.assertEqual(calls, ["send once"])
        self.assertEqual(recoveries, [])
        self.assertEqual(statuses, ["failed"])
        self.assertEqual(workflow.steps[0].status, "failed")
        self.assertEqual(engine.resume_step_index, 0)

    def test_antigravity_target_failure_is_not_blindly_retried(self):
        workflow = Workflow("target-test", steps=[WorkflowStep("Wrong window", "send once")])
        engine = WorkflowEngine()
        engine.auto_retry_failed_steps = True
        engine.global_delay_override = 0
        calls = []
        statuses = []
        finished = threading.Event()

        def send(_prompt):
            calls.append(_prompt)
            return (
                "Exception: Could not focus the Antigravity IDE window; "
                "the prompt was not sent."
            )

        engine.send_and_wait_fn = send
        engine.on_workflow_done = lambda _workflow, status: (statuses.append(status), finished.set())

        engine.start(workflow)
        self.assertTrue(finished.wait(2.0))

        self.assertEqual(calls, ["send once"])
        self.assertEqual(statuses, ["failed"])
        self.assertEqual(workflow.steps[0].status, "failed")
        self.assertEqual(engine.resume_step_index, 0)


if __name__ == "__main__":
    unittest.main()
