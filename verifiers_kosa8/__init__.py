"""verifiers-kosa8: run verifiers rollouts in kosa8 Cloud microVM sandboxes.

Select it in an environment config::

    [env.agent.runtime]
    type = "custom"
    import_path = "verifiers_kosa8.Kosa8Backend"
"""

from .backend import IMPORT_PATH, Kosa8Backend, Kosa8Config, egress_policy, size_for

__version__ = "0.1.0"

__all__ = ["IMPORT_PATH", "Kosa8Backend", "Kosa8Config", "__version__", "egress_policy", "size_for"]
