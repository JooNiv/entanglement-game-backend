from qiskit.providers import JobStatus

from src.workers import batcher


class FakeJob:
    def __init__(self, *statuses):
        self.statuses = list(statuses)

    def status(self):
        return self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]


def run_until_running(job):
    calls = []
    batcher.wait_until_running(job, lambda: calls.append(1), poll_seconds=0)
    return len(calls)


def test_executing_is_reported_once_the_job_runs():
    assert (
        run_until_running(
            FakeJob(JobStatus.QUEUED, JobStatus.QUEUED, JobStatus.RUNNING)
        )
        == 1
    )


def test_executing_is_not_reported_for_a_job_that_finished_unseen():
    assert run_until_running(FakeJob(JobStatus.QUEUED, JobStatus.DONE)) == 0
    assert run_until_running(FakeJob(JobStatus.ERROR)) == 0


def test_unreadable_status_does_not_block():
    class BrokenJob:
        def status(self):
            raise RuntimeError("Backend unreachable")

    assert run_until_running(BrokenJob()) == 0
