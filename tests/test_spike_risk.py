import json
from btc15.lead_features import LEAD_NAMES
from btc15.spike_risk import live_diagnostic
from tests.test_review import NOW,WorkspaceFiles


class SpikeRiskTests(WorkspaceFiles):
    def sample(self,r60,r10):
        v=dict.fromkeys(LEAD_NAMES,0.);v.update(return_vol_60s=r60,return_vol_10s=r10)
        return {'created_at':NOW,'features':json.dumps([v[k] for k in LEAD_NAMES])}

    def test_spike_does_not_imply_reversal(self):
        self.assertEqual(live_diagnostic(self.sample(4.,1.))['state'],'spike')
        self.assertEqual(live_diagnostic(self.sample(.5,.1))['state'],'normal')

    def test_half_giveback_is_symmetric_and_cannot_change_trade_probability(self):
        for r60,r10 in ((2.,-2.),(-2.,2.)):
            sample=self.sample(r60,r10);before=sample.copy();risk=live_diagnostic(sample)
            self.assertEqual(risk['state'],'spike_reversal')
            self.assertEqual(risk['giveback_fraction'],.5)
            self.assertEqual(sample,before)
            self.assertEqual(risk['expires_at'],NOW+10)
