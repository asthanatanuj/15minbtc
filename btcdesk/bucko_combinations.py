"""Compare fixed indicator subsets using only each call's frozen first snapshot.

Discovery is exploratory. A small shortlist is locked before a later, whole-
market validation period; neither model weights nor trading rules are promoted.
"""
from __future__ import annotations

from collections import Counter
import csv
from datetime import datetime
from functools import lru_cache
import hashlib
import html
import io
from itertools import combinations
import json
import math
from zoneinfo import ZoneInfo

import numpy as np
from scipy.stats import t as student_t


INDICATORS = {
    'directional_lean': 'Chart lean agrees',
    'timeframe_alignment': 'Three of four timeframes agree',
    'bias_15m': '15-minute bias agrees',
    'range_60s': 'One-minute range at least $25',
    'efficiency_3m': 'Three-minute efficiency at least 0.15',
    'volume_30s': 'Thirty-second volume at least $30,000',
    'flow_30s': 'Thirty-second flow greater than 1.5 to 1',
    'flow_15s_60s': '15- and 60-second flow agree',
    'room': 'At least $15 opposing-zone room',
    'fresh_zone_clear': 'No fresh opposing zone within $15',
    'fvg_alignment': 'Matching FVG proximity',
    'tested_zone': 'Tested zone on a recent matching setup',
    'zone_confirmation': 'Recent matching zone setup with continuation',
    'grade_ab': 'Recent confirmed A/B setup',
}
STRICT = tuple(k for k in INDICATORS if k not in ('fvg_alignment', 'tested_zone', 'zone_confirmation'))
STUDY_RULES = {
    'version': 'bucko-combinations-v1',
    'maximum_subset_size': 3,
    'discovery_seconds': 24 * 60 * 60,
    'validation_seconds': 24 * 60 * 60,
    'market_seconds': 900,
    'endpoint_grace_seconds': 90,
    'shortlist_size': 5,
    'minimum_scored': 100,
    'minimum_markets': 10,
    'minimum_retention': .10,
    'confidence_bins': [.60, .70, .80, .90, .95, .99],
    'strike_distance_bins_dollars': [10, 25, 50, 100, 250],
    'required_quality': ['chart_fresh', 'model_confidence', '10-second chart'],
    'selection': 'Positive raw and difficulty-matched lift; rank by market-cluster lower bound',
    'validation': 'Frozen shortlist; fixed 24-hour window; one final assessment; 95% family-wise market-cluster intervals',
}


def catalogue():
    variants = []
    seen = set()

    def add(label, keys=(), confidence=.5, family='bundle', identifier=None):
        keys = tuple(k for k in INDICATORS if k in keys)
        signature = (keys, confidence)
        if signature in seen:
            return
        seen.add(signature)
        identity = json.dumps(signature, separators=(',', ':'))
        variants.append(dict(id=identifier or hashlib.sha256(identity.encode()).hexdigest()[:12],
                             label=label, indicators=list(keys), minimum_confidence=confidence, family=family))

    add('Unfiltered model', family='baseline', identifier='model')
    add('Original strict Bucko filter', STRICT, family='reference', identifier='strict')
    for confidence in (.70, .80, .90, .95):
        add(f'Model confidence at least {confidence:.0%}', confidence=confidence, family='confidence')
    bundles = {
        'Trend and flow': ('timeframe_alignment', 'flow_30s'),
        'Trend, flow and active market': ('timeframe_alignment', 'flow_30s', 'range_60s', 'efficiency_3m', 'volume_30s'),
        'Trend, flow and zone clearance': ('timeframe_alignment', 'flow_30s', 'room', 'fresh_zone_clear'),
        'Zone confirmation, trend and flow': ('zone_confirmation', 'timeframe_alignment', 'flow_30s'),
        'Active market and zone clearance': ('range_60s', 'efficiency_3m', 'volume_30s', 'room', 'fresh_zone_clear'),
    }
    for label, keys in bundles.items():
        add(label, keys)
    for size in range(1, STUDY_RULES['maximum_subset_size'] + 1):
        for keys in combinations(INDICATORS, size):
            add(' + '.join(INDICATORS[k] for k in keys), keys, family={1:'single', 2:'pair', 3:'triple'}[size])
    for dropped in STRICT:
        add('Strict except: ' + INDICATORS[dropped], [k for k in STRICT if k != dropped], family='ablation')
    return variants


