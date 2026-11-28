"""Ring Leader's post-call crew (D34): summary, QA audit and follow-up draft for one call.

Runs in its own environment (CrewAI pins pydantic and openai below the voice runtime). CrewAI's
anonymous telemetry and its hosted tracing are switched off here, before crewai is imported
anywhere in this package: transcripts are redacted, but nothing about a call leaves for a
third party that isn't the configured model provider.
"""

import os

os.environ["CREWAI_DISABLE_TELEMETRY"] = "true"
os.environ["CREWAI_DISABLE_TRACKING"] = "true"
os.environ["CREWAI_TRACING_ENABLED"] = "false"
