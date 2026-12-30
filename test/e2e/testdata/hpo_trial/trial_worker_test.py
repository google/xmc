# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Unit tests for the measured HPO KinD E2E trial worker."""

from __future__ import annotations

import sys
import types
import unittest
from unittest.mock import MagicMock, patch

import trial_worker as tw


class TestTrialWorker(unittest.TestCase):
    """Tests for deterministic objective computation and ``xmc`` SDK invocation."""

    def test_objective_and_run_trial(self) -> None:
        self.assertAlmostEqual(tw.compute_objective(0.3, -0.5), 0.2, places=6)
        r0, r1 = (dict(tw.replica_step_values(1.3, 0.5, r)) for r in ("0", "1"))
        exp = tw.compute_objective(1.3, 0.5)
        self.assertAlmostEqual((r0[2] + r1[2]) / 2.0, exp, places=6)
        self.assertGreater(r0[1], r0[2])
        self.assertEqual(dict(tw.replica_step_values(1.3, 0.5, "2"))[2], exp)
        ns = types.SimpleNamespace
        ok = ns(disabled=False, is_silenced=False, replica_id="1", xid="7")
        m_log, m_init, m_shut = MagicMock(), MagicMock(), MagicMock()
        xmc = ns(Client=MagicMock(return_value=ok), init=m_init, log_metric=m_log, shutdown=m_shut)
        with patch.dict(sys.modules, {"xmc": xmc}):
            self.assertEqual(tw.main(["--x=0.3", "--y=-0.5"]), 0)
        xmc.Client.assert_called_once_with(log_all_replicas=True)
        m_init.assert_called_once_with(log_all_replicas=True)
        got = [(c.args, c.kwargs.get("step")) for c in m_log.call_args_list]
        self.assertEqual(got, [(("loss", 1.2), 1), (("loss", 0.25), 2)])
        m_shut.assert_called_once_with()
        bad = ns(disabled=True, is_silenced=True, replica_id="0", xid="")
        with patch.dict(sys.modules, {"xmc": ns(Client=MagicMock(return_value=bad))}):
            self.assertRaises(RuntimeError, tw.run_trial, 0.0, 0.0)


if __name__ == "__main__":
    unittest.main()