VARIANTS = catalogue()
BITS = {name: 1 << i for i, name in enumerate(INDICATORS)}


def initialize(db):
    db.execute('''CREATE TABLE IF NOT EXISTS combination_studies (
        id TEXT PRIMARY KEY, rule_id TEXT NOT NULL, model_id TEXT NOT NULL,
        registered_at REAL NOT NULL, validation_at REAL NOT NULL,
        definition_json TEXT NOT NULL, selection_json TEXT)''')


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def features(case):
    """No new chart lookup: historical membership uses saved, as-observed data."""
    flags = json.loads(case['flags_json'])
    snapshot = json.loads(case['snapshot_json'])
    values = {key: flags.get(key) is True for key in INDICATORS}
    setup = snapshot.get('selected_setup') or {}
    values['zone_confirmation'] = flags.get('confirmed_zone_setup') is True and flags.get('continuation') is True
    values['tested_zone'] = flags.get('confirmed_zone_setup') is True and setup.get('weakened') is True
    values['grade_ab'] = all(flags.get(key) is True for key in (
        'confirmed_zone_setup', 'grade_ab', 'setup_score', 'continuation', 'setup_fresh_zone_clear'))
    price = (snapshot.get('oracle') or {}).get('price')
    up = case['side'] == 'UP'
    values['fvg_alignment'] = False
    if _number(price):
        for gap in snapshot.get('fvgs') or []:
            low, high = gap.get('low'), gap.get('high')
            if not (_number(low) and _number(high) and low <= high):
                continue
            if up and gap.get('kind') == 'bull_fvg' and low <= price <= high + 15:
                values['fvg_alignment'] = True
            if not up and gap.get('kind') == 'bear_fvg' and low - 15 <= price <= high:
                values['fvg_alignment'] = True
    quality = flags.get('chart_fresh') is True and flags.get('model_confidence') is True and snapshot.get('tf_seconds') == 10
    return sum(BITS[key] for key, value in values.items() if value), quality


@lru_cache(maxsize=256)
def _critical(markets, comparisons):
    return float(student_t.ppf(1 - .05 / (2 * max(1, comparisons)), markets - 1))


class Sample:
    def __init__(self, cases):
        self.cases = cases
        self.masks = np.array([r['_mask'] for r in cases], dtype=np.int64)
        self.confidence = np.array([r['confidence'] for r in cases], dtype=float)
        self.scored = np.array([r['state'] == 'scored' and r['success'] in (0, 1) for r in cases], dtype=bool)
        self.pending = np.array([r['state'] == 'pending' for r in cases], dtype=bool)
        self.unobserved = np.array([r['state'] == 'unobserved' for r in cases], dtype=bool)
        scored = [r for r, ok in zip(cases, self.scored) if ok]
        self.wins = np.array([r['success'] for r in scored], dtype=float)
        self.current = np.array([r['current_side_success'] for r in scored], dtype=float)
        self.sides = np.array([r['side'] for r in scored])
        market_names = sorted({r['ticker'] for r in scored})
        market_ids = {name:i for i, name in enumerate(market_names)}
        self.markets = np.array([market_ids[r['ticker']] for r in scored], dtype=int)
        self.market_count = len(market_names)
        self.total = len(scored)
        self.rate = float(self.wins.mean()) if scored else None
        self.base_residual = np.bincount(self.markets, weights=self.wins - self.rate,
                                        minlength=self.market_count) if scored else np.array([])
        strata = []
        for r in scored:
            confidence = int(np.searchsorted(STUDY_RULES['confidence_bins'], r['confidence'], side='right'))
            distance = int(np.searchsorted(STUDY_RULES['strike_distance_bins_dollars'], abs(r['spot'] - r['strike']), side='right'))
            already_on_side = (r['spot'] >= r['strike']) == (r['side'] == 'UP')
            strata.append((r['side'], confidence, distance, already_on_side))
        totals, correct = Counter(strata), Counter()
        for key, win in zip(strata, self.wins):
            correct[key] += win
        self.matched = np.array([correct[key] / totals[key] for key in strata])

    def measure(self, variant, comparisons=1):
        required = sum(BITS[key] for key in variant['indicators'])
        selected = ((self.masks & required) == required) & (self.confidence >= variant['minimum_confidence'])
        selection = selected[self.scored]
        n = int(selection.sum())
        wins = int(self.wins[selection].sum())
        rate = wins / n if n else None
        market_count = int(np.unique(self.markets[selection]).size)
        matched_rate = float(self.matched[selection].mean()) if n else None
        interval = None
        if n and self.market_count >= 2:
            residual = np.bincount(self.markets[selection], weights=self.wins[selection] - rate,
                                   minlength=self.market_count)
            influence = residual / n - self.base_residual / self.total
            variance = self.market_count / (self.market_count - 1) * float(np.dot(influence, influence))
            margin = _critical(self.market_count, comparisons) * math.sqrt(max(0., variance))
            interval = [max(-1., rate - self.rate - margin), min(1., rate - self.rate + margin)]
        current_rate = float(self.current[selection].mean()) if n else None
        return dict(**variant, calls=int(selected.sum()), scored=n, correct=wins, incorrect=n-wins,
                    success_rate=rate, model_rate=self.rate, lift=rate-self.rate if n else None,
                    matched_model_rate=matched_rate, matched_lift=rate-matched_rate if n else None,
                    current_side_rate=current_rate, lift_vs_current_side=rate-current_rate if n else None,
                    lift_interval=interval, scored_retention=n/self.total if self.total else None,
                    pending=int(np.count_nonzero(selected & self.pending)),
                    unobserved=int(np.count_nonzero(selected & self.unobserved)), markets=market_count,
                    by_side={side:dict(scored=int((selection & (self.sides == side)).sum()),
                                       correct=int(self.wins[selection & (self.sides == side)].sum())) for side in ('UP','DOWN')})


