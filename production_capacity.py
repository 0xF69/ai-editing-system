"""Measure deliveries from the production ledger during a 24-hour window."""
from collections import Counter
from datetime import timedelta, timezone
import json

import production


def window_counts(db, end, library):
    if end.utcoffset() is None:
        raise ValueError('截止时间需要时区，例如 2026-11-27T14:25:00+08:00')
    end = end.replace(microsecond=0)
    start = (end.astimezone(timezone.utc) - timedelta(hours=24)).astimezone(end.tzinfo)
    interval = tuple(t.astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M:%S') for t in (start, end))
    export_count = db.execute('''SELECT count(*) AS total, count(DISTINCT r.sha256) AS fingerprints,
        count(CASE WHEN EXISTS(SELECT 1 FROM production_renders p
            WHERE p.item_id=r.item_id AND p.id<r.id) THEN 1 END) AS later_versions
        FROM production_renders r WHERE r.created>=? AND r.created<?''', interval).fetchone()
    decisions = dict(db.execute('''SELECT decision,count(*) FROM production_reviews
        WHERE created>=? AND created<? GROUP BY decision''', interval))
    rows = db.execute('''SELECT v.id AS review_id,v.created AS approved_utc,i.id AS item_id,i.status,
        coalesce(o.scope,'formal') AS scope,r.id AS render_id,r.sha256,r.duration,r.output_path,v.checks,
        (SELECT max(n.id) FROM production_renders n WHERE n.item_id=i.id) AS latest_render,
        (SELECT min(a.id) FROM production_reviews a WHERE a.render_id=r.id AND a.decision='pass') AS first_pass
        FROM production_reviews v JOIN production_renders r ON r.id=v.render_id AND r.item_id=v.item_id
        JOIN production_items i ON i.id=v.item_id LEFT JOIN production_batch_options o ON o.batch_id=i.batch_id
        WHERE v.decision='pass' AND v.created>=? AND v.created<? ORDER BY v.id''', interval)
    counts = Counter()
    receipts = []
    for row in rows:
        checks = json.loads(row['checks'])
        scope = row['scope']
        reason = None
        if row['first_pass'] != row['review_id']:
            reason = '同一导出已通过'
        elif row['status'] != 'passed' or row['latest_render'] != row['render_id']:
            reason = '当前成片库已撤回或已有更新版本'
        elif any(checks.get(k) is not True for k in production.CHECKS if scope=='formal' or k!='rights'):
            reason = '必检项记录不全'
        else:
            reason = production.delivery_issue(row['output_path'],row['sha256'],library)
            if reason is None:
                try:
                    production.duration_class(row['duration'],production.duration_rule(db,row['item_id']))
                except ValueError as exc:
                    reason = str(exc)
        if reason is None:
            counts[scope] += 1
        receipts.append(dict(review_id=row['review_id'],item_id=row['item_id'],render_id=row['render_id'],
            approved_utc=row['approved_utc'],scope=scope,sha256=row['sha256'],counted=reason is None,reason=reason))
    return dict(start_inclusive=start.isoformat(),end_exclusive=end.isoformat(),
        definition='按首次通过复审的时刻划窗，合格数按复核当下仍可交付的唯一导出核算。',
        formal_qualified=counts['formal'],internal_qualified=counts['internal'],registered_exports=export_count['total'],
        rework_exports=export_count['later_versions'],duplicate_registered_exports=export_count['total']-export_count['fingerprints'],
        review_decisions={k:decisions.get(k,0) for k in ('pass','rework','hold')},
        duplicate_submission_attempts=None,continuous_busy_seconds=None,pass_receipts=receipts)
