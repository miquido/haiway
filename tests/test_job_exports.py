from importlib import import_module
from importlib.util import find_spec

from pytest import mark

import haiway
import haiway.context
import haiway.context.jobs

INTERFACE_NAMES = (
    "MAXIMUM_PAGE_LIMIT",
    "MAXIMUM_TIME_LIMIT",
    "MINIMUM_PAGE_LIMIT",
    "MINIMUM_SCHEDULE_PERIOD",
    "InMemoryJobsStore",
    "Job",
    "JobAttempt",
    "JobAttemptEnd",
    "JobAttemptFailed",
    "JobAttemptFinished",
    "JobAttemptRetried",
    "JobAttemptReturned",
    "JobCancelledException",
    "JobContentRejected",
    "JobDecodeFailure",
    "JobException",
    "JobFunction",
    "JobMissingException",
    "JobObservabilityPreparing",
    "JobSchedule",
    "JobStatus",
    "JobSummary",
    "Jobs",
    "JobsBinding",
    "JobsMissing",
    "JobsStore",
)

STORE_NAMES = (
    "JobCancel",
    "JobCancelled",
    "JobCancelling",
    "JobClaim",
    "JobClaimAwaiting",
    "JobClaimWait",
    "JobClaiming",
    "JobError",
    "JobFail",
    "JobFetch",
    "JobFetchOutcome",
    "JobFetching",
    "JobFinish",
    "JobOutcomeAwaiting",
    "JobOutcomeWait",
    "JobPending",
    "JobQuery",
    "JobQuerying",
    "JobRecording",
    "JobRelease",
    "JobReleaseOutcome",
    "JobReleasing",
    "JobRequest",
    "JobResult",
    "JobRetry",
    "JobReturn",
    "JobScheduleDrop",
    "JobSchedulePut",
    "JobSchedulesQuerying",
    "JobSchedulesQuery",
    "JobScheduling",
    "JobSettledOutcome",
    "JobSpawn",
    "JobsStoreOpening",
    "JobUnscheduling",
    "JobsStoreSession",
)

REMOVED_NAMES = (
    "JobNotFound",
    "JobNotListed",
    "JobStoreFailure",
    "JobsClosed",
    "JobsError",
    "InMemoryJobStore",
    "JobFailure",
    "JobFailureReason",
    "JobInterrupted",
    "JobPreparationFailed",
    "JobRaised",
    "JobStore",
    "JobStoreOpening",
    "JobStoreSession",
    "JobTimeLimitExceeded",
    "RegisteredJob",
    "job",
    "JobUnsupported",
    "ManagedTasks",
    "ManagedTasksMissing",
    "StoredJob",
)


@mark.parametrize("name", INTERFACE_NAMES)
def test_interface_name_is_exported_from_every_level(name: str) -> None:
    assert name in haiway.__all__
    assert name in haiway.context.__all__
    assert name in haiway.context.jobs.__all__
    assert getattr(haiway, name) is getattr(haiway.context, name)
    assert getattr(haiway, name) is getattr(haiway.context.jobs, name)


@mark.parametrize("name", STORE_NAMES)
def test_store_name_is_exported_from_jobs_only(name: str) -> None:
    assert name in haiway.context.jobs.__all__
    assert name not in haiway.__all__


@mark.parametrize("name", REMOVED_NAMES)
def test_removed_name_is_not_exported(name: str) -> None:
    assert name not in haiway.__all__
    assert not hasattr(haiway, name)
    assert name not in haiway.context.__all__
    assert name not in haiway.context.jobs.__all__


def test_jobs_exports_exactly_the_interface_and_the_store_names() -> None:
    assert set(haiway.context.jobs.__all__) == {*INTERFACE_NAMES, *STORE_NAMES}


@mark.parametrize("name", haiway.context.jobs.__all__)
def test_everything_exported_from_jobs_exists(name: str) -> None:
    assert getattr(haiway.context.jobs, name) is not None


@mark.parametrize(
    "module",
    (
        "attempt",
        "binding",
        "coordinator",
        "errors",
        "listing",
        "outcomes",
        "root",
        "state",
        "stored",
    ),
)
def test_modules_of_the_previous_designs_are_gone(module: str) -> None:
    assert find_spec(f"haiway.context.jobs.{module}") is None


def test_registration_is_a_class_method_of_jobs() -> None:
    assert callable(haiway.Jobs.register)
    assert "job" not in haiway.context.jobs.__all__


def test_postgres_job_store_is_exported_from_postgres() -> None:
    assert hasattr(import_module("haiway.postgres"), "PostgresJobStore")
