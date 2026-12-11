"""Expose publication, integrity checking, and contextual reading-room actions."""
from . import intake, locator, projection, semantics, verify, witness


def configure(db):
    intake.setup(db)
    projection.setup(db)
    verify.setup(db)
    locator.setup(db)
    witness.setup(db)


ACTIONS = {
    'stage-tree-protection-drawings': intake.stage,
    'publish-tree-protection-index': projection.project,
    'check-tree-work-buffer': locator.search,
    'check-tree-perimeter-coverage': verify.run,
    'record-tree-work-query': locator.keep,
    'show-tree-corridor-evidence': semantics.corridor_evidence,
    'preview-work-offset-clearance': semantics.offset_clearance,
    'source-rejections': intake.rejection_report,
    'read-source-line': intake.line_at,
    'delivery-manifest': intake.manifest,
    'restore-publication': projection.restore,
    'preview-source-correction': projection.preview,
    'publication-omissions': projection.omissions,
    'source-history': projection.timeline,
    'publication-coverage': projection.coverage_by_edition,
    'browse-source-scope': locator.browse,
    'read-reading-trace': locator.trace_details,
    'replay-reading-trace': locator.replay,
    'review-reading-trace': locator.review,
    'compare-lookup-window': locator.lookup_window,
    'open-reading-traces': locator.open_traces,
    'read-integrity-report': verify.inspect,
    'compare-integrity-reports': verify.compare,
    'list-integrity-reports': verify.listings,
    'open-repair-case': verify.open_case,
    'resolve-repair-case': verify.finish_case,
    'track-recurring-findings': verify.recurring_issues,
    'register-survey-crews': witness.register_crews,
    'register-boundary-stakes': witness.register_stakes,
    'read-survey-crew-roster': witness.crew_roster,
    'read-boundary-stakes': witness.stake_registry,
    'check-stake-witness-coverage': witness.check_coverage,
    'preview-survey-fee-order': witness.preview_fee_order,
    'open-survey-fee-order': witness.open_fee_order,
    'read-survey-fee-order': witness.read_fee_order,
    'settle-fee-claim': witness.claim_fee,
    'read-fee-claim-receipt': witness.claim_receipt,
    'correct-survey-fee-order': witness.correct_fee_order,
}

REPLAY_ACTIONS = {'settle-fee-claim'}
