"""Keep the original #76 pytest entry point on the current ontology schema.

See 76-browser.md for the historical standalone scenario files and their Git revision.
"""

from deploy.verification.scenario_current import isolated_environment as isolated_environment
from deploy.verification.scenario_current import pg as pg
from deploy.verification.scenario_current import test_scenario_editor_round_trip as test_browser

__all__ = ["test_browser"]
