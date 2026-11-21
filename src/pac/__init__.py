"""pac: an agent coordinator on Temporal (docs/architecture.md).

One WorkItemRun workflow per work item; routes (cli/account/pool) as task queues; the
tracker, the forge and the agent CLIs behind small adapters:
claim → prepare → implement/verify → review (→ revise) → publish → CI → finally.
"""