def eligible(row):
    return (row['scored'] >= STUDY_RULES['minimum_scored'] and row['markets'] >= STUDY_RULES['minimum_markets']
            and row['scored_retention'] >= STUDY_RULES['minimum_retention'])


def shortlist(rows):
    candidates = [r for r in rows if r['family'] not in ('baseline', 'confidence') and eligible(r)
                  and r['lift'] > 0 and r['matched_lift'] > 0]
    candidates.sort(key=lambda r: (r['lift_interval'][0] if r['lift_interval'] else -1,
                                   r['matched_lift'], r['scored'], r['id']), reverse=True)
    # Identical selections do not get five slots under different indicator names.
    selected, signatures = [], set()
    for row in candidates:
        signature = row['_selection']
        if signature not in signatures:
            signatures.add(signature)
            selected.append(row['id'])
        if len(selected) == STUDY_RULES['shortlist_size']:
            break
    return selected


def summarize(db, cases, rule_id, now):
    studies = []
    for model_id in sorted({r['model_id'] for r in cases}):
        definition = dict(rules=STUDY_RULES, indicators=INDICATORS, variants=VARIANTS,
                          source_rule_id=rule_id, model_id=model_id)
        encoded = json.dumps(definition, sort_keys=True, separators=(',', ':'))
        study_id = hashlib.sha256(encoded.encode()).hexdigest()[:16]
        boundary = (math.floor(now / STUDY_RULES['market_seconds']) + 1) * STUDY_RULES['market_seconds'] + STUDY_RULES['discovery_seconds']
        db.execute('INSERT OR IGNORE INTO combination_studies VALUES(?,?,?,?,?,?,NULL)',
                   (study_id, rule_id, model_id, now, boundary, encoded))
        study = dict(db.execute('SELECT * FROM combination_studies WHERE id=?', (study_id,)).fetchone())
        model_cases = [r for r in cases if r['model_id'] == model_id]
        prepared = []
        for row in model_cases:
            mask, quality = features(row)
            if quality:
                prepared.append(dict(row, _mask=mask))
        discovery_cases = [r for r in prepared if r['created_at'] < study['validation_at']]
        discovery_sample = Sample(discovery_cases)
        discovery = [discovery_sample.measure(variant) for variant in VARIANTS]
        for row in discovery:
            required = sum(BITS[k] for k in row['indicators'])
            membership = ((discovery_sample.masks & required) == required) & (discovery_sample.confidence >= row['minimum_confidence'])
            row['_selection'] = np.packbits(membership).tobytes()
        selection = json.loads(study['selection_json']) if study['selection_json'] else None
        if selection is None and now >= study['validation_at'] + STUDY_RULES['endpoint_grace_seconds']:
            selection = dict(selected_at=now, ids=shortlist(discovery), discovery_scored=discovery_sample.total,
                             discovery_markets=discovery_sample.market_count)
            # The first completed selection is immutable across refreshes/restarts.
            db.execute('UPDATE combination_studies SET selection_json=? WHERE id=? AND selection_json IS NULL',
                       (json.dumps(selection, sort_keys=True), study_id))
            selection = json.loads(db.execute('SELECT selection_json FROM combination_studies WHERE id=?', (study_id,)).fetchone()[0])
        unique = Counter(row['_selection'] for row in discovery)
        for row in discovery:
            row['selection_id'] = hashlib.sha256(row['_selection']).hexdigest()[:12]
            row['equivalent_variants'] = unique[row.pop('_selection')]
            row['sample_ready'] = eligible(row)
        validation_end = study['validation_at'] + STUDY_RULES['validation_seconds']
        assessment_complete = now >= validation_end + STUDY_RULES['endpoint_grace_seconds']
        validation_cases = [r for r in prepared if study['validation_at'] <= r['created_at'] < validation_end]
        validation_sample = Sample(validation_cases)
        validation = []
        if selection:
            chosen = [v for v in VARIANTS if v['id'] in selection['ids']]
            for variant in [VARIANTS[0], *chosen]:
                row = validation_sample.measure(variant, comparisons=max(1, len(chosen)))
                row['sample_ready'] = eligible(row)
                row['status'] = ('Baseline' if variant['id'] == 'model' else
                                 'Collecting forward calls' if not assessment_complete else
                                 'More data needed' if not eligible(row) else
                                 'Higher accuracy vs model' if row['lift_interval'] and row['lift_interval'][0] > 0 and row['matched_lift'] > 0 else
                                 'No confirmed improvement')
                validation.append(row)
        phase = ('Discovery' if now < study['validation_at'] else
                 'Waiting for final discovery outcomes' if selection is None else
                 'No eligible shortlist' if not selection['ids'] else
                 'Validation complete' if assessment_complete else 'Forward validation')
        studies.append(dict(id=study_id, model_id=model_id, rule_id=rule_id, phase=phase,
                            registered_at=study['registered_at'], validation_at=study['validation_at'],
                            validation_ends_at=validation_end, assessment_complete=assessment_complete,
                            variants_tested=len(VARIANTS), distinct_discovery_selections=len(unique),
                            captured_calls=len(model_cases), quality_excluded=len(model_cases)-len(prepared),
                            replay_calls=sum(r['created_at'] < study['registered_at'] for r in prepared),
                            discovery=discovery, validation=validation, selection=selection,
                            rules=STUDY_RULES, indicators=INDICATORS))
    return studies


