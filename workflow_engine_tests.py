import threading
import unittest

from workflow_engine import Workflow, WorkflowEngine, WorkflowStep


class WorkflowResumeTests(unittest.TestCase):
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
