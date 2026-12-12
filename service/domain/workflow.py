"""Expose publication, integrity checking, and contextual reading-room actions."""
from . import feed, intake, locator, projection, semantics, verify


def configure(db):
    intake.setup(db)
    projection.setup(db)
    verify.setup(db)
    locator.setup(db)
    feed.setup(db)


ACTIONS = {
    'stage-thread-drawings': intake.stage,
    'publish-thread-index': projection.project,
    'interpret-thread-specification': locator.search,
    'check-thread-lead-residuals': verify.run,
    'record-thread-interpretation': locator.keep,
    'show-gauge-envelope': semantics.gauge_envelope,
    'compare-gauge-measurements': semantics.gauge_consistency,
    'source-rejections': intake.rejection_report,
    'read-source-line': intake.line_at,
    'delivery-manifest': intake.manifest,
    'restore-publication': projection.restore,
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
    'plan-seed-plate-feed': feed.plan_order,
    'record-drilled-holes': feed.record_drilling,
    'continue-seed-plate-feed': feed.continue_order,
    'read-seed-plate-feed': feed.read_order,
}

REPLAY_ACTIONS = set()
