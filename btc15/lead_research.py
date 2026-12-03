"""Research commands for sub-minute probabilities and independent quote timing.

python -m btc15.lead_research --backfill --train-exploratory
python main.py fast-report
"""

import argparse
import json
import math
from pathlib import Path
import time

from .context import ObservableContext
from .features import FEATURE_NAMES
from .lead_features import lead_features
from .lead_learning import fit_fast,read_connection,prospective_lead_gate,LeadPredictor
from .lead_store import LeadStore
from .model import write_json


def backfill(root,store):
    """Reconstruct inputs using their actual historical availability timestamps.

    No model probabilities or quotes are backdated. These rows are training
    material only and are excluded from prospective promotion by origin.
    """
    reader=ObservableContext(root/'data/research.sqlite3');count=0;skipped=0
    try:
        with read_connection(root/'data/paper.sqlite3') as paper,read_connection(root/'data/history.sqlite3') as history:
            forecasts=[json.loads(r[0]) for r in paper.execute('SELECT details FROM minute_forecasts ORDER BY cutoff')]
            for forecast in forecasts:
                if 'feature_snapshot' not in forecast: continue
                if forecast['close_time']>=time.time(): continue
                market=history.execute('SELECT raw FROM markets WHERE ticker=?',(forecast['ticker'],)).fetchone()
                if not market: continue
                strike=json.loads(market[0])['floor_strike']
                regime=int(forecast['feature_snapshot'][FEATURE_NAMES.index('regime_code')])
                first=math.ceil(forecast['forecast_created_at']/5)*5
                for at in range(first,min(forecast['forecast_cutoff']+60,forecast['close_time']),5):
                    try:
                        context=reader.snapshot(at,strike,forecast['p_yes'],(forecast['close_time']-at)/60,regime,price_only=True)
                        features,mode=lead_features(forecast,context,at)
                        slot=store.add_prediction(forecast,features,mode,at,origin='reconstructed')
                        # Availability-mode metadata can be rebuilt for input-only
                        # reconstructed rows, never for an actual issued prediction.
                        with store.db:
                            store.db.execute('UPDATE fast_predictions SET feed_mode=? WHERE ticker=? AND slot=? '
                                'AND origin="reconstructed" AND shadow_id IS NULL',(mode,forecast['ticker'],slot))
                        count+=1
                    except (ValueError,KeyError,TypeError): skipped+=1
        return {'reconstructed_attempts':count,'unavailable_contexts_skipped':skipped,
                'limitation':'Reconstructed rows are not prospective predictions and never count toward release evidence'}
    finally: reader.close()


def import_verified(root,store,now):
    with read_connection(root/'data/feedback.sqlite3') as feedback:
        store.import_outcomes([dict(r) for r in feedback.execute(
            'SELECT ticker,close_time,actual_yes,confirmed_at FROM outcomes WHERE confirmed_at<=?',(now,))],now)


def research_report(root,store,*,price_refresh=False):
    now=time.time();rows=store.examples(now,since=now-21*86400,include_features=False)
    directory=root/'artifacts'/('lead_refresh' if price_refresh else 'lead')
    model=LeadPredictor(directory).load('challenger',now)
    report={**store.counts(),'labeled_contracts':len(set(r['ticker'] for r in rows)),
            'quote_paired_snapshots':store.db.execute('SELECT count(*) FROM quote_pairs').fetchone()[0],
            'training_minimum_contracts':500,'prospective_minimum_early_markets':100,'prospective_minimum_days':7,
            'baseline_preserved':price_refresh or LeadPredictor(directory).load('active',now) is None,
            'experiment':'fresh_price' if price_refresh else 'early_only',
            'latest_live':store.latest_live(),'price_threshold_crossings':store.crossing_report(),
            'notes':['Only post-prediction fresh public Robinhood quotes can measure an entry gap.',
                     'Each 15-minute contract counts once for first-signal accuracy.',
                     'Earlier predictions and unchanged future accuracy cannot be guaranteed.']}
    if model:
        report['challenger_model_id']=model['model_id'];report['research_fit']=model['report']
        report['prospective_validation']=prospective_lead_gate(rows,model)
    if not price_refresh:
        refresh_path=root/'artifacts/lead_refresh/status.json'
        if refresh_path.exists(): report['fresh_price_experiment']=json.loads(refresh_path.read_text(encoding='utf-8'))
    return report


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--root',type=Path,default=Path(__file__).resolve().parent.parent)
    parser.add_argument('--backfill',action='store_true');parser.add_argument('--train-exploratory',action='store_true')
    parser.add_argument('--price-refresh',action='store_true',help='Separate fresh-price experiment; never changes live entries')
    parser.add_argument('--seed-observed',action='store_true',help='Copy input-only observations from the original experiment into a new store')
    args=parser.parse_args();root=args.root;name='lead_refresh' if args.price_refresh else 'lead'
    directory=root/'artifacts'/name;directory.mkdir(parents=True,exist_ok=True)
    store=LeadStore(root/'data'/(name+'.sqlite3'));result={}
    try:
        if args.seed_observed:
            if not args.price_refresh: raise ValueError('--seed-observed requires a separate --price-refresh experiment')
            with read_connection(root/'data/lead.sqlite3') as source:
                result['copied_input_only_rows']=store.seed_inputs(source)
        if args.backfill: result['backfill']=backfill(root,store)
        import_verified(root,store,time.time())
        if args.train_exploratory:
            # The small fit exercises the full pipeline now. The independent
            # release gate still requires >=500 training-data contracts.
            model,info=fit_fast(store.examples(time.time()),time.time(),minimum_contracts=20,purge_seconds=900,price_refresh=args.price_refresh)
            result['exploratory_training']=info
            path=directory/'challenger.json'
            if model:
                if path.exists(): raise ValueError('A frozen challenger already exists; preserve its prospective trial')
                write_json(path,model);write_json(directory/'last_trial.json',info)
        result['report']=research_report(root,store,price_refresh=args.price_refresh)
        out=root/'data/reports'/('lead-refresh-2026-11-25' if args.price_refresh else 'lead-research-2026-11-25')
        write_json(out/'initial_research.json',result)
        print(json.dumps(result,indent=2),flush=True)
    finally: store.db.close()


if __name__=='__main__': main()
