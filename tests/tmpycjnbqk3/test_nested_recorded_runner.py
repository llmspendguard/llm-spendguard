import sys
sys.path.insert(0, '/Users/ashdamle/code/.wt-sg-distribution-targets')
from unittest.mock import patch
from scripts.test import chunked_suite
with patch.object(chunked_suite, '_test_files', return_value=['/Users/ashdamle/code/.wt-sg-distribution-targets/tests/tmpycjnbqk3/test_nested_recorded_child.py']), patch.object(chunked_suite, 'defined_case_reachability_failures', return_value={}), patch.object(chunked_suite, 'measure_isolated_runner_budget_scale', return_value=(None, 1)):
 assert chunked_suite.main(['--chunk', '1/1']) == 0
