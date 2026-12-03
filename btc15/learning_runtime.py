"""Background data collection and feedback, independent of quote/entry timing."""

import sqlite3

from .brti import BrtiRecorder
from .index_recovery import BrtiHistoryRecovery
from .context import AUX_NAMES, AUX_SCHEMA, ObservableContext
from .external import ExternalRecorder
from .feedback import FeedbackLearner, FeedbackPredictor
from .microstructure import CoinbaseRecorder
from .lead_learning import LeadLearner,LeadPredictor,LeadRecorder
from .lead_features import lead_features
from .features import FEATURE_NAMES
from .spot_research import SpotExperiment
from .transfer import TransferExperiment
from .forecast_validation import ForecastValidator
from .profitability_lab import ProfitabilityLab
from .index_queue_lab import IndexQueueLab
from .uncertainty_lab import UncertaintyLab
from .paper import Settings


class LearningRuntime:
    def __init__(self, root, stop, cfg=None):
        self.root, self.stop = root, stop
        cfg = cfg or Settings()
        self.research_only = not cfg.paper_entries_enabled or not cfg.trade_alerts_enabled
        path = root / "data/research.sqlite3"
        self.context = ObservableContext(path)
        self.predictor = FeedbackPredictor(root / "artifacts/feedback")
        self.lead_predictor = LeadPredictor(root / "artifacts/lead")
        self.workers = [CoinbaseRecorder(path, stop), ExternalRecorder(root, path, stop),
                        BrtiRecorder(root, path, stop), BrtiHistoryRecovery(root,path,stop),FeedbackLearner(root, stop),
                        LeadRecorder(root,stop),LeadLearner(root,stop),LeadLearner(root,stop,price_refresh=True),
                        SpotExperiment(root,stop),TransferExperiment(root,stop),ForecastValidator(root,stop),
                        ProfitabilityLab(root,stop,cfg),IndexQueueLab(root,stop,cfg),UncertaintyLab(root,stop,cfg)]

    def start(self):
        for worker in self.workers:
            worker.start()

    def snapshot(self, now, strike, p, minutes, regime):
        try:
            context = self.context.snapshot(now, strike, p, minutes, regime)
        except (sqlite3.Error, ValueError, KeyError, TypeError, OSError):
            values = {name: 0. for name in AUX_NAMES}
            values.update(base_p_yes=p, minutes_remaining=minutes, regime_code=regime)
            context = {"schema": AUX_SCHEMA, "as_of": now, "values": [values[k] for k in AUX_NAMES],
                       "feeds": {}, "state": "unavailable"}
            return context, {"p_yes": p, "base_p_yes": p, "probability_source": "base model; auxiliary data unavailable"}
        try:
            if self.research_only:
                return context, {"p_yes": p, "base_p_yes": p, "probability_source": "Frozen base model; research-only comparison"}
            return context, self.predictor.predict(context, p, now)
        except (ValueError, KeyError, TypeError, OSError):
            return context, {"p_yes": p, "base_p_yes": p, "probability_source": "base model; feedback weights unavailable"}

    def close(self):
        self.stop.set()
        self.context.close()

    def fast_forecast(self,forecast,now,strike):
        """Only a prospectively qualified active model can alter a live signal."""
        if self.research_only:
            return forecast
        try:
            model=self.lead_predictor.load('active',now)
            if model is None: return forecast
            regime=int(forecast['feature_snapshot'][FEATURE_NAMES.index('regime_code')])
            context=self.context.snapshot(now,strike,forecast['p_yes'],(forecast['close_time']-now)/60,regime,price_only=True)
            values,mode=lead_features(forecast,context,now)
            p=self.lead_predictor.predict(model,values,mode,forecast['p_yes'])
            if p is None or p==forecast['p_yes']: return forecast
            return {**forecast,'p_yes':p,'side':'yes' if p>=.5 else 'no','confidence':max(p,1-p),
                    'forecast_created_at':now,'additional_inputs':context,
                    'incumbent_p_yes':forecast['p_yes'],'incumbent_forecast_created_at':forecast['forecast_created_at'],
                    'lead_model_id':model['model_id'],'probability_source':'Prospectively validated five-second model'}
        except (OSError,ValueError,KeyError,TypeError,sqlite3.Error):
            return forecast
