from dryheave.errors import IntegrityError
from dryheave.experiment_models import ScoringConfig
from dryheave.experiments import load_experiment, load_role
from dryheave.integrity import load_grading
from dryheave.logs.base import Session
from dryheave.models import ObjectKind
from dryheave.profiles import load_profile
from dryheave.red_green import (
    load_case_red_green,
    load_red_green,
    load_red_green_evidence,
)
from dryheave.report_models import RunReport
from dryheave.repositories import load_repository
from dryheave.result_models import GradingEvidence
from dryheave.role_models import RoleRecipe
from dryheave.runner import load_capture
from dryheave.runner_models import QuarantinedCapture
from dryheave.storage import ObjectStore
from dryheave.voices import load_frozen_voice


def validate_bundle_object(store: ObjectStore, identifier: str, included: tuple[str, ...]) -> None:
    manifest = store.get(identifier)
    required = {
        ObjectKind.CAPTURE: "captures",
        ObjectKind.QUARANTINE: "captures",
        ObjectKind.SESSION: "source-sessions",
        ObjectKind.GRADING_EVIDENCE: "grading-evidence",
        ObjectKind.RED_GREEN_EVIDENCE: "red-green-evidence",
    }.get(manifest.kind)
    if required and required not in included:
        raise IntegrityError("Bundle contains an undeclared sensitive artifact class.")
    loaders = {
        ObjectKind.CASE: load_case_red_green,
        ObjectKind.REPOSITORY: load_repository,
        ObjectKind.VOICE: load_frozen_voice,
        ObjectKind.PROFILE: load_profile,
        ObjectKind.EXPERIMENT: load_experiment,
        ObjectKind.CAPTURE: load_capture,
        ObjectKind.RESULT: load_grading,
        ObjectKind.RED_GREEN: load_red_green,
        ObjectKind.RED_GREEN_EVIDENCE: load_red_green_evidence,
    }
    if loader := loaders.get(manifest.kind):
        loader(store, identifier)
    elif manifest.kind == ObjectKind.SIMULATED_USER:
        load_role(store, identifier, RoleRecipe, ObjectKind.SIMULATED_USER)
    elif manifest.kind == ObjectKind.SCORING:
        load_role(store, identifier, ScoringConfig, ObjectKind.SCORING)
    elif manifest.kind == ObjectKind.SESSION:
        store.load(identifier, Session, kind=ObjectKind.SESSION)
    elif manifest.kind == ObjectKind.QUARANTINE:
        store.load(identifier, QuarantinedCapture, kind=ObjectKind.QUARANTINE)
        if manifest.references:
            raise IntegrityError("Quarantined evidence cannot claim validated input dependencies.")
    elif manifest.kind == ObjectKind.GRADING_EVIDENCE:
        evidence = store.load(identifier, GradingEvidence, kind=ObjectKind.GRADING_EVIDENCE)
        if manifest.references or manifest.files != evidence.files:
            raise IntegrityError("Grading evidence map differs from its manifest.")
    elif manifest.kind == ObjectKind.PORTABLE_REPORT:
        report = store.load(identifier, RunReport, kind=ObjectKind.PORTABLE_REPORT)
        if manifest.references or manifest.files or not report.portable:
            raise IntegrityError("Portable summaries cannot carry raw dependencies.")
