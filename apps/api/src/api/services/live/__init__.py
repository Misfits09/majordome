"""Live mission runs (``specifications.interfaces.live``).

``records``   the run's connection and the agent's calls to its caller, stored and row-locked
``wake``      telling whoever waits, on any replica, that a run's records changed
``tools``     the caller's tools in the agent's turn, and asking it for new credentials
``lifecycle`` opening, starting, losing, pausing, resuming and forgetting a run
``frames``    what a caller may send
"""