def export_csv(studies):
    output = io.StringIO(newline='')
    columns = ['study_id', 'model_id', 'phase', 'id', 'label', 'family', 'indicators', 'minimum_confidence',
               'calls', 'scored', 'correct', 'incorrect', 'success_rate', 'model_rate', 'lift',
               'matched_model_rate', 'matched_lift', 'current_side_rate', 'lift_vs_current_side',
               'scored_retention', 'markets', 'pending', 'unobserved', 'lift_interval', 'sample_ready', 'status',
               'up_scored', 'up_correct', 'down_scored', 'down_correct']
    writer = csv.DictWriter(output, fieldnames=columns, extrasaction='ignore')
    writer.writeheader()
    for study in studies:
        for phase in ('discovery', 'validation'):
            for row in study[phase]:
                writer.writerow(dict(row, study_id=study['id'], model_id=study['model_id'], phase=phase,
                                     indicators=' + '.join(row['indicators']), lift_interval=json.dumps(row['lift_interval']),
                                     up_scored=row['by_side']['UP']['scored'], up_correct=row['by_side']['UP']['correct'],
                                     down_scored=row['by_side']['DOWN']['scored'], down_correct=row['by_side']['DOWN']['correct']))
    return output.getvalue()


def render_studies(studies, downloads=True):
    def escape(value):
        return html.escape(str(value))

    def percent(value):
        return f'{100*value:.1f}%' if value is not None else '—'

    def lift(value):
        return f'{100*value:+.1f} pp' if value is not None else '—'

    def local(at):
        return datetime.fromtimestamp(at, ZoneInfo('America/Los_Angeles')).strftime('%b %d, %Y %I:%M %p PT')

    def table(rows, validation=False):
        headers = ['Combination', 'Calls', 'Scored', 'Correct', 'Accuracy', 'vs model', 'Matched lift', 'Retained', 'Markets', 'Current-side baseline']
        if validation:
            headers += ['Adjusted interval vs model', 'Result']
        body = []
        for row in rows:
            values = [row['label'], row['calls'], row['scored'], row['correct'], percent(row['success_rate']),
                      lift(row['lift']), lift(row['matched_lift']), percent(row['scored_retention']),
                      row['markets'], percent(row['current_side_rate'])]
            if validation:
                interval = row['lift_interval']
                values += [(' to '.join(lift(v) for v in interval)) if interval else '—', row['status']]
            body.append('<tr>' + ''.join('<td>' + escape(v) + '</td>' for v in values) + '</tr>')
        return ('<div class="scroll"><table><thead><tr>' + ''.join('<th>'+escape(v)+'</th>' for v in headers)
                + '</tr></thead><tbody>' + (''.join(body) or f'<tr><td colspan="{len(headers)}">Waiting for eligible calls</td></tr>') + '</tbody></table></div>')

    parts = ['<h2>Indicator combination study</h2>']
    if not studies:
        return ''.join(parts) + '<p>The comparison starts with the next captured model call.</p>'
    for study in studies:
        discovery = study['discovery']
        controls = [r for r in discovery if r['family'] in ('baseline', 'reference', 'confidence')]
        leaders = [r for r in discovery if r['family'] not in ('baseline', 'reference', 'confidence') and r['scored'] >= 5 and r['markets'] >= 2]
        leaders.sort(key=lambda r:(r['sample_ready'], r['matched_lift'], r['lift'], r['scored'], -len(r['indicators']), r['id']), reverse=True)
        seen = set()
        distinct_leaders = []
        for row in leaders:
            if row['selection_id'] not in seen:
                distinct_leaders.append(row)
                seen.add(row['selection_id'])
        parts.append(f'<p><b>{escape(study["phase"])}</b> · Model {escape(study["model_id"])} · '
                     f'{study["variants_tested"]} fixed variants · {study["distinct_discovery_selections"]} distinct observed selections.<br>'
                     f'Registered {escape(local(study["registered_at"]))}. Forward validation begins {escape(local(study["validation_at"]))}. '
                     f'The forward window ends {escape(local(study["validation_ends_at"]))}. '
                     f'{study["replay_calls"]} earlier frozen snapshots included in discovery; {study["quality_excluded"]} calls excluded for chart quality.</p>')
        parts.append('<p>Discovery results are exploratory. Each filter retains a subset of the same model calls and uses the original +60-second outcome. '
                     'Matched lift compares with model calls grouped by side, confidence, distance from strike and whether price was already on the called side. '
                     'Positive lift means higher accuracy in percentage points; it does not establish an independent or causal contribution.</p>')
        parts.append(table(controls))
        parts.append('<h3>Exploratory combinations</h3><p>Showing up to 15 rows with at least five scored calls across two markets. Small samples remain preliminary. '
                     'Identical call selections appear once in this shortlist; the full table retains every variant.</p>' + table(distinct_leaders[:15]))
        if study['selection'] is not None:
            parts.append('<h3>Frozen forward check</h3><p>The shortlist is fixed using discovery outcomes only. '
                         'Validation intervals account for calls clustered in the same market and the number of shortlisted comparisons. '
                         'Results remain provisional until the fixed 24-hour forward window closes. '
                         'At least 100 scored calls across 10 markets and 10% retention are required before a candidate is assessed.</p>')
            if not study['selection']['ids']:
                parts.append('<p>No combination met the predeclared selection criteria. No winner was forced.</p>')
            parts.append(table(study['validation'], validation=True))
        else:
            parts.append('<p>After the 24-hour discovery period, up to five distinct promising selections will be frozen for later calls. '
                         'Candidates need at least 100 scored calls across 10 markets, 10% retention, and positive raw and matched lift. '
                         'Model weights and the original strict strategy remain fixed.</p>')
        singles = [r for r in discovery if r['family'] == 'single']
        parts.append('<details><summary>Individual indicators</summary>' + table(singles) + '</details>')
        parts.append('<details><summary>Every fixed combination and strict-filter ablation</summary>' + table(discovery) + '</details>')
        parts.append(f'<small>Study {escape(study["id"])} · Market-cluster intervals are approximate; separate markets may still be related. '
                     'The recorded measure is prediction accuracy.</small>')
    if downloads:
        parts.append('<p><a href="combinations.csv">Download combination results</a> · <a href="combination-study.json">Study definitions and results</a></p>')
    return ''.join(parts)
